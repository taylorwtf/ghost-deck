#!/usr/bin/env python3
"""Offline real-signal RTL-SDR capture runner (433 MHz ISM or 1090 MHz ADS-B).

Enforces:
- Zero-mock: reports STANDBY and writes zero frame records whenever no RTL2832U
  dongle is attached or preflight checks fail. Never synthesizes frames.
- Offline-first: invokes only local rtl_433 or dump1090/readsb binaries with no
  network flags or outbound calls.
- Self-healing: cleanly terminates child processes to release libusb handles on
  USB disconnect/brownout, logs disconnect events to out/events.jsonl, transitions
  to STANDBY, and retries with capped exponential backoff.
- Memory guardrail: monitors combined production + lab RSS against the 350 MB
  budget and halts capture cleanly if the safety ceiling is exceeded.
"""

from __future__ import annotations

import argparse
from collections import deque
import json
import math
import os
import re
import select
import shutil
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

try:
    from . import (
        DEFAULT_LOCK_FILE,
        DEFAULT_OUT_DIR,
        DEFAULT_RSS_CEILING_MB,
        RSS_BUDGET_MB,
        STATE_CAPTURING,
        STATE_RECOVERING,
        STATE_STANDBY,
    )
    from .usb_env import discover_rtl_devices, sample_pipeline_rss
    from ..runtime import (
        DEFAULT_JSONL_BACKUPS,
        LabInstanceLock,
        RotatingJsonlWriter,
        STANDBY_LOCK_CONTENDED,
        append_jsonl as _runtime_append_jsonl,
        write_json_atomic as _runtime_write_json_atomic,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _pkg_dir = Path(__file__).resolve().parent
    _lab_dir = _pkg_dir.parent
    if str(_lab_dir) not in sys.path:
        sys.path.append(str(_lab_dir))
    if str(_pkg_dir) not in sys.path:
        sys.path.insert(0, str(_pkg_dir))
    from __init__ import (  # type: ignore
        DEFAULT_LOCK_FILE,
        DEFAULT_OUT_DIR,
        DEFAULT_RSS_CEILING_MB,
        RSS_BUDGET_MB,
        STATE_CAPTURING,
        STATE_RECOVERING,
        STATE_STANDBY,
    )
    from usb_env import discover_rtl_devices, sample_pipeline_rss  # type: ignore
    from runtime import (  # type: ignore
        DEFAULT_JSONL_BACKUPS,
        LabInstanceLock,
        RotatingJsonlWriter,
        STANDBY_LOCK_CONTENDED,
        append_jsonl as _runtime_append_jsonl,
        write_json_atomic as _runtime_write_json_atomic,
    )


DEFAULT_FREQS = {
    "ism433": 433_920_000,
    "adsb1090": 1_090_000_000,
}

ADSB_CANDIDATE_BINS = ("dump1090", "dump1090-fa", "dump1090-mutability", "readsb")

_AVR_FRAME_RE = re.compile(r"^\*([0-9A-Fa-f]{14}|[0-9A-Fa-f]{28});$")

_DISCONNECT_PATTERNS = re.compile(
    r"(LIBUSB_ERROR_NO_DEVICE|LIBUSB_ERROR_IO|LIBUSB_ERROR_PIPE|"
    r"usb_claim_interface\s+error|Failed to open rtlsdr device|"
    r"No supported devices found|cb transfer status:\s*[1-9]|"
    r"rtlsdr_read_async|USB device disconnected|Error opening the RTLSDR)",
    re.IGNORECASE,
)


MAX_BACKOFF_HISTORY = 256


def _validate_non_negative_finite(name: str, value: float) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite non-negative number, got bool")
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{name} must be a finite non-negative number, got {value!r}") from exc
    if not math.isfinite(num) or num < 0.0:
        raise ValueError(f"{name} must be a finite non-negative number, got {value!r}")
    return num


def compute_backoff_delay(
    attempt: int,
    base_sec: float = 2.0,
    factor: float = 2.0,
    cap_sec: float = 60.0,
) -> float:
    """Compute capped exponential backoff delay (attempt >= 1)."""
    if isinstance(attempt, bool):
        raise ValueError("attempt must be a finite number, got bool")
    if isinstance(attempt, int):
        attempt_int = attempt
    else:
        try:
            attempt_num = float(attempt)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"attempt must be a finite number, got {attempt!r}") from exc
        if not math.isfinite(attempt_num):
            raise ValueError(f"attempt must be finite, got {attempt!r}")
        attempt_int = int(attempt_num)

    base = _validate_non_negative_finite("base_sec", base_sec)
    fac = _validate_non_negative_finite("factor", factor)
    cap = _validate_non_negative_finite("cap_sec", cap_sec)

    if base == 0.0 or cap == 0.0:
        return 0.0
    if base >= cap:
        return float(cap)

    exp = max(0, attempt_int - 1)
    if exp == 0:
        return float(base)

    if fac == 0.0:
        return 0.0
    if fac == 1.0:
        return float(base)
    if fac < 1.0:
        try:
            delay = base * (fac ** exp)
        except OverflowError:
            return 0.0
        return float(min(cap, max(0.0, delay)))

    try:
        ratio = cap / base
        max_log = math.log(ratio) if math.isfinite(ratio) else (math.log(cap) - math.log(base))
        if exp * math.log(fac) >= max_log:
            return float(cap)
        delay = base * (fac ** exp)
    except OverflowError:
        return float(cap)
    if not math.isfinite(delay):
        return float(cap)
    return float(min(cap, max(0.0, delay)))


