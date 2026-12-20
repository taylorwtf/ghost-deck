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
#   for adb pull without chroot). Cadence 10 s. Single instance: /root/deck lockfile.
import errno, fcntl, json, os, re, sqlite3, subprocess, sys, time

CADENCE_S = 10
OUT = "/data/local/gnss.jsonl"
MAX_LOG_BYTES = 10 * 1024 * 1024
LOG_BACKUPS = 1
LOCK = "/root/deck/gnss_log.lock"
RFDB = "/root/deck/rf.db"
HEARTBEAT_S = 600

for _p in (os.path.dirname(os.path.abspath(__file__)), "/root/deck"):
    if _p and _p not in sys.path:
        sys.path.insert(0, _p)
from state_io import RotatingJsonlWriter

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

def _open_rfdb():
    c = sqlite3.connect(RFDB, timeout=15, isolation_level=None)
    try:
        c.execute("PRAGMA busy_timeout=15000")
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
    except Exception:
        c.close()
        raise
    return c

def ensure_gnss_table():
    c = None
    try:
        c = _open_rfdb()
        c.execute("BEGIN IMMEDIATE")
        c.execute("CREATE TABLE IF NOT EXISTS gnss(ts REAL,lat REAL,lon REAL,alt REAL,"
                  "sats INTEGER,cn0 REAL)")
        c.execute("COMMIT")
        return True
    except Exception as e:
        if c is not None and c.in_transaction:
            try:
                c.execute("ROLLBACK")
            except Exception:
                pass
        print("[gnss_log] db init error: %r" % e, file=sys.stderr, flush=True)
        return False
    finally:
        if c is not None:
            c.close()

def db_insert_fixes(rows):
    if not rows:
        return True
    c = None
    try:
        c = _open_rfdb()
        c.execute("BEGIN IMMEDIATE")
        c.executemany("INSERT INTO gnss VALUES(?,?,?,?,?,?)", rows)
        c.execute("COMMIT")
        return True
    except Exception as e:
        if c is not None and c.in_transaction:
            try:
                c.execute("ROLLBACK")
            except Exception:
                pass
        print("[gnss_log] db write error: %r" % e, file=sys.stderr, flush=True)
        return False
    finally:
        if c is not None:
            c.close()

def db_insert_fix(ts, f):
    return db_insert_fixes([(ts, f.get("lat"), f.get("lon"), f.get("alt_m"), None, None)])

def open_log_writer(path=None, max_bytes=None, backup_count=None):
    return RotatingJsonlWriter(
        path or OUT,
        max_bytes=MAX_LOG_BYTES if max_bytes is None else max_bytes,
        backup_count=LOG_BACKUPS if backup_count is None else backup_count,
    )

def emit(fh, rec):
    rec["ts"] = rec.get("ts", time.time())
    if hasattr(fh, "write_record"):
        fh.write_record(rec)
    else:
        fh.write(json.dumps(rec, sort_keys=True) + "\n")
        fh.flush()

def acquire_lock(lock_path=None):
    path = LOCK if lock_path is None else lock_path
    parent = os.path.dirname(path)
    if parent and not os.path.isdir(parent):
        raise OSError(errno.ENOENT, "Lockfile directory does not exist", parent)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        lf = os.fdopen(fd, "r+")
    except Exception:
        os.close(fd)
        raise
    try:
        fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        lf.close()
        if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
            return None
        raise
    lf.seek(0)
    lf.truncate(0)
    lf.write(str(os.getpid()))
    lf.flush()
    return lf

def run_cycle(fh, last_fix_key, last_fix_emit, now_ts=None):
    t0 = time.time() if now_ts is None else now_ts
    added_fix = 0
    added_nofix = 0
    fixes = parse_fixes(dumpsys_location())
    if fixes:
        # pick the freshest entry per provider; emit on change or >=60 s keepalive
        best = {}
        for f in fixes:
            p = f.get("provider") or "?"
            best[p] = f
        pending_fixes = []
        for p, f in best.items():
            key = (p, f.get("lat"), f.get("lon"), f.get("alt_m"),
                   f.get("speed_mps"), f.get("reported_time"))
            if key != last_fix_key or t0 - last_fix_emit >= 60:
                rec = {"type": "fix", "fix": 1, "src": "dumpsys_location",
                       "provider": p, "reported_time": f.get("reported_time"),
                       "lat": f.get("lat"), "lon": f.get("lon"),
                       "alt_m": f.get("alt_m"), "speed_mps": f.get("speed_mps"),
                       "accuracy_m": f.get("accuracy_m"),
                       "sats": None, "cn0": None}
                emit(fh, rec)
                pending_fixes.append(
                    (t0, f.get("lat"), f.get("lon"), f.get("alt_m"), None, None)
                )
                last_fix_key = key
                last_fix_emit = t0
        if pending_fixes and db_insert_fixes(pending_fixes):
            added_fix += len(pending_fixes)
    else:
        emit(fh, {"type": "nofix", "fix": 0, "src": "dumpsys_location"})
        added_nofix += 1
    return last_fix_key, last_fix_emit, added_fix, added_nofix

def main():
    try:
        lf = acquire_lock(LOCK)
    except OSError as e:
        print("[gnss_log] failed to open lockfile %s: %s" % (LOCK, e), file=sys.stderr, flush=True)
        sys.exit(1)
    if lf is None:
        print("[gnss_log] another instance holds %s — exiting" % LOCK, flush=True)
        sys.exit(0)

    print("[gnss_log] start pid=%d cadence=%ds out=%s" % (os.getpid(), CADENCE_S, OUT), flush=True)
    ensure_gnss_table()
    fh = open_log_writer()
    emit(fh, {"type": "init", "pid": os.getpid(), "cadence_s": CADENCE_S,
              "source": "dumpsys_location",
              "verdict": "GPS HAL chain ends in libloc_stub (no hardware backend); "
                         "engine delivered 0 fixes in 23+ h; no qmux_gps/NMEA path. "
                         "NO_FIX rows until a fix appears; fixes also go to rf.db gnss "
                         "table (feeds /api/export/gnss + geojson). sats/cn0 NULL "
                         "(not exposed by dumpsys on this build)."})

    last_fix_key = None
    last_fix_emit = 0.0
    n_fix = n_nofix = cycles = 0
    last_hb = time.time()
    while True:
        t0 = time.time()
        try:
            last_fix_key, last_fix_emit, added_fix, added_nofix = run_cycle(
                fh, last_fix_key, last_fix_emit, now_ts=t0
            )
            n_fix += added_fix
            n_nofix += added_nofix
        except Exception as e:
            print("[gnss_log] cycle error: %r" % e, flush=True)

        cycles += 1
        if time.time() - last_hb >= HEARTBEAT_S:
            print("[gnss_log] heartbeat pid=%d cycles=%d fixes=%d nofix=%d"
                  % (os.getpid(), cycles, n_fix, n_nofix), flush=True)
            last_hb = time.time()

        dt = time.time() - t0
        time.sleep(max(1.0, CADENCE_S - dt))

if __name__ == "__main__":
    main()
