#!/usr/bin/env python3
# rf_collector.py - STAGE2 fusion collector (TB-X704V). Live sensors only; STANDBY when absent.
# Sources: wpa_supplicant ctrl (Wi-Fi BSS), lte_watch state (DIAG/LTE), /sys polls (USB RTL-SDR,
# microSD), rf_state.json sidecar if a future Android feeder appears (GNSS/BLE/cells).
import ctypes, glob, hashlib, json, math, os, re, socket, sqlite3, stat, subprocess, sys, threading, time

_DECK_DIR = os.path.dirname(os.path.abspath(__file__))
if _DECK_DIR not in sys.path:
    sys.path.insert(0, _DECK_DIR)
import trusted_io

SOCK = "/data/misc/wifi/sockets/wlan0"
DB = "/root/deck/rf.db"
LTE_STATE = "/data/adb/edge-core/lte_state.json"
SIDE = "/data/adb/edge-core/rf_state.json"
BLE_FEED = "/data/adb/edge-core/ble_state.json"
GNSS_FRESH_S = 120
BLE_FRESH_S = 120
MAX_FEED_BYTES = 1024 * 1024
_SIDE_CACHE = {}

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
TABLE_RETENTION_S = {
    "rssi_hist": RETENTION_S,
    "events": 30 * 86400,
    "cells": RETENTION_S,
    "phy": RETENTION_S,
    "sib1": RETENTION_S,
    "mib": RETENTION_S,
    "paging": RETENTION_S,
}
LAZY_LTE_TABLES = ("phy", "sib1", "mib", "paging")

def log(*a): print("[collector]", *a, flush=True)

def db_init():
    c = sqlite3.connect(DB, timeout=15)
    c.execute("PRAGMA journal_mode=WAL")
    c.executescript("""
    CREATE TABLE IF NOT EXISTS wifi(bssid TEXT,ssid TEXT,chan INTEGER,mhz INTEGER,rssi INTEGER,
      cipher TEXT,vendor TEXT,first REAL,last REAL,PRIMARY KEY(bssid));
    CREATE TABLE IF NOT EXISTS events(ts REAL,src TEXT,kind TEXT,data TEXT);
    CREATE TABLE IF NOT EXISTS cells(ts REAL,sim TEXT,data TEXT);
    CREATE TABLE IF NOT EXISTS rssi_hist(key TEXT,ts REAL,v REAL);
    CREATE TABLE IF NOT EXISTS watch(key TEXT,ts REAL);
    CREATE TABLE IF NOT EXISTS notes(key TEXT,txt TEXT);
    CREATE TABLE IF NOT EXISTS gnss(ts REAL,lat REAL,lon REAL,alt REAL,sats INTEGER,cn0 REAL);
    CREATE TABLE IF NOT EXISTS ble(addr TEXT PRIMARY KEY,name TEXT,rssi INTEGER,first REAL,last REAL,src TEXT);
    CREATE INDEX IF NOT EXISTS idx_rssi_hist_ts ON rssi_hist(ts);
    CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
    CREATE INDEX IF NOT EXISTS idx_cells_ts ON cells(ts);
    """)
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

def dumpsys_bss():
    # fallback when wpa_ctrl is unreachable: parse the framework scan table
    try:
        out = subprocess.run(
            ["/system/bin/sh", "-c", "dumpsys wifi"],
            capture_output=True, timeout=15).stdout.decode("utf8", "replace")
    except Exception:
        return []
    rows = []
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
        rows.append((p[0], mhz, rssi, ssid))
    if not rows:
        m = re.search(r"mWifiInfo SSID:\s*([^,]+),\s*BSSID:\s*([0-9a-fA-F:]{17}),.*?RSSI:\s*(-?\d+).*?Frequency:\s*(\d+)MHz", out)
        if m:
            rows.append((m.group(2), int(m.group(4)), int(m.group(3)), m.group(1)))
    return rows

HIST_T = {}
def hist_add(db, key, v, now):
    last = HIST_T.get(key, 0)
    if now - last >= 60:
        HIST_T[key] = now
        db.execute("INSERT INTO rssi_hist VALUES(?,?,?)", (key, now, v))

