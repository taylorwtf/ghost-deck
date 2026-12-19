"""Read-only WCN3680B Wi-Fi coexistence health monitor.

Samples ``wpa_supplicant`` via read-only ``PING`` / ``STATUS`` commands and reads
``/data/adb/edge-core/deck_state.json`` Wi-Fi freshness without modifying ``wlan0``.
"""

from __future__ import annotations

import json
import os
import socket
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Tuple

from . import (
    DEFAULT_DECK_STATE_PATH,
    DEFAULT_WIFI_FRESHNESS_SEC,
    DEFAULT_WPA_SOCK_PATH,
    STANDBY_WIFI_DROPPED,
    STANDBY_WPA_UNRESPONSIVE,
)
from .io_utils import utc_iso

WpaQueryFn = Callable[[str, str, float], Tuple[bool, str]]


@dataclass
class CoexistenceSample:
    ts: float
    ts_iso: str
    healthy: bool
    standby_reason: Optional[str]
    wpa_ok: bool
    wpa_detail: str
    deck_wifi_status: str
    deck_state_fresh: bool
    deck_state_age_sec: Optional[float]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ts": round(self.ts, 6),
            "ts_iso": self.ts_iso,
            "healthy": self.healthy,
            "standby_reason": self.standby_reason,
            "wpa_ok": self.wpa_ok,
            "wpa_detail": self.wpa_detail,
            "deck_wifi_status": self.deck_wifi_status,
            "deck_state_fresh": self.deck_state_fresh,
            "deck_state_age_sec": None if self.deck_state_age_sec is None else round(self.deck_state_age_sec, 2),
        }


def query_wpa_supplicant_readonly(
    cmd: str,
    sock_path: str = DEFAULT_WPA_SOCK_PATH,
    timeout: float = 2.0,
) -> Tuple[bool, str]:
    """Send a strictly read-only command (``PING`` or ``STATUS``) to ``wpa_supplicant``."""
    if cmd not in ("PING", "STATUS"):
        raise ValueError(f"Refusing non-readonly wpa_supplicant command: {cmd!r}")

    if not os.path.exists(sock_path):
        return False, "socket_absent"

    sock_dir = os.path.dirname(os.path.abspath(sock_path))
    tmp_sock = os.path.join(sock_dir, f"wpc_ble_{os.getpid()}_{int(time.monotonic() * 1000) % 100000}")
    s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    try:
        try:
            os.unlink(tmp_sock)
        except OSError:
            pass
        s.bind(tmp_sock)
        try:
            os.chmod(tmp_sock, 0o666)
        except OSError:
            pass
        s.connect(sock_path)
        s.settimeout(timeout)
        s.sendall(cmd.encode("ascii"))
        reply = s.recv(4096).decode("utf-8", errors="replace").strip()
        if not reply:
            return False, "empty_reply"
        return True, reply
    except socket.timeout:
        return False, "timeout"
    except PermissionError:
        return False, "permission_denied"
    except OSError as exc:
        return False, f"os_error:{exc.errno}"
    finally:
        try:
            s.close()
        except OSError:
            pass
        try:
            os.unlink(tmp_sock)
        except OSError:
            pass


