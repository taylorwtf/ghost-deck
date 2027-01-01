#!/usr/bin/env python3
"""Isolated 1-2 Hz stationary Wi-Fi multipath motion & occupancy lab daemon.

Polls associated-link RSSI via wpa_supplicant SIGNAL_POLL + STATUS over
/data/misc/wifi/sockets/wlan0 with read-only socket availability verification,
falls back to reading /proc/net/wireless (never invoking dumpsys wifi), and
supports an explicit opt-in --unassociated-scan-mode using SCAN_RESULTS
multi-BSSID variance when unassociated.

Operating guarantees:
- ZERO-MOCK: Every reported RSSI, BSSID, baseline, variance, and z-score is
  computed from live measured samples; absence of a live link reports STANDBY
  with an explicit reason code and null metrics.
- OFFLINE-FIRST: Uses only Python standard library with zero network calls.
- SELF-HEALING: Uses bounded socket timeouts, reconnects cleanly on socket
  errors, resets the EWMA warm-up window on reconnects and BSSID roams, and
  never triggers active SCAN faster than --scan-interval-s.
- ISOLATED: Writes only to deck/lab/wifi_motion_state.json and
  deck/lab/wifi_motion_events.jsonl; never touches rf.db or rf_collector.py.

Graduation note:
- deck/rf_collector.py:L12-L21 still contains the legacy ensure_socks_mount()
  bind-mount helper. Porting the read-only verify_socks_available() check into
  production is tracked as a separate post-soak graduation follow-up.
- On-device STATUS round-trip latency at 2 Hz and unassociated SCAN_RESULTS
  cache freshness on TB-X704V (prima 3.18.140) remain unverified until probed
  on hardware.
"""

from __future__ import annotations

import argparse
import collections
import dataclasses
import datetime
import json
import math
import os
import signal
import socket
import stat
import sys
import time
from typing import Any, Callable, Deque, Dict, List, Mapping, Optional, Sequence, Tuple

