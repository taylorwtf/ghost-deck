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
import errno, fcntl, json, math, os, re, signal, sqlite3, subprocess, sys, time

CADENCE_S = 10
DEFAULT_NOFIX_MAX_CADENCE_S = 600
NOFIX_KEEPALIVE_S = 600
OUT = "/data/local/gnss.jsonl"
MAX_LOG_BYTES = 10 * 1024 * 1024
LOG_BACKUPS = 1
LOCK = "/root/deck/gnss_log.lock"
RFDB = "/root/deck/rf.db"
HEARTBEAT_S = 600


def _parse_nofix_max_cadence(raw, default=DEFAULT_NOFIX_MAX_CADENCE_S, floor=CADENCE_S):
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return max(floor, default)
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return max(floor, default)
    if not math.isfinite(val) or val <= 0:
        return max(floor, default)
    return max(floor, val)


NOFIX_MAX_CADENCE_S = _parse_nofix_max_cadence(os.environ.get("GNSS_NOFIX_MAX_CADENCE_S"))

for _p in (os.path.dirname(os.path.abspath(__file__)), "/root/deck"):
    if _p and _p not in sys.path:
        sys.path.insert(0, _p)
from state_io import RotatingJsonlWriter
try:
    from rfdb_fleet import get_local_node_id, migrate_rfdb_node_provenance, table_has_column
except ImportError:  # pragma: no cover - package import path
    from deck.rfdb_fleet import get_local_node_id, migrate_rfdb_node_provenance, table_has_column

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

def _parse_float(raw):
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) else None


def _valid_lat_lon(lat, lon):
    return (
        lat is not None
        and lon is not None
        and math.isfinite(lat)
        and math.isfinite(lon)
        and -90.0 <= lat <= 90.0
        and -180.0 <= lon <= 180.0
    )

def parse_fixes(text):
    """Parse the 'Last Known Locations:' block (not Coarse Intervals).
    Supports Android Location[<provider> <lat>,<lon> ...] strings with
    legacy lat=/lon= key-value fallback; absent fields stay None."""
    fixes = []
    in_block = False
    header_indent = None
    for ln in text.splitlines():
        s = ln.strip()
        if not s:
            continue
        expanded = ln.expandtabs()
        indent = len(expanded) - len(expanded.lstrip(" "))
        if in_block and indent <= header_indent:
            in_block = False
            header_indent = None
        if s.startswith("Last Known Locations:"):
            in_block = True
            header_indent = indent
            continue
        if s.startswith(("Last Known Locations Coarse", "Geofences:")):
            in_block = False
            header_indent = None
            continue
        if not in_block:
            continue
        if "Location[" in s:
            outer_m = re.match(r"([A-Za-z0-9_.\-]+):\s*Location\[", s)
            loc_m = re.search(
                r"Location\[\s*([A-Za-z0-9_.\-]+)\s+([^\s,\]]+),\s*([^\s\]]+)",
                s,
            )
            if not loc_m:
                continue
            lat = _parse_float(loc_m.group(2))
            lon = _parse_float(loc_m.group(3))
            if not _valid_lat_lon(lat, lon):
                continue
            provider = outer_m.group(1) if outer_m else loc_m.group(1)
            body = s[loc_m.end():]
            et_m = re.search(r"\bet[:=]\s*([+\-]?\d[^\s\]\}]*)", body)
            tm = re.search(r"\btime[:=]\s*([0-9][0-9:\- ]*(?:GMT[+\-]\d{4})?)", body)
            reported_time = (
                et_m.group(1).strip() if et_m else (tm.group(1).strip() if tm else None)
            )
            fixes.append({
                "provider": provider,
                "reported_time": reported_time,
                "lat": lat,
                "lon": lon,
                "alt_m": num(r"\b(?:alt|altitude)[:=]\s*(-?\d+(?:\.\d+)?)", body),
                "speed_mps": num(r"\b(?:vel|speed)[:=]\s*(-?\d+(?:\.\d+)?)", body),
                "accuracy_m": num(r"\b(?:hAcc|acc|accuracy)[:=]\s*(-?\d+(?:\.\d+)?)", body),
            })
            continue
        lat = num(r"\blat(?:itude)?[:=]\s*(-?\d+(?:\.\d+)?)", s)
        lon = num(r"\blon(?:gitude)?[:=]\s*(-?\d+(?:\.\d+)?)", s)
        if not _valid_lat_lon(lat, lon):
            continue
        pm = re.search(r"\bprovider[:=]\s*([A-Za-z0-9_.\-]+)", s)
        tm = re.search(r"\btime[:=]\s*([0-9][0-9:\- ]*(?:GMT[+\-]\d{4})?)", s)
        fixes.append({
            "provider": pm.group(1) if pm else None,
            "reported_time": tm.group(1).strip() if tm else None,
            "lat": lat,
            "lon": lon,
            "alt_m": num(r"\b(?:alt|altitude)[:=]\s*(-?\d+(?:\.\d+)?)", s),
            "speed_mps": num(r"\b(?:vel|speed)[:=]\s*(-?\d+(?:\.\d+)?)", s),
            "accuracy_m": num(r"\b(?:hAcc|acc|accuracy)[:=]\s*(-?\d+(?:\.\d+)?)", s),
        })
    return fixes

