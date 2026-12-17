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
import json
import fcntl
import select
import subprocess
import signal

LOCK = "/root/deck/talk_ptt.lock"
TALK_DIR = "/data/local/talk"
TALK_JSONL = "/data/local/talk.jsonl"
ALERTS = "/data/local/alerts.jsonl"
GAP = 1.5          # seconds of silence that count as release (fp source)
MAX_DUR = 60       # hard cap on a single recording
TINYCAP = "/system/bin/tinycap"
TRACKING_ID = 57   # ABS_MT_TRACKING_ID on goodix-ts (0x39)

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
n_events = 0
slots = set()
cur_slot = 0
touch_last = 0.0
active = False


def stop_rec(now, why):
    global rec_proc, rec_start, rec_path, n_events, active
    if rec_proc is None:
        active = False
        return
    try:
        rec_proc.send_signal(signal.SIGINT)
        rec_proc.wait(timeout=5)
    except Exception:
        try:
            rec_proc.kill()
        except Exception:
            pass
    dur = round(now - rec_start, 2) if rec_start else 0
    size = os.path.getsize(rec_path) if rec_path and os.path.exists(rec_path) else 0
    with open(TALK_JSONL, "a") as f:
        f.write(json.dumps({"ts": rec_start, "ts_end": now, "type": "talk",
                            "dur": dur, "events": n_events, "wav": rec_path,
                            "wav_bytes": size, "why": why}) + "\n")
    with open(ALERTS, "a") as f:
        f.write(json.dumps({"ts": now, "type": "talk",
                            "detail": "ptt release (%s) dur=%s wav=%s bytes=%s"
                            % (why, dur, rec_path, size)}) + "\n")
    rec_proc = None
    rec_start = None
    rec_path = None
    n_events = 0
    active = False


def start_rec(now):
    global rec_proc, rec_start, rec_path, n_events, active
    rec_start = now
    n_events = 0
    active = True
    rec_path = os.path.join(TALK_DIR, "talk_%d.wav" % int(now))
    rec_proc = subprocess.Popen(
        [TINYCAP, rec_path, "-D", "0", "-d", "8", "-c", "1", "-b", "16", "-r", "16000"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def run_loop(nodes, stop_fd=None, on_wake=None):
    global n_events, cur_slot, touch_last
    if not nodes:
        return
    fd_to_path = {f: path for path, f in nodes.items()}
    rlist = list(nodes.values())
    if stop_fd is not None:
        rlist.append(stop_fd)
    while True:
        if active and not slots:
            timeout = max(0.0, GAP - (time.time() - touch_last))
        else:
            timeout = None
        ready, _, _ = select.select(rlist, [], [], timeout)
        if stop_fd is not None and stop_fd in ready:
            break
        if on_wake is not None:
            on_wake()
        now = time.time()
        for f in ready:
            path = fd_to_path[f]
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
        # release: not held by touchscreen, and fp silent past GAP
        if active and not slots and (time.time() - touch_last) >= GAP:
            stop_rec(time.time(), "fp-gap")


def main():
    os.makedirs(TALK_DIR, exist_ok=True)

    lock = open(LOCK, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit(0)
    lock.write(str(os.getpid()))
    lock.flush()

    nodes = {}
    for path in ("/dev/input/event1", "/dev/input/event2"):
        try:
            nodes[path] = open_node(path)
        except OSError:
            pass

    with open(TALK_JSONL, "a") as f:
        f.write(json.dumps({"ts": time.time(), "type": "init",
                            "nodes": list(nodes), "gap": GAP}) + "\n")

    if not nodes:
        signal.pause()
        return

    run_loop(nodes)


if __name__ == "__main__":
    main()