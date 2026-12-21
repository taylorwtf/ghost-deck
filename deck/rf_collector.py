#!/usr/bin/env python3
# rf_collector.py - STAGE2 fusion collector (TB-X704V). Live sensors only; STANDBY when absent.
# Sources: wpa_supplicant ctrl (Wi-Fi BSS), lte_watch state (DIAG/LTE), /sys polls (USB RTL-SDR,
# microSD), rf_state.json sidecar if a future Android feeder appears (GNSS/BLE/cells).
import ctypes, glob, json, math, os, re, socket, sqlite3, subprocess, sys, threading, time

_DECK_DIR = os.path.dirname(os.path.abspath(__file__))
if _DECK_DIR not in sys.path:
    sys.path.insert(0, _DECK_DIR)
import trusted_io
from rf_keys import normalize_bssid, normalize_contact_key
try:
    from lab.runtime import MIN_SYNCED_EPOCH_S, prune_sqlite_tables
except ImportError:  # pragma: no cover - package import path
    from deck.lab.runtime import MIN_SYNCED_EPOCH_S, prune_sqlite_tables

SOCK = "/data/misc/wifi/sockets/wlan0"
DB = "/root/deck/rf.db"
LTE_STATE = "/data/adb/edge-core/lte_state.json"
SIDE = "/data/adb/edge-core/rf_state.json"

def ensure_socks_mount():
    # self-healing bind of supplicant sockets into chroot (ctypes mount, no binary needed)
    try:
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        src = b"/data/vendor/wifi/wpa/sockets"
        dst = b"/data/local/linux/data/misc/wifi/sockets"
        os.makedirs("/data/local/linux/data/misc/wifi/sockets", exist_ok=True)
        libc.mount(src, dst, None, 4096, None)  # EBUSY/EEXIST fine
    except Exception:
        pass
OUT = "/data/adb/edge-core/deck_state.json"
OUI = "/root/deck/oui.txt"
SCAN_S, POLL_S = 15, 5
PRUNE_INTERVAL_S = 3600
RETENTION_S = 7 * 86400
PRUNE_BATCH = 10000
PRUNE_MAX_BATCHES = 10
MIGRATE_HIST_BATCH = 5000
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


_NON_CANON_WIFI_KEY_PRED = (
    "key IS NOT NULL "
    "AND SUBSTR(TRIM(key), 1, 2) = 'w:' "
    "AND key != ('w:' || LOWER(TRIM(SUBSTR(TRIM(key), 3))))"
)
_CANON_WIFI_KEY_EXPR = "'w:' || LOWER(TRIM(SUBSTR(TRIM(key), 3)))"


