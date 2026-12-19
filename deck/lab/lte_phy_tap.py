#!/usr/bin/env python3
# lte_phy_tap.py — Opt-in lab worker for lossless real-time LTE PHY (0xB112)
# and RRC-OTA (0xB0C0) capture from the read-only lte_watch DIAG fanout socket.
#
# Guardrails:
#   - ZERO-MOCK: never generates synthetic RSSI/RSRP/RSRQ; emits STANDBY when
#     the tap socket is unavailable, disconnected, or silent past timeout.
#   - OFFLINE-FIRST: strictly local AF_UNIX socket, local size-capped JSONL store.
#   - SELF-HEALING: reconnects cleanly across lte_watch restarts and QCSuper
#     600s rotations without leaking sockets or crashing.
#   - PRODUCTION ISOLATION: opt-in lab worker; never writes to /dev/diag,
#     rf.db, deck_server, or deck_watchdog.sh.
import argparse
import json
import os
import signal
import socket
import struct
import sys
import time

_LAB_DIR = os.path.dirname(os.path.abspath(__file__))
_DECK_DIR = os.path.dirname(_LAB_DIR)
if _DECK_DIR not in sys.path:
    sys.path.insert(0, _DECK_DIR)

try:
    from deck.lab.runtime import (
        LabInstanceLock,
        STANDBY_LOCK_CONTENDED,
        lab_runtime_path,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    if _LAB_DIR not in sys.path:
        sys.path.insert(0, _LAB_DIR)
    from runtime import (  # type: ignore
        LabInstanceLock,
        STANDBY_LOCK_CONTENDED,
        lab_runtime_path,
    )

import lte_decode  # reuse qc_ts, parse_ext, CH_NAMES, LOG_PHY_SERING, LOG_RRC_OTA

DIAG_LOG_F = 16
DIAG_MULTI_RADIO_CMD_F = 152

LOG_RRC_OTA = lte_decode.LOG_RRC_OTA          # 0xB0C0
LOG_PHY_SERING = lte_decode.LOG_PHY_SERING    # 0xB112
PHY_RSSI_OFF = lte_decode.PHY_RSSI_OFF        # 17 (field-verified)
PHY_RSSI2_OFF = 22                            # uncertified plausible 2nd antenna

DEFAULT_TAP_SOCK = "/run/lte_watch/diag_tap.sock"
DEFAULT_OUT_DIR = str(lab_runtime_path("lte_phy_tap", "phy_tap"))
DEFAULT_STATE_FILE = str(lab_runtime_path("lte_phy_tap", "lte_phy_tap_state.json"))
DEFAULT_LOCKFILE = str(lab_runtime_path("lte_phy_tap", "lte_phy_tap.lock"))
DEFAULT_SIDECAR_FILE = "/data/local/tmp/rf_state.json"
DEFAULT_CAP_BYTES = 50 * 1024 * 1024          # 50 MB hard cap for lab JSONL store
DEFAULT_MAX_FILE_BYTES = 5 * 1024 * 1024      # 5 MB per JSONL rotation file
DEFAULT_SILENCE_TIMEOUT_S = 15.0
DEFAULT_BACKOFF_MIN_S = 1.0
DEFAULT_BACKOFF_MAX_S = 30.0
USER_SPACE_DATA_TYPE = 0x00000020
_USER_SPACE_DATA_HDR = struct.pack("<I", USER_SPACE_DATA_TYPE)

_ESCAPE_BYTE = 0x7D
_TRAILER_BYTE = 0x7E
_TRAILER_BYTES = b"\x7e"
_MAX_HDLC_BUF = 256 * 1024
_MAX_CONTAINER_BUF = 256 * 1024

# Precomputed reflected CCITT CRC-16/X-25 table (poly 0x8408, init 0xFFFF, xorOut 0xFFFF).
# Matches QCSuper's crcmod.mkCrcFun(0x11021, initCrc=0, xorOut=0xFFFF).
def _build_crc16_table():
    tbl = []
    for i in range(256):
        crc = i
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ 0x8408
            else:
                crc >>= 1
        tbl.append(crc)
    return tuple(tbl)


_CRC16_TABLE = _build_crc16_table()


def crc16_x25(data):
    crc = 0xFFFF
    tbl = _CRC16_TABLE
    for b in data:
        crc = (crc >> 8) ^ tbl[(crc ^ b) & 0xFF]
    return crc ^ 0xFFFF


def hdlc_unescape(frame):
    out = bytearray()
    i = 0
    n = len(frame)
    while i < n:
        b = frame[i]
        if b == _ESCAPE_BYTE:
            if i + 1 >= n:
                return None
            out.append(frame[i + 1] ^ 0x20)
            i += 2
        else:
            out.append(b)
            i += 1
    return bytes(out)


def hdlc_encapsulate(payload):
    """Encapsulate raw DIAG payload with CRC-16/X-25, HDLC escaping, and 0x7e trailer."""
    raw = payload + struct.pack("<H", crc16_x25(payload))
    out = bytearray()
    for b in raw:
        if b == _ESCAPE_BYTE or b == _TRAILER_BYTE:
            out.append(_ESCAPE_BYTE)
            out.append(b ^ 0x20)
        else:
            out.append(b)
    out.append(_TRAILER_BYTE)
    return bytes(out)


def unwrap_user_space_containers(chunk):
    """Unwrap one or more [0x20][nb_msgs]{[msg_len][hdlc_frame]...} containers.
    Returns (unwrapped_bytes, container_count) if chunk consists strictly of
    valid USER_SPACE_DATA_TYPE containers, or (None, 0) otherwise.
    """
    n = len(chunk)
    if n < 12:
        return None, 0
    off = 0
    out = []
    containers = 0
    while off < n:
        if off + 8 > n:
            return None, 0
        dtype, nb_msgs = struct.unpack_from("<II", chunk, off)
        if dtype != USER_SPACE_DATA_TYPE or nb_msgs == 0 or nb_msgs > 4096:
            return None, 0
        off += 8
        for _ in range(nb_msgs):
            if off + 4 > n:
                return None, 0
            msg_len = struct.unpack_from("<I", chunk, off)[0]
            off += 4
            if msg_len == 0 or off + msg_len > n:
                return None, 0
            out.append(chunk[off : off + msg_len])
            off += msg_len
        containers += 1
    return b"".join(out), containers


class UserSpaceContainerUnwrapper:
    """Defensive streaming unwrapper for Qualcomm USER_SPACE_DATA_TYPE (0x20) containers.

    Passes pure HDLC streams through immediately with zero buffering delay, while
    unwrapping single-message, multi-message, coalesced, or split 0x20 containers
    before HdlcDeframer.
    """

    def __init__(self, max_buf=_MAX_CONTAINER_BUF):
        self._buf = bytearray()
        self._max_buf = max_buf
        self.containers_unwrapped = 0

    def reset(self):
        self._buf.clear()

    def feed(self, chunk):
        if not chunk:
            return b""
        if not self._buf:
            # Fast path: complete container(s) in a single read
            unwrapped, count = unwrap_user_space_containers(chunk)
            if unwrapped is not None:
                self.containers_unwrapped += count
                return unwrapped
            # Fast path: pure HDLC stream (does not begin with 0x20 LE header prefix)
            prefix_len = min(len(chunk), 4)
            if chunk[:prefix_len] != _USER_SPACE_DATA_HDR[:prefix_len]:
                return chunk

        self._buf.extend(chunk)
        if len(self._buf) > self._max_buf:
            raw = bytes(self._buf)
            self._buf.clear()
            return raw

        out = bytearray()
        while self._buf:
            n = len(self._buf)
            if n < 4:
                if bytes(self._buf) == _USER_SPACE_DATA_HDR[:n]:
                    break
                out.extend(self._buf)
                self._buf.clear()
                break
            if bytes(self._buf[:4]) != _USER_SPACE_DATA_HDR:
                out.extend(self._buf)
                self._buf.clear()
                break
            if n < 8:
                break
            nb_msgs = struct.unpack_from("<I", self._buf, 4)[0]
            if nb_msgs == 0 or nb_msgs > 4096:
                out.extend(self._buf)
                self._buf.clear()
                break
            off = 8
            msgs = []
            need_more = False
            invalid = False
            for _ in range(nb_msgs):
                if off + 4 > n:
                    need_more = True
                    break
                msg_len = struct.unpack_from("<I", self._buf, off)[0]
                off += 4
                if msg_len == 0 or msg_len > self._max_buf:
                    invalid = True
                    break
                if off + msg_len > n:
                    need_more = True
                    break
                msgs.append(bytes(self._buf[off : off + msg_len]))
                off += msg_len
            if invalid:
                out.extend(self._buf)
                self._buf.clear()
                break
            if need_more:
                break
            for m in msgs:
                out.extend(m)
            del self._buf[:off]
            self.containers_unwrapped += 1
        return bytes(out)


class HdlcDeframer:
    """Streaming Qualcomm DIAG pseudo-HDLC deframer."""

    def __init__(self, max_buf=_MAX_HDLC_BUF):
        self._buf = bytearray()
        self._max_buf = max_buf
        self.invalid_frames = 0

    def reset(self):
        self._buf.clear()

    def feed(self, chunk):
        if not chunk:
            return []
        self._buf.extend(chunk)
        if len(self._buf) > self._max_buf:
            # Drop stale prefix up to last trailer to bound memory on corrupt streams
            last_tr = self._buf.rfind(_TRAILER_BYTES)
            if last_tr >= 0:
                del self._buf[: last_tr + 1]
            else:
                self._buf.clear()
            self.invalid_frames += 1

        frames = []
        while True:
            idx = self._buf.find(_TRAILER_BYTES)
            if idx < 0:
                break
            raw = bytes(self._buf[:idx])
            del self._buf[: idx + 1]
            if not raw:
                continue
            unesc = hdlc_unescape(raw)
            if unesc is None or len(unesc) < 3:
                self.invalid_frames += 1
                continue
            body = unesc[:-2]
            expected_crc = struct.unpack("<H", unesc[-2:])[0]
            if crc16_x25(body) != expected_crc:
                self.invalid_frames += 1
                continue
            frames.append(body)
        return frames


def _i8(val):
    return val - 256 if val >= 128 else val


def unpack_diag_log(unframed_packet):
    """Extract (log_type, qc_ts_raw, log_payload) from an unframed DIAG packet, or None."""
    if not unframed_packet:
        return None
    pkt = unframed_packet
    # Handle DIAG_MULTI_RADIO_CMD_F wrapper (matches QCSuper _base_input.py)
    depth = 0
    while pkt and pkt[0] == DIAG_MULTI_RADIO_CMD_F and depth < 4:
        if len(pkt) <= 8:
            return None
        pkt = pkt[8:]
        depth += 1
    if not pkt or pkt[0] != DIAG_LOG_F:
        return None
    # Outer header: <BH (3 bytes) + inner DLF header: <HHQ (12 bytes)
    if len(pkt) < 1 + 3 + 12:
        return None
    inner = pkt[4:]
    log_inner_len, log_type, log_time = struct.unpack_from("<HHQ", inner, 0)
    if log_inner_len < 12:
        return None
    payload_end = min(len(inner), log_inner_len)
    log_payload = inner[12:payload_end]
    return log_type, log_time, log_payload


def decode_log_record(log_type, qc_ts_raw, log_payload, rx_ts=None, sim="ABSENT"):
    """Decode 0xB112 or 0xB0C0 log packet into a lossless JSON-serializable dict, or None."""
    now = time.time() if rx_ts is None else rx_ts
    try:
        qts = lte_decode.qc_ts(qc_ts_raw)
    except Exception:
        qts = None

    if log_type == LOG_PHY_SERING:
        if len(log_payload) < PHY_RSSI_OFF + 1:
            return None
        r0 = _i8(log_payload[PHY_RSSI_OFF])
        rssi_ant0 = r0 if -140 <= r0 <= -20 else None
        rssi_ant1 = None
        if len(log_payload) >= PHY_RSSI2_OFF + 1:
            r1 = _i8(log_payload[PHY_RSSI2_OFF])
            if -140 <= r1 <= -20:
                rssi_ant1 = r1
        rsrp_reason = (
            "sim_absent_no_camping_no_0xb112_field_table"
            if sim != "READY"
            else "no_certified_0xb112_rsrp_rsrq_offset"
        )
        return {
            "type": "phy_0xb112",
            "log_code": "0xB112",
            "rx_ts": now,
            "qc_ts": qts,
            "qc_ts_raw": qc_ts_raw,
            "payload_len": len(log_payload),
            "rssi_ant0_dbm": rssi_ant0,
            "rssi_ant0_cert": "field_verified_off17",
            "rssi_ant1_uncertified_dbm": rssi_ant1,
            "rssi_ant1_cert": "uncertified_off22_plausible_second_antenna",
            "rsrp": None,
            "rsrq": None,
            "rsrp_rsrq_reason": rsrp_reason,
            "sim": sim,
        }

    if log_type == LOG_RRC_OTA:
        pr = lte_decode.parse_ext(log_payload)
        if not pr:
            return None
        phy, freq, sfn, chtype, body = pr
        return {
            "type": "rrc_ota_0xb0c0",
            "log_code": "0xB0C0",
            "rx_ts": now,
            "qc_ts": qts,
            "qc_ts_raw": qc_ts_raw,
            "pci": phy,
            "earfcn": freq,
            "sfn": sfn,
            "chtype": chtype,
            "ch": lte_decode.CH_NAMES.get(chtype, hex(chtype)),
            "msg_len": len(body),
            "msg_hex": body.hex(),
        }

    return None


class CappedJsonlWriter:
    """Size-capped rotating local JSONL writer with oldest-file eviction."""

    def __init__(self, out_dir, cap_bytes=DEFAULT_CAP_BYTES, max_file_bytes=DEFAULT_MAX_FILE_BYTES):
        self.out_dir = out_dir
        self.cap_bytes = max(1024, int(cap_bytes))
        self.max_file_bytes = max(512, min(int(max_file_bytes), self.cap_bytes))
        self._fh = None
        self._cur_path = None
        self._cur_bytes = 0
        self._seq = 0
        self.files_trimmed = 0
        os.makedirs(self.out_dir, exist_ok=True)

    def _open_new_file(self):
        self.close()
        self._seq += 1
        ts = time.strftime("%Y%m%d_%H%M%S")
        name = "phy_tap_%s_%04d.jsonl" % (ts, self._seq)
        self._cur_path = os.path.join(self.out_dir, name)
        self._fh = open(self._cur_path, "a", encoding="utf-8")
        self._cur_bytes = 0

    def write(self, rec):
        line = json.dumps(rec, separators=(",", ":"), sort_keys=True) + "\n"
        encoded_len = len(line.encode("utf-8"))
        if self._fh is None or (self._cur_bytes > 0 and self._cur_bytes + encoded_len > self.max_file_bytes):
            self._open_new_file()
        self._fh.write(line)
        self._fh.flush()
        self._cur_bytes += encoded_len
        self.trim()

    def _dir_files(self):
        try:
            names = sorted(f for f in os.listdir(self.out_dir) if f.endswith(".jsonl"))
        except OSError:
            return []
        return [os.path.join(self.out_dir, f) for f in names]

    def total_bytes(self):
        tot = 0
        for p in self._dir_files():
            try:
                tot += os.path.getsize(p)
            except OSError:
                pass
        return tot

    def trim(self):
        while self.total_bytes() > self.cap_bytes:
            files = self._dir_files()
            # Prefer trimming closed older files first
            candidates = [p for p in files if p != self._cur_path]
            if not candidates:
                break
            try:
                os.unlink(candidates[0])
                self.files_trimmed += 1
            except OSError:
                break

    def close(self):
        if self._fh is not None:
            try:
                self._fh.close()
            except Exception:
                pass
            self._fh = None
            self._cur_path = None
            self._cur_bytes = 0


def read_sim_state(sidecar_path=DEFAULT_SIDECAR_FILE):
    try:
        with open(sidecar_path, "r", encoding="utf-8") as f:
            return json.load(f).get("sim", "UNKNOWN")
    except Exception:
        return "ABSENT"


class LtePhyTapWorker:
    """Self-healing read-only DIAG tap consumer for deck/lab/."""

    def __init__(
        self,
        tap_sock=DEFAULT_TAP_SOCK,
        out_dir=DEFAULT_OUT_DIR,
        state_file=DEFAULT_STATE_FILE,
        sidecar_file=DEFAULT_SIDECAR_FILE,
        cap_bytes=DEFAULT_CAP_BYTES,
        max_file_bytes=DEFAULT_MAX_FILE_BYTES,
        silence_timeout_s=DEFAULT_SILENCE_TIMEOUT_S,
        backoff_min_s=DEFAULT_BACKOFF_MIN_S,
        backoff_max_s=DEFAULT_BACKOFF_MAX_S,
    ):
        if (
            not isinstance(tap_sock, str)
            or not tap_sock.startswith("/")
            or ":" in tap_sock
            or "\x00" in tap_sock
        ):
            raise ValueError(
                "OFFLINE-FIRST violation: tap_sock must be a local AF_UNIX path, got %r"
                % (tap_sock,)
            )
        self.tap_sock = tap_sock
        self.out_dir = out_dir
        self.state_file = state_file
        self.sidecar_file = sidecar_file
        self.silence_timeout_s = max(0.05, float(silence_timeout_s))
        self.backoff_min_s = max(0.01, float(backoff_min_s))
        self.backoff_max_s = max(self.backoff_min_s, float(backoff_max_s))

        self.writer = CappedJsonlWriter(out_dir, cap_bytes=cap_bytes, max_file_bytes=max_file_bytes)
        self.unwrapper = UserSpaceContainerUnwrapper()
        self.deframer = HdlcDeframer()
        self._stop_flag = False
        self._sock = None
        self.state = {
            "status": "STANDBY",
            "reason": "initializing",
            "ts": time.time(),
            "tap_sock": self.tap_sock,
            "connected": False,
            "frames_total": 0,
            "frames_0xb112": 0,
            "frames_0xb0c0": 0,
            "invalid_frames": 0,
            "containers_unwrapped": 0,
            "bytes_rx": 0,
            "last_frame_ts": None,
            "last_qc_ts": None,
            "sim": read_sim_state(self.sidecar_file),
            "files_trimmed": 0,
            "reconnects": 0,
        }

    def stop(self):
        self._stop_flag = True
        sock = self._sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                sock.close()
            except Exception:
                pass

    def write_state(self, status=None, reason=None):
        if status is not None:
            self.state["status"] = status
        if reason is not None:
            self.state["reason"] = reason
        self.state["ts"] = time.time()
        self.state["invalid_frames"] = self.deframer.invalid_frames
        self.state["containers_unwrapped"] = self.unwrapper.containers_unwrapped
        self.state["files_trimmed"] = self.writer.files_trimmed
        self.state["sim"] = read_sim_state(self.sidecar_file)
        parent = os.path.dirname(self.state_file)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = self.state_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.state, f, sort_keys=True)
        os.replace(tmp, self.state_file)

    def _sleep_interruptible(self, seconds):
        deadline = time.monotonic() + seconds
        while not self._stop_flag:
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            time.sleep(min(0.1, rem))

    def _consume_socket(self, sock):
        self.unwrapper.reset()
        self.deframer.reset()
        self.state["connected"] = True
        last_activity = time.monotonic()
        last_state_flush = time.monotonic()
        recv_timeout = min(0.5, self.silence_timeout_s / 2.0)
        sock.settimeout(recv_timeout)
        # Connected, awaiting first live frame: remain STANDBY until a live frame arrives
        self.write_state("STANDBY", "awaiting_live_frames")

        while not self._stop_flag:
            try:
                chunk = sock.recv(65536)
            except socket.timeout:
                now_m = time.monotonic()
                if now_m - last_activity >= self.silence_timeout_s:
                    if self.state["status"] != "STANDBY" or self.state["reason"] != "tap_silent_timeout":
                        self.write_state("STANDBY", "tap_silent_timeout")
                        last_state_flush = now_m
                elif now_m - last_state_flush >= 2.0:
                    self.write_state()
                    last_state_flush = now_m
                continue
            except OSError:
                break

            if not chunk:
                break

            rx_ts = time.time()
            self.state["bytes_rx"] += len(chunk)
            hdlc_bytes = self.unwrapper.feed(chunk)
            frames = self.deframer.feed(hdlc_bytes)
            sim = read_sim_state(self.sidecar_file)
            got_target_frame = False
            for unframed in frames:
                unpacked = unpack_diag_log(unframed)
                if unpacked is None:
                    continue
                log_type, qc_ts_raw, log_payload = unpacked
                rec = decode_log_record(log_type, qc_ts_raw, log_payload, rx_ts=rx_ts, sim=sim)
                if rec is None:
                    continue
                self.writer.write(rec)
                self.state["frames_total"] += 1
                if log_type == LOG_PHY_SERING:
                    self.state["frames_0xb112"] += 1
                elif log_type == LOG_RRC_OTA:
                    self.state["frames_0xb0c0"] += 1
                self.state["last_frame_ts"] = rx_ts
                self.state["last_qc_ts"] = rec.get("qc_ts")
                got_target_frame = True

            now_m = time.monotonic()
            if got_target_frame:
                last_activity = now_m
                if self.state["status"] != "LIVE" or now_m - last_state_flush >= 1.0:
                    self.write_state("LIVE", "streaming")
                    last_state_flush = now_m
            elif now_m - last_activity >= self.silence_timeout_s:
                if self.state["status"] != "STANDBY" or self.state["reason"] != "tap_silent_timeout":
                    self.write_state("STANDBY", "tap_silent_timeout")
                    last_state_flush = now_m

    def run(self):
        backoff = self.backoff_min_s
        self.write_state("STANDBY", "connecting")
        try:
            while not self._stop_flag:
                sock = None
                try:
                    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    sock.settimeout(min(2.0, self.backoff_max_s))
                    sock.connect(self.tap_sock)
                    self._sock = sock
                    backoff = self.backoff_min_s
                    self._consume_socket(sock)
                except OSError:
                    self.state["connected"] = False
                    self.write_state("STANDBY", "tap_unavailable")
                finally:
                    self._sock = None
                    if sock is not None:
                        try:
                            sock.close()
                        except Exception:
                            pass
                    if self.state["connected"]:
                        self.state["connected"] = False
                        self.write_state("STANDBY", "tap_disconnected")

                if self._stop_flag:
                    break
                self.state["reconnects"] += 1
                self._sleep_interruptible(backoff)
                backoff = min(self.backoff_max_s, backoff * 2.0)
        finally:
            self.writer.close()


