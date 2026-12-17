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

LOCK = "/root/deck/sensor_daemon.lock"
OUT = "/data/local/sensors.jsonl"
INPUT_DEVICES = "/proc/bus/input/devices"
RETRY_S = 30

WANT = {"accel": ("accel",), "gyro": ("gyro",), "light": ("light", "als"),
        "mag": ("magn", "compass"), "prox": ("prox", "prs")}


def input_map(path=INPUT_DEVICES):
    """Map device name -> /dev/input/eventX from /proc/bus/input/devices."""
    m = {}
    cur = None
    try:
        with open(path) as fh:
            for line in fh:
                line = line.strip()
                if line.startswith("N: Name="):
                    cur = line[8:].strip('"')
                elif line.startswith("H: Handlers=") and cur:
                    for tok in line.split("=", 1)[1].split():
                        if tok.startswith("event"):
                            m[cur] = "/dev/input/" + tok
                            cur = None
    except OSError:
        return {}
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


def discover_nodes(path=INPUT_DEVICES):
    m = input_map(path)
    nodes = {}
    for name, dev_path in m.items():
        n = name.lower()
        for label, keys in WANT.items():
            if label in nodes:
                continue
            if any(k in n for k in keys):
                try:
                    nodes[label] = open_node(dev_path)
                except OSError:
                    pass
    return nodes, m


def main():
    lock = open(LOCK, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit(0)
    lock.write(str(os.getpid()))
    lock.flush()

    nodes, m = discover_nodes(INPUT_DEVICES)
    standby_logged = False
    while not nodes:
        if not standby_logged:
            with open(OUT, "a") as f:
                f.write(json.dumps({"ts": time.time(), "type": "init",
                                    "status": "STANDBY",
                                    "reason": "no input nodes",
                                    "seen": list(m)}) + "\n")
            standby_logged = True
        time.sleep(RETRY_S)
        nodes, m = discover_nodes(INPUT_DEVICES)

    with open(OUT, "a") as f:
        f.write(json.dumps({"ts": time.time(), "type": "init",
                            "nodes": {k: v.name for k, v in nodes.items()}}) + "\n")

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
            with open(OUT, "a") as f:
                f.write(json.dumps(rec) + "\n")
            last_write = now
        time.sleep(0.25)


if __name__ == "__main__":
    main()