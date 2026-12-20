#!/usr/bin/python3
"""talk_ptt.py - push-to-talk for GHOST, dual source.

Primary trigger: touchscreen (/dev/input/event1, goodix-ts) BTN_TOUCH.
  finger down = talk held, finger up = release.
Secondary trigger: fingerprint node (/dev/input/event2, gf3206); any event
  marks the scanner held, release follows a silence gap (GAP seconds).
On release: finalize the tinycap wav, append a talk.jsonl line and an
  alerts.jsonl line. Single instance via flock.
"""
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
INPUT_NODES = ("/dev/input/event1", "/dev/input/event2")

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


rec_proc = None
rec_start = None
rec_path = None
alsa_lock_fh = None
n_events = 0
slots = set()
cur_slot = 0
touch_last = 0.0
active = False
shutdown_requested = False
shutdown_signal = None


def _handle_signal(signum, _frame):
    global shutdown_requested, shutdown_signal
    shutdown_signal = signum
    shutdown_requested = True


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
    fh = open(ALSA_LOCK, "a+")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX)
        fh.seek(0)
        fh.truncate()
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
    if rec_start is not None and (now - rec_start) >= MAX_DUR:
        stop_rec(now, "max-dur")
    elif not slots and (now - touch_last) >= GAP:
        stop_rec(now, "fp-gap")


def main():
    global n_events, cur_slot, touch_last, shutdown_requested, shutdown_signal
    shutdown_requested = False
    shutdown_signal = None
    os.makedirs(TALK_DIR, exist_ok=True)
    lock_dir = os.path.dirname(LOCK)
    if lock_dir:
        os.makedirs(lock_dir, exist_ok=True)

    lock = open(LOCK, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock.close()
        sys.exit(0)
    lock.write(str(os.getpid()))
    lock.flush()

    prev_handlers = {}
    try:
        for sig in (signal.SIGTERM, signal.SIGINT):
            prev_handlers[sig] = signal.signal(sig, _handle_signal)
    except ValueError:
        pass

    nodes = {}
    for path in INPUT_NODES:
        try:
            nodes[path] = open_node(path)
        except OSError:
            pass

    append_talk_jsonl({"ts": time.time(), "type": "init",
                       "nodes": list(nodes), "gap": GAP})

    try:
        while not shutdown_requested:
            now = time.time()
            for path, f in nodes.items():
                ev = read_ev(f)
                while ev is not None:
                    if shutdown_requested:
                        break
                    typ, code, val = ev
                    n_events += 1
                    if path == INPUT_NODES[0]:
                        if typ == 3:
                            if code == 47:  # ABS_MT_SLOT: which slot the next axis applies to
                                cur_slot = val
                            elif code == TRACKING_ID:
                                if val != -1:
                                    slots.add(cur_slot)
                                    if not active:
                                        start_rec(now)
                                else:
                                    slots.discard(cur_slot)
                                    if not slots and active:
                                        stop_rec(now, "ts-up")
                    else:
                        touch_last = time.time()
                        if not active:
                            start_rec(time.time())
                    ev = read_ev(f)
                if shutdown_requested:
                    break
            if shutdown_requested:
                break
            # enforce hard MAX_DUR cap, or release when not held by touchscreen and fp silent past GAP
            check_timeouts()
            if shutdown_requested:
                break
            time.sleep(0.05)
    finally:
        if active or rec_proc is not None:
            if shutdown_signal == signal.SIGTERM:
                why = "sigterm"
            elif shutdown_signal == signal.SIGINT:
                why = "sigint"
            else:
                why = "shutdown"
            stop_rec(time.time(), why)
        else:
            _release_alsa_lock()
        for f in nodes.values():
            try:
                f.close()
            except OSError:
                pass
        try:
            fcntl.flock(lock, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            lock.close()
        except OSError:
            pass
        for sig, prev in prev_handlers.items():
            try:
                signal.signal(sig, prev)
            except ValueError:
                pass


if __name__ == "__main__":
    main()
