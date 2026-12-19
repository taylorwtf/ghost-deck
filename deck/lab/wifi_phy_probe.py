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
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import threading
import time

try:
    from deck.lab.runtime import (
        DEFAULT_JSONL_BACKUPS,
        DEFAULT_MAX_JSONL_BYTES,
        DEFAULT_SQLITE_MAX_BYTES,
        DEFAULT_SQLITE_RETENTION_S,
        LabInstanceLock,
        RotatingJsonlWriter,
        STANDBY_LOCK_CONTENDED,
        lab_runtime_path,
        prune_sqlite_tables,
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
        LabInstanceLock,
        RotatingJsonlWriter,
        STANDBY_LOCK_CONTENDED,
        lab_runtime_path,
        prune_sqlite_tables,
    )

DEFAULT_SOCK = "/data/misc/wifi/sockets/wlan0"
DEFAULT_DB = str(lab_runtime_path("wifi_phy_probe", "wifi_phy.db"))
DEFAULT_LOCKFILE = str(lab_runtime_path("wifi_phy_probe", "wifi_phy_probe.lock"))
DEFAULT_TIMEOUT = 1.5
DEFAULT_INTERVAL = 15.0
DEFAULT_MAX_BSS = 64
DEFAULT_SCAN_WAIT_S = 1.0
MAX_SCAN_WAIT_S = 5.0
MAX_RSSI_HISTORY_SAMPLES = 64
DEFAULT_RETENTION_S = DEFAULT_SQLITE_RETENTION_S
DEFAULT_MAX_DB_BYTES = DEFAULT_SQLITE_MAX_BYTES
DEFAULT_PRUNE_INTERVAL_S = 3600.0
DEFAULT_JSONL_MAX_BYTES = DEFAULT_MAX_JSONL_BYTES
LAB_DB_TABLES = ("probe_cycles", "signal_poll", "bss_phy")
LOCAL_PHY_CAPS_TABLE = "local_phy_caps"

# Physical validity bounds matching deck/lab/wifi_motion_lab.py (ZERO-MOCK).
MIN_VALID_RSSI_DBM = -120
MAX_VALID_RSSI_DBM = -1
MIN_VALID_NOISE_DBM = -120
MAX_VALID_NOISE_DBM = -1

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


def is_valid_rssi(val):
    """Return True if val is a physically plausible Wi-Fi RSSI in dBm (-120..-1)."""
    return val is not None and MIN_VALID_RSSI_DBM <= val <= MAX_VALID_RSSI_DBM


def is_valid_noise(val):
    """Return True if val is a physically plausible Wi-Fi noise floor in dBm (-120..-1)."""
    return val is not None and MIN_VALID_NOISE_DBM <= val <= MAX_VALID_NOISE_DBM


def is_valid_freq(val):
    """Return True if val is a valid positive Wi-Fi frequency in MHz."""
    return val is not None and val > 0


def is_valid_linkspeed(val):
    """Return True if val is a valid positive Wi-Fi link speed in Mbps."""
    return val is not None and val > 0


def _valid_rssi(val):
    return val if is_valid_rssi(val) else None


def _valid_noise(val):
    return val if is_valid_noise(val) else None


def _valid_freq(val):
    return val if is_valid_freq(val) else None


def _valid_linkspeed(val):
    return val if is_valid_linkspeed(val) else None


def preflight_wpa_socket(sock_path=DEFAULT_SOCK):
    """Read-only preflight check for the wpa_supplicant control socket.

    Verifies path existence, Unix domain socket type (S_ISSOCK), and read/write
    permissions without invoking mount() or modifying the filesystem.
    """
    if not sock_path:
        return {"status": "STANDBY", "reason": "socket_path_empty"}
    try:
        st = os.stat(sock_path)
    except FileNotFoundError:
        return {"status": "STANDBY", "reason": "socket_absent"}
    except PermissionError:
        return {"status": "STANDBY", "reason": "socket_permission_denied"}
    except OSError:
        return {"status": "STANDBY", "reason": "socket_stat_error"}

    if not stat.S_ISSOCK(st.st_mode):
        return {"status": "STANDBY", "reason": "not_a_socket"}

    has_rw_bits = bool(st.st_mode & 0o444) and bool(st.st_mode & 0o222)
    if not has_rw_bits or not os.access(sock_path, os.R_OK | os.W_OK):
        return {"status": "STANDBY", "reason": "socket_permission_denied"}

    return {"status": "OK", "reason": None}


