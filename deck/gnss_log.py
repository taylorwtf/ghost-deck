#!/usr/bin/env python3
# gnss_log.py — GHOST continuous GNSS logger (TB-X704V; runs INSIDE the chroot)
#
# Source verdict (verified empirically 2026-12-11 on this hardware/build):
#   * The only framework path is `dumpsys location` -> "Last Known Locations".
#     The GPS HAL chain is gps.default.so -> libloc_pla.so -> libloc_stub.so
#     (a 6 KB stub with no hardware backend). No /dev/gss, no ttyHS/NMEA node,
#     no qmux_gps socket (dir empty), lowi-server = Wi-Fi positioning only.
#   * The engine has delivered ZERO fixes in 23+ h of uptime: Last Known
#     Locations is empty, no GPS/NMEA lines in logcat, location_mode=3 with
#     network,gps providers enabled. XTRA files exist (aiding downloads work),
#     so the stack is alive but no fix has ever landed (indoor + stub HAL).
#   => This logger mirrors the dumpsys last-known feed at 10 s and honestly
#      records fix=0 NO_FIX rows until a fix ever appears. Real fixes are also
#      inserted into rf.db gnss(ts,lat,lon,alt,sats,cn0), which feeds deck_server
#      /api/export/gnss + /api/export/geojson (fixes only; no synthetic rows).
#      sats/cn0 are NOT exposed by dumpsys on this build => NULL, not invented.
#
# Output: /data/local/gnss.jsonl (chroot view; host path
#   /data/local/linux/data/local/gnss.jsonl; symlinked at /data/local/gnss.jsonl
#   for adb pull without chroot). Cadence 10 s. Single instance: /tmp lockfile.
import fcntl, json, os, re, sqlite3, subprocess, sys, time

CADENCE_S = 10
NOFIX_BACKOFF_S = (10, 30, 60, 300)
NOFIX_HEARTBEAT_MIN_S = 60
MAX_LOG_BYTES = 512 * 1024
OUT = "/data/local/gnss.jsonl"
LAST_STATUS = "/data/local/gnss_last.json"
LOCK = "/tmp/gnss_log.lock"
RFDB = "/root/deck/rf.db"
HEARTBEAT_S = 600

def dumpsys_location():
    for cmd in (["/system/bin/dumpsys", "location"],
                ["/system/bin/sh", "-c", "PATH=/system/bin:$PATH dumpsys location"]):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
            if r.returncode == 0 and r.stdout:
                return r.stdout
        except Exception:
            continue
    return ""

def num(pat, s):
    m = re.search(pat, s)
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None

def parse_fixes(text):
    """Parse the 'Last Known Locations:' block (not Coarse Intervals).
    Defensive: separators may be ':' or '='; absent fields stay None."""
    fixes = []
    in_block = False
    for ln in text.splitlines():
        s = ln.strip()
        if s.startswith("Last Known Locations:"):
            in_block = True
            continue
        if s.startswith("Last Known Locations Coarse") or s.startswith("Geofences:"):
            in_block = False
            continue
        if not in_block:
            continue
        lat = num(r"lat(?:itude)?[:=]\s*(-?\d+(?:\.\d+)?)", s)
        if lat is None:
            continue
        pm = re.search(r"provider[:=]\s*([A-Za-z0-9_.\-]+)", s)
        tm = re.search(r"time[:=]\s*([0-9][0-9:\- ]*(?:GMT[+\-]\d{4})?)", s)
        fixes.append({
            "provider": pm.group(1) if pm else None,
            "reported_time": tm.group(1).strip() if tm else None,
            "lat": lat,
            "lon": num(r"lon(?:gitude)?[:=]\s*(-?\d+(?:\.\d+)?)", s),
            "alt_m": num(r"(?:alt|altitude)[:=]\s*(-?\d+(?:\.\d+)?)", s),
            "speed_mps": num(r"speed[:=]\s*(-?\d+(?:\.\d+)?)", s),
            "accuracy_m": num(r"accuracy[:=]\s*(-?\d+(?:\.\d+)?)", s),
        })
    return fixes

def db_insert_fix(ts, f):
    try:
        c = sqlite3.connect(RFDB, timeout=15)
        c.execute("CREATE TABLE IF NOT EXISTS gnss(ts REAL,lat REAL,lon REAL,alt REAL,"
                  "sats INTEGER,cn0 REAL)")
        c.execute("INSERT INTO gnss VALUES(?,?,?,?,?,?)",
                  (ts, f.get("lat"), f.get("lon"), f.get("alt_m"), None, None))
        c.commit()
        c.close()
        return True
    except Exception:
        return False

def backoff_interval(nofix_streak):
    if nofix_streak <= 0:
        return CADENCE_S
    idx = min(nofix_streak - 1, len(NOFIX_BACKOFF_S) - 1)
    return NOFIX_BACKOFF_S[idx]

def nofix_heartbeat_interval(backoff_s):
    return max(NOFIX_HEARTBEAT_MIN_S, backoff_s)