def prune_rssi_hist(db, now, batch_size=PRUNE_BATCH, max_batches=PRUNE_MAX_BATCHES):
    if now < RETENTION_S:
        return 0
    cutoff = now - RETENTION_S
    total_deleted = 0
    for _ in range(max_batches):
        cur = db.execute(
            "DELETE FROM rssi_hist WHERE rowid IN ("
            "SELECT rowid FROM rssi_hist WHERE ts < ? LIMIT ?"
            ")",
            (cutoff, batch_size),
        )
        deleted = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
        db.commit()
        total_deleted += deleted
        if deleted < batch_size:
            break
    if total_deleted > 0:
        try:
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.OperationalError:
            pass
    return total_deleted

def wifi_poll(db, oui, st):
    r = wpa("SCAN_RESULTS")
    if r.startswith("ERR") or "FAIL" in r or not r.strip():
        rows = dumpsys_bss()
        if not rows:
            st["wifi"] = "STANDBY_CTRL_" + r[:20]
            return
        now = time.time()
        n = 0
        for bssid, mhz, lvl, ssid in rows:
            if mhz < 2500:
                chan = 14 if mhz == 2484 else (mhz - 2407) // 5
            else:
                chan = (mhz - 5000) // 5
            b6 = bssid.replace(":", "")[:6].upper()
            vend = oui.get(b6, "")
            row = db.execute("SELECT first FROM wifi WHERE bssid=?", (bssid,)).fetchone()
            if row:
                db.execute("UPDATE wifi SET ssid=?,chan=?,mhz=?,rssi=?,last=? WHERE bssid=?",
                           (ssid, chan, mhz, lvl, now, bssid))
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
        bssid = p[0].strip()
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

def usb_poll(db, st):
    found = []
    for d in glob.glob("/sys/bus/usb/devices/*/idVendor"):
        try:
            v = open(d).read().strip()
            pid = open(d.replace("idVendor", "idProduct")).read().strip()
            if v == "0bda" and pid in ("2832", "2838", "b838", "b832"):
                found.append(v + ":" + pid)
        except OSError:
            pass
    if found:
        st["rtl_sdr"] = "PRESENT_NO_KERNEL_DRIVER"  # no dvb/rtl .ko in stock kernel (audit-verified)
        for f in found:
            if not st.get("_sdr_" + f):
                st["_sdr_" + f] = True
                db.execute("INSERT INTO events VALUES(?,?,?,?)", (time.time(), "usb", "rtl_sdr_present", f))
                db.commit()
    else:
        st["rtl_sdr"] = "STANDBY_NOT_PRESENT"
    st["sdcard"] = "STANDBY" if not glob.glob("/sys/block/mmcblk1") else "MOUNTED"

def _to_float(val):
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None

def _to_int(val):
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None

def _read_regular_file(path, max_bytes=MAX_FEED_BYTES, reject_symlink=False):
    try:
        st_info = os.lstat(path) if reject_symlink else os.stat(path)
        if not stat.S_ISREG(st_info.st_mode):
            return None, None
        if st_info.st_size > max_bytes:
            return None, None
        with open(path, "rb") as f:
            raw = f.read(max_bytes + 1)
        if len(raw) > max_bytes:
            return None, None
        return raw, st_info
    except OSError:
        return None, None

def _extract_ble_records(obj, default_ts, default_src):
    out = []
    if isinstance(obj, list):
        for item in obj:
            out.extend(_extract_ble_records(item, default_ts, default_src))
        return out
    if not isinstance(obj, dict):
        return out
    env_ts = _to_float(obj.get("ts"))
    ts_fallback = env_ts if env_ts is not None else default_ts
    env_src = obj.get("src") if isinstance(obj.get("src"), str) and obj.get("src").strip() else default_src
    for key in ("devices", "ble"):
        if isinstance(obj.get(key), list):
            for item in obj[key]:
                out.extend(_extract_ble_records(item, ts_fallback, env_src))
            return out
    raw_addr = obj.get("addr") or obj.get("address") or obj.get("mac")
    if isinstance(raw_addr, str) and raw_addr.strip():
        addr = raw_addr.strip().upper()
        name = obj.get("name")
        if name is not None:
            name = str(name)
        rssi = _to_int(obj.get("rssi"))
        obs_ts = _to_float(obj.get("ts"))
        if obs_ts is None:
            obs_ts = _to_float(obj.get("last"))
        if obs_ts is None:
            obs_ts = ts_fallback
        src = obj.get("src") if isinstance(obj.get("src"), str) and obj.get("src").strip() else env_src
        out.append((addr, name, rssi, obs_ts, src))
    return out

