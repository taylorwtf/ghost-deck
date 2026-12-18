#!/usr/bin/env python3
# deck_supervisor.py — relaunch any dead deck daemon within ~20s.
# Verifies REAL interpreter processes via /proc/*/cmdline so boot sh -c
# wrappers can never mask a dead daemon (v1 sh bug, live-verified 2026-11-28).
import json, os, subprocess, time
import urllib.request

import deck_config

DECK = deck_config.DECK_DIR
LOG = deck_config.DATA_LOG
NTP_HOST = deck_config.NTP_HOST


def _log(msg):
    try:
        with open(LOG, "a") as lf:
            lf.write("[SUP] %s\n" % msg)
    except OSError:
        pass


def sntp():
    """Best-effort clock discipline: correct system time if >2s off."""
    import struct, socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(5)
        s.sendto(b"\x1b" + 47 * b"\0", (NTP_HOST, 123))
        d = s.recv(1024)
        t = struct.unpack("!11I", d[40:84])[10] - 2208988800
        if abs(t - time.time()) > 2:
            subprocess.call(["/bin/date", "-u", "-s", "@%d" % int(t)])
            _log("NTP step to %d" % int(t))
    except Exception:
        pass


def _read_deck_token():
    tok = os.environ.get("DECK_AUTH_TOKEN", "").strip()
    if tok:
        return tok
    tf = os.environ.get("DECK_TOKEN_FILE", os.path.join(DECK, "deck_token"))
    try:
        with open(tf, "r") as fh:
            return fh.read().strip()
    except Exception:
        return ""


def daily_export():
    try:
        headers = {"Content-Type": "application/json"}
        tok = _read_deck_token()
        if tok:
            headers["Authorization"] = "Bearer " + tok
        req = urllib.request.Request(
            "http://127.0.0.1:8400/api/action",
            data=b'{"action":"export"}',
            headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read()
        data = json.loads(raw.decode("utf-8", "replace"))
        if isinstance(data, dict) and data.get("ok") is True:
            if data.get("errors"):
                _log("daily_export partial errors: %s" % json.dumps(data.get("errors"))[:200])
            return True
        _log("daily_export failed: %s" % raw.decode("utf-8", "replace")[:200])
        return False
    except Exception as e:
        _log("daily_export error: %s" % e)
        return False


last_sntp = 0.0
last_export_day = None
last_export_attempt = None
EXPORT_RETRY_COOLDOWN = 60.0
DAEMONS = [
    os.path.join(DECK, "deck_server.py"),
    os.path.join(DECK, "rf_collector.py"),
    os.path.join(DECK, "lte", "lte_watch.py"),
    os.path.join(DECK, "lte_decode.py"),
    os.path.join(DECK, "rf_watchdog.py"),
]


def alive(path):
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open("/proc/%s/cmdline" % pid, "rb") as f:
                c = f.read().replace(b"\0", b" ").decode("utf8", "replace")
        except Exception:
            continue
        if c.startswith("/usr/bin/python3 -u %s" % path):
            return True
    return False


def maybe_daily_export(now=None):
    global last_export_day, last_export_attempt
    if now is None:
        now = time.time()
    day = time.strftime("%Y%m%d")
    if time.strftime("%H%M") < "0010" and last_export_day != day:
        if last_export_attempt is None or (now - last_export_attempt) >= EXPORT_RETRY_COOLDOWN:
            last_export_attempt = now
            if daily_export():
                last_export_day = day
                return True
    return False


def main():
    global last_sntp
    while True:
        for path in DAEMONS:
            if not alive(path):
                with open(LOG, "a") as lf:
                    p = subprocess.Popen(
                        ["/usr/bin/python3", "-u", path],
                        stdout=lf, stderr=lf, stdin=subprocess.DEVNULL,
                        start_new_session=True)
                    lf.write("[SUP] relaunched %s pid=%d\n" % (path, p.pid))
        now = time.time()
        if now - last_sntp > 1800:
            last_sntp = now
            sntp()
        maybe_daily_export(now)
        time.sleep(20)


if __name__ == "__main__":
    main()
