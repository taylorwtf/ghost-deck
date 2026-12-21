#!/usr/bin/python3
"""sensor_daemon.py - GHOST presence/motion/light logger.

Reads raw input events from /dev/input/event* (accel, gyro, light, mag, prox
as exposed by this silicon) and writes one JSONL tick per second to
/data/local/sensors.jsonl (chroot view; host path /data/local/linux/data/local/
sensors.jsonl so the Mac export can pull it). Single instance via flock.
"""
import errno
import fcntl
import json
import os
import select
import signal
import struct
import sys
import time

LOCK = "/root/deck/sensor_daemon.lock"
OUT = "/data/local/sensors.jsonl"
MAX_LOG_BYTES = int(os.environ.get("SENSOR_MAX_LOG_BYTES", str(10 * 1024 * 1024)))
LOG_BACKUPS = int(os.environ.get("SENSOR_LOG_BACKUPS", "1"))
TICK_INTERVAL = max(0.01, float(os.environ.get("SENSOR_TICK_INTERVAL", "1.0")))
MAX_EVENTS_PER_WAKE = max(1, int(os.environ.get("SENSOR_MAX_EVENTS_PER_WAKE", "4096")))

for _p in (os.path.dirname(os.path.abspath(__file__)), "/root/deck"):
    if _p and _p not in sys.path:
        sys.path.insert(0, _p)
from state_io import RotatingJsonlWriter


def open_log_writer(path=None, max_bytes=None, backup_count=None):
    return RotatingJsonlWriter(
        path or OUT,
        max_bytes=MAX_LOG_BYTES if max_bytes is None else max_bytes,
        backup_count=LOG_BACKUPS if backup_count is None else backup_count,
    )


def emit(writer, rec):
    if hasattr(writer, "write_record"):
        writer.write_record(rec)
    else:
        writer.write(json.dumps(rec, sort_keys=True) + "\n")
        writer.flush()


def input_map():
    """Map device name -> /dev/input/eventX from /proc/bus/input/devices."""
    m = {}
    cur = None
    with open("/proc/bus/input/devices") as fh:
        for line in fh:
            line = line.strip()
            if line.startswith("N: Name="):
                cur = line[8:].strip('"')
            elif line.startswith("H: Handlers=") and cur:
                for tok in line.split("=", 1)[1].split():
                    if tok.startswith("event"):
                        m[cur] = "/dev/input/" + tok
                        cur = None
    return m


EVT = struct.Struct("<qqHHi")  # sec usec type code value (arm64, 24 bytes)


def _read_ev_status(f):
    """Read one 24-byte evdev frame without blocking.

    Returns ``(event, eof)`` where ``event`` is ``(typ, code, val)`` or ``None``
    and ``eof`` is ``True`` only when the underlying stream returned ``b""``.
    """
    try:
        b = f.read(EVT.size)
    except BlockingIOError:
        return (None, False)
    except OSError as e:
        if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
            return (None, False)
        raise
    if b is None:
        return (None, False)
    if len(b) == 0:
        return (None, True)
    if len(b) < EVT.size:
        return (None, False)
    sec, usec, typ, code, val = EVT.unpack(b)
    return ((typ, code, val), False)


def read_ev(f):
    ev, _ = _read_ev_status(f)
    return ev


def open_node(path):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    return os.fdopen(fd, "rb", buffering=0)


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


def make_agg(labels):
    return {k: {"n": 0, "max_abs": 0.0, "last": None, "axes": {}} for k in labels}


def record_event(agg, label, typ, code, val):
    if typ not in (1, 3):  # EV_KEY / EV_ABS
        return
    a = agg[label]
    a["n"] += 1
    av = abs(val)
    if av > a["max_abs"]:
        a["max_abs"] = av
    a["last"] = val

    code_key = str(code)
    ax = a["axes"].get(code_key)
    if ax is None:
        ax = {"n": 0, "max_abs": 0.0, "last": None}
        a["axes"][code_key] = ax
    ax["n"] += 1
    if av > ax["max_abs"]:
        ax["max_abs"] = av
    ax["last"] = val


def build_and_reset_tick(agg, ts):
    rec = {"ts": ts, "type": "sensor_tick"}
    for label, a in agg.items():
        axes_out = {}
        for code_key, ax in a["axes"].items():
            axes_out[code_key] = {
                "n": ax["n"],
                "max_abs": round(ax["max_abs"], 1),
                "last": ax["last"],
            }
            ax["n"] = 0
            ax["max_abs"] = 0.0
        rec[label] = {
            "n": a["n"],
            "max_abs": round(a["max_abs"], 1),
            "last": a["last"],
            "axes": axes_out,
        }
        a["n"] = 0
        a["max_abs"] = 0.0
    return rec


def has_pending_events(agg):
    return any(a["n"] > 0 for a in agg.values())