def _parse_ble_bytes(raw, default_ts, default_src):
    text = raw.decode("utf-8", "replace").strip()
    if not text:
        return []
    try:
        return _extract_ble_records(json.loads(text), default_ts, default_src)
    except ValueError:
        pass
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        out.extend(_extract_ble_records(obj, default_ts, default_src))
    return out

def _ingest_ble_records(db, records, now, fresh_s):
    changed = 0
    cutoff = now - fresh_s
    for addr, name, rssi, obs_ts, src in records:
        if obs_ts is None or obs_ts < cutoff:
            continue
        row = db.execute("SELECT name, rssi, first, last, src FROM ble WHERE addr=?", (addr,)).fetchone()
        if row:
            old_name, old_rssi, old_first, old_last, old_src = row
            new_name = name if name is not None else old_name
            new_rssi = rssi if rssi is not None else old_rssi
            new_first = min(old_first, obs_ts) if old_first is not None else obs_ts
            new_last = max(old_last, obs_ts) if old_last is not None else obs_ts
            new_src = src if src is not None else old_src
            if (new_name, new_rssi, new_first, new_last, new_src) != (old_name, old_rssi, old_first, old_last, old_src):
                db.execute(
                    "UPDATE ble SET name=?, rssi=?, first=?, last=?, src=? WHERE addr=?",
                    (new_name, new_rssi, new_first, new_last, new_src, addr),
                )
                changed += 1
        else:
            db.execute(
                "INSERT INTO ble(addr, name, rssi, first, last, src) VALUES(?,?,?,?,?,?)",
                (addr, name, rssi, obs_ts, obs_ts, src),
            )
            changed += 1
    return changed

def _ingest_gnss_payload(db, payload, default_ts):
    items = payload if isinstance(payload, list) else ([payload] if isinstance(payload, dict) else [])
    inserted = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        lat = _to_float(item.get("lat") if "lat" in item else item.get("latitude"))
        lon = _to_float(item.get("lon") if "lon" in item else item.get("longitude"))
        if lat is None or lon is None:
            continue
        ts = _to_float(item.get("ts"))
        if ts is None:
            ts = default_ts
        alt = _to_float(item.get("alt") if "alt" in item else item.get("alt_m"))
        sats = _to_int(item.get("sats"))
        cn0 = _to_float(item.get("cn0"))
        db.execute(
            "INSERT INTO gnss(ts, lat, lon, alt, sats, cn0) VALUES(?,?,?,?,?,?)",
            (ts, lat, lon, alt, sats, cn0),
        )
        inserted += 1
    return inserted

def gnss_poll(db, st, now=None, fresh_s=None):
    now = time.time() if now is None else float(now)
    fresh_s = GNSS_FRESH_S if fresh_s is None else float(fresh_s)
    try:
        row = db.execute(
            "SELECT ts, lat, lon, alt, sats, cn0 FROM gnss "
            "WHERE ts IS NOT NULL AND lat IS NOT NULL AND lon IS NOT NULL "
            "ORDER BY ts DESC LIMIT 1"
        ).fetchone()
    except Exception:
        row = None
    if not row:
        st["gnss"] = "STANDBY_NO_FIX"
        st["gnss_fix"] = None
        return
    ts, lat, lon, alt, sats, cn0 = row
    age_s = max(0.0, now - float(ts))
    if age_s > fresh_s:
        st["gnss"] = "STANDBY_STALE_FIX"
        st["gnss_fix"] = None
        return
    st["gnss"] = "LIVE"
    st["gnss_fix"] = {
        "ts": ts,
        "lat": lat,
        "lon": lon,
        "alt": alt,
        "sats": sats,
        "cn0": cn0,
        "age_s": round(age_s, 2),
    }

