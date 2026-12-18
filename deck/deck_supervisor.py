#!/usr/bin/env python3
# deck_supervisor.py — relaunch any dead deck daemon within ~20s.
# Verifies REAL interpreter processes via /proc/*/cmdline so boot sh -c
# wrappers can never mask a dead daemon (v1 sh bug, live-verified 2026-11-28).
import os, subprocess, sys, time
import urllib.request

DECK = "/root/deck"
LOG_DIR = os.path.join(DECK, "logs")
LOG = os.path.join(LOG_DIR, "deck.log")


def open_log(log_path=None):
    """Safely open the supervisor log for appending.

    Creates the parent directory with mode 0700 if missing and rejects
    symlinked log directories or symlinked/non-regular log paths.
    """
    path = LOG if log_path is None else log_path
    log_dir = os.path.dirname(path)
    if log_dir:
        if os.path.islink(log_dir):
            raise PermissionError("Refusing symlinked log directory: %s" % log_dir)
        if not os.path.exists(log_dir):
            os.makedirs(log_dir, mode=0o700, exist_ok=True)
            os.chmod(log_dir, 0o700)
        if os.path.islink(log_dir) or not os.path.isdir(log_dir):
            raise PermissionError("Refusing non-directory log path: %s" % log_dir)

    if os.path.islink(path):
        raise PermissionError("Refusing symlinked log path: %s" % path)
    if os.path.exists(path) and not os.path.isfile(path):
        raise PermissionError("Refusing non-regular log path: %s" % path)

    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    return os.fdopen(fd, "a")


def sntp_enabled():
    """Return True only when explicit opt-in DECK_ENABLE_SNTP=1 is set."""
    return os.environ.get("DECK_ENABLE_SNTP", "").strip() == "1"


def sntp():
    """Best-effort clock discipline: correct system time if >2s off.

    Disabled by default to preserve offline-first operation; requires DECK_ENABLE_SNTP=1.
    """
    if not sntp_enabled():
        return False
    import struct, socket
    s = None
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(5)
        s.sendto(b"\x1b" + 47 * b"\0", ("129.6.1.1", 123))
        d = s.recv(1024)
        t = struct.unpack("!11I", d[40:84])[10] - 2208988800
        if abs(t - time.time()) > 2:
            subprocess.call(["/bin/date", "-u", "-s", "@%d" % int(t)])
            with open_log() as lf:
                lf.write("[SUP] NTP step to %d\n" % int(t))
        return True
    except Exception:
        return False
    finally:
        if s is not None:
            try:
                s.close()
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
           "/root/deck/rf_watchdog.py"]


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


def supervise_once(now=None):
    global last_sntp, last_export_day
    for path in DAEMONS:
        if not alive(path):
            try:
                with open_log() as lf:
                    p = subprocess.Popen(
                        ["/usr/bin/python3", "-u", path],
                        stdout=lf, stderr=lf, stdin=subprocess.DEVNULL,
                        start_new_session=True)
                    lf.write("[SUP] relaunched %s pid=%d\n" % (path, p.pid))
            except OSError as exc:
                sys.stderr.write("[SUP] refusing unsafe log path %s: %s\n" % (LOG, exc))
                subprocess.Popen(
                    ["/usr/bin/python3", "-u", path],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL, start_new_session=True)
    if now is None:
        now = time.time()
    if sntp_enabled() and now - last_sntp > 1800:
        last_sntp = now
        sntp()
    day = time.strftime("%Y%m%d")
    if time.strftime("%H%M") < "0010" and last_export_day != day:
        last_export_day = day
        daily_export()


def main():
    while True:
        supervise_once()
        time.sleep(20)


if __name__ == "__main__":
    main()
