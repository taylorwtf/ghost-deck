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
ALERTS_LOCK_TIMEOUT = float(os.environ.get("ALERTS_LOCK_TIMEOUT", "2.0"))
ALSA_LOCK_TIMEOUT = float(os.environ.get("ALSA_LOCK_TIMEOUT", "0.75"))
ALSA_LOCK_POLL_INTERVAL = float(os.environ.get("ALSA_LOCK_POLL_INTERVAL", "0.02"))
ALSA_PREEMPT_OWNERS = {
    "acoustic_probe": ("acoustic_probe.py", "deck.lab.acoustic_probe"),
    "ultrasonic_modem": (
        "hf_sweep.py",
        "modem.py",
        "deck.lab.ultrasonic_modem.hf_sweep",
        "deck.lab.ultrasonic_modem.modem",
    ),
    "hf_sweep": ("hf_sweep.py", "deck.lab.ultrasonic_modem.hf_sweep"),
    "modem": ("modem.py", "deck.lab.ultrasonic_modem.modem"),
}
_PY_OPTS_WITH_ARG = frozenset({"-W", "-X", "-Q", "--check-hash-based-pycs"})
TALK_MAX_BYTES = int(os.environ.get("TALK_MAX_BYTES", str(50 * 1024 * 1024)))
TALK_MAX_FILES = int(os.environ.get("TALK_MAX_FILES", "200"))
GAP = 1.5          # seconds of silence that count as release (fp source)
MAX_DUR = 60       # hard cap on a single recording
TINYCAP = "/system/bin/tinycap"
EV_SYN = 0
SYN_DROPPED = 3
EV_ABS = 3
ABS_MT_SLOT = 47
TRACKING_ID = 57   # ABS_MT_TRACKING_ID on goodix-ts (0x39)
TS_NODE = "/dev/input/event1"
FP_NODE = "/dev/input/event2"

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
active = False
ts_active = False
fp_active = False
_STOP_REQUESTED = False


def _reset_input_state():
    global cur_slot, ts_active, fp_active
    slots.clear()
    cur_slot = 0
    ts_active = False
    fp_active = False


def _handle_stop_signal(signum, _frame):
    global _STOP_REQUESTED
    _STOP_REQUESTED = True


def install_signal_handlers():
    signal.signal(signal.SIGTERM, _handle_stop_signal)
    signal.signal(signal.SIGINT, _handle_stop_signal)


def reset_stop_flag():
    global _STOP_REQUESTED
    _STOP_REQUESTED = False


def stop_requested():
    return _STOP_REQUESTED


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


def _read_alsa_lock_owner(fh):
    """Parse ``<owner_tag>:<pid>`` (or plain ``<pid>``) from an open ALSA lock handle."""
    try:
        raw = os.pread(fh.fileno(), 128, 0).decode("ascii", "ignore").strip()
    except (OSError, ValueError):
        try:
            fh.seek(0)
            raw = fh.read(128).strip()
        except OSError:
            return None, None
    if not raw:
        return None, None
    first_line = raw.splitlines()[0].strip()
    if ":" not in first_line:
        try:
            pid = int(first_line)
            return None, pid if pid > 0 else None
        except ValueError:
            return None, None
    tag, pid_str = first_line.rsplit(":", 1)
    tag = tag.strip()
    try:
        pid = int(pid_str.strip())
    except ValueError:
        return (tag or None), None
    return (tag or None), (pid if pid > 0 else None)


def _cmdline_matches_targets(argv, allowed_targets):
    if not argv:
        return False
    first_base = os.path.basename(argv[0])
    if first_base in allowed_targets:
        return True
    if not first_base.startswith("python"):
        return False
    idx = 1
    while idx < len(argv):
        arg = argv[idx]
        if not arg:
            idx += 1
            continue
        if arg == "-m":
            return idx + 1 < len(argv) and argv[idx + 1] in allowed_targets
        if arg == "-c":
            return False
        if arg in _PY_OPTS_WITH_ARG:
            idx += 2
            continue
        if arg.startswith("-"):
            idx += 1
            continue
        return os.path.basename(arg) in allowed_targets
    return False


