#!/usr/bin/env python3
"""Isolated 1-2 Hz stationary Wi-Fi multipath motion & occupancy lab daemon.

Polls associated-link RSSI via wpa_supplicant SIGNAL_POLL over
/data/misc/wifi/sockets/wlan0 with self-healing ctypes bind-mount recovery and
falls back to reading /proc/net/wireless (never invoking dumpsys wifi).

Operating guarantees:
- ZERO-MOCK: Every reported RSSI, baseline, variance, and z-score is computed
  from live measured samples; absence of a live link reports STANDBY with an
  explicit reason code and null metrics.
- OFFLINE-FIRST: Uses only Python standard library with zero network calls.
- SELF-HEALING: Re-binds the supplicant socket mount on error, falls back to
  /proc/net/wireless, and automatically resets the EWMA warm-up window when
  Wi-Fi reconnects.
- ISOLATED: Writes only to deck/lab/wifi_motion_state.json and
  deck/lab/wifi_motion_events.jsonl; never touches rf.db or rf_collector.py.
"""

from __future__ import annotations

import argparse
import collections
import ctypes
import dataclasses
import json
import math
import os
import signal
import socket
import sys
import time
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

LAB_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_SOCK = "/data/misc/wifi/sockets/wlan0"
DEFAULT_PROC_WIRELESS = "/proc/net/wireless"
DEFAULT_IFACE = "wlan0"
DEFAULT_STATE_FILE = os.path.join(LAB_DIR, "wifi_motion_state.json")
DEFAULT_EVENTS_FILE = os.path.join(LAB_DIR, "wifi_motion_events.jsonl")

DEFAULT_POLL_HZ = 2.0
DEFAULT_WINDOW_S = 30.0
DEFAULT_SHORT_WINDOW_S = 10.0
DEFAULT_EWMA_ALPHA = 0.15
DEFAULT_WARMUP_SAMPLES = 6
DEFAULT_VARIANCE_THRESHOLD = 1.5
DEFAULT_Z_THRESHOLD = 2.5
DEFAULT_MIN_STD_DBM = 0.5
DEFAULT_MAX_EVENTS_BYTES = 5 * 1024 * 1024  # 5 MiB total cap
DEFAULT_BACKUP_COUNT = 1

MIN_VALID_RSSI_DBM = -120.0
MAX_VALID_RSSI_DBM = -1.0


def ensure_socks_mount() -> bool:
    """Self-healing bind of supplicant sockets into chroot (ctypes mount, no binary needed).

    Reuses the pattern from deck/rf_collector.py:L12-L21.
    Returns True if the mount call succeeded (or EBUSY), False otherwise.
    """
    try:
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        src = b"/data/misc/wifi/sockets"
        dst = b"/data/local/linux/data/misc/wifi/sockets"
        os.makedirs("/data/local/linux/data/misc/wifi/sockets", exist_ok=True)
        rc = libc.mount(src, dst, None, 4096, None)  # MS_BIND = 4096; EBUSY/EEXIST fine
        return rc == 0 or ctypes.get_errno() in (16, 17)
    except Exception:
        return False


def is_valid_rssi(value: Optional[float]) -> bool:
    """Return True if value is a physically plausible Wi-Fi RSSI in dBm."""
    if value is None or not math.isfinite(value):
        return False
    return MIN_VALID_RSSI_DBM <= value <= MAX_VALID_RSSI_DBM


