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
import select

LOCK = "/root/deck/sensor_daemon.lock"
OUT = "/data/local/sensors.jsonl"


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
    if not b or len(b) < 24:
        return None
    sec, usec, typ, code, val = EVT.unpack(b)
    return (typ, code, val)


def open_node(path):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    return os.fdopen(fd, "rb", buffering=0)


def run_loop(nodes, out_path=None, stop_fd=None, on_wake=None):
    if out_path is None:
        out_path = OUT
    if not nodes:
        return
    agg = {k: {"n": 0, "max_abs": 0.0, "last": None} for k in nodes}
    fd_to_label = {f: label for label, f in nodes.items()}
    rlist = list(nodes.values())
    if stop_fd is not None:
        rlist.append(stop_fd)
    last_write = 0.0
    out_f = open(out_path, "a")
    try:
        while True:
            timeout = max(0.0, 1.0 - (time.time() - last_write))
            ready, _, _ = select.select(rlist, [], [], timeout)
            if stop_fd is not None and stop_fd in ready:
                break
            if on_wake is not None:
                on_wake()
            for f in ready:
                label = fd_to_label[f]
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
                line = json.dumps(rec) + "\n"
                try:
                    out_f.write(line)
                    out_f.flush()
                except OSError:
                    try:
                        out_f.close()
                    except OSError:
                        pass
                    out_f = open(out_path, "a")
                    out_f.write(line)
                    out_f.flush()
                last_write = now
    finally:
        try:
            out_f.close()
        except OSError:
            pass


def main():
    lock = open(LOCK, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit(0)
    lock.write(str(os.getpid()))
    lock.flush()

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
        with open(OUT, "a") as f:
            f.write(json.dumps({"ts": time.time(), "type": "init",
                                "error": "no input nodes", "seen": list(m)}) + "\n")
        sys.exit(1)

    with open(OUT, "a") as f:
        f.write(json.dumps({"ts": time.time(), "type": "init",
                            "nodes": {k: v.name for k, v in nodes.items()}}) + "\n")

    run_loop(nodes, out_path=OUT)


if __name__ == "__main__":
    main()