def _is_preemptible_lab_probe(owner_tag, pid, proc_root="/proc"):
    """Verify both lock owner tag and ``/proc/<pid>/cmdline`` before signaling."""
    if not owner_tag or pid is None or pid <= 0 or pid == os.getpid():
        return False
    allowed_targets = ALSA_PREEMPT_OWNERS.get(owner_tag)
    if not allowed_targets:
        return False
    cmdline_path = os.path.join(proc_root, str(pid), "cmdline")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(cmdline_path, flags)
    except OSError:
        return False
    try:
        raw = os.read(fd, 4096)
    except OSError:
        return False
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    if not raw:
        return False
    argv = [part.decode("utf-8", "ignore") for part in raw.split(b"\x00") if part]
    return _cmdline_matches_targets(argv, allowed_targets)


def _acquire_alsa_lock(timeout=None, poll_interval=None):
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

    timeout_s = ALSA_LOCK_TIMEOUT if timeout is None else max(0.0, float(timeout))
    poll_s = ALSA_LOCK_POLL_INTERVAL if poll_interval is None else max(0.001, float(poll_interval))
    deadline = time.monotonic() + timeout_s
    preempt_sent = False
    last_owner = None
    last_pid = None
    acquired = False

    try:
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                    raise
            owner_tag, owner_pid = _read_alsa_lock_owner(fh)
            if owner_tag is not None or owner_pid is not None:
                last_owner, last_pid = owner_tag, owner_pid
            if not preempt_sent and _is_preemptible_lab_probe(owner_tag, owner_pid):
                preempt_sent = True
                try:
                    os.kill(owner_pid, signal.SIGTERM)
                except (ProcessLookupError, PermissionError):
                    pass
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                break
            time.sleep(min(poll_s, remaining))

        if acquired:
            fh.seek(0)
            fh.truncate(0)
            fh.write("talk_ptt:%d\n" % os.getpid())
            fh.flush()
            alsa_lock_fh = fh
            return True
    except Exception:
        try:
            fh.close()
        except OSError:
            pass
        raise

    try:
        fh.close()
    except OSError:
        pass
    try:
        append_alerts_jsonl({
            "ts": time.time(),
            "level": "WARN",
            "type": "talk",
            "detail": "alsa lock busy (timeout=%.2fs owner=%s pid=%s preempt_sent=%s)"
            % (
                timeout_s,
                last_owner or "unknown",
                last_pid if last_pid is not None else "unknown",
                preempt_sent,
            ),
        })
    except OSError:
        pass
    return False


def append_talk_jsonl(rec, path=None, max_bytes=None, backup_count=None):
    writer = RotatingJsonlWriter(
        path or TALK_JSONL,
        max_bytes=TALK_LOG_MAX_BYTES if max_bytes is None else max_bytes,
        backup_count=TALK_LOG_BACKUPS if backup_count is None else backup_count,
        keep_open=False,
    )
    writer.write_record(rec)


