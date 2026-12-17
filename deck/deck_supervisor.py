#!/usr/bin/env python3
# deck_supervisor.py — relaunch any dead deck daemon within ~20s.
# Verifies REAL interpreter processes via /proc/*/cmdline so boot sh -c
# wrappers can never mask a dead daemon (v1 sh bug, live-verified 2026-11-28).
import os, stat, subprocess, sys, time
import urllib.request

DECK = "/root/deck"
LOG = os.environ.get("DECK_LOG", "/root/deck/logs/deck.log")


def open_trusted_log(log_path=None, expected_uid=0):
    """Open log_path safely with O_NOFOLLOW and verify parent dir + fd ownership/mode."""
    path = log_path or LOG
    if not path:
        raise ValueError("empty log path")
    parent = os.path.dirname(path)
    if not parent:
        raise ValueError("empty log parent directory")

    try:
        st_dir = os.lstat(parent)
    except FileNotFoundError:
        os.makedirs(parent, mode=0o700, exist_ok=True)
        st_dir = os.lstat(parent)
        if stat.S_ISDIR(st_dir.st_mode) and not stat.S_ISLNK(st_dir.st_mode) and st_dir.st_uid == expected_uid:
            os.chmod(parent, 0o700)
            st_dir = os.lstat(parent)

    if stat.S_ISLNK(st_dir.st_mode):
        raise PermissionError("log parent %s is a symlink" % parent)
    if not stat.S_ISDIR(st_dir.st_mode):
        raise PermissionError("log parent %s is not a directory" % parent)
    if st_dir.st_uid != expected_uid:
        raise PermissionError("log parent %s owned by uid %d (expected %d)" % (parent, st_dir.st_uid, expected_uid))
    if (stat.S_IMODE(st_dir.st_mode) & 0o022) != 0:
        raise PermissionError("log parent %s has unsafe mode %o" % (parent, stat.S_IMODE(st_dir.st_mode)))

    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    try:
        st_file = os.fstat(fd)
        if not stat.S_ISREG(st_file.st_mode):
            raise PermissionError("log %s is not a regular file" % path)
        if st_file.st_uid != expected_uid:
            raise PermissionError("log %s owned by uid %d (expected %d)" % (path, st_file.st_uid, expected_uid))
        if (stat.S_IMODE(st_file.st_mode) & 0o022) != 0:
            raise PermissionError("log %s has unsafe mode %o" % (path, stat.S_IMODE(st_file.st_mode)))
    except Exception:
        os.close(fd)
        raise

    return os.fdopen(fd, "a", encoding="utf-8")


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
            msg = "[SUP] NTP step to %d\n" % int(t)
            try:
                with open_trusted_log() as lf:
                    lf.write(msg)
            except Exception as exc:
                sys.stderr.write("[SUP] REFUSED log %s: %s\n" % (LOG, exc))
                sys.stderr.write(msg)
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


def run_once(expected_uid=0):
    global last_sntp, last_export_day
    for path in DAEMONS:
        if not alive(path):
            lf = None
            try:
                lf = open_trusted_log(expected_uid=expected_uid)
            except Exception as exc:
                sys.stderr.write("[SUP] REFUSED log %s: %s\n" % (LOG, exc))
            if lf is not None:
                with lf:
                    p = subprocess.Popen(
                        ["/usr/bin/python3", "-u", path],
                        stdout=lf, stderr=lf, stdin=subprocess.DEVNULL,
                        start_new_session=True)
                    lf.write("[SUP] relaunched %s pid=%d\n" % (path, p.pid))
            else:
                p = subprocess.Popen(
                    ["/usr/bin/python3", "-u", path],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL, start_new_session=True)
                sys.stderr.write("[SUP] relaunched %s pid=%d\n" % (path, p.pid))
    now = time.time()
    if now - last_sntp > 1800:
        last_sntp = now
        sntp()
    day = time.strftime("%Y%m%d")
    if time.strftime("%H%M") < "0010" and last_export_day != day:
        last_export_day = day
        daily_export()


def main_loop():
    while True:
        run_once()
        time.sleep(20)


if __name__ == "__main__":
    main_loop()