def wpa_cmd(cmd, sock_path=DEFAULT_SOCK, timeout=DEFAULT_TIMEOUT):
    """Send a single wpa_supplicant control command with a bounded timeout.

    Returns (status, payload) where status is 'OK' or 'STANDBY'.
    """
    preflight = preflight_wpa_socket(sock_path)
    if preflight["status"] != "OK":
        return "STANDBY", "ERR " + preflight["reason"]

    sock_dir = os.path.dirname(sock_path) or "/tmp"
    client_path = os.path.join(
        sock_dir,
        f"wpc_lab_{os.getpid()}_{threading.get_ident()}",
    )
    s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    try:
        try:
            os.unlink(client_path)
        except OSError:
            pass
        s.settimeout(timeout)
        s.bind(client_path)
        try:
            os.chmod(client_path, 0o666)
        except OSError:
            pass
        s.connect(sock_path)
        s.sendall(cmd.encode("utf-8"))
        chunks = []
        deadline = time.monotonic() + timeout
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            s.settimeout(rem)
            try:
                data = s.recv(4096)
            except socket.timeout:
                break
            if not data:
                break
            chunks.append(data.decode("utf-8", "replace"))
            if len(data) < 4096:
                break
        text = "".join(chunks)
        if not text.strip():
            return "STANDBY", "ERR empty_reply"
        return "OK", text
    except OSError as exc:
        return "STANDBY", "ERR " + str(exc)
    finally:
        try:
            s.close()
        except OSError:
            pass
        try:
            os.unlink(client_path)
        except OSError:
            pass


def parse_scan_results(raw):
    """Parse tab-separated wpa_supplicant SCAN_RESULTS into a list of dicts."""
    if not raw or raw.startswith("ERR") or raw.strip().startswith("FAIL"):
        return []
    lines = raw.splitlines()
    if lines and lines[0].lower().startswith("bssid"):
        lines = lines[1:]
    rows = []
    for ln in lines:
        if not ln.strip():
            continue
        p = ln.split("\t", 4)
        if len(p) < 4:
            continue
        bssid = p[0].strip()
        if not bssid or ":" not in bssid:
            continue
        raw_freq = _safe_int(p[1])
        raw_rssi = _safe_int(p[2])
        if raw_freq is None or raw_rssi is None:
            continue
        freq = _valid_freq(raw_freq)
        rssi = _valid_rssi(raw_rssi)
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
            # Byte 1 bit 2 (0x04): STA Channel Width (0 = 20 MHz, 1 = any/40 MHz)
            ht_width = "40 MHz" if (val[1] & 0x04) else "20 MHz"
        elif tag == 192 and len(val) >= 1:  # VHT Operation (0xc0)
            cw = val[0]
            if cw == 1:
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


def _standby_local_phy_caps(reason):
    return {
        "status": "STANDBY",
        "reason": reason,
        "wiphy": None,
        "ftm_initiator": None,
        "ftm_responder": None,
        "channel_widths_mhz": None,
        "ht_supported": None,
        "vht_supported": None,
    }