def parse_signal_poll(raw: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Parse wpa_supplicant SIGNAL_POLL output into a measured reading dict.

    Returns (reading, None) on valid measured RSSI, or (None, reason_code).
    """
    if not raw or not raw.strip():
        return None, "WPA_EMPTY_REPLY"
    stripped = raw.strip()
    if stripped.startswith("ERR "):
        return None, "WPA_SOCKET_ERROR"
    if stripped == "FAIL" or stripped.startswith("FAIL\n") or "\nFAIL" in stripped:
        return None, "WPA_SIGNAL_POLL_FAIL"

    parsed: Dict[str, float] = {}
    for line in stripped.splitlines():
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip().upper()
        v = v.strip()
        try:
            parsed[k] = float(v)
        except ValueError:
            continue

    if "RSSI" not in parsed:
        return None, "WPA_RSSI_MISSING"

    rssi = parsed["RSSI"]
    if not is_valid_rssi(rssi):
        return None, "WIFI_DISCONNECTED"

    reading: Dict[str, Any] = {
        "rssi_dbm": rssi,
        "source": "signal_poll",
    }
    if "LINKSPEED" in parsed:
        reading["link_speed_mbps"] = parsed["LINKSPEED"]
    if "NOISE" in parsed and parsed["NOISE"] < 0:
        reading["noise_dbm"] = parsed["NOISE"]
    if "FREQUENCY" in parsed and parsed["FREQUENCY"] > 0:
        reading["frequency_mhz"] = int(parsed["FREQUENCY"])
    if "AVG_RSSI" in parsed and is_valid_rssi(parsed["AVG_RSSI"]):
        reading["avg_rssi_dbm"] = parsed["AVG_RSSI"]
    return reading, None


def read_proc_wireless(
    proc_path: str = DEFAULT_PROC_WIRELESS,
    iface: str = DEFAULT_IFACE,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Read live RSSI from /proc/net/wireless without spawning any subprocesses.

    Matches the /proc/net/wireless format:
      wlan0: 0000   58.  -52.  -256  ...
    Returns (reading, None) on live measured link, or (None, reason_code).
    """
    try:
        with open(proc_path, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except OSError:
        return None, "PROC_WIRELESS_UNAVAILABLE"

    for line in lines:
        s = line.strip()
        if ":" not in s:
            continue
        dev, rest = s.split(":", 1)
        dev = dev.strip()
        if iface:
            if dev != iface and not (iface == "wlan0" and dev.startswith("wlan")):
                continue
        elif not dev.startswith("wlan"):
            continue

        parts = rest.split()
        if len(parts) < 3:
            return None, "PROC_WIRELESS_MALFORMED"

        try:
            if len(parts) >= 4:
                # Standard Linux /proc/net/wireless: status, link, level, noise
                link = float(parts[1].rstrip("."))
                raw_level = float(parts[2].rstrip("."))
                raw_noise = float(parts[3].rstrip("."))
            else:
                # Compact 3-field fallback (link, level, noise)
                link = float(parts[0].rstrip("."))
                raw_level = float(parts[1].rstrip("."))
                raw_noise = float(parts[2].rstrip("."))
        except ValueError:
            return None, "PROC_WIRELESS_PARSE_ERROR"

        # Disconnected interfaces commonly report link=0, level=0 or level=-256
        if raw_level == 0.0 or raw_level <= -256.0:
            return None, "WIFI_DISCONNECTED"

        # Handle WEXT unsigned 8-bit dBm representation (e.g., 204 -> -52 dBm)
        rssi = raw_level - 256.0 if (128.0 < raw_level <= 255.0 and link > 0.0) else raw_level

        if not is_valid_rssi(rssi):
            return None, "WIFI_DISCONNECTED"

        reading: Dict[str, Any] = {
            "rssi_dbm": rssi,
            "link_quality": link,
            "source": "proc_wireless",
            "interface": dev,
        }
        if -150.0 <= raw_noise < 0.0:
            reading["noise_dbm"] = raw_noise
        return reading, None

    return None, "WIFI_DISCONNECTED"


class WpaSignalClient:
    """Persistent Unix datagram client for wpa_supplicant SIGNAL_POLL."""

    def __init__(
        self,
        sock_path: str = DEFAULT_SOCK,
        timeout_s: float = 0.5,
        mount_helper: Callable[[], bool] = ensure_socks_mount,
        client_dir: Optional[str] = None,
    ) -> None:
        self.sock_path = sock_path
        self.timeout_s = timeout_s
        self._mount_helper = mount_helper
        self._client_dir = client_dir
        self._sock: Optional[socket.socket] = None
        self._client_path: Optional[str] = None
        self._seq = 0

    def _resolve_client_path(self) -> str:
        base_dir = self._client_dir or os.path.dirname(self.sock_path) or "/tmp"
        self._seq += 1
        return os.path.join(base_dir, f"wpc_mlab_{os.getpid()}_{self._seq}")

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._client_path is not None:
            try:
                os.unlink(self._client_path)
            except OSError:
                pass
            self._client_path = None

    def _connect(self) -> None:
        self.close()
        if not os.path.exists(self.sock_path):
            self._mount_helper()
        s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        client_path = self._resolve_client_path()
        try:
            try:
                os.unlink(client_path)
            except OSError:
                pass
            s.bind(client_path)
            try:
                os.chmod(client_path, 0o666)
            except OSError:
                pass
            s.connect(self.sock_path)
            s.settimeout(self.timeout_s)
            self._sock = s
            self._client_path = client_path
        except Exception:
            s.close()
            try:
                os.unlink(client_path)
            except OSError:
                pass
            raise

    def query_signal_poll(self) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Query wpa_supplicant SIGNAL_POLL with one self-healing reconnect attempt."""
        last_err: Optional[str] = None
        for attempt in range(2):
            try:
                if self._sock is None:
                    self._connect()
                assert self._sock is not None
                self._sock.sendall(b"SIGNAL_POLL")
                data = self._sock.recv(4096)
                if not data:
                    self.close()
                    last_err = "WPA_EMPTY_REPLY"
                    continue
                return parse_signal_poll(data.decode("utf-8", "replace"))
            except socket.timeout:
                self.close()
                last_err = "WPA_TIMEOUT"
                if attempt == 0:
                    self._mount_helper()
            except OSError:
                self.close()
                last_err = "WPA_SOCKET_UNAVAILABLE"
                if attempt == 0:
                    self._mount_helper()
        return None, last_err or "WPA_SOCKET_UNAVAILABLE"


class RssiSampler:
    """Polls SIGNAL_POLL first and falls back to /proc/net/wireless."""

    def __init__(
        self,
        wpa_client: Optional[WpaSignalClient] = None,
        proc_wireless_path: str = DEFAULT_PROC_WIRELESS,
        iface: str = DEFAULT_IFACE,
    ) -> None:
        self.wpa_client = wpa_client if wpa_client is not None else WpaSignalClient()
        self.proc_wireless_path = proc_wireless_path
        self.iface = iface

    def close(self) -> None:
        if self.wpa_client is not None:
            self.wpa_client.close()

    def sample(self) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        wpa_reason: Optional[str] = None
        if self.wpa_client is not None:
            reading, wpa_reason = self.wpa_client.query_signal_poll()
            if reading is not None:
                return reading, None

        proc_reading, proc_reason = read_proc_wireless(self.proc_wireless_path, self.iface)
        if proc_reading is not None:
            return proc_reading, None

        if wpa_reason == "WIFI_DISCONNECTED" or proc_reason == "WIFI_DISCONNECTED":
            return None, "WIFI_DISCONNECTED"
        if wpa_reason and proc_reason:
            return None, f"{wpa_reason}_AND_{proc_reason}"
        return None, wpa_reason or proc_reason or "NO_LIVE_RSSI"


@dataclasses.dataclass
class DetectorConfig:
    window_s: float = DEFAULT_WINDOW_S
    short_window_s: float = DEFAULT_SHORT_WINDOW_S
    ewma_alpha: float = DEFAULT_EWMA_ALPHA
    warmup_samples: int = DEFAULT_WARMUP_SAMPLES
    variance_threshold: float = DEFAULT_VARIANCE_THRESHOLD
    z_threshold: float = DEFAULT_Z_THRESHOLD
    min_std_dbm: float = DEFAULT_MIN_STD_DBM
    hysteresis_ratio: float = 0.7


class MotionDetector:
    """Sliding-window EWMA, short-window variance, and z-score motion classifier.

    Strict ZERO-MOCK semantics:
    - Never fabricates RSSI samples, baselines, or motion scores.
    - Disconnect immediately transitions to STANDBY with null derived metrics.
    - Reconnect automatically resets the sliding window and EWMA warm-up window.
    """

    def __init__(self, config: Optional[DetectorConfig] = None) -> None:
        self.cfg = config or DetectorConfig()
        self._window: Deque[Tuple[float, float]] = collections.deque()
        self._ewma: Optional[float] = None
        self._link_status: str = "STANDBY"
        self._state: str = "STANDBY"
        self._reason: str = "INIT"
        self._warmup_count: int = 0
        self._reconnect_count: int = 0
        self._had_live_before: bool = False

    def reset_window(self) -> None:
        self._window.clear()
        self._ewma = None
        self._warmup_count = 0

    def update(
        self,
        mono_ts: float,
        reading: Optional[Dict[str, Any]],
        error_reason: Optional[str] = None,
    ) -> Dict[str, Any]:
        prev_state = self._state
        prev_link = self._link_status

        if reading is None or not is_valid_rssi(reading.get("rssi_dbm")):
            self.reset_window()
            self._link_status = "STANDBY"
            self._state = "STANDBY"
            self._reason = error_reason or "NO_LIVE_RSSI"
            return {
                "state": self._state,
                "prev_state": prev_state,
                "state_changed": (self._state != prev_state or self._link_status != prev_link),
                "link_status": self._link_status,
                "reason": self._reason,
                "source": "none",
                "rssi_dbm": None,
                "ewma_dbm": None,
                "variance": None,
                "std_dbm": None,
                "z_score": None,
                "window_samples": 0,
                "short_window_samples": 0,
                "warmup_complete": False,
                "reconnect_count": self._reconnect_count,
            }

        rssi = float(reading["rssi_dbm"])
        reconnected = prev_link == "STANDBY"
        if reconnected:
            self.reset_window()
            if self._had_live_before:
                self._reconnect_count += 1
            self._had_live_before = True

        self._link_status = "LIVE"
        self._window.append((mono_ts, rssi))

        # Prune samples older than the sliding window
        cutoff = mono_ts - self.cfg.window_s
        while self._window and self._window[0][0] < cutoff:
            self._window.popleft()

        prev_ewma = self._ewma
        if self._ewma is None:
            self._ewma = rssi
        else:
            a = self.cfg.ewma_alpha
            self._ewma = a * rssi + (1.0 - a) * self._ewma

        self._warmup_count += 1

        short_cutoff = mono_ts - self.cfg.short_window_s
        short_vals = [v for t, v in self._window if t >= short_cutoff]
        full_vals = [v for _, v in self._window]

        warmup_complete = (
            self._warmup_count >= self.cfg.warmup_samples
            and len(short_vals) >= self.cfg.warmup_samples
        )

        if not warmup_complete:
            self._state = "STANDBY"
            self._reason = "WARMUP"
            out: Dict[str, Any] = {
                "state": self._state,
                "prev_state": prev_state,
                "state_changed": (self._state != prev_state or self._link_status != prev_link),
                "link_status": self._link_status,
                "reason": self._reason,
                "source": reading.get("source", "unknown"),
                "rssi_dbm": round(rssi, 3),
                "ewma_dbm": round(self._ewma, 3),
                "variance": None,
                "std_dbm": None,
                "z_score": None,
                "window_samples": len(full_vals),
                "short_window_samples": len(short_vals),
                "warmup_complete": False,
                "reconnect_count": self._reconnect_count,
            }
            for extra in ("link_speed_mbps", "noise_dbm", "frequency_mhz", "link_quality", "interface"):
                if extra in reading:
                    out[extra] = reading[extra]
            return out

        # Short-window sample variance (5-15 s)
        short_mean = sum(short_vals) / len(short_vals)
        denom_n = max(1, len(short_vals) - 1)
        short_var = sum((x - short_mean) ** 2 for x in short_vals) / denom_n
        short_std = math.sqrt(short_var)

        # Full-window dispersion for z-score denominator (floored by quantization std)
        full_mean = sum(full_vals) / len(full_vals)
        full_var = sum((x - full_mean) ** 2 for x in full_vals) / max(1, len(full_vals) - 1)
        baseline_std = max(math.sqrt(full_var), self.cfg.min_std_dbm)
        ref_ewma = prev_ewma if prev_ewma is not None else self._ewma
        z_score = (rssi - ref_ewma) / baseline_std

        enter_motion = (
            short_var >= self.cfg.variance_threshold
            or abs(z_score) >= self.cfg.z_threshold
        )
        clear_var_thresh = self.cfg.variance_threshold * self.cfg.hysteresis_ratio
        clear_z_thresh = self.cfg.z_threshold * self.cfg.hysteresis_ratio
        stay_motion = (
            self._state == "MOTION"
            and (short_var >= clear_var_thresh or abs(z_score) >= clear_z_thresh)
        )

        if enter_motion or stay_motion:
            self._state = "MOTION"
            self._reason = "VARIANCE_EXCEEDED" if short_var >= self.cfg.variance_threshold else "ZSCORE_EXCEEDED"
        else:
            self._state = "STILL"
            self._reason = "OK"

        out = {
            "state": self._state,
            "prev_state": prev_state,
            "state_changed": (self._state != prev_state or self._link_status != prev_link),
            "link_status": self._link_status,
            "reason": self._reason,
            "source": reading.get("source", "unknown"),
            "rssi_dbm": round(rssi, 3),
            "ewma_dbm": round(self._ewma, 3),
            "variance": round(short_var, 4),
            "std_dbm": round(short_std, 4),
            "z_score": round(z_score, 4),
            "window_samples": len(full_vals),
            "short_window_samples": len(short_vals),
            "warmup_complete": True,
            "reconnect_count": self._reconnect_count,
        }
        for extra in ("link_speed_mbps", "noise_dbm", "frequency_mhz", "link_quality", "interface"):
            if extra in reading:
                out[extra] = reading[extra]
        return out


def atomic_write_json(path: str, payload: Dict[str, Any]) -> None:
    """Atomically write JSON payload via sibling temp file + os.replace."""
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{path}.tmp.{os.getpid()}"
    data = json.dumps(payload, separators=(",", ":"), sort_keys=True) + "\n"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        fh.write(data)
        fh.flush()
    os.replace(tmp_path, path)


class RotatingJsonlWriter:
    """Size-bounded JSONL event writer with automatic rotation under a total disk cap."""

    def __init__(
        self,
        path: str,
        max_total_bytes: int = DEFAULT_MAX_EVENTS_BYTES,
        backup_count: int = DEFAULT_BACKUP_COUNT,
    ) -> None:
        if max_total_bytes < 512:
            raise ValueError("max_total_bytes must be >= 512")
        if backup_count < 0:
            raise ValueError("backup_count must be >= 0")
        self.path = path
        self.max_total_bytes = int(max_total_bytes)
        self.backup_count = int(backup_count)
        self.segment_cap = max(256, self.max_total_bytes // (self.backup_count + 1))

    def _rotate(self) -> None:
        if self.backup_count == 0:
            try:
                os.unlink(self.path)
            except OSError:
                pass
            return

        # Shift backups from oldest down: .(N-1) -> .N
        for idx in range(self.backup_count, 1, -1):
            src = f"{self.path}.{idx - 1}"
            dst = f"{self.path}.{idx}"
            if os.path.exists(src):
                os.replace(src, dst)

        if os.path.exists(self.path):
            os.replace(self.path, f"{self.path}.1")

    def append(self, record: Dict[str, Any]) -> None:
        parent = os.path.dirname(os.path.abspath(self.path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        line = (json.dumps(record, separators=(",", ":"), sort_keys=True) + "\n").encode("utf-8")
        try:
            current_size = os.path.getsize(self.path)
        except OSError:
            current_size = 0

        if current_size > 0 and current_size + len(line) > self.segment_cap:
            self._rotate()

        with open(self.path, "ab") as fh:
            fh.write(line)

    def total_bytes(self) -> int:
        total = 0
        paths = [self.path] + [f"{self.path}.{i}" for i in range(1, self.backup_count + 1)]
        for p in paths:
            try:
                total += os.path.getsize(p)
            except OSError:
                pass
        return total


# ---------------------------------------------------------------------------
# Opt-in read-only reader helpers (never modify rf.db or lab runtime files)
# ---------------------------------------------------------------------------

def read_motion_state(state_path: str = DEFAULT_STATE_FILE) -> Dict[str, Any]:
    """Read-only loader for wifi_motion_state.json.

    Returns an explicit STANDBY record if the state file is missing or unreadable.
    """
    if not os.path.exists(state_path):
        return {
            "state": "STANDBY",
            "link_status": "STANDBY",
            "reason": "STATE_FILE_MISSING",
            "source": "none",
            "rssi_dbm": None,
            "ewma_dbm": None,
            "variance": None,
            "std_dbm": None,
            "z_score": None,
            "state_path": state_path,
        }
    try:
        with open(state_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            raise ValueError("state file root is not a JSON object")
        return data
    except Exception as exc:
        return {
            "state": "STANDBY",
            "link_status": "STANDBY",
            "reason": f"STATE_READ_ERROR:{type(exc).__name__}",
            "source": "none",
            "rssi_dbm": None,
            "ewma_dbm": None,
            "variance": None,
            "std_dbm": None,
            "z_score": None,
            "state_path": state_path,
        }


def read_motion_events(
    events_path: str = DEFAULT_EVENTS_FILE,
    limit: int = 50,
    transitions_only: bool = False,
) -> List[Dict[str, Any]]:
    """Read-only tail loader for wifi_motion_events.jsonl."""
    if limit <= 0 or not os.path.exists(events_path):
        return []
    buf: Deque[Dict[str, Any]] = collections.deque(maxlen=limit)
    try:
        with open(events_path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue
                if transitions_only and rec.get("event") != "state_transition":
                    continue
                buf.append(rec)
    except OSError:
        return []
    return list(buf)


def build_summary(
    state_path: str = DEFAULT_STATE_FILE,
    events_path: str = DEFAULT_EVENTS_FILE,
    recent_limit: int = 10,
    stale_after_s: float = 5.0,
) -> Dict[str, Any]:
    """Build an offline read-only summary from state and event log files."""
    state = read_motion_state(state_path)
    transitions = read_motion_events(events_path, limit=recent_limit, transitions_only=True)
    now = time.time()
    ts_epoch = state.get("ts_epoch")
    age_s: Optional[float] = None
    stale = False
    if isinstance(ts_epoch, (int, float)):
        age_s = round(max(0.0, now - float(ts_epoch)), 2)
        stale = age_s > stale_after_s

    return {
        "state": state.get("state", "STANDBY"),
        "link_status": state.get("link_status", "STANDBY"),
        "reason": state.get("reason", "UNKNOWN"),
        "source": state.get("source", "none"),
        "ts": state.get("ts"),
        "age_s": age_s,
        "stale": stale,
        "rssi_dbm": state.get("rssi_dbm"),
        "ewma_dbm": state.get("ewma_dbm"),
        "variance": state.get("variance"),
        "std_dbm": state.get("std_dbm"),
        "z_score": state.get("z_score"),
        "window_samples": state.get("window_samples"),
        "short_window_samples": state.get("short_window_samples"),
        "warmup_complete": state.get("warmup_complete"),
        "poll_hz": state.get("poll_hz"),
        "samples_total": state.get("samples_total"),
        "samples_live": state.get("samples_live"),
        "samples_dropped": state.get("samples_dropped"),
        "drop_rate_pct": state.get("drop_rate_pct"),
        "reconnect_count": state.get("reconnect_count"),
        "recent_transitions": transitions,
    }


def format_summary(summary: Dict[str, Any]) -> str:
    """Format a read-only summary dictionary for terminal display."""
    def _fmt(val: Any, suffix: str = "") -> str:
        if val is None:
            return "--"
        return f"{val}{suffix}"

    lines = [
        "=== Wi-Fi Motion Lab Summary (read-only) ===",
        f"State       : {summary.get('state')} (link={summary.get('link_status')}, reason={summary.get('reason')})",
        f"Source      : {summary.get('source')} | Updated: {_fmt(summary.get('ts'))} (age={_fmt(summary.get('age_s'), 's')}{' STALE' if summary.get('stale') else ''})",
        f"RSSI / EWMA : {_fmt(summary.get('rssi_dbm'), ' dBm')} / {_fmt(summary.get('ewma_dbm'), ' dBm')}",
        f"Var / Std   : {_fmt(summary.get('variance'), ' dB^2')} / {_fmt(summary.get('std_dbm'), ' dB')} | Z-Score: {_fmt(summary.get('z_score'))}",
        f"Window      : full={_fmt(summary.get('window_samples'))} short={_fmt(summary.get('short_window_samples'))} warmup={_fmt(summary.get('warmup_complete'))}",
        f"Stats       : total={_fmt(summary.get('samples_total'))} live={_fmt(summary.get('samples_live'))} dropped={_fmt(summary.get('samples_dropped'))} ({_fmt(summary.get('drop_rate_pct'), '%')}) reconnects={_fmt(summary.get('reconnect_count'))}",
    ]
    transitions = summary.get("recent_transitions") or []
    if transitions:
        lines.append(f"Recent Transitions ({len(transitions)}):")
        for ev in transitions:
            lines.append(
                f"  {ev.get('ts', '--')} {ev.get('prev_state', '?')} -> {ev.get('state', '?')} "
                f"(reason={ev.get('reason', '?')}, rssi={_fmt(ev.get('rssi_dbm'))}, "
                f"var={_fmt(ev.get('variance'))}, z={_fmt(ev.get('z_score'))})"
            )
    else:
        lines.append("Recent Transitions: none")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Main daemon runner
# ---------------------------------------------------------------------------

class WifiMotionLabDaemon:
    """Isolated 1-2 Hz Wi-Fi motion lab daemon."""

    def __init__(
        self,
        sampler: RssiSampler,
        detector: MotionDetector,
        state_path: str = DEFAULT_STATE_FILE,
        events_writer: Optional[RotatingJsonlWriter] = None,
        poll_hz: float = DEFAULT_POLL_HZ,
        log_samples: bool = True,
        monotonic_fn: Callable[[], float] = time.monotonic,
        wall_time_fn: Callable[[], float] = time.time,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        if poll_hz <= 0:
            raise ValueError("poll_hz must be > 0")
        self.sampler = sampler
        self.detector = detector
        self.state_path = state_path
        self.events_writer = events_writer or RotatingJsonlWriter(DEFAULT_EVENTS_FILE)
        self.poll_hz = float(poll_hz)
        self.interval_s = 1.0 / self.poll_hz
        self.log_samples = log_samples
        self._monotonic = monotonic_fn
        self._wall_time = wall_time_fn
        self._sleep = sleep_fn

        self._stop = False
        self.samples_total = 0
        self.samples_live = 0
        self.samples_dropped = 0
        self._started_mono = self._monotonic()

    def request_stop(self) -> None:
        self._stop = True

    def step(self) -> Dict[str, Any]:
        mono_now = self._monotonic()
        wall_now = self._wall_time()
        ts_iso = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(wall_now))

        reading, err_reason = self.sampler.sample()
        res = self.detector.update(mono_now, reading, error_reason=err_reason)

        self.samples_total += 1
        if res["link_status"] == "LIVE":
            self.samples_live += 1
        else:
            self.samples_dropped += 1

        drop_rate_pct = round(100.0 * self.samples_dropped / self.samples_total, 2)

        state_doc: Dict[str, Any] = {
            "ts": ts_iso,
            "ts_epoch": round(wall_now, 3),
            "uptime_s": round(max(0.0, mono_now - self._started_mono), 2),
            "poll_hz": self.poll_hz,
            "state": res["state"],
            "link_status": res["link_status"],
            "reason": res["reason"],
            "source": res["source"],
            "rssi_dbm": res["rssi_dbm"],
            "ewma_dbm": res["ewma_dbm"],
            "variance": res["variance"],
            "std_dbm": res["std_dbm"],
            "z_score": res["z_score"],
            "window_samples": res["window_samples"],
            "short_window_samples": res["short_window_samples"],
            "warmup_complete": res["warmup_complete"],
            "samples_total": self.samples_total,
            "samples_live": self.samples_live,
            "samples_dropped": self.samples_dropped,
            "drop_rate_pct": drop_rate_pct,
            "reconnect_count": res["reconnect_count"],
            "thresholds": {
                "window_s": self.detector.cfg.window_s,
                "short_window_s": self.detector.cfg.short_window_s,
                "ewma_alpha": self.detector.cfg.ewma_alpha,
                "variance_threshold": self.detector.cfg.variance_threshold,
                "z_threshold": self.detector.cfg.z_threshold,
            },
        }
        for extra in ("link_speed_mbps", "noise_dbm", "frequency_mhz", "link_quality", "interface"):
            if extra in res:
                state_doc[extra] = res[extra]

        atomic_write_json(self.state_path, state_doc)

        if res["state_changed"]:
            self.events_writer.append(
                {
                    "event": "state_transition",
                    "ts": ts_iso,
                    "ts_epoch": state_doc["ts_epoch"],
                    "prev_state": res["prev_state"],
                    "state": res["state"],
                    "link_status": res["link_status"],
                    "reason": res["reason"],
                    "source": res["source"],
                    "rssi_dbm": res["rssi_dbm"],
                    "ewma_dbm": res["ewma_dbm"],
                    "variance": res["variance"],
                    "z_score": res["z_score"],
                }
            )
        elif self.log_samples:
            self.events_writer.append(
                {
                    "event": "sample",
                    "ts": ts_iso,
                    "ts_epoch": state_doc["ts_epoch"],
                    "state": res["state"],
                    "link_status": res["link_status"],
                    "reason": res["reason"],
                    "source": res["source"],
                    "rssi_dbm": res["rssi_dbm"],
                    "ewma_dbm": res["ewma_dbm"],
                    "variance": res["variance"],
                    "z_score": res["z_score"],
                }
            )

        return state_doc

    def run(
        self,
        max_samples: Optional[int] = None,
        duration_s: Optional[float] = None,
    ) -> None:
        start_mono = self._monotonic()
        next_tick = start_mono
        try:
            while not self._stop:
                if max_samples is not None and self.samples_total >= max_samples:
                    break
                if duration_s is not None and (self._monotonic() - start_mono) >= duration_s:
                    break

                self.step()

                if max_samples is not None and self.samples_total >= max_samples:
                    break
                if duration_s is not None and (self._monotonic() - start_mono) >= duration_s:
                    break

                next_tick += self.interval_s
                now = self._monotonic()
                if next_tick < now:
                    # Resync on overrun to avoid bursty catch-up
                    next_tick = now
                else:
                    self._sleep(next_tick - now)
        finally:
            self.sampler.close()


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Isolated 1-2 Hz Wi-Fi multipath motion & occupancy lab detector."
    )
    p.add_argument("--sock", default=DEFAULT_SOCK, help="wpa_supplicant control socket path")
    p.add_argument("--proc-wireless", default=DEFAULT_PROC_WIRELESS, help="/proc/net/wireless path")
    p.add_argument("--iface", default=DEFAULT_IFACE, help="Wi-Fi interface name (default: wlan0)")
    p.add_argument("--state-file", default=DEFAULT_STATE_FILE, help="Atomic JSON state output path")
    p.add_argument("--events-file", default=DEFAULT_EVENTS_FILE, help="Rotating JSONL events log path")
    p.add_argument("--poll-hz", type=float, default=DEFAULT_POLL_HZ, help="Polling rate in Hz (recommended 1-2)")
    p.add_argument("--window-s", type=float, default=DEFAULT_WINDOW_S, help="Sliding window seconds (default: 30)")
    p.add_argument("--short-window-s", type=float, default=DEFAULT_SHORT_WINDOW_S, help="Short variance window seconds (5-15)")
    p.add_argument("--ewma-alpha", type=float, default=DEFAULT_EWMA_ALPHA, help="EWMA smoothing factor (0-1)")
    p.add_argument("--warmup-samples", type=int, default=DEFAULT_WARMUP_SAMPLES, help="Warm-up live samples before classification")
    p.add_argument("--variance-threshold", type=float, default=DEFAULT_VARIANCE_THRESHOLD, help="Short-window variance threshold (dB^2)")
    p.add_argument("--z-threshold", type=float, default=DEFAULT_Z_THRESHOLD, help="Absolute z-score threshold for MOTION")
    p.add_argument("--max-events-bytes", type=int, default=DEFAULT_MAX_EVENTS_BYTES, help="Total disk cap for rotating JSONL logs in bytes")
    p.add_argument("--backup-count", type=int, default=DEFAULT_BACKUP_COUNT, help="Number of rotated JSONL archive files")
    p.add_argument("--transitions-only", action="store_true", help="Log only state transitions (skip per-sample JSONL records)")
    p.add_argument("--duration-s", type=float, default=None, help="Optional max runtime in seconds (for soak tests)")
    p.add_argument("--max-samples", type=int, default=None, help="Optional max poll iterations")
    p.add_argument("--summary", action="store_true", help="Read-only CLI summary mode (inspect state without running daemon)")
    p.add_argument("--json", action="store_true", help="Output summary as JSON (used with --summary)")
    p.add_argument("--recent", type=int, default=10, help="Number of recent transitions to display in --summary")
    p.add_argument("--watch", action="store_true", help="Continuously refresh --summary every 1 s")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)

    if args.summary:
        try:
            while True:
                summary = build_summary(
                    state_path=args.state_file,
                    events_path=args.events_file,
                    recent_limit=args.recent,
                )
                if args.json:
                    print(json.dumps(summary, indent=2, sort_keys=True), flush=True)
                else:
                    print(format_summary(summary), flush=True)
                if not args.watch:
                    return 0
                time.sleep(1.0)
        except KeyboardInterrupt:
            return 0

    ensure_socks_mount()
    cfg = DetectorConfig(
        window_s=args.window_s,
        short_window_s=args.short_window_s,
        ewma_alpha=args.ewma_alpha,
        warmup_samples=args.warmup_samples,
        variance_threshold=args.variance_threshold,
        z_threshold=args.z_threshold,
    )
    wpa_client = WpaSignalClient(sock_path=args.sock)
    sampler = RssiSampler(
        wpa_client=wpa_client,
        proc_wireless_path=args.proc_wireless,
        iface=args.iface,
    )
    detector = MotionDetector(cfg)
    writer = RotatingJsonlWriter(
        path=args.events_file,
        max_total_bytes=args.max_events_bytes,
        backup_count=args.backup_count,
    )
    daemon = WifiMotionLabDaemon(
        sampler=sampler,
        detector=detector,
        state_path=args.state_file,
        events_writer=writer,
        poll_hz=args.poll_hz,
        log_samples=not args.transitions_only,
    )

    def _handle_sig(_signum: int, _frame: Any) -> None:
        daemon.request_stop()

    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    daemon.run(max_samples=args.max_samples, duration_s=args.duration_s)
    return 0


if __name__ == "__main__":
    sys.exit(main())
