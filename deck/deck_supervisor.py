#!/usr/bin/env python3
# deck_supervisor.py — relaunch any dead deck daemon within ~20s.
# Verifies REAL interpreter processes via /proc/*/cmdline so boot sh -c
# wrappers can never mask a dead daemon (v1 sh bug, live-verified 2026-11-28).
import os, subprocess, time
import urllib.request

DECK = "/root/deck"
LOG = "/data/local/deck.log"


def sntp():
    """Best-effort clock discipline: correct system time if >2s off."""
    import struct, socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(5)
        s.sendto(b"\x1b" + 47 * b"\0", ("129.6.1.1", 123))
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
DAEMONS = ["/root/deck/deck_server.py", "/root/deck/rf_collector.py",
           "/root/deck/lte/lte_watch.py", "/root/deck/lte_decode.py",
           "/root/deck/rf_watchdog.py", "/root/deck/modem_log.py",
           "/root/deck/gnss_log.py", "/root/deck/sensor_daemon.py",
           "/root/deck/lab/capture_daemon.py"]


def alive(path, python_bin="/usr/bin/python3"):
    prefix = "%s -u %s" % (python_bin, path)
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open("/proc/%s/cmdline" % pid, "rb") as f:
                c = f.read().replace(b"\0", b" ").decode("utf8", "replace")
        except Exception:
            continue
        if c.startswith(prefix):
            return True
    return False


def supervise_once(daemons=None, log_path=None, python_bin="/usr/bin/python3"):
    """Ensure every daemon in daemons is running; relaunch any dead ones."""
    launched = []
    target_log = log_path or LOG
    for path in (daemons if daemons is not None else DAEMONS):
        if not alive(path, python_bin=python_bin):
            with open(target_log, "a") as lf:
                p = subprocess.Popen(
                    [python_bin, "-u", path],
                    stdout=lf, stderr=lf, stdin=subprocess.DEVNULL,
                    start_new_session=True)
                lf.write("[SUP] relaunched %s pid=%d\n" % (path, p.pid))
                launched.append((path, p.pid))
    return launched


def main():
    global last_sntp, last_export_day
    while True:
        supervise_once()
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