def db_insert_fix(ts, f):
    c = None
    try:
        node_id = get_local_node_id()
        sql_node_id = str(node_id).replace("'", "''")
        c = sqlite3.connect(RFDB, timeout=15)
        c.execute("PRAGMA busy_timeout=15000")
        c.execute(
            f"CREATE TABLE IF NOT EXISTS gnss(ts REAL,lat REAL,lon REAL,alt REAL,"
            f"sats INTEGER,cn0 REAL,node_id TEXT NOT NULL DEFAULT '{sql_node_id}')"
        )
        if not table_has_column(c, "gnss", "node_id"):
            migrate_rfdb_node_provenance(c, default_node_id=node_id)
        c.execute(
            "INSERT INTO gnss(ts,lat,lon,alt,sats,cn0,node_id) VALUES(?,?,?,?,?,?,?)",
            (ts, f.get("lat"), f.get("lon"), f.get("alt_m"), None, None, node_id),
        )
        c.commit()
        return True
    except Exception as e:
        print("[gnss_log] db_insert_fix error: %r" % (e,), file=sys.stderr, flush=True)
        return False
    finally:
        if c is not None:
            try:
                c.close()
            except Exception:
                pass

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

class _ShutdownSignal(BaseException):
    pass


def main():
    try:
        lf = acquire_lock(LOCK)
    except OSError as e:
        print("[gnss_log] failed to open lockfile %s: %s" % (LOCK, e), file=sys.stderr, flush=True)
        sys.exit(1)
    if lf is None:
        print("[gnss_log] another instance holds %s — exiting" % LOCK, flush=True)
        sys.exit(0)

    stop_requested = [False]
    in_sleep = [False]
    prev_handlers = {}

    def _handle_stop_signal(signum, _frame):
        stop_requested[0] = True
        if in_sleep[0]:
            raise _ShutdownSignal(signum)

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            prev_handlers[sig] = signal.getsignal(sig)
            signal.signal(sig, _handle_stop_signal)
        except (ValueError, OSError):
            pass

    fh = None
    try:
        print("[gnss_log] start pid=%d cadence=%ds out=%s" % (os.getpid(), CADENCE_S, OUT), flush=True)
        fh = open_log_writer()
        emit(fh, {"type": "init", "pid": os.getpid(), "cadence_s": CADENCE_S,
                  "source": "dumpsys_location",
                  "verdict": "GPS HAL chain ends in libloc_stub (no hardware backend); "
                             "engine delivered 0 fixes in 23+ h; no qmux_gps/NMEA path. "
                             "NO_FIX rows until a fix appears; fixes also go to rf.db gnss "
                             "table (feeds /api/export/gnss + geojson). sats/cn0 NULL "
                             "(not exposed by dumpsys on this build)."})

        env_max = os.environ.get("GNSS_NOFIX_MAX_CADENCE_S")
        if env_max is not None:
            nofix_max_cadence_s = _parse_nofix_max_cadence(
                env_max, default=NOFIX_MAX_CADENCE_S, floor=CADENCE_S
            )
        else:
            nofix_max_cadence_s = _parse_nofix_max_cadence(
                NOFIX_MAX_CADENCE_S, default=DEFAULT_NOFIX_MAX_CADENCE_S, floor=CADENCE_S
            )

        last_fix_by_provider = {}
        last_nofix_ts = None
        poll_cadence_s = CADENCE_S
        n_fix = n_nofix = cycles = 0
        last_hb = time.monotonic()
        while not stop_requested[0]:
            t0 = time.time()
            mono_t0 = time.monotonic()
            sleep_cadence_s = poll_cadence_s
            try:
                fixes = parse_fixes(dumpsys_location())
                if fixes:
                    poll_cadence_s = CADENCE_S
                    sleep_cadence_s = CADENCE_S
                    last_nofix_ts = None
                    # pick the freshest entry per provider; emit on change or >=60 s keepalive
                    best = {}
                    for f in fixes:
                        p = f.get("provider") or "?"
                        best[p] = f
                    for p, f in best.items():
                        key = (p, f.get("lat"), f.get("lon"), f.get("alt_m"),
                               f.get("speed_mps"), f.get("reported_time"))
                        prev = last_fix_by_provider.get(p)
                        if prev is None or key != prev[0] or mono_t0 - prev[1] >= 60:
                            rec = {"type": "fix", "fix": 1, "src": "dumpsys_location",
                                   "provider": p, "reported_time": f.get("reported_time"),
                                   "lat": f.get("lat"), "lon": f.get("lon"),
                                   "alt_m": f.get("alt_m"), "speed_mps": f.get("speed_mps"),
                                   "accuracy_m": f.get("accuracy_m"),
                                   "sats": None, "cn0": None}
                            emit(fh, rec)
                            if db_insert_fix(t0, f):
                                n_fix += 1
                            last_fix_by_provider[p] = (key, mono_t0)
                else:
                    if last_nofix_ts is None or mono_t0 - last_nofix_ts >= NOFIX_KEEPALIVE_S:
                        emit(fh, {"type": "nofix", "fix": 0, "src": "dumpsys_location"})
                        n_nofix += 1
                        last_nofix_ts = mono_t0
                    sleep_cadence_s = poll_cadence_s
                    poll_cadence_s = min(nofix_max_cadence_s, poll_cadence_s * 2)
            except Exception as e:
                print("[gnss_log] cycle error: %r" % e, flush=True)

            cycles += 1
            now_mono = time.monotonic()
            if now_mono - last_hb >= HEARTBEAT_S:
                print("[gnss_log] heartbeat pid=%d cycles=%d fixes=%d nofix=%d"
                      % (os.getpid(), cycles, n_fix, n_nofix), flush=True)
                last_hb = now_mono

            if stop_requested[0]:
                break

            dt = time.monotonic() - mono_t0
            try:
                in_sleep[0] = True
                if not stop_requested[0]:
                    time.sleep(max(1.0, sleep_cadence_s - dt))
            finally:
                in_sleep[0] = False
    except _ShutdownSignal:
        pass
    finally:
        for sig, prev in prev_handlers.items():
            try:
                signal.signal(sig, prev)
            except (ValueError, OSError):
                pass
        if fh is not None and hasattr(fh, "close"):
            try:
                fh.close()
            except Exception:
                pass
        if lf is not None and hasattr(lf, "close"):
            try:
                lf.close()
            except Exception:
                pass

if __name__ == "__main__":
    main()