def check_deck_state_wifi(
    deck_state_path: str = DEFAULT_DECK_STATE_PATH,
    *,
    max_age_sec: float = DEFAULT_WIFI_FRESHNESS_SEC,
    now: Optional[float] = None,
) -> Tuple[bool, str, Optional[float]]:
    """Check ``deck_state.json`` for fresh ``wifi == 'LIVE'`` without writing anything."""
    current = time.time() if now is None else now
    try:
        st = os.stat(deck_state_path)
    except FileNotFoundError:
        return False, "DECK_STATE_ABSENT", None
    except OSError as exc:
        return False, f"DECK_STATE_ERR_{exc.errno}", None

    age_sec = max(0.0, current - st.st_mtime)
    try:
        with open(deck_state_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return False, "DECK_STATE_INVALID", age_sec

    wifi_status = str(data.get("wifi", "MISSING"))
    is_live = wifi_status == "LIVE"
    is_fresh = age_sec <= max_age_sec
    return (is_live and is_fresh), wifi_status, age_sec


class WifiCoexistenceMonitor:
    """Tracks continuous WCN3680B ``wlan0`` coexistence health during passive BLE scans."""

    def __init__(
        self,
        *,
        wpa_sock_path: str = DEFAULT_WPA_SOCK_PATH,
        deck_state_path: str = DEFAULT_DECK_STATE_PATH,
        max_age_sec: float = DEFAULT_WIFI_FRESHNESS_SEC,
        wpa_query_fn: WpaQueryFn = query_wpa_supplicant_readonly,
        timeout: float = 2.0,
    ) -> None:
        self.wpa_sock_path = wpa_sock_path
        self.deck_state_path = deck_state_path
        self.max_age_sec = max_age_sec
        self.wpa_query_fn = wpa_query_fn
        self.timeout = timeout
        self.samples_total = 0
        self.samples_healthy = 0
        self.wifi_disconnects = 0
        self.wpa_failures = 0
        self.last_sample: Optional[CoexistenceSample] = None

    def sample(self, now: Optional[float] = None) -> CoexistenceSample:
        """Perform one read-only coexistence health check."""
        ts = time.time() if now is None else now
        self.samples_total += 1

        # 1. Check wpa_supplicant responsiveness (read-only PING + STATUS)
        ping_ok, ping_reply = self.wpa_query_fn("PING", self.wpa_sock_path, self.timeout)
        wpa_ok = ping_ok and "PONG" in ping_reply.upper()
        wpa_detail = ping_reply[:120]

        if wpa_ok:
            st_ok, st_reply = self.wpa_query_fn("STATUS", self.wpa_sock_path, self.timeout)
            if not st_ok or "FAIL" in st_reply:
                wpa_ok = False
                wpa_detail = f"status_failed:{st_reply[:100]}"
            elif "wpa_state=INTERFACE_DISABLED" in st_reply:
                wpa_ok = False
                wpa_detail = "interface_disabled"

        # 2. Check deck_state.json wifi=LIVE freshness
        deck_ok, wifi_status, age_sec = check_deck_state_wifi(
            self.deck_state_path,
            max_age_sec=self.max_age_sec,
            now=ts,
        )

        healthy = wpa_ok and deck_ok
        standby_reason: Optional[str] = None
        if not wpa_ok:
            self.wpa_failures += 1
            if wpa_detail == "interface_disabled":
                self.wifi_disconnects += 1
                standby_reason = STANDBY_WIFI_DROPPED
            else:
                standby_reason = STANDBY_WPA_UNRESPONSIVE
        elif not deck_ok:
            self.wifi_disconnects += 1
            standby_reason = STANDBY_WIFI_DROPPED
        else:
            self.samples_healthy += 1

        result = CoexistenceSample(
            ts=ts,
            ts_iso=utc_iso(ts),
            healthy=healthy,
            standby_reason=standby_reason,
            wpa_ok=wpa_ok,
            wpa_detail=wpa_detail,
            deck_wifi_status=wifi_status,
            deck_state_fresh=deck_ok,
            deck_state_age_sec=age_sec,
        )
        self.last_sample = result
        return result

    def summary(self) -> Dict[str, Any]:
        return {
            "samples_total": self.samples_total,
            "samples_healthy": self.samples_healthy,
            "wifi_disconnects": self.wifi_disconnects,
            "wpa_failures": self.wpa_failures,
            "continuous_wifi_live": self.samples_total > 0 and self.wifi_disconnects == 0 and self.wpa_failures == 0,
            "last_sample": self.last_sample.to_dict() if self.last_sample else None,
        }