def append_alerts_jsonl(rec, path=None, max_bytes=None, backup_count=None):
    rec = dict(rec)
    rec.setdefault("level", "INFO")
    rec.setdefault("text", rec.get("detail", rec.get("data", "")))
    writer = RotatingJsonlWriter(
        path or ALERTS,
        max_bytes=ALERTS_LOG_MAX_BYTES if max_bytes is None else max_bytes,
        backup_count=ALERTS_LOG_BACKUPS if backup_count is None else backup_count,
        keep_open=False,
        file_lock=True,
        lock_timeout=ALERTS_LOCK_TIMEOUT,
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


def stop_rec(now, why, mono=None):
    global rec_proc, rec_start, rec_start_mono, rec_path, n_events, active
    wall_now = time.time() if now is None else now
    mono_now = (time.monotonic() if now is None else now) if mono is None else mono
    if rec_proc is None:
        rec_start = None
        rec_start_mono = None
        active = False
        _reset_input_state()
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
        if rec_start_mono is not None:
            dur = round(max(0.0, mono_now - rec_start_mono), 2)
        elif rec_start is not None:
            dur = round(max(0.0, wall_now - rec_start), 2)
        else:
            dur = 0
        size = os.path.getsize(rec_path) if rec_path and os.path.exists(rec_path) else 0
        append_talk_jsonl({"ts": rec_start, "ts_end": wall_now, "type": "talk",
                           "dur": dur, "events": n_events, "wav": rec_path,
                           "wav_bytes": size, "why": why})
        append_alerts_jsonl({"ts": wall_now, "type": "talk",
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
        _reset_input_state()
        _release_alsa_lock()


def _next_wav_path(now):
    total_ms = int(round(float(now) * 1000))
    sec, ms = divmod(total_ms, 1000)
    base_stem = "talk_%d_%03d" % (sec, ms)
    candidate = os.path.join(TALK_DIR, "%s.wav" % base_stem)
    suffix = 1
    while os.path.lexists(candidate):
        candidate = os.path.join(TALK_DIR, "%s_%d.wav" % (base_stem, suffix))
        suffix += 1
    return candidate


def start_rec(now=None, mono=None):
    global rec_proc, rec_start, rec_start_mono, rec_path, n_events, active
    wall_now = time.time() if now is None else now
    mono_now = (time.monotonic() if now is None else now) if mono is None else mono
    os.makedirs(TALK_DIR, exist_ok=True)
    if not _acquire_alsa_lock():
        rec_proc = None
        rec_start = None
        rec_start_mono = None
        rec_path = None
        n_events = 0
        active = False
        _reset_input_state()
        return False
    rec_path = _next_wav_path(wall_now)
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
        _reset_input_state()
        _release_alsa_lock()
        raise
    rec_start = wall_now
    rec_start_mono = mono_now
    n_events = 0
    active = True
    return True


def check_timeouts(now=None, mono=None):
    if not active:
        return
    wall_now = time.time() if now is None else now
    mono_now = (time.monotonic() if now is None else now) if mono is None else mono
    ts_held = ts_active or bool(slots)
    start_m = rec_start_mono if rec_start_mono is not None else rec_start
    if start_m is not None and (mono_now - start_m) >= MAX_DUR:
        stop_rec(wall_now, "max-dur", mono=mono_now)
    elif not ts_held and (mono_now - touch_last) >= GAP:
        stop_rec(wall_now, "fp-gap", mono=mono_now)


def handle_event(path, ev, now=None, mono=None):
    global n_events, cur_slot, touch_last, ts_active, fp_active
    wall_now = time.time() if now is None else now
    mono_now = (time.monotonic() if now is None else now) if mono is None else mono
    typ, code, val = ev
    n_events += 1
    if path == TS_NODE:
        if typ == EV_SYN and code == SYN_DROPPED:
            slots.clear()
            cur_slot = 0
            ts_active = False
            if active and not fp_active:
                stop_rec(wall_now, "ts-drop", mono=mono_now)
        elif typ == EV_ABS:
            if code == ABS_MT_SLOT:  # ABS_MT_SLOT: which slot the next axis applies to
                cur_slot = val
            elif code == TRACKING_ID:
                if val != -1:
                    slots.add(cur_slot)
                    ts_active = True
                    if not active:
                        start_rec(wall_now, mono=mono_now)
                else:
                    slots.discard(cur_slot)
                    if not slots:
                        ts_active = False
                        if active and not fp_active:
                            stop_rec(wall_now, "ts-up", mono=mono_now)
    else:
        touch_last = mono_now
        fp_active = True
        if not active:
            start_rec(wall_now, mono=mono_now)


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
    try:
        lock = acquire_lock(LOCK)
    except OSError as e:
        print("[talk_ptt] failed to open lockfile %s: %s" % (LOCK, e), file=sys.stderr, flush=True)
        sys.exit(1)
    if lock is None:
        print("[talk_ptt] another instance holds %s — exiting" % LOCK, flush=True)
        sys.exit(0)

    nodes = {}
    reset_stop_flag()
    install_signal_handlers()
    try:
        os.makedirs(TALK_DIR, exist_ok=True)

        for path in (TS_NODE, FP_NODE):
            try:
                nodes[path] = open_node(path)
            except OSError:
                pass

        append_talk_jsonl({"ts": time.time(), "type": "init",
                           "nodes": list(nodes), "gap": GAP})

        while not _STOP_REQUESTED:
            now = time.time()
            mono = time.monotonic()
            for path, f in nodes.items():
                if _STOP_REQUESTED:
                    break
                ev = read_ev(f)
                while ev is not None and not _STOP_REQUESTED:
                    handle_event(path, ev, now=now, mono=mono)
                    ev = read_ev(f)
            if _STOP_REQUESTED:
                break
            # enforce hard MAX_DUR cap, or release when not held by touchscreen and fp silent past GAP
            check_timeouts()
            if not _STOP_REQUESTED:
                time.sleep(0.05)
    finally:
        try:
            if active or rec_proc is not None:
                stop_rec(time.time(), "shutdown", mono=time.monotonic())
        finally:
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


if __name__ == "__main__":
    main()
