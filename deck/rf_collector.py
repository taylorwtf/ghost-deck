#!/usr/bin/env python3
# rf_collector.py - STAGE2 fusion collector (TB-X704V). Live sensors only; STANDBY when absent.
# Sources: wpa_supplicant ctrl (Wi-Fi BSS), lte_watch state (DIAG/LTE), /sys polls (USB RTL-SDR,
# microSD), rf_state.json sidecar if a future Android feeder appears (GNSS/BLE/cells).
import ctypes, glob, json, os, re, socket, sqlite3, stat, subprocess, sys, threading, time

SOCK = "/data/misc/wifi/sockets/wlan0"
DB = "/root/deck/rf.db"
LTE_STATE = "/data/adb/edge-core/lte_state.json"
SIDE = "/data/local/tmp/rf_state.json"
BLE_SIDE = os.environ.get("BLE_SIDECAR", "/data/adb/edge-core/ble_state.json")
BLE_TTL_S = int(os.environ.get("BLE_TTL_S", "60"))
BLE_TRUST_UID = int(os.environ.get("BLE_TRUST_UID", "0"))
_HEX6_RE = re.compile(r"^[0-9A-Fa-f]{6}$")

BLE_COMPANY_VENDORS = {
    "0006": "Microsoft Corporation",
    "000F": "Broadcom",
    "001D": "Qualcomm Inc.",
    "004C": "Apple, Inc.",
    "004F": "Sony Corporation",
    "0059": "Nordic Semiconductor ASA",
    "0075": "Samsung Electronics Co., Ltd.",
    "0087": "Garmin International",
    "00E0": "Google, Inc.",
    "0171": "Amazon Technologies Inc.",
    "038F": "Xiaomi Communications Co., Ltd.",
    "067C": "Tile, Inc.",
}

