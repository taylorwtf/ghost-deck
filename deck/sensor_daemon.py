#!/usr/bin/python3
"""sensor_daemon.py - GHOST presence/motion/light logger.

Reads raw input events from /dev/input/event* (accel, gyro, light, mag, prox
as exposed by this silicon) and writes one JSONL tick per second to
/data/local/sensors.jsonl (chroot view; host path /data/local/linux/data/local/
sensors.jsonl so the Mac export can pull it). Single instance via flock.
"""
import errno
import os
import select
import sys
import struct
import time
import json
import fcntl

LOCK = "/root/deck/sensor_daemon.lock"
OUT = "/data/local/sensors.jsonl"
MAX_LOG_BYTES = int(os.environ.get("SENSOR_MAX_LOG_BYTES", str(10 * 1024 * 1024)))
LOG_BACKUPS = int(os.environ.get("SENSOR_LOG_BACKUPS", "1"))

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


def read_ev(f):
    b = f.read(24)
    if not b or len(b) < 24:
        return None
    sec, usec, typ, code, val = EVT.unpack(b)
    return (typ, code, val)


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


def run_sensor_loop(nodes, writer, window_s=1.0):
    if not nodes:
        return
    fd_to_label = {f: label for label, f in nodes.items()}
    watch = list(nodes.values())
    agg = {k: {"n": 0, "max_abs": 0.0, "last": None} for k in nodes}
    window_start = None
    while True:
        if window_start is None:
            timeout = None
        else:
            timeout = max(0.0, window_s - (time.time() - window_start))
        try:
            ready, _, _ = select.select(watch, [], [], timeout)
        except InterruptedError:
            continue
        now = time.time()
        for f in ready:
            label = fd_to_label[f]
            a = agg[label]
            for _ in range(64):
                ev = read_ev(f)
                if ev is None:
                    break
                typ, code, val = ev
                if typ in (1, 3):  # EV_KEY / EV_ABS
                    a["n"] += 1
                    av = abs(val)
                    if av > a["max_abs"]:
                        a["max_abs"] = av
                    a["last"] = val
                    if window_start is None:
                        window_start = now
        if window_start is not None and (now - window_start) >= window_s:
            if any(a["n"] > 0 for a in agg.values()):
                rec = {"ts": now, "type": "sensor_tick"}
                for label, a in agg.items():
                    rec[label] = {"n": a["n"], "max_abs": round(a["max_abs"], 1),
                                  "last": a["last"]}
                    a["n"] = 0
                    a["max_abs"] = 0.0
                emit(writer, rec)
            window_start = None


def main():
    try:
        lock = acquire_lock(LOCK)
    except OSError as e:
        print("[sensor_daemon] failed to open lockfile %s: %s" % (LOCK, e), file=sys.stderr, flush=True)
        sys.exit(1)
    if lock is None:
        print("[sensor_daemon] another instance holds %s — exiting" % LOCK, flush=True)
        sys.exit(0)

    m = input_map()
    want = {"accel": ("accel",), "gyro": ("gyro",), "light": ("light", "als"),
            "mag": ("magn", "compass"), "prox": ("prox", "prs")}
    nodes = {}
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
        writer.close()
        sys.exit(1)

    emit(writer, {"ts": time.time(), "type": "init",
                  "nodes": {k: v.name for k, v in nodes.items()}})

    run_sensor_loop(nodes, writer)


if __name__ == "__main__":
    main()
