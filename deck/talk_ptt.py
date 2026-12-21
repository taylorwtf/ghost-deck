#!/usr/bin/python3
"""talk_ptt.py - push-to-talk for GHOST, dual source.

Primary trigger: touchscreen (/dev/input/event1, goodix-ts) BTN_TOUCH.
  finger down = talk held, finger up = release.
Secondary trigger: fingerprint node (/dev/input/event2, gf3206); any event
  marks the scanner held, release follows a silence gap (GAP seconds).
On release: finalize the tinycap wav, append a talk.jsonl line and an
  alerts.jsonl line. Single instance via flock.
"""
import errno
import os
import sys
import struct
import time
import fcntl
import subprocess
import signal

LOCK = "/root/deck/talk_ptt.lock"
ALSA_LOCK = "/root/deck/alsa_pcm0c8.lock"
TALK_DIR = "/data/local/talk"
TALK_JSONL = "/data/local/talk.jsonl"
ALERTS = "/data/local/alerts.jsonl"
TALK_LOG_MAX_BYTES = int(os.environ.get("TALK_LOG_MAX_BYTES", str(5 * 1024 * 1024)))
TALK_LOG_BACKUPS = int(os.environ.get("TALK_LOG_BACKUPS", "1"))
ALERTS_LOG_MAX_BYTES = int(os.environ.get("ALERTS_LOG_MAX_BYTES", str(5 * 1024 * 1024)))
ALERTS_LOG_BACKUPS = int(os.environ.get("ALERTS_LOG_BACKUPS", "1"))
TALK_MAX_BYTES = int(os.environ.get("TALK_MAX_BYTES", str(50 * 1024 * 1024)))
TALK_MAX_FILES = int(os.environ.get("TALK_MAX_FILES", "200"))
GAP = 1.5          # seconds of silence that count as release (fp source)
MAX_DUR = 60       # hard cap on a single recording
TINYCAP = "/system/bin/tinycap"
TRACKING_ID = 57   # ABS_MT_TRACKING_ID on goodix-ts (0x39)
INPUT_DEVICES = "/proc/bus/input/devices"
DEFAULT_INPUT_NODES = {
    "touch": "/dev/input/event1",
    "fp": "/dev/input/event2",
}
INPUT_ROLE_NAMES = {
    "touch": ("goodix-ts",),
    "fp": ("gf3206",),
}

for _p in (os.path.dirname(os.path.abspath(__file__)), "/root/deck"):
    if _p and _p not in sys.path:
        sys.path.insert(0, _p)
from state_io import RotatingJsonlWriter

EVT = struct.Struct("<qqHHi")


def read_ev(f):
    b = f.read(24)
    if not b or len(b) < 24:
        return None
    sec, usec, typ, code, val = EVT.unpack(b)
    return (typ, code, val)


def open_node(path):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    return os.fdopen(fd, "rb", buffering=0)


def input_map(devices_path=None):
    """Map device name -> /dev/input/eventX from /proc/bus/input/devices."""
    m = {}
    cur = None
    with open(devices_path or INPUT_DEVICES) as fh:
        for line in fh:
            line = line.strip()
            if line.startswith("N: Name="):
                cur = line[8:].strip('"')
            elif line.startswith("H: Handlers=") and cur:
                for tok in line.split("=", 1)[1].split():
                    if tok.startswith("event"):
                        m[cur] = "/dev/input/" + tok
                        cur = None
                        break
    return m


def resolve_input_nodes(devices_path=None):
    """Resolve logical input roles ('touch', 'fp') to /dev/input/event* paths.

    Parses /proc/bus/input/devices for goodix-ts and gf3206 and falls back to
    DEFAULT_INPUT_NODES when the proc file is unreadable or omits a device.
    """
    resolved = dict(DEFAULT_INPUT_NODES)
    try:
        m = input_map(devices_path)
    except OSError:
        return resolved

    matched = set()
    for name, path in m.items():
        lowered = name.lower()
        for role, keys in INPUT_ROLE_NAMES.items():
            if role in matched:
                continue
            if any(k in lowered for k in keys):
                resolved[role] = path
                matched.add(role)
                break
    return resolved


rec_proc = None
rec_start = None
rec_path = None
alsa_lock_fh = None
n_events = 0
slots = set()
cur_slot = 0
touch_last = 0.0
active = False


