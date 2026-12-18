#!/usr/bin/env python3
# deck_supervisor.py — relaunch any dead deck daemon within ~20s.
# Verifies REAL interpreter processes via /proc/*/cmdline so boot sh -c
# wrappers can never mask a dead daemon (v1 sh bug, live-verified 2026-11-28).
import errno
import os, subprocess, time
import urllib.request

DECK = "/root/deck"
LOG = "/data/local/deck.log"
PYTHON_BIN = "/usr/bin/python3"
LOG_MAX_BYTES = int(os.environ.get("DECK_LOG_MAX_BYTES", 5 * 1024 * 1024))
LOG_BACKUPS = 2
TICK_INTERVAL = 20
BACKOFF_INITIAL = 20
BACKOFF_MAX = 300
STABILITY_WINDOW = 120


def rotate_log(log_path=LOG, max_bytes=LOG_MAX_BYTES, backups=LOG_BACKUPS):
    """Copy-truncate rotate log_path if its size reaches max_bytes.

    Preserves the active log inode so open O_APPEND file descriptors held by
    running daemons continue writing to the truncated file without leaking
    unlinked disk space. Keeps at most `backups` archive files (.1 .. .N).
    Refuses symlinks and non-regular files.
    """
    if not log_path or max_bytes <= 0 or backups < 1:
        return False
    if os.path.islink(log_path):
        return False
    if not os.path.exists(log_path) or not os.path.isfile(log_path):
        return False
    try:
        if os.path.getsize(log_path) < max_bytes:
            return False
    except OSError:
        return False

    for idx in range(1, backups + 1):
        arch = "%s.%d" % (log_path, idx)
        if os.path.islink(arch) or (os.path.exists(arch) and not os.path.isfile(arch)):
            return False

    try:
        for idx in range(backups - 1, 0, -1):
            src = "%s.%d" % (log_path, idx)
            dst = "%s.%d" % (log_path, idx + 1)
            if os.path.exists(src):
                os.replace(src, dst)

        dst1 = "%s.1" % log_path
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        dst_fd = os.open(dst1, flags, 0o600)
        try:
            with open(log_path, "rb") as src_f, os.fdopen(dst_fd, "wb") as dst_f:
                dst_fd = -1
                while True:
                    chunk = src_f.read(65536)
                    if not chunk:
                        break
                    dst_f.write(chunk)
        finally:
            if dst_fd >= 0:
                os.close(dst_fd)

        os.truncate(log_path, 0)
        return True
    except OSError:
        return False


def sntp(log_path=LOG, max_bytes=LOG_MAX_BYTES):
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
            rotate_log(log_path, max_bytes)
            with open(log_path, "a") as lf:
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


class Supervisor:
    def __init__(
        self,
        daemons=None,
        log_path=LOG,
        max_bytes=LOG_MAX_BYTES,
        backups=LOG_BACKUPS,
        python_bin=PYTHON_BIN,
        backoff_initial=BACKOFF_INITIAL,
        backoff_max=BACKOFF_MAX,
        stability_window=STABILITY_WINDOW,
        clock=time.monotonic,
        alive_fn=None,
    ):
        self.daemons = list(DAEMONS if daemons is None else daemons)
        self.log_path = log_path
        self.max_bytes = max_bytes
        self.backups = backups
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
        rotate_log(self.log_path, self.max_bytes, self.backups)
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

            rotate_log(self.log_path, self.max_bytes, self.backups)
            try:
                with open(self.log_path, "a") as lf:
                    p = subprocess.Popen(
                        [self.python_bin, "-u", path],
                        stdout=lf, stderr=lf, stdin=subprocess.DEVNULL,
                        start_new_session=True)
                    self.procs[path] = p
                    st["running_since"] = now
                    lf.write("[SUP] relaunched %s pid=%d\n" % (path, p.pid))
                    launched.append((path, p.pid))
            except OSError:
                st["failures"] += 1
                st["next_retry_at"] = now + self._backoff_delay(st["failures"])

        return launched


def main():
    global last_sntp, last_export_day
    sup = Supervisor()
    while True:
        sup.step()
        now = time.time()
        if now - last_sntp > 1800:
            last_sntp = now
            sntp()
        day = time.strftime("%Y%m%d")
        if time.strftime("%H%M") < "0010" and last_export_day != day:
            last_export_day = day
            daily_export()
        time.sleep(TICK_INTERVAL)


if __name__ == "__main__":
    main()