def parse_iw_phy(raw):
    """Parse read-only `iw phy` output for local RTT (802.11mc FTM) and width caps."""
    if not raw or not raw.strip():
        return _standby_local_phy_caps("iw_empty_output")

    wiphy_match = re.search(r"^\s*Wiphy\s+(\S+)", raw, re.MULTILINE)
    if not wiphy_match:
        return _standby_local_phy_caps("iw_empty_output")
    wiphy = wiphy_match.group(1)

    ht_supported = bool(
        re.search(r"\bHT20(?:/HT40)?\b|HT\s+RX\s+MCS\s+rate", raw, re.IGNORECASE)
    )
    vht_supported = bool(re.search(r"\bVHT\s+Capabilities\b", raw, re.IGNORECASE))

    widths = set()
    if ht_supported or re.search(r"\b20\s*MHz\b|\bFrequencies:", raw, re.IGNORECASE):
        widths.add(20)
    if re.search(r"\bHT20/HT40\b|\bHT40\b|\b40\s*MHz\b", raw, re.IGNORECASE):
        widths.add(40)
    if vht_supported or re.search(r"\b80\s*MHz\b", raw, re.IGNORECASE):
        widths.add(80)
    for line in raw.splitlines():
        if re.search(r"neither\s+160\s+nor\s+80\+80", line, re.IGNORECASE):
            continue
        if re.search(r"\b160\s*MHz\b", line, re.IGNORECASE):
            widths.add(160)
            break

    ftm_initiator = bool(
        re.search(
            r"\bFTM_INITIATOR\b|\bFTM\s+initiator\b|\b802\.11mc\s+initiator\b",
            raw,
            re.IGNORECASE,
        )
    )
    ftm_responder = bool(
        re.search(
            r"\bFTM_RESPONDER\b|\bFTM\s+responder\b|\b802\.11mc\s+responder\b",
            raw,
            re.IGNORECASE,
        )
    )

    return {
        "status": "LIVE",
        "reason": None,
        "wiphy": wiphy,
        "ftm_initiator": ftm_initiator,
        "ftm_responder": ftm_responder,
        "channel_widths_mhz": sorted(widths),
        "ht_supported": ht_supported,
        "vht_supported": vht_supported,
    }