def _release_alsa_lock():
    global alsa_lock_fh
    fh = alsa_lock_fh
    alsa_lock_fh = None
    if fh is not None:
        try:
            fcntl.flock(fh, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            fh.close()
        except OSError:
            pass


def _acquire_alsa_lock():
    global alsa_lock_fh
    _release_alsa_lock()
    lock_dir = os.path.dirname(ALSA_LOCK)
    if lock_dir:
        os.makedirs(lock_dir, exist_ok=True)
    fd = os.open(ALSA_LOCK, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fh = os.fdopen(fd, "r+")
    except Exception:
        os.close(fd)
        raise
    try:
        fcntl.flock(fh, fcntl.LOCK_EX)
        fh.seek(0)
        fh.truncate(0)
        fh.write("talk_ptt:%d\n" % os.getpid())
        fh.flush()
    except Exception:
        try:
            fh.close()
        except OSError:
            pass
        raise
    alsa_lock_fh = fh


def append_talk_jsonl(rec, path=None, max_bytes=None, backup_count=None):
    writer = RotatingJsonlWriter(
        path or TALK_JSONL,
        max_bytes=TALK_LOG_MAX_BYTES if max_bytes is None else max_bytes,
        backup_count=TALK_LOG_BACKUPS if backup_count is None else backup_count,
        keep_open=False,
    )
    writer.write_record(rec)


def append_alerts_jsonl(rec, path=None, max_bytes=None, backup_count=None):
    writer = RotatingJsonlWriter(
        path or ALERTS,
        max_bytes=ALERTS_LOG_MAX_BYTES if max_bytes is None else max_bytes,
        backup_count=ALERTS_LOG_BACKUPS if backup_count is None else backup_count,
        keep_open=False,
    )
    writer.write_record(rec)


def prune_talk_wavs(talk_dir=None, max_bytes=None, max_files=None, active_path=None):
    """Prune oldest completed talk_*.wav files until within byte and count caps.

    Never deletes ``active_path`` (or the current in-progress ``rec_path`` when
    ``active`` is True) and ignores symlinks.
    """
    target_dir = TALK_DIR if talk_dir is None else talk_dir
    byte_cap = TALK_MAX_BYTES if max_bytes is None else int(max_bytes)
    file_cap = TALK_MAX_FILES if max_files is None else int(max_files)

    if not target_dir or not os.path.isdir(target_dir):
        return []

    if active_path is None and active and rec_path:
        active_abs = os.path.abspath(rec_path)
    elif active_path:
        active_abs = os.path.abspath(active_path)
    else:
        active_abs = None

    completed = []
    total_bytes = 0
    total_files = 0
    try:
        entries = os.listdir(target_dir)
    except OSError:
        return []

    for name in entries:
        if not (name.startswith("talk_") and name.endswith(".wav")):
            continue
        full = os.path.join(target_dir, name)
        if os.path.islink(full):
            continue
        try:
            st = os.lstat(full)
        except OSError:
            continue
        if not os.path.isfile(full):
            continue
        size = st.st_size
        total_bytes += size
        total_files += 1
        if active_abs is not None and os.path.abspath(full) == active_abs:
            continue
        completed.append((st.st_mtime, name, full, size))

    completed.sort(key=lambda item: (item[0], item[1]))
    pruned = []
    for _mtime, _name, full, size in completed:
        over_bytes = byte_cap > 0 and total_bytes > byte_cap
        over_files = file_cap > 0 and total_files > file_cap
        if not over_bytes and not over_files:
            break
        try:
            os.unlink(full)
        except OSError:
            continue
        total_bytes -= size
        total_files -= 1
        pruned.append(full)
    return pruned


def stop_rec(now, why):
    global rec_proc, rec_start, rec_path, n_events, active
    if rec_proc is None:
        active = False
        _release_alsa_lock()
        return
    try:
        if rec_proc.poll() is None:
            try:
                rec_proc.send_signal(signal.SIGINT)
                rec_proc.wait(timeout=5)
            except Exception:
                try:
                    rec_proc.kill()
                    rec_proc.wait(timeout=2)
                except Exception:
                    pass
        dur = round(now - rec_start, 2) if rec_start else 0
        size = os.path.getsize(rec_path) if rec_path and os.path.exists(rec_path) else 0
        append_talk_jsonl({"ts": rec_start, "ts_end": now, "type": "talk",
                           "dur": dur, "events": n_events, "wav": rec_path,
                           "wav_bytes": size, "why": why})
        append_alerts_jsonl({"ts": now, "type": "talk",
                             "detail": "ptt release (%s) dur=%s wav=%s bytes=%s"
                             % (why, dur, rec_path, size)})
        prune_talk_wavs(active_path=None)
    finally:
        rec_proc = None
        rec_start = None
        rec_path = None
        n_events = 0
        active = False
        _release_alsa_lock()


def start_rec(now):
    global rec_proc, rec_start, rec_path, n_events, active
    os.makedirs(TALK_DIR, exist_ok=True)
    _acquire_alsa_lock()
    rec_path = os.path.join(TALK_DIR, "talk_%d.wav" % int(now))
    prune_talk_wavs(active_path=rec_path)
    try:
        rec_proc = subprocess.Popen(
            [TINYCAP, rec_path, "-D", "0", "-d", "8", "-c", "1", "-b", "16", "-r", "16000"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        rec_proc = None
        rec_start = None
        rec_path = None
        n_events = 0
        active = False
        _release_alsa_lock()
        raise
    rec_start = now
    n_events = 0
    active = True


def check_timeouts(now=None):
    if not active:
        return
    if now is None:
        now = time.time()
    if rec_proc is not None:
        rc = rec_proc.poll()
        if rc is not None:
            stop_rec(now, "tinycap-exit-%d" % rc)
            return
    if rec_start is not None and (now - rec_start) >= MAX_DUR:
        stop_rec(now, "max-dur")
    elif not slots and (now - touch_last) >= GAP:
        stop_rec(now, "fp-gap")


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


def _log_start_error(now, role, err):
    msg = "ptt start failed (%s): %s" % (role, err)
    print("[talk_ptt] %s" % msg, file=sys.stderr, flush=True)
    append_talk_jsonl({
        "ts": now,
        "type": "error",
        "role": role,
        "error": type(err).__name__,
        "detail": str(err),
    })
    append_alerts_jsonl({
        "ts": now,
        "type": "talk",
        "detail": msg,
    })


def handle_event(role, ev, now=None):
    global n_events, cur_slot, touch_last
    if now is None:
        now = time.time()
    typ, code, val = ev
    n_events += 1
    if role == "touch":
        if typ == 3:
            if code == 47:  # ABS_MT_SLOT: which slot the next axis applies to
                cur_slot = val
            elif code == TRACKING_ID:
                if val != -1:
                    slots.add(cur_slot)
                    if not active:
                        try:
                            start_rec(now)
                        except OSError as e:
                            slots.discard(cur_slot)
                            _log_start_error(now, role, e)
                else:
                    slots.discard(cur_slot)
                    if not slots and active:
                        stop_rec(now, "ts-up")
    else:
        touch_last = now
        if not active:
            try:
                start_rec(now)
            except OSError as e:
                _log_start_error(now, role, e)


def main():
    try:
        lock = acquire_lock(LOCK)
    except OSError as e:
        print("[talk_ptt] failed to open lockfile %s: %s" % (LOCK, e), file=sys.stderr, flush=True)
        sys.exit(1)
    if lock is None:
        print("[talk_ptt] another instance holds %s — exiting" % LOCK, flush=True)
        sys.exit(0)

    os.makedirs(TALK_DIR, exist_ok=True)

    resolved = resolve_input_nodes()
    nodes = {}
    opened_paths = {}
    for role, path in resolved.items():
        try:
            nodes[role] = open_node(path)
            opened_paths[role] = path
        except OSError:
            pass

    if not nodes:
        now = time.time()
        msg = "no input nodes opened (resolved=%s)" % (resolved,)
        print("[talk_ptt] %s — exiting" % msg, file=sys.stderr, flush=True)
        append_talk_jsonl({
            "ts": now,
            "type": "error",
            "error": "no-input-nodes",
            "detail": msg,
            "resolved": resolved,
        })
        append_alerts_jsonl({
            "ts": now,
            "type": "talk",
            "detail": "ptt init failed: %s" % msg,
        })
        lock.close()
        sys.exit(1)

    append_talk_jsonl({
        "ts": time.time(),
        "type": "init",
        "nodes": list(opened_paths.values()),
        "roles": opened_paths,
        "resolved": resolved,
        "gap": GAP,
    })

    while True:
        now = time.time()
        for role, f in nodes.items():
            ev = read_ev(f)
            while ev is not None:
                handle_event(role, ev, now)
                ev = read_ev(f)
        # enforce hard MAX_DUR cap, or release when not held by touchscreen and fp silent past GAP
        check_timeouts()
        time.sleep(0.05)


if __name__ == "__main__":
    main()
