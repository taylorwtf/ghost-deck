#!/usr/bin/env python3
# rf_collector.py - STAGE2 fusion collector (TB-X704V). Live sensors only; STANDBY when absent.
# Sources: wpa_supplicant ctrl (Wi-Fi BSS), lte_watch state (DIAG/LTE), /sys polls (USB RTL-SDR,
# microSD), rf_state.json sidecar if a future Android feeder appears (GNSS/BLE/cells).
from collections import namedtuple
import glob, json, math, os, re, socket, sqlite3, subprocess, sys, threading, time

_DECK_DIR = os.path.dirname(os.path.abspath(__file__))
if _DECK_DIR not in sys.path:
    sys.path.insert(0, _DECK_DIR)
import trusted_io
try:
    from deck.lab.wifi_sockets import (
        DEFAULT_WPA_SOCK_CANDIDATES,
        resolve_wpa_socket,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    from lab.wifi_sockets import (
        DEFAULT_WPA_SOCK_CANDIDATES,
        resolve_wpa_socket,
    )
try:
    from lab.runtime import MIN_SYNCED_EPOCH_S, prune_sqlite_tables
except ImportError:  # pragma: no cover - package import path
    from deck.lab.runtime import MIN_SYNCED_EPOCH_S, prune_sqlite_tables

SOCK_CANDIDATES = DEFAULT_WPA_SOCK_CANDIDATES
DB = "/root/deck/rf.db"
LTE_STATE = "/data/adb/edge-core/lte_state.json"
SIDE = "/data/adb/edge-core/rf_state.json"
OUT = "/data/adb/edge-core/deck_state.json"
OUI = "/root/deck/oui.txt"
SCAN_S, POLL_S = 15, 5
SCAN_SAVER_S = 60
SCAN_LOW_S = 120
SCAN_CRITICAL_S = 300
SAVER_DUMPSYS_INTERVAL_S = 120

BATTERY_CAPACITY_PATH = "/sys/class/power_supply/battery/capacity"
BATTERY_STATUS_PATH = "/sys/class/power_supply/battery/status"
USB_ONLINE_PATH = "/sys/class/power_supply/usb/online"
THERMAL_ZONE_GLOB = "/sys/class/thermal/thermal_zone*"

BATTERY_SAVER_PCT = 50
BATTERY_SAVER_RESTORE_PCT = 55
BATTERY_LOW_PCT = 15
BATTERY_CRITICAL_PCT = 8
BATTERY_RESTORE_PCT = 22
THERMAL_ELEVATED_C = 45.0
THERMAL_ELEVATED_RESTORE_C = 42.0
THERMAL_CEILING_C = 55.0
THERMAL_CEILING_RESTORE_C = 50.0

PRUNE_INTERVAL_S = 3600
RETENTION_S = 7 * 86400
PRUNE_BATCH = 10000
PRUNE_MAX_BATCHES = 10
_DEFAULT_RF_DB_MAX_BYTES = 250 * 1024 * 1024


def _parse_max_bytes_env(name, default):
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        val = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return val if val > 0 else default


def _parse_int_env(name, default, *, min_val=None, max_val=None):
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        val = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    if min_val is not None and val < min_val:
        return default
    if max_val is not None and val > max_val:
        return default
    return val


def _parse_float_env(name, default, *, min_val=None, max_val=None):
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        val = float(str(raw).strip())
    except (TypeError, ValueError):
        return default
    if not math.isfinite(val):
        return default
    if min_val is not None and val < min_val:
        return default
    if max_val is not None and val > max_val:
        return default
    return val


def _read_sysfs(path, default=None):
    if not path:
        return default
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return default


def read_thermal_zones(thermal_glob=None):
    """Read TB-X704V thermal zones using deck_server.py scaling and pa_therm* exclusion."""
    pattern = (
        os.environ.get("DECK_THERMAL_GLOB", THERMAL_ZONE_GLOB)
        if thermal_glob is None
        else thermal_glob
    )
    if not pattern:
        return []
    out = []
    try:
        zones = sorted(glob.glob(pattern))
    except OSError:
        return []
    for z in zones:
        t = _read_sysfs(os.path.join(z, "temp"))
        typ = _read_sysfs(os.path.join(z, "type"), os.path.basename(z))
        if not (t and t.lstrip("-").isdigit()):
            continue
        v = int(t)
        if typ.startswith("tsens"):
            v /= 10.0            # msm tsens: deci-degrees
        elif typ in ("xo_therm", "xo_therm_buf", "case_therm"):
            v /= 1.0             # whole degrees
        elif typ.startswith("pa_therm"):
            continue             # unconnected on this board
        else:
            v /= 1000.0          # bms/pmu/charger: milli-degrees
        if 0 < v < 90:
            out.append({"zone": typ, "c": round(v, 1)})
    return out


def read_power_thermal_state(
    battery_capacity_path=None,
    battery_status_path=None,
    usb_online_path=None,
    thermal_glob=None,
):
    """Read battery capacity/status, USB online state, and max thermal temp safely."""
    cap_path = (
        os.environ.get("DECK_BATTERY_CAPACITY_PATH", BATTERY_CAPACITY_PATH)
        if battery_capacity_path is None
        else battery_capacity_path
    )
    status_path = (
        os.environ.get("DECK_BATTERY_STATUS_PATH", BATTERY_STATUS_PATH)
        if battery_status_path is None
        else battery_status_path
    )
    usb_path = (
        os.environ.get("DECK_USB_ONLINE_PATH", USB_ONLINE_PATH)
        if usb_online_path is None
        else usb_online_path
    )

    battery_pct = None
    raw_cap = _read_sysfs(cap_path)
    if raw_cap is not None and raw_cap.isdigit():
        val = int(raw_cap)
        if 0 <= val <= 100:
            battery_pct = val

    raw_status = _read_sysfs(status_path)
    status_norm = raw_status.strip().lower() if raw_status else ""
    charging = status_norm in ("charging", "full")

    raw_usb = _read_sysfs(usb_path)
    usb_online = (raw_usb == "1") if raw_usb is not None else False

    zones = read_thermal_zones(thermal_glob=thermal_glob)
    max_temp_c = max((z["c"] for z in zones), default=None)

    return {
        "battery_pct": battery_pct,
        "battery_status": raw_status,
        "charging": charging,
        "usb_online": usb_online,
        "external_power": charging or usb_online,
        "max_temp_c": max_temp_c,
        "thermal_zones": zones,
    }


ScanProfile = namedtuple(
    "ScanProfile",
    (
        "tier",
        "scan_interval_s",
        "active_scan",
        "active_scan_min_interval_s",
        "dumpsys_enabled",
        "dumpsys_min_interval_s",
    ),
)


class PowerThermalPolicy:
    """In-memory power & thermal adaptive scan policy with hysteresis."""

    def __init__(
        self,
        *,
        battery_capacity_path=None,
        battery_status_path=None,
        usb_online_path=None,
        thermal_glob=None,
        battery_saver_pct=None,
        battery_saver_restore_pct=None,
        battery_low_pct=None,
        battery_critical_pct=None,
        battery_restore_pct=None,
        thermal_elevated_c=None,
        thermal_elevated_restore_c=None,
        thermal_ceiling_c=None,
        thermal_ceiling_restore_c=None,
        normal_interval_s=None,
        saver_interval_s=None,
        low_interval_s=None,
        critical_interval_s=None,
        saver_dumpsys_interval_s=None,
    ):
        self.battery_capacity_path = battery_capacity_path
        self.battery_status_path = battery_status_path
        self.usb_online_path = usb_online_path
        self.thermal_glob = thermal_glob

        self.battery_saver_pct = (
            _parse_int_env("DECK_BATTERY_SAVER_PCT", BATTERY_SAVER_PCT, min_val=0, max_val=100)
            if battery_saver_pct is None
            else int(battery_saver_pct)
        )
        self.battery_saver_restore_pct = (
            _parse_int_env(
                "DECK_BATTERY_SAVER_RESTORE_PCT",
                BATTERY_SAVER_RESTORE_PCT,
                min_val=0,
                max_val=100,
            )
            if battery_saver_restore_pct is None
            else int(battery_saver_restore_pct)
        )
        self.battery_low_pct = (
            _parse_int_env("DECK_BATTERY_LOW_PCT", BATTERY_LOW_PCT, min_val=0, max_val=100)
            if battery_low_pct is None
            else int(battery_low_pct)
        )
        self.battery_critical_pct = (
            _parse_int_env(
                "DECK_BATTERY_CRITICAL_PCT", BATTERY_CRITICAL_PCT, min_val=0, max_val=100
            )
            if battery_critical_pct is None
            else int(battery_critical_pct)
        )
        self.battery_restore_pct = (
            _parse_int_env("DECK_BATTERY_RESTORE_PCT", BATTERY_RESTORE_PCT, min_val=0, max_val=100)
            if battery_restore_pct is None
            else int(battery_restore_pct)
        )
        self.thermal_elevated_c = (
            _parse_float_env("DECK_THERMAL_ELEVATED_C", THERMAL_ELEVATED_C, min_val=1.0, max_val=89.0)
            if thermal_elevated_c is None
            else float(thermal_elevated_c)
        )
        self.thermal_elevated_restore_c = (
            _parse_float_env(
                "DECK_THERMAL_ELEVATED_RESTORE_C",
                THERMAL_ELEVATED_RESTORE_C,
                min_val=1.0,
                max_val=89.0,
            )
            if thermal_elevated_restore_c is None
            else float(thermal_elevated_restore_c)
        )
        self.thermal_ceiling_c = (
            _parse_float_env("DECK_THERMAL_CEILING_C", THERMAL_CEILING_C, min_val=1.0, max_val=89.0)
            if thermal_ceiling_c is None
            else float(thermal_ceiling_c)
        )
        self.thermal_ceiling_restore_c = (
            _parse_float_env(
                "DECK_THERMAL_CEILING_RESTORE_C",
                THERMAL_CEILING_RESTORE_C,
                min_val=1.0,
                max_val=89.0,
            )
            if thermal_ceiling_restore_c is None
            else float(thermal_ceiling_restore_c)
        )

        self.normal_interval_s = (
            _parse_int_env("DECK_SCAN_NORMAL_S", SCAN_S, min_val=1)
            if normal_interval_s is None
            else int(normal_interval_s)
        )
        self.saver_interval_s = (
            _parse_int_env("DECK_SCAN_SAVER_S", SCAN_SAVER_S, min_val=1)
            if saver_interval_s is None
            else int(saver_interval_s)
        )
        self.low_interval_s = (
            _parse_int_env("DECK_SCAN_LOW_S", SCAN_LOW_S, min_val=1)
            if low_interval_s is None
            else int(low_interval_s)
        )
        self.critical_interval_s = (
            _parse_int_env("DECK_SCAN_CRITICAL_S", SCAN_CRITICAL_S, min_val=1)
            if critical_interval_s is None
            else int(critical_interval_s)
        )
        self.saver_dumpsys_interval_s = (
            _parse_int_env("DECK_SAVER_DUMPSYS_INTERVAL_S", SAVER_DUMPSYS_INTERVAL_S, min_val=1)
            if saver_dumpsys_interval_s is None
            else int(saver_dumpsys_interval_s)
        )

        self._battery_critical = False
        self._battery_low = False
        self._battery_saver = False
        self._thermal_high = False
        self._thermal_elevated = False
        self.last_state = None

    def evaluate(self, state=None):
        if state is None:
            state = read_power_thermal_state(
                battery_capacity_path=self.battery_capacity_path,
                battery_status_path=self.battery_status_path,
                usb_online_path=self.usb_online_path,
                thermal_glob=self.thermal_glob,
            )
        self.last_state = state

        battery_pct = state.get("battery_pct")
        external_power = bool(state.get("external_power"))
        max_temp_c = state.get("max_temp_c")

        # Update battery hysteresis latches (fail-safe clear on external power or missing sysfs)
        if external_power or battery_pct is None:
            self._battery_critical = False
            self._battery_low = False
            self._battery_saver = False
        else:
            if battery_pct < self.battery_critical_pct:
                self._battery_critical = True
            elif battery_pct >= self.battery_restore_pct:
                self._battery_critical = False

            if battery_pct < self.battery_low_pct:
                self._battery_low = True
            elif battery_pct >= self.battery_restore_pct:
                self._battery_low = False

            if battery_pct <= self.battery_saver_pct:
                self._battery_saver = True
            elif battery_pct >= self.battery_saver_restore_pct:
                self._battery_saver = False

        # Update thermal hysteresis latches (applies even when charging/USB online)
        if max_temp_c is None:
            self._thermal_high = False
            self._thermal_elevated = False
        else:
            if max_temp_c >= self.thermal_ceiling_c:
                self._thermal_high = True
            elif max_temp_c <= self.thermal_ceiling_restore_c:
                self._thermal_high = False

            if max_temp_c >= self.thermal_elevated_c:
                self._thermal_elevated = True
            elif max_temp_c <= self.thermal_elevated_restore_c:
                self._thermal_elevated = False

        if self._battery_critical:
            return ScanProfile(
                tier="critical",
                scan_interval_s=self.critical_interval_s,
                active_scan=False,
                active_scan_min_interval_s=None,
                dumpsys_enabled=False,
                dumpsys_min_interval_s=None,
            )
        if self._battery_low or self._thermal_high:
            return ScanProfile(
                tier="low_battery" if self._battery_low else "high_thermal",
                scan_interval_s=self.low_interval_s,
                active_scan=False,
                active_scan_min_interval_s=None,
                dumpsys_enabled=False,
                dumpsys_min_interval_s=None,
            )
        if self._battery_saver or self._thermal_elevated:
            return ScanProfile(
                tier="battery_saver",
                scan_interval_s=self.saver_interval_s,
                active_scan=True,
                active_scan_min_interval_s=self.saver_interval_s,
                dumpsys_enabled=True,
                dumpsys_min_interval_s=self.saver_dumpsys_interval_s,
            )
        return ScanProfile(
            tier="normal",
            scan_interval_s=self.normal_interval_s,
            active_scan=True,
            active_scan_min_interval_s=0,
            dumpsys_enabled=True,
            dumpsys_min_interval_s=0,
        )


_CURRENT_POLICY = None
_CURRENT_POLICY_NOW = None
_LAST_DUMPSYS_TS = None


def _set_current_policy(policy, now=None):
    global _CURRENT_POLICY, _CURRENT_POLICY_NOW
    _CURRENT_POLICY = policy
    _CURRENT_POLICY_NOW = now


def _clear_current_policy():
    global _CURRENT_POLICY, _CURRENT_POLICY_NOW
    _CURRENT_POLICY = None
    _CURRENT_POLICY_NOW = None


RF_DB_MAX_BYTES = _parse_max_bytes_env("DECK_RF_DB_MAX_BYTES", _DEFAULT_RF_DB_MAX_BYTES)
TABLE_RETENTION_S = {
    "rssi_hist": RETENTION_S,
    "events": 30 * 86400,
    "cells": RETENTION_S,
    "phy": RETENTION_S,
    "sib1": RETENTION_S,
    "mib": RETENTION_S,
    "paging": RETENTION_S,
    "gnss": RETENTION_S,
    "wifi": 30 * 86400,
    "ring_manifest": 30 * 86400,
}
TABLE_TS_COL = {
    "wifi": "last",
}
LAZY_LTE_TABLES = ("phy", "sib1", "mib", "paging", "ring_manifest")

def log(*a): print("[collector]", *a, flush=True)

def _table_has_key_pk(conn, table):
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    pk_cols = [r[1] for r in rows if r[5] > 0]
    return pk_cols == ["key"]


def _table_has_unique_key_index(conn, table):
    for row in conn.execute(f"PRAGMA index_list({table})").fetchall():
        # (seq, name, unique, origin, partial)
        if row[2] != 1 or row[4] != 0:
            continue
        idx_name = row[1].replace('"', '""')
        cols = [r[2] for r in conn.execute(f'PRAGMA index_info("{idx_name}")').fetchall()]
        if cols == ["key"]:
            return True
    return False


def _migrate_watch_and_notes_uniqueness(conn):
    need_watch = not _table_has_key_pk(conn, "watch") and not _table_has_unique_key_index(conn, "watch")
    need_notes = not _table_has_key_pk(conn, "notes") and not _table_has_unique_key_index(conn, "notes")
    if not (need_watch or need_notes):
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        if need_watch:
            conn.execute("""
            DELETE FROM watch
            WHERE EXISTS (
                SELECT 1 FROM watch AS w2
                WHERE w2.key IS watch.key
                  AND (
                      (w2.ts IS NOT NULL AND watch.ts IS NULL)
                      OR (w2.ts > watch.ts)
                      OR (w2.ts IS watch.ts AND w2.rowid > watch.rowid)
                  )
            )
            """)
            conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_watch_key_unique ON watch(key)")
        if need_notes:
            conn.execute("""
            DELETE FROM notes
            WHERE rowid NOT IN (
                SELECT MAX(rowid) FROM notes GROUP BY key
            )
            """)
            conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_notes_key_unique ON notes(key)")
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def db_init():
    c = sqlite3.connect(DB, timeout=15)
    c.execute("PRAGMA journal_mode=WAL")
    c.executescript("""
    CREATE TABLE IF NOT EXISTS wifi(bssid TEXT,ssid TEXT,chan INTEGER,mhz INTEGER,rssi INTEGER,
      cipher TEXT,vendor TEXT,first REAL,last REAL,PRIMARY KEY(bssid));
    CREATE TABLE IF NOT EXISTS events(ts REAL,src TEXT,kind TEXT,data TEXT);
    CREATE TABLE IF NOT EXISTS cells(ts REAL,sim TEXT,data TEXT);
    CREATE TABLE IF NOT EXISTS rssi_hist(key TEXT,ts REAL,v REAL);
    CREATE TABLE IF NOT EXISTS watch(key TEXT,ts REAL,PRIMARY KEY(key));
    CREATE TABLE IF NOT EXISTS notes(key TEXT,txt TEXT,PRIMARY KEY(key));
    CREATE TABLE IF NOT EXISTS gnss(ts REAL,lat REAL,lon REAL,alt REAL,sats INTEGER,cn0 REAL);
    CREATE INDEX IF NOT EXISTS idx_rssi_hist_ts ON rssi_hist(ts);
    CREATE INDEX IF NOT EXISTS idx_rssi_hist_key_ts ON rssi_hist(key, ts);
    CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
    CREATE INDEX IF NOT EXISTS idx_cells_ts ON cells(ts);
    CREATE INDEX IF NOT EXISTS idx_gnss_ts ON gnss(ts);
    CREATE INDEX IF NOT EXISTS idx_wifi_last ON wifi(last);
    """)
    _migrate_watch_and_notes_uniqueness(c)
    c.commit()
    return c

def load_oui():
    m = {}
    try:
        for ln in open(OUI):
            if ln.startswith("#") or not ln.strip():
                continue
            p = ln.split(None, 2)
            if len(p) >= 2:
                hexs = p[0].replace("-", "").upper()
                m[hexs[:6]] = (p[2].strip() if len(p) > 2 else p[1])
    except OSError:
        pass
    return m

def wpa(cmd):
    resolved_sock = resolve_wpa_socket(candidates=SOCK_CANDIDATES)
    if not resolved_sock:
        return "ERR no wpa socket"
    s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    # client socket must live where uid 1010 (supplicant) can write replies
    tmp = os.path.join(os.path.dirname(resolved_sock), "wpc_%d" % os.getpid())
    try:
        try: os.unlink(tmp)
        except OSError: pass
        s.bind(tmp)
        os.chmod(tmp, 0o666)
        s.connect(resolved_sock)
        s.sendall(cmd.encode())
        s.settimeout(4)
        out = []
        while True:
            try:
                d = s.recv(65536)
            except socket.timeout:
                break
            if not d: break
            out.append(d.decode("utf-8", "replace"))
            if len(d) < 65536: break
        return "".join(out)
    except Exception as e:
        return "ERR " + str(e)
    finally:
        s.close()
        try: os.unlink(tmp)
        except OSError: pass

_LAST_DUMPSYS_DISCONNECTED = False


def _sanitize_mwifiinfo_ssid(raw_ssid):
    ssid = raw_ssid.strip()
    if len(ssid) >= 2 and ssid[0] == '"' and ssid[-1] == '"':
        ssid = ssid[1:-1]
    return ssid.strip() or "<hidden>"


def is_valid_wifi_row(bssid, mhz, rssi, ssid=None, supplicant_state=None):
    """Validate Wi-Fi BSS attributes before inserting into rf.db (ZERO-MOCK)."""
    if not isinstance(bssid, str):
        return False
    bssid_clean = bssid.strip().lower()
    if (
        not bssid_clean
        or ":" not in bssid_clean
        or bssid_clean in ("00:00:00:00:00:00", "02:00:00:00:00:00")
    ):
        return False
    try:
        rssi_val = int(rssi)
        mhz_val = int(mhz)
    except (TypeError, ValueError):
        return False
    if rssi_val < -120 or rssi_val > -1:
        return False
    if not ((2400 <= mhz_val <= 2500) or (4900 <= mhz_val <= 7125)):
        return False
    if ssid is not None:
        ssid_clean = str(ssid).strip().strip('"').strip().lower()
        if ssid_clean == "<unknown ssid>":
            return False
    if supplicant_state is not None:
        if str(supplicant_state).strip().upper() != "COMPLETED":
            return False
    return True


def parse_dumpsys_wifi(out):
    """Parse dumpsys wifi output into (valid_rows, disconnected_observed)."""
    rows = []
    disconnected = False
    started = False
    for ln in out.splitlines():
        if ln.strip().startswith("BSSID"):
            started = True
            continue
        if not started:
            continue
        p = ln.split()
        if len(p) < 5 or ":" not in p[0]:
            if rows:
                break
            continue
        try:
            mhz = int(p[1]); rssi = int(p[2])
        except ValueError:
            continue
        ssid = " ".join(p[4:-1]) if len(p) > 5 else "<hidden>"
        if is_valid_wifi_row(p[0], mhz, rssi, ssid=ssid):
            rows.append((p[0], mhz, rssi, ssid))
    if not rows:
        for ln in out.splitlines():
            if "mWifiInfo " not in ln:
                continue
            m_ssid = re.search(r"SSID:\s*(.*?),\s*BSSID:", ln)
            m_bssid = re.search(r"BSSID:\s*([0-9a-fA-F:]{17})", ln)
            m_state = re.search(r"Supplicant state:\s*([^,]+)", ln)
            m_rssi = re.search(r"RSSI:\s*(-?\d+)", ln)
            m_freq = re.search(r"Frequency:\s*(-?\d+)MHz", ln)
            sup_state = m_state.group(1).strip().upper() if m_state else ""
            if m_ssid and m_bssid and m_rssi and m_freq:
                ssid = _sanitize_mwifiinfo_ssid(m_ssid.group(1))
                bssid = m_bssid.group(1).strip()
                rssi = int(m_rssi.group(1))
                mhz = int(m_freq.group(1))
                if is_valid_wifi_row(bssid, mhz, rssi, ssid=ssid, supplicant_state=sup_state):
                    rows.append((bssid, mhz, rssi, ssid))
                    disconnected = False
                    break
            disconnected = True
    return rows, disconnected


def dumpsys_bss():
    # fallback when wpa_ctrl is unreachable: parse the framework scan table
    global _LAST_DUMPSYS_DISCONNECTED
    _LAST_DUMPSYS_DISCONNECTED = False
    try:
        out = subprocess.run(
            ["/system/bin/sh", "-c", "dumpsys wifi"],
            capture_output=True, timeout=15).stdout.decode("utf8", "replace")
    except Exception:
        return []
    rows, disconnected = parse_dumpsys_wifi(out)
    _LAST_DUMPSYS_DISCONNECTED = disconnected
    return rows

HIST_T = {}
def hist_add(db, key, v, now):
    last = HIST_T.get(key, 0)
    if now < last or now - last >= 60:
        HIST_T[key] = now
        db.execute("INSERT INTO rssi_hist VALUES(?,?,?)", (key, now, v))

WIFISCAN_PATHS = (
    "/data/adb/edge-core/wifiscan/wifi_scan.json",
    "/data/adb/edge-core/wifi_scan.json",
)
WIFISCAN_LAST = {}
WIFISCAN_MAX_FUTURE_S = 120

def wifiscan_poll(db, oui, st):
    # Native helper writes scan rows to its private dir; boot hook binds it at
    # /data/adb/edge-core/wifiscan/. Rows: [ssid, bssid, level, channel, frequency, capabilities]
    for path in WIFISCAN_PATHS:
        try:
            with open(path) as fh:
                stat = os.fstat(fh.fileno())
                file_sig = (stat.st_mtime_ns, stat.st_size)
                doc = json.load(fh)
        except Exception:
            continue
        if not isinstance(doc, dict):
            continue
        ts_raw = doc.get("ts")
        if isinstance(ts_raw, bool) or not isinstance(ts_raw, (int, float)):
            continue
        ts = float(ts_raw)
        if not math.isfinite(ts):
            continue
        rows = doc.get("rows")
        if not isinstance(rows, list) or not rows:
            continue
        now = time.time()
        if ts < now - 120 or ts > now + WIFISCAN_MAX_FUTURE_S:
            continue
        sample_ts = min(ts, now)
        cached = WIFISCAN_LAST.get(path)
        if cached is not None:
            cached_raw_ts, cached_sample_ts, cached_now, cached_n, cached_sig = cached
            same_snapshot = (file_sig == cached_sig and ts == cached_raw_ts)
            clock_stepped_back = (now < cached_now) or (cached_sample_ts > now)
            if same_snapshot or (not clock_stepped_back and sample_ts <= cached_sample_ts):
                st["wifi"] = "LIVE"
                st["wifi_networks"] = cached_n
                st["wifi_src"] = "wifiscan"
                return True
        n = 0
        for r in rows:
            try:
                if not isinstance(r, (list, tuple)) or len(r) < 5:
                    continue
                ssid_raw, bssid_raw, lvl_raw, chan_raw, mhz_raw = r[0], r[1], r[2], r[3], r[4]
                caps_raw = r[5] if len(r) > 5 else "?"
                if not isinstance(bssid_raw, str):
                    continue
                bssid = bssid_raw.strip().lower()
                if not bssid or ":" not in bssid:
                    continue
                if any(isinstance(v, bool) for v in (lvl_raw, chan_raw, mhz_raw)):
                    continue
                lvl = int(lvl_raw)
                chan = int(chan_raw)
                mhz = int(mhz_raw)
                if ssid_raw is None:
                    ssid = "<hidden>"
                elif isinstance(ssid_raw, str):
                    ssid = ssid_raw.strip() or "<hidden>"
                else:
                    continue
                if caps_raw is None:
                    caps = "?"
                elif isinstance(caps_raw, str):
                    caps = caps_raw.strip() or "?"
                else:
                    continue
            except Exception:
                continue
            if not is_valid_wifi_row(bssid, mhz, lvl, ssid=ssid):
                continue
            b6 = bssid.replace(":", "")[:6].upper()
            vend = oui.get(b6, "")
            row = db.execute("SELECT first FROM wifi WHERE bssid=?", (bssid,)).fetchone()
            if row:
                db.execute("UPDATE wifi SET ssid=?,chan=?,mhz=?,rssi=?,cipher=?,vendor=?,last=? WHERE bssid=?",
                           (ssid, chan, mhz, lvl, caps, vend, sample_ts, bssid))
                hist_add(db, "w:" + bssid, lvl, sample_ts)
            else:
                db.execute("INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                           (bssid, ssid, chan, mhz, lvl, caps, vend, sample_ts, sample_ts))
                db.execute("INSERT INTO events VALUES(?,?,?,?)",
                           (sample_ts, "wifi", "new_bss", bssid + " " + ssid))
                hist_add(db, "w:" + bssid, lvl, sample_ts)
            n += 1
        if n:
            db.commit()
            WIFISCAN_LAST[path] = (ts, sample_ts, now, n, file_sig)
            st["wifi"] = "LIVE"
            st["wifi_networks"] = n
            st["wifi_src"] = "wifiscan"
            return True
    return False

def wifi_poll(db, oui, st, *, policy=None, now=None):
    global _LAST_DUMPSYS_DISCONNECTED, _LAST_DUMPSYS_TS
    if wifiscan_poll(db, oui, st):
        return
    r = wpa("SCAN_RESULTS")
    if r.startswith("ERR") or "FAIL" in r or not r.strip():
        active_policy = _CURRENT_POLICY if policy is None else policy
        if active_policy is not None:
            if not active_policy.dumpsys_enabled:
                st["wifi"] = "STANDBY_PASSIVE"
                return
            min_dumpsys_iv = active_policy.dumpsys_min_interval_s or 0
            if min_dumpsys_iv > 0:
                cur_now = (
                    _CURRENT_POLICY_NOW
                    if (now is None and _CURRENT_POLICY_NOW is not None)
                    else (time.time() if now is None else now)
                )
                if (
                    _LAST_DUMPSYS_TS is not None
                    and cur_now >= _LAST_DUMPSYS_TS
                    and (cur_now - _LAST_DUMPSYS_TS) < min_dumpsys_iv
                ):
                    st["wifi"] = "STANDBY_THROTTLED"
                    return
                _LAST_DUMPSYS_TS = cur_now
        _LAST_DUMPSYS_DISCONNECTED = False
        raw_rows = dumpsys_bss()
        rows = [
            (bssid, mhz, lvl, ssid)
            for bssid, mhz, lvl, ssid in raw_rows
            if is_valid_wifi_row(bssid, mhz, lvl, ssid=ssid)
        ]
        if not rows:
            if _LAST_DUMPSYS_DISCONNECTED or raw_rows:
                st["wifi"] = "STANDBY_DISCONNECTED"
            else:
                st["wifi"] = "STANDBY_CTRL_" + r[:20]
            return
        now = time.time()
        n = 0
        for bssid, mhz, lvl, ssid in rows:
            bssid = bssid.strip().lower()
            if mhz < 2500:
                chan = 14 if mhz == 2484 else (mhz - 2407) // 5
            else:
                chan = (mhz - 5000) // 5
            b6 = bssid.replace(":", "")[:6].upper()
            vend = oui.get(b6, "")
            row = db.execute("SELECT first FROM wifi WHERE bssid=?", (bssid,)).fetchone()
            if row:
                db.execute("UPDATE wifi SET ssid=?,chan=?,mhz=?,rssi=?,vendor=?,last=? WHERE bssid=?",
                           (ssid, chan, mhz, lvl, vend, now, bssid))
                hist_add(db, "w:" + bssid, lvl, now)
            else:
                db.execute("INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                           (bssid, ssid, chan, mhz, lvl, "?", vend, now, now))
                db.execute("INSERT INTO events VALUES(?,?,?,?)",
                           (now, "wifi", "new_bss", bssid + " " + ssid))
                hist_add(db, "w:" + bssid, lvl, now)
            n += 1
        db.commit()
        st["wifi"] = "LIVE"
        st["wifi_networks"] = n
        st["wifi_src"] = "dumpsys"
        return
    lines = r.splitlines()
    if lines and lines[0].lower().startswith("bssid"):
        lines = lines[1:]
    now = time.time()
    n = 0
    for ln in lines:
        if not ln.strip():
            continue
        p = ln.split("\t", 4)
        if len(p) < 4:
            continue
        bssid = p[0].strip().lower()
        if not bssid or ":" not in bssid:
            continue
        freq, signal_level, flags = p[1].strip(), p[2].strip(), p[3].strip()
        ssid_raw = p[4].strip() if len(p) >= 5 else ""
        try:
            mhz = int(freq)
            rssi = int(signal_level)
        except ValueError:
            continue
        enc = flags or "?"
        ssid = ssid_raw or "<hidden>"
        if not is_valid_wifi_row(bssid, mhz, rssi, ssid=ssid):
            continue
        if mhz < 2500:
            chan = 14 if mhz == 2484 else (mhz - 2407) // 5
        else:
            chan = (mhz - 5000) // 5
        b6 = bssid.replace(":", "")[:6].upper()
        vend = oui.get(b6, "")
        row = db.execute("SELECT first FROM wifi WHERE bssid=?", (bssid,)).fetchone()
        if row:
            db.execute("UPDATE wifi SET ssid=?,chan=?,mhz=?,rssi=?,cipher=?,vendor=?,last=? WHERE bssid=?",
                       (ssid, chan, mhz, rssi, enc, vend, now, bssid))
            hist_add(db, "w:" + bssid, rssi, now)
        else:
            db.execute("INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                       (bssid, ssid, chan, mhz, rssi, enc, vend, now, now))
            db.execute("INSERT INTO events VALUES(?,?,?,?)", (now, "wifi", "new_bss", bssid + " " + ssid))
            hist_add(db, "w:" + bssid, rssi, now)
        n += 1
    db.commit()
    band5 = any(x for x in db.execute("SELECT 1 FROM wifi WHERE mhz>2500 LIMIT 1"))
    st["wifi"] = "LIVE"
    st["wifi_networks"] = n
    st["wifi_5ghz_seen"] = band5

SEEN_SDR = set()

def usb_poll(db, st, seen_sdr=None):
    if seen_sdr is None:
        seen_sdr = SEEN_SDR
    found = set()
    for d in glob.glob("/sys/bus/usb/devices/*/idVendor"):
        try:
            with open(d) as vf, open(d.replace("idVendor", "idProduct")) as pf:
                v = vf.read().strip()
                pid = pf.read().strip()
            if v == "0bda" and pid in ("2832", "2838", "b838", "b832"):
                found.add(v + ":" + pid)
        except OSError:
            pass
    seen_sdr.intersection_update(found)
    if found:
        st["rtl_sdr"] = "PRESENT_NO_KERNEL_DRIVER"  # no dvb/rtl .ko in stock kernel (audit-verified)
        new_devices = sorted(found - seen_sdr)
        if new_devices:
            now = time.time()
            for f in new_devices:
                db.execute("INSERT INTO events VALUES(?,?,?,?)", (now, "usb", "rtl_sdr_present", f))
            db.commit()
            seen_sdr.update(new_devices)
    else:
        st["rtl_sdr"] = "STANDBY_NOT_PRESENT"
    st["sdcard"] = "STANDBY" if not glob.glob("/sys/block/mmcblk1") else "MOUNTED"

def _is_cell_dict(item):
    return isinstance(item, dict) and (
        item.get("pci") is not None or item.get("earfcn") is not None
    )

def _normalize_sidecar_cells(payload):
    if isinstance(payload, list):
        return [item for item in payload if _is_cell_dict(item)]
    if isinstance(payload, dict):
        cells = payload.get("cells")
        if isinstance(cells, list):
            return [item for item in cells if _is_cell_dict(item)]
        if _is_cell_dict(payload):
            return [payload]
    return []

def lte_poll(db, st):
    try:
        d = json.load(open(LTE_STATE))
        st["lte"] = d.get("status")
        st["lte_diag_bytes"] = d.get("bytes")
        st["lte_sim"] = d.get("sim")
        st["lte_ring_bytes"] = d.get("ring_bytes")
        cells = d.get("cells") or []
        if cells and time.time() - d.get("diag_decode_ts", 0) < 900:
            st["lte"] = d.get("state", "DIAG_SIB_LIVE")
            st["lte_cells"] = cells[:20]
        else:
            st["lte_cells"] = []
    except Exception:
        st["lte"] = "UNAVAILABLE"
        st["lte_cells"] = []
    try:
        sim, side_cells = trusted_io.read_rf_state(SIDE)
        side_cells = _normalize_sidecar_cells(side_cells)
        if side_cells:
            db.execute(
                "INSERT INTO cells VALUES(?,?,?)",
                (time.time(), sim, json.dumps(side_cells)),
            )
            db.commit()
    except Exception:
        pass

def prune_db(
    db,
    now=None,
    *,
    batch_size=PRUNE_BATCH,
    max_batches=PRUNE_MAX_BATCHES,
    max_db_bytes=None,
    db_path=None,
):
    if now is None:
        now = time.time()
    try:
        existing = {
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        for table in TABLE_RETENTION_S:
            if table in existing:
                col = TABLE_TS_COL.get(table, "ts")
                db.execute(f"CREATE INDEX IF NOT EXISTS idx_{table}_{col} ON {table}({col})")
        specs = [
            (table, TABLE_TS_COL.get(table, "ts"), window_s)
            for table, window_s in TABLE_RETENTION_S.items()
        ]
        prune_sqlite_tables(
            db,
            specs,
            now=now,
            max_db_bytes=RF_DB_MAX_BYTES if max_db_bytes is None else max_db_bytes,
            db_path=db_path,
            batch_size=batch_size,
            max_batches=max_batches,
            min_valid_epoch=MIN_SYNCED_EPOCH_S,
            skip_missing_tables=True,
            always_checkpoint=True,
        )
        return True
    except sqlite3.OperationalError as e:
        try:
            db.rollback()
        except sqlite3.Error:
            pass
        log("prune_db error:", e)
        return False

def main():
    db = db_init()
    oui = load_oui()
    st = {"ts": None, "sources": {}}
    policy = PowerThermalPolicy()
    decision = policy.evaluate()
    if decision.active_scan:
        threading.Thread(target=lambda: wpa("SCAN"), daemon=True).start()
    last_prune = 0.0
    last_active_scan_ts = None
    while True:
        t0 = time.time()
        decision = policy.evaluate()
        try:
            st = {
                "ts": time.strftime("%FT%T%z"),
                "power_tier": decision.tier,
                "scan_interval_s": decision.scan_interval_s,
                "active_scan": decision.active_scan,
            }
            _set_current_policy(decision, now=t0)
            try:
                wifi_poll(db, oui, st)
            finally:
                _clear_current_policy()
            usb_poll(db, st)
            lte_poll(db, st)
            if time.monotonic() - last_prune >= PRUNE_INTERVAL_S:
                prune_db(db, time.time())
                last_prune = time.monotonic()
            st["ble"] = "STANDBY_STACK_LOCKED"   # A7 adapter not root-enableable; enable-vault route in report
            st["gnss"] = "STANDBY_NO_CLIENT_PATH" # feed path: kiosk WebView geolocation (phase 5)
            tmp = OUT + ".tmp"
            with open(tmp, "w") as f:
                json.dump(st, f)
            os.replace(tmp, OUT)
            if decision.active_scan:
                min_iv = decision.active_scan_min_interval_s or 0
                if (
                    min_iv <= 0
                    or last_active_scan_ts is None
                    or t0 < last_active_scan_ts
                    or (t0 - last_active_scan_ts) >= min_iv
                ):
                    wpa("SCAN")
                    last_active_scan_ts = t0
        except Exception as e:
            try:
                db.rollback()
            except Exception:
                pass
            log("loop error:", e)
        finally:
            time.sleep(max(1, decision.scan_interval_s - (time.time() - t0)))

if __name__ == "__main__":
    main()
