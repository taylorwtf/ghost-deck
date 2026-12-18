#!/usr/bin/env python3
# deck_supervisor.py — relaunch any dead deck daemon within ~20s.
# Verifies REAL interpreter processes via /proc/*/cmdline so boot sh -c
# wrappers can never mask a dead daemon (v1 sh bug, live-verified 2026-11-28).
import os, subprocess, time
import urllib.request

import deck_config

DECK = deck_config.DECK_DIR
LOG = deck_config.DATA_LOG
NTP_HOST = deck_config.NTP_HOST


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
            with open(LOG, "a") as lf:
                lf.write("[SUP] NTP step to %d\n" % int(t))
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
        urllib.request.urlopen(req, timeout=15).read()
    except Exception:
        pass


last_sntp = 0.0
last_export_day = None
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


def main():
    global last_sntp, last_export_day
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
        day = time.strftime("%Y%m%d")
        if time.strftime("%H%M") < "0010" and last_export_day != day:
            last_export_day = day
            daily_export()
        time.sleep(20)


if __name__ == "__main__":
    main()
