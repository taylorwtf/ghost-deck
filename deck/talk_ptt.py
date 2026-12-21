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
ALSA_LOCK_TIMEOUT = float(os.environ.get("ALSA_LOCK_TIMEOUT", "0.25"))
ALSA_LOCK_POLL_INTERVAL = float(os.environ.get("ALSA_LOCK_POLL_INTERVAL", "0.01"))
GAP = 1.5          # seconds of silence that count as release (fp source)
MAX_DUR = 60       # hard cap on a single recording
TINYCAP = "/system/bin/tinycap"
TRACKING_ID = 57   # ABS_MT_TRACKING_ID on goodix-ts (0x39)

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
rec_start_mono = None
rec_path = None
alsa_lock_fh = None
n_events = 0
slots = set()
cur_slot = 0
touch_last = 0.0
touch_last_mono = 0.0
active = False


class AlsaLockTimeoutError(TimeoutError):
    """Raised when ALSA_LOCK remains busy past the configured retry deadline."""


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


def _acquire_alsa_lock(timeout=None, poll_interval=None):
    global alsa_lock_fh
    _release_alsa_lock()
    timeout_s = ALSA_LOCK_TIMEOUT if timeout is None else max(0.0, float(timeout))
    poll_s = (
        ALSA_LOCK_POLL_INTERVAL
        if poll_interval is None
        else max(0.001, float(poll_interval))
    )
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
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as e:
                if e.errno not in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    raise AlsaLockTimeoutError(
                        errno.EAGAIN,
                        "ALSA lock busy after %.3fs" % timeout_s,
                        ALSA_LOCK,
                    )
                time.sleep(min(poll_s, remaining))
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


def stop_rec(now, why, now_mono=None):
    global rec_proc, rec_start, rec_start_mono, rec_path, n_events, active
    if rec_proc is None:
        active = False
        _release_alsa_lock()
        return
    if now_mono is None:
        now_mono = now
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
        dur = (
            round(max(0.0, now_mono - rec_start_mono), 2)
            if rec_start_mono is not None
            else 0.0
        )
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
        rec_start_mono = None
        rec_path = None
        n_events = 0
        active = False
        _release_alsa_lock()


def start_rec(now=None, now_mono=None):
    global rec_proc, rec_start, rec_start_mono, rec_path, n_events, active
    if now is None:
        now = time.time()
        if now_mono is None:
            now_mono = time.monotonic()
    elif now_mono is None:
        now_mono = now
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
        rec_start_mono = None
        rec_path = None
        n_events = 0
        active = False
        _release_alsa_lock()
        raise
    rec_start = now
    rec_start_mono = now_mono
    n_events = 0
    active = True


def _try_start_rec(now, now_mono, source):
    try:
        start_rec(now, now_mono=now_mono)
        return True
    except AlsaLockTimeoutError as e:
        append_alerts_jsonl({
            "ts": now,
            "type": "talk",
            "detail": "ptt skipped (alsa-busy) source=%s timeout=%.2fs err=%s"
            % (source, ALSA_LOCK_TIMEOUT, e.strerror or e),
        })
        return False


def check_timeouts(now=None, now_mono=None):
    if not active:
        return
    if now is None and now_mono is None:
        now = time.time()
        now_mono = time.monotonic()
    elif now is None:
        now = time.time()
    elif now_mono is None:
        now_mono = now
    last_touch = touch_last_mono
    if last_touch == 0.0 and touch_last != 0.0 and now_mono == now:
        last_touch = touch_last
    if rec_start_mono is not None and (now_mono - rec_start_mono) >= MAX_DUR:
        stop_rec(now, "max-dur", now_mono=now_mono)
    elif not slots and (now_mono - last_touch) >= GAP:
        stop_rec(now, "fp-gap", now_mono=now_mono)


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


def main():
    global n_events, cur_slot, touch_last, touch_last_mono
    try:
        lock = acquire_lock(LOCK)
    except OSError as e:
        print("[talk_ptt] failed to open lockfile %s: %s" % (LOCK, e), file=sys.stderr, flush=True)
        sys.exit(1)
    if lock is None:
        print("[talk_ptt] another instance holds %s — exiting" % LOCK, flush=True)
        sys.exit(0)

    os.makedirs(TALK_DIR, exist_ok=True)

    nodes = {}
    for path in ("/dev/input/event1", "/dev/input/event2"):
        try:
            nodes[path] = open_node(path)
        except OSError:
            pass

    append_talk_jsonl({"ts": time.time(), "type": "init",
                       "nodes": list(nodes), "gap": GAP})

    while True:
        now = time.time()
        now_mono = time.monotonic()
        for path, f in nodes.items():
            fp_busy_in_pass = False
            ev = read_ev(f)
            while ev is not None:
                typ, code, val = ev
                n_events += 1
                if path == "/dev/input/event1":
                    if typ == 3:
                        if code == 47:  # ABS_MT_SLOT: which slot the next axis applies to
                            cur_slot = val
                        elif code == TRACKING_ID:
                            if val != -1:
                                slots.add(cur_slot)
                                if not active:
                                    _try_start_rec(now, now_mono, "ts")
                            else:
                                slots.discard(cur_slot)
                                if not slots and active:
                                    stop_rec(now, "ts-up", now_mono=now_mono)
                else:
                    ev_now = time.time()
                    ev_mono = time.monotonic()
                    touch_last = ev_now
                    touch_last_mono = ev_mono
                    if not active and not fp_busy_in_pass:
                        if not _try_start_rec(ev_now, ev_mono, "fp"):
                            fp_busy_in_pass = True
                ev = read_ev(f)
        # enforce hard MAX_DUR cap, or release when not held by touchscreen and fp silent past GAP
        check_timeouts()
        time.sleep(0.05)


if __name__ == "__main__":
    main()