def drain_node(f, agg, label, max_events=None):
    """Drain up to ``max_events`` queued evdev frames from a ready descriptor.

    Returns ``(drained_frames, closed_or_error)``.
    """
    cap = MAX_EVENTS_PER_WAKE if max_events is None else max(1, int(max_events))
    drained = 0
    for _ in range(cap):
        try:
            ev, eof = _read_ev_status(f)
        except OSError:
            return (drained, True)
        if ev is None:
            return (drained, eof)
        drained += 1
        typ, code, val = ev
        record_event(agg, label, typ, code, val)
    return (drained, False)


def run_loop(
    nodes,
    writer,
    *,
    stop_check=None,
    wake_fd=None,
    tick_interval=None,
    max_events_per_wake=None,
):
    """Select-driven evdev drain and periodic ``sensor_tick`` emission loop."""
    interval = TICK_INTERVAL if tick_interval is None else max(0.01, float(tick_interval))
    cap = MAX_EVENTS_PER_WAKE if max_events_per_wake is None else max(1, int(max_events_per_wake))
    should_stop = stop_check if stop_check is not None else (lambda: False)

    agg = make_agg(nodes.keys())
    fd_to_node = {f.fileno(): (label, f) for label, f in nodes.items()}
    next_emit = time.monotonic() + interval

    while not should_stop():
        timeout = max(0.0, next_emit - time.monotonic())
        rlist = list(fd_to_node.keys())
        if wake_fd is not None:
            rlist.append(wake_fd)
        try:
            ready, _, _ = select.select(rlist, [], [], timeout)
        except InterruptedError:
            continue
        except OSError as e:
            if e.errno == errno.EINTR:
                continue
            raise

        for rfd in ready:
            if wake_fd is not None and rfd == wake_fd:
                try:
                    os.read(wake_fd, 64)
                except OSError:
                    pass
                continue
            entry = fd_to_node.get(rfd)
            if entry is None:
                continue
            label, f = entry
            _, closed = drain_node(f, agg, label, max_events=cap)
            if closed:
                fd_to_node.pop(rfd, None)

        if should_stop():
            break

        mono_now = time.monotonic()
        if mono_now >= next_emit:
            emit(writer, build_and_reset_tick(agg, time.time()))
            next_emit = mono_now + interval

    if has_pending_events(agg):
        emit(writer, build_and_reset_tick(agg, time.time()))
    return agg


def main():
    try:
        lock = acquire_lock(LOCK)
    except OSError as e:
        print("[sensor_daemon] failed to open lockfile %s: %s" % (LOCK, e), file=sys.stderr, flush=True)
        sys.exit(1)
    if lock is None:
        print("[sensor_daemon] another instance holds %s — exiting" % LOCK, flush=True)
        sys.exit(0)

    nodes = {}
    writer = None
    wake_r = None
    wake_w = None
    prev_sigterm = None
    prev_sigint = None
    signals_installed = False

    try:
        stop_state = {"stop": False}
        wake_r, wake_w = os.pipe()
        os.set_blocking(wake_r, False)
        os.set_blocking(wake_w, False)

        def _handle_signal(_signum, _frame):
            stop_state["stop"] = True
            if wake_w is not None:
                try:
                    os.write(wake_w, b"\x00")
                except OSError:
                    pass

        prev_sigterm = signal.signal(signal.SIGTERM, _handle_signal)
        prev_sigint = signal.signal(signal.SIGINT, _handle_signal)
        signals_installed = True

        m = input_map()
        want = {"accel": ("accel",), "gyro": ("gyro",), "light": ("light", "als"),
                "mag": ("magn", "compass"), "prox": ("prox", "prs")}
        for name, path in m.items():
            n = name.lower()
            for label, keys in want.items():
                if label in nodes:
                    continue
                if any(k in n for k in keys):
                    try:
                        nodes[label] = open_node(path)
                    except OSError:
                        pass

        writer = open_log_writer()
        if not nodes:
            emit(writer, {"ts": time.time(), "type": "init",
                          "error": "no input nodes", "seen": list(m)})
            sys.exit(1)

        emit(writer, {"ts": time.time(), "type": "init",
                      "nodes": {k: v.name for k, v in nodes.items()}})

        run_loop(
            nodes,
            writer,
            stop_check=lambda: stop_state["stop"],
            wake_fd=wake_r,
            tick_interval=TICK_INTERVAL,
            max_events_per_wake=MAX_EVENTS_PER_WAKE,
        )
    finally:
        if signals_installed:
            try:
                signal.signal(signal.SIGTERM, prev_sigterm)
            except (ValueError, OSError):
                pass
            try:
                signal.signal(signal.SIGINT, prev_sigint)
            except (ValueError, OSError):
                pass
        for fd in (wake_r, wake_w):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
        if writer is not None:
            try:
                if hasattr(writer, "flush"):
                    writer.flush()
            except OSError:
                pass
            try:
                writer.close()
            except OSError:
                pass
        for f in nodes.values():
            try:
                f.close()
            except OSError:
                pass
        if lock is not None:
            try:
                lock.close()
            except OSError:
                pass


if __name__ == "__main__":
    main()
