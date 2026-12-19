#!/usr/bin/python3
"""sensor_daemon.py - GHOST presence/motion/light logger.

Reads raw input events from /dev/input/event* (accel, gyro, light, mag, prox
as exposed by this silicon) and writes one JSONL tick per second to
/data/local/sensors.jsonl (chroot view; host path /data/local/linux/data/local/
sensors.jsonl so the Mac export can pull it). Single instance via flock.
"""
import os
import sys
import struct
import time
import json
import fcntl

try:
    from deck import safe_io
except ImportError:
    import safe_io

LOCK = "/root/deck/sensor_daemon.lock"
OUT = "/data/local/sensors.jsonl"


def acquire_lock(lock_path=None):
    path = LOCK if lock_path is None else lock_path
    return safe_io.open_nofollow_lock(path, mode=0o600, create_parent=True)


def append_record(path, rec):
    with safe_io.open_nofollow_append(path) as f:
        f.write(json.dumps(rec) + "\n")


def input_map():
    """Map device name -> /dev/input/eventX from /proc/bus/input/devices."""
    m = {}
    cur = None
    for line in open("/proc/bus/input/devices"):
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
    if len(b) < 24:
        return None
    sec, usec, typ, code, val = EVT.unpack(b)
    return (typ, code, val)


def open_node(path):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    return os.fdopen(fd, "rb", buffering=0)


def main():
    try:
        lock = acquire_lock(LOCK)
    except OSError as e:
        print("[sensor_daemon] failed to open lockfile %s: %s" % (LOCK, e),
              file=sys.stderr, flush=True)
        sys.exit(1)
    if lock is None:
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

    if not nodes:
        try:
            append_record(OUT, {"ts": time.time(), "type": "init",
                                "error": "no input nodes", "seen": list(m)})
        except OSError as e:
            print("[sensor_daemon] failed to write %s: %s" % (OUT, e),
                  file=sys.stderr, flush=True)
        sys.exit(1)

    try:
        append_record(OUT, {"ts": time.time(), "type": "init",
                            "nodes": {k: v.name for k, v in nodes.items()}})
    except OSError as e:
        print("[sensor_daemon] failed to write %s: %s" % (OUT, e),
              file=sys.stderr, flush=True)
        sys.exit(1)

    agg = {k: {"n": 0, "max_abs": 0.0, "last": None} for k in nodes}
    last_write = 0.0
    while True:
        for label, f in nodes.items():
            for _ in range(64):
                ev = read_ev(f)
                if ev is None:
                    break
                typ, code, val = ev
                if typ in (1, 3):  # EV_KEY / EV_ABS
                    a = agg[label]
                    a["n"] += 1
                    av = abs(val)
                    if av > a["max_abs"]:
                        a["max_abs"] = av
                    a["last"] = val
        now = time.time()
        if now - last_write >= 1.0:
            rec = {"ts": now, "type": "sensor_tick"}
            for label, a in agg.items():
                rec[label] = {"n": a["n"], "max_abs": round(a["max_abs"], 1),
                              "last": a["last"]}
                a["n"] = 0
                a["max_abs"] = 0.0
            try:
                append_record(OUT, rec)
            except OSError as e:
                print("[sensor_daemon] failed to write %s: %s" % (OUT, e),
                      file=sys.stderr, flush=True)
            last_write = now
        time.sleep(0.25)


if __name__ == "__main__":
    main()