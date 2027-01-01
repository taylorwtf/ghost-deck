#!/usr/bin/env python3
"""deck_maintenance.py — isolated periodic maintenance worker for ghost-deck.

Runs network-bound periodic tasks (SNTP clock discipline and daily export)
in a dedicated process supervised by deck_supervisor.py so slow or broken
networks never stall local daemon supervision.
"""

import json
import math
import os
import signal
import socket
import struct
import subprocess
import sys
import time
import urllib.request

_DECK_DIR = os.path.dirname(os.path.abspath(__file__))
if _DECK_DIR not in sys.path:
    sys.path.insert(0, _DECK_DIR)

import heartbeat  # noqa: E402

DECK = os.environ.get("DECK_DIR", "/root/deck")
SNTP_DEFAULT_HOST = "129.6.1.1"
SNTP_DEFAULT_PORT = 123
SNTP_DEFAULT_TIMEOUT = 2.0
_NTP_EPOCH_OFFSET = 2208988800


def _parse_sntp_port(raw, default=SNTP_DEFAULT_PORT):
    if raw is None:
        return default
    try:
        port = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    if 1 <= port <= 65535:
        return port
    return default


def _parse_positive_timeout(raw, default):
    if raw is None:
        return default
    try:
        timeout = float(str(raw).strip())
    except (TypeError, ValueError):
        return default
    if math.isfinite(timeout) and timeout > 0:
        return timeout
    return default


def _parse_sntp_timeout(raw, default=SNTP_DEFAULT_TIMEOUT):
    return _parse_positive_timeout(raw, default=default)


SNTP_HOST = os.environ.get("DECK_SNTP_HOST", SNTP_DEFAULT_HOST).strip()
SNTP_PORT = _parse_sntp_port(os.environ.get("DECK_SNTP_PORT"), default=SNTP_DEFAULT_PORT)
SNTP_TIMEOUT = _parse_sntp_timeout(
    os.environ.get("DECK_SNTP_TIMEOUT"), default=SNTP_DEFAULT_TIMEOUT
)
SNTP_INTERVAL = _parse_positive_timeout(
    os.environ.get("DECK_SNTP_INTERVAL"), default=1800.0
)

EXPORT_URL = os.environ.get("DECK_EXPORT_URL", "http://127.0.0.1:8400/api/action")
EXPORT_TIMEOUT = _parse_positive_timeout(
    os.environ.get("DECK_EXPORT_TIMEOUT"), default=60.0
)
EXPORT_RETRY_COOLDOWN = _parse_positive_timeout(
    os.environ.get("DECK_EXPORT_RETRY_COOLDOWN"), default=60.0
)
CYCLE_INTERVAL = _parse_positive_timeout(
    os.environ.get("DECK_MAINT_INTERVAL"), default=30.0
)

last_sntp = 0.0
last_export_day = None
last_export_attempt = None
_STOP_REQUESTED = False


def _log(msg):
    print("[MAINT] %s" % msg, flush=True)


def sntp(log_fn=None):
    """Best-effort clock discipline: correct system time if >2s off."""
    def emit(msg):
        if log_fn is None:
            _log(msg)
        else:
            log_fn("[MAINT] %s" % msg)

    host = os.environ.get("DECK_SNTP_HOST", SNTP_HOST).strip()
    if not host:
        return False
    port = _parse_sntp_port(os.environ.get("DECK_SNTP_PORT"), default=SNTP_PORT)
    timeout = _parse_sntp_timeout(
        os.environ.get("DECK_SNTP_TIMEOUT"), default=SNTP_TIMEOUT
    )
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(timeout)
            s.sendto(b"\x1b" + 47 * b"\0", (host, port))
            d = s.recv(1024)
        if len(d) < 48:
            emit("NTP sync error: truncated packet (%d bytes)" % len(d))
            return False
        if d[1] == 0:
            emit("NTP sync error: invalid stratum 0")
            return False
        t = struct.unpack("!I", d[40:44])[0] - _NTP_EPOCH_OFFSET
        if t <= 0:
            emit("NTP sync error: invalid transmit timestamp (%d)" % t)
            return False
        if abs(t - time.time()) > 2:
            rc = subprocess.call(["/bin/date", "-u", "-s", "@%d" % int(t)])
            if rc == 0:
                emit("NTP step to %d" % int(t))
            else:
                emit("NTP step failed: /bin/date exited %d" % rc)
                return False
        return True
    except Exception as exc:
        emit("NTP sync error: %s" % exc)
        return False