def parse_ism433_line(line: str, ts_utc: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Parse one authentic JSON line emitted by rtl_433 -F json."""
    text = line.strip()
    if not text.startswith("{"):
        return None
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, dict):
        return None
    return {
        "ts": ts_utc or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "mode": "ism433",
        "source": "rtl_433",
        "model": obj.get("model"),
        "id": obj.get("id"),
        "channel": obj.get("channel"),
        "rssi": obj.get("rssi"),
        "snr": obj.get("snr"),
        "freq_mhz": obj.get("freq"),
        "frame": obj,
    }


def parse_adsb1090_avr_line(line: str, ts_utc: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Parse one authentic Mode-S / ADS-B AVR hex frame (*...;) from dump1090 --raw."""
    text = line.strip()
    m = _AVR_FRAME_RE.match(text)
    if not m:
        return None
    raw_hex = m.group(1).upper()
    first_byte = int(raw_hex[0:2], 16)
    df = (first_byte >> 3) & 0x1F
    # Downlink Formats 11 (All-Call Reply), 17 (ADS-B ES), 18 (TIS-B/ADS-R) carry plain ICAO in bytes 1..3.
    icao = raw_hex[2:8] if df in (11, 17, 18) and len(raw_hex) >= 8 else None
    tc: Optional[int] = None
    if df in (17, 18) and len(raw_hex) == 28:
        tc = (int(raw_hex[8:10], 16) >> 3) & 0x1F
    return {
        "ts": ts_utc or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "mode": "adsb1090",
        "source": "dump1090",
        "df": df,
        "tc": tc,
        "icao": icao,
        "bits": len(raw_hex) * 4,
        "raw_hex": raw_hex,
    }


def find_capture_binary(mode: str, explicit_bin: Optional[str] = None) -> Optional[str]:
    if explicit_bin:
        return explicit_bin if os.path.exists(explicit_bin) else shutil.which(explicit_bin)
    if mode == "ism433":
        return shutil.which("rtl_433")
    if mode == "adsb1090":
        for name in ADSB_CANDIDATE_BINS:
            found = shutil.which(name)
            if found:
                return found
        return None
    return None


def build_capture_command(
    mode: str,
    binary: str,
    device_index: int = 0,
    freq_hz: Optional[int] = None,
    gain: Optional[str] = None,
) -> List[str]:
    """Build strictly offline capture command (zero network listeners or uplinks)."""
    if mode == "ism433":
        freq = freq_hz or DEFAULT_FREQS["ism433"]
        cmd = [
            binary,
            "-d",
            str(device_index),
            "-f",
            str(freq),
            "-F",
            "json",
            "-M",
            "time:iso",
            "-M",
            "level",
        ]
        if gain is not None:
            cmd.extend(["-g", str(gain)])
        return cmd

    if mode == "adsb1090":
        cmd = [
            binary,
            "--device-index",
            str(device_index),
            "--raw",
            "--quiet",
        ]
        if gain is not None:
            cmd.extend(["--gain", str(gain)])
        return cmd

    raise ValueError(f"unsupported capture mode: {mode}")


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    _runtime_write_json_atomic(path, payload, dir_mode=0o700)


def _append_jsonl(path: Path, record: Dict[str, Any]) -> None:
    _runtime_append_jsonl(path, record)


_MAX_LINE_BYTES = 65536


def _capture_file_sort_key(path: Path, mtime_ns: int) -> Tuple[int, str, int]:
    """Sort key ordering capture files oldest first (older sessions, higher backups first)."""
    name = path.name
    marker = ".jsonl."
    idx = name.rfind(marker)
    if idx != -1:
        base_name = name[: idx + len(".jsonl")]
        suffix = name[idx + len(marker) :]
        try:
            backup_idx = int(suffix)
        except ValueError:
            backup_idx = 0
    else:
        base_name = name
        backup_idx = 0
    return (mtime_ns, base_name, -backup_idx)


def _reap_subprocess_cleanly(proc: subprocess.Popen[Any], grace_sec: float = 3.0) -> int:
    """Terminate capture worker cleanly so libusb device handles are released."""
    if proc.poll() is not None:
        return proc.returncode
    try:
        proc.terminate()
    except OSError:
        pass
    try:
        proc.wait(timeout=grace_sec)
        return proc.returncode
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass
        return proc.returncode if proc.returncode is not None else -9


class RtlCaptureRunner:
    """Self-healing offline RTL-SDR capture harness with zero-mock STANDBY."""

    def __init__(
        self,
        mode: str = "ism433",
        out_dir: Path = DEFAULT_OUT_DIR,
        device_index: int = 0,
        freq_hz: Optional[int] = None,
        gain: Optional[str] = None,
        binary: Optional[str] = None,
        poll_interval_sec: float = 5.0,
        backoff_base_sec: float = 2.0,
        backoff_cap_sec: float = 60.0,
        stability_reset_sec: float = 30.0,
        rss_ceiling_mb: float = DEFAULT_RSS_CEILING_MB,
        rss_check_interval_sec: float = 10.0,
        max_output_bytes: int = 50 * 1024 * 1024,
        dev_bus_usb_root: str = "/dev/bus/usb",
        sys_usb_root: str = "/sys/bus/usb/devices",
        use_libusb: bool = True,
        discover_fn: Optional[Callable[[], Tuple[List[Dict[str, Any]], Dict[str, Any]]]] = None,
        rss_fn: Optional[Callable[[Sequence[int]], Dict[str, Any]]] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        lock_file: Optional[Path] = None,
    ) -> None:
        if mode not in DEFAULT_FREQS:
            raise ValueError(f"mode must be one of {tuple(DEFAULT_FREQS)}")
        self.mode = mode
        self.out_dir = Path(out_dir)
        self.lock_file = Path(lock_file) if lock_file is not None else (self.out_dir / "rtl_sdr_capture.lock")
        self.device_index = device_index
        self.freq_hz = freq_hz or DEFAULT_FREQS[mode]
        self.gain = gain
        self.explicit_binary = binary
        self.poll_interval_sec = poll_interval_sec
        self.backoff_base_sec = _validate_non_negative_finite("backoff_base_sec", backoff_base_sec)
        self.backoff_cap_sec = _validate_non_negative_finite("backoff_cap_sec", backoff_cap_sec)
        self.stability_reset_sec = stability_reset_sec
        self.rss_ceiling_mb = rss_ceiling_mb
        self.rss_check_interval_sec = rss_check_interval_sec
        self.max_output_bytes = max_output_bytes
        self.dev_bus_usb_root = dev_bus_usb_root
        self.sys_usb_root = sys_usb_root
        self.use_libusb = use_libusb
        self._discover_fn = discover_fn
        self._rss_fn = rss_fn
        self._sleep = sleep_fn

        self.stop_requested = False
        self.state = STATE_STANDBY
        self.reason = "INITIALIZING"
        self.frames_captured = 0
        self.disconnect_count = 0
        self.consecutive_failures = 0
        self.backoff_history: deque[float] = deque(maxlen=MAX_BACKOFF_HISTORY)
        self.active_output_file: Optional[Path] = None
        self.last_rss_mb: Optional[float] = None
        self.active_proc: Optional[subprocess.Popen[Any]] = None
        self._wake_r: Optional[int] = None
        self._wake_w: Optional[int] = None

    @property
    def status_file(self) -> Path:
        return self.out_dir / "status.json"

    @property
    def events_file(self) -> Path:
        return self.out_dir / "events.jsonl"

    def request_stop(self) -> None:
        self.stop_requested = True
        wake_w = self._wake_w
        if wake_w is not None:
            try:
                os.write(wake_w, b"\x01")
            except (BlockingIOError, OSError):
                pass

    def _close_wakeup_pipe(self) -> None:
        wake_r, wake_w = self._wake_r, self._wake_w
        self._wake_r = None
        self._wake_w = None
        for fd in (wake_r, wake_w):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def _drain_wakeup_pipe(self) -> None:
        wake_r = self._wake_r
        if wake_r is None:
            return
        while True:
            try:
                chunk = os.read(wake_r, 64)
                if not chunk:
                    break
            except (BlockingIOError, InterruptedError, OSError):
                break

    def _wait_interruptible(self, seconds: float) -> None:
        if self.stop_requested or seconds <= 0:
            return
        if self._sleep is not time.sleep or self._wake_r is None:
            self._sleep(seconds)
            return
        deadline = time.monotonic() + seconds
        while not self.stop_requested:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            wake_r = self._wake_r
            if wake_r is None:
                break
            try:
                ready, _, _ = select.select([wake_r], [], [], remaining)
            except InterruptedError:
                continue
            except (ValueError, OSError):
                break
            if ready:
                self._drain_wakeup_pipe()
                break

    def _discover(self) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        if self._discover_fn is not None:
            return self._discover_fn()
        return discover_rtl_devices(
            dev_bus_usb_root=self.dev_bus_usb_root,
            sys_usb_root=self.sys_usb_root,
            use_libusb=self.use_libusb,
        )

    def _sample_rss(self, extra_pids: Sequence[int] = ()) -> Dict[str, Any]:
        if self._rss_fn is not None:
            return self._rss_fn(extra_pids)
        return sample_pipeline_rss(extra_pids=extra_pids)

    def _write_status(self, devices: Optional[List[Dict[str, Any]]] = None, extra: Optional[Dict[str, Any]] = None) -> None:
        payload: Dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "state": self.state,
            "reason": self.reason,
            "mode": self.mode,
            "freq_hz": self.freq_hz,
            "frames_captured": self.frames_captured,
            "disconnect_count": self.disconnect_count,
            "consecutive_failures": self.consecutive_failures,
            "output_file": str(self.active_output_file) if self.active_output_file else None,
            "total_rss_mb": self.last_rss_mb,
            "rss_budget_mb": RSS_BUDGET_MB,
            "devices_present": len(devices) if devices is not None else 0,
        }
        if extra:
            payload.update(extra)
        _atomic_write_json(self.status_file, payload)

    def _log_event(self, event_type: str, detail: str, extra: Optional[Dict[str, Any]] = None) -> None:
        rec: Dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "event": event_type,
            "mode": self.mode,
            "detail": detail,
        }
        if extra:
            rec.update(extra)
        _append_jsonl(self.events_file, rec)

    def _preflight(self) -> Tuple[bool, str, List[Dict[str, Any]], Optional[str]]:
        devices, env_checks = self._discover()
        if not devices:
            dev_usb = (env_checks or {}).get("dev_bus_usb") or {}
            sysfs_usb = (env_checks or {}).get("sysfs_usb") or {}
            if dev_usb.get("exists") is False or dev_usb.get("is_dir") is False:
                return False, "USB_FS_MISSING:/dev/bus/usb", [], None
            if dev_usb.get("accessible") is False or (
                not sysfs_usb.get("visible") and dev_usb.get("inaccessible_nodes", 0) > 0
            ):
                return False, "USB_PERMISSION_DENIED:/dev/bus/usb", [], None
            return False, "NO_DONGLE_ATTACHED", [], None

        if self.device_index < 0 or self.device_index >= len(devices):
            return False, f"DEVICE_INDEX_{self.device_index}_UNAVAILABLE", devices, None

        target = devices[self.device_index]
        if target.get("devnode") and (not target.get("devnode_readable") or not target.get("devnode_writable")):
            return False, f"USB_PERMISSION_DENIED:{target.get('devnode')}", devices, None

        binary = find_capture_binary(self.mode, self.explicit_binary)
        if not binary:
            return False, f"BINARY_NOT_FOUND:{self.mode}", devices, None

        rss = self._sample_rss()
        self.last_rss_mb = rss.get("total_rss_mb")
        if self.last_rss_mb is not None and self.last_rss_mb >= self.rss_ceiling_mb:
            return False, f"RSS_BUDGET_EXCEEDED:{self.last_rss_mb}MB", devices, None

        return True, "READY", devices, binary

    def _open_capture_output_path(self) -> Path:
        ts_slug = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        self.out_dir.mkdir(parents=True, exist_ok=True)
        return self.out_dir / f"capture_{self.mode}_{ts_slug}.jsonl"

    def _list_prior_capture_files(self, active_output_path: Path) -> List[Path]:
        if not self.out_dir.is_dir():
            return []
        active_name = active_output_path.name
        active_backup_prefix = f"{active_name}."
        candidates: List[Tuple[Tuple[int, str, int], Path]] = []
        for path in self.out_dir.glob(f"capture_{self.mode}_*.jsonl*"):
            if path.name == active_name or path.name.startswith(active_backup_prefix):
                continue
            try:
                st = path.stat()
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            candidates.append((_capture_file_sort_key(path, st.st_mtime_ns), path))
        candidates.sort(key=lambda item: item[0])
        return [path for _, path in candidates]

    def _prune_prior_capture_files(self, active_output_path: Path, active_bytes: int) -> bool:
        """Delete oldest prior session files until total mode bytes <= max_output_bytes.

        Returns True if any prior capture files still remain on disk.
        """
        prior_files = self._list_prior_capture_files(active_output_path)
        if not prior_files:
            return False

        sized_prior: List[Tuple[Path, int]] = []
        total_bytes = max(0, int(active_bytes))
        for path in prior_files:
            try:
                size = path.stat().st_size
            except OSError:
                continue
            sized_prior.append((path, size))
            total_bytes += size

        remaining = len(sized_prior)
        for path, size in sized_prior:
            if total_bytes <= self.max_output_bytes:
                break
            try:
                path.unlink()
            except OSError:
                pass
            total_bytes -= size
            remaining -= 1

        return remaining > 0

    def _parse_line(self, line: str) -> Optional[Dict[str, Any]]:
        if self.mode == "ism433":
            return parse_ism433_line(line)
        return parse_adsb1090_avr_line(line)

    def _run_capture_session(self, binary: str, devices: List[Dict[str, Any]], max_runtime_sec: Optional[float] = None) -> Tuple[str, str]:
        """Run one capture session until disconnect, error, RSS ceiling, or stop."""
        cmd = build_capture_command(
            mode=self.mode,
            binary=binary,
            device_index=self.device_index,
            freq_hz=self.freq_hz,
            gain=self.gain,
        )
        session_start = time.monotonic()
        last_rss_check = session_start
        stderr_tail: List[str] = []

        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except OSError as exc:
            return "ERROR", f"failed to launch {binary}: {exc}"

        self.active_proc = proc
        self.state = STATE_CAPTURING
        self.reason = "LIVE"
        output_path = self._open_capture_output_path()
        self.active_output_file = output_path
        output_writer = RotatingJsonlWriter(
            output_path,
            max_total_bytes=self.max_output_bytes,
            backup_count=DEFAULT_JSONL_BACKUPS,
        )
        has_prior_files = self._prune_prior_capture_files(
            output_path, output_writer.total_bytes()
        )
        self._write_status(devices=devices, extra={"pid": proc.pid, "cmd": cmd})

        exit_reason = "PROCESS_EXITED"
        exit_detail = ""
        stream_map: Dict[int, Tuple[str, Any, bytearray]] = {}
        for kind, fh in (("stdout", proc.stdout), ("stderr", proc.stderr)):
            if fh is not None:
                fd = fh.fileno()
                os.set_blocking(fd, False)
                stream_map[fd] = (kind, fh, bytearray())

        def _handle_stdout_line(line: str) -> None:
            nonlocal has_prior_files
            rec = self._parse_line(line)
            if rec is not None:
                output_writer.append(rec)
                self.frames_captured += 1
                if has_prior_files:
                    has_prior_files = self._prune_prior_capture_files(
                        output_path, output_writer.total_bytes()
                    )

        def _handle_stderr_line(line: str) -> bool:
            nonlocal exit_reason, exit_detail
            stripped = line.strip()
            if stripped:
                stderr_tail.append(stripped)
                if len(stderr_tail) > 20:
                    del stderr_tail[:-20]
                if _DISCONNECT_PATTERNS.search(stripped):
                    exit_reason = "USB_DISCONNECT"
                    exit_detail = stripped
                    return True
            return False

        def _dispatch_line(kind: str, line: str) -> bool:
            if kind == "stdout":
                _handle_stdout_line(line)
                return False
            return _handle_stderr_line(line)

        def _close_stream(fd: int) -> None:
            entry = stream_map.pop(fd, None)
            if entry is not None:
                _, fh, _ = entry
                try:
                    fh.close()
                except OSError:
                    pass

        def _drain_stream(fd: int, force_flush: bool = False) -> Tuple[bool, bool]:
            entry = stream_map.get(fd)
            if entry is None:
                return True, False
            kind, _, buf = entry
            eof = False
            disconnect_hit = False
            while True:
                try:
                    chunk = os.read(fd, 8192)
                except InterruptedError:
                    continue
                except BlockingIOError:
                    break
                except OSError:
                    eof = True
                    break

                if chunk == b"":
                    eof = True
                    break

                buf.extend(chunk)
                while True:
                    nl = buf.find(b"\n")
                    if nl == -1:
                        break
                    line_bytes = bytes(buf[:nl]).rstrip(b"\r")
                    del buf[: nl + 1]
                    if _dispatch_line(kind, line_bytes.decode("utf-8", errors="replace")):
                        disconnect_hit = True
                        break

                if disconnect_hit:
                    break

                while len(buf) > _MAX_LINE_BYTES:
                    part = bytes(buf[:_MAX_LINE_BYTES]).rstrip(b"\r")
                    del buf[:_MAX_LINE_BYTES]
                    if _dispatch_line(kind, part.decode("utf-8", errors="replace")):
                        disconnect_hit = True
                        break

                if disconnect_hit:
                    break

            if eof or force_flush:
                if buf and not disconnect_hit:
                    trailing = bytes(buf).rstrip(b"\r").decode("utf-8", errors="replace")
                    buf.clear()
                    if _dispatch_line(kind, trailing):
                        disconnect_hit = True
                if eof or force_flush:
                    _close_stream(fd)

            return eof, disconnect_hit

        try:
            while not self.stop_requested:
                now = time.monotonic()
                if max_runtime_sec is not None and (now - session_start) >= max_runtime_sec:
                    exit_reason = "STOPPED"
                    exit_detail = "max runtime reached"
                    break

                if (now - last_rss_check) >= self.rss_check_interval_sec:
                    last_rss_check = now
                    rss = self._sample_rss(extra_pids=[proc.pid])
                    self.last_rss_mb = rss.get("total_rss_mb")
                    if self.last_rss_mb is not None and self.last_rss_mb >= self.rss_ceiling_mb:
                        exit_reason = "RSS_BUDGET_EXCEEDED"
                        exit_detail = f"combined RSS {self.last_rss_mb} MB >= ceiling {self.rss_ceiling_mb} MB"
                        break
                    self._write_status(devices=devices, extra={"pid": proc.pid})

                if stream_map:
                    wait_t = 0.25
                    if max_runtime_sec is not None:
                        wait_t = min(wait_t, max(0.01, max_runtime_sec - (now - session_start)))
                    read_fds = list(stream_map.keys())
                    wake_r = self._wake_r
                    if wake_r is not None:
                        read_fds.append(wake_r)
                    try:
                        ready, _, _ = select.select(read_fds, [], [], wait_t)
                    except (InterruptedError, ValueError, OSError):
                        ready = []
                    for fd in ready:
                        if wake_r is not None and fd == wake_r:
                            self._drain_wakeup_pipe()
                            break
                        if fd not in stream_map:
                            continue
                        _, disconnect_hit = _drain_stream(fd)
                        if disconnect_hit:
                            break
                elif proc.poll() is None:
                    self._wait_interruptible(0.05)

                if self.stop_requested:
                    exit_reason = "STOPPED"
                    exit_detail = "stop requested"
                    break

                if exit_reason == "USB_DISCONNECT":
                    break

                if proc.poll() is not None:
                    # Drain any remaining buffered bytes after process exit
                    for fd in list(stream_map.keys()):
                        _drain_stream(fd, force_flush=True)
                    if exit_reason != "USB_DISCONNECT":
                        rc = proc.returncode
                        exit_reason = "USB_DISCONNECT" if rc != 0 else "PROCESS_EXITED"
                        exit_detail = f"exit_code={rc}" + (f" stderr={stderr_tail[-1]}" if stderr_tail else "")
                    break
        finally:
            for fd in list(stream_map.keys()):
                _close_stream(fd)
            _reap_subprocess_cleanly(proc)
            self.active_proc = None

        elapsed = time.monotonic() - session_start
        if elapsed >= self.stability_reset_sec and exit_reason == "STOPPED":
            self.consecutive_failures = 0

        return exit_reason, exit_detail

    def run(
        self,
        once: bool = False,
        max_cycles: Optional[int] = None,
        max_session_sec: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Main self-healing supervision loop guarded by non-blocking flock."""
        lock = LabInstanceLock(self.lock_file)
        lock_res = lock.try_acquire()
        if not lock_res.acquired:
            self.state = STATE_STANDBY
            self.reason = lock_res.reason
            return {
                "state": self.state,
                "reason": self.reason,
                "mode": self.mode,
                "frames_captured": 0,
                "disconnect_count": 0,
                "backoff_history": [],
                "output_file": None,
                "status_file": str(self.status_file),
                "lock_file": str(self.lock_file),
                "owner_pid": lock_res.owner_pid,
            }

        cycles = 0
        wake_r, wake_w = os.pipe()
        try:
            os.set_blocking(wake_r, False)
            os.set_blocking(wake_w, False)
        except OSError:
            os.close(wake_r)
            os.close(wake_w)
            lock.release()
            raise
        self._wake_r = wake_r
        self._wake_w = wake_w
        try:
            while not self.stop_requested:
                cycles += 1
                ok, reason, devices, binary = self._preflight()
                if not ok:
                    self.state = STATE_STANDBY
                    self.reason = reason
                    self._write_status(devices=devices)
                    if once or (max_cycles is not None and cycles >= max_cycles):
                        break
                    self._wait_interruptible(self.poll_interval_sec)
                    continue

                assert binary is not None
                session_start = time.monotonic()
                exit_reason, exit_detail = self._run_capture_session(
                    binary=binary,
                    devices=devices,
                    max_runtime_sec=max_session_sec,
                )
                session_elapsed = time.monotonic() - session_start

                if self.stop_requested or exit_reason == "STOPPED":
                    self.state = STATE_STANDBY
                    self.reason = "STOPPED"
                    self._write_status(devices=devices)
                    break

                if exit_reason == "RSS_BUDGET_EXCEEDED":
                    self.state = STATE_STANDBY
                    if self.last_rss_mb is not None:
                        self.reason = f"RSS_BUDGET_EXCEEDED:{self.last_rss_mb}MB"
                    else:
                        self.reason = "RSS_BUDGET_EXCEEDED"
                    self._log_event(
                        event_type="rss_budget_exceeded",
                        detail=exit_detail,
                        extra={
                            "total_rss_mb": self.last_rss_mb,
                            "rss_ceiling_mb": self.rss_ceiling_mb,
                        },
                    )
                    self._write_status(devices=devices)
                    break

                if session_elapsed >= self.stability_reset_sec:
                    self.consecutive_failures = 0

                self.consecutive_failures += 1
                if exit_reason == "USB_DISCONNECT":
                    self.disconnect_count += 1

                delay = compute_backoff_delay(
                    self.consecutive_failures,
                    base_sec=self.backoff_base_sec,
                    cap_sec=self.backoff_cap_sec,
                )
                self.backoff_history.append(delay)
                self.state = STATE_STANDBY
                self.reason = f"{exit_reason}:{STATE_RECOVERING}"
                self._log_event(
                    event_type=exit_reason.lower(),
                    detail=exit_detail,
                    extra={
                        "consecutive_failures": self.consecutive_failures,
                        "backoff_sec": delay,
                    },
                )
                self._write_status(
                    devices=[],
                    extra={"last_disconnect": exit_detail, "next_retry_sec": delay},
                )

                if once or (max_cycles is not None and cycles >= max_cycles):
                    break

                self._wait_interruptible(delay)
        finally:
            self._close_wakeup_pipe()
            lock.release()

        return {
            "state": self.state,
            "reason": self.reason,
            "mode": self.mode,
            "frames_captured": self.frames_captured,
            "disconnect_count": self.disconnect_count,
            "backoff_history": list(self.backoff_history),
            "output_file": str(self.active_output_file) if self.active_output_file else None,
            "status_file": str(self.status_file),
        }


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Offline real-signal RTL-SDR capture runner (433 MHz ISM / 1090 MHz ADS-B)."
    )
    p.add_argument(
        "--mode",
        choices=("ism433", "adsb1090"),
        default="ism433",
        help="Capture mode: ism433 (rtl_433) or adsb1090 (dump1090/readsb).",
    )
    p.add_argument(
        "--freq",
        type=int,
        default=None,
        help="Center frequency in Hz (defaults: 433920000 for ism433, 1090000000 for adsb1090).",
    )
    p.add_argument(
        "--gain",
        default=None,
        help="Optional tuner gain value passed to rtl_433/dump1090.",
    )
    p.add_argument(
        "--device-index",
        type=int,
        default=0,
        help="RTL-SDR device index (default: 0).",
    )
    p.add_argument(
        "--binary",
        default=None,
        help="Optional explicit path to local rtl_433 or dump1090 binary.",
    )
    p.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help="Output directory for timestamped JSONL and status.json.",
    )
    p.add_argument(
        "--lock-file",
        type=Path,
        default=None,
        help="Optional non-blocking flock single-instance lockfile (default: <out-dir>/rtl_sdr_capture.lock).",
    )
    p.add_argument(
        "--once",
        action="store_true",
        help="Run a single check/session and exit cleanly (useful for smoke checks).",
    )
    p.add_argument(
        "--duration",
        type=float,
        default=None,
        help="Optional maximum capture session duration in seconds.",
    )
    p.add_argument(
        "--poll-interval",
        type=float,
        default=5.0,
        help="Hot-plug wait interval in seconds while in STANDBY (default: 5.0).",
    )
    p.add_argument(
        "--backoff-base",
        type=float,
        default=2.0,
        help="Initial exponential backoff delay in seconds on disconnect (default: 2.0).",
    )
    p.add_argument(
        "--backoff-cap",
        type=float,
        default=60.0,
        help="Maximum capped exponential backoff delay in seconds (default: 60.0).",
    )
    p.add_argument(
        "--rss-limit-mb",
        type=float,
        default=DEFAULT_RSS_CEILING_MB,
        help=f"Combined production+lab RSS ceiling in MB (default: {DEFAULT_RSS_CEILING_MB}).",
    )
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    runner = RtlCaptureRunner(
        mode=args.mode,
        out_dir=args.out_dir,
        device_index=args.device_index,
        freq_hz=args.freq,
        gain=args.gain,
        binary=args.binary,
        poll_interval_sec=args.poll_interval,
        backoff_base_sec=args.backoff_base,
        backoff_cap_sec=args.backoff_cap,
        rss_ceiling_mb=args.rss_limit_mb,
        lock_file=args.lock_file,
    )

    def _handle_sig(_signum: int, _frame: Any) -> None:
        runner.request_stop()

    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    summary = runner.run(once=args.once, max_session_sec=args.duration)
    print(
        f"[RTL-LAB CAPTURE] state={summary['state']} reason={summary['reason']} "
        f"mode={summary['mode']} frames={summary['frames_captured']} "
        f"disconnects={summary['disconnect_count']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