def _migrate_lowercase_wifi_keys(conn, hist_batch_size=MIGRATE_HIST_BATCH, hist_max_batches=None):
    """Idempotently fold legacy uppercase/mixed-case Wi-Fi keys to canonical lowercase."""
    need_wifi = conn.execute(
        "SELECT 1 FROM wifi WHERE bssid IS NOT NULL AND bssid != LOWER(TRIM(bssid)) LIMIT 1"
    ).fetchone() is not None
    need_watch = conn.execute(
        f"SELECT 1 FROM watch WHERE {_NON_CANON_WIFI_KEY_PRED} LIMIT 1"
    ).fetchone() is not None
    need_notes = conn.execute(
        f"SELECT 1 FROM notes WHERE {_NON_CANON_WIFI_KEY_PRED} LIMIT 1"
    ).fetchone() is not None
    need_hist = conn.execute(
        f"SELECT 1 FROM rssi_hist WHERE {_NON_CANON_WIFI_KEY_PRED} LIMIT 1"
    ).fetchone() is not None

    if not (need_wifi or need_watch or need_notes or need_hist):
        return

    if need_wifi or need_watch or need_notes:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if need_wifi:
                groups = {}
                affected = set()
                for row in conn.execute(
                    "SELECT rowid, bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last FROM wifi"
                ).fetchall():
                    bssid = row[1]
                    if bssid is None:
                        continue
                    b_norm = normalize_bssid(bssid)
                    groups.setdefault(b_norm, []).append(row)
                    if bssid != b_norm:
                        affected.add(b_norm)
                for b_norm in affected:
                    rows = groups[b_norm]
                    firsts = [r[8] for r in rows if r[8] is not None]
                    min_first = min(firsts) if firsts else None
                    latest = max(
                        rows,
                        key=lambda r: (r[9] is not None, r[9] if r[9] is not None else float("-inf"), r[0]),
                    )
                    conn.executemany("DELETE FROM wifi WHERE rowid=?", [(r[0],) for r in rows])
                    conn.execute(
                        "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (b_norm, latest[2], latest[3], latest[4], latest[5], latest[6], latest[7], min_first, latest[9]),
                    )

            if need_watch:
                groups = {}
                affected = set()
                for row in conn.execute("SELECT rowid, key, ts FROM watch").fetchall():
                    key = row[1]
                    if key is None:
                        continue
                    k_norm = normalize_contact_key(key)
                    if not (isinstance(k_norm, str) and k_norm.startswith("w:")):
                        continue
                    groups.setdefault(k_norm, []).append(row)
                    if key != k_norm:
                        affected.add(k_norm)
                for k_norm in affected:
                    rows = groups[k_norm]
                    winner = max(
                        rows,
                        key=lambda r: (r[2] is not None, r[2] if r[2] is not None else float("-inf"), r[0]),
                    )
                    conn.executemany("DELETE FROM watch WHERE rowid=?", [(r[0],) for r in rows])
                    conn.execute("INSERT INTO watch (key, ts) VALUES (?, ?)", (k_norm, winner[2]))

            if need_notes:
                groups = {}
                affected = set()
                for row in conn.execute("SELECT rowid, key, txt FROM notes").fetchall():
                    key = row[1]
                    if key is None:
                        continue
                    k_norm = normalize_contact_key(key)
                    if not (isinstance(k_norm, str) and k_norm.startswith("w:")):
                        continue
                    groups.setdefault(k_norm, []).append(row)
                    if key != k_norm:
                        affected.add(k_norm)
                for k_norm in affected:
                    rows = groups[k_norm]
                    winner = max(rows, key=lambda r: r[0])
                    conn.executemany("DELETE FROM notes WHERE rowid=?", [(r[0],) for r in rows])
                    conn.execute("INSERT INTO notes (key, txt) VALUES (?, ?)", (k_norm, winner[2]))

            conn.commit()
        except Exception:
            conn.rollback()
            raise

    if need_hist:
        batch_size = max(1, int(hist_batch_size))
        batches = 0
        while hist_max_batches is None or batches < hist_max_batches:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    f"UPDATE rssi_hist SET key = {_CANON_WIFI_KEY_EXPR} "
                    "WHERE rowid IN ("
                    f"SELECT rowid FROM rssi_hist WHERE {_NON_CANON_WIFI_KEY_PRED} LIMIT ?"
                    ")",
                    (batch_size,),
                )
                updated = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            batches += 1
            if updated < batch_size:
                break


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
    _migrate_lowercase_wifi_keys(c)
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
    s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    # client socket must live where uid 1010 (supplicant) can write replies
    tmp = "/data/misc/wifi/sockets/wpc_%d" % os.getpid()
    try:
        try: os.unlink(tmp)
        except OSError: pass
        s.bind(tmp)
        os.chmod(tmp, 0o666)
        s.connect(SOCK)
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
    bssid_clean = normalize_bssid(bssid)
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
    key = normalize_contact_key(key)
    last = HIST_T.get(key, 0)
    if now - last >= 60:
        HIST_T[key] = now
        db.execute("INSERT INTO rssi_hist VALUES(?,?,?)", (key, now, v))

WIFISCAN_PATHS = (
    "/data/adb/edge-core/wifiscan/wifi_scan.json",
    "/data/adb/edge-core/wifi_scan.json",
)
WIFISCAN_LAST = {}

def wifiscan_poll(db, oui, st):
    # Native helper writes scan rows to its private dir; boot hook binds it at
    # /data/adb/edge-core/wifiscan/. Rows: [ssid, bssid, level, channel, frequency, capabilities]
    for path in WIFISCAN_PATHS:
        try:
            with open(path) as fh:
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
        if ts < now - 120:
            continue
        cached = WIFISCAN_LAST.get(path)
        if cached is not None and ts <= cached[0]:
            st["wifi"] = "LIVE"
            st["wifi_networks"] = cached[1]
            st["wifi_src"] = "wifiscan"
            return True
        sample_ts = min(ts, now)
        n = 0
        for r in rows:
            try:
                if not isinstance(r, (list, tuple)) or len(r) < 5:
                    continue
                ssid_raw, bssid_raw, lvl_raw, chan_raw, mhz_raw = r[0], r[1], r[2], r[3], r[4]
                caps_raw = r[5] if len(r) > 5 else "?"
                if not isinstance(bssid_raw, str):
                    continue
                bssid = normalize_bssid(bssid_raw)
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
            WIFISCAN_LAST[path] = (ts, n)
            st["wifi"] = "LIVE"
            st["wifi_networks"] = n
            st["wifi_src"] = "wifiscan"
            return True
    return False

def wifi_poll(db, oui, st):
    global _LAST_DUMPSYS_DISCONNECTED
    if wifiscan_poll(db, oui, st):
        return
    r = wpa("SCAN_RESULTS")
    if r.startswith("ERR") or "FAIL" in r or not r.strip():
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
            bssid = normalize_bssid(bssid)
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
        bssid = normalize_bssid(p[0])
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
    ensure_socks_mount()
    threading.Thread(target=lambda: wpa("SCAN"), daemon=True).start()
    last_prune = 0.0
    while True:
        t0 = time.time()
        try:
            if not os.path.exists(SOCK):
                ensure_socks_mount()
            st = {"ts": time.strftime("%FT%T%z")}
            wifi_poll(db, oui, st)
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
            wpa("SCAN")
        except Exception as e:
            try:
                db.rollback()
            except Exception:
                pass
            log("loop error:", e)
        finally:
            time.sleep(max(1, SCAN_S - (time.time() - t0)))

if __name__ == "__main__":
    main()