def _read_deck_token():
    tok = os.environ.get("DECK_AUTH_TOKEN", "").strip()
    if tok:
        return tok
    tf = os.environ.get("DECK_TOKEN_FILE", os.path.join(DECK, "deck_token"))
    try:
        with open(tf, "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except Exception:
        return ""


def daily_export(log_fn=None):
    def emit(msg):
        if log_fn is None:
            _log(msg)
        else:
            log_fn("[MAINT] %s" % msg)

    try:
        headers = {"Content-Type": "application/json"}
        tok = _read_deck_token()
        if tok:
            headers["Authorization"] = "Bearer " + tok
        req = urllib.request.Request(
            EXPORT_URL,
            data=b'{"action":"export"}',
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=EXPORT_TIMEOUT) as resp:
            raw = resp.read()
        data = json.loads(raw.decode("utf-8", "replace"))
        if isinstance(data, dict) and data.get("ok") is True:
            errors = data.get("errors")
            if errors or data.get("complete") is False:
                emit("daily_export partial errors: %s" % json.dumps(errors or {})[:200])
                return False
            return True
        emit("daily_export failed: %s" % raw.decode("utf-8", "replace")[:200])
        return False
    except Exception as exc:
        emit("daily_export error: %s" % exc)
        return False


def maybe_daily_export(now=None, log_fn=None):
    """Trigger daily_export once per local calendar day during the 00:00-00:09 window."""
    global last_export_day, last_export_attempt
    if now is None:
        now = time.time()
    tm = time.localtime(now)
    day = time.strftime("%Y%m%d", tm)
    if time.strftime("%H%M", tm) < "0010" and last_export_day != day:
        if last_export_attempt is None or (now - last_export_attempt) >= EXPORT_RETRY_COOLDOWN:
            last_export_attempt = now
            if daily_export(log_fn=log_fn):
                last_export_day = day
                return True
    return False


def run_maintenance_cycle(now=None, log_fn=None, heartbeat_dir=None, expected_uid=None):
    """Run one periodic maintenance cycle (SNTP + daily export) with heartbeat updates."""
    global last_sntp
    ts = time.time() if now is None else float(now)
    heartbeat.touch_heartbeat(
        "deck_maintenance.py", hb_dir=heartbeat_dir, expected_uid=expected_uid, now=ts
    )
    sntp_ran = False
    if ts - last_sntp > SNTP_INTERVAL:
        last_sntp = ts
        sntp(log_fn=log_fn)
        sntp_ran = True
    exported = maybe_daily_export(ts, log_fn=log_fn)
    heartbeat.touch_heartbeat(
        "deck_maintenance.py", hb_dir=heartbeat_dir, expected_uid=expected_uid
    )
    return {"sntp_ran": sntp_ran, "exported": exported}


def _handle_stop(_signum, _frame):
    global _STOP_REQUESTED
    _STOP_REQUESTED = True


def main():
    global _STOP_REQUESTED
    _STOP_REQUESTED = False
    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)
    while not _STOP_REQUESTED:
        run_maintenance_cycle()
        heartbeat.sleep_with_heartbeat(
            "deck_maintenance.py",
            CYCLE_INTERVAL,
            interval=15.0,
            stop_check=lambda: _STOP_REQUESTED,
        )


if __name__ == "__main__":
    main()
