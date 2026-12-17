"""deck_common.py - shared stdlib-only helpers for ghost-deck daemons."""
import json
import os
import struct
import time

EVT = struct.Struct("<qqHHi")  # sec usec type code value (arm64, 24 bytes)


def open_node(path):
    """Open an input event device node non-blocking and unbuffered."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    return os.fdopen(fd, "rb", buffering=0)


def read_ev(f):
    """Read a single arm64 Linux input_event, returning (type, code, value) or None."""
    b = f.read(EVT.size)
    if not b or len(b) < EVT.size:
        return None
    sec, usec, typ, code, val = EVT.unpack(b)
    return (typ, code, val)


def emit(fh, rec):
    """Write a timestamped JSONL record to fh and flush immediately."""
    rec["ts"] = rec.get("ts", time.time())
    fh.write(json.dumps(rec, sort_keys=True) + "\n")
    fh.flush()