def _env_int(name, default):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        v = int(raw, 10)
        return v if v > 0 else default
    except ValueError:
        return default


def _env_float(name, default):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        v = float(raw)
        return v if v > 0 else default
    except ValueError:
        return default


def main(argv=None):
    ap = argparse.ArgumentParser(description="Opt-in read-only LTE PHY/RRC-OTA DIAG tap worker")
    ap.add_argument("--sock", default=os.environ.get("LTE_DIAG_TAP_SOCK", DEFAULT_TAP_SOCK),
                    help="Root-only AF_UNIX DIAG tap socket path (default: /run/lte_watch/diag_tap.sock)")
    ap.add_argument("--out-dir", default=os.environ.get("LTE_LAB_DIR", DEFAULT_OUT_DIR),
                    help="Local size-capped JSONL output directory")
    ap.add_argument("--state-file", default=os.environ.get("LTE_LAB_STATE_FILE", DEFAULT_STATE_FILE),
                    help="Local lab status JSON file")
    ap.add_argument("--lockfile", default=os.environ.get("LTE_LAB_LOCKFILE", DEFAULT_LOCKFILE),
                    help="Non-blocking flock single-instance lockfile")
    ap.add_argument("--cap-bytes", type=int, default=_env_int("LTE_LAB_CAP_BYTES", DEFAULT_CAP_BYTES),
                    help="Maximum total bytes retained in --out-dir")
    ap.add_argument("--max-file-bytes", type=int,
                    default=_env_int("LTE_LAB_MAX_FILE_BYTES", DEFAULT_MAX_FILE_BYTES),
                    help="Maximum bytes per JSONL rotation file")
    ap.add_argument("--silence-timeout", type=float,
                    default=_env_float("LTE_LAB_SILENCE_TIMEOUT_S", DEFAULT_SILENCE_TIMEOUT_S),
                    help="Seconds of silence before transitioning to STANDBY")
    args = ap.parse_args(argv)

    lock = LabInstanceLock(args.lockfile)
    lock_res = lock.try_acquire()
    if not lock_res.acquired:
        print(
            f"[lte_phy_tap] status={lock_res.status} reason={lock_res.reason} "
            f"lock={args.lockfile} owner_pid={lock_res.owner_pid}",
            flush=True,
        )
        return 0

    worker = LtePhyTapWorker(
        tap_sock=args.sock,
        out_dir=args.out_dir,
        state_file=args.state_file,
        cap_bytes=args.cap_bytes,
        max_file_bytes=args.max_file_bytes,
        silence_timeout_s=args.silence_timeout,
    )

    def _handle_sig(_signum, _frame):
        worker.stop()

    old_sigint = signal.getsignal(signal.SIGINT)
    old_sigterm = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    try:
        worker.run()
    except KeyboardInterrupt:
        worker.stop()
    finally:
        signal.signal(signal.SIGINT, old_sigint)
        signal.signal(signal.SIGTERM, old_sigterm)
        lock.release()
    return 0


if __name__ == "__main__":
    sys.exit(main())
