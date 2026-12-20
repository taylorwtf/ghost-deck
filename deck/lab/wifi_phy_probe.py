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
        LabInstanceLock,
        RotatingJsonlWriter,
        STANDBY_LOCK_CONTENDED,
        lab_runtime_path,
        prune_sqlite_tables,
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
DEFAULT_INTERVAL = 15.0
DEFAULT_MAX_BSS = 64
DEFAULT_RETENTION_S = DEFAULT_SQLITE_RETENTION_S
DEFAULT_MAX_DB_BYTES = DEFAULT_SQLITE_MAX_BYTES
DEFAULT_PRUNE_INTERVAL_S = 3600.0
DEFAULT_JSONL_MAX_BYTES = DEFAULT_MAX_JSONL_BYTES
DEFAULT_SYS_ROOT = "/sys"
DEFAULT_IW_TIMEOUT = 2.0
LAB_DB_TABLES = ("probe_cycles", "signal_poll", "bss_phy")
ALL_LAB_DB_TABLES = ("probe_cycles", "signal_poll", "bss_phy", "hw_capabilities", "prima_field_evidence")

# Known USB Wi-Fi drivers capable of monitor mode (e.g., Tier-1 AR9271 ath9k_htc).
MONITOR_USB_DRIVERS = (
    "ath9k_htc",
    "rt2800usb",
    "rtl88xxau",
    "rtl8812au",
    "mt7601u",
    "mt76x2u",
    "mt76x0u",
    "carl9170",
    "zd1211rw",
)
_USB_DRIVER_CONTROL_ENTRIES = frozenset(
    {"bind", "unbind", "uevent", "module", "new_id", "remove_id"}
)
_USB_BOUND_DEV_RE = re.compile(r"^[0-9]+-[0-9A-Za-z._:-]+$")
_WIRELESS_IFACE_TYPES = frozenset({801, 802, 803})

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


def wpa_cmd(
    cmd,
    sock_path=None,
    timeout=DEFAULT_TIMEOUT,
    candidates=DEFAULT_WPA_SOCK_CANDIDATES,
):
    """Send a single wpa_supplicant control command with a bounded timeout.

    Resolves vendor-first Unix sockets via stat.S_ISSOCK when sock_path is omitted.
    Returns (status, payload) where status is 'OK' or 'STANDBY', distinguishing
    'ERR socket_absent' from 'ERR wpa_ctrl_timeout'.
    """
    resolved_sock = resolve_wpa_socket(sock_path, candidates=candidates)
    if not resolved_sock:
        return "STANDBY", "ERR socket_absent"

    sock_dir = os.path.dirname(resolved_sock) or "/tmp"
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
        s.connect(resolved_sock)
        s.sendall(cmd.encode("utf-8"))
        chunks = []
        timed_out = False
        deadline = time.monotonic() + timeout
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                timed_out = True
                break
            s.settimeout(rem)
            try:
                data = s.recv(4096)
            except socket.timeout:
                timed_out = True
                break
            if not data:
                break
            chunks.append(data.decode("utf-8", "replace"))
            if len(data) < 4096:
                break
        text = "".join(chunks)
        if not text.strip():
            if timed_out:
                return "STANDBY", "ERR wpa_ctrl_timeout"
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
        freq = _safe_int(p[1])
        rssi = _safe_int(p[2])
        if freq is None or rssi is None:
            continue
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


def parse_signal_poll(raw):
    """Parse wpa_supplicant SIGNAL_POLL output. Missing fields remain None."""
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
    return {
        "status": "LIVE",
        "rssi": _safe_int(kv.get("RSSI")),
        "noise": _safe_int(kv.get("NOISE")),
        "snr": _safe_int(kv.get("SNR")),
        "freq": _safe_int(kv.get("FREQUENCY")),
        "linkspeed": _safe_int(kv.get("LINKSPEED")),
        "width": kv.get("WIDTH") or None,
        "raw": kv,
    }


