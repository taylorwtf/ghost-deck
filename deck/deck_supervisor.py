#!/usr/bin/env python3
# deck_supervisor.py — relaunch any dead deck daemon within ~20s.
# Verifies REAL interpreter processes via /proc/*/cmdline so boot sh -c
# wrappers can never mask a dead daemon (v1 sh bug, live-verified 2026-11-28).
import errno
import json, os, subprocess, sys, time
import urllib.request

DECK = os.environ.get("DECK_DIR", "/root/deck")
LOG_DIR = os.environ.get("DECK_LOG_DIR", os.path.join(DECK, "logs"))
LOG = os.environ.get("DECK_LOG_FILE", os.path.join(LOG_DIR, "deck.log"))
KMSG = os.environ.get("DECK_KMSG", "/dev/kmsg")
PYTHON_BIN = "/usr/bin/python3"
LOG_MAX_BYTES = int(os.environ.get("DECK_LOG_MAX_BYTES", str(2 * 1024 * 1024)))
LOG_MAX_BACKUPS = int(os.environ.get("DECK_LOG_MAX_BACKUPS", "3"))
LOG_BACKUPS = LOG_MAX_BACKUPS
TICK_INTERVAL = 20
BACKOFF_INITIAL = 20
BACKOFF_MAX = 300
STABILITY_WINDOW = 120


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


def rotate_log(log_path=None, max_bytes=None, max_backups=None, backups=None):
    """Copy-truncate rotation so open daemon append FDs keep writing to the same inode.

    Preserves the active log inode so open O_APPEND file descriptors held by
    running daemons continue writing to the truncated file without leaking
    unlinked disk space. Keeps at most `max_backups` archive files (.1 .. .N).
    Refuses symlinks and non-regular files.
    """
    path = log_path or LOG
    limit = LOG_MAX_BYTES if max_bytes is None else max_bytes
    if max_backups is None and backups is not None:
        n_backups = backups
    else:
        n_backups = LOG_MAX_BACKUPS if max_backups is None else max_backups

    if not path or limit <= 0 or n_backups < 0:
        return False
    if os.path.islink(path) or not os.path.isfile(path):
        return False

    try:
        size = os.path.getsize(path)
    except OSError:
        return False

    if size < limit:
        return False

    for idx in range(1, n_backups + 1):
        arch = "%s.%d" % (path, idx)
        if os.path.islink(arch) or (os.path.exists(arch) and not os.path.isfile(arch)):
            return False

    try:
        if n_backups > 0:
            oldest = "%s.%d" % (path, n_backups)
            if os.path.lexists(oldest):
                os.unlink(oldest)
            for idx in range(n_backups - 1, 0, -1):
                src = "%s.%d" % (path, idx)
                dst = "%s.%d" % (path, idx + 1)
                if os.path.exists(src):
                    os.replace(src, dst)

            dst1 = "%s.1" % path
            flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            dst_fd = os.open(dst1, flags, 0o600)
            try:
                with open(path, "rb") as src_f, os.fdopen(dst_fd, "wb") as dst_f:
                    dst_fd = -1
                    while True:
                        chunk = src_f.read(65536)
                        if not chunk:
                            break
                        dst_f.write(chunk)
            finally:
                if dst_fd >= 0:
                    os.close(dst_fd)
            try:
                os.chmod(dst1, 0o600)
            except OSError:
                pass

        os.truncate(path, 0)
        return True
    except OSError:
        return False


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
           "/root/deck/rf_watchdog.py"]


def alive(path, python_bin=PYTHON_BIN):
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


class Supervisor:
    def __init__(
        self,
        daemons=None,
        log_path=None,
        max_bytes=None,
        backups=None,
        python_bin=PYTHON_BIN,
        backoff_initial=BACKOFF_INITIAL,
        backoff_max=BACKOFF_MAX,
        stability_window=STABILITY_WINDOW,
        clock=time.monotonic,
        alive_fn=None,
    ):
        self.daemons = list(DAEMONS if daemons is None else daemons)
        self.log_path = LOG if log_path is None else log_path
        self.max_bytes = LOG_MAX_BYTES if max_bytes is None else max_bytes
        self.backups = LOG_MAX_BACKUPS if backups is None else backups
        self.python_bin = python_bin
        self.backoff_initial = backoff_initial
        self.backoff_max = backoff_max
        self.stability_window = stability_window
        self.clock = clock
        self.alive_fn = alive_fn or (lambda p: alive(p, python_bin=self.python_bin))
        self.procs = {}
        self.state = {}

    def reap_children(self):
        reaped = 0
        for path, proc in list(self.procs.items()):
            if proc.poll() is not None:
                self.procs.pop(path, None)
                reaped += 1
        while True:
            try:
                pid, _ = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                break
            except OSError as exc:
                if exc.errno == errno.ECHILD:
                    break
                break
            if pid <= 0:
                break
            reaped += 1
        return reaped

    def is_alive(self, path):
        proc = self.procs.get(path)
        if proc is not None and proc.poll() is None:
            return True
        return self.alive_fn(path)

    def _backoff_delay(self, failures):
        return min(self.backoff_max, self.backoff_initial * (2 ** (failures - 1)))

    def step(self):
        now = self.clock()
        self.reap_children()
        rotate_log(self.log_path, max_bytes=self.max_bytes, max_backups=self.backups)
        launched = []

        for path in self.daemons:
            st = self.state.setdefault(
                path, {"running_since": None, "failures": 0, "next_retry_at": 0.0}
            )
            if self.is_alive(path):
                if st["running_since"] is None:
                    st["running_since"] = now
                elif now - st["running_since"] >= self.stability_window:
                    st["failures"] = 0
                    st["next_retry_at"] = 0.0
                continue

            if st["running_since"] is not None:
                uptime = now - st["running_since"]
                st["running_since"] = None
                if uptime >= self.stability_window:
                    st["failures"] = 0
                    st["next_retry_at"] = 0.0
                else:
                    st["failures"] += 1
                    st["next_retry_at"] = now + self._backoff_delay(st["failures"])

            if now < st["next_retry_at"]:
                continue

            lf = open_daemon_log(
                log_path=self.log_path,
                max_bytes=self.max_bytes,
                max_backups=self.backups,
            )
            try:
                out = lf if lf is not None else subprocess.DEVNULL
                p = subprocess.Popen(
                    [self.python_bin, "-u", path],
                    stdout=out, stderr=out, stdin=subprocess.DEVNULL,
                    start_new_session=True)
                self.procs[path] = p
                st["running_since"] = now
                launched.append((path, p.pid))
            except OSError:
                st["failures"] += 1
                st["next_retry_at"] = now + self._backoff_delay(st["failures"])
                continue
            finally:
                if lf is not None:
                    lf.close()
            write_log(
                "[SUP] relaunched %s pid=%d" % (path, p.pid),
                log_path=self.log_path,
                max_bytes=self.max_bytes,
                max_backups=self.backups,
            )

        return launched


def main():
    global last_sntp
    sup = Supervisor()
    while True:
        sup.step()
        now = time.time()
        if now - last_sntp > 1800:
            last_sntp = now
            sntp()
        maybe_daily_export(now)
        time.sleep(TICK_INTERVAL)


if __name__ == "__main__":
    main()
