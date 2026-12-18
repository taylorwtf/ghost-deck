#!/usr/bin/env python3
# rf_collector.py - STAGE2 fusion collector (TB-X704V). Live sensors only; STANDBY when absent.
# Sources: wpa_supplicant ctrl (Wi-Fi BSS), lte_watch state (DIAG/LTE), /sys polls (USB RTL-SDR,
# microSD), rf_state.json sidecar if a future Android feeder appears (GNSS/BLE/cells).
import ctypes, glob, json, os, socket, sqlite3, subprocess, sys, threading, time

SOCK = "/data/misc/wifi/sockets/wlan0"
DB = "/root/deck/rf.db"
LTE_STATE = "/data/adb/edge-core/lte_state.json"
SIDE = "/data/local/tmp/rf_state.json"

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

def log(*a): print("[collector]", *a, flush=True)

_KEYED_TABLES = (
    ("watch", "ts", "REAL"),
    ("notes", "txt", "TEXT"),
)

def _has_key_pk(c, table):
    cols = c.execute(f"PRAGMA table_info({table})").fetchall()
    return cols, any(row[1] == "key" and row[5] > 0 for row in cols)

def ensure_watch_notes_pk(c):
    for table, val_col, val_type in _KEYED_TABLES:
        cols, has_pk = _has_key_pk(c, table)
        if cols and has_pk:
            continue
        c.execute("BEGIN IMMEDIATE")
        try:
            cols, has_pk = _has_key_pk(c, table)
            if not cols:
                c.execute(f"CREATE TABLE IF NOT EXISTS {table}(key TEXT,{val_col} {val_type},PRIMARY KEY(key))")
            elif not has_pk:
                tmp = f"__{table}_new"
                c.execute(f"DROP TABLE IF EXISTS {tmp}")
                c.execute(f"CREATE TABLE {tmp}(key TEXT,{val_col} {val_type},PRIMARY KEY(key))")
                c.execute(
                    f"INSERT INTO {tmp}(key,{val_col}) "
                    f"SELECT t.key, t.{val_col} FROM {table} AS t "
                    f"JOIN (SELECT MAX(rowid) AS max_rowid FROM {table} WHERE key IS NOT NULL GROUP BY key) AS latest "
                    f"ON t.rowid = latest.max_rowid"
                )
                c.execute(f"DROP TABLE {table}")
                c.execute(f"ALTER TABLE {tmp} RENAME TO {table}")
            c.commit()
        except Exception:
            if c.in_transaction:
                c.rollback()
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
    """)
    ensure_watch_notes_pk(c)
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
            n += 1
        if int(st.get("cycles", 0)) % 600 == 0:
            db.execute("DELETE FROM rssi_hist WHERE ts<?", (time.time() - 7 * 86400,))
        db.commit()
        st["wifi"] = "LIVE"
        st["wifi_networks"] = n
        st["wifi_src"] = "dumpsys"
        return
    lines = r.splitlines()[1:]
    now = time.time()
    n = 0
    for ln in lines:
        p = ln.split("\t")
        if len(p) < 5:
            continue
        bssid, freq, q, lvl, ss_enc = p[0], p[1], p[2], p[3], p[4]
        try:
            mhz = int(freq)
        except ValueError:
            continue
        enc = ss_enc.split()[0] if ss_enc else "?"
        ssid = ss_enc[len(enc):].strip() or "<hidden>"
        if mhz < 2500:
            chan = 14 if mhz == 2484 else (mhz - 2407) // 5
        else:
            chan = (mhz - 5000) // 5
        b6 = bssid.replace(":", "")[:6].upper()
        vend = oui.get(b6, "")
        row = db.execute("SELECT first FROM wifi WHERE bssid=?", (bssid,)).fetchone()
        if row:
            db.execute("UPDATE wifi SET ssid=?,chan=?,mhz=?,rssi=?,cipher=?,vendor=?,last=? WHERE bssid=?",
                       (ssid, chan, mhz, int(lvl), enc, vend, now, bssid))
            hist_add(db, "w:" + bssid, int(lvl), now)
        else:
            db.execute("INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                       (bssid, ssid, chan, mhz, int(lvl), enc, vend, now, now))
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

def main():
    db = db_init()
    oui = load_oui()
    st = {"ts": None, "sources": {}}
    ensure_socks_mount()
    threading.Thread(target=lambda: wpa("SCAN"), daemon=True).start()
    while True:
        t0 = time.time()
        if not os.path.exists(SOCK):
            ensure_socks_mount()
        st = {"ts": time.strftime("%FT%T%z")}
        wifi_poll(db, oui, st)
        usb_poll(db, st)
        lte_poll(db, st)
        st["ble"] = "STANDBY_STACK_LOCKED"   # A7 adapter not root-enableable; enable-vault route in report
        st["gnss"] = "STANDBY_NO_CLIENT_PATH" # feed path: kiosk WebView geolocation (phase 5)
        tmp = OUT + ".tmp"
        with open(tmp, "w") as f:
            json.dump(st, f)
        os.replace(tmp, OUT)
        wpa("SCAN")
        time.sleep(max(1, SCAN_S - (time.time() - t0)))

if __name__ == "__main__":
    main()
