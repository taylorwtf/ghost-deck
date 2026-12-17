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
import subprocess
import signal

_DECK_DIR = os.path.dirname(os.path.abspath(__file__))
if _DECK_DIR not in sys.path:
    sys.path.insert(0, _DECK_DIR)
import daemon_util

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
            rec_proc.wait(timeout=2)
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


def main():
    global n_events, cur_slot, touch_last
    lock = daemon_util.acquire_lock("talk_ptt")
    os.makedirs(TALK_DIR, exist_ok=True)
    should_stop = daemon_util.install_shutdown_handler(
        on_shutdown=lambda: stop_rec(time.time(), "shutdown") if active else None
    )

    nodes = {}
    for path in ("/dev/input/event1", "/dev/input/event2"):
        try:
            nodes[path] = open_node(path)
        except OSError:
            pass

    with open(TALK_JSONL, "a") as f:
        f.write(json.dumps({"ts": time.time(), "type": "init",
                            "nodes": list(nodes), "gap": GAP}) + "\n")

    while not should_stop():
        now = time.time()
        for path, f in nodes.items():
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
        # hard cap on recording duration
        if active and rec_start is not None and (time.time() - rec_start) >= MAX_DUR:
            stop_rec(time.time(), "max-dur")
        # release: not held by touchscreen, and fp silent past GAP
        if active and not slots and (time.time() - touch_last) >= GAP:
            stop_rec(time.time(), "fp-gap")
        time.sleep(0.05)

    if active:
        stop_rec(time.time(), "shutdown")
    return lock


if __name__ == "__main__":
    main()