def parse_bss(raw, fallback_bssid=None):
    """Parse wpa_supplicant BSS <bssid> output. Missing fields remain None."""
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
        "freq": _safe_int(kv.get("freq")),
        "rssi": _safe_int(kv.get("level")),
        "noise": _safe_int(kv.get("noise")),
        "snr": _safe_int(kv.get("snr")),
        "age": _safe_int(kv.get("age")),
        "tsf": _safe_int(kv.get("tsf")),
        "width": width,
        "ie": ie_hex,
        "ftm_responder": ie_info["ftm_responder"],
        "ftm_initiator": ie_info["ftm_initiator"],
        "raw_keys": sorted(kv.keys()),
    }


def _read_sysfs_text(path):
    """Read a sysfs file strictly read-only, returning stripped text or None."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read().strip()
    except OSError:
        return None


def probe_prima_con_mode(sys_root=DEFAULT_SYS_ROOT, con_mode_path=None):
    """Read-only inspection of /sys/module/wlan/parameters/con_mode.

    Records whether con_mode exists, its current integer value, and whether
    the attribute is root-writable (owner write bit set), without ever writing.
    """
    path = (
        con_mode_path
        if con_mode_path is not None
        else os.path.join(sys_root, "module", "wlan", "parameters", "con_mode")
    )
    if not os.path.exists(path):
        return {
            "path": path,
            "exists": False,
            "value": None,
            "raw_value": None,
            "root_writable": False,
            "mode_octal": None,
            "monitor_mode_active": False,
            "status": "ABSENT",
            "error": None,
        }

    try:
        st = os.stat(path)
        mode = stat.S_IMODE(st.st_mode)
        root_writable = bool(mode & stat.S_IWUSR)
        mode_octal = oct(mode)
    except OSError as exc:
        return {
            "path": path,
            "exists": True,
            "value": None,
            "raw_value": None,
            "root_writable": False,
            "mode_octal": None,
            "monitor_mode_active": False,
            "status": "UNREADABLE",
            "error": str(exc),
        }

    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            raw_value = fh.read().strip()
    except OSError as exc:
        return {
            "path": path,
            "exists": True,
            "value": None,
            "raw_value": None,
            "root_writable": root_writable,
            "mode_octal": mode_octal,
            "monitor_mode_active": False,
            "status": "UNREADABLE",
            "error": str(exc),
        }

    int_val = _safe_int(raw_value)
    return {
        "path": path,
        "exists": True,
        "value": int_val,
        "raw_value": raw_value,
        "root_writable": root_writable,
        "mode_octal": mode_octal,
        "monitor_mode_active": int_val == 4,
        "status": "OBSERVED",
        "error": None,
    }


def probe_wireless_interfaces_and_usb(sys_root=DEFAULT_SYS_ROOT):
    """Read-only scan of /sys/class/net and /sys/bus/usb/drivers for secondary/monitor radios."""
    net_root = os.path.join(sys_root, "class", "net")
    usb_drivers_root = os.path.join(sys_root, "bus", "usb", "drivers")

    sys_net_exists = os.path.isdir(net_root)
    sys_usb_drivers_exists = os.path.isdir(usb_drivers_root)

    wireless_interfaces = []
    secondary_wireless_interfaces = []
    monitor_interfaces = []

    if sys_net_exists:
        try:
            iface_names = sorted(os.listdir(net_root))
        except OSError:
            iface_names = []

        for iface in iface_names:
            iface_dir = os.path.join(net_root, iface)
            if not os.path.isdir(iface_dir):
                continue

            iface_type = _safe_int(_read_sysfs_text(os.path.join(iface_dir, "type")))
            has_wireless = os.path.exists(os.path.join(iface_dir, "wireless"))
            has_phy = os.path.exists(os.path.join(iface_dir, "phy80211"))
            is_monitor_type = iface_type in _WIRELESS_IFACE_TYPES

            if not (has_wireless or has_phy or is_monitor_type):
                continue

            driver = None
            driver_link = os.path.join(iface_dir, "device", "driver")
            if os.path.exists(driver_link):
                try:
                    driver = os.path.basename(os.path.realpath(driver_link)) or None
                except OSError:
                    driver = None

            device_path = os.path.join(iface_dir, "device")
            is_usb = False
            if driver in MONITOR_USB_DRIVERS:
                is_usb = True
            elif os.path.exists(device_path):
                try:
                    if "/usb" in os.path.realpath(device_path).lower():
                        is_usb = True
                except OSError:
                    pass

            operstate = _read_sysfs_text(os.path.join(iface_dir, "operstate"))
            is_monitor = is_monitor_type or iface.startswith("mon")
            is_secondary = iface != "wlan0" and not iface.startswith("p2p")

            entry = {
                "name": iface,
                "type": iface_type,
                "operstate": operstate,
                "driver": driver,
                "is_usb": is_usb,
                "is_monitor": is_monitor,
                "is_secondary": is_secondary,
            }
            wireless_interfaces.append(entry)
            if is_secondary:
                secondary_wireless_interfaces.append(iface)
            if is_monitor:
                monitor_interfaces.append(iface)

    usb_monitor_drivers = []
    if sys_usb_drivers_exists:
        try:
            present_drivers = sorted(os.listdir(usb_drivers_root))
        except OSError:
            present_drivers = []

        for drv in present_drivers:
            if drv not in MONITOR_USB_DRIVERS:
                continue
            drv_dir = os.path.join(usb_drivers_root, drv)
            if not os.path.isdir(drv_dir):
                continue
            bound = []
            try:
                for item in sorted(os.listdir(drv_dir)):
                    if item in _USB_DRIVER_CONTROL_ENTRIES:
                        continue
                    if _USB_BOUND_DEV_RE.match(item):
                        bound.append(item)
            except OSError:
                bound = []
            usb_monitor_drivers.append(
                {
                    "driver": drv,
                    "driver_loaded": True,
                    "bound_devices": bound,
                }
            )

    has_bound_usb_monitor = any(bool(d["bound_devices"]) for d in usb_monitor_drivers)
    dual_radio_available = bool(
        secondary_wireless_interfaces or monitor_interfaces or has_bound_usb_monitor
    )

    return {
        "sys_net_exists": sys_net_exists,
        "sys_usb_drivers_exists": sys_usb_drivers_exists,
        "wireless_interfaces": wireless_interfaces,
        "secondary_wireless_interfaces": secondary_wireless_interfaces,
        "monitor_interfaces": monitor_interfaces,
        "usb_monitor_drivers": usb_monitor_drivers,
        "dual_radio_available": dual_radio_available,
    }


def parse_iw_phy(raw):
    """Parse `iw phy` output for supported interface modes and nl80211 RTT/FTM features."""
    if not raw or not raw.strip():
        return {
            "phys": [],
            "phy_count": 0,
            "interface_modes": [],
            "supports_monitor": False,
            "supports_mesh": False,
            "supports_ftm_responder": False,
            "supports_ftm_initiator": False,
            "supports_rtt_ftm": False,
        }

    phys = []
    current = None
    in_modes = False

    for line in raw.splitlines():
        m_phy = re.match(r"^Wiphy\s+(\S+)", line.strip())
        if m_phy:
            if current is not None:
                phys.append(current)
            current = {
                "name": m_phy.group(1),
                "interface_modes": [],
                "supports_monitor": False,
                "supports_mesh": False,
                "supports_ftm_responder": False,
                "supports_ftm_initiator": False,
            }
            in_modes = False
            continue

        if current is None:
            continue

        stripped = line.strip()
        lower = stripped.lower()

        if lower.startswith("supported interface modes:"):
            in_modes = True
            continue

        if in_modes:
            if stripped.startswith("*"):
                mode = stripped.lstrip("*").strip()
                if mode and mode not in current["interface_modes"]:
                    current["interface_modes"].append(mode)
                    mode_l = mode.lower()
                    if mode_l == "monitor":
                        current["supports_monitor"] = True
                    if "mesh" in mode_l:
                        current["supports_mesh"] = True
                continue
            elif stripped:
                in_modes = False

        if "ftm_responder" in lower or "ftm responder" in lower:
            current["supports_ftm_responder"] = True
        if "ftm_initiator" in lower or "ftm initiator" in lower:
            current["supports_ftm_initiator"] = True

    if current is not None:
        phys.append(current)

    all_modes = sorted({m for p in phys for m in p["interface_modes"]})
    supports_monitor = any(p["supports_monitor"] for p in phys)
    supports_mesh = any(p["supports_mesh"] for p in phys)
    supports_ftm_responder = any(p["supports_ftm_responder"] for p in phys)
    supports_ftm_initiator = any(p["supports_ftm_initiator"] for p in phys)

    return {
        "phys": phys,
        "phy_count": len(phys),
        "interface_modes": all_modes,
        "supports_monitor": supports_monitor,
        "supports_mesh": supports_mesh,
        "supports_ftm_responder": supports_ftm_responder,
        "supports_ftm_initiator": supports_ftm_initiator,
        "supports_rtt_ftm": supports_ftm_responder or supports_ftm_initiator,
    }


def probe_iw_phy(timeout=DEFAULT_IW_TIMEOUT, iw_bin="iw", runner=None):
    """Optionally query `iw phy` with a bounded timeout and graceful fallback."""
    empty = {
        "available": False,
        "status": "UNAVAILABLE",
        "reason": "iw_not_found",
        "phys": [],
        "phy_count": 0,
        "interface_modes": [],
        "supports_monitor": False,
        "supports_mesh": False,
        "supports_ftm_responder": False,
        "supports_ftm_initiator": False,
        "supports_rtt_ftm": False,
    }
    run_fn = runner if runner is not None else subprocess.run
    try:
        proc = run_fn(
            [iw_bin, "phy"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError:
        return empty
    except subprocess.TimeoutExpired:
        out = dict(empty)
        out["status"] = "TIMEOUT"
        out["reason"] = "iw_timeout"
        return out
    except OSError as exc:
        out = dict(empty)
        out["status"] = "ERROR"
        out["reason"] = f"iw_os_error:{exc}"
        return out

    if proc.returncode != 0:
        out = dict(empty)
        out["status"] = "ERROR"
        out["reason"] = f"iw_exit_{proc.returncode}"
        return out

    parsed = parse_iw_phy(proc.stdout or "")
    return {
        "available": True,
        "status": "OBSERVED",
        "reason": "OK",
        **parsed,
    }


def probe_hw_capabilities(
    sys_root=DEFAULT_SYS_ROOT,
    query_iw=True,
    iw_timeout=DEFAULT_IW_TIMEOUT,
    iw_bin="iw",
    iw_runner=None,
):
    """Build a read-only hardware capability inventory for prima, USB dongles, and nl80211."""
    con_mode = probe_prima_con_mode(sys_root=sys_root)
    interfaces = probe_wireless_interfaces_and_usb(sys_root=sys_root)
    if query_iw:
        iw_phy = probe_iw_phy(timeout=iw_timeout, iw_bin=iw_bin, runner=iw_runner)
    else:
        iw_phy = {
            "available": False,
            "status": "SKIPPED",
            "reason": "iw_query_disabled",
            "phys": [],
            "phy_count": 0,
            "interface_modes": [],
            "supports_monitor": False,
            "supports_mesh": False,
            "supports_ftm_responder": False,
            "supports_ftm_initiator": False,
            "supports_rtt_ftm": False,
        }

    monitor_capable = bool(
        (con_mode["exists"] and con_mode["root_writable"])
        or interfaces["dual_radio_available"]
        or iw_phy["supports_monitor"]
    )
    return {
        "sys_root": str(sys_root),
        "prima_con_mode": con_mode,
        "interfaces": interfaces,
        "iw_phy": iw_phy,
        "dual_radio_available": interfaces["dual_radio_available"],
        "monitor_capable": monitor_capable,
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
        CREATE TABLE IF NOT EXISTS hw_capabilities (
            ts REAL,
            con_mode_exists INTEGER,
            con_mode_value INTEGER,
            con_mode_root_writable INTEGER,
            dual_radio_available INTEGER,
            iw_available INTEGER,
            supports_monitor INTEGER,
            supports_mesh INTEGER,
            supports_rtt_ftm INTEGER,
            capabilities_json TEXT
        );
        CREATE TABLE IF NOT EXISTS prima_field_evidence (
            ts REAL,
            field TEXT,
            status TEXT,
            observed_in_signal_poll INTEGER,
            observed_in_bss_count INTEGER,
            bss_total INTEGER
        );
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
    """Prune expired rows across probe_cycles, signal_poll, bss_phy, and capability tables."""
    existing = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    tables = tuple(tbl for tbl in ALL_LAB_DB_TABLES if tbl in existing) or LAB_DB_TABLES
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


def evaluate_prima_field_evidence(signal_data, bss_records):
    """Compare live SIGNAL_POLL and BSS responses against UNVERIFIED_PRIMA_FIELDS.

    Returns a per-field dict mapping each of the 8 UNVERIFIED_PRIMA_FIELDS to
    either ``"observed"`` or ``"absent"`` along with source counts.
    """
    evidence = {}
    bss_list = bss_records or []
    bss_total = len(bss_list)
    for field in UNVERIFIED_PRIMA_FIELDS:
        in_sig = bool(signal_data and signal_data.get(field) is not None)
        bss_hits = sum(1 for rec in bss_list if rec.get(field) is not None)
        observed = in_sig or bss_hits > 0
        sources = []
        if in_sig:
            sources.append("signal_poll")
        if bss_hits > 0:
            sources.append("bss")
        evidence[field] = {
            "status": "observed" if observed else "absent",
            "sources": sources,
            "observed_in_signal_poll": in_sig,
            "observed_in_bss_count": bss_hits,
            "bss_total": bss_total,
        }
    return evidence


def summarize_unverified_fields(signal_data, bss_records):
    """Report which unverified prima fields were observed vs missing in this cycle."""
    evidence = evaluate_prima_field_evidence(signal_data, bss_records)
    status = {}
    for field, note in UNVERIFIED_PRIMA_FIELDS.items():
        observed = evidence[field]["status"] == "observed"
        status[field] = "OBSERVED" if observed else ("STANDBY:" + note)
    return status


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
    sys_root=DEFAULT_SYS_ROOT,
    query_iw=True,
    iw_timeout=DEFAULT_IW_TIMEOUT,
    iw_bin="iw",
    iw_runner=None,
):
    """Execute one bounded probe cycle and persist structured lab records."""
    t0 = time.monotonic()
    ts = time.time()

    resolved_sock = resolve_wpa_socket(sock_path, candidates=candidates)
    reason = "OK"
    if not resolved_sock:
        signal_data = parse_signal_poll("")
        bss_records = []
        status = "STANDBY"
        reason = "WPA_SOCKET_MOUNT_MISSING"
    else:
        sig_status, sig_raw = wpa_cmd("SIGNAL_POLL", sock_path=resolved_sock, timeout=timeout)
        signal_data = parse_signal_poll(sig_raw if sig_status == "OK" else "")

        scan_status, scan_raw = wpa_cmd("SCAN_RESULTS", sock_path=resolved_sock, timeout=timeout)
        scan_rows = parse_scan_results(scan_raw) if scan_status == "OK" else []

        bss_records = []
        for row in scan_rows[:max_bss]:
            bssid = row["bssid"]
            b_status, b_raw = wpa_cmd("BSS " + bssid, sock_path=resolved_sock, timeout=timeout)
            if b_status != "OK":
                continue
            parsed = parse_bss(b_raw, fallback_bssid=bssid)
            if parsed is not None:
                bss_records.append(parsed)

        if sig_status == "STANDBY" and scan_status == "STANDBY":
            status = "STANDBY"
            if sig_raw == "ERR wpa_ctrl_timeout" or scan_raw == "ERR wpa_ctrl_timeout":
                reason = "WPA_CTRL_UNRESPONSIVE"
            elif sig_raw == "ERR socket_absent":
                reason = "WPA_SOCKET_MOUNT_MISSING"
            else:
                reason = sig_raw
        elif signal_data["status"] == "LIVE" or bss_records:
            status = "LIVE"
            reason = "OK"
        else:
            status = "STANDBY"
            reason = "NO_LIVE_WIFI"

    latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
    field_evidence_detail = evaluate_prima_field_evidence(signal_data, bss_records)
    field_evidence = {
        field: info["status"] for field, info in field_evidence_detail.items()
    }
    field_status = summarize_unverified_fields(signal_data, bss_records)
    hw_caps = probe_hw_capabilities(
        sys_root=sys_root,
        query_iw=query_iw,
        iw_timeout=iw_timeout,
        iw_bin=iw_bin,
        iw_runner=iw_runner,
    )

    cycle_jsonl = {
        "ts": ts,
        "status": status,
        "reason": reason,
        "sock_path": resolved_sock,
        "latency_ms": latency_ms,
        "bss_count": len(bss_records),
        "signal_poll": signal_data,
        "bss": bss_records,
        "unverified_prima_fields": field_status,
        "prima_field_evidence": field_evidence,
    }
    cycle = {
        **cycle_jsonl,
        "hw_capabilities": hw_caps,
    }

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
        con_mode = hw_caps["prima_con_mode"]
        iw_phy = hw_caps["iw_phy"]
        db_conn.execute(
            "INSERT INTO hw_capabilities VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                ts,
                int(bool(con_mode["exists"])),
                con_mode["value"],
                int(bool(con_mode["root_writable"])),
                int(bool(hw_caps["dual_radio_available"])),
                int(bool(iw_phy["available"])),
                int(bool(iw_phy["supports_monitor"])),
                int(bool(iw_phy["supports_mesh"])),
                int(bool(iw_phy["supports_rtt_ftm"])),
                json.dumps(hw_caps),
            ),
        )
        for field, info in field_evidence_detail.items():
            db_conn.execute(
                "INSERT INTO prima_field_evidence VALUES(?,?,?,?,?,?)",
                (
                    ts,
                    field,
                    info["status"],
                    int(bool(info["observed_in_signal_poll"])),
                    info["observed_in_bss_count"],
                    info["bss_total"],
                ),
            )
        db_conn.commit()

    hw_caps_record = {
        "record_type": "hw_capabilities",
        "ts": ts,
        "hw_capabilities": hw_caps,
    }
    if jsonl_writer is not None:
        jsonl_writer.append(cycle_jsonl)
        jsonl_writer.append(hw_caps_record)
    elif jsonl_path:
        writer = RotatingJsonlWriter(
            jsonl_path,
            max_total_bytes=jsonl_max_bytes,
            backup_count=jsonl_backups,
        )
        writer.append(cycle_jsonl)
        writer.append(hw_caps_record)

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
    parser.add_argument("--sys-root", default=DEFAULT_SYS_ROOT, help="sysfs root for read-only hardware inventory")
    parser.add_argument("--no-iw", action="store_true", help="skip optional `iw phy` capability query")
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
    try:
        while not stop_flag:
            cycle = probe_once(
                sock_path=args.sock,
                db_conn=conn,
                jsonl_path=args.jsonl,
                jsonl_writer=jsonl_writer,
                timeout=args.timeout,
                max_bss=args.max_bss,
                sys_root=args.sys_root,
                query_iw=not args.no_iw,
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