try:
    from deck.brand import (
        add_banner_args,
        print_banner as print_brand_banner,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _deck_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _deck_dir not in sys.path:
        sys.path.insert(0, _deck_dir)
    from brand import (  # type: ignore
        add_banner_args,
        print_banner as print_brand_banner,
    )

try:
    from deck.lab.runtime import (
        DEFAULT_MAX_JSON_READ_BYTES,
        DEFAULT_MAX_JSONL_READ_BYTES,
        EVENT_LOG_DEGRADED,
        EVENT_LOG_OK,
        JsonlAppendResult,
        LabInstanceLock,
        RotatingJsonlWriter,
        STANDBY_LOCK_CONTENDED,
        _read_regular_file_bytes,
        lab_runtime_path,
        write_json_atomic as _runtime_write_json_atomic,
    )
    from deck.lab.terminal_layout import (
        TIER_NARROW,
        render_banner,
        render_kv_cards,
        render_kv_section,
        resolve_terminal_width,
        select_layout_tier,
        wrap_text,
    )
    from deck.lab.validation import (
        argparse_non_negative_float,
        argparse_positive_float,
        require_bounded_float,
        require_int,
        require_non_negative_float,
        require_positive_float,
    )
    from deck.lab.wifi_sockets import (
        DEFAULT_VENDOR_WPA_SOCK,
        DEFAULT_WPA_SOCK_CANDIDATES,
        is_unix_socket,
        resolve_wpa_socket,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = os.path.dirname(os.path.abspath(__file__))
    if _lab_dir not in sys.path:
        sys.path.insert(0, _lab_dir)
    from runtime import (  # type: ignore
        DEFAULT_MAX_JSON_READ_BYTES,
        DEFAULT_MAX_JSONL_READ_BYTES,
        EVENT_LOG_DEGRADED,
        EVENT_LOG_OK,
        JsonlAppendResult,
        LabInstanceLock,
        RotatingJsonlWriter,
        STANDBY_LOCK_CONTENDED,
        _read_regular_file_bytes,
        lab_runtime_path,
        write_json_atomic as _runtime_write_json_atomic,
    )
    from terminal_layout import (  # type: ignore
        TIER_NARROW,
        render_banner,
        render_kv_cards,
        render_kv_section,
        resolve_terminal_width,
        select_layout_tier,
        wrap_text,
    )
    from validation import (  # type: ignore
        argparse_non_negative_float,
        argparse_positive_float,
        require_bounded_float,
        require_int,
        require_non_negative_float,
        require_positive_float,
    )
    from wifi_sockets import (  # type: ignore
        DEFAULT_VENDOR_WPA_SOCK,
        DEFAULT_WPA_SOCK_CANDIDATES,
        is_unix_socket,
        resolve_wpa_socket,
    )

LAB_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_SOCK = DEFAULT_VENDOR_WPA_SOCK
DEFAULT_SOCK_CANDIDATES = DEFAULT_WPA_SOCK_CANDIDATES
DEFAULT_PROC_WIRELESS = "/proc/net/wireless"
DEFAULT_IFACE = "wlan0"
DEFAULT_STATE_FILE = str(lab_runtime_path("wifi_motion_lab", "wifi_motion_state.json"))
DEFAULT_EVENTS_FILE = str(lab_runtime_path("wifi_motion_lab", "wifi_motion_events.jsonl"))
DEFAULT_LOCKFILE = str(lab_runtime_path("wifi_motion_lab", "wifi_motion_lab.lock"))
DEFAULT_LTE_STATE_FILE = str(lab_runtime_path("lte_phy_tap", "lte_phy_tap_state.json"))

DEFAULT_POLL_HZ = 2.0
DEFAULT_STATE_HEARTBEAT_S = 3.0
DEFAULT_SAMPLE_LOG_INTERVAL_S = 0.0
DEFAULT_WINDOW_S = 30.0
DEFAULT_RECENT_OBSERVATIONS_MIN_INTERVAL_S = 1.0
DEFAULT_RECENT_OBSERVATIONS_MAX_LEN = 30
DEFAULT_SHORT_WINDOW_S = 10.0
DEFAULT_EWMA_ALPHA = 0.15
DEFAULT_WARMUP_SAMPLES = 6
DEFAULT_VARIANCE_THRESHOLD = 1.5
DEFAULT_Z_THRESHOLD = 2.5
DEFAULT_MIN_STD_DBM = 0.5
DEFAULT_MAX_EVENTS_BYTES = 5 * 1024 * 1024  # 5 MiB total cap
DEFAULT_BACKUP_COUNT = 1
DEFAULT_SCAN_INTERVAL_S = 5.0
DEFAULT_AMBIENT_TOP_K = 5
MAX_BSSID_VECTORS = 32
DEFAULT_AMBIENT_WARMUP_SAMPLES = 3
DEFAULT_AMBIENT_SHORT_WINDOW_S = 20.0
MIN_AMBIENT_BSSIDS = 2

DEFAULT_SECONDARY_MAX_AGE_S = 15.0
DEFAULT_LTE_VARIANCE_THRESHOLD = 1.5
DEFAULT_BLE_VARIANCE_THRESHOLD = 2.0
DEFAULT_MAX_SECONDARY_READ_BYTES = 64 * 1024  # 64 KiB tail read cap per secondary file
DEFAULT_MAX_SECONDARY_JSONL_RECORDS = 256
DEFAULT_SECONDARY_WINDOW_MAX_LEN = 64
DEFAULT_FUSED_MOTION_THRESHOLD = 0.5
DEFAULT_FUSION_WEIGHTS: Dict[str, float] = {
    "wifi": 0.60,
    "lte": 0.25,
    "ble": 0.15,
}

MIN_VALID_RSSI_DBM = -120.0
MAX_VALID_RSSI_DBM = -1.0
MIN_VALID_LTE_RSSI_DBM = -140.0
MAX_VALID_LTE_RSSI_DBM = -20.0
MIN_VALID_NOISE_DBM = -150.0
MAX_VALID_NOISE_DBM = 0.0


def verify_socks_available(
    sock_path: Optional[str] = None,
    candidates: Sequence[str] = DEFAULT_WPA_SOCK_CANDIDATES,
) -> bool:
    """Read-only check that the wpa_supplicant control socket exists as a Unix socket.

    Never creates directories or invokes mount(). When sock_path is omitted,
    probes /data/vendor/wifi/wpa/sockets/wlan0 first and
    /data/misc/wifi/sockets/wlan0 second via stat.S_ISSOCK.
    """
    return resolve_wpa_socket(sock_path, candidates=candidates, verifier=is_unix_socket) is not None


def is_valid_rssi(value: Optional[float]) -> bool:
    """Return True if value is a physically plausible Wi-Fi RSSI in dBm."""
    if value is None or not math.isfinite(value):
        return False
    return MIN_VALID_RSSI_DBM <= value <= MAX_VALID_RSSI_DBM


def _coerce_freq_mhz(value: Any) -> Optional[int]:
    """Return positive integer frequency in MHz if valid, else None."""
    if value is None or isinstance(value, bool):
        return None
    try:
        raw = float(value)
        if not math.isfinite(raw):
            return None
        freq = int(round(raw))
    except (TypeError, ValueError, OverflowError):
        return None
    return freq if freq > 0 else None


def _coerce_non_negative_float(value: Any) -> Optional[float]:
    """Return non-negative finite float if valid, else None."""
    if value is None or isinstance(value, bool):
        return None
    try:
        raw = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(raw) or raw < 0.0:
        return None
    return raw


def _coerce_non_negative_int(value: Any) -> Optional[int]:
    """Return non-negative integer if valid (supports zero-padded decimal and 0x hex), else None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        return None
    s = str(value).strip()
    if not s:
        return None
    try:
        parsed = int(s, 16) if s.lower().startswith("0x") else int(s, 10)
    except ValueError:
        return None
    return parsed if parsed >= 0 else None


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
        link_speed = parsed["LINKSPEED"]
        if math.isfinite(link_speed) and link_speed >= 0.0:
            reading["link_speed_mbps"] = link_speed
    if "NOISE" in parsed:
        noise = parsed["NOISE"]
        if math.isfinite(noise) and MIN_VALID_NOISE_DBM <= noise < MAX_VALID_NOISE_DBM:
            reading["noise_dbm"] = noise
    if "FREQUENCY" in parsed:
        freq_mhz = _coerce_freq_mhz(parsed["FREQUENCY"])
        if freq_mhz is not None:
            reading["frequency_mhz"] = freq_mhz
    if "AVG_RSSI" in parsed and is_valid_rssi(parsed["AVG_RSSI"]):
        reading["avg_rssi_dbm"] = parsed["AVG_RSSI"]
    return reading, None


def parse_wpa_status(raw: str) -> Dict[str, Any]:
    """Parse wpa_supplicant STATUS output for bssid and wpa_state."""
    if not raw or not raw.strip():
        return {}
    stripped = raw.strip()
    if stripped.startswith(("ERR ", "FAIL", "UNKNOWN COMMAND")):
        return {}

    out: Dict[str, Any] = {}
    for line in stripped.splitlines():
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip().lower()
        v = v.strip()
        if k == "bssid" and v and ":" in v and v.lower() != "00:00:00:00:00:00":
            out["bssid"] = v.lower()
        elif k == "wpa_state" and v:
            out["wpa_state"] = v.upper()
    return out


def parse_bss_info(raw: str) -> Dict[str, Any]:
    """Parse wpa_supplicant BSS <bssid> output for age (seconds) and tsf (microseconds).

    Never fabricates timestamps: missing, malformed, or negative fields are omitted.
    """
    if not raw or not raw.strip():
        return {}
    stripped = raw.strip()
    if stripped.startswith(("ERR ", "FAIL", "UNKNOWN COMMAND")):
        return {}

    out: Dict[str, Any] = {}
    for line in stripped.splitlines():
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip().lower()
        v = v.strip()
        if k == "bssid" and v and ":" in v and v.lower() != "00:00:00:00:00:00":
            out["bssid"] = v.lower()
        elif k == "age" and v:
            age_val = _coerce_non_negative_float(v)
            if age_val is not None:
                out["age"] = age_val
        elif k == "tsf" and v:
            tsf_val = _coerce_non_negative_int(v)
            if tsf_val is not None:
                out["tsf"] = tsf_val
    return out


def parse_scan_results(raw: str) -> List[Dict[str, Any]]:
    """Parse tab-separated wpa_supplicant SCAN_RESULTS into a list of AP dicts.

    Follows the format proven in deck/lab/wifi_phy_probe.py:L118-L150:
      bssid / frequency / signal level / flags / ssid
    Deduplicates by BSSID (retaining the strongest valid RSSI).
    """
    if not raw or raw.startswith("ERR") or raw.strip().startswith("FAIL"):
        return []
    lines = raw.splitlines()
    if lines and lines[0].lower().startswith("bssid"):
        lines = lines[1:]

    by_bssid: Dict[str, Dict[str, Any]] = {}
    for ln in lines:
        if not ln.strip():
            continue
        parts = ln.split("\t", 4)
        if len(parts) < 4:
            continue
        bssid = parts[0].strip().lower()
        if not bssid or ":" not in bssid:
            continue
        try:
            freq = int(parts[1].strip())
            rssi = float(parts[2].strip())
        except ValueError:
            continue
        if not is_valid_rssi(rssi):
            continue
        flags = parts[3].strip() or None
        ssid = (parts[4].strip() if len(parts) >= 5 else "") or "<hidden>"
        prev = by_bssid.get(bssid)
        if prev is None or rssi > prev["rssi_dbm"]:
            by_bssid[bssid] = {
                "bssid": bssid,
                "freq": freq,
                "rssi_dbm": rssi,
                "flags": flags,
                "ssid": ssid,
            }
    return list(by_bssid.values())


def _parse_proc_wireless_row(
    dev: str,
    rest: str,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Parse a single /proc/net/wireless interface row."""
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
    if math.isfinite(raw_noise) and MIN_VALID_NOISE_DBM <= raw_noise < MAX_VALID_NOISE_DBM:
        reading["noise_dbm"] = raw_noise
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

    exact_row: Optional[Tuple[str, str]] = None
    fallback_rows: List[Tuple[str, str]] = []
    allow_fallback = not iface or iface == "wlan0"

    for line in lines:
        s = line.strip()
        if ":" not in s:
            continue
        dev, rest = s.split(":", 1)
        dev = dev.strip()
        if iface and dev == iface:
            if exact_row is None:
                exact_row = (dev, rest)
        elif allow_fallback and dev.startswith("wlan"):
            fallback_rows.append((dev, rest))

    if exact_row is not None:
        return _parse_proc_wireless_row(*exact_row)

    first_error: Optional[str] = None
    for dev, rest in fallback_rows:
        reading, reason = _parse_proc_wireless_row(dev, rest)
        if reading is not None:
            return reading, None
        if first_error is None and reason is not None:
            first_error = reason

    return None, first_error or "WIFI_DISCONNECTED"


def _recv_dgram(sock: Any, bufsize: int) -> Tuple[bytes, bool]:
    """Receive a single datagram and detect kernel-level MSG_TRUNC truncation."""
    msg_trunc_flag = getattr(socket, "MSG_TRUNC", 0)
    if msg_trunc_flag and hasattr(sock, "recvmsg"):
        data, _ancdata, flags, _addr = sock.recvmsg(bufsize)
        return data, bool(flags & msg_trunc_flag)
    return sock.recv(bufsize), False


class WpaSignalClient:
    """Persistent Unix datagram client for wpa_supplicant SIGNAL_POLL, STATUS, and SCAN_RESULTS."""

    def __init__(
        self,
        sock_path: Optional[str] = None,
        timeout_s: float = 0.5,
        sock_verifier: Callable[[str], bool] = is_unix_socket,
        client_dir: Optional[str] = None,
        sock_candidates: Sequence[str] = DEFAULT_WPA_SOCK_CANDIDATES,
    ) -> None:
        self.sock_path = sock_path
        self.timeout_s = timeout_s
        self._sock_verifier = sock_verifier
        self._client_dir = client_dir
        self._sock_candidates = tuple(sock_candidates)
        self.resolved_sock_path: Optional[str] = None
        self._connected_sock_path: Optional[str] = None
        self._sock: Optional[socket.socket] = None
        self._client_path: Optional[str] = None
        self._seq = 0
        self._last_poll_status_checked: bool = False
        self._last_poll_wpa_state: Optional[str] = None

    def _resolve_active_sock(self) -> Optional[str]:
        resolved = resolve_wpa_socket(
            self.sock_path,
            candidates=self._sock_candidates,
            verifier=self._sock_verifier,
        )
        self.resolved_sock_path = resolved
        return resolved

    def _resolve_client_path(self, target_sock: str) -> str:
        base_dir = self._client_dir or os.path.dirname(target_sock) or "/tmp"
        self._seq += 1
        return os.path.join(base_dir, f"wpc_mlab_{os.getpid()}_{self._seq}")

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        self._connected_sock_path = None
        if self._client_path is not None:
            try:
                os.unlink(self._client_path)
            except OSError:
                pass
            self._client_path = None

    def _connect(self, target_sock: Optional[str] = None) -> None:
        self.close()
        resolved = target_sock if target_sock is not None else self._resolve_active_sock()
        if not resolved or not self._sock_verifier(resolved):
            raise FileNotFoundError(self.sock_path or self._sock_candidates[0])
        s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        client_path = self._resolve_client_path(resolved)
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
            s.connect(resolved)
            s.settimeout(self.timeout_s)
            self._sock = s
            self._client_path = client_path
            self._connected_sock_path = resolved
        except Exception:
            s.close()
            try:
                os.unlink(client_path)
            except OSError:
                pass
            raise

    def _send_command(self, cmd: bytes, bufsize: int = 4096) -> Tuple[Optional[str], Optional[str]]:
        """Send a command over the persistent control socket with one reconnect attempt."""
        target_sock = self._resolve_active_sock()
        if target_sock is None:
            self.close()
            return None, "WPA_SOCKET_MOUNT_MISSING"

        if self._sock is not None and self._connected_sock_path != target_sock:
            self.close()

        last_err: Optional[str] = None
        for _attempt in range(2):
            try:
                if self._sock is None:
                    self._connect(target_sock)
                assert self._sock is not None
                self._sock.sendall(cmd)
                data, truncated = _recv_dgram(self._sock, bufsize)
                if truncated:
                    return None, "WPA_CTRL_TRUNCATED"
                if not data:
                    self.close()
                    last_err = "WPA_EMPTY_REPLY"
                    continue
                return data.decode("utf-8", "replace"), None
            except FileNotFoundError:
                self.close()
                return None, "WPA_SOCKET_MOUNT_MISSING"
            except socket.timeout:
                self.close()
                last_err = "WPA_CTRL_UNRESPONSIVE"
            except OSError:
                self.close()
                if self._resolve_active_sock() is None:
                    return None, "WPA_SOCKET_MOUNT_MISSING"
                last_err = "WPA_SOCKET_UNAVAILABLE"
        return None, last_err or "WPA_SOCKET_UNAVAILABLE"

    def query_status(self) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Query wpa_supplicant STATUS and parse bssid and wpa_state."""
        raw, err = self._send_command(b"STATUS", bufsize=4096)
        if err is not None or raw is None:
            return None, err
        return parse_wpa_status(raw), None

    def query_signal_poll(self) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Query wpa_supplicant SIGNAL_POLL and enrich with STATUS bssid/wpa_state."""
        self._last_poll_status_checked = False
        self._last_poll_wpa_state = None
        raw, err = self._send_command(b"SIGNAL_POLL", bufsize=4096)
        if err is not None or raw is None:
            return None, err

        reading, parse_err = parse_signal_poll(raw)
        if reading is None:
            if parse_err in ("WPA_SIGNAL_POLL_FAIL", "WPA_RSSI_MISSING"):
                status, status_err = self.query_status()
                self._last_poll_status_checked = True
                if status_err is not None:
                    return None, status_err
                raw_wpa_state = (status or {}).get("wpa_state")
                wpa_state = (
                    raw_wpa_state.strip().upper()
                    if isinstance(raw_wpa_state, str)
                    else ""
                )
                self._last_poll_wpa_state = wpa_state or None
                if not wpa_state:
                    return None, "WPA_STATUS_UNVERIFIED"
                if wpa_state != "COMPLETED":
                    return None, "WIFI_DISCONNECTED"
            return None, parse_err

        status, status_err = self.query_status()
        self._last_poll_status_checked = True
        if status_err is not None:
            return None, status_err
        raw_wpa_state = (status or {}).get("wpa_state")
        wpa_state = (
            raw_wpa_state.strip().upper()
            if isinstance(raw_wpa_state, str)
            else ""
        )
        self._last_poll_wpa_state = wpa_state or None
        if not wpa_state:
            return None, "WPA_STATUS_UNVERIFIED"
        if wpa_state != "COMPLETED":
            return None, "WIFI_DISCONNECTED"
        if status and "bssid" in status:
            reading["bssid"] = status["bssid"]
        reading["wpa_state"] = wpa_state
        return reading, None

    def trigger_scan(self) -> Tuple[bool, Optional[str]]:
        """Trigger a wpa_supplicant SCAN command (OK or FAIL-BUSY are non-fatal)."""
        raw, err = self._send_command(b"SCAN", bufsize=1024)
        if err is not None or raw is None:
            return False, err
        stripped = raw.strip()
        if stripped.startswith("OK") or stripped.startswith("FAIL-BUSY"):
            return True, None
        return False, "WPA_SCAN_FAIL"

    def query_scan_results(self) -> Tuple[Optional[List[Dict[str, Any]]], Optional[str]]:
        """Query wpa_supplicant SCAN_RESULTS and parse ambient AP rows."""
        raw, err = self._send_command(b"SCAN_RESULTS", bufsize=65535)
        if err is not None or raw is None:
            return None, err
        return parse_scan_results(raw), None

    def query_bss(self, bssid: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Query wpa_supplicant BSS <bssid> and parse age/tsf metadata."""
        if not isinstance(bssid, str):
            return None, "INVALID_BSSID"
        norm_bssid = bssid.strip().lower()
        if not norm_bssid or ":" not in norm_bssid or any(ch.isspace() for ch in norm_bssid):
            return None, "INVALID_BSSID"
        raw, err = self._send_command(f"BSS {norm_bssid}".encode("utf-8"), bufsize=65535)
        if err is not None or raw is None:
            return None, err
        return parse_bss_info(raw), None


class RssiSampler:
    """Polls SIGNAL_POLL + STATUS first, falls back to /proc/net/wireless,
    and optionally polls bounded SCAN_RESULTS when unassociated.
    """

    def __init__(
        self,
        wpa_client: Optional[WpaSignalClient] = None,
        proc_wireless_path: str = DEFAULT_PROC_WIRELESS,
        iface: str = DEFAULT_IFACE,
        unassociated_scan_mode: bool = False,
        scan_interval_s: float = DEFAULT_SCAN_INTERVAL_S,
        monotonic_fn: Callable[[], float] = time.monotonic,
        ambient_top_k: int = DEFAULT_AMBIENT_TOP_K,
    ) -> None:
        validated_scan_interval_s = require_positive_float(scan_interval_s, "scan_interval_s")
        validated_ambient_top_k = require_int(ambient_top_k, "ambient_top_k", min_value=1)
        self.wpa_client = wpa_client if wpa_client is not None else WpaSignalClient()
        self.proc_wireless_path = proc_wireless_path
        self.iface = iface
        self.unassociated_scan_mode = bool(unassociated_scan_mode)
        self.scan_interval_s = validated_scan_interval_s
        self.ambient_top_k = validated_ambient_top_k
        self._monotonic = monotonic_fn
        self._last_scan_mono: Optional[float] = None
        self._last_ambient_rows: Optional[List[Dict[str, Any]]] = None

    def close(self) -> None:
        if self.wpa_client is not None:
            self.wpa_client.close()

    def _enrich_top_k_bss_freshness(
        self,
        rows: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """Query BSS <bssid> for at most ambient_top_k strongest rows to attach age and tsf.

        Gracefully degrades when wpa_client lacks query_bss, when BSS returns FAIL,
        or when prima omits age/tsf (never fabricates timestamps).
        """
        copied = [dict(r) if isinstance(r, dict) else r for r in rows]
        query_bss_fn = getattr(self.wpa_client, "query_bss", None)
        if not callable(query_bss_fn) or not copied:
            return copied

        def _row_rssi_key(item: Any) -> float:
            if not isinstance(item, dict):
                return -999.0
            val = item.get("rssi_dbm")
            if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
                return float(val)
            return -999.0

        copied.sort(key=_row_rssi_key, reverse=True)
        top_k_limit = min(max(1, self.ambient_top_k), MAX_BSSID_VECTORS)
        queried = 0
        for row in copied:
            if queried >= top_k_limit:
                break
            if not isinstance(row, dict):
                continue
            bssid = row.get("bssid")
            if not isinstance(bssid, str) or ":" not in bssid:
                continue
            queried += 1
            bss_info, bss_err = query_bss_fn(bssid)
            if bss_err in ("WPA_SOCKET_MOUNT_MISSING", "WPA_CTRL_UNRESPONSIVE"):
                break
            if isinstance(bss_info, dict):
                if "age" in bss_info and bss_info["age"] is not None:
                    row["age"] = bss_info["age"]
                if "tsf" in bss_info and bss_info["tsf"] is not None:
                    row["tsf"] = bss_info["tsf"]
        return copied

    def _sample_unassociated_scan(self) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        if self.wpa_client is None:
            self._last_ambient_rows = None
            return None, "WPA_SOCKET_MOUNT_MISSING"

        now = self._monotonic()
        due = self._last_scan_mono is None or (now - self._last_scan_mono) >= self.scan_interval_s
        if not due:
            if self._last_ambient_rows is not None:
                return {
                    "source": "scan_results",
                    "sensing_mode": "unassociated_scan",
                    "ambient_bssids": list(self._last_ambient_rows),
                    "scan_fresh": False,
                    "scan_interval_s": self.scan_interval_s,
                }, None
            return None, "SCAN_INTERVAL_WAIT"

        # Trigger active SCAN at most once per scan_interval_s to avoid starving rf_collector.py
        _ok, scan_err = self.wpa_client.trigger_scan()
        if scan_err in ("WPA_SOCKET_MOUNT_MISSING", "WPA_CTRL_UNRESPONSIVE", "WPA_CTRL_TRUNCATED"):
            self._last_ambient_rows = None
            return None, scan_err

        self._last_scan_mono = now
        rows, res_err = self.wpa_client.query_scan_results()
        if res_err is not None or rows is None:
            self._last_ambient_rows = None
            return None, res_err or "WPA_SCAN_RESULTS_UNAVAILABLE"

        enriched_rows = self._enrich_top_k_bss_freshness(rows)
        self._last_ambient_rows = enriched_rows
        return {
            "source": "scan_results",
            "sensing_mode": "unassociated_scan",
            "ambient_bssids": enriched_rows,
            "scan_fresh": True,
            "scan_interval_s": self.scan_interval_s,
        }, None

    def sample(self) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        wpa_reason: Optional[str] = None
        status_wpa_state: str = ""
        if self.wpa_client is not None:
            reading, wpa_reason = self.wpa_client.query_signal_poll()
            if reading is not None:
                raw_wpa_state = reading.get("wpa_state")
                wpa_state = (
                    raw_wpa_state.strip().upper()
                    if isinstance(raw_wpa_state, str)
                    else ""
                )
                if not wpa_state:
                    self._last_ambient_rows = None
                    return None, "WPA_STATUS_UNVERIFIED"
                if wpa_state != "COMPLETED":
                    reading = None
                    wpa_reason = "WIFI_DISCONNECTED"
                else:
                    reading["wpa_state"] = wpa_state
                    self._last_ambient_rows = None
                    reading["sensing_mode"] = "associated"
                    has_bssid = bool(reading.get("bssid"))
                    reading["roam_guard_active"] = has_bssid
                    reading["degraded_reason"] = None if has_bssid else "WPA_STATUS_BSSID_MISSING"
                    return reading, None

            if wpa_reason in ("WPA_CTRL_TRUNCATED", "WPA_STATUS_UNVERIFIED"):
                self._last_ambient_rows = None
                return None, wpa_reason

            if (
                isinstance(self.wpa_client, WpaSignalClient)
                and self.wpa_client._last_poll_status_checked
                and wpa_reason not in ("WPA_SIGNAL_POLL_FAIL", "WPA_RSSI_MISSING", "WIFI_DISCONNECTED")
            ):
                self._last_ambient_rows = None
                return None, wpa_reason or "WPA_STATUS_UNVERIFIED"

            if wpa_reason in ("WPA_SIGNAL_POLL_FAIL", "WPA_RSSI_MISSING"):
                if (
                    isinstance(self.wpa_client, WpaSignalClient)
                    and self.wpa_client._last_poll_status_checked
                ):
                    status_wpa_state = self.wpa_client._last_poll_wpa_state or ""
                    if status_wpa_state != "COMPLETED":
                        self._last_ambient_rows = None
                        return None, "WPA_STATUS_UNVERIFIED"
                else:
                    status, status_err = self.wpa_client.query_status()
                    if status_err is not None:
                        self._last_ambient_rows = None
                        return None, status_err
                    raw_wpa_state = (status or {}).get("wpa_state")
                    status_wpa_state = (
                        raw_wpa_state.strip().upper()
                        if isinstance(raw_wpa_state, str)
                        else ""
                    )
                    if not status_wpa_state:
                        self._last_ambient_rows = None
                        return None, "WPA_STATUS_UNVERIFIED"
                    if status_wpa_state != "COMPLETED":
                        wpa_reason = "WIFI_DISCONNECTED"

        if wpa_reason == "WIFI_DISCONNECTED":
            if self.unassociated_scan_mode:
                return self._sample_unassociated_scan()
            self._last_ambient_rows = None
            return None, "WIFI_DISCONNECTED"

        proc_reading, proc_reason = read_proc_wireless(self.proc_wireless_path, self.iface)
        if proc_reading is not None:
            self._last_ambient_rows = None
            proc_reading["sensing_mode"] = "associated"
            proc_reading["roam_guard_active"] = False
            proc_reading["degraded_reason"] = wpa_reason or "PROC_WIRELESS_FALLBACK"
            return proc_reading, None

        if wpa_reason in ("WPA_SOCKET_MOUNT_MISSING", "WPA_CTRL_UNRESPONSIVE"):
            self._last_ambient_rows = None
            return None, wpa_reason

        if proc_reason == "WIFI_DISCONNECTED":
            if self.unassociated_scan_mode:
                return self._sample_unassociated_scan()
            self._last_ambient_rows = None
            return None, "WIFI_DISCONNECTED"

        if (
            self.unassociated_scan_mode
            and self.wpa_client is not None
            and wpa_reason in ("WPA_SIGNAL_POLL_FAIL", "WPA_RSSI_MISSING")
            and status_wpa_state != "COMPLETED"
        ):
            return self._sample_unassociated_scan()

        self._last_ambient_rows = None
        if wpa_reason and proc_reason:
            return None, f"{wpa_reason}_AND_{proc_reason}"
        return None, wpa_reason or proc_reason or "NO_LIVE_RSSI"


def _require_unit_interval_positive(value: Any, name: str) -> float:
    """Validate and return a finite, non-boolean float in (0.0, 1.0]."""
    fval = require_positive_float(value, name)
    return require_bounded_float(fval, name, max_value=1.0)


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
    ambient_top_k: int = DEFAULT_AMBIENT_TOP_K
    ambient_warmup_samples: int = DEFAULT_AMBIENT_WARMUP_SAMPLES
    ambient_short_window_s: float = DEFAULT_AMBIENT_SHORT_WINDOW_S
    scan_interval_s: float = DEFAULT_SCAN_INTERVAL_S

    def __post_init__(self) -> None:
        self.window_s = require_positive_float(self.window_s, "window_s")
        self.short_window_s = require_positive_float(self.short_window_s, "short_window_s")
        self.ewma_alpha = _require_unit_interval_positive(self.ewma_alpha, "ewma_alpha")
        self.warmup_samples = require_int(self.warmup_samples, "warmup_samples", min_value=1)
        self.variance_threshold = require_positive_float(
            self.variance_threshold, "variance_threshold"
        )
        self.z_threshold = require_positive_float(self.z_threshold, "z_threshold")
        self.min_std_dbm = require_positive_float(self.min_std_dbm, "min_std_dbm")
        self.hysteresis_ratio = _require_unit_interval_positive(
            self.hysteresis_ratio, "hysteresis_ratio"
        )
        self.ambient_top_k = require_int(self.ambient_top_k, "ambient_top_k", min_value=1)
        self.ambient_warmup_samples = require_int(
            self.ambient_warmup_samples, "ambient_warmup_samples", min_value=1
        )
        self.ambient_short_window_s = require_positive_float(
            self.ambient_short_window_s, "ambient_short_window_s"
        )
        self.scan_interval_s = require_positive_float(self.scan_interval_s, "scan_interval_s")


class MotionDetector:
    """Sliding-window EWMA, short-window variance, and z-score motion classifier.

    Strict ZERO-MOCK semantics:
    - Never fabricates RSSI samples, BSSIDs, baselines, or motion scores.
    - Disconnect immediately transitions to STANDBY with null derived metrics.
    - Reconnect and BSSID roam automatically reset the sliding window and EWMA
      warm-up window (roam uses reason AP_ROAM_WARMUP).
    - Supports opt-in unassociated multi-BSSID SCAN_RESULTS variance tracking.
    """

    def __init__(self, config: Optional[DetectorConfig] = None) -> None:
        self.cfg = config or DetectorConfig()
        self._window: Deque[Tuple[float, float]] = collections.deque()
        self._ewma: Optional[float] = None
        self._link_status: str = "STANDBY"
        self._state: str = "STANDBY"
        self._reason: str = "INIT"
        self._warmup_count: int = 0
        self._warmup_latched: bool = False
        self._last_live_metrics: Optional[Tuple[float, float, float]] = None
        self._reconnect_count: int = 0
        self._had_live_before: bool = False
        self.current_bssid: Optional[str] = None
        self.roam_count: int = 0
        self._in_roam_warmup: bool = False
        self._sensing_mode: str = "standby"
        self._last_source: Optional[str] = None
        self._last_roam_guard_active: Optional[bool] = None
        self._ambient_windows: Dict[str, Deque[Tuple[float, float]]] = {}
        self._ambient_ewmas: Dict[str, float] = {}
        self._ambient_last_tsf: Dict[str, int] = {}
        self._last_ambient_result: Optional[Dict[str, Any]] = None
        self._ambient_warmup_latched: bool = False

    def reset_window(self) -> None:
        self._window.clear()
        self._ewma = None
        self._warmup_count = 0
        self._warmup_latched = False
        self._last_live_metrics = None

    def reset_ambient_windows(self) -> None:
        self._ambient_windows.clear()
        self._ambient_ewmas.clear()
        self._ambient_last_tsf.clear()
        self._last_ambient_result = None
        self._ambient_warmup_latched = False

    def _prior_baseline_std(self, prior_vals: Sequence[float]) -> float:
        """Compute sample standard deviation from prior window samples, floored by min_std_dbm."""
        if len(prior_vals) < 2:
            return self.cfg.min_std_dbm
        mean = sum(prior_vals) / len(prior_vals)
        var = sum((x - mean) ** 2 for x in prior_vals) / (len(prior_vals) - 1)
        return max(math.sqrt(var), self.cfg.min_std_dbm)

    def _update_unassociated_scan(
        self,
        mono_ts: float,
        reading: Dict[str, Any],
        prev_state: str,
        prev_link: str,
    ) -> Dict[str, Any]:
        # Switching out of associated mode clears associated link state
        if self._sensing_mode != "unassociated_scan":
            self.reset_window()
            self.reset_ambient_windows()
            self.current_bssid = None
            self._in_roam_warmup = False
            self._last_source = None
            self._last_roam_guard_active = None
            self._sensing_mode = "unassociated_scan"

        raw_bssids = reading.get("ambient_bssids") or []
        valid_by_bssid: Dict[str, Dict[str, Any]] = {}
        for entry in raw_bssids:
            if not isinstance(entry, dict):
                continue
            bssid = entry.get("bssid")
            rssi_val = entry.get("rssi_dbm")
            if not isinstance(bssid, str):
                continue
            norm_bssid = bssid.strip().lower()
            if not norm_bssid or not is_valid_rssi(rssi_val):
                continue
            rssi = float(rssi_val)
            freq_mhz = _coerce_freq_mhz(
                entry.get("freq_mhz")
                if "freq_mhz" in entry
                else (entry.get("frequency_mhz") if "frequency_mhz" in entry else entry.get("freq"))
            )
            age = _coerce_non_negative_float(entry.get("age"))
            tsf = _coerce_non_negative_int(entry.get("tsf"))
            prev = valid_by_bssid.get(norm_bssid)
            if prev is None or rssi > prev["rssi_dbm"]:
                valid_by_bssid[norm_bssid] = {
                    "bssid": norm_bssid,
                    "freq_mhz": freq_mhz,
                    "rssi_dbm": rssi,
                    "age": age,
                    "tsf": tsf,
                }
            elif rssi == prev["rssi_dbm"]:
                if prev["freq_mhz"] is None and freq_mhz is not None:
                    prev["freq_mhz"] = freq_mhz
                if prev["age"] is None and age is not None:
                    prev["age"] = age
                if prev["tsf"] is None and tsf is not None:
                    prev["tsf"] = tsf

        valid_entries: List[Dict[str, Any]] = list(valid_by_bssid.values())

        ambient_count = len(valid_entries)
        if ambient_count < MIN_AMBIENT_BSSIDS:
            self.reset_ambient_windows()
            self._link_status = "STANDBY"
            self._state = "STANDBY"
            self._reason = "INSUFFICIENT_AMBIENT_BSS"
            return {
                "state": self._state,
                "prev_state": prev_state,
                "state_changed": (self._state != prev_state or self._link_status != prev_link),
                "link_status": self._link_status,
                "reason": self._reason,
                "source": "scan_results",
                "sensing_mode": "unassociated_scan",
                "bssid": None,
                "roam_count": self.roam_count,
                "ambient_bssid_count": ambient_count,
                "rssi_dbm": None,
                "ewma_dbm": None,
                "variance": None,
                "std_dbm": None,
                "z_score": None,
                "bssid_vectors": [],
                "window_samples": 0,
                "short_window_samples": 0,
                "warmup_complete": False,
                "reconnect_count": self._reconnect_count,
            }

        # Between bounded scan intervals, hold prior ambient classification without duplicating samples;
        # reject non-fresh scans when no live ambient baseline exists.
        if reading.get("scan_fresh") is False:
            if self._last_ambient_result is not None:
                held = dict(self._last_ambient_result)
                held["prev_state"] = prev_state
                held["state_changed"] = False
                held["ambient_bssid_count"] = ambient_count
                if isinstance(held.get("bssid_vectors"), list):
                    held["bssid_vectors"] = [dict(v) for v in held["bssid_vectors"]]
                return held
            self.reset_ambient_windows()
            self._link_status = "STANDBY"
            self._state = "STANDBY"
            self._reason = "STALE_SCAN_WITHOUT_BASELINE"
            return {
                "state": self._state,
                "prev_state": prev_state,
                "state_changed": (self._state != prev_state or self._link_status != prev_link),
                "link_status": self._link_status,
                "reason": self._reason,
                "source": "scan_results",
                "sensing_mode": "unassociated_scan",
                "bssid": None,
                "roam_count": self.roam_count,
                "ambient_bssid_count": 0,
                "rssi_dbm": None,
                "ewma_dbm": None,
                "variance": None,
                "std_dbm": None,
                "z_score": None,
                "bssid_vectors": [],
                "window_samples": 0,
                "short_window_samples": 0,
                "warmup_complete": False,
                "reconnect_count": self._reconnect_count,
            }

        # Sort strongest first and track up to K strongest ambient APs (bounded)
        valid_entries.sort(key=lambda item: item["rssi_dbm"], reverse=True)
        limit_k = min(max(MIN_AMBIENT_BSSIDS, int(self.cfg.ambient_top_k)), MAX_BSSID_VECTORS)
        top_k = valid_entries[:limit_k]

        # Filter out stale cached BSSID rows using BSS age (> scan_interval_s) or unchanged tsf.
        # Falls back cleanly when prima omits age/tsf (neither field present -> row retained).
        raw_scan_interval = reading.get("scan_interval_s")
        max_age_s = self.cfg.scan_interval_s
        if (
            isinstance(raw_scan_interval, (int, float))
            and not isinstance(raw_scan_interval, bool)
            and math.isfinite(raw_scan_interval)
            and raw_scan_interval > 0.0
        ):
            max_age_s = float(raw_scan_interval)

        fresh_top_k: List[Dict[str, Any]] = []
        stale_bssid_count = 0
        for item in top_k:
            bssid = item["bssid"]
            age = item.get("age")
            tsf = item.get("tsf")
            is_stale = False
            if age is not None and age > max_age_s:
                is_stale = True
            prev_tsf = self._ambient_last_tsf.get(bssid)
            if tsf is not None:
                if prev_tsf is not None and tsf <= prev_tsf:
                    is_stale = True
                elif prev_tsf is None or tsf > prev_tsf:
                    # Keep bounded LRU of last observed TSF per BSSID
                    self._ambient_last_tsf.pop(bssid, None)
                    self._ambient_last_tsf[bssid] = tsf
                    if len(self._ambient_last_tsf) > MAX_BSSID_VECTORS * 8:
                        self._ambient_last_tsf.pop(next(iter(self._ambient_last_tsf)))
            if is_stale:
                stale_bssid_count += 1
                continue
            fresh_top_k.append(item)

        if not fresh_top_k:
            if self._last_ambient_result is not None:
                held = dict(self._last_ambient_result)
                held["prev_state"] = prev_state
                held["state_changed"] = False
                held["ambient_bssid_count"] = ambient_count
                if isinstance(held.get("bssid_vectors"), list):
                    held["bssid_vectors"] = [dict(v) for v in held["bssid_vectors"]]
                return held
            self._link_status = "STANDBY"
            self._state = "STANDBY"
            self._reason = "STALE_SCAN_WITHOUT_BASELINE"
            return {
                "state": self._state,
                "prev_state": prev_state,
                "state_changed": (self._state != prev_state or self._link_status != prev_link),
                "link_status": self._link_status,
                "reason": self._reason,
                "source": "scan_results",
                "sensing_mode": "unassociated_scan",
                "bssid": None,
                "roam_count": self.roam_count,
                "ambient_bssid_count": ambient_count,
                "rssi_dbm": None,
                "ewma_dbm": None,
                "variance": None,
                "std_dbm": None,
                "z_score": None,
                "bssid_vectors": [],
                "window_samples": 0,
                "short_window_samples": 0,
                "warmup_complete": False,
                "reconnect_count": self._reconnect_count,
            }

        reconnected = prev_link == "STANDBY"
        if reconnected:
            if self._had_live_before:
                self._reconnect_count += 1
            self._had_live_before = True

        self._link_status = "LIVE"

        # Prune stale samples across all tracked ambient BSSIDs before capturing prior baselines
        cutoff = mono_ts - self.cfg.window_s
        stale_keys: List[str] = []
        for bssid, win in self._ambient_windows.items():
            while win and win[0][0] < cutoff:
                win.popleft()
            if not win:
                stale_keys.append(bssid)
        for bssid in stale_keys:
            self._ambient_windows.pop(bssid, None)
            self._ambient_ewmas.pop(bssid, None)

        prev_ewmas: Dict[str, Optional[float]] = {}
        prior_vals_by_bssid: Dict[str, List[float]] = {}
        for item in fresh_top_k:
            bssid = item["bssid"]
            rssi = item["rssi_dbm"]
            win = self._ambient_windows.setdefault(bssid, collections.deque())
            prior_vals_by_bssid.setdefault(bssid, [v for _, v in win])
            win.append((mono_ts, rssi))
            prev_ewmas[bssid] = self._ambient_ewmas.get(bssid)
            if bssid not in self._ambient_ewmas:
                self._ambient_ewmas[bssid] = rssi
            else:
                a = self.cfg.ewma_alpha
                self._ambient_ewmas[bssid] = a * rssi + (1.0 - a) * self._ambient_ewmas[bssid]

        short_win_s = max(self.cfg.short_window_s, self.cfg.ambient_short_window_s)
        short_cutoff = mono_ts - short_win_s
        min_warmup_samples = max(2, int(self.cfg.ambient_warmup_samples))

        if not self._ambient_warmup_latched:
            warmed_bssids = sum(
                1
                for item in top_k
                if len(self._ambient_windows.get(item["bssid"], ())) >= min_warmup_samples
            )
            if warmed_bssids >= MIN_AMBIENT_BSSIDS:
                self._ambient_warmup_latched = True

        per_bssid_vars: List[float] = []
        per_bssid_abs_z: List[float] = []
        bssid_vectors: List[Dict[str, Any]] = []
        total_full_samples = 0
        total_short_samples = 0

        for item in fresh_top_k:
            bssid = item["bssid"]
            rssi = item["rssi_dbm"]
            freq_mhz = item.get("freq_mhz")
            win = self._ambient_windows.get(bssid)
            if not win:
                continue
            full_vals = [v for _, v in win]
            short_vals = [v for t, v in win if t >= short_cutoff]
            total_full_samples += len(full_vals)
            total_short_samples += len(short_vals)
            cur_ewma = self._ambient_ewmas[bssid]

            if not self._ambient_warmup_latched:
                bssid_vectors.append(
                    {
                        "bssid": bssid,
                        "freq_mhz": freq_mhz,
                        "rssi_dbm": round(rssi, 3),
                        "ewma_dbm": round(cur_ewma, 3),
                        "short_var": None,
                        "z_score": None,
                    }
                )
                continue

            if len(short_vals) >= 2:
                var_vals = short_vals
            elif len(full_vals) >= 2:
                var_vals = full_vals[-min_warmup_samples:]
            else:
                bssid_vectors.append(
                    {
                        "bssid": bssid,
                        "freq_mhz": freq_mhz,
                        "rssi_dbm": round(rssi, 3),
                        "ewma_dbm": round(cur_ewma, 3),
                        "short_var": None,
                        "z_score": None,
                    }
                )
                continue

            s_mean = sum(var_vals) / len(var_vals)
            s_var = sum((x - s_mean) ** 2 for x in var_vals) / max(1, len(var_vals) - 1)
            b_std = self._prior_baseline_std(prior_vals_by_bssid.get(bssid, ()))
            ref_ewma = prev_ewmas.get(bssid)
            if ref_ewma is None:
                ref_ewma = cur_ewma
            z_val = (rssi - ref_ewma) / b_std
            per_bssid_vars.append(s_var)
            per_bssid_abs_z.append(abs(z_val))
            bssid_vectors.append(
                {
                    "bssid": bssid,
                    "freq_mhz": freq_mhz,
                    "rssi_dbm": round(rssi, 3),
                    "ewma_dbm": round(cur_ewma, 3),
                    "short_var": round(s_var, 4),
                    "z_score": round(z_val, 4),
                }
            )

        strongest = fresh_top_k[0]
        strongest_rssi = strongest["rssi_dbm"]
        strongest_ewma = self._ambient_ewmas[strongest["bssid"]]

        if not self._ambient_warmup_latched:
            self._state = "STANDBY"
            self._reason = "WARMUP"
            out: Dict[str, Any] = {
                "state": self._state,
                "prev_state": prev_state,
                "state_changed": (self._state != prev_state or self._link_status != prev_link),
                "link_status": self._link_status,
                "reason": self._reason,
                "source": "scan_results",
                "sensing_mode": "unassociated_scan",
                "bssid": None,
                "roam_count": self.roam_count,
                "ambient_bssid_count": ambient_count,
                "rssi_dbm": round(strongest_rssi, 3),
                "ewma_dbm": round(strongest_ewma, 3),
                "variance": None,
                "std_dbm": None,
                "z_score": None,
                "bssid_vectors": bssid_vectors,
                "window_samples": total_full_samples,
                "short_window_samples": total_short_samples,
                "warmup_complete": False,
                "reconnect_count": self._reconnect_count,
            }
            self._last_ambient_result = dict(out)
            return out

        min_scored_bssids = 1 if stale_bssid_count > 0 else MIN_AMBIENT_BSSIDS
        if len(per_bssid_vars) < min_scored_bssids:
            # Severe post-warmup stall: hold prior live state without reverting to WARMUP
            prior = self._last_ambient_result or {}
            out = {
                "state": self._state,
                "prev_state": prev_state,
                "state_changed": (self._state != prev_state or self._link_status != prev_link),
                "link_status": self._link_status,
                "reason": self._reason,
                "source": "scan_results",
                "sensing_mode": "unassociated_scan",
                "bssid": None,
                "roam_count": self.roam_count,
                "ambient_bssid_count": ambient_count,
                "rssi_dbm": round(strongest_rssi, 3),
                "ewma_dbm": round(strongest_ewma, 3),
                "variance": prior.get("variance"),
                "std_dbm": prior.get("std_dbm"),
                "z_score": prior.get("z_score"),
                "bssid_vectors": bssid_vectors,
                "window_samples": total_full_samples,
                "short_window_samples": total_short_samples,
                "warmup_complete": True,
                "reconnect_count": self._reconnect_count,
            }
            self._last_ambient_result = dict(out)
            return out

        # Peak perturbation scoring across fresh BSSIDs avoids diluting localized single-AP motion
        agg_var = max(per_bssid_vars)
        agg_std = math.sqrt(agg_var)
        agg_z = max(per_bssid_abs_z)

        enter_motion = (
            agg_var >= self.cfg.variance_threshold
            or agg_z >= self.cfg.z_threshold
        )
        clear_var_thresh = self.cfg.variance_threshold * self.cfg.hysteresis_ratio
        clear_z_thresh = self.cfg.z_threshold * self.cfg.hysteresis_ratio
        stay_motion = (
            self._state == "MOTION"
            and (agg_var >= clear_var_thresh or agg_z >= clear_z_thresh)
        )

        if enter_motion or stay_motion:
            self._state = "MOTION"
            if agg_var >= self.cfg.variance_threshold:
                self._reason = "VARIANCE_EXCEEDED"
            elif agg_z >= self.cfg.z_threshold:
                self._reason = "ZSCORE_EXCEEDED"
            else:
                self._reason = "HYSTERESIS_HOLD"
        else:
            self._state = "STILL"
            self._reason = "OK"

        out = {
            "state": self._state,
            "prev_state": prev_state,
            "state_changed": (self._state != prev_state or self._link_status != prev_link),
            "link_status": self._link_status,
            "reason": self._reason,
            "source": "scan_results",
            "sensing_mode": "unassociated_scan",
            "bssid": None,
            "roam_count": self.roam_count,
            "ambient_bssid_count": ambient_count,
            "rssi_dbm": round(strongest_rssi, 3),
            "ewma_dbm": round(strongest_ewma, 3),
            "variance": round(agg_var, 4),
            "std_dbm": round(agg_std, 4),
            "z_score": round(agg_z, 4),
            "bssid_vectors": bssid_vectors,
            "window_samples": total_full_samples,
            "short_window_samples": total_short_samples,
            "warmup_complete": True,
            "reconnect_count": self._reconnect_count,
        }
        self._last_ambient_result = dict(out)
        return out

    def update(
        self,
        mono_ts: float,
        reading: Optional[Dict[str, Any]],
        error_reason: Optional[str] = None,
    ) -> Dict[str, Any]:
        prev_state = self._state
        prev_link = self._link_status
        prev_reason = self._reason

        if reading is not None and reading.get("sensing_mode") == "unassociated_scan":
            return self._update_unassociated_scan(mono_ts, reading, prev_state, prev_link)

        if reading is None or not is_valid_rssi(reading.get("rssi_dbm")):
            self.reset_window()
            self.reset_ambient_windows()
            self.current_bssid = None
            self._in_roam_warmup = False
            self._last_source = None
            self._last_roam_guard_active = None
            self._sensing_mode = "standby"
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
                "sensing_mode": self._sensing_mode,
                "bssid": None,
                "roam_count": self.roam_count,
                "roam_guard_active": False,
                "degraded_reason": None,
                "ambient_bssid_count": 0,
                "rssi_dbm": None,
                "ewma_dbm": None,
                "variance": None,
                "std_dbm": None,
                "z_score": None,
                "bssid_vectors": [],
                "window_samples": 0,
                "short_window_samples": 0,
                "warmup_complete": False,
                "reconnect_count": self._reconnect_count,
            }

        # Switching from unassociated scan back to associated link resets windows
        if self._sensing_mode == "unassociated_scan":
            self.reset_ambient_windows()
            self.reset_window()
            self.current_bssid = None
            self._in_roam_warmup = False
            self._last_source = None
            self._last_roam_guard_active = None
        self._sensing_mode = "associated"

        source = reading.get("source", "unknown")
        rssi = float(reading["rssi_dbm"])
        raw_bssid = reading.get("bssid")
        bssid = raw_bssid.strip().lower() if isinstance(raw_bssid, str) and raw_bssid.strip() else None
        if "roam_guard_active" in reading:
            roam_guard_active = bool(reading["roam_guard_active"])
        else:
            roam_guard_active = bssid is not None
        degraded_reason = reading.get("degraded_reason")
        if not roam_guard_active and degraded_reason is None and source == "proc_wireless":
            degraded_reason = "PROC_WIRELESS_FALLBACK"

        reconnected = prev_link == "STANDBY"
        roamed = False
        roam_guard_transition = (
            self._last_roam_guard_active is not None
            and self._last_roam_guard_active != roam_guard_active
        )
        if reconnected:
            self.reset_window()
            self._in_roam_warmup = False
            if self._had_live_before:
                self._reconnect_count += 1
            self._had_live_before = True
            self.current_bssid = bssid
        elif roam_guard_transition:
            self.reset_window()
            self._in_roam_warmup = False
            self.current_bssid = bssid if roam_guard_active else None
        elif bssid is not None:
            if self.current_bssid is not None and bssid != self.current_bssid:
                self.reset_window()
                self.roam_count += 1
                self.current_bssid = bssid
                self._in_roam_warmup = True
                roamed = True
            elif self.current_bssid is None:
                self.current_bssid = bssid

        self._last_source = source
        self._last_roam_guard_active = roam_guard_active

        self._link_status = "LIVE"

        # Prune samples older than the sliding window before capturing prior baseline
        cutoff = mono_ts - self.cfg.window_s
        while self._window and self._window[0][0] < cutoff:
            self._window.popleft()

        prior_vals = [v for _, v in self._window]
        self._window.append((mono_ts, rssi))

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

        min_var_samples = 1 if self.cfg.warmup_samples <= 1 else 2
        if (
            not self._warmup_latched
            and self._warmup_count >= self.cfg.warmup_samples
            and len(self._window) >= min_var_samples
        ):
            self._warmup_latched = True

        warmup_complete = self._warmup_latched

        assoc_freq_mhz = _coerce_freq_mhz(
            reading.get("frequency_mhz")
            if "frequency_mhz" in reading
            else (reading.get("freq_mhz") if "freq_mhz" in reading else reading.get("freq"))
        )

        if not warmup_complete:
            self._state = "STANDBY"
            self._reason = "AP_ROAM_WARMUP" if self._in_roam_warmup else "WARMUP"
            warmup_vectors: List[Dict[str, Any]] = (
                [
                    {
                        "bssid": bssid,
                        "freq_mhz": assoc_freq_mhz,
                        "rssi_dbm": round(rssi, 3),
                        "ewma_dbm": round(self._ewma, 3),
                        "short_var": None,
                        "z_score": None,
                    }
                ]
                if bssid is not None
                else []
            )
            out: Dict[str, Any] = {
                "state": self._state,
                "prev_state": prev_state,
                "state_changed": (
                    self._state != prev_state
                    or self._link_status != prev_link
                    or (roamed and self._reason != prev_reason)
                ),
                "link_status": self._link_status,
                "reason": self._reason,
                "source": reading.get("source", "unknown"),
                "sensing_mode": "associated",
                "bssid": bssid,
                "roam_count": self.roam_count,
                "roam_guard_active": roam_guard_active,
                "degraded_reason": degraded_reason,
                "ambient_bssid_count": 0,
                "rssi_dbm": round(rssi, 3),
                "ewma_dbm": round(self._ewma, 3),
                "variance": None,
                "std_dbm": None,
                "z_score": None,
                "bssid_vectors": warmup_vectors,
                "window_samples": len(full_vals),
                "short_window_samples": len(short_vals),
                "warmup_complete": False,
                "reconnect_count": self._reconnect_count,
            }
            for extra in ("link_speed_mbps", "noise_dbm", "frequency_mhz", "link_quality", "interface", "wpa_state"):
                if extra in reading:
                    out[extra] = reading[extra]
            return out

        self._in_roam_warmup = False

        if len(short_vals) >= min_var_samples:
            var_vals = short_vals
        elif len(full_vals) >= min_var_samples:
            var_vals = full_vals[-max(min_var_samples, int(self.cfg.warmup_samples)):]
        else:
            # Severe post-warmup stall: hold prior live state without emitting WARMUP
            held_var, held_std, held_z = (
                self._last_live_metrics if self._last_live_metrics is not None else (None, None, None)
            )
            held_vectors: List[Dict[str, Any]] = (
                [
                    {
                        "bssid": bssid,
                        "freq_mhz": assoc_freq_mhz,
                        "rssi_dbm": round(rssi, 3),
                        "ewma_dbm": round(self._ewma, 3),
                        "short_var": round(held_var, 4) if held_var is not None else None,
                        "z_score": round(held_z, 4) if held_z is not None else None,
                    }
                ]
                if bssid is not None
                else []
            )
            out = {
                "state": self._state,
                "prev_state": prev_state,
                "state_changed": (self._state != prev_state or self._link_status != prev_link),
                "link_status": self._link_status,
                "reason": self._reason,
                "source": reading.get("source", "unknown"),
                "sensing_mode": "associated",
                "bssid": bssid,
                "roam_count": self.roam_count,
                "roam_guard_active": roam_guard_active,
                "degraded_reason": degraded_reason,
                "ambient_bssid_count": 0,
                "rssi_dbm": round(rssi, 3),
                "ewma_dbm": round(self._ewma, 3),
                "variance": round(held_var, 4) if held_var is not None else None,
                "std_dbm": round(held_std, 4) if held_std is not None else None,
                "z_score": round(held_z, 4) if held_z is not None else None,
                "bssid_vectors": held_vectors,
                "window_samples": len(full_vals),
                "short_window_samples": len(short_vals),
                "warmup_complete": True,
                "reconnect_count": self._reconnect_count,
            }
            for extra in ("link_speed_mbps", "noise_dbm", "frequency_mhz", "link_quality", "interface", "wpa_state"):
                if extra in reading:
                    out[extra] = reading[extra]
            return out

        # Short-window sample variance (5-15 s)
        short_mean = sum(var_vals) / len(var_vals)
        denom_n = max(1, len(var_vals) - 1)
        short_var = sum((x - short_mean) ** 2 for x in var_vals) / denom_n
        short_std = math.sqrt(short_var)

        # Prior-window dispersion for z-score denominator (floored by quantization std)
        baseline_std = self._prior_baseline_std(prior_vals)
        ref_ewma = prev_ewma if prev_ewma is not None else self._ewma
        z_score = (rssi - ref_ewma) / baseline_std
        self._last_live_metrics = (short_var, short_std, z_score)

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
            if short_var >= self.cfg.variance_threshold:
                self._reason = "VARIANCE_EXCEEDED"
            elif abs(z_score) >= self.cfg.z_threshold:
                self._reason = "ZSCORE_EXCEEDED"
            else:
                self._reason = "HYSTERESIS_HOLD"
        else:
            self._state = "STILL"
            self._reason = "OK"

        assoc_vectors: List[Dict[str, Any]] = (
            [
                {
                    "bssid": bssid,
                    "freq_mhz": assoc_freq_mhz,
                    "rssi_dbm": round(rssi, 3),
                    "ewma_dbm": round(self._ewma, 3),
                    "short_var": round(short_var, 4),
                    "z_score": round(z_score, 4),
                }
            ]
            if bssid is not None
            else []
        )

        out = {
            "state": self._state,
            "prev_state": prev_state,
            "state_changed": (self._state != prev_state or self._link_status != prev_link),
            "link_status": self._link_status,
            "reason": self._reason,
            "source": reading.get("source", "unknown"),
            "sensing_mode": "associated",
            "bssid": bssid,
            "roam_count": self.roam_count,
            "roam_guard_active": roam_guard_active,
            "degraded_reason": degraded_reason,
            "ambient_bssid_count": 0,
            "rssi_dbm": round(rssi, 3),
            "ewma_dbm": round(self._ewma, 3),
            "variance": round(short_var, 4),
            "std_dbm": round(short_std, 4),
            "z_score": round(z_score, 4),
            "bssid_vectors": assoc_vectors,
            "window_samples": len(full_vals),
            "short_window_samples": len(short_vals),
            "warmup_complete": True,
            "reconnect_count": self._reconnect_count,
        }
        for extra in ("link_speed_mbps", "noise_dbm", "frequency_mhz", "link_quality", "interface", "wpa_state"):
            if extra in reading:
                out[extra] = reading[extra]
        return out


def atomic_write_json(path: str, payload: Dict[str, Any]) -> None:
    """Atomically write JSON payload via sibling temp file + os.fsync + os.replace."""
    _runtime_write_json_atomic(
        path,
        payload,
        indent=None,
        sort_keys=True,
        separators=(",", ":"),
    )


# ---------------------------------------------------------------------------
# Opt-in read-only reader helpers (never modify rf.db or lab runtime files)
# ---------------------------------------------------------------------------

def _reject_json_constant(constant: str) -> Any:
    raise ValueError(f"non-RFC8259 JSON constant: {constant}")


def read_motion_state(state_path: str = DEFAULT_STATE_FILE) -> Dict[str, Any]:
    """Read-only loader for wifi_motion_state.json.

    Returns an explicit STANDBY record if the state file is missing or unreadable.
    """
    try:
        try:
            os.lstat(state_path)
        except FileNotFoundError:
            return {
                "state": "STANDBY",
                "link_status": "STANDBY",
                "reason": "STATE_FILE_MISSING",
                "source": "none",
                "sensing_mode": "standby",
                "bssid": None,
                "roam_count": 0,
                "ambient_bssid_count": 0,
                "rssi_dbm": None,
                "ewma_dbm": None,
                "variance": None,
                "std_dbm": None,
                "z_score": None,
                "bssid_vectors": [],
                "recent_observations": [],
                "state_path": state_path,
            }
        raw = _read_regular_file_bytes(state_path, max_bytes=DEFAULT_MAX_JSON_READ_BYTES)
        if raw is None:
            raise OSError("refused non-regular, symlink, oversized, or unreadable state file")
        data = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
        if not isinstance(data, dict):
            raise ValueError("state file root is not a JSON object")
        return data
    except Exception as exc:
        return {
            "state": "STANDBY",
            "link_status": "STANDBY",
            "reason": f"STATE_READ_ERROR:{type(exc).__name__}",
            "source": "none",
            "sensing_mode": "standby",
            "bssid": None,
            "roam_count": 0,
            "ambient_bssid_count": 0,
            "rssi_dbm": None,
            "ewma_dbm": None,
            "variance": None,
            "std_dbm": None,
            "z_score": None,
            "bssid_vectors": [],
            "recent_observations": [],
            "state_path": state_path,
        }


def read_motion_events(
    events_path: str = DEFAULT_EVENTS_FILE,
    limit: int = 50,
    transitions_only: bool = False,
) -> List[Dict[str, Any]]:
    """Read-only tail loader for wifi_motion_events.jsonl."""
    if limit <= 0:
        return []
    raw = _read_regular_file_bytes(events_path, max_bytes=DEFAULT_MAX_JSONL_READ_BYTES)
    if raw is None:
        return []
    buf: Deque[Dict[str, Any]] = collections.deque(maxlen=limit)
    decoded = raw.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    for line in decoded.split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line, parse_constant=_reject_json_constant)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        if transitions_only and rec.get("event") != "state_transition":
            continue
        buf.append(rec)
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
    if ts_epoch is not None:
        if (
            isinstance(ts_epoch, (int, float))
            and not isinstance(ts_epoch, bool)
            and math.isfinite(ts_epoch)
        ):
            age_s = round(max(0.0, now - float(ts_epoch)), 2)
            stale = age_s > stale_after_s
        else:
            stale = True

    summary_doc: Dict[str, Any] = {
        "state": state.get("state", "STANDBY"),
        "link_status": state.get("link_status", "STANDBY"),
        "reason": state.get("reason", "UNKNOWN"),
        "source": state.get("source", "none"),
        "sensing_mode": state.get("sensing_mode", "standby"),
        "bssid": state.get("bssid"),
        "roam_count": state.get("roam_count", 0),
        "roam_guard_active": state.get("roam_guard_active", False),
        "degraded_reason": state.get("degraded_reason"),
        "ambient_bssid_count": state.get("ambient_bssid_count", 0),
        "ts": state.get("ts"),
        "age_s": age_s,
        "stale": stale,
        "rssi_dbm": state.get("rssi_dbm"),
        "ewma_dbm": state.get("ewma_dbm"),
        "variance": state.get("variance"),
        "std_dbm": state.get("std_dbm"),
        "z_score": state.get("z_score"),
        "bssid_vectors": state.get("bssid_vectors", []),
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
    for fusion_key in (
        "fused_state",
        "fused_confidence",
        "lte_variance",
        "ble_variance",
        "radio_sources",
    ):
        if fusion_key in state:
            summary_doc[fusion_key] = state[fusion_key]
    return summary_doc


def format_summary(summary: Dict[str, Any], width: Optional[int] = None) -> str:
    """Format a read-only summary dictionary for terminal display."""
    w = resolve_terminal_width(width)
    tier = select_layout_tier(w)

    def _fmt(val: Any, suffix: str = "") -> str:
        if val is None:
            return "--"
        return f"{val}{suffix}"

    lines: List[str] = []
    lines.extend(
        render_banner(
            "Wi-Fi Motion Lab Summary (read-only)",
            width=w,
            compact_title="Wi-Fi Motion Lab Summary",
        )
    )

    updated_str = (
        f"{_fmt(summary.get('ts'))} "
        f"(age={_fmt(summary.get('age_s'), 's')}{' STALE' if summary.get('stale') else ''})"
    )
    stats_str = (
        f"total={_fmt(summary.get('samples_total'))} "
        f"live={_fmt(summary.get('samples_live'))} "
        f"dropped={_fmt(summary.get('samples_dropped'))} "
        f"({_fmt(summary.get('drop_rate_pct'), '%')}) "
        f"reconnects={_fmt(summary.get('reconnect_count'))}"
    )

    if tier == TIER_NARROW:
        narrow_items = [
            ("State", summary.get("state")),
            ("Link", summary.get("link_status")),
            ("Reason", summary.get("reason")),
            ("Mode", summary.get("sensing_mode")),
            ("BSSID", _fmt(summary.get("bssid"))),
            ("Roams", _fmt(summary.get("roam_count"))),
            ("Ambient BSSIDs", _fmt(summary.get("ambient_bssid_count"))),
            ("Source", summary.get("source")),
            ("Updated", updated_str),
            ("RSSI / EWMA", f"{_fmt(summary.get('rssi_dbm'), ' dBm')} / {_fmt(summary.get('ewma_dbm'), ' dBm')}"),
            ("Var / Std", f"{_fmt(summary.get('variance'), ' dB^2')} / {_fmt(summary.get('std_dbm'), ' dB')}"),
            ("Z-Score", _fmt(summary.get("z_score"))),
            (
                "Window",
                f"full={_fmt(summary.get('window_samples'))} "
                f"short={_fmt(summary.get('short_window_samples'))} "
                f"warmup={_fmt(summary.get('warmup_complete'))}",
            ),
            ("Stats", stats_str),
        ]
        if "fused_state" in summary:
            narrow_items.append(
                (
                    "Fusion",
                    f"{_fmt(summary.get('fused_state'))} "
                    f"(conf={_fmt(summary.get('fused_confidence'))}, "
                    f"lte_var={_fmt(summary.get('lte_variance'))}, "
                    f"ble_var={_fmt(summary.get('ble_variance'))})",
                )
            )
        lines.extend(render_kv_section(narrow_items, width=w))
    else:
        kv_items = [
            (
                "State",
                f"{summary.get('state')} (link={summary.get('link_status')}, reason={summary.get('reason')})",
            ),
            (
                "Mode",
                f"{summary.get('sensing_mode')} | BSSID: {_fmt(summary.get('bssid'))} | "
                f"Roams: {_fmt(summary.get('roam_count'))} | "
                f"Ambient BSSIDs: {_fmt(summary.get('ambient_bssid_count'))}",
            ),
            ("Source", f"{summary.get('source')} | Updated: {updated_str}"),
            (
                "RSSI / EWMA",
                f"{_fmt(summary.get('rssi_dbm'), ' dBm')} / {_fmt(summary.get('ewma_dbm'), ' dBm')}",
            ),
            (
                "Var / Std",
                f"{_fmt(summary.get('variance'), ' dB^2')} / {_fmt(summary.get('std_dbm'), ' dB')} | "
                f"Z-Score: {_fmt(summary.get('z_score'))}",
            ),
            (
                "Window",
                f"full={_fmt(summary.get('window_samples'))} "
                f"short={_fmt(summary.get('short_window_samples'))} "
                f"warmup={_fmt(summary.get('warmup_complete'))}",
            ),
            ("Stats", stats_str),
        ]
        if "fused_state" in summary:
            kv_items.append(
                (
                    "Fusion",
                    f"{_fmt(summary.get('fused_state'))} "
                    f"(conf={_fmt(summary.get('fused_confidence'))}, "
                    f"lte_var={_fmt(summary.get('lte_variance'))}, "
                    f"ble_var={_fmt(summary.get('ble_variance'))})",
                )
            )
        lines.extend(render_kv_section(kv_items, width=w, label_width=11))

    transitions = summary.get("recent_transitions") or []
    if transitions:
        lines.extend(wrap_text(f"Recent Transitions ({len(transitions)}):", w))
        if tier == TIER_NARROW:
            cards = []
            for ev in transitions:
                heading = f"{ev.get('prev_state', '?')} -> {ev.get('state', '?')}"
                fields = [
                    ("ts", ev.get("ts", "--")),
                    ("reason", ev.get("reason", "?")),
                    (
                        "metrics",
                        f"rssi={_fmt(ev.get('rssi_dbm'))} "
                        f"var={_fmt(ev.get('variance'))} "
                        f"z={_fmt(ev.get('z_score'))}",
                    ),
                ]
                cards.append((heading, fields))
            lines.extend(render_kv_cards(cards, width=w))
        else:
            for ev in transitions:
                ev_line = (
                    f"{ev.get('ts', '--')} {ev.get('prev_state', '?')} -> {ev.get('state', '?')} "
                    f"(reason={ev.get('reason', '?')}, rssi={_fmt(ev.get('rssi_dbm'))}, "
                    f"var={_fmt(ev.get('variance'))}, z={_fmt(ev.get('z_score'))})"
                )
                lines.extend(
                    wrap_text(
                        ev_line,
                        w,
                        initial_indent="  ",
                        subsequent_indent="    ",
                    )
                )
    else:
        lines.extend(wrap_text("Recent Transitions: none", w))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Optional embedded read-only LTE & BLE readers and multi-radio fusion
# ---------------------------------------------------------------------------


def _coerce_finite_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        fval = float(value)
        return fval if math.isfinite(fval) else None
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            fval = float(raw)
        except ValueError:
            return None
        return fval if math.isfinite(fval) else None
    return None


def _extract_ts_epoch(
    record: Mapping[str, Any],
    keys: Sequence[str] = ("ts", "ts_epoch", "rx_ts", "last_frame_ts", "timestamp"),
) -> Optional[float]:
    for key in keys:
        val = record.get(key)
        if val is None or isinstance(val, bool):
            continue
        fval = _coerce_finite_float(val)
        if fval is not None:
            return fval
        if isinstance(val, str):
            raw = val.strip()
            if not raw:
                continue
            try:
                iso = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
                dt = datetime.datetime.fromisoformat(iso)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=datetime.timezone.utc)
                epoch = dt.timestamp()
                if math.isfinite(epoch):
                    return epoch
            except ValueError:
                continue
    return None


def _sample_variance(values: Sequence[float]) -> Optional[float]:
    n = len(values)
    if n < 2:
        return None
    mean = sum(values) / n
    return sum((x - mean) ** 2 for x in values) / (n - 1)


def _read_regular_tail_bytes(
    path: str,
    max_bytes: int = DEFAULT_MAX_SECONDARY_READ_BYTES,
) -> Tuple[Optional[bytes], Optional[Tuple[int, int, int]], Optional[str]]:
    """Read up to ``max_bytes`` from the tail of a regular non-symlink file (read-only).

    Returns ``(data, stat_sig, error_code)`` where ``stat_sig`` is
    ``(st_ino, st_mtime_ns, st_size)`` and ``error_code`` is None on success.
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = -1
    try:
        try:
            fd = os.open(path, flags)
        except FileNotFoundError:
            return None, None, "FILE_MISSING"
        except OSError:
            return None, None, "UNSAFE_OR_UNREADABLE"

        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, None, "NON_REGULAR_FILE"

        sig = (st.st_ino, st.st_mtime_ns, st.st_size)
        truncated = False
        if st.st_size > max_bytes:
            os.lseek(fd, st.st_size - max_bytes, os.SEEK_SET)
            truncated = True

        chunks: List[bytes] = []
        remaining = max_bytes
        while remaining > 0:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
        if truncated:
            nl = raw.find(b"\n")
            if nl >= 0:
                raw = raw[nl + 1 :]
        return raw, sig, None
    except OSError:
        return None, None, "READ_ERROR"
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _stat_regular_file(path: str) -> Tuple[Optional[Tuple[int, int, int]], Optional[str]]:
    """Non-following lstat check returning ``((ino, mtime_ns, size), None)`` for regular files."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None, "FILE_MISSING"
    except OSError:
        return None, "READ_ERROR"
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return None, "NON_REGULAR_FILE"
    return (st.st_ino, st.st_mtime_ns, st.st_size), None


def _parse_json_or_jsonl(
    raw: bytes,
    *,
    max_records: int = DEFAULT_MAX_SECONDARY_JSONL_RECORDS,
) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]], Optional[str]]:
    """Parse bytes as either a single JSON object or bounded tail of newline-delimited JSON objects."""
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        return None, [], "EMPTY_FILE"
    try:
        obj = json.loads(text, parse_constant=_reject_json_constant)
        if isinstance(obj, dict):
            return obj, [], None
    except ValueError:
        pass

    buf: Deque[Dict[str, Any]] = collections.deque(maxlen=max_records)
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        s = line.strip()
        if not s:
            continue
        try:
            rec = json.loads(s, parse_constant=_reject_json_constant)
        except ValueError:
            continue
        if isinstance(rec, dict):
            buf.append(rec)
    if not buf:
        return None, [], "MALFORMED_JSON"
    return None, list(buf), None


def _normalize_variance_score(variance: float, threshold: float) -> float:
    """Map non-negative variance onto a bounded [0.0, 1.0] motion score.

    At ``variance == threshold`` the score is 0.60 (above the 0.50 decision
    boundary); values above threshold saturate smoothly to 1.0 at 2.5x.
    """
    ratio = max(0.0, float(variance)) / max(1e-6, float(threshold))
    if ratio <= 1.0:
        return round(min(1.0, 0.6 * ratio), 4)
    return round(min(1.0, 0.6 + 0.4 * min(1.0, (ratio - 1.0) / 1.5)), 4)


class LteStateReader:
    """Lightweight read-only reader for ``lte_phy_tap_state.json`` and sibling 0xB112 JSONL."""

    def __init__(
        self,
        state_file: str,
        *,
        max_age_s: float = DEFAULT_SECONDARY_MAX_AGE_S,
        max_read_bytes: int = DEFAULT_MAX_SECONDARY_READ_BYTES,
    ) -> None:
        self.state_file = state_file
        self.max_age_s = require_positive_float(max_age_s, "secondary_max_age_s")
        self.max_read_bytes = require_int(max_read_bytes, "max_read_bytes", min_value=1024)
        self._cached_sig: Optional[Tuple[int, int, int]] = None
        self._cached_obj: Optional[Dict[str, Any]] = None
        self._cached_records: List[Dict[str, Any]] = []
        self._cached_parse_err: Optional[str] = None
        self._rolling_rssi: Deque[Tuple[float, float]] = collections.deque(
            maxlen=DEFAULT_SECONDARY_WINDOW_MAX_LEN
        )
        self._last_rolling_ts: Optional[float] = None

    def _standby(
        self,
        reason: str,
        *,
        age_s: Optional[float] = None,
        sample_count: int = 0,
        rssi_dbm: Optional[float] = None,
    ) -> Dict[str, Any]:
        return {
            "status": "STANDBY",
            "reason": reason,
            "fresh": False,
            "age_s": age_s,
            "variance": None,
            "rssi_dbm": rssi_dbm,
            "sample_count": sample_count,
            "source_path": self.state_file,
        }

    def _read_sibling_phy_tap_rssis(self, cutoff: float) -> List[float]:
        parent = os.path.dirname(self.state_file)
        if not parent:
            return []
        phy_dir = os.path.join(parent, "phy_tap")
        try:
            if not os.path.isdir(phy_dir) or os.path.islink(phy_dir):
                return []
            jsonl_files = sorted(
                os.path.join(phy_dir, name)
                for name in os.listdir(phy_dir)
                if name.endswith(".jsonl")
            )
        except OSError:
            return []
        if not jsonl_files:
            return []

        rssis: List[float] = []
        for path in jsonl_files[-2:]:
            raw, _, err = _read_regular_tail_bytes(path, max_bytes=self.max_read_bytes)
            if err or raw is None:
                continue
            _, records, parse_err = _parse_json_or_jsonl(raw)
            if parse_err:
                continue
            for rec in records:
                if rec.get("type") != "phy_0xb112" and rec.get("log_code") != "0xB112":
                    continue
                ts = _extract_ts_epoch(rec, keys=("rx_ts", "ts_epoch", "ts"))
                if ts is None or ts < cutoff:
                    continue
                rssi = _coerce_finite_float(rec.get("rssi_ant0_dbm"))
                if rssi is None:
                    rssi = _coerce_finite_float(rec.get("rssi_dbm"))
                if rssi is not None and MIN_VALID_LTE_RSSI_DBM <= rssi <= MAX_VALID_LTE_RSSI_DBM:
                    rssis.append(rssi)
        return rssis

    def read(self, wall_now: float) -> Dict[str, Any]:
        sig, stat_err = _stat_regular_file(self.state_file)
        if stat_err is not None:
            self._cached_sig = None
            self._cached_obj = None
            self._cached_records = []
            self._cached_parse_err = None
            return self._standby(f"LTE_{stat_err}")

        if sig != self._cached_sig:
            raw, new_sig, read_err = _read_regular_tail_bytes(
                self.state_file, max_bytes=self.max_read_bytes
            )
            if read_err is not None or raw is None:
                self._cached_sig = None
                return self._standby(f"LTE_{read_err or 'READ_ERROR'}")
            obj, records, parse_err = _parse_json_or_jsonl(raw)
            self._cached_sig = new_sig
            self._cached_obj = obj
            self._cached_records = records
            self._cached_parse_err = parse_err

        if self._cached_parse_err is not None:
            return self._standby(f"LTE_{self._cached_parse_err}")

        cutoff = wall_now - self.max_age_s

        # Direct JSONL file of 0xB112 frames
        if self._cached_obj is None:
            rssis: List[float] = []
            newest_ts: Optional[float] = None
            for rec in self._cached_records:
                if (
                    "type" in rec
                    and rec.get("type") != "phy_0xb112"
                    and rec.get("log_code") != "0xB112"
                ):
                    continue
                ts = _extract_ts_epoch(rec, keys=("rx_ts", "ts_epoch", "ts"))
                if ts is None:
                    continue
                if newest_ts is None or ts > newest_ts:
                    newest_ts = ts
                if ts < cutoff:
                    continue
                rssi = _coerce_finite_float(rec.get("rssi_ant0_dbm"))
                if rssi is None:
                    rssi = _coerce_finite_float(rec.get("rssi_dbm"))
                if rssi is None:
                    rssi = _coerce_finite_float(rec.get("rssi"))
                if rssi is not None and MIN_VALID_LTE_RSSI_DBM <= rssi <= MAX_VALID_LTE_RSSI_DBM:
                    rssis.append(rssi)
            if newest_ts is None:
                return self._standby("LTE_NO_TIMESTAMP")
            age_s = round(max(0.0, wall_now - newest_ts), 2)
            if newest_ts < cutoff:
                return self._standby("LTE_STATE_STALE", age_s=age_s)
            var = _sample_variance(rssis)
            if var is None:
                return self._standby(
                    "LTE_INSUFFICIENT_SAMPLES",
                    age_s=age_s,
                    sample_count=len(rssis),
                    rssi_dbm=round(rssis[-1], 3) if rssis else None,
                )
            return {
                "status": "LIVE",
                "reason": "OK",
                "fresh": True,
                "age_s": age_s,
                "variance": round(var, 4),
                "rssi_dbm": round(sum(rssis) / len(rssis), 3),
                "sample_count": len(rssis),
                "source_path": self.state_file,
            }

        # Standard lte_phy_tap_state.json object
        obj = self._cached_obj
        raw_status = obj.get("status")
        if isinstance(raw_status, str) and raw_status.strip().upper() != "LIVE":
            reason = str(obj.get("reason") or raw_status).strip() or "LTE_STANDBY"
            return self._standby(reason)

        ts = _extract_ts_epoch(obj, keys=("ts", "ts_epoch", "last_frame_ts"))
        if ts is None:
            return self._standby("LTE_NO_TIMESTAMP")
        age_s = round(max(0.0, wall_now - ts), 2)
        if ts < cutoff:
            return self._standby("LTE_STATE_STALE", age_s=age_s)

        # 1. Explicit variance field in state JSON
        for var_key in ("rssi_var", "lte_variance", "rssi_variance", "variance"):
            val = _coerce_finite_float(obj.get(var_key))
            if val is not None and val >= 0.0:
                rssi = _coerce_finite_float(obj.get("rssi_ant0_dbm"))
                if rssi is None:
                    rssi = _coerce_finite_float(obj.get("rssi_dbm"))
                if rssi is None:
                    rssi = _coerce_finite_float(obj.get("rssi_mean_dbm"))
                sample_count = obj.get("sample_count")
                if not isinstance(sample_count, int) or isinstance(sample_count, bool):
                    sample_count = obj.get("frames_0xb112")
                if not isinstance(sample_count, int) or isinstance(sample_count, bool):
                    sample_count = 1
                return {
                    "status": "LIVE",
                    "reason": "OK",
                    "fresh": True,
                    "age_s": age_s,
                    "variance": round(val, 4),
                    "rssi_dbm": round(rssi, 3) if rssi is not None else None,
                    "sample_count": max(0, sample_count),
                    "source_path": self.state_file,
                }

        # 2. Explicit rssi_samples array in state JSON
        raw_samples = obj.get("rssi_samples")
        if isinstance(raw_samples, list):
            vals = []
            for item in raw_samples:
                v = _coerce_finite_float(item)
                if v is not None and MIN_VALID_LTE_RSSI_DBM <= v <= MAX_VALID_LTE_RSSI_DBM:
                    vals.append(v)
            var = _sample_variance(vals)
            if var is not None:
                return {
                    "status": "LIVE",
                    "reason": "OK",
                    "fresh": True,
                    "age_s": age_s,
                    "variance": round(var, 4),
                    "rssi_dbm": round(sum(vals) / len(vals), 3),
                    "sample_count": len(vals),
                    "source_path": self.state_file,
                }

        # 3. Sibling phy_tap/*.jsonl 0xB112 records (standard lte_phy_tap.py layout)
        sibling_rssis = self._read_sibling_phy_tap_rssis(cutoff)
        if len(sibling_rssis) >= 2:
            var = _sample_variance(sibling_rssis)
            if var is not None:
                return {
                    "status": "LIVE",
                    "reason": "OK",
                    "fresh": True,
                    "age_s": age_s,
                    "variance": round(var, 4),
                    "rssi_dbm": round(sum(sibling_rssis) / len(sibling_rssis), 3),
                    "sample_count": len(sibling_rssis),
                    "source_path": self.state_file,
                }

        # 4. Inline single RSSI sample tracked in bounded rolling window across ticks
        inline_rssi = _coerce_finite_float(obj.get("rssi_ant0_dbm"))
        if inline_rssi is None:
            inline_rssi = _coerce_finite_float(obj.get("rssi_dbm"))
        if inline_rssi is not None and MIN_VALID_LTE_RSSI_DBM <= inline_rssi <= MAX_VALID_LTE_RSSI_DBM:
            while self._rolling_rssi and self._rolling_rssi[0][0] < cutoff:
                self._rolling_rssi.popleft()
            if self._last_rolling_ts is None or ts > self._last_rolling_ts:
                self._rolling_rssi.append((ts, inline_rssi))
                self._last_rolling_ts = ts
            vals = [v for _, v in self._rolling_rssi]
            var = _sample_variance(vals)
            if var is not None:
                return {
                    "status": "LIVE",
                    "reason": "OK",
                    "fresh": True,
                    "age_s": age_s,
                    "variance": round(var, 4),
                    "rssi_dbm": round(sum(vals) / len(vals), 3),
                    "sample_count": len(vals),
                    "source_path": self.state_file,
                }
            return self._standby(
                "LTE_INSUFFICIENT_SAMPLES",
                age_s=age_s,
                sample_count=len(vals),
                rssi_dbm=round(inline_rssi, 3),
            )

        return self._standby(
            "LTE_INSUFFICIENT_SAMPLES",
            age_s=age_s,
            sample_count=len(sibling_rssis),
            rssi_dbm=round(sibling_rssis[-1], 3) if sibling_rssis else None,
        )


class BleStateReader:
    """Lightweight read-only reader for optional BLE JSONL or state JSON telemetry."""

    def __init__(
        self,
        state_file: str,
        *,
        max_age_s: float = DEFAULT_SECONDARY_MAX_AGE_S,
        max_read_bytes: int = DEFAULT_MAX_SECONDARY_READ_BYTES,
    ) -> None:
        self.state_file = state_file
        self.max_age_s = require_positive_float(max_age_s, "secondary_max_age_s")
        self.max_read_bytes = require_int(max_read_bytes, "max_read_bytes", min_value=1024)
        self._cached_sig: Optional[Tuple[int, int, int]] = None
        self._cached_obj: Optional[Dict[str, Any]] = None
        self._cached_records: List[Dict[str, Any]] = []
        self._cached_parse_err: Optional[str] = None
        self._rolling_rssi: Deque[Tuple[float, float]] = collections.deque(
            maxlen=DEFAULT_SECONDARY_WINDOW_MAX_LEN
        )
        self._last_rolling_ts: Optional[float] = None

    def _standby(
        self,
        reason: str,
        *,
        age_s: Optional[float] = None,
        sample_count: int = 0,
        device_count: int = 0,
    ) -> Dict[str, Any]:
        return {
            "status": "STANDBY",
            "reason": reason,
            "fresh": False,
            "age_s": age_s,
            "variance": None,
            "sample_count": sample_count,
            "device_count": device_count,
            "source_path": self.state_file,
        }

    @staticmethod
    def _extract_device_key(rec: Mapping[str, Any]) -> Optional[str]:
        for key in ("mac", "addr", "address", "device_id", "id"):
            val = rec.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip().lower()
        return None

    def _compute_records_result(
        self, records: Sequence[Dict[str, Any]], wall_now: float, cutoff: float
    ) -> Dict[str, Any]:
        newest_ts: Optional[float] = None
        latest_explicit_var: Optional[Tuple[float, float, int]] = None
        per_device: Dict[str, List[float]] = {}
        anon_rssis: List[float] = []

        for rec in records:
            ts = _extract_ts_epoch(rec)
            if ts is None:
                continue
            if newest_ts is None or ts > newest_ts:
                newest_ts = ts
            if ts < cutoff:
                continue
            raw_status = rec.get("status")
            if isinstance(raw_status, str) and raw_status.strip().upper() != "LIVE":
                continue

            for var_key in ("rssi_var", "ble_variance", "variance"):
                v = _coerce_finite_float(rec.get(var_key))
                if v is not None and v >= 0.0:
                    dev_cnt = rec.get("device_count")
                    if not isinstance(dev_cnt, int) or isinstance(dev_cnt, bool):
                        dev_cnt = 1
                    if latest_explicit_var is None or ts >= latest_explicit_var[0]:
                        latest_explicit_var = (ts, v, max(0, dev_cnt))
                    break

            rssi = _coerce_finite_float(rec.get("rssi_dbm"))
            if rssi is None:
                rssi = _coerce_finite_float(rec.get("rssi"))
            if rssi is not None and is_valid_rssi(rssi):
                dev_key = self._extract_device_key(rec)
                if dev_key is not None:
                    per_device.setdefault(dev_key, []).append(rssi)
                else:
                    anon_rssis.append(rssi)

        if newest_ts is None:
            return self._standby("BLE_NO_TIMESTAMP")
        age_s = round(max(0.0, wall_now - newest_ts), 2)
        if newest_ts < cutoff:
            return self._standby("BLE_STATE_STALE", age_s=age_s)

        if latest_explicit_var is not None:
            _, v, dev_cnt = latest_explicit_var
            return {
                "status": "LIVE",
                "reason": "OK",
                "fresh": True,
                "age_s": age_s,
                "variance": round(v, 4),
                "sample_count": len(records),
                "device_count": dev_cnt,
                "source_path": self.state_file,
            }

        dev_vars: List[float] = []
        total_samples = 0
        for vals in per_device.values():
            total_samples += len(vals)
            v = _sample_variance(vals)
            if v is not None:
                dev_vars.append(v)

        if dev_vars:
            agg_var = sum(dev_vars) / len(dev_vars)
            return {
                "status": "LIVE",
                "reason": "OK",
                "fresh": True,
                "age_s": age_s,
                "variance": round(agg_var, 4),
                "sample_count": total_samples,
                "device_count": len(per_device),
                "source_path": self.state_file,
            }

        if len(anon_rssis) >= 2:
            v = _sample_variance(anon_rssis)
            if v is not None:
                return {
                    "status": "LIVE",
                    "reason": "OK",
                    "fresh": True,
                    "age_s": age_s,
                    "variance": round(v, 4),
                    "sample_count": len(anon_rssis),
                    "device_count": 1,
                    "source_path": self.state_file,
                }

        return self._standby(
            "BLE_INSUFFICIENT_SAMPLES",
            age_s=age_s,
            sample_count=total_samples + len(anon_rssis),
            device_count=len(per_device),
        )

    def read(self, wall_now: float) -> Dict[str, Any]:
        sig, stat_err = _stat_regular_file(self.state_file)
        if stat_err is not None:
            self._cached_sig = None
            self._cached_obj = None
            self._cached_records = []
            self._cached_parse_err = None
            return self._standby(f"BLE_{stat_err}")

        if sig != self._cached_sig:
            raw, new_sig, read_err = _read_regular_tail_bytes(
                self.state_file, max_bytes=self.max_read_bytes
            )
            if read_err is not None or raw is None:
                self._cached_sig = None
                return self._standby(f"BLE_{read_err or 'READ_ERROR'}")
            obj, records, parse_err = _parse_json_or_jsonl(raw)
            self._cached_sig = new_sig
            self._cached_obj = obj
            self._cached_records = records
            self._cached_parse_err = parse_err

        if self._cached_parse_err is not None:
            return self._standby(f"BLE_{self._cached_parse_err}")

        cutoff = wall_now - self.max_age_s

        if self._cached_obj is None:
            return self._compute_records_result(self._cached_records, wall_now, cutoff)

        obj = self._cached_obj
        raw_status = obj.get("status")
        if isinstance(raw_status, str) and raw_status.strip().upper() != "LIVE":
            reason = str(obj.get("reason") or raw_status).strip() or "BLE_STANDBY"
            return self._standby(reason)

        ts = _extract_ts_epoch(obj)
        if ts is None:
            return self._standby("BLE_NO_TIMESTAMP")
        age_s = round(max(0.0, wall_now - ts), 2)
        if ts < cutoff:
            return self._standby("BLE_STATE_STALE", age_s=age_s)

        for var_key in ("rssi_var", "ble_variance", "variance"):
            v = _coerce_finite_float(obj.get(var_key))
            if v is not None and v >= 0.0:
                dev_cnt = obj.get("device_count")
                if not isinstance(dev_cnt, int) or isinstance(dev_cnt, bool):
                    dev_cnt = 1
                sample_cnt = obj.get("sample_count")
                if not isinstance(sample_cnt, int) or isinstance(sample_cnt, bool):
                    sample_cnt = 1
                return {
                    "status": "LIVE",
                    "reason": "OK",
                    "fresh": True,
                    "age_s": age_s,
                    "variance": round(v, 4),
                    "sample_count": max(0, sample_cnt),
                    "device_count": max(0, dev_cnt),
                    "source_path": self.state_file,
                }

        raw_samples = obj.get("rssi_samples")
        if isinstance(raw_samples, list):
            vals = [v for item in raw_samples if (v := _coerce_finite_float(item)) is not None and is_valid_rssi(v)]
            var = _sample_variance(vals)
            if var is not None:
                return {
                    "status": "LIVE",
                    "reason": "OK",
                    "fresh": True,
                    "age_s": age_s,
                    "variance": round(var, 4),
                    "sample_count": len(vals),
                    "device_count": 1,
                    "source_path": self.state_file,
                }

        inline_rssi = _coerce_finite_float(obj.get("rssi_dbm"))
        if inline_rssi is None:
            inline_rssi = _coerce_finite_float(obj.get("rssi"))
        if inline_rssi is not None and is_valid_rssi(inline_rssi):
            while self._rolling_rssi and self._rolling_rssi[0][0] < cutoff:
                self._rolling_rssi.popleft()
            if self._last_rolling_ts is None or ts > self._last_rolling_ts:
                self._rolling_rssi.append((ts, inline_rssi))
                self._last_rolling_ts = ts
            vals = [v for _, v in self._rolling_rssi]
            var = _sample_variance(vals)
            if var is not None:
                return {
                    "status": "LIVE",
                    "reason": "OK",
                    "fresh": True,
                    "age_s": age_s,
                    "variance": round(var, 4),
                    "sample_count": len(vals),
                    "device_count": 1,
                    "source_path": self.state_file,
                }
            return self._standby("BLE_INSUFFICIENT_SAMPLES", age_s=age_s, sample_count=len(vals))

        return self._standby("BLE_INSUFFICIENT_SAMPLES", age_s=age_s)


def compute_radio_fusion(
    wifi_res: Mapping[str, Any],
    *,
    wifi_variance_threshold: float = DEFAULT_VARIANCE_THRESHOLD,
    wifi_z_threshold: float = DEFAULT_Z_THRESHOLD,
    lte_reading: Optional[Mapping[str, Any]] = None,
    ble_reading: Optional[Mapping[str, Any]] = None,
    lte_variance_threshold: float = DEFAULT_LTE_VARIANCE_THRESHOLD,
    ble_variance_threshold: float = DEFAULT_BLE_VARIANCE_THRESHOLD,
    weights: Mapping[str, float] = DEFAULT_FUSION_WEIGHTS,
    motion_threshold: float = DEFAULT_FUSED_MOTION_THRESHOLD,
) -> Dict[str, Any]:
    """Compute weighted multi-radio fusion across Wi-Fi and optional fresh LTE/BLE sources.

    Degrades cleanly to Wi-Fi-only whenever secondary sources are disabled, absent,
    in STANDBY, or stale. Never synthesizes telemetry when all sources are STANDBY.
    """
    wifi_live = (
        wifi_res.get("link_status") == "LIVE"
        and wifi_res.get("state") != "STANDBY"
        and wifi_res.get("warmup_complete") is not False
    )
    wifi_var = _coerce_finite_float(wifi_res.get("variance"))
    wifi_z = _coerce_finite_float(wifi_res.get("z_score"))
    wifi_score: Optional[float] = None
    if wifi_live:
        var_ratio = (
            max(0.0, wifi_var) / max(1e-6, wifi_variance_threshold)
            if wifi_var is not None
            else 0.0
        )
        z_ratio = (
            abs(wifi_z) / max(1e-6, wifi_z_threshold)
            if wifi_z is not None
            else 0.0
        )
        raw_ratio = max(var_ratio, z_ratio)
        if raw_ratio <= 1.0:
            score = min(1.0, 0.6 * raw_ratio)
        else:
            score = min(1.0, 0.6 + 0.4 * min(1.0, (raw_ratio - 1.0) / 1.5))
        if wifi_res.get("state") == "MOTION" and score < 0.55:
            score = 0.55
        wifi_score = round(score, 4)

    lte_live = (
        lte_reading is not None
        and lte_reading.get("status") == "LIVE"
        and bool(lte_reading.get("fresh"))
        and _coerce_finite_float(lte_reading.get("variance")) is not None
    )
    lte_var = _coerce_finite_float(lte_reading.get("variance")) if lte_live and lte_reading else None
    lte_score = (
        _normalize_variance_score(lte_var, lte_variance_threshold)
        if lte_live and lte_var is not None
        else None
    )

    ble_live = (
        ble_reading is not None
        and ble_reading.get("status") == "LIVE"
        and bool(ble_reading.get("fresh"))
        and _coerce_finite_float(ble_reading.get("variance")) is not None
    )
    ble_var = _coerce_finite_float(ble_reading.get("variance")) if ble_live and ble_reading else None
    ble_score = (
        _normalize_variance_score(ble_var, ble_variance_threshold)
        if ble_live and ble_var is not None
        else None
    )

    active_base_weights: Dict[str, float] = {}
    if wifi_live and wifi_score is not None:
        active_base_weights["wifi"] = max(0.0, float(weights.get("wifi", 0.60)))
    if lte_live and lte_score is not None:
        active_base_weights["lte"] = max(0.0, float(weights.get("lte", 0.25)))
    if ble_live and ble_score is not None:
        active_base_weights["ble"] = max(0.0, float(weights.get("ble", 0.15)))

    total_w = sum(active_base_weights.values())
    norm_weights: Dict[str, float] = {
        k: (v / total_w) if total_w > 0.0 else 0.0
        for k, v in active_base_weights.items()
    }

    if total_w <= 0.0:
        fused_confidence: Optional[float] = None
        fused_state = "STANDBY"
    else:
        scores_by_src = {"wifi": wifi_score, "lte": lte_score, "ble": ble_score}
        weighted_sum = sum(
            norm_weights[k] * float(scores_by_src[k])  # type: ignore[arg-type]
            for k in norm_weights
        )
        fused_confidence = round(max(0.0, min(1.0, weighted_sum)), 4)
        fused_state = "MOTION" if fused_confidence >= motion_threshold else "STILL"

    radio_sources: Dict[str, Any] = {
        "wifi": {
            "status": "LIVE" if wifi_live else "STANDBY",
            "reason": wifi_res.get("reason", "UNKNOWN"),
            "fresh": wifi_live,
            "variance": wifi_var,
            "z_score": wifi_z,
            "score": wifi_score,
            "weight": round(norm_weights.get("wifi", 0.0), 4),
        },
        "lte": (
            {
                "status": "DISABLED",
                "reason": "NOT_CONFIGURED",
                "fresh": False,
                "age_s": None,
                "variance": None,
                "sample_count": 0,
                "score": None,
                "weight": 0.0,
            }
            if lte_reading is None
            else {
                "status": lte_reading.get("status", "STANDBY"),
                "reason": lte_reading.get("reason", "UNKNOWN"),
                "fresh": bool(lte_reading.get("fresh", False)),
                "age_s": lte_reading.get("age_s"),
                "variance": lte_var,
                "sample_count": lte_reading.get("sample_count", 0),
                "score": lte_score,
                "weight": round(norm_weights.get("lte", 0.0), 4),
            }
        ),
        "ble": (
            {
                "status": "DISABLED",
                "reason": "NOT_CONFIGURED",
                "fresh": False,
                "age_s": None,
                "variance": None,
                "sample_count": 0,
                "device_count": 0,
                "score": None,
                "weight": 0.0,
            }
            if ble_reading is None
            else {
                "status": ble_reading.get("status", "STANDBY"),
                "reason": ble_reading.get("reason", "UNKNOWN"),
                "fresh": bool(ble_reading.get("fresh", False)),
                "age_s": ble_reading.get("age_s"),
                "variance": ble_var,
                "sample_count": ble_reading.get("sample_count", 0),
                "device_count": ble_reading.get("device_count", 0),
                "score": ble_score,
                "weight": round(norm_weights.get("ble", 0.0), 4),
            }
        ),
    }

    return {
        "fused_state": fused_state,
        "fused_confidence": fused_confidence,
        "lte_variance": lte_var,
        "ble_variance": ble_var,
        "radio_sources": radio_sources,
    }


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
        sample_log_interval_s: float = DEFAULT_SAMPLE_LOG_INTERVAL_S,
        state_heartbeat_s: float = DEFAULT_STATE_HEARTBEAT_S,
        recent_obs_min_interval_s: float = DEFAULT_RECENT_OBSERVATIONS_MIN_INTERVAL_S,
        recent_obs_max_len: int = DEFAULT_RECENT_OBSERVATIONS_MAX_LEN,
        monotonic_fn: Callable[[], float] = time.monotonic,
        wall_time_fn: Callable[[], float] = time.time,
        sleep_fn: Callable[[float], None] = time.sleep,
        lte_state_file: Optional[str] = None,
        ble_state_file: Optional[str] = None,
        secondary_max_age_s: float = DEFAULT_SECONDARY_MAX_AGE_S,
        lte_variance_threshold: float = DEFAULT_LTE_VARIANCE_THRESHOLD,
        ble_variance_threshold: float = DEFAULT_BLE_VARIANCE_THRESHOLD,
    ) -> None:
        validated_poll_hz = require_positive_float(poll_hz, "poll_hz")
        validated_sample_log_interval_s = require_non_negative_float(
            sample_log_interval_s, "sample_log_interval_s"
        )
        validated_state_heartbeat_s = require_non_negative_float(
            state_heartbeat_s, "state_heartbeat_s"
        )
        validated_recent_obs_min_interval_s = require_non_negative_float(
            recent_obs_min_interval_s, "recent_obs_min_interval_s"
        )
        validated_recent_obs_max_len = require_int(
            recent_obs_max_len, "recent_obs_max_len", min_value=1
        )
        validated_secondary_max_age_s = require_positive_float(
            secondary_max_age_s, "secondary_max_age_s"
        )
        validated_lte_var_threshold = require_positive_float(
            lte_variance_threshold, "lte_variance_threshold"
        )
        validated_ble_var_threshold = require_positive_float(
            ble_variance_threshold, "ble_variance_threshold"
        )
        self.sampler = sampler
        self.detector = detector
        self.state_path = state_path
        self.events_writer = events_writer or RotatingJsonlWriter(DEFAULT_EVENTS_FILE)
        self.poll_hz = validated_poll_hz
        self.interval_s = 1.0 / self.poll_hz
        self.log_samples = log_samples
        self.sample_log_interval_s = validated_sample_log_interval_s
        self.state_heartbeat_s = validated_state_heartbeat_s
        self.recent_obs_min_interval_s = validated_recent_obs_min_interval_s
        self.recent_obs_max_len = validated_recent_obs_max_len
        self._monotonic = monotonic_fn
        self._wall_time = wall_time_fn
        self._sleep = sleep_fn

        lte_path = lte_state_file.strip() if isinstance(lte_state_file, str) and lte_state_file.strip() else None
        ble_path = ble_state_file.strip() if isinstance(ble_state_file, str) and ble_state_file.strip() else None
        self._lte_reader: Optional[LteStateReader] = (
            LteStateReader(lte_path, max_age_s=validated_secondary_max_age_s)
            if lte_path is not None
            else None
        )
        self._ble_reader: Optional[BleStateReader] = (
            BleStateReader(ble_path, max_age_s=validated_secondary_max_age_s)
            if ble_path is not None
            else None
        )
        self._fusion_enabled: bool = (self._lte_reader is not None or self._ble_reader is not None)
        self._lte_variance_threshold: float = validated_lte_var_threshold
        self._ble_variance_threshold: float = validated_ble_var_threshold
        self._last_fused_state: Optional[str] = None

        self._stop = False
        self.samples_total = 0
        self.samples_live = 0
        self.samples_dropped = 0
        self._started_mono = self._monotonic()
        self._last_event_log_mono: Optional[float] = None
        self._last_state_write_mono: Optional[float] = None
        self._last_state_doc: Optional[Dict[str, Any]] = None
        self._state_dirty: bool = False
        self._recent_observations: Deque[Tuple[float, Dict[str, Any]]] = collections.deque(
            maxlen=self.recent_obs_max_len
        )
        self._last_recent_obs_mono: Optional[float] = None
        self._last_recent_roam_count: Optional[int] = None
        self._last_recent_sensing_mode: Optional[str] = None
        self._last_recent_roam_guard_active: Optional[bool] = None
        self._last_recent_bssid: Optional[str] = None
        self._event_log_status: str = EVENT_LOG_OK
        self._event_log_error: Optional[str] = None
        self._event_log_errno: Optional[int] = None
        self._event_log_dropped: int = 0

    def _record_event_log_result(self, append_res: JsonlAppendResult) -> None:
        if append_res.ok:
            self._event_log_status = EVENT_LOG_OK
            self._event_log_error = None
            self._event_log_errno = None
        else:
            self._event_log_status = EVENT_LOG_DEGRADED
            self._event_log_error = append_res.reason
            self._event_log_errno = append_res.errno
            self._event_log_dropped += 1

    def _event_log_health(self) -> Dict[str, Any]:
        return {
            "status": self._event_log_status,
            "reason": self._event_log_error or EVENT_LOG_OK,
            "errno": self._event_log_errno,
            "dropped_count": self._event_log_dropped,
            "path": self.events_writer.path,
        }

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
        ts_epoch = round(wall_now, 3)

        obs_cutoff = mono_now - self.detector.cfg.window_s
        while self._recent_observations and self._recent_observations[0][0] < obs_cutoff:
            self._recent_observations.popleft()

        cur_roam_count = res.get("roam_count")
        cur_sensing_mode = res.get("sensing_mode")
        cur_roam_guard_active = bool(res.get("roam_guard_active", False))
        cur_bssid = res.get("bssid") if cur_sensing_mode == "associated" else None
        boundary_changed = (
            (
                self._last_recent_roam_count is not None
                and cur_roam_count != self._last_recent_roam_count
            )
            or (
                self._last_recent_sensing_mode is not None
                and cur_sensing_mode != self._last_recent_sensing_mode
            )
            or (
                self._last_recent_roam_guard_active is not None
                and cur_roam_guard_active != self._last_recent_roam_guard_active
            )
            or (
                self._last_recent_sensing_mode == "associated"
                and cur_sensing_mode == "associated"
                and cur_bssid != self._last_recent_bssid
            )
        )
        is_live_obs = (
            res["link_status"] == "LIVE"
            and res["state"] != "STANDBY"
            and res.get("warmup_complete") is not False
        )

        if not is_live_obs or boundary_changed:
            self._recent_observations.clear()
            self._last_recent_obs_mono = None

        self._last_recent_roam_count = cur_roam_count
        self._last_recent_sensing_mode = cur_sensing_mode
        self._last_recent_roam_guard_active = cur_roam_guard_active
        self._last_recent_bssid = cur_bssid

        if is_live_obs:
            bssid_vectors = res.get("bssid_vectors")
            is_fresh_reading = not (isinstance(reading, dict) and reading.get("scan_fresh") is False)
            if (
                is_fresh_reading
                and isinstance(bssid_vectors, list)
                and bssid_vectors
                and (
                    self._last_recent_obs_mono is None
                    or (mono_now - self._last_recent_obs_mono) >= self.recent_obs_min_interval_s
                )
                and (
                    not self._recent_observations
                    or self._recent_observations[-1][1]["ts_epoch"] != ts_epoch
                )
            ):
                self._recent_observations.append(
                    (
                        mono_now,
                        {
                            "ts_epoch": ts_epoch,
                            "state": res["state"],
                            "sensing_mode": res["sensing_mode"],
                            "bssid_vectors": [dict(v) for v in bssid_vectors],
                        },
                    )
                )
                self._last_recent_obs_mono = mono_now

        state_doc: Dict[str, Any] = {
            "ts": ts_iso,
            "ts_epoch": ts_epoch,
            "uptime_s": round(max(0.0, mono_now - self._started_mono), 2),
            "poll_hz": self.poll_hz,
            "state": res["state"],
            "link_status": res["link_status"],
            "reason": res["reason"],
            "source": res["source"],
            "sensing_mode": res["sensing_mode"],
            "bssid": res["bssid"],
            "roam_count": res["roam_count"],
            "roam_guard_active": res.get("roam_guard_active", False),
            "degraded_reason": res.get("degraded_reason"),
            "ambient_bssid_count": res["ambient_bssid_count"],
            "rssi_dbm": res["rssi_dbm"],
            "ewma_dbm": res["ewma_dbm"],
            "variance": res["variance"],
            "std_dbm": res["std_dbm"],
            "z_score": res["z_score"],
            "bssid_vectors": res.get("bssid_vectors", []),
            "recent_observations": [entry for _, entry in self._recent_observations],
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
        for extra in ("link_speed_mbps", "noise_dbm", "frequency_mhz", "link_quality", "interface", "wpa_state"):
            if extra in res:
                state_doc[extra] = res[extra]

        fused_state_changed = False
        if self._fusion_enabled:
            lte_reading = self._lte_reader.read(wall_now) if self._lte_reader is not None else None
            ble_reading = self._ble_reader.read(wall_now) if self._ble_reader is not None else None
            fusion = compute_radio_fusion(
                res,
                wifi_variance_threshold=self.detector.cfg.variance_threshold,
                wifi_z_threshold=self.detector.cfg.z_threshold,
                lte_reading=lte_reading,
                ble_reading=ble_reading,
                lte_variance_threshold=self._lte_variance_threshold,
                ble_variance_threshold=self._ble_variance_threshold,
            )
            state_doc["fused_state"] = fusion["fused_state"]
            state_doc["fused_confidence"] = fusion["fused_confidence"]
            state_doc["lte_variance"] = fusion["lte_variance"]
            state_doc["ble_variance"] = fusion["ble_variance"]
            state_doc["radio_sources"] = fusion["radio_sources"]
            fused_state_changed = (
                self._last_fused_state is not None
                and fusion["fused_state"] != self._last_fused_state
            )
            self._last_fused_state = fusion["fused_state"]

        prev_event_log_status = self._event_log_status
        prev_event_log_error = self._event_log_error
        if res["state_changed"]:
            append_res = self.events_writer.try_append(
                {
                    "event": "state_transition",
                    "ts": ts_iso,
                    "ts_epoch": state_doc["ts_epoch"],
                    "prev_state": res["prev_state"],
                    "state": res["state"],
                    "link_status": res["link_status"],
                    "reason": res["reason"],
                    "source": res["source"],
                    "sensing_mode": res["sensing_mode"],
                    "bssid": res["bssid"],
                    "roam_count": res["roam_count"],
                    "ambient_bssid_count": res["ambient_bssid_count"],
                    "rssi_dbm": res["rssi_dbm"],
                    "ewma_dbm": res["ewma_dbm"],
                    "variance": res["variance"],
                    "z_score": res["z_score"],
                    "bssid_vectors": res.get("bssid_vectors", []),
                }
            )
            self._record_event_log_result(append_res)
            self._last_event_log_mono = mono_now
        elif self.log_samples and (
            self.sample_log_interval_s <= 0.0
            or self._last_event_log_mono is None
            or (mono_now - self._last_event_log_mono) >= self.sample_log_interval_s
        ):
            append_res = self.events_writer.try_append(
                {
                    "event": "sample",
                    "ts": ts_iso,
                    "ts_epoch": state_doc["ts_epoch"],
                    "state": res["state"],
                    "link_status": res["link_status"],
                    "reason": res["reason"],
                    "source": res["source"],
                    "sensing_mode": res["sensing_mode"],
                    "bssid": res["bssid"],
                    "roam_count": res["roam_count"],
                    "ambient_bssid_count": res["ambient_bssid_count"],
                    "rssi_dbm": res["rssi_dbm"],
                    "ewma_dbm": res["ewma_dbm"],
                    "variance": res["variance"],
                    "z_score": res["z_score"],
                    "bssid_vectors": res.get("bssid_vectors", []),
                }
            )
            self._record_event_log_result(append_res)
            self._last_event_log_mono = mono_now

        event_log_changed = (
            self._event_log_status != prev_event_log_status
            or self._event_log_error != prev_event_log_error
        )
        state_doc["event_log"] = self._event_log_health()

        self._last_state_doc = state_doc
        should_write_state = (
            self._last_state_write_mono is None
            or res["state_changed"]
            or fused_state_changed
            or event_log_changed
            or (mono_now - self._last_state_write_mono) >= self.state_heartbeat_s
        )
        if should_write_state:
            atomic_write_json(self.state_path, state_doc)
            self._last_state_write_mono = mono_now
            self._state_dirty = False
        else:
            self._state_dirty = True

        return state_doc

    def run(
        self,
        max_samples: Optional[int] = None,
        duration_s: Optional[float] = None,
    ) -> None:
        if max_samples is not None:
            max_samples = require_int(max_samples, "max_samples", min_value=0)
        if duration_s is not None:
            duration_s = require_non_negative_float(duration_s, "duration_s")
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
            try:
                if self._state_dirty and self._last_state_doc is not None:
                    atomic_write_json(self.state_path, self._last_state_doc)
                    self._last_state_write_mono = self._monotonic()
                    self._state_dirty = False
            finally:
                self.sampler.close()


def _argparse_bounded_int(*, min_value: int, name: str) -> Callable[[str], int]:
    """Return an argparse ``type=`` converter enforcing integer >= ``min_value``."""

    def _convert(raw: str) -> int:
        try:
            return require_int(raw, name, min_value=min_value, clamp=False)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(str(exc)) from exc

    return _convert


def _argparse_unit_interval_positive(name: str) -> Callable[[str], float]:
    """Return an argparse ``type=`` converter enforcing finite float in (0.0, 1.0]."""

    def _convert(raw: str) -> float:
        try:
            return _require_unit_interval_positive(raw, name)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(str(exc)) from exc

    return _convert


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Isolated 1-2 Hz Wi-Fi multipath motion & occupancy lab detector."
    )
    p.add_argument(
        "--sock",
        default=None,
        help="Explicit wpa_supplicant control socket path (default: auto-probe vendor then legacy)",
    )
    p.add_argument("--proc-wireless", default=DEFAULT_PROC_WIRELESS, help="/proc/net/wireless path")
    p.add_argument("--iface", default=DEFAULT_IFACE, help="Wi-Fi interface name (default: wlan0)")
    p.add_argument("--state-file", default=DEFAULT_STATE_FILE, help="Atomic JSON state output path")
    p.add_argument("--events-file", default=DEFAULT_EVENTS_FILE, help="Rotating JSONL events log path")
    p.add_argument("--lockfile", default=DEFAULT_LOCKFILE, help="Non-blocking flock single-instance lockfile")
    p.add_argument(
        "--poll-hz",
        type=argparse_positive_float,
        default=DEFAULT_POLL_HZ,
        help="Polling rate in Hz (recommended 1-2)",
    )
    p.add_argument(
        "--state-heartbeat-s",
        type=argparse_non_negative_float,
        default=DEFAULT_STATE_HEARTBEAT_S,
        help="Minimum interval in seconds between steady-state JSON flushes (default: 3.0; transitions flush immediately)",
    )
    p.add_argument(
        "--window-s",
        type=argparse_positive_float,
        default=DEFAULT_WINDOW_S,
        help="Sliding window seconds (default: 30)",
    )
    p.add_argument(
        "--short-window-s",
        type=argparse_positive_float,
        default=DEFAULT_SHORT_WINDOW_S,
        help="Short variance window seconds (5-15)",
    )
    p.add_argument(
        "--ewma-alpha",
        type=_argparse_unit_interval_positive("ewma-alpha"),
        default=DEFAULT_EWMA_ALPHA,
        help="EWMA smoothing factor (0-1]",
    )
    p.add_argument(
        "--warmup-samples",
        type=_argparse_bounded_int(min_value=1, name="warmup-samples"),
        default=DEFAULT_WARMUP_SAMPLES,
        help="Warm-up live samples before classification",
    )
    p.add_argument(
        "--variance-threshold",
        type=argparse_positive_float,
        default=DEFAULT_VARIANCE_THRESHOLD,
        help="Short-window variance threshold (dB^2)",
    )
    p.add_argument(
        "--z-threshold",
        type=argparse_positive_float,
        default=DEFAULT_Z_THRESHOLD,
        help="Absolute z-score threshold for MOTION",
    )
    p.add_argument(
        "--max-events-bytes",
        type=_argparse_bounded_int(min_value=512, name="max-events-bytes"),
        default=DEFAULT_MAX_EVENTS_BYTES,
        help="Total disk cap for rotating JSONL logs in bytes",
    )
    p.add_argument(
        "--backup-count",
        type=_argparse_bounded_int(min_value=0, name="backup-count"),
        default=DEFAULT_BACKUP_COUNT,
        help="Number of rotated JSONL archive files",
    )
    p.add_argument(
        "--sample-log-interval-s",
        type=argparse_non_negative_float,
        default=DEFAULT_SAMPLE_LOG_INTERVAL_S,
        help="Minimum interval in seconds between non-transition sample JSONL appends (default: 0.0; transitions log immediately)",
    )
    p.add_argument("--transitions-only", action="store_true", help="Log only state transitions (skip per-sample JSONL records)")
    p.add_argument(
        "--log-samples",
        dest="transitions_only",
        action="store_false",
        default=argparse.SUPPRESS,
        help="Log every sample to JSONL (overrides --transitions-only)",
    )
    p.add_argument(
        "--unassociated-scan-mode",
        action="store_true",
        help="Opt-in ambient SCAN_RESULTS multi-BSSID variance mode when wlan0 is unassociated",
    )
    p.add_argument(
        "--scan-interval-s",
        type=argparse_positive_float,
        default=DEFAULT_SCAN_INTERVAL_S,
        help="Minimum interval in seconds between active SCAN triggers in unassociated mode (default: 5.0)",
    )
    p.add_argument(
        "--fuse-lte-state",
        action="store_true",
        help="Opt-in read-only LTE 0xB112 fusion using default lte_phy_tap_state.json (overridden by --lte-state-file)",
    )
    p.add_argument(
        "--lte-state-file",
        default=None,
        help="Optional read-only path to lte_phy_tap_state.json (or 0xB112 JSONL) for multi-radio fusion",
    )
    p.add_argument(
        "--ble-state-file",
        default=None,
        help="Optional read-only path to BLE JSONL or state JSON file for multi-radio fusion",
    )
    p.add_argument(
        "--secondary-max-age-s",
        type=argparse_positive_float,
        default=DEFAULT_SECONDARY_MAX_AGE_S,
        help="Max age in seconds before LTE/BLE secondary telemetry is treated as stale (default: 15.0)",
    )
    p.add_argument(
        "--duration-s",
        type=argparse_non_negative_float,
        default=None,
        help="Optional max runtime in seconds (for soak tests)",
    )
    p.add_argument(
        "--max-samples",
        type=_argparse_bounded_int(min_value=0, name="max-samples"),
        default=None,
        help="Optional max poll iterations",
    )
    p.add_argument("--summary", action="store_true", help="Read-only CLI summary mode (inspect state without running daemon)")
    p.add_argument("--json", action="store_true", help="Output summary as JSON (used with --summary)")
    p.add_argument(
        "--recent",
        type=_argparse_bounded_int(min_value=0, name="recent"),
        default=10,
        help="Number of recent transitions to display in --summary",
    )
    p.add_argument("--watch", action="store_true", help="Continuously refresh --summary every 1 s")
    add_banner_args(p)
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)

    if args.summary:
        if not args.json:
            print_brand_banner(
                "wifi-motion-lab",
                "Wi-Fi Motion Lab Summary (read-only)",
                json_mode=args.json,
                quiet=args.quiet,
                no_banner=args.no_banner,
            )
        try:
            while True:
                summary = build_summary(
                    state_path=args.state_file,
                    events_path=args.events_file,
                    recent_limit=args.recent,
                )
                if args.json:
                    print(json.dumps(summary, indent=2, sort_keys=True, allow_nan=False), flush=True)
                else:
                    print(format_summary(summary), flush=True)
                if not args.watch:
                    return 0
                time.sleep(1.0)
        except KeyboardInterrupt:
            return 0

    lock = LabInstanceLock(args.lockfile)
    lock_res = lock.try_acquire()
    if not lock_res.acquired:
        print(
            f"[wifi_motion_lab] status={lock_res.status} reason={lock_res.reason} "
            f"lock={args.lockfile} owner_pid={lock_res.owner_pid}",
            flush=True,
        )
        return 0

    verify_socks_available(args.sock)
    cfg = DetectorConfig(
        window_s=args.window_s,
        short_window_s=args.short_window_s,
        ewma_alpha=args.ewma_alpha,
        warmup_samples=args.warmup_samples,
        variance_threshold=args.variance_threshold,
        z_threshold=args.z_threshold,
        scan_interval_s=args.scan_interval_s,
    )
    wpa_client = WpaSignalClient(sock_path=args.sock)
    sampler = RssiSampler(
        wpa_client=wpa_client,
        proc_wireless_path=args.proc_wireless,
        iface=args.iface,
        unassociated_scan_mode=args.unassociated_scan_mode,
        scan_interval_s=args.scan_interval_s,
        ambient_top_k=cfg.ambient_top_k,
    )
    detector = MotionDetector(cfg)
    writer = RotatingJsonlWriter(
        path=args.events_file,
        max_total_bytes=args.max_events_bytes,
        backup_count=args.backup_count,
    )
    lte_state_file = args.lte_state_file
    if not lte_state_file and args.fuse_lte_state:
        lte_state_file = DEFAULT_LTE_STATE_FILE

    daemon = WifiMotionLabDaemon(
        sampler=sampler,
        detector=detector,
        state_path=args.state_file,
        events_writer=writer,
        poll_hz=args.poll_hz,
        log_samples=not args.transitions_only,
        sample_log_interval_s=args.sample_log_interval_s,
        state_heartbeat_s=args.state_heartbeat_s,
        lte_state_file=lte_state_file,
        ble_state_file=args.ble_state_file,
        secondary_max_age_s=args.secondary_max_age_s,
    )

    def _handle_sig(_signum: int, _frame: Any) -> None:
        daemon.request_stop()

    old_sigint = signal.getsignal(signal.SIGINT)
    old_sigterm = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    try:
        print_brand_banner(
            "wifi-motion-lab",
            "Wi-Fi Motion Lab",
            json_mode=args.json,
            quiet=args.quiet,
            no_banner=args.no_banner,
        )
        daemon.run(max_samples=args.max_samples, duration_s=args.duration_s)
    finally:
        signal.signal(signal.SIGINT, old_sigint)
        signal.signal(signal.SIGTERM, old_sigterm)
        lock.release()
    return 0


if __name__ == "__main__":
    sys.exit(main())
