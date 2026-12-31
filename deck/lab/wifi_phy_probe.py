#!/usr/bin/env python3
"""Isolated opt-in Wi-Fi PHY probe for TB-X704V (prima 3.18.140 driver).

Queries wpa_supplicant SIGNAL_POLL and BSS <bssid> over the control socket
(/data/misc/wifi/sockets/wlan0) and persists real observed attributes into an
isolated lab store (/root/deck/lab/wifi_phy.db and optional JSONL) without
touching production rf.db, deck_watchdog.sh, or :8400.

Guardrails:
- ZERO-MOCK: Never fabricates synthetic RSSI, noise, SNR, width, or FTM values.
  Missing fields are recorded as null (None) and unreachable sockets degrade to
  STANDBY.
- OFFLINE-FIRST: Uses Python 3 standard library only, zero external network calls.
- SELF-HEALING: Strictly opt-in with bounded per-command socket timeouts.
"""

import argparse
import errno
import itertools
import json
import os
import signal
import socket
import sqlite3
import stat
import sys
import threading
import time

try:
    from deck.lab.runtime import (
        DEFAULT_JSONL_BACKUPS,
        DEFAULT_MAX_JSONL_BYTES,
        DEFAULT_SQLITE_MAX_BYTES,
        DEFAULT_SQLITE_RETENTION_S,
        EVENT_LOG_DEGRADED,
        EVENT_LOG_OK,
        LabInstanceLock,
        RotatingJsonlWriter,
        STANDBY_LOCK_CONTENDED,
        lab_runtime_path,
        prune_sqlite_tables,
    )
    from deck.lab.validation import (
        argparse_int,
        argparse_non_negative_float,
        argparse_positive_float,
        require_int,
        require_positive_float,
    )
    from deck.lab.wifi_sockets import (
        DEFAULT_VENDOR_WPA_SOCK,
        DEFAULT_WPA_SOCK_CANDIDATES,
        resolve_wpa_socket,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = os.path.dirname(os.path.abspath(__file__))
    if _lab_dir not in sys.path:
        sys.path.insert(0, _lab_dir)
    from runtime import (  # type: ignore
        DEFAULT_JSONL_BACKUPS,
        DEFAULT_MAX_JSONL_BYTES,
        DEFAULT_SQLITE_MAX_BYTES,
        DEFAULT_SQLITE_RETENTION_S,
        EVENT_LOG_DEGRADED,
        EVENT_LOG_OK,
        LabInstanceLock,
        RotatingJsonlWriter,
        STANDBY_LOCK_CONTENDED,
        lab_runtime_path,
        prune_sqlite_tables,
    )
    from validation import (  # type: ignore
        argparse_int,
        argparse_non_negative_float,
        argparse_positive_float,
        require_int,
        require_positive_float,
    )
    from wifi_sockets import (  # type: ignore
        DEFAULT_VENDOR_WPA_SOCK,
        DEFAULT_WPA_SOCK_CANDIDATES,
        resolve_wpa_socket,
    )

DEFAULT_SOCK = DEFAULT_VENDOR_WPA_SOCK
DEFAULT_SOCK_CANDIDATES = DEFAULT_WPA_SOCK_CANDIDATES
DEFAULT_DB = str(lab_runtime_path("wifi_phy_probe", "wifi_phy.db"))
DEFAULT_LOCKFILE = str(lab_runtime_path("wifi_phy_probe", "wifi_phy_probe.lock"))
DEFAULT_TIMEOUT = 1.5
DEFAULT_WPA_BUFSIZE = 65535
DEFAULT_INTERVAL = 15.0
DEFAULT_MAX_BSS = 64
DEFAULT_RETENTION_S = DEFAULT_SQLITE_RETENTION_S
DEFAULT_MAX_DB_BYTES = DEFAULT_SQLITE_MAX_BYTES
DEFAULT_PRUNE_INTERVAL_S = 3600.0
DEFAULT_JSONL_MAX_BYTES = DEFAULT_MAX_JSONL_BYTES
LAB_DB_TABLES = ("probe_cycles", "signal_poll", "bss_phy")
STANDBY_DB_UNSAFE_SYMLINK = "STANDBY_DB_UNSAFE_SYMLINK"
STANDBY_DB_INVALID_FILE = "STANDBY_DB_INVALID_FILE"

# Fields whose availability on the stock Lenovo Tab 4 10 Plus (TB-X704V)
# prima 3.18.140 wpa_supplicant driver requires on-device hardware verification.
UNVERIFIED_PRIMA_FIELDS = {
    "noise": "needs_on_device_probe (prima 3.18.140)",
    "snr": "needs_on_device_probe (prima 3.18.140)",
    "age": "needs_on_device_probe (prima 3.18.140)",
    "tsf": "needs_on_device_probe (prima 3.18.140)",
    "width": "needs_on_device_probe (prima 3.18.140)",
    "ie": "needs_on_device_probe (prima 3.18.140)",
    "ftm_responder": "needs_on_device_probe (prima 3.18.140)",
    "ftm_initiator": "needs_on_device_probe (prima 3.18.140)",
}


def _safe_int(val):
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    try:
        return int(s, 0) if s.lower().startswith("0x") else int(s)
    except ValueError:
        return None


def is_valid_dbm(val):
    """Return True if val is a physically plausible Wi-Fi dBm reading in [-120, -1]."""
    return isinstance(val, int) and not isinstance(val, bool) and -120 <= val <= -1


_SESSION_SEQ = itertools.count(1)


def _recv_dgram(sock, bufsize=DEFAULT_WPA_BUFSIZE):
    """Receive a single datagram and detect kernel-level MSG_TRUNC truncation."""
    msg_trunc_flag = getattr(socket, "MSG_TRUNC", 0)
    if msg_trunc_flag and hasattr(sock, "recvmsg"):
        data, _ancdata, flags, _addr = sock.recvmsg(bufsize)
        return data, bool(flags & msg_trunc_flag)
    return sock.recv(bufsize), False


class WpaCtrlSession:
    """Context-managed Unix SOCK_DGRAM client session for wpa_supplicant ctrl sockets.

    Binds and unlinks a single local client socket across all commands issued
    during the session (e.g. SIGNAL_POLL, SCAN_RESULTS, and BSS queries in one
    probe cycle) and reads complete datagrams up to ``bufsize`` bytes (default
    65535) with explicit ``MSG_TRUNC`` truncation detection where supported.
    """

    def __init__(
        self,
        sock_path=None,
        timeout=DEFAULT_TIMEOUT,
        candidates=DEFAULT_WPA_SOCK_CANDIDATES,
        bufsize=DEFAULT_WPA_BUFSIZE,
    ):
        self.sock_path = sock_path
        self.timeout = require_positive_float(timeout, "timeout")
        self.candidates = candidates
        self.bufsize = bufsize
        self.resolved_sock = None
        self._sock = None
        self._client_path = None
        self._connect_err = None

    def open(self):
        if self._sock is not None:
            return self
        self._connect_err = None
        resolved_sock = resolve_wpa_socket(self.sock_path, candidates=self.candidates)
        self.resolved_sock = resolved_sock
        if not resolved_sock:
            return self

        sock_dir = os.path.dirname(resolved_sock) or "/tmp"
        client_path = os.path.join(
            sock_dir,
            f"wpc_lab_{os.getpid()}_{threading.get_ident()}_{next(_SESSION_SEQ)}",
        )
        s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        try:
            try:
                os.unlink(client_path)
            except OSError:
                pass
            s.settimeout(self.timeout)
            s.bind(client_path)
            try:
                os.chmod(client_path, 0o666)
            except OSError:
                pass
            s.connect(resolved_sock)
            self._sock = s
            self._client_path = client_path
        except (OSError, OverflowError) as exc:
            try:
                s.close()
            except OSError:
                pass
            try:
                os.unlink(client_path)
            except OSError:
                pass
            self._connect_err = "ERR " + str(exc)
        return self

    def close(self):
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
        self._connect_err = None

    def __enter__(self):
        return self.open()

    def __exit__(self, _exc_type, _exc, _tb):
        self.close()
        return False

    def cmd(self, command, timeout=None, bufsize=None):
        """Send a single wpa_supplicant control command over the active session.

        Returns (status, payload) where status is 'OK' or 'STANDBY'.
        """
        effective_timeout = (
            self.timeout
            if timeout is None
            else require_positive_float(timeout, "timeout")
        )
        if self._sock is None:
            if self._connect_err is not None:
                return "STANDBY", self._connect_err
            self.open()
            if self._sock is None:
                if self._connect_err is not None:
                    return "STANDBY", self._connect_err
                return "STANDBY", "ERR socket_absent"

        effective_bufsize = self.bufsize if bufsize is None else bufsize
        try:
            self._sock.settimeout(effective_timeout)
            self._sock.sendall(command.encode("utf-8"))
            data, truncated = _recv_dgram(self._sock, effective_bufsize)
        except socket.timeout:
            self.close()
            self._connect_err = "ERR wpa_ctrl_timeout"
            return "STANDBY", self._connect_err
        except (OSError, OverflowError) as exc:
            err = "ERR " + str(exc)
            self.close()
            self._connect_err = err
            return "STANDBY", err

        if truncated:
            return "STANDBY", "ERR wpa_ctrl_truncated"
        if not data:
            return "STANDBY", "ERR empty_reply"
        text = data.decode("utf-8", "replace")
        if not text.strip():
            return "STANDBY", "ERR empty_reply"
        return "OK", text


def wpa_cmd(
    cmd,
    sock_path=None,
    timeout=DEFAULT_TIMEOUT,
    candidates=DEFAULT_WPA_SOCK_CANDIDATES,
    bufsize=DEFAULT_WPA_BUFSIZE,
):
    """Send a single wpa_supplicant control command with a bounded timeout.

    Resolves vendor-first Unix sockets via stat.S_ISSOCK when sock_path is omitted.
    Returns (status, payload) where status is 'OK' or 'STANDBY', distinguishing
    'ERR socket_absent', 'ERR wpa_ctrl_timeout', and 'ERR wpa_ctrl_truncated'.
    """
    with WpaCtrlSession(
        sock_path=sock_path,
        timeout=timeout,
        candidates=candidates,
        bufsize=bufsize,
    ) as session:
        return session.cmd(cmd)


def parse_scan_results(raw):
    """Parse tab-separated wpa_supplicant SCAN_RESULTS into a list of dicts."""
    if not raw or raw.startswith("ERR") or raw.strip().startswith("FAIL"):
        return []
    lines = raw.splitlines()
    if lines and lines[0].lower().startswith("bssid"):
        lines = lines[1:]
    rows = []
    seen_bssids = set()
    for ln in lines:
        if not ln.strip():
            continue
        p = ln.split("\t", 4)
        if len(p) < 4:
            continue
        bssid = p[0].strip()
        if not bssid or ":" not in bssid:
            continue
        freq = _safe_int(p[1])
        rssi = _safe_int(p[2])
        if freq is None or rssi is None or not is_valid_dbm(rssi):
            continue
        bssid_key = bssid.lower()
        if bssid_key in seen_bssids:
            continue
        seen_bssids.add(bssid_key)
        flags = p[3].strip() or None
        ssid = (p[4].strip() if len(p) >= 5 else "") or "<hidden>"
        rows.append(
            {
                "bssid": bssid,
                "freq": freq,
                "rssi": rssi,
                "flags": flags,
                "ssid": ssid,
            }
        )
    return rows


def parse_kv_lines(raw):
    """Parse key=value lines returned by SIGNAL_POLL or BSS <bssid>."""
    kv = {}
    if not raw or raw.startswith("ERR"):
        return kv
    stripped = raw.strip()
    if not stripped or stripped.startswith(("FAIL", "UNKNOWN COMMAND")):
        return kv
    for ln in stripped.splitlines():
        if "=" not in ln:
            continue
        k, v = ln.split("=", 1)
        k = k.strip()
        if k:
            kv[k] = v.strip()
    return kv


_WIDTH_RANK = {
    "20 MHz": 1,
    "40 MHz": 2,
    "80 MHz": 3,
    "160 MHz": 4,
    "80+80 MHz": 4,
}


def _merge_ie_widths(ie_width, beacon_width):
    """Select the wider channel width from ie and beacon_ie, preferring ie on ties."""
    if ie_width is None:
        return beacon_width
    if beacon_width is None:
        return ie_width
    if _WIDTH_RANK.get(beacon_width, 0) > _WIDTH_RANK.get(ie_width, 0):
        return beacon_width
    return ie_width


def parse_ies(ie_hex):
    """Decode real IEEE 802.11 Information Elements from a hex TLV string.

    Extracts:
    - width: channel width from VHT Operation IE (tag 192 / 0xc0) or
      HT Operation IE (tag 61 / 0x3d), or None if absent.
    - ftm_responder: Extended Capabilities IE (tag 127 / 0x7f) bit 70 (byte 8, 0x40),
      or None if IE 127 is absent or shorter than 9 bytes.
    - ftm_initiator: Extended Capabilities IE (tag 127 / 0x7f) bit 71 (byte 8, 0x80),
      or None if IE 127 is absent or shorter than 9 bytes.
    """
    out = {"width": None, "ftm_responder": None, "ftm_initiator": None}
    if not ie_hex:
        return out
    try:
        buf = bytes.fromhex(ie_hex.strip())
    except ValueError:
        return out

    ht_width = None
    vht_width = None
    idx = 0
    total = len(buf)
    while idx + 2 <= total:
        tag = buf[idx]
        length = buf[idx + 1]
        val_start = idx + 2
        val_end = val_start + length
        if val_end > total:
            break
        val = buf[val_start:val_end]

        if tag == 61 and len(val) >= 2:  # HT Operation (0x3d)
            # IEEE 802.11-2020 Table 9-168:
            # Byte 1 bits 0-1 (0x03): Secondary Channel Offset (0=SCN, 1=SCA, 2=reserved, 3=SCB)
            # Byte 1 bit 2 (0x04): STA Channel Width (0 = 20 MHz, 1 = any/40 MHz)
            sec_offset = val[1] & 0x03
            ht_width = "40 MHz" if ((val[1] & 0x04) and sec_offset in (1, 3)) else "20 MHz"
        elif tag == 192 and len(val) >= 3:  # VHT Operation (0xc0)
            cw = val[0]
            ccfs0 = val[1]
            ccfs1 = val[2]
            if cw == 1:
                if ccfs1 == 0:
                    vht_width = "80 MHz"
                elif abs(ccfs1 - ccfs0) == 8:
                    vht_width = "160 MHz"
                elif abs(ccfs1 - ccfs0) > 16:
                    vht_width = "80+80 MHz"
                else:
                    vht_width = "80 MHz"
            elif cw == 2:
                vht_width = "160 MHz"
            elif cw == 3:
                vht_width = "80+80 MHz"
        elif tag == 127 and len(val) >= 9:  # Extended Capabilities (0x7f)
            out["ftm_responder"] = bool(val[8] & 0x40)
            out["ftm_initiator"] = bool(val[8] & 0x80)

        idx = val_end

    out["width"] = vht_width or ht_width
    return out


def parse_signal_poll(raw):
    """Parse wpa_supplicant SIGNAL_POLL output. Missing or sentinel fields remain None."""
    kv = parse_kv_lines(raw)
    if not kv:
        return {
            "status": "STANDBY",
            "reason": "NO_SIGNAL_POLL",
            "rssi": None,
            "noise": None,
            "snr": None,
            "freq": None,
            "linkspeed": None,
            "width": None,
            "raw": {},
        }
    raw_rssi = _safe_int(kv.get("RSSI"))
    rssi = raw_rssi if is_valid_dbm(raw_rssi) else None
    raw_noise = _safe_int(kv.get("NOISE"))
    noise = raw_noise if is_valid_dbm(raw_noise) else None
    raw_freq = _safe_int(kv.get("FREQUENCY"))
    freq = raw_freq if (raw_freq is not None and raw_freq > 0) else None
    raw_linkspeed = _safe_int(kv.get("LINKSPEED"))
    linkspeed = raw_linkspeed if (raw_linkspeed is not None and raw_linkspeed > 0) else None
    is_live = rssi is not None
    return {
        "status": "LIVE" if is_live else "STANDBY",
        "reason": "OK" if is_live else "WIFI_DISCONNECTED",
        "rssi": rssi,
        "noise": noise,
        "snr": _safe_int(kv.get("SNR")),
        "freq": freq,
        "linkspeed": linkspeed,
        "width": kv.get("WIDTH") or None,
        "raw": kv,
    }


def parse_bss(raw, fallback_bssid=None):
    """Parse wpa_supplicant BSS <bssid> output. Missing fields remain None."""
    kv = parse_kv_lines(raw)
    if not kv:
        return None
    ie_hex = kv.get("ie") or None
    beacon_ie_hex = kv.get("beacon_ie") or None
    ie_info = parse_ies(ie_hex)
    beacon_info = parse_ies(beacon_ie_hex)
    ie_width = _merge_ie_widths(ie_info["width"], beacon_info["width"])
    ftm_responder = (
        ie_info["ftm_responder"]
        if ie_info["ftm_responder"] is not None
        else beacon_info["ftm_responder"]
    )
    ftm_initiator = (
        ie_info["ftm_initiator"]
        if ie_info["ftm_initiator"] is not None
        else beacon_info["ftm_initiator"]
    )
    width = kv.get("width") or kv.get("WIDTH") or ie_width
    bssid = kv.get("bssid") or fallback_bssid
    raw_rssi = _safe_int(kv.get("level"))
    rssi = raw_rssi if is_valid_dbm(raw_rssi) else None
    raw_noise = _safe_int(kv.get("noise"))
    noise = raw_noise if is_valid_dbm(raw_noise) else None
    return {
        "bssid": bssid,
        "ssid": kv.get("ssid") or "<hidden>",
        "freq": _safe_int(kv.get("freq")),
        "rssi": rssi,
        "noise": noise,
        "snr": _safe_int(kv.get("snr")),
        "age": _safe_int(kv.get("age")),
        "tsf": _safe_int(kv.get("tsf")),
        "width": width,
        "ie": ie_hex or beacon_ie_hex,
        "ftm_responder": ftm_responder,
        "ftm_initiator": ftm_initiator,
        "raw_keys": sorted(kv.keys()),
    }


def _validate_and_prepare_lab_db_path(db_path):
    """Validate that a lab SQLite path, its parent, and sidecars are safe regular files.

    Skips filesystem checks only for ``":memory:"``. Raises ``OSError`` with:
    - ``errno.ELOOP`` when the deepest existing parent, target DB, or an existing
      ``-wal``/``-shm``/``-journal`` sidecar is a symlink.
    - ``errno.ENOTDIR`` when the deepest existing parent is not a directory.
    - ``errno.EISDIR`` when the target DB or an existing sidecar is a directory.
    - ``errno.EINVAL`` when the target DB or an existing sidecar is a non-regular file.
    """
    raw_path = os.fspath(db_path)
    if raw_path == ":memory:":
        return raw_path

    abs_db_path = os.path.abspath(raw_path)
    parent = os.path.dirname(abs_db_path)
    if parent:
        cur = parent
        while True:
            try:
                dir_st = os.lstat(cur)
                break
            except FileNotFoundError:
                nxt = os.path.dirname(cur)
                if nxt == cur:
                    raise
                cur = nxt
        if stat.S_ISLNK(dir_st.st_mode):
            raise OSError(errno.ELOOP, "Refusing SQLite DB under symlink parent directory", cur)
        if not stat.S_ISDIR(dir_st.st_mode):
            raise OSError(errno.ENOTDIR, "SQLite DB parent path is not a directory", cur)
        os.makedirs(parent, exist_ok=True)

    for candidate in (
        abs_db_path,
        f"{abs_db_path}-wal",
        f"{abs_db_path}-shm",
        f"{abs_db_path}-journal",
    ):
        try:
            st = os.lstat(candidate)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(st.st_mode):
            raise OSError(errno.ELOOP, "Refusing symlink SQLite path", candidate)
        if stat.S_ISDIR(st.st_mode):
            raise OSError(errno.EISDIR, "Refusing directory SQLite path", candidate)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, "Refusing non-regular SQLite path", candidate)

    flags = (
        os.O_RDWR
        | os.O_CREAT
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        fd = os.open(abs_db_path, flags, 0o644)
    except OSError as exc:
        if exc.errno == errno.ENXIO:
            raise OSError(errno.EINVAL, "Refusing non-regular SQLite path", abs_db_path) from exc
        raise
    try:
        fd_st = os.fstat(fd)
        if stat.S_ISDIR(fd_st.st_mode):
            raise OSError(errno.EISDIR, "Refusing directory SQLite path", abs_db_path)
        if not stat.S_ISREG(fd_st.st_mode):
            raise OSError(errno.EINVAL, "Refusing non-regular SQLite path", abs_db_path)
    finally:
        os.close(fd)

    return abs_db_path


def init_lab_db(db_path=DEFAULT_DB):
    """Initialize the isolated lab SQLite store (never touches rf.db)."""
    target_path = _validate_and_prepare_lab_db_path(db_path)
    conn = sqlite3.connect(target_path, timeout=10)
    conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS probe_cycles (
            ts REAL,
            status TEXT,
            latency_ms REAL,
            bss_count INTEGER,
            signal_poll_json TEXT,
            field_status_json TEXT
        );
        CREATE TABLE IF NOT EXISTS signal_poll (
            ts REAL,
            status TEXT,
            rssi INTEGER,
            noise INTEGER,
            snr INTEGER,
            freq INTEGER,
            linkspeed INTEGER,
            width TEXT,
            raw_json TEXT
        );
        CREATE TABLE IF NOT EXISTS bss_phy (
            ts REAL,
            bssid TEXT,
            ssid TEXT,
            freq INTEGER,
            rssi INTEGER,
            noise INTEGER,
            snr INTEGER,
            age INTEGER,
            tsf INTEGER,
            width TEXT,
            ie TEXT,
            ftm_responder INTEGER,
            ftm_initiator INTEGER,
            raw_keys TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_probe_cycles_ts ON probe_cycles(ts);
        CREATE INDEX IF NOT EXISTS idx_signal_poll_ts ON signal_poll(ts);
        CREATE INDEX IF NOT EXISTS idx_bss_phy_ts ON bss_phy(ts);
        """
    )
    conn.commit()
    return conn


def prune_lab_db(
    conn,
    now=None,
    retention_s=DEFAULT_RETENTION_S,
    max_db_bytes=DEFAULT_MAX_DB_BYTES,
    db_path=None,
    batch_size=1000,
    max_batches=20,
):
    """Prune expired rows across probe_cycles, signal_poll, and bss_phy."""
    for tbl in LAB_DB_TABLES:
        conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{tbl}_ts ON {tbl}(ts)")
    return prune_sqlite_tables(
        conn,
        LAB_DB_TABLES,
        now=now,
        retention_s=retention_s,
        max_db_bytes=max_db_bytes,
        db_path=db_path,
        batch_size=batch_size,
        max_batches=max_batches,
    )


def summarize_unverified_fields(signal_data, bss_records):
    """Report which unverified prima fields were observed vs missing in this cycle."""
    status = {}
    for field, note in UNVERIFIED_PRIMA_FIELDS.items():
        observed = False
        if signal_data and signal_data.get(field) is not None:
            observed = True
        if not observed:
            for rec in bss_records:
                if rec.get(field) is not None:
                    observed = True
                    break
        status[field] = "OBSERVED" if observed else ("STANDBY:" + note)
    return status


_NON_TRANSPORT_STANDBY_ERRORS = frozenset(
    {
        "ERR empty_reply",
        "ERR wpa_ctrl_truncated",
    }
)


def _is_transport_error(status, payload):
    """Return True if a WpaCtrlSession.cmd result indicates a socket transport failure."""
    if status != "STANDBY":
        return False
    return payload not in _NON_TRANSPORT_STANDBY_ERRORS


def _transport_error_reason(err):
    if err == "ERR wpa_ctrl_timeout":
        return "WPA_CTRL_UNRESPONSIVE"
    if err == "ERR socket_absent":
        return "WPA_SOCKET_MOUNT_MISSING"
    return err


def _event_log_health_from_result(append_res):
    if append_res.ok:
        return {
            "status": EVENT_LOG_OK,
            "reason": EVENT_LOG_OK,
            "errno": None,
            "dropped_count": 0,
            "path": append_res.path,
        }
    return {
        "status": EVENT_LOG_DEGRADED,
        "reason": append_res.reason,
        "errno": append_res.errno,
        "dropped_count": 1,
        "path": append_res.path,
    }


def _has_live_bss_rf(bss_records):
    """Return True when at least one BSS record has a valid RF reading (rssi or noise)."""
    return any(
        rec.get("rssi") is not None or rec.get("noise") is not None
        for rec in bss_records
    )


def _argparse_non_negative_int(raw):
    """argparse ``type=`` converter accepting only non-negative integers (>= 0)."""
    try:
        return require_int(raw, "value", min_value=0)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def probe_once(
    sock_path=None,
    db_conn=None,
    jsonl_path=None,
    timeout=DEFAULT_TIMEOUT,
    max_bss=DEFAULT_MAX_BSS,
    jsonl_writer=None,
    jsonl_max_bytes=DEFAULT_JSONL_MAX_BYTES,
    jsonl_backups=DEFAULT_JSONL_BACKUPS,
    candidates=DEFAULT_WPA_SOCK_CANDIDATES,
    stop_check=None,
):
    """Execute one bounded probe cycle and persist structured lab records."""
    timeout = require_positive_float(timeout, "timeout")
    max_bss = require_int(max_bss, "max_bss", min_value=0)
    t0 = time.monotonic()
    ts = time.time()

    resolved_sock = resolve_wpa_socket(sock_path, candidates=candidates)
    reason = "OK"
    stopped = False
    if not resolved_sock:
        signal_data = parse_signal_poll("")
        bss_records = []
        status = "STANDBY"
        reason = "WPA_SOCKET_MOUNT_MISSING"
    else:
        transport_err = None
        with WpaCtrlSession(sock_path=resolved_sock, timeout=timeout) as session:
            sig_status, sig_raw = session.cmd("SIGNAL_POLL")
            signal_data = parse_signal_poll(sig_raw if sig_status == "OK" else "")
            if _is_transport_error(sig_status, sig_raw):
                transport_err = sig_raw

            scan_status = "STANDBY"
            scan_raw = ""
            scan_rows = []
            if transport_err is None:
                if stop_check and stop_check():
                    stopped = True
                else:
                    scan_status, scan_raw = session.cmd("SCAN_RESULTS")
                    if scan_status == "OK":
                        scan_rows = parse_scan_results(scan_raw)
                    elif _is_transport_error(scan_status, scan_raw):
                        transport_err = scan_raw
            else:
                scan_raw = transport_err

            bss_records = []
            if not stopped and transport_err is None:
                for row in scan_rows[:max_bss]:
                    if stop_check and stop_check():
                        stopped = True
                        break
                    bssid = row["bssid"]
                    b_status, b_raw = session.cmd("BSS " + bssid)
                    if b_status != "OK":
                        if _is_transport_error(b_status, b_raw):
                            transport_err = b_raw
                            break
                        continue
                    parsed = parse_bss(b_raw, fallback_bssid=bssid)
                    if parsed is not None:
                        bss_records.append(parsed)

        has_live_bss = _has_live_bss_rf(bss_records)
        if stopped:
            status = "STANDBY"
            reason = "STOPPED"
        elif transport_err is not None:
            reason = _transport_error_reason(transport_err)
            status = "LIVE" if (signal_data["status"] == "LIVE" or has_live_bss) else "STANDBY"
        elif sig_status == "STANDBY" and scan_status == "STANDBY":
            status = "STANDBY"
            reason = sig_raw
        elif signal_data["status"] == "LIVE" or has_live_bss:
            status = "LIVE"
            reason = "OK"
        else:
            status = "STANDBY"
            sig_reason = signal_data.get("reason")
            reason = sig_reason if (signal_data.get("raw") and sig_reason) else "NO_LIVE_WIFI"

    latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
    field_status = summarize_unverified_fields(signal_data, bss_records)

    cycle = {
        "ts": ts,
        "status": status,
        "reason": reason,
        "sock_path": resolved_sock,
        "latency_ms": latency_ms,
        "bss_count": len(bss_records),
        "signal_poll": signal_data,
        "bss": bss_records,
        "unverified_prima_fields": field_status,
    }

    if not stopped:
        if db_conn is not None:
            db_conn.execute(
                "INSERT INTO probe_cycles VALUES(?,?,?,?,?,?)",
                (
                    ts,
                    status,
                    latency_ms,
                    len(bss_records),
                    json.dumps(signal_data),
                    json.dumps(field_status),
                ),
            )
            db_conn.execute(
                "INSERT INTO signal_poll VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    ts,
                    signal_data["status"],
                    signal_data["rssi"],
                    signal_data["noise"],
                    signal_data["snr"],
                    signal_data["freq"],
                    signal_data["linkspeed"],
                    signal_data["width"],
                    json.dumps(signal_data["raw"]),
                ),
            )
            for rec in bss_records:
                ftm_r = None if rec["ftm_responder"] is None else int(rec["ftm_responder"])
                ftm_i = None if rec["ftm_initiator"] is None else int(rec["ftm_initiator"])
                db_conn.execute(
                    "INSERT INTO bss_phy VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        ts,
                        rec["bssid"],
                        rec["ssid"],
                        rec["freq"],
                        rec["rssi"],
                        rec["noise"],
                        rec["snr"],
                        rec["age"],
                        rec["tsf"],
                        rec["width"],
                        rec["ie"],
                        ftm_r,
                        ftm_i,
                        json.dumps(rec["raw_keys"]),
                    ),
                )
            db_conn.commit()

        writer = jsonl_writer
        if writer is None and jsonl_path:
            writer = RotatingJsonlWriter(
                jsonl_path,
                max_total_bytes=jsonl_max_bytes,
                backup_count=jsonl_backups,
            )
        if writer is not None:
            append_res = writer.try_append(cycle)
            cycle["event_log"] = _event_log_health_from_result(append_res)

    return cycle


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Isolated opt-in Wi-Fi PHY probe for wpa_supplicant SIGNAL_POLL and BSS <bssid>."
    )
    parser.add_argument(
        "--sock",
        default=None,
        help="explicit wpa_supplicant ctrl socket path (default: auto-probe vendor then legacy)",
    )
    parser.add_argument("--db", default=DEFAULT_DB, help="isolated lab SQLite DB path")
    parser.add_argument("--lockfile", default=DEFAULT_LOCKFILE, help="non-blocking flock single-instance lockfile")
    parser.add_argument("--jsonl", default=None, help="optional rotating JSONL output path")
    parser.add_argument(
        "--jsonl-max-bytes",
        type=argparse_int(min_value=512, name="jsonl_max_bytes"),
        default=DEFAULT_JSONL_MAX_BYTES,
        help="total byte cap for optional --jsonl output",
    )
    parser.add_argument(
        "--jsonl-backups",
        type=argparse_int(min_value=0, name="jsonl_backups"),
        default=DEFAULT_JSONL_BACKUPS,
        help="rotated backup count for optional --jsonl output",
    )
    parser.add_argument(
        "--retention-s",
        type=argparse_non_negative_float,
        default=DEFAULT_RETENTION_S,
        help="SQLite row retention window in seconds",
    )
    parser.add_argument(
        "--max-db-bytes",
        type=argparse_int(min_value=0, name="max_db_bytes"),
        default=DEFAULT_MAX_DB_BYTES,
        help="maximum SQLite DB size in bytes (including WAL/SHM)",
    )
    parser.add_argument(
        "--prune-interval",
        type=argparse_positive_float,
        default=DEFAULT_PRUNE_INTERVAL_S,
        help="seconds between scheduled SQLite retention prunes",
    )
    parser.add_argument(
        "--timeout",
        type=argparse_positive_float,
        default=DEFAULT_TIMEOUT,
        help="per-command socket timeout (s)",
    )
    parser.add_argument(
        "--interval",
        type=argparse_positive_float,
        default=DEFAULT_INTERVAL,
        help="seconds between cycles",
    )
    parser.add_argument(
        "--duration",
        type=argparse_non_negative_float,
        default=0.0,
        help="total run duration in seconds (0=forever)",
    )
    parser.add_argument(
        "--max-bss",
        type=_argparse_non_negative_int,
        default=DEFAULT_MAX_BSS,
        help="max BSSIDs queried per cycle",
    )
    parser.add_argument("--once", action="store_true", help="run a single probe cycle and exit")
    args = parser.parse_args(argv)

    lock = LabInstanceLock(args.lockfile)
    lock_res = lock.try_acquire()
    if not lock_res.acquired:
        print(
            f"[wifi_phy_probe] status={lock_res.status} reason={lock_res.reason} "
            f"lock={args.lockfile} owner_pid={lock_res.owner_pid}",
            flush=True,
        )
        return 0

    conn = None
    installed_signals = []
    try:
        stop_flag = False

        def _handle_sig(_signum, _frame):
            nonlocal stop_flag
            stop_flag = True

        for sig in (signal.SIGINT, signal.SIGTERM):
            old_handler = signal.getsignal(sig)
            signal.signal(sig, _handle_sig)
            installed_signals.append((sig, old_handler))

        jsonl_writer = (
            RotatingJsonlWriter(
                args.jsonl,
                max_total_bytes=args.jsonl_max_bytes,
                backup_count=args.jsonl_backups,
            )
            if args.jsonl
            else None
        )

        try:
            conn = init_lab_db(args.db)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                db_reason = STANDBY_DB_UNSAFE_SYMLINK
            elif exc.errno in (errno.EINVAL, errno.EISDIR, errno.ENOTDIR):
                db_reason = STANDBY_DB_INVALID_FILE
            else:
                raise
            print(
                f"[wifi_phy_probe] status=STANDBY reason={db_reason} db={args.db}",
                flush=True,
            )
            return 0
        start = time.monotonic()
        last_prune = 0.0
        event_log_dropped = 0
        while not stop_flag:
            cycle = probe_once(
                sock_path=args.sock,
                db_conn=conn,
                jsonl_path=args.jsonl,
                jsonl_writer=jsonl_writer,
                timeout=args.timeout,
                max_bss=args.max_bss,
                stop_check=lambda: stop_flag,
            )
            if stop_flag:
                break
            now_mono = time.monotonic()
            if last_prune == 0.0 or (now_mono - last_prune) >= args.prune_interval:
                prune_lab_db(
                    conn,
                    now=cycle["ts"],
                    retention_s=args.retention_s,
                    max_db_bytes=args.max_db_bytes,
                    db_path=args.db,
                )
                last_prune = now_mono
            event_log = cycle.get("event_log")
            event_log_suffix = ""
            if isinstance(event_log, dict):
                event_log_dropped += int(event_log.get("dropped_count", 0))
                event_log["dropped_count"] = event_log_dropped
                if event_log.get("status") == EVENT_LOG_DEGRADED:
                    event_log_suffix = (
                        f" event_log={event_log['status']}"
                        f" event_log_reason={event_log['reason']}"
                        f" event_log_dropped={event_log_dropped}"
                    )
                elif event_log_dropped > 0:
                    event_log_suffix = (
                        f" event_log={event_log['status']}"
                        f" event_log_dropped={event_log_dropped}"
                    )
            print(
                f"[wifi_phy_probe] status={cycle['status']} bss={cycle['bss_count']} "
                f"rssi={cycle['signal_poll']['rssi']} noise={cycle['signal_poll']['noise']} "
                f"latency_ms={cycle['latency_ms']:.2f}{event_log_suffix}",
                flush=True,
            )
            if args.once or stop_flag:
                break
            if args.duration > 0 and (time.monotonic() - start) >= args.duration:
                break
            sleep_end = time.monotonic() + max(0.5, args.interval)
            while not stop_flag and time.monotonic() < sleep_end:
                time.sleep(min(0.2, max(0.0, sleep_end - time.monotonic())))
    finally:
        try:
            if conn is not None:
                conn.close()
        finally:
            try:
                first_sig_err = None
                for sig, old_handler in reversed(installed_signals):
                    if old_handler is None:
                        continue
                    try:
                        signal.signal(sig, old_handler)
                    except Exception as exc:
                        if first_sig_err is None:
                            first_sig_err = exc
                if first_sig_err is not None:
                    raise first_sig_err
            finally:
                lock.release()
    return 0


if __name__ == "__main__":
    sys.exit(main())
