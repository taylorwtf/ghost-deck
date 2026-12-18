#!/usr/bin/env python3
# deck_supervisor.py — relaunch any dead deck daemon within ~20s.
# Verifies REAL interpreter processes via /proc/*/cmdline so boot sh -c
# wrappers can never mask a dead daemon (v1 sh bug, live-verified 2026-11-28).
import json, os, shutil, subprocess, sys, time
import urllib.request

DECK = os.environ.get("DECK_DIR", "/root/deck")
LOG_DIR = os.environ.get("DECK_LOG_DIR", os.path.join(DECK, "logs"))
LOG = os.environ.get("DECK_LOG_FILE", os.path.join(LOG_DIR, "deck.log"))
KMSG = os.environ.get("DECK_KMSG", "/dev/kmsg")
LOG_MAX_BYTES = int(os.environ.get("DECK_LOG_MAX_BYTES", str(2 * 1024 * 1024)))
LOG_MAX_BACKUPS = int(os.environ.get("DECK_LOG_MAX_BACKUPS", "3"))


def ensure_log_dir(log_path=None):
    """Ensure the parent log directory exists with mode 0700 and refuse symlinks."""
    path = log_path or LOG
    log_dir = os.path.dirname(path)
    if log_dir:
        if os.path.islink(log_dir):
            raise OSError("log directory is a symlink: %s" % log_dir)
        if not os.path.exists(log_dir):
            os.makedirs(log_dir, mode=0o700, exist_ok=True)
            os.chmod(log_dir, 0o700)
        elif not os.path.isdir(log_dir):
            raise OSError("log directory is not a directory: %s" % log_dir)
    if os.path.islink(path):
        raise OSError("log file is a symlink: %s" % path)
    return path


def rotate_log(log_path=None, max_bytes=None, max_backups=None):
    """Copy-truncate rotation so open daemon append FDs keep writing to the same inode."""
    path = log_path or LOG
    limit = LOG_MAX_BYTES if max_bytes is None else max_bytes
    backups = LOG_MAX_BACKUPS if max_backups is None else max_backups

    if limit <= 0 or os.path.islink(path) or not os.path.isfile(path):
        return False

    try:
        size = os.path.getsize(path)
    except OSError:
        return False

    if size < limit:
        return False

    if backups > 0:
        oldest = "%s.%d" % (path, backups)
        if os.path.lexists(oldest):
            os.unlink(oldest)
        for i in range(backups - 1, 0, -1):
            src = "%s.%d" % (path, i)
            dst = "%s.%d" % (path, i + 1)
            if os.path.isfile(src) and not os.path.islink(src):
                if os.path.lexists(dst):
                    os.unlink(dst)
                os.replace(src, dst)
        first = "%s.1" % path
        if os.path.lexists(first):
            os.unlink(first)
        shutil.copyfile(path, first)
        try:
            os.chmod(first, 0o600)
        except OSError:
            pass

    os.truncate(path, 0)
    return True


def kmsg_fallback(msg, kmsg_path=None):
    """Best-effort fallback to /dev/kmsg (tagged [ghost-deck]), then stderr."""
    target = KMSG if kmsg_path is None else kmsg_path
    text = msg.rstrip("\n")
    if target:
        try:
            with open(target, "a", encoding="utf-8") as kf:
                kf.write("[ghost-deck] %s\n" % text)
                kf.flush()
            return True
        except OSError:
            pass
    try:
        sys.stderr.write("%s\n" % text)
        sys.stderr.flush()
    except OSError:
        pass
    return False


def write_log(msg, log_path=None, max_bytes=None, max_backups=None, kmsg_path=None):
    """Append and flush a supervisor log line with copy-truncate rotation and kmsg/stderr fallback."""
    line = msg if msg.endswith("\n") else msg + "\n"
    try:
        path = ensure_log_dir(log_path)
        rotate_log(path, max_bytes=max_bytes, max_backups=max_backups)
        with open(path, "a", encoding="utf-8") as lf:
            lf.write(line)
            lf.flush()
            try:
                os.fsync(lf.fileno())
            except OSError:
                pass
        return True
    except OSError:
        kmsg_fallback(msg, kmsg_path=kmsg_path)
        return False


def open_daemon_log(log_path=None, max_bytes=None, max_backups=None, kmsg_path=None):
    """Open the unified log file for a spawned daemon, or fall back gracefully."""
    try:
        path = ensure_log_dir(log_path)
        rotate_log(path, max_bytes=max_bytes, max_backups=max_backups)
        return open(path, "a", encoding="utf-8")
    except OSError as exc:
        kmsg_fallback("[SUP] failed to open log %s: %s" % (log_path or LOG, exc), kmsg_path=kmsg_path)
        return None


def _log(msg):
    write_log("[SUP] %s" % msg)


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
DAEMONS = ["/root/deck/deck_server.py", "/root/deck/rf_collector.py",
           "/root/deck/lte/lte_watch.py", "/root/deck/lte_decode.py",
           "/root/deck/rf_watchdog.py", "/root/deck/usb_pull.py",
           "/root/deck/modem_log.py", "/root/deck/gnss_log.py"]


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
        try:
            rotate_log()
        except OSError:
            pass
        for path in DAEMONS:
            if not alive(path):
                lf = open_daemon_log()
                try:
                    out = lf if lf is not None else subprocess.DEVNULL
                    p = subprocess.Popen(
                        ["/usr/bin/python3", "-u", path],
                        stdout=out, stderr=out, stdin=subprocess.DEVNULL,
                        start_new_session=True)
                finally:
                    if lf is not None:
                        lf.close()
                write_log("[SUP] relaunched %s pid=%d" % (path, p.pid))
        now = time.time()
        if now - last_sntp > 1800:
            last_sntp = now
            sntp()
        maybe_daily_export(now)
        time.sleep(20)


if __name__ == "__main__":
    main()