def ensure_socks_mount():
    # self-healing bind of supplicant sockets into chroot (ctypes mount, no binary needed)
    try:
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        src = b"/data/misc/wifi/sockets"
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
    CREATE TABLE IF NOT EXISTS ble(addr TEXT PRIMARY KEY,name TEXT,rssi INTEGER,
      vendor TEXT,company_id TEXT,mfr_data TEXT,service_uuids TEXT,
      tracker_hint TEXT,first REAL,last REAL,seen_count INTEGER DEFAULT 1);
    CREATE INDEX IF NOT EXISTS idx_rssi_hist_ts ON rssi_hist(ts);
    CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
    CREATE INDEX IF NOT EXISTS idx_cells_ts ON cells(ts);
    """)
    c.commit()
    return c

def load_oui(path=None):
    m = {}
    target = OUI if path is None else path
    try:
        with open(target, "r", encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                ln = raw.strip()
                if not ln or ln.startswith("#"):
                    continue
                parts = ln.split(None, 1)
                if len(parts) < 2:
                    continue
                prefix = parts[0].replace("-", "").replace(":", "").upper()
                if not _HEX6_RE.match(prefix):
                    continue
                rest = parts[1].strip()
                low = rest.lower()
                if low.startswith("(hex)"):
                    rest = rest[5:].strip()
                elif low.startswith("(base 16)"):
                    rest = rest[9:].strip()
                if rest:
                    m[prefix] = rest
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
                d = s.recv(4096)
            except socket.timeout:
                break
            if not d: break
            out.append(d.decode("utf-8", "replace"))
            if len(d) < 4096: break
        return "\n".join(out)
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
                db.execute("UPDATE wifi SET ssid=?,chan=?,mhz=?,rssi=?,vendor=COALESCE(NULLIF(?, ''), vendor),last=? WHERE bssid=?",
                           (ssid, chan, mhz, lvl, vend, now, bssid))
                hist_add(db, "w:" + bssid, lvl, now)
            else:
                db.execute("INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                           (bssid, ssid, chan, mhz, lvl, "?", vend, now, now))
                db.execute("INSERT INTO events VALUES(?,?,?,?)",
                           (now, "wifi", "new_bss", bssid + " " + ssid))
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
            db.execute("UPDATE wifi SET ssid=?,chan=?,mhz=?,rssi=?,cipher=?,vendor=COALESCE(NULLIF(?, ''), vendor),last=? WHERE bssid=?",
                       (ssid, chan, mhz, rssi, enc, vend, now, bssid))
            hist_add(db, "w:" + bssid, rssi, now)
        else:
            db.execute("INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                       (bssid, ssid, chan, mhz, rssi, enc, vend, now, now))
            db.execute("INSERT INTO events VALUES(?,?,?,?)", (now, "wifi", "new_bss", bssid + " " + ssid))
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
        s = json.load(open(SIDE))
        db.execute("INSERT INTO cells VALUES(?,?,?)", (time.time(), s.get("sim", "?"), json.dumps(s)))
        db.commit()
    except Exception:
        pass

def verify_trusted_sidecar(path, expected_uid=None):
    uid = BLE_TRUST_UID if expected_uid is None else expected_uid
    if not path:
        return False, "empty_path"
    parent = os.path.dirname(os.path.abspath(path))
    try:
        pst = os.lstat(parent)
    except OSError as e:
        return False, "parent_stat_failed:" + str(e)
    if stat.S_ISLNK(pst.st_mode) or not stat.S_ISDIR(pst.st_mode):
        return False, "parent_not_real_dir"
    if pst.st_uid != uid:
        return False, f"parent_uid_{pst.st_uid}_expected_{uid}"
    if (pst.st_mode & 0o022) != 0:
        return False, f"parent_unsafe_mode_{oct(pst.st_mode & 0o777)}"
    try:
        fst = os.lstat(path)
    except OSError as e:
        return False, "file_stat_failed:" + str(e)
    if stat.S_ISLNK(fst.st_mode) or not stat.S_ISREG(fst.st_mode):
        return False, "file_not_regular"
    if fst.st_uid != uid:
        return False, f"file_uid_{fst.st_uid}_expected_{uid}"
    if (fst.st_mode & 0o022) != 0:
        return False, f"file_unsafe_mode_{oct(fst.st_mode & 0o777)}"
    return True, None


def classify_ble_tracker_hint(company_ids, mfr_data, service_uuids, name=""):
    cids = {str(c).upper().zfill(4) for c in (company_ids or [])}
    mfr = {str(k).upper().zfill(4): str(v).lower() for k, v in (mfr_data or {}).items()}
    uuids = [str(u).lower() for u in (service_uuids or [])]
    lname = (name or "").lower()

    apple_payload = mfr.get("004C", "")
    if "004C" in cids or "004C" in mfr:
        if apple_payload.startswith(("1219", "0719")) or (apple_payload.startswith("12") and len(apple_payload) >= 20):
            return "AirTag/FindMy"
    if any("feed" in u or "feec" in u for u in uuids) or "067C" in cids or "067C" in mfr or "tile" in lname:
        return "Tile"
    if any("fd5a" in u for u in uuids) or ("0075" in cids and "smarttag" in lname) or "smarttag" in lname:
        return "SmartTag"
    if any("fcb2" in u or "fe2c" in u for u in uuids):
        return "FMDN"
    if any("fe33" in u or "fe65" in u for u in uuids) or "chipolo" in lname:
        return "Chipolo"
    return ""


def ble_poll(db, oui, st, sidecar=None, ttl_s=None, expected_uid=None):
    path = BLE_SIDE if sidecar is None else sidecar
    ttl = BLE_TTL_S if ttl_s is None else ttl_s
    ok, _reason = verify_trusted_sidecar(path, expected_uid=expected_uid)
    if not ok:
        st["ble"] = "STANDBY_STACK_LOCKED"
        st.pop("ble_devices", None)
        return
    try:
        with open(path, "r", encoding="utf-8") as fh:
            snap = json.load(fh)
    except Exception:
        st["ble"] = "STANDBY_STACK_LOCKED"
        st.pop("ble_devices", None)
        return
    if not isinstance(snap, dict):
        st["ble"] = "STANDBY_STACK_LOCKED"
        st.pop("ble_devices", None)
        return
    if snap.get("status") != "LIVE" or snap.get("adapter_enabled") is False:
        st["ble"] = "STANDBY_STACK_LOCKED"
        st.pop("ble_devices", None)
        return
    now = time.time()
    try:
        snap_ts = float(snap.get("ts", 0))
    except (TypeError, ValueError):
        snap_ts = 0.0
    if snap_ts <= 0 or (now - snap_ts) > ttl or (snap_ts - now) > 300:
        st["ble"] = "STANDBY_STACK_LOCKED"
        st.pop("ble_devices", None)
        return

    devices = snap.get("devices")
    if not isinstance(devices, list):
        st["ble"] = "STANDBY_STACK_LOCKED"
        st.pop("ble_devices", None)
        return

    n = 0
    for dev in devices:
        if not isinstance(dev, dict):
            continue
        addr = str(dev.get("addr") or "").strip().upper()
        if not addr:
            continue
        name = str(dev.get("name") or "").strip()
        try:
            rssi = int(dev["rssi"]) if dev.get("rssi") is not None else None
        except (TypeError, ValueError):
            rssi = None

        raw_cids = dev.get("company_ids") or []
        cid_hex_list = []
        for c in raw_cids:
            try:
                cid_hex_list.append(f"{int(c) & 0xFFFF:04X}")
            except (TypeError, ValueError):
                s_c = str(c).strip().upper().replace("0X", "")
                if s_c:
                    cid_hex_list.append(s_c.zfill(4))

        raw_mfr = dev.get("mfr_data") if isinstance(dev.get("mfr_data"), dict) else {}
        norm_mfr = {}
        for k, v in raw_mfr.items():
            k_hex = str(k).strip().upper().replace("0X", "").zfill(4)
            norm_mfr[k_hex] = str(v).strip().lower()
            if k_hex not in cid_hex_list:
                cid_hex_list.append(k_hex)

        raw_uuids = dev.get("service_uuids") if isinstance(dev.get("service_uuids"), list) else []
        uuids = [str(u).strip().lower() for u in raw_uuids if str(u).strip()]

        vendor = ""
        for ch in cid_hex_list:
            if ch in BLE_COMPANY_VENDORS:
                vendor = BLE_COMPANY_VENDORS[ch]
                break
        if not vendor:
            b6 = addr.replace(":", "").replace("-", "")[:6].upper()
            vendor = oui.get(b6, "")

        hint = classify_ble_tracker_hint(cid_hex_list, norm_mfr, uuids, name=name)
        company_str = ",".join(cid_hex_list)
        mfr_json = json.dumps(norm_mfr, sort_keys=True) if norm_mfr else "{}"
        uuids_str = ",".join(uuids)
        try:
            dev_ts = float(dev.get("ts") or snap_ts)
        except (TypeError, ValueError):
            dev_ts = snap_ts

        row = db.execute("SELECT first, seen_count FROM ble WHERE addr=?", (addr,)).fetchone()
        if row:
            db.execute(
                "UPDATE ble SET name=COALESCE(NULLIF(?, ''), name), rssi=?, "
                "vendor=COALESCE(NULLIF(?, ''), vendor), company_id=COALESCE(NULLIF(?, ''), company_id), "
                "mfr_data=CASE WHEN ? != '{}' THEN ? ELSE mfr_data END, "
                "service_uuids=COALESCE(NULLIF(?, ''), service_uuids), "
                "tracker_hint=COALESCE(NULLIF(?, ''), tracker_hint), "
                "last=?, seen_count=seen_count+1 WHERE addr=?",
                (name, rssi, vendor, company_str, mfr_json, mfr_json, uuids_str, hint, dev_ts, addr),
            )
        else:
            db.execute(
                "INSERT INTO ble(addr,name,rssi,vendor,company_id,mfr_data,service_uuids,tracker_hint,first,last,seen_count) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,1)",
                (addr, name, rssi, vendor, company_str, mfr_json, uuids_str, hint, dev_ts, dev_ts),
            )
            label = name or hint or vendor or "unknown"
            db.execute("INSERT INTO events VALUES(?,?,?,?)", (now, "ble", "new_ble", f"{addr} {label}"))
        if rssi is not None:
            hist_add(db, "b:" + addr, rssi, now)
        n += 1

    db.commit()
    st["ble"] = "LIVE"
    st["ble_devices"] = n
    st["ble_ts"] = snap_ts
    st["ble_src"] = str(snap.get("source") or "android_ble_bridge")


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
        if not os.path.exists(SOCK):
            ensure_socks_mount()
        st = {"ts": time.strftime("%FT%T%z")}
        wifi_poll(db, oui, st)
        usb_poll(db, st)
        lte_poll(db, st)
        ble_poll(db, oui, st)
        if time.monotonic() - last_prune >= PRUNE_INTERVAL_S:
            prune_db(db, time.time())
            last_prune = time.monotonic()
        st["gnss"] = "STANDBY_NO_CLIENT_PATH" # feed path: kiosk WebView geolocation (phase 5)
        tmp = OUT + ".tmp"
        with open(tmp, "w") as f:
            json.dump(st, f)
        os.replace(tmp, OUT)
        wpa("SCAN")
        time.sleep(max(1, SCAN_S - (time.time() - t0)))

if __name__ == "__main__":
    main()