def ble_poll(db, st, now=None, fresh_s=None):
    now = time.time() if now is None else float(now)
    fresh_s = BLE_FRESH_S if fresh_s is None else float(fresh_s)
    changed = 0
    raw, st_info = _read_regular_file(BLE_FEED, reject_symlink=True)
    if raw is not None and st_info is not None:
        recs = _parse_ble_bytes(raw, st_info.st_mtime, "ble_poll")
        if recs:
            changed += _ingest_ble_records(db, recs, now, fresh_s)
    try:
        s = trusted_io.read_trusted_json(SIDE)
        side_mtime = os.lstat(SIDE).st_mtime
    except Exception:
        s = None
        side_mtime = now
    if isinstance(s, dict) and s.get("ble") is not None:
        side_ts = _to_float(s.get("ts"))
        recs = _extract_ble_records(s.get("ble"), side_ts if side_ts is not None else side_mtime, "sidecar")
        if recs:
            changed += _ingest_ble_records(db, recs, now, fresh_s)
    if changed:
        db.commit()
    try:
        cnt = db.execute("SELECT COUNT(*) FROM ble WHERE last >= ?", (now - fresh_s,)).fetchone()[0]
    except Exception:
        cnt = 0
    if cnt > 0:
        st["ble"] = "LIVE"
        st["ble_devices"] = int(cnt)
    else:
        st["ble"] = "STANDBY_STACK_LOCKED"
        st["ble_devices"] = 0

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
        s = trusted_io.read_trusted_json(SIDE)
    except Exception:
        _SIDE_CACHE.pop(SIDE, None)
        return
    if not isinstance(s, dict):
        return
    try:
        st_info = os.lstat(SIDE)
        mtime_ns = st_info.st_mtime_ns
        file_mtime = st_info.st_mtime
    except OSError:
        mtime_ns = None
        file_mtime = time.time()
    digest = hashlib.sha256(
        json.dumps(s, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    prev = _SIDE_CACHE.get(SIDE)
    if prev is not None and prev[1] == digest:
        if prev[0] != mtime_ns:
            _SIDE_CACHE[SIDE] = (mtime_ns, digest)
        return
    _SIDE_CACHE[SIDE] = (mtime_ns, digest)
    now = time.time()
    side_ts = _to_float(s.get("ts"))
    default_ts = side_ts if side_ts is not None else file_mtime
    wrote = 0
    sim = s.get("sim")
    if isinstance(sim, str) and sim in trusted_io.ALLOWED_SIM_STATES:
        try:
            side_cells = _normalize_sidecar_cells(trusted_io.validate_cells(s.get("cells")))
        except ValueError:
            side_cells = []
        if side_cells:
            db.execute(
                "INSERT INTO cells VALUES(?,?,?)",
                (now, sim, json.dumps(side_cells)),
            )
            wrote += 1
    if s.get("gnss") is not None:
        wrote += _ingest_gnss_payload(db, s.get("gnss"), default_ts)
    if s.get("ble") is not None:
        recs = _extract_ble_records(s.get("ble"), default_ts, "sidecar")
        if recs:
            wrote += _ingest_ble_records(db, recs, now, BLE_FRESH_S)
    if wrote:
        db.commit()

def prune_db(db, now=None):
    if now is None:
        now = time.time()
    try:
        existing = {
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        for table in LAZY_LTE_TABLES:
            if table in existing:
                db.execute(f"CREATE INDEX IF NOT EXISTS idx_{table}_ts ON {table}(ts)")
        for table, window_s in TABLE_RETENTION_S.items():
            if table in existing and now >= window_s:
                db.execute(f"DELETE FROM {table} WHERE ts < ?", (now - window_s,))
        db.commit()
        db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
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
            ble_poll(db, st, now=t0)
            gnss_poll(db, st, now=t0)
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