def probe_local_nl80211_caps(timeout=DEFAULT_TIMEOUT, iw_bin="iw"):
    """Run read-only `iw phy` with a bounded timeout to audit local driver capabilities."""
    if not iw_bin:
        return _standby_local_phy_caps("iw_not_found")
    if os.path.sep not in iw_bin and shutil.which(iw_bin) is None:
        return _standby_local_phy_caps("iw_not_found")
    try:
        proc = subprocess.run(
            [iw_bin, "phy"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError:
        return _standby_local_phy_caps("iw_not_found")
    except subprocess.TimeoutExpired:
        return _standby_local_phy_caps("iw_timeout")
    except PermissionError:
        return _standby_local_phy_caps("iw_permission_denied")
    except OSError:
        return _standby_local_phy_caps("iw_error")

    if proc.returncode != 0:
        err_text = (proc.stderr or "").lower()
        if any(tok in err_text for tok in ("permission denied", "operation not permitted", "eperm", "eacces")):
            return _standby_local_phy_caps("iw_permission_denied")
        return _standby_local_phy_caps(f"iw_rc_{proc.returncode}")

    return parse_iw_phy(proc.stdout)


def parse_signal_poll(raw):
    """Parse wpa_supplicant SIGNAL_POLL output. Missing/invalid fields remain None."""
    kv = parse_kv_lines(raw)
    if not kv:
        return {
            "status": "STANDBY",
            "rssi": None,
            "noise": None,
            "snr": None,
            "freq": None,
            "linkspeed": None,
            "width": None,
            "raw": {},
        }
    rssi = _valid_rssi(_safe_int(kv.get("RSSI")))
    noise = _valid_noise(_safe_int(kv.get("NOISE")))
    freq = _valid_freq(_safe_int(kv.get("FREQUENCY")))
    linkspeed = _valid_linkspeed(_safe_int(kv.get("LINKSPEED")))
    return {
        "status": "LIVE" if rssi is not None else "STANDBY",
        "rssi": rssi,
        "noise": noise,
        "snr": _safe_int(kv.get("SNR")),
        "freq": freq,
        "linkspeed": linkspeed,
        "width": kv.get("WIDTH") or None,
        "raw": kv,
    }


def parse_bss(raw, fallback_bssid=None):
    """Parse wpa_supplicant BSS <bssid> output. Missing/invalid fields remain None."""
    kv = parse_kv_lines(raw)
    if not kv:
        return None
    ie_hex = kv.get("ie") or None
    ie_info = parse_ies(ie_hex)
    width = kv.get("width") or kv.get("WIDTH") or ie_info["width"]
    bssid = kv.get("bssid") or fallback_bssid
    return {
        "bssid": bssid,
        "ssid": kv.get("ssid") or "<hidden>",
        "freq": _valid_freq(_safe_int(kv.get("freq"))),
        "rssi": _valid_rssi(_safe_int(kv.get("level"))),
        "noise": _valid_noise(_safe_int(kv.get("noise"))),
        "snr": _safe_int(kv.get("snr")),
        "age": _safe_int(kv.get("age")),
        "tsf": _safe_int(kv.get("tsf")),
        "width": width,
        "ie": ie_hex,
        "ftm_responder": ie_info["ftm_responder"],
        "ftm_initiator": ie_info["ftm_initiator"],
        "raw_keys": sorted(kv.keys()),
    }


def init_lab_db(db_path=DEFAULT_DB):
    """Initialize the isolated lab SQLite store (never touches rf.db)."""
    parent = os.path.dirname(os.path.abspath(db_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=10)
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
        CREATE TABLE IF NOT EXISTS local_phy_caps (
            ts REAL,
            status TEXT,
            reason TEXT,
            wiphy TEXT,
            ftm_initiator INTEGER,
            ftm_responder INTEGER,
            channel_widths_json TEXT,
            ht_supported INTEGER,
            vht_supported INTEGER
        );
        """
    )
    conn.commit()
    return conn


def _ensure_local_phy_caps_table(conn):
    """Ensure local_phy_caps table exists on pre-existing wifi_phy.db files."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS local_phy_caps (
            ts REAL,
            status TEXT,
            reason TEXT,
            wiphy TEXT,
            ftm_initiator INTEGER,
            ftm_responder INTEGER,
            channel_widths_json TEXT,
            ht_supported INTEGER,
            vht_supported INTEGER
        )
        """
    )


def prune_lab_db(
    conn,
    now=None,
    retention_s=DEFAULT_RETENTION_S,
    max_db_bytes=DEFAULT_MAX_DB_BYTES,
    db_path=None,
    batch_size=1000,
    max_batches=20,
):
    """Prune expired rows across probe_cycles, signal_poll, bss_phy, and local_phy_caps."""
    tables = list(LAB_DB_TABLES)
    has_caps = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (LOCAL_PHY_CAPS_TABLE,),
    ).fetchone()
    if has_caps:
        tables.append(LOCAL_PHY_CAPS_TABLE)
    return prune_sqlite_tables(
        conn,
        tables,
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


def _update_scan_rssi_variance(bss_records, scan_rows, rssi_history):
    """Update per-BSSID valid RSSI samples and compute scan-to-scan mean & variance.

    Variance is computed only when 2+ valid RSSI samples exist; single-cycle runs
    leave variance as None.
    """
    cycle_rssi = {}
    for row in scan_rows:
        bssid = row.get("bssid")
        rssi = row.get("rssi")
        if bssid and is_valid_rssi(rssi):
            cycle_rssi[bssid] = rssi
    for rec in bss_records:
        bssid = rec.get("bssid")
        rssi = rec.get("rssi")
        if bssid and is_valid_rssi(rssi):
            cycle_rssi[bssid] = rssi

    stats = {}
    for bssid, rssi in cycle_rssi.items():
        if rssi_history is not None:
            samples = rssi_history.setdefault(bssid, [])
            samples.append(rssi)
            if len(samples) > MAX_RSSI_HISTORY_SAMPLES:
                del samples[:-MAX_RSSI_HISTORY_SAMPLES]
        else:
            samples = [rssi]

        n = len(samples)
        mean_val = sum(samples) / n
        if n >= 2:
            var_val = round(sum((x - mean_val) ** 2 for x in samples) / (n - 1), 4)
        else:
            var_val = None
        stats[bssid] = {
            "count": n,
            "mean": round(mean_val, 3),
            "variance": var_val,
        }
    return stats


def probe_once(
    sock_path=DEFAULT_SOCK,
    db_conn=None,
    jsonl_path=None,
    timeout=DEFAULT_TIMEOUT,
    max_bss=DEFAULT_MAX_BSS,
    jsonl_writer=None,
    jsonl_max_bytes=DEFAULT_JSONL_MAX_BYTES,
    jsonl_backups=DEFAULT_JSONL_BACKUPS,
    active_scan=False,
    scan_wait_s=DEFAULT_SCAN_WAIT_S,
    rssi_history=None,
    local_phy_caps=None,
):
    """Execute one bounded probe cycle and persist structured lab records."""
    t0 = time.monotonic()
    ts = time.time()

    preflight = preflight_wpa_socket(sock_path)
    caps = local_phy_caps if local_phy_caps is not None else probe_local_nl80211_caps(timeout=timeout)
    scan_rows = []

    if preflight["status"] != "OK":
        signal_data = parse_signal_poll("")
        bss_records = []
        status = "STANDBY"
    else:
        sig_status, sig_raw = wpa_cmd("SIGNAL_POLL", sock_path=sock_path, timeout=timeout)
        signal_data = parse_signal_poll(sig_raw if sig_status == "OK" else "")

        if active_scan:
            trig_status, _trig_raw = wpa_cmd("SCAN", sock_path=sock_path, timeout=timeout)
            bounded_wait = min(max(0.0, float(scan_wait_s)), MAX_SCAN_WAIT_S)
            if trig_status == "OK" and bounded_wait > 0:
                time.sleep(bounded_wait)

        scan_status, scan_raw = wpa_cmd("SCAN_RESULTS", sock_path=sock_path, timeout=timeout)
        scan_rows = parse_scan_results(scan_raw) if scan_status == "OK" else []

        bss_records = []
        for row in scan_rows[:max_bss]:
            bssid = row["bssid"]
            b_status, b_raw = wpa_cmd("BSS " + bssid, sock_path=sock_path, timeout=timeout)
            if b_status != "OK":
                continue
            parsed = parse_bss(b_raw, fallback_bssid=bssid)
            if parsed is not None:
                bss_records.append(parsed)

        if sig_status == "STANDBY" and scan_status == "STANDBY":
            status = "STANDBY"
        elif signal_data["status"] == "LIVE" or bss_records:
            status = "LIVE"
        else:
            status = "STANDBY"

    latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
    field_status = summarize_unverified_fields(signal_data, bss_records)
    scan_rssi_variance = _update_scan_rssi_variance(bss_records, scan_rows, rssi_history)

    cycle = {
        "ts": ts,
        "status": status,
        "latency_ms": latency_ms,
        "bss_count": len(bss_records),
        "socket_preflight": preflight,
        "signal_poll": signal_data,
        "bss": bss_records,
        "scan_rssi_variance": scan_rssi_variance,
        "local_phy_caps": caps,
        "unverified_prima_fields": field_status,
    }

    if db_conn is not None:
        _ensure_local_phy_caps_table(db_conn)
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
        db_conn.execute(
            "INSERT INTO local_phy_caps VALUES(?,?,?,?,?,?,?,?,?)",
            (
                ts,
                caps["status"],
                caps["reason"],
                caps["wiphy"],
                None if caps["ftm_initiator"] is None else int(caps["ftm_initiator"]),
                None if caps["ftm_responder"] is None else int(caps["ftm_responder"]),
                None if caps["channel_widths_mhz"] is None else json.dumps(caps["channel_widths_mhz"]),
                None if caps["ht_supported"] is None else int(caps["ht_supported"]),
                None if caps["vht_supported"] is None else int(caps["vht_supported"]),
            ),
        )
        db_conn.commit()

    if jsonl_writer is not None:
        jsonl_writer.append(cycle)
    elif jsonl_path:
        RotatingJsonlWriter(
            jsonl_path,
            max_total_bytes=jsonl_max_bytes,
            backup_count=jsonl_backups,
        ).append(cycle)

    return cycle


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Isolated opt-in Wi-Fi PHY probe for wpa_supplicant SIGNAL_POLL and BSS <bssid>."
    )
    parser.add_argument("--sock", default=DEFAULT_SOCK, help="wpa_supplicant ctrl socket path")
    parser.add_argument("--db", default=DEFAULT_DB, help="isolated lab SQLite DB path")
    parser.add_argument("--lockfile", default=DEFAULT_LOCKFILE, help="non-blocking flock single-instance lockfile")
    parser.add_argument("--jsonl", default=None, help="optional rotating JSONL output path")
    parser.add_argument(
        "--jsonl-max-bytes",
        type=int,
        default=DEFAULT_JSONL_MAX_BYTES,
        help="total byte cap for optional --jsonl output",
    )
    parser.add_argument(
        "--jsonl-backups",
        type=int,
        default=DEFAULT_JSONL_BACKUPS,
        help="rotated backup count for optional --jsonl output",
    )
    parser.add_argument(
        "--retention-s",
        type=float,
        default=DEFAULT_RETENTION_S,
        help="SQLite row retention window in seconds",
    )
    parser.add_argument(
        "--max-db-bytes",
        type=int,
        default=DEFAULT_MAX_DB_BYTES,
        help="maximum SQLite DB size in bytes (including WAL/SHM)",
    )
    parser.add_argument(
        "--prune-interval",
        type=float,
        default=DEFAULT_PRUNE_INTERVAL_S,
        help="seconds between scheduled SQLite retention prunes",
    )
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="per-command socket timeout (s)")
    parser.add_argument("--interval", type=float, default=DEFAULT_INTERVAL, help="seconds between cycles")
    parser.add_argument("--duration", type=float, default=0.0, help="total run duration in seconds (0=forever)")
    parser.add_argument("--max-bss", type=int, default=DEFAULT_MAX_BSS, help="max BSSIDs queried per cycle")
    parser.add_argument(
        "--active-scan",
        action="store_true",
        help="opt-in active SCAN trigger before reading SCAN_RESULTS (default: passive cached reads)",
    )
    parser.add_argument(
        "--scan-wait",
        type=float,
        default=DEFAULT_SCAN_WAIT_S,
        help="bounded wait in seconds after active SCAN trigger (capped at 5s)",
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

    stop_flag = False

    def _handle_sig(_signum, _frame):
        nonlocal stop_flag
        stop_flag = True

    old_sigint = signal.getsignal(signal.SIGINT)
    old_sigterm = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    jsonl_writer = (
        RotatingJsonlWriter(
            args.jsonl,
            max_total_bytes=args.jsonl_max_bytes,
            backup_count=args.jsonl_backups,
        )
        if args.jsonl
        else None
    )

    conn = init_lab_db(args.db)
    start = time.monotonic()
    last_prune = 0.0
    rssi_history = {}
    try:
        while not stop_flag:
            cycle = probe_once(
                sock_path=args.sock,
                db_conn=conn,
                jsonl_path=args.jsonl,
                jsonl_writer=jsonl_writer,
                timeout=args.timeout,
                max_bss=args.max_bss,
                active_scan=args.active_scan,
                scan_wait_s=args.scan_wait,
                rssi_history=rssi_history,
            )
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
            print(
                f"[wifi_phy_probe] status={cycle['status']} bss={cycle['bss_count']} "
                f"rssi={cycle['signal_poll']['rssi']} noise={cycle['signal_poll']['noise']} "
                f"latency_ms={cycle['latency_ms']:.2f}",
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
        conn.close()
        signal.signal(signal.SIGINT, old_sigint)
        signal.signal(signal.SIGTERM, old_sigterm)
        lock.release()
    return 0


if __name__ == "__main__":
    sys.exit(main())