def maybe_rotate(fh, path=None, max_bytes=None):
    path = OUT if path is None else path
    max_bytes = MAX_LOG_BYTES if max_bytes is None else max_bytes
    try:
        st = os.stat(path)
    except FileNotFoundError:
        try:
            fh.close()
        except Exception:
            pass
        return open(path, "a")
    except OSError:
        return fh
    try:
        fst = os.fstat(fh.fileno())
        if fst.st_ino != st.st_ino or fst.st_dev != st.st_dev:
            try:
                fh.close()
            except Exception:
                pass
            fh = open(path, "a")
            st = os.stat(path)
    except OSError:
        pass
    if st.st_size >= max_bytes:
        fh.close()
        os.replace(path, path + ".1")
        fh = open(path, "a")
    return fh

def write_last_status(rec, path=None):
    path = LAST_STATUS if path is None else path
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(rec, f, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)

def emit(fh, rec):
    rec["ts"] = rec.get("ts", time.time())
    fh.write(json.dumps(rec, sort_keys=True) + "\n")
    fh.flush()

def make_state():
    return {
        "last_fix_key": None,
        "last_fix_emit": 0.0,
        "last_nofix_emit": 0.0,
        "last_state": None,
        "nofix_streak": 0,
        "n_fix": 0,
        "n_nofix": 0,
        "last_status_err_logged": False,
    }

def run_cycle(fh, state, now=None):
    t0 = time.time() if now is None else now
    fixes = parse_fixes(dumpsys_location())
    if fixes:
        state["nofix_streak"] = 0
        state["last_state"] = "fix"
        sleep_s = backoff_interval(0)
        # pick the freshest entry per provider; emit on change or >=60 s keepalive
        best = {}
        for f in fixes:
            p = f.get("provider") or "?"
            best[p] = f
        latest_status = None
        for p, f in best.items():
            key = (p, f.get("lat"), f.get("lon"), f.get("alt_m"),
                   f.get("speed_mps"), f.get("reported_time"))
            rec = {"type": "fix", "fix": 1, "src": "dumpsys_location", "ts": t0,
                   "provider": p, "reported_time": f.get("reported_time"),
                   "lat": f.get("lat"), "lon": f.get("lon"),
                   "alt_m": f.get("alt_m"), "speed_mps": f.get("speed_mps"),
                   "accuracy_m": f.get("accuracy_m"),
                   "sats": None, "cn0": None}
            latest_status = dict(rec, nofix_streak=0, backoff_s=sleep_s)
            if key != state["last_fix_key"] or t0 - state["last_fix_emit"] >= 60:
                fh = maybe_rotate(fh)
                emit(fh, rec)
                if db_insert_fix(t0, f):
                    state["n_fix"] += 1
                state["last_fix_key"] = key
                state["last_fix_emit"] = t0
    else:
        state["nofix_streak"] += 1
        state["n_nofix"] += 1
        sleep_s = backoff_interval(state["nofix_streak"])
        hb_s = nofix_heartbeat_interval(sleep_s)
        if state["last_state"] != "nofix" or t0 - state["last_nofix_emit"] >= hb_s:
            fh = maybe_rotate(fh)
            emit(fh, {"type": "nofix", "fix": 0, "src": "dumpsys_location", "ts": t0})
            state["last_nofix_emit"] = t0
        state["last_state"] = "nofix"
        latest_status = {
            "type": "nofix",
            "fix": 0,
            "src": "dumpsys_location",
            "ts": t0,
            "nofix_streak": state["nofix_streak"],
            "backoff_s": sleep_s,
        }

    if latest_status is not None:
        try:
            write_last_status(latest_status)
            state["last_status_err_logged"] = False
        except OSError as e:
            if not state["last_status_err_logged"]:
                print("[gnss_log] last status write error: %r" % e, flush=True)
                state["last_status_err_logged"] = True

    return fh, sleep_s

def main():
    lf = open(LOCK, "w")
    try:
        fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("[gnss_log] another instance holds %s — exiting" % LOCK, flush=True)
        sys.exit(0)
    lf.write(str(os.getpid()))
    lf.flush()

    print("[gnss_log] start pid=%d cadence=%ds backoff=%s max_bytes=%d out=%s"
          % (os.getpid(), CADENCE_S, NOFIX_BACKOFF_S, MAX_LOG_BYTES, OUT), flush=True)
    fh = open(OUT, "a")
    fh = maybe_rotate(fh)
    emit(fh, {"type": "init", "pid": os.getpid(), "cadence_s": CADENCE_S,
              "source": "dumpsys_location",
              "verdict": "GPS HAL chain ends in libloc_stub (no hardware backend); "
                         "engine delivered 0 fixes in 23+ h; no qmux_gps/NMEA path. "
                         "NO_FIX rows until a fix appears; fixes also go to rf.db gnss "
                         "table (feeds /api/export/gnss + geojson). sats/cn0 NULL "
                         "(not exposed by dumpsys on this build)."})

    state = make_state()
    cycles = 0
    last_hb = time.time()
    while True:
        t0 = time.time()
        sleep_s = backoff_interval(state["nofix_streak"])
        try:
            fh, sleep_s = run_cycle(fh, state, now=t0)
        except Exception as e:
            print("[gnss_log] cycle error: %r" % e, flush=True)

        cycles += 1
        if time.time() - last_hb >= HEARTBEAT_S:
            print("[gnss_log] heartbeat pid=%d cycles=%d fixes=%d nofix=%d backoff=%ds"
                  % (os.getpid(), cycles, state["n_fix"], state["n_nofix"], sleep_s), flush=True)
            last_hb = time.time()

        dt = time.time() - t0
        time.sleep(max(1.0, sleep_s - dt))

if __name__ == "__main__":
    main()
