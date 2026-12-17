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
import host_bridge_client

LOCK = "/root/deck/talk_ptt.lock"
TALK_DIR = "/data/local/talk"
TALK_JSONL = "/data/local/talk.jsonl"
ALERTS = "/data/local/alerts.jsonl"
GAP = 1.5          # seconds of silence that count as release (fp source)
MAX_DUR = 60       # hard cap on a single recording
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


rec_start = None
rec_path = None
n_events = 0
slots = set()
cur_slot = 0
touch_last = 0.0
active = False


def stop_rec(now, why):
    global rec_start, rec_path, n_events, active
    if not active:
        return {"ok": True, "status": "IDLE"}
    res = host_bridge_client.enqueue_action("ptt_stop", wait=True, timeout=8.0)
    dur = round(now - rec_start, 2) if rec_start else 0
    if rec_path and os.path.exists(rec_path):
        size = os.path.getsize(rec_path)
    else:
        size = int(res.get("wav_bytes") or 0) if res.get("ok") else 0

    if res.get("ok"):
        with open(TALK_JSONL, "a") as f:
            f.write(json.dumps({"ts": rec_start, "ts_end": now, "type": "talk",
                                "dur": dur, "events": n_events, "wav": rec_path,
                                "wav_bytes": size, "why": why}) + "\n")
        with open(ALERTS, "a") as f:
            f.write(json.dumps({"ts": now, "type": "talk",
                                "detail": "ptt release (%s) dur=%s wav=%s bytes=%s"
                                % (why, dur, rec_path, size)}) + "\n")
    else:
        with open(TALK_JSONL, "a") as f:
            f.write(json.dumps({"ts": now, "type": "standby", "status": "STANDBY",
                                "action": "ptt_stop", "why": why,
                                "reason": res.get("err", "host_bridge_unavailable")}) + "\n")
    rec_start = None
    rec_path = None
    n_events = 0
    active = False
    return res


def start_rec(now):
    global rec_start, rec_path, n_events, active
    os.makedirs(TALK_DIR, exist_ok=True)
    fname = "talk_%d.wav" % int(now)
    candidate_path = os.path.join(TALK_DIR, fname)
    res = host_bridge_client.enqueue_action(
        "ptt_start", {"filename": fname}, wait=True, timeout=5.0
    )
    if not res.get("ok"):
        active = False
        rec_start = None
        rec_path = None
        with open(TALK_JSONL, "a") as f:
            f.write(json.dumps({"ts": now, "type": "standby", "status": "STANDBY",
                                "action": "ptt_start",
                                "reason": res.get("err", "host_bridge_unavailable")}) + "\n")
        return res
    rec_start = now
    rec_path = candidate_path
    n_events = 0
    active = True
    return res


def main():
    global n_events, cur_slot, touch_last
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
                            "nodes": list(nodes), "gap": GAP,
                            "source": "host_bridge"}) + "\n")

    while True:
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
        # release: not held by touchscreen, and fp silent past GAP
        if active and not slots and (time.time() - touch_last) >= GAP:
            stop_rec(time.time(), "fp-gap")
        if active and rec_start and (time.time() - rec_start) >= MAX_DUR:
            stop_rec(time.time(), "max-dur")
        time.sleep(0.05)


if __name__ == "__main__":
    main()