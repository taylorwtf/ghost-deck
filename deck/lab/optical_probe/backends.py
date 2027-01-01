"""Stage B capture backends: direct V4L2 and Android Camera2 bind-mount bridge.

ZERO-MOCK: Both backends return explicit ``STANDBY_*`` results whenever camera
hardware, permissions, or bridge outputs are absent, busy, stale, or malformed.
Neither backend ever synthesizes luminance or motion readings.
"""

from __future__ import annotations

import dataclasses
import errno
import fcntl
import glob
import json
import math
import mmap
import os
import select
import stat
import struct
import time
from typing import Any, Dict, List, Optional, Tuple

from deck.lab.optical_probe import (
    DEFAULT_BRIDGE_DIR,
    DEFAULT_BRIDGE_FILENAME,
    REASON_BRIDGE_INVALID,
    REASON_BRIDGE_MISSING,
    REASON_BRIDGE_STALE,
    REASON_CAMERA_BUSY,
    REASON_NO_BACKEND,
    REASON_NO_CAMERA_NODES,
    REASON_PERMISSION_DENIED,
    REASON_V4L2_UNAVAILABLE,
    STATUS_LIVE,
    STATUS_STANDBY,
)
from deck.lab.optical_probe.metrics import (
    compute_luminance_stats,
    compute_motion_energy,
    decode_luma_grid_payload,
    extract_luma_grid_from_buffer,
)
from deck.lab.optical_probe.probe import VIDIOC_QUERYCAP, _parse_v4l2_capability

# Linux V4L2 format & MMAP streaming ioctl helpers
V4L2_BUF_TYPE_VIDEO_CAPTURE = 1
V4L2_MEMORY_MMAP = 1
DEFAULT_V4L2_MMAP_BUFFERS = 2
MAX_V4L2_MMAP_BUFFERS = 16

_IS_64BIT = struct.calcsize("P") == 8
# sizeof(struct v4l2_format) is 208 on 64-bit Linux (4-byte type + 4-byte pad + 200-byte union)
# and 204 on 32-bit Linux.
_V4L2_FMT_SIZE = 208 if _IS_64BIT else 204
_V4L2_FMT_UNION_OFFSET = 8 if _IS_64BIT else 4
VIDIOC_G_FMT = (3 << 30) | (_V4L2_FMT_SIZE << 16) | (ord("V") << 8) | 4

# sizeof(struct v4l2_requestbuffers) is 20 bytes on both 32-bit and 64-bit Linux.
_V4L2_REQBUFS_SIZE = 20
VIDIOC_REQBUFS = (3 << 30) | (_V4L2_REQBUFS_SIZE << 16) | (ord("V") << 8) | 8

# sizeof(struct v4l2_buffer) is 88 bytes on 64-bit Linux and 68 bytes on 32-bit Linux.
_V4L2_BUFFER_SIZE = 88 if _IS_64BIT else 68
_V4L2_BUF_MEMORY_OFFSET = 60 if _IS_64BIT else 48
_V4L2_BUF_M_OFFSET = 64 if _IS_64BIT else 52
_V4L2_BUF_LENGTH_OFFSET = 72 if _IS_64BIT else 56
VIDIOC_QUERYBUF = (3 << 30) | (_V4L2_BUFFER_SIZE << 16) | (ord("V") << 8) | 9
VIDIOC_QBUF = (3 << 30) | (_V4L2_BUFFER_SIZE << 16) | (ord("V") << 8) | 15
VIDIOC_DQBUF = (3 << 30) | (_V4L2_BUFFER_SIZE << 16) | (ord("V") << 8) | 17
VIDIOC_STREAMON = (1 << 30) | (4 << 16) | (ord("V") << 8) | 18
VIDIOC_STREAMOFF = (1 << 30) | (4 << 16) | (ord("V") << 8) | 19

MAX_BRIDGE_FILE_BYTES = 512 * 1024  # 512 KiB safety ceiling for bridge JSON
DEFAULT_BRIDGE_STALE_SEC = 30.0
DEFAULT_MAX_FRAME_GAP_SEC = DEFAULT_BRIDGE_STALE_SEC
DEFAULT_V4L2_READ_TIMEOUT_SEC = 1.5
DEFAULT_V4L2_RETRY_COOLDOWN_SEC = 60.0
MAX_V4L2_FRAME_BYTES = 8 * 1024 * 1024  # 8 MiB safety ceiling per single read


@dataclasses.dataclass
class OpticalSample:
    """Bounded scalar optical reading (never stores raw photographs)."""

    ts: float
    status: str
    reason: str
    backend: str
    source: Optional[str] = None
    mean_luma: Optional[float] = None
    min_luma: Optional[float] = None
    max_luma: Optional[float] = None
    luma_std: Optional[float] = None
    motion_energy: Optional[float] = None
    max_pixel_delta: Optional[float] = None
    changed_fraction: Optional[float] = None
    frame_width: Optional[int] = None
    frame_height: Optional[int] = None
    pixel_format: Optional[str] = None
    camera_id: Optional[str] = None
    is_duplicate: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ts": round(self.ts, 3),
            "status": self.status,
            "reason": self.reason,
            "backend": self.backend,
            "source": self.source,
            "mean_luma": self.mean_luma,
            "min_luma": self.min_luma,
            "max_luma": self.max_luma,
            "luma_std": self.luma_std,
            "motion_energy": self.motion_energy,
            "max_pixel_delta": self.max_pixel_delta,
            "changed_fraction": self.changed_fraction,
            "frame_width": self.frame_width,
            "frame_height": self.frame_height,
            "pixel_format": self.pixel_format,
            "camera_id": self.camera_id,
            "is_duplicate": self.is_duplicate,
        }


def _fourcc_to_str(fourcc: int) -> str:
    chars = [
        chr((fourcc >> shift) & 0xFF) for shift in (0, 8, 16, 24)
    ]
    return "".join(c if 32 <= ord(c) < 127 else "?" for c in chars)


def _video_node_sort_key(path: str) -> Tuple[int, int, str]:
    base = os.path.basename(path)
    suffix = base[5:] if base.startswith("video") else ""
    if suffix.isdigit():
        return (0, int(suffix), path)
    return (1, 0, path)


def _pack_v4l2_buffer(index: int = 0) -> bytearray:
    buf = bytearray(_V4L2_BUFFER_SIZE)
    struct.pack_into("<II", buf, 0, index, V4L2_BUF_TYPE_VIDEO_CAPTURE)
    struct.pack_into("<I", buf, _V4L2_BUF_MEMORY_OFFSET, V4L2_MEMORY_MMAP)
    return buf


def _unpack_v4l2_buffer(buf: bytes) -> Tuple[int, int, int, int]:
    index = struct.unpack_from("<I", buf, 0)[0]
    bytesused = struct.unpack_from("<I", buf, 8)[0]
    offset = struct.unpack_from("<I", buf, _V4L2_BUF_M_OFFSET)[0]
    length = struct.unpack_from("<I", buf, _V4L2_BUF_LENGTH_OFFSET)[0]
    return index, bytesused, offset, length


class BaseOpticalBackend:
    name: str = "none"

    def read_sample(self, now: Optional[float] = None) -> OpticalSample:
        raise NotImplementedError

    def close(self) -> None:
        return


class V4L2Backend(BaseOpticalBackend):
    """Direct V4L2 low-rate frame reader using stdlib ``fcntl.ioctl`` + ``os.read`` or MMAP."""

    name = "v4l2"

    def __init__(
        self,
        device_path: Optional[str] = None,
        *,
        dev_root: str = "/dev",
        read_timeout_s: float = DEFAULT_V4L2_READ_TIMEOUT_SEC,
        max_frame_gap_s: float = DEFAULT_MAX_FRAME_GAP_SEC,
    ) -> None:
        self.dev_root = dev_root
        self.device_path = device_path
        self.read_timeout_s = max(0.1, float(read_timeout_s))
        self.max_frame_gap_s = max(0.0, float(max_frame_gap_s))
        self._fd: Optional[int] = None
        self._active_path: Optional[str] = None
        self._fmt_info: Optional[Tuple[int, int, str, int, int]] = None
        self._io_mode: Optional[str] = None
        self._mmap_buffers: List[Tuple[Any, int]] = []
        self._streaming: bool = False
        self._prev_luma: Optional[List[float]] = None
        self._prev_frame_ts: Optional[float] = None
        self._prev_source: Optional[str] = None

    def _reset_motion_history(self) -> None:
        self._prev_luma = None
        self._prev_frame_ts = None
        self._prev_source = None

    def _candidate_device_paths(self) -> List[str]:
        if self.device_path:
            return [self.device_path]
        return sorted(
            glob.glob(os.path.join(self.dev_root, "video*")),
            key=_video_node_sort_key,
        )

    def _resolve_device_path(self) -> Optional[str]:
        candidates = self._candidate_device_paths()
        return candidates[0] if candidates else None

    @staticmethod
    def _cleanup_mmap_resources(
        fd: Optional[int],
        mapped: List[Tuple[Any, int]],
        *,
        streaming: bool = False,
        release_reqbufs: bool = False,
    ) -> None:
        if fd is not None and streaming:
            try:
                stream_buf = bytearray(struct.pack("<I", V4L2_BUF_TYPE_VIDEO_CAPTURE))
                fcntl.ioctl(fd, VIDIOC_STREAMOFF, stream_buf, True)
            except OSError:
                pass
        for mm, _length in mapped:
            try:
                mm.close()
            except (OSError, BufferError, ValueError):
                pass
        mapped.clear()
        if fd is not None and release_reqbufs:
            try:
                req_buf = bytearray(_V4L2_REQBUFS_SIZE)
                struct.pack_into(
                    "<III", req_buf, 0, 0, V4L2_BUF_TYPE_VIDEO_CAPTURE, V4L2_MEMORY_MMAP
                )
                fcntl.ioctl(fd, VIDIOC_REQBUFS, req_buf, True)
            except OSError:
                pass

    def _setup_mmap_stream(
        self, fd: int
    ) -> Tuple[Optional[List[Tuple[Any, int]]], str]:
        mapped: List[Tuple[Any, int]] = []
        reqbufs_done = False
        streaming = False
        try:
            req_buf = bytearray(_V4L2_REQBUFS_SIZE)
            struct.pack_into(
                "<III",
                req_buf,
                0,
                DEFAULT_V4L2_MMAP_BUFFERS,
                V4L2_BUF_TYPE_VIDEO_CAPTURE,
                V4L2_MEMORY_MMAP,
            )
            fcntl.ioctl(fd, VIDIOC_REQBUFS, req_buf, True)
            reqbufs_done = True
            actual_count = struct.unpack_from("<I", req_buf, 0)[0]
            if actual_count < 1:
                self._cleanup_mmap_resources(
                    fd, mapped, streaming=False, release_reqbufs=False
                )
                return None, f"{REASON_V4L2_UNAVAILABLE}:mmap_no_buffers"
            if actual_count > MAX_V4L2_MMAP_BUFFERS:
                self._cleanup_mmap_resources(
                    fd, mapped, streaming=False, release_reqbufs=True
                )
                return None, f"{REASON_V4L2_UNAVAILABLE}:mmap_too_many_buffers"

            for idx in range(actual_count):
                qbuf = _pack_v4l2_buffer(idx)
                fcntl.ioctl(fd, VIDIOC_QUERYBUF, qbuf, True)
                _, _, offset, length = _unpack_v4l2_buffer(qbuf)
                if length <= 0 or length > MAX_V4L2_FRAME_BYTES:
                    self._cleanup_mmap_resources(
                        fd, mapped, streaming=False, release_reqbufs=True
                    )
                    return None, f"{REASON_V4L2_UNAVAILABLE}:mmap_invalid_buffer"
                mm = mmap.mmap(
                    fd,
                    length,
                    flags=mmap.MAP_SHARED,
                    prot=mmap.PROT_READ,
                    offset=offset,
                )
                mapped.append((mm, length))

            for idx in range(actual_count):
                qbuf = _pack_v4l2_buffer(idx)
                fcntl.ioctl(fd, VIDIOC_QBUF, qbuf, True)

            stream_buf = bytearray(struct.pack("<I", V4L2_BUF_TYPE_VIDEO_CAPTURE))
            fcntl.ioctl(fd, VIDIOC_STREAMON, stream_buf, True)
            streaming = True
            return mapped, "OK"
        except OSError as exc:
            self._cleanup_mmap_resources(
                fd, mapped, streaming=streaming, release_reqbufs=reqbufs_done
            )
            if exc.errno == errno.EBUSY:
                return None, REASON_CAMERA_BUSY
            err_name = errno.errorcode.get(exc.errno or 0, str(exc.errno))
            return None, f"{REASON_V4L2_UNAVAILABLE}:{err_name}"
        except ValueError:
            self._cleanup_mmap_resources(
                fd, mapped, streaming=streaming, release_reqbufs=reqbufs_done
            )
            return None, f"{REASON_V4L2_UNAVAILABLE}:mmap_failed"

    def _try_open_node(
        self, target: str
    ) -> Tuple[
        Optional[int],
        Optional[Tuple[int, int, str, int, int]],
        Optional[str],
        List[Tuple[Any, int]],
        bool,
        str,
    ]:
        if not target or not os.path.exists(target):
            return None, None, None, [], False, REASON_NO_CAMERA_NODES

        fd: Optional[int] = None
        try:
            fd = os.open(target, os.O_RDWR | os.O_NONBLOCK)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EPERM):
                try:
                    fd = os.open(target, os.O_RDONLY | os.O_NONBLOCK)
                except OSError as exc2:
                    exc = exc2
                    fd = None
            if fd is None:
                if exc.errno in (errno.EACCES, errno.EPERM):
                    return None, None, None, [], False, REASON_PERMISSION_DENIED
                if exc.errno == errno.EBUSY:
                    return None, None, None, [], False, REASON_CAMERA_BUSY
                if exc.errno == errno.ENOENT:
                    return None, None, None, [], False, REASON_NO_CAMERA_NODES
                return None, None, None, [], False, f"{REASON_V4L2_UNAVAILABLE}:{exc.errno}"

        # Verify V4L2 capture + read/write or streaming capabilities and query pixel format
        cap_buf = bytearray(104)
        try:
            fcntl.ioctl(fd, VIDIOC_QUERYCAP, cap_buf, True)
            caps = _parse_v4l2_capability(bytes(cap_buf))
            if not caps or not caps.get("supports_video_capture"):
                os.close(fd)
                return None, None, None, [], False, f"{REASON_V4L2_UNAVAILABLE}:not_capture_device"
            if not caps.get("supports_single_plane_capture"):
                os.close(fd)
                return None, None, None, [], False, f"{REASON_V4L2_UNAVAILABLE}:mplane_only"
            if caps.get("supports_readwrite"):
                io_mode = "readwrite"
            elif caps.get("supports_streaming"):
                io_mode = "mmap"
            else:
                os.close(fd)
                return None, None, None, [], False, f"{REASON_V4L2_UNAVAILABLE}:no_readwrite_or_streaming"

            fmt_buf = bytearray(_V4L2_FMT_SIZE)
            struct.pack_into("<I", fmt_buf, 0, V4L2_BUF_TYPE_VIDEO_CAPTURE)
            fcntl.ioctl(fd, VIDIOC_G_FMT, fmt_buf, True)
            width, height, pixfmt, _field, bytesperline, sizeimage = struct.unpack_from(
                "<IIIIII", fmt_buf, _V4L2_FMT_UNION_OFFSET
            )
            fourcc = _fourcc_to_str(pixfmt)
            if width <= 0 or height <= 0:
                os.close(fd)
                return None, None, None, [], False, f"{REASON_V4L2_UNAVAILABLE}:invalid_dimensions"
            strided_size = bytesperline * height if bytesperline > 0 else 0
            read_size = min(
                MAX_V4L2_FRAME_BYTES,
                max(sizeimage, strided_size, width * height * 3),
            )
        except OSError as exc:
            try:
                os.close(fd)
            except OSError:
                pass
            if exc.errno == errno.EBUSY:
                return None, None, None, [], False, REASON_CAMERA_BUSY
            err_name = errno.errorcode.get(exc.errno or 0, str(exc.errno))
            return None, None, None, [], False, f"{REASON_V4L2_UNAVAILABLE}:{err_name}"

        if io_mode == "mmap":
            mapped, mmap_reason = self._setup_mmap_stream(fd)
            if mapped is None:
                try:
                    os.close(fd)
                except OSError:
                    pass
                return None, None, None, [], False, mmap_reason
            return fd, (width, height, fourcc, read_size, bytesperline), "mmap", mapped, True, "OK"

        return fd, (width, height, fourcc, read_size, bytesperline), "readwrite", [], False, "OK"

    def _open_if_needed(self) -> Tuple[bool, str]:
        if self._fd is not None:
            return True, "OK"
        candidates = self._candidate_device_paths()
        if not candidates:
            return False, REASON_NO_CAMERA_NODES

        last_reason = REASON_NO_CAMERA_NODES
        for target in candidates:
            fd, fmt_info, io_mode, mapped, streaming, reason = self._try_open_node(target)
            if fd is not None and fmt_info is not None:
                self._fd = fd
                self._active_path = target
                self._fmt_info = fmt_info
                self._io_mode = io_mode
                self._mmap_buffers = mapped
                self._streaming = streaming
                return True, "OK"
            last_reason = reason

        return False, last_reason

    def _read_mmap_frame(self) -> bytes:
        assert self._fd is not None
        dq_buf = _pack_v4l2_buffer(0)
        fcntl.ioctl(self._fd, VIDIOC_DQBUF, dq_buf, True)
        buf_idx, bytesused, _offset, _buf_len = _unpack_v4l2_buffer(dq_buf)
        if buf_idx >= len(self._mmap_buffers):
            raise OSError(errno.EINVAL, "V4L2 DQBUF returned invalid buffer index")
        mm, mapped_len = self._mmap_buffers[buf_idx]
        if bytesused <= 0:
            raw = b""
        else:
            copy_len = min(bytesused, mapped_len, MAX_V4L2_FRAME_BYTES)
            raw = bytes(mm[:copy_len])
        q_buf = _pack_v4l2_buffer(buf_idx)
        fcntl.ioctl(self._fd, VIDIOC_QBUF, q_buf, True)
        return raw

    def read_sample(self, now: Optional[float] = None) -> OpticalSample:
        ts = time.time() if now is None else float(now)
        ok, reason = self._open_if_needed()
        if not ok or self._fd is None or self._fmt_info is None:
            self._reset_motion_history()
            return OpticalSample(
                ts=ts,
                status=STATUS_STANDBY,
                reason=reason,
                backend=self.name,
                source=self.device_path or self._active_path,
            )

        width, height, fourcc, read_size, bytesperline = self._fmt_info
        try:
            ready, _, _ = select.select([self._fd], [], [], self.read_timeout_s)
            if not ready:
                self._reset_motion_history()
                return OpticalSample(
                    ts=ts,
                    status=STATUS_STANDBY,
                    reason=f"{REASON_V4L2_UNAVAILABLE}:read_timeout",
                    backend=self.name,
                    source=self._active_path,
                )
            if self._io_mode == "mmap":
                raw = self._read_mmap_frame()
            else:
                raw = os.read(self._fd, read_size)
        except OSError as exc:
            if self._io_mode == "mmap" and exc.errno == errno.EAGAIN:
                self._reset_motion_history()
                return OpticalSample(
                    ts=ts,
                    status=STATUS_STANDBY,
                    reason=f"{REASON_V4L2_UNAVAILABLE}:read_timeout",
                    backend=self.name,
                    source=self._active_path,
                )
            self.close()
            if exc.errno == errno.EBUSY:
                return OpticalSample(
                    ts=ts,
                    status=STATUS_STANDBY,
                    reason=REASON_CAMERA_BUSY,
                    backend=self.name,
                    source=self._active_path,
                )
            err_name = errno.errorcode.get(exc.errno or 0, str(exc.errno))
            return OpticalSample(
                ts=ts,
                status=STATUS_STANDBY,
                reason=f"{REASON_V4L2_UNAVAILABLE}:{err_name}",
                backend=self.name,
                source=self._active_path,
            )

        extracted = extract_luma_grid_from_buffer(
            raw, width, height, fourcc, bytesperline=bytesperline
        )
        if extracted is None:
            self._reset_motion_history()
            return OpticalSample(
                ts=ts,
                status=STATUS_STANDBY,
                reason=f"{REASON_V4L2_UNAVAILABLE}:unsupported_or_short_frame:{fourcc}",
                backend=self.name,
                source=self._active_path,
                frame_width=width,
                frame_height=height,
                pixel_format=fourcc,
            )

        _, _, luma_ints = extracted
        luma = [float(v) for v in luma_ints]
        stats = compute_luminance_stats(luma)
        if (
            self._prev_source != self._active_path
            or self._prev_frame_ts is None
            or ts < self._prev_frame_ts
            or (ts - self._prev_frame_ts) > self.max_frame_gap_s
        ):
            self._reset_motion_history()
        motion = compute_motion_energy(self._prev_luma, luma)
        self._prev_luma = luma
        self._prev_frame_ts = ts
        self._prev_source = self._active_path

        return OpticalSample(
            ts=ts,
            status=STATUS_LIVE,
            reason="OK",
            backend=self.name,
            source=self._active_path,
            mean_luma=stats["mean_luma"] if stats else None,
            min_luma=stats["min_luma"] if stats else None,
            max_luma=stats["max_luma"] if stats else None,
            luma_std=stats["luma_std"] if stats else None,
            motion_energy=motion["motion_energy"] if motion else None,
            max_pixel_delta=motion["max_pixel_delta"] if motion else None,
            changed_fraction=motion["changed_fraction"] if motion else None,
            frame_width=width,
            frame_height=height,
            pixel_format=fourcc,
        )

    def close(self) -> None:
        fd = self._fd
        had_mmap = bool(self._mmap_buffers) or self._streaming
        self._cleanup_mmap_resources(
            fd,
            self._mmap_buffers,
            streaming=self._streaming,
            release_reqbufs=had_mmap,
        )
        self._streaming = False
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
            self._fd = None
        self._io_mode = None
        self._fmt_info = None
        self._reset_motion_history()


class Camera2BridgeBackend(BaseOpticalBackend):
    """Android Camera2 bind-mount bridge reader (mirrors ``com.local.wifiscan``).

    Reads bounded JSON frame summaries from ``<bridge_dir>/optical_frame.json``
    (or fallback ``<bridge_dir>/frame_summary.json``). Supports either:
    1. Compact ``luma_grid`` (1D/2D int list or base64 8-bit luma bytes), from
       which luminance and frame-difference motion energy are computed locally.
    2. Pre-computed scalar ``mean_luma`` (and optional ``motion_energy``) from
       the Android Camera2 helper.
    """

    name = "camera2_bridge"

    def __init__(
        self,
        bridge_dir: str = DEFAULT_BRIDGE_DIR,
        *,
        filename: str = DEFAULT_BRIDGE_FILENAME,
        stale_sec: float = DEFAULT_BRIDGE_STALE_SEC,
        max_file_bytes: int = MAX_BRIDGE_FILE_BYTES,
        max_frame_gap_s: Optional[float] = None,
    ) -> None:
        self.bridge_dir = bridge_dir
        self.filename = filename
        self.stale_sec = max(1.0, float(stale_sec))
        self.max_file_bytes = max(1024, int(max_file_bytes))
        self.max_frame_gap_s = (
            self.stale_sec
            if max_frame_gap_s is None
            else max(0.0, float(max_frame_gap_s))
        )
        self._prev_luma: Optional[List[float]] = None
        self._prev_camera_id: Optional[str] = None
        self._prev_luma_ts: Optional[float] = None
        self._last_frame_ts: Optional[float] = None
        self._last_camera_id: Optional[str] = None

    def _reset_motion_history(self) -> None:
        self._prev_luma = None
        self._prev_camera_id = None
        self._prev_luma_ts = None

    def close(self) -> None:
        self._reset_motion_history()

    def _candidate_paths(self) -> List[str]:
        primary = os.path.join(self.bridge_dir, self.filename)
        fallback = os.path.join(self.bridge_dir, "frame_summary.json")
        if fallback == primary:
            return [primary]
        return [primary, fallback]

    @staticmethod
    def _parse_optional_positive_dim(raw: Any) -> Tuple[Optional[int], bool]:
        if raw is None:
            return None, True
        if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
            return None, False
        return raw, True

    def _read_bounded_regular_file(
        self,
    ) -> Tuple[Optional[bytes], str, Optional[str]]:
        """Safely open and read bridge JSON using lstat + O_NOFOLLOW + fstat."""
        candidates = self._candidate_paths()
        primary = candidates[0]

        try:
            dir_st = os.lstat(self.bridge_dir)
        except FileNotFoundError:
            return None, primary, REASON_BRIDGE_MISSING
        except NotADirectoryError:
            return None, primary, f"{REASON_BRIDGE_INVALID}:bridge_dir_not_directory"
        except OSError:
            return None, primary, f"{REASON_BRIDGE_INVALID}:bridge_dir_stat_error"

        if stat.S_ISLNK(dir_st.st_mode):
            return None, primary, f"{REASON_BRIDGE_INVALID}:bridge_dir_is_symlink"
        if not stat.S_ISDIR(dir_st.st_mode):
            return None, primary, f"{REASON_BRIDGE_INVALID}:bridge_dir_not_directory"

        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
        for path in candidates:
            fd: Optional[int] = None
            try:
                fd = os.open(path, flags)
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    return None, path, f"{REASON_BRIDGE_INVALID}:bridge_file_not_regular"
                if st.st_size <= 0 or st.st_size > self.max_file_bytes:
                    return None, path, f"{REASON_BRIDGE_INVALID}:size_{st.st_size}"

                chunks: List[bytes] = []
                total = 0
                limit = self.max_file_bytes + 1
                while total < limit:
                    chunk = os.read(fd, min(8192, limit - total))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    total += len(chunk)

                if total == 0 or total > self.max_file_bytes:
                    return None, path, f"{REASON_BRIDGE_INVALID}:size_{total}"
                return b"".join(chunks), path, None
            except FileNotFoundError:
                continue
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    return None, path, f"{REASON_BRIDGE_INVALID}:bridge_file_is_symlink"
                if exc.errno == errno.ENOTDIR:
                    return None, path, f"{REASON_BRIDGE_INVALID}:bridge_dir_not_directory"
                return None, path, f"{REASON_BRIDGE_INVALID}:bridge_open_error"
            finally:
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass

        return None, primary, REASON_BRIDGE_MISSING

    def read_sample(self, now: Optional[float] = None) -> OpticalSample:
        ts_now = time.time() if now is None else float(now)
        raw_bytes, chosen, read_err = self._read_bounded_regular_file()
        if read_err is not None or raw_bytes is None:
            self._reset_motion_history()
            return OpticalSample(
                ts=ts_now,
                status=STATUS_STANDBY,
                reason=read_err or REASON_BRIDGE_INVALID,
                backend=self.name,
                source=chosen,
            )

        try:
            doc = json.loads(raw_bytes.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._reset_motion_history()
            return OpticalSample(
                ts=ts_now,
                status=STATUS_STANDBY,
                reason=REASON_BRIDGE_INVALID,
                backend=self.name,
                source=chosen,
            )

        if not isinstance(doc, dict):
            self._reset_motion_history()
            return OpticalSample(
                ts=ts_now,
                status=STATUS_STANDBY,
                reason=REASON_BRIDGE_INVALID,
                backend=self.name,
                source=chosen,
            )

        # Staleness check (mirrors deck/rf_collector.py:wifiscan_poll)
        raw_ts = doc.get("ts")
        if isinstance(raw_ts, bool) or not isinstance(raw_ts, (int, float)):
            self._reset_motion_history()
            return OpticalSample(
                ts=ts_now,
                status=STATUS_STANDBY,
                reason=f"{REASON_BRIDGE_INVALID}:missing_ts",
                backend=self.name,
                source=chosen,
            )
        frame_ts = float(raw_ts)
        if not math.isfinite(frame_ts) or frame_ts < 0.0:
            self._reset_motion_history()
            return OpticalSample(
                ts=ts_now,
                status=STATUS_STANDBY,
                reason=f"{REASON_BRIDGE_INVALID}:invalid_ts",
                backend=self.name,
                source=chosen,
            )
        if ts_now - frame_ts > self.stale_sec:
            self._reset_motion_history()
            return OpticalSample(
                ts=ts_now,
                status=STATUS_STANDBY,
                reason=REASON_BRIDGE_STALE,
                backend=self.name,
                source=chosen,
            )

        # Require explicit LIVE (or omitted/None) status; propagate STANDBY* cleanly
        # and fail closed on unknown or malformed helper statuses.
        camera_id = str(doc.get("camera_id")) if doc.get("camera_id") is not None else None
        raw_status = doc.get("status")
        if raw_status is None:
            helper_status = STATUS_LIVE
        elif not isinstance(raw_status, str):
            self._reset_motion_history()
            return OpticalSample(
                ts=ts_now,
                status=STATUS_STANDBY,
                reason=f"{REASON_BRIDGE_INVALID}:unexpected_status",
                backend=self.name,
                source=chosen,
                camera_id=camera_id,
            )
        else:
            helper_status = raw_status.strip().upper()

        if helper_status.startswith("STANDBY"):
            self._reset_motion_history()
            return OpticalSample(
                ts=frame_ts,
                status=STATUS_STANDBY,
                reason=str(doc.get("reason") or helper_status),
                backend=self.name,
                source=chosen,
                camera_id=camera_id,
            )
        if helper_status != STATUS_LIVE:
            self._reset_motion_history()
            return OpticalSample(
                ts=ts_now,
                status=STATUS_STANDBY,
                reason=f"{REASON_BRIDGE_INVALID}:unexpected_status",
                backend=self.name,
                source=chosen,
                camera_id=camera_id,
            )

        width, width_ok = self._parse_optional_positive_dim(doc.get("width"))
        height, height_ok = self._parse_optional_positive_dim(doc.get("height"))
        if not width_ok or not height_ok:
            self._reset_motion_history()
            return OpticalSample(
                ts=ts_now,
                status=STATUS_STANDBY,
                reason=f"{REASON_BRIDGE_INVALID}:invalid_dimensions",
                backend=self.name,
                source=chosen,
                camera_id=camera_id,
            )
        pixfmt = str(doc.get("pixel_format")) if doc.get("pixel_format") else "CAMERA2_LUMA"

        # Path 1: compact luma grid -> compute luminance and frame-difference locally
        if "luma_grid" in doc and doc["luma_grid"] is not None:
            luma = decode_luma_grid_payload(doc["luma_grid"])
            if luma is None:
                self._reset_motion_history()
                return OpticalSample(
                    ts=ts_now,
                    status=STATUS_STANDBY,
                    reason=f"{REASON_BRIDGE_INVALID}:bad_luma_grid",
                    backend=self.name,
                    source=chosen,
                )
            stats = compute_luminance_stats(luma)
            # Only update previous frame if this is a newer frame timestamp
            is_duplicate = (
                self._last_frame_ts is not None
                and frame_ts == self._last_frame_ts
                and camera_id == self._last_camera_id
            )
            if is_duplicate:
                motion = None
            else:
                if (
                    self._prev_camera_id != camera_id
                    or self._prev_luma_ts is None
                    or frame_ts < self._prev_luma_ts
                    or (frame_ts - self._prev_luma_ts) > self.max_frame_gap_s
                ):
                    self._reset_motion_history()
                motion = compute_motion_energy(self._prev_luma, luma)
                self._prev_luma = luma
                self._prev_camera_id = camera_id
                self._prev_luma_ts = frame_ts
                self._last_frame_ts = frame_ts
                self._last_camera_id = camera_id

            return OpticalSample(
                ts=frame_ts,
                status=STATUS_LIVE,
                reason="OK",
                backend=self.name,
                source=chosen,
                mean_luma=stats["mean_luma"] if stats else None,
                min_luma=stats["min_luma"] if stats else None,
                max_luma=stats["max_luma"] if stats else None,
                luma_std=stats["luma_std"] if stats else None,
                motion_energy=motion["motion_energy"] if motion else None,
                max_pixel_delta=motion["max_pixel_delta"] if motion else None,
                changed_fraction=motion["changed_fraction"] if motion else None,
                frame_width=width,
                frame_height=height,
                pixel_format=pixfmt,
                camera_id=camera_id,
                is_duplicate=is_duplicate,
            )

        # Path 2: pre-computed scalar summary from Android Camera2 helper
        mean_luma = doc.get("mean_luma")
        if isinstance(mean_luma, bool) or not isinstance(mean_luma, (int, float)):
            self._reset_motion_history()
            return OpticalSample(
                ts=ts_now,
                status=STATUS_STANDBY,
                reason=f"{REASON_BRIDGE_INVALID}:missing_luma",
                backend=self.name,
                source=chosen,
            )
        mean_luma_f = float(mean_luma)
        if not math.isfinite(mean_luma_f) or not (0.0 <= mean_luma_f <= 255.0):
            self._reset_motion_history()
            return OpticalSample(
                ts=ts_now,
                status=STATUS_STANDBY,
                reason=f"{REASON_BRIDGE_INVALID}:luma_out_of_range",
                backend=self.name,
                source=chosen,
            )

        def _opt_float(
            key: str,
            *,
            min_val: Optional[float] = None,
            max_val: Optional[float] = None,
        ) -> Optional[float]:
            v = doc.get(key)
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                return None
            fv = float(v)
            if not math.isfinite(fv):
                return None
            if min_val is not None and fv < min_val:
                return None
            if max_val is not None and fv > max_val:
                return None
            return round(fv, 4)

        is_duplicate = (
            self._last_frame_ts is not None
            and frame_ts == self._last_frame_ts
            and camera_id == self._last_camera_id
        )
        self._reset_motion_history()
        self._last_frame_ts = frame_ts
        self._last_camera_id = camera_id
        return OpticalSample(
            ts=frame_ts,
            status=STATUS_LIVE,
            reason="OK",
            backend=self.name,
            source=chosen,
            mean_luma=round(mean_luma_f, 4),
            min_luma=_opt_float("min_luma", min_val=0.0, max_val=255.0),
            max_luma=_opt_float("max_luma", min_val=0.0, max_val=255.0),
            luma_std=_opt_float("luma_std", min_val=0.0),
            motion_energy=_opt_float("motion_energy", min_val=0.0),
            max_pixel_delta=_opt_float("max_pixel_delta", min_val=0.0, max_val=255.0),
            changed_fraction=_opt_float("changed_fraction", min_val=0.0, max_val=1.0),
            frame_width=width,
            frame_height=height,
            pixel_format=pixfmt,
            camera_id=camera_id,
            is_duplicate=is_duplicate,
        )


class AutoOpticalBackend(BaseOpticalBackend):
    """Selects direct V4L2 if reachable, else latches onto Camera2 bridge."""

    name = "auto"

    def __init__(
        self,
        *,
        device_path: Optional[str] = None,
        dev_root: str = "/dev",
        bridge_dir: str = DEFAULT_BRIDGE_DIR,
        stale_sec: float = DEFAULT_BRIDGE_STALE_SEC,
        v4l2_retry_cooldown_s: float = DEFAULT_V4L2_RETRY_COOLDOWN_SEC,
    ) -> None:
        self.v4l2 = V4L2Backend(device_path=device_path, dev_root=dev_root)
        self.bridge = Camera2BridgeBackend(bridge_dir=bridge_dir, stale_sec=stale_sec)
        self.v4l2_retry_cooldown_s = max(0.0, float(v4l2_retry_cooldown_s))
        self._latched_to_bridge: bool = False
        self._v4l2_failed_at: Optional[float] = None
        self._last_v4l2_reason: str = REASON_V4L2_UNAVAILABLE
        self._last_v4l2_source: Optional[str] = None

    def _cooldown_expired(self, ts_now: float) -> bool:
        if self._v4l2_failed_at is None:
            return True
        if ts_now < self._v4l2_failed_at:
            return True
        return (ts_now - self._v4l2_failed_at) >= self.v4l2_retry_cooldown_s

    def read_sample(self, now: Optional[float] = None) -> OpticalSample:
        ts_now = time.time() if now is None else float(now)

        if self._latched_to_bridge:
            b_sample = self.bridge.read_sample(now=ts_now)
            if b_sample.status == STATUS_LIVE:
                return b_sample
            if self._cooldown_expired(ts_now):
                self._latched_to_bridge = False
                v_sample = self.v4l2.read_sample(now=ts_now)
                if v_sample.status == STATUS_LIVE:
                    self._v4l2_failed_at = None
                    return v_sample
                self._v4l2_failed_at = ts_now
                self._last_v4l2_reason = v_sample.reason
                self._last_v4l2_source = v_sample.source
                return OpticalSample(
                    ts=ts_now,
                    status=STATUS_STANDBY,
                    reason=f"{REASON_NO_BACKEND}:v4l2={v_sample.reason},bridge={b_sample.reason}",
                    backend="auto",
                    source=b_sample.source or v_sample.source,
                )
            return OpticalSample(
                ts=ts_now,
                status=STATUS_STANDBY,
                reason=f"{REASON_NO_BACKEND}:v4l2={self._last_v4l2_reason},bridge={b_sample.reason}",
                backend="auto",
                source=b_sample.source or self._last_v4l2_source,
            )

        if self._cooldown_expired(ts_now):
            v_sample = self.v4l2.read_sample(now=ts_now)
            if v_sample.status == STATUS_LIVE:
                self._v4l2_failed_at = None
                return v_sample
            self._v4l2_failed_at = ts_now
            self._last_v4l2_reason = v_sample.reason
            self._last_v4l2_source = v_sample.source

        b_sample = self.bridge.read_sample(now=ts_now)
        if b_sample.status == STATUS_LIVE:
            self._latched_to_bridge = True
            return b_sample
        return OpticalSample(
            ts=ts_now,
            status=STATUS_STANDBY,
            reason=f"{REASON_NO_BACKEND}:v4l2={self._last_v4l2_reason},bridge={b_sample.reason}",
            backend="auto",
            source=b_sample.source or self._last_v4l2_source,
        )

    def close(self) -> None:
        self._latched_to_bridge = False
        self._v4l2_failed_at = None
        self.v4l2.close()
        self.bridge.close()


def create_backend(
    backend_mode: str = "auto",
    *,
    device_path: Optional[str] = None,
    dev_root: str = "/dev",
    bridge_dir: str = DEFAULT_BRIDGE_DIR,
    stale_sec: float = DEFAULT_BRIDGE_STALE_SEC,
) -> BaseOpticalBackend:
    mode = (backend_mode or "auto").strip().lower()
    if mode == "v4l2":
        return V4L2Backend(device_path=device_path, dev_root=dev_root)
    if mode == "camera2_bridge":
        return Camera2BridgeBackend(bridge_dir=bridge_dir, stale_sec=stale_sec)
    if mode == "auto":
        return AutoOpticalBackend(
            device_path=device_path,
            dev_root=dev_root,
            bridge_dir=bridge_dir,
            stale_sec=stale_sec,
        )
    raise ValueError(f"Unsupported backend mode: {backend_mode!r}")
