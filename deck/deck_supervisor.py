#!/usr/bin/env python3
"""Canonical chroot supervisor for ghost-deck.

Consolidates all 11 core Python daemons plus optional ble_poll.sh and
com.local.deckkiosk checks under a single fail-closed, offline-first,
fault-tolerant supervisor.

Security and reliability invariants:
- Single-instance exclusive fcntl.flock lockfile.
- Fail-closed os.lstat trust checks (no symlinks, regular files/dirs only,
  expected UID, no group/world-writable 0o022 bits) for scripts, parents,
  and log files.
- Exact /proc/*/cmdline argv matching so sh -c wrappers never mask dead daemons.
- Tracked subprocess.Popen handles reaped every cycle so zero zombies accumulate.
- Per-daemon exponential crash backoff (20s..300s) resetting after healthy uptime.
- Size-bounded, symlink-safe log rotation on /root/deck/logs/deck.log.
- Strictly offline-first (zero outbound internet calls; local daily_export only).
"""

from dataclasses import dataclass
import errno
import fcntl
import os
import signal
import stat
import subprocess
import sys
import time
import traceback
import urllib.request


DECK_DIR = "/root/deck"
LOG_DIR = os.path.join(DECK_DIR, "logs")
LOG_PATH = os.path.join(LOG_DIR, "deck.log")
LOCK_PATH = os.path.join(LOG_DIR, "deck_supervisor.lock")
LEGACY_BLE_POLL = "/data/local/ble_poll.sh"

PYTHON_BIN = "/usr/bin/python3"
SH_BIN = "/system/bin/sh"
AM_BIN = "/system/bin/am"
KIOSK_PKG = "com.local.deckkiosk"
KIOSK_ACTIVITY = "com.local.deckkiosk/.MainActivity"

LOOP_INTERVAL = 20.0
BACKOFF_BASE = 20.0
BACKOFF_MAX = 300.0
HEALTHY_WINDOW = 120.0
MAX_LOG_BYTES = 5 * 1024 * 1024
LOG_BACKUPS = 3


@dataclass(frozen=True)
class DaemonSpec:
    name: str
    rel_path: str
    kind: str = "python"  # "python" or "shell"
    optional: bool = False
    legacy_path: str = ""


# Declarative manifest covering all 11 core Python daemons + optional ble_poll.sh.
CORE_PYTHON_DAEMONS = (
    DaemonSpec("deck_server", "deck_server.py"),
    DaemonSpec("rf_collector", "rf_collector.py"),
    DaemonSpec("rf_watchdog", "rf_watchdog.py"),
    DaemonSpec("lte_watch", "lte/lte_watch.py"),
    DaemonSpec("lte_decode", "lte_decode.py"),
    DaemonSpec("usb_pull", "usb_pull.py"),
    DaemonSpec("talk_ptt", "talk_ptt.py"),
    DaemonSpec("modem_log", "modem_log.py"),
    DaemonSpec("gnss_log", "gnss_log.py"),
    DaemonSpec("sensor_daemon", "sensor_daemon.py"),
    DaemonSpec("rndis_keep", "rndis_keep.py"),
)

OPTIONAL_DAEMONS = (
    DaemonSpec(
        "ble_poll",
        "ble_poll.sh",
        kind="shell",
        optional=True,
        legacy_path=LEGACY_BLE_POLL,
    ),
)

DAEMON_MANIFEST = CORE_PYTHON_DAEMONS + OPTIONAL_DAEMONS


@dataclass
class DaemonState:
    last_launch_ts: float = 0.0
    launched: bool = False
    consecutive_failures: int = 0
    next_allowed_launch_ts: float = 0.0
    last_warning: str = ""


def verify_trusted_dir(path, expected_uid=0):
    """Fail-closed lstat check for a directory."""
    if not path:
        return False, "empty directory path"
    try:
        st = os.lstat(path)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return False, f"directory {path} does not exist"
        return False, f"failed to lstat directory {path}: {exc}"

    if stat.S_ISLNK(st.st_mode):
        return False, f"directory {path} is a symlink"
    if not stat.S_ISDIR(st.st_mode):
        return False, f"directory {path} is not a directory"
    if st.st_uid != expected_uid:
        return False, f"directory {path} owned by uid {st.st_uid} (expected {expected_uid})"
    mode = stat.S_IMODE(st.st_mode)
    if mode & 0o022:
        return False, f"directory {path} has unsafe mode {mode:04o} (group/world-writable)"
    return True, ""


def verify_trusted_script(path, expected_uid=0, base_dir=None):
    """Fail-closed lstat check for a script and its parent directory chain."""
    if not path:
        return False, "empty script path"

    parent = os.path.dirname(path)
    ok, err = verify_trusted_dir(parent, expected_uid)
    if not ok:
        return False, f"parent {err}"

    if base_dir:
        norm_base = os.path.normpath(base_dir)
        cur = os.path.normpath(parent)
        while cur != norm_base:
            next_parent = os.path.dirname(cur)
            if next_parent == cur:
                break
            cur = next_parent
            ok, err = verify_trusted_dir(cur, expected_uid)
            if not ok:
                return False, f"ancestor {err}"

    try:
        st = os.lstat(path)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return False, f"script {path} does not exist"
        return False, f"failed to lstat script {path}: {exc}"

    if stat.S_ISLNK(st.st_mode):
        return False, f"script {path} is a symlink"
    if not stat.S_ISREG(st.st_mode):
        return False, f"script {path} is not a regular file"
    if st.st_uid != expected_uid:
        return False, f"script {path} owned by uid {st.st_uid} (expected {expected_uid})"
    mode = stat.S_IMODE(st.st_mode)
    if mode & 0o022:
        return False, f"script {path} has unsafe mode {mode:04o} (group/world-writable)"
    return True, ""


def verify_trusted_log(path, expected_uid=0):
    """Fail-closed lstat check for a log file (or target path if non-existent)."""
    if not path:
        return False, "empty log path"

    parent = os.path.dirname(path)
    ok, err = verify_trusted_dir(parent, expected_uid)
    if not ok:
        return False, f"log parent {err}"

    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return True, ""
    except OSError as exc:
        return False, f"failed to lstat log {path}: {exc}"

    if stat.S_ISLNK(st.st_mode):
        return False, f"log {path} is a symlink"
    if not stat.S_ISREG(st.st_mode):
        return False, f"log {path} is not a regular file"
    if st.st_uid != expected_uid:
        return False, f"log {path} owned by uid {st.st_uid} (expected {expected_uid})"
    mode = stat.S_IMODE(st.st_mode)
    if mode & 0o022:
        return False, f"log {path} has unsafe mode {mode:04o} (group/world-writable)"
    return True, ""


def _path_exists_or_symlink(path):
    if not path:
        return False
    try:
        os.lstat(path)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return True


def check_ble_poll_target(ble_script, legacy_ble=LEGACY_BLE_POLL, expected_uid=0, base_dir=None):
    """Validate optional ble_poll.sh; refuse legacy /data/local/ble_poll.sh without fallback.

    Returns (status, err) where status is one of:
    - "ok": trusted and runnable
    - "missing": absent (and no legacy file present) — skip quietly
    - "refused": legacy file detected or trust check failed
    """
    if not _path_exists_or_symlink(ble_script):
        if _path_exists_or_symlink(legacy_ble):
            return (
                "refused",
                f"legacy {legacy_ble} detected; migrate to {ble_script} (root:root 0700) — refusing to execute from /data/local",
            )
        return "missing", f"script {ble_script} does not exist"

    ok, err = verify_trusted_script(ble_script, expected_uid=expected_uid, base_dir=base_dir)
    if ok:
        return "ok", ""
    return "refused", err


def _read_proc_argv(pid_str, proc_dir="/proc"):
    try:
        with open(os.path.join(proc_dir, pid_str, "cmdline"), "rb") as fh:
            raw = fh.read()
    except OSError:
        return []
    if not raw:
        return []
    if raw.endswith(b"\x00"):
        raw = raw[:-1]
    return [part.decode("utf-8", "replace") for part in raw.split(b"\x00")]


def cmd_alive(expected_argv, proc_dir="/proc"):
    """Return True if a live process in /proc has exact argv prefix expected_argv."""
    if not expected_argv:
        return False
    n = len(expected_argv)
    try:
        entries = os.listdir(proc_dir)
    except OSError:
        return False
    for pid in entries:
        if not pid.isdigit():
            continue
        argv = _read_proc_argv(pid, proc_dir=proc_dir)
        if len(argv) >= n and argv[:n] == expected_argv:
            return True
    return False


def alive(path, python_bin=PYTHON_BIN, proc_dir="/proc"):
    """Return True if a real python3 -u <path> process is running."""
    return cmd_alive([python_bin, "-u", path], proc_dir=proc_dir)


def proc_name_alive(name, proc_dir="/proc"):
    """Return True if a live process in /proc has argv[0] matching name."""
    try:
        entries = os.listdir(proc_dir)
    except OSError:
        return False
    for pid in entries:
        if not pid.isdigit():
            continue
        argv = _read_proc_argv(pid, proc_dir=proc_dir)
        if argv and argv[0] == name:
            return True
    return False


def _read_deck_token(deck_dir=DECK_DIR):
    tok = os.environ.get("DECK_AUTH_TOKEN", "").strip()
    if tok:
        return tok
    tf = os.environ.get("DECK_TOKEN_FILE", os.path.join(deck_dir, "deck_token"))
    try:
        with open(tf, "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except Exception:
        return ""


def daily_export(deck_dir=DECK_DIR, url="http://127.0.0.1:8400/api/action", timeout=15):
    """Trigger local authenticated daily export on deck_server."""
    try:
        headers = {"Content-Type": "application/json"}
        tok = _read_deck_token(deck_dir=deck_dir)
        if tok:
            headers["Authorization"] = "Bearer " + tok
        req = urllib.request.Request(
            url,
            data=b'{"action":"export"}',
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp.read()
        return True
    except Exception:
        return False


class DeckSupervisor:
    def __init__(
        self,
        deck_dir=DECK_DIR,
        log_dir=None,
        log_path=None,
        lock_path=None,
        manifest=DAEMON_MANIFEST,
        expected_uid=0,
        python_bin=PYTHON_BIN,
        sh_bin=SH_BIN,
        am_bin=AM_BIN,
        kiosk_pkg=KIOSK_PKG,
        kiosk_activity=KIOSK_ACTIVITY,
        proc_dir="/proc",
        loop_interval=LOOP_INTERVAL,
        backoff_base=BACKOFF_BASE,
        backoff_max=BACKOFF_MAX,
        healthy_window=HEALTHY_WINDOW,
        max_log_bytes=MAX_LOG_BYTES,
        log_backups=LOG_BACKUPS,
        enable_kiosk=True,
        clock=None,
        sleep_fn=None,
    ):
        self.deck_dir = deck_dir
        self.log_dir = log_dir if log_dir is not None else os.path.join(deck_dir, "logs")
        self.log_path = log_path if log_path is not None else os.path.join(self.log_dir, "deck.log")
        self.lock_path = lock_path if lock_path is not None else os.path.join(self.log_dir, "deck_supervisor.lock")
        self.manifest = tuple(manifest)
        self.expected_uid = expected_uid
        self.python_bin = python_bin
        self.sh_bin = sh_bin
        self.am_bin = am_bin
        self.kiosk_pkg = kiosk_pkg
        self.kiosk_activity = kiosk_activity
        self.proc_dir = proc_dir
        self.loop_interval = loop_interval
        self.backoff_base = backoff_base
        self.backoff_max = backoff_max
        self.healthy_window = healthy_window
        self.max_log_bytes = max_log_bytes
        self.log_backups = log_backups
        self.enable_kiosk = enable_kiosk
        self._clock = clock or time.monotonic
        self._sleep = sleep_fn or time.sleep

        self.children = {}  # key: daemon name -> subprocess.Popen
        self._retired_children = []
        self.states = {spec.name: DaemonState() for spec in self.manifest}
        self._kiosk_next_try = 0.0
        self._last_export_day = None
        self._lock_fd = None
        self._stop_requested = False

    def daemon_abs_path(self, spec):
        return os.path.join(self.deck_dir, spec.rel_path)

    def daemon_argv(self, spec):
        abs_path = self.daemon_abs_path(spec)
        if spec.kind == "python":
            return [self.python_bin, "-u", abs_path]
        if spec.kind == "shell":
            return [self.sh_bin, abs_path]
        raise ValueError(f"Unsupported daemon kind: {spec.kind}")

    def prepare_log_dir(self):
        ok, err = verify_trusted_dir(self.deck_dir, self.expected_uid)
        if not ok:
            return False, f"deck dir {err}"
        if not _path_exists_or_symlink(self.log_dir):
            try:
                os.mkdir(self.log_dir, 0o700)
                os.chmod(self.log_dir, 0o700)
            except OSError as exc:
                return False, f"failed to create log dir {self.log_dir}: {exc}"
        return verify_trusted_dir(self.log_dir, self.expected_uid)

    def _open_trusted_log_fd(self):
        ok, err = self.prepare_log_dir()
        if not ok:
            return None, err
        ok, err = verify_trusted_log(self.log_path, self.expected_uid)
        if not ok:
            return None, err
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(self.log_path, flags, 0o600)
        except OSError as exc:
            return None, f"failed to open log {self.log_path}: {exc}"
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                os.close(fd)
                return None, f"log {self.log_path} is not a regular file"
            if st.st_uid != self.expected_uid:
                os.close(fd)
                return None, f"log {self.log_path} owned by uid {st.st_uid} (expected {self.expected_uid})"
            if stat.S_IMODE(st.st_mode) & 0o022:
                os.close(fd)
                return None, f"log {self.log_path} has unsafe mode {stat.S_IMODE(st.st_mode):04o}"
        except OSError as exc:
            os.close(fd)
            return None, f"failed to fstat log {self.log_path}: {exc}"
        return fd, ""

    def rotate_log_if_needed(self):
        """Rotate log_path if it exceeds max_log_bytes, failing closed on untrusted targets."""
        if self.max_log_bytes <= 0:
            return True, ""
        ok, err = self.prepare_log_dir()
        if not ok:
            return False, err
        ok, err = verify_trusted_log(self.log_path, self.expected_uid)
        if not ok:
            return False, err

        try:
            st = os.lstat(self.log_path)
        except FileNotFoundError:
            return True, ""
        except OSError as exc:
            return False, f"failed to lstat log {self.log_path}: {exc}"

        if st.st_size < self.max_log_bytes:
            return True, ""

        # Verify all backup targets before mutating anything (fail closed).
        for idx in range(1, self.log_backups + 1):
            bpath = f"{self.log_path}.{idx}"
            ok, err = verify_trusted_log(bpath, self.expected_uid)
            if not ok:
                return False, f"rotation target untrusted: {err}"

        try:
            if self.log_backups <= 0:
                os.unlink(self.log_path)
            else:
                oldest = f"{self.log_path}.{self.log_backups}"
                if _path_exists_or_symlink(oldest):
                    os.unlink(oldest)
                for idx in range(self.log_backups - 1, 0, -1):
                    src = f"{self.log_path}.{idx}"
                    dst = f"{self.log_path}.{idx + 1}"
                    if _path_exists_or_symlink(src):
                        os.replace(src, dst)
                os.replace(self.log_path, f"{self.log_path}.1")
            # Pre-create fresh 0600 log file safely.
            fd, open_err = self._open_trusted_log_fd()
            if fd is None:
                return False, open_err
            os.close(fd)
            return True, ""
        except OSError as exc:
            return False, f"log rotation failed: {exc}"

    def log(self, msg):
        """Append a line to the verified, rotated log file, falling back to stderr."""
        line = msg if msg.endswith("\n") else msg + "\n"
        rot_ok, rot_err = self.rotate_log_if_needed()
        if not rot_ok:
            sys.stderr.write(f"[SUP] WARNING: log rotation skipped: {rot_err}\n")
        fd, err = self._open_trusted_log_fd()
        if fd is None:
            sys.stderr.write(f"[SUP] WARNING: log untrusted ({err}): {line}")
            sys.stderr.flush()
            return False
        try:
            with os.fdopen(fd, "a", encoding="utf-8") as fh:
                fh.write(line)
            return True
        except OSError as exc:
            sys.stderr.write(f"[SUP] WARNING: log write failed ({exc}): {line}")
            sys.stderr.flush()
            return False

    def acquire_lock(self):
        """Acquire exclusive non-blocking flock on lock_path. Returns (acquired, err)."""
        ok, err = self.prepare_log_dir()
        if not ok:
            return False, f"lock dir untrusted: {err}"
        ok, err = verify_trusted_log(self.lock_path, self.expected_uid)
        if not ok:
            return False, f"lock file untrusted: {err}"

        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(self.lock_path, flags, 0o600)
        except OSError as exc:
            return False, f"failed to open lock {self.lock_path}: {exc}"

        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != self.expected_uid or (stat.S_IMODE(st.st_mode) & 0o022):
                os.close(fd)
                return False, f"lock file {self.lock_path} failed fstat trust check"
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
            self._lock_fd = fd
            return True, ""
        except BlockingIOError:
            os.close(fd)
            return False, "another deck_supervisor instance holds the lock"
        except OSError as exc:
            os.close(fd)
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                return False, "another deck_supervisor instance holds the lock"
            return False, f"failed to lock {self.lock_path}: {exc}"

    def release_lock(self):
        if self._lock_fd is not None:
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(self._lock_fd)
            except OSError:
                pass
            self._lock_fd = None

    def _record_exit(self, name, now, returncode=None):
        st = self.states[name]
        if not st.launched:
            return
        uptime = now - st.last_launch_ts
        st.launched = False
        if uptime >= self.healthy_window:
            st.consecutive_failures = 0
            st.next_allowed_launch_ts = 0.0
        else:
            st.consecutive_failures += 1
            delay = min(self.backoff_base * (2 ** (st.consecutive_failures - 1)), self.backoff_max)
            st.next_allowed_launch_ts = now + delay
            rc_note = f" rc={returncode}" if returncode is not None else ""
            self.log(
                f"[SUP] {name} exited after {uptime:.1f}s{rc_note}; "
                f"backoff={delay:.0f}s (failures={st.consecutive_failures})"
            )

    def reap_children(self):
        """Reap all exited tracked Popen children and any orphaned child processes."""
        now = self._clock()
        reaped = []

        for name, proc in list(self.children.items()):
            rc = proc.poll()
            if rc is not None:
                del self.children[name]
                reaped.append((name, proc.pid, rc))
                self._record_exit(name, now, returncode=rc)

        remaining_retired = []
        for proc in self._retired_children:
            if proc.poll() is None:
                remaining_retired.append(proc)
        self._retired_children = remaining_retired

        # Defensive sweep for any non-tracked child processes (e.g., am helper).
        while True:
            try:
                pid, status = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                break
            except OSError:
                break
            if pid <= 0:
                break
            reaped.append(("orphan", pid, status))

        return reaped

    def _log_once(self, spec, message):
        st = self.states[spec.name]
        if st.last_warning != message:
            st.last_warning = message
            self.log(message)

    def _clear_warning(self, spec):
        self.states[spec.name].last_warning = ""

    def supervise_daemon(self, spec):
        """Check and relaunch one manifest daemon if dead, trusted, and not in backoff."""
        now = self._clock()
        st = self.states[spec.name]
        abs_path = self.daemon_abs_path(spec)
        argv = self.daemon_argv(spec)

        # Check if already running (either via tracked child or /proc/*/cmdline).
        tracked = self.children.get(spec.name)
        is_running = (tracked is not None and tracked.poll() is None) or cmd_alive(argv, proc_dir=self.proc_dir)

        if is_running:
            self._clear_warning(spec)
            if st.launched and (now - st.last_launch_ts) >= self.healthy_window:
                if st.consecutive_failures > 0 or st.next_allowed_launch_ts > 0.0:
                    st.consecutive_failures = 0
                    st.next_allowed_launch_ts = 0.0
            return "alive"

        # Process is not running: if we had launched it previously (and it wasn't already
        # recorded by reap_children, e.g., if it wasn't our direct child), update backoff state.
        if st.launched:
            self._record_exit(spec.name, now)

        # Enforce backoff window.
        if now < st.next_allowed_launch_ts:
            return "backoff"

        # Trust verification before launch.
        if spec.optional and spec.name == "ble_poll":
            status, err = check_ble_poll_target(
                abs_path,
                legacy_ble=spec.legacy_path or LEGACY_BLE_POLL,
                expected_uid=self.expected_uid,
                base_dir=self.deck_dir,
            )
            if status == "missing":
                self._clear_warning(spec)
                return "skipped_missing"
            if status != "ok":
                self._log_once(spec, f"[SUP] REFUSED {abs_path}: {err}")
                return "refused"
        else:
            if spec.optional and not _path_exists_or_symlink(abs_path):
                self._clear_warning(spec)
                return "skipped_missing"
            ok, err = verify_trusted_script(abs_path, expected_uid=self.expected_uid, base_dir=self.deck_dir)
            if not ok:
                self._log_once(spec, f"[SUP] REFUSED {abs_path}: {err}")
                return "refused"

        self._clear_warning(spec)

        # Rotate log if needed and open trusted log fd for child stdout/stderr.
        self.rotate_log_if_needed()
        log_fd, _ = self._open_trusted_log_fd()
        try:
            out_target = log_fd if log_fd is not None else subprocess.DEVNULL
            proc = subprocess.Popen(
                argv,
                stdout=out_target,
                stderr=out_target,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
            )
        finally:
            if log_fd is not None:
                os.close(log_fd)

        if spec.name in self.children:
            self._retired_children.append(self.children[spec.name])
        self.children[spec.name] = proc
        st.last_launch_ts = now
        st.launched = True
        self.log(f"[SUP] relaunched {abs_path} pid={proc.pid}")
        return "launched"

    def supervise_kiosk(self):
        """Ensure com.local.deckkiosk is running on Android host if /system/bin/am exists."""
        if not self.enable_kiosk:
            return "disabled"
        if not os.path.isfile(self.am_bin) or not os.access(self.am_bin, os.X_OK):
            return "unavailable"
        if proc_name_alive(self.kiosk_pkg, proc_dir=self.proc_dir):
            return "alive"
        now = self._clock()
        if now < self._kiosk_next_try:
            return "backoff"
        self._kiosk_next_try = now + self.backoff_base
        try:
            subprocess.run(
                [self.am_bin, "start", "-n", self.kiosk_activity],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                timeout=15,
                check=False,
            )
            self.log(f"[SUP] kiosk check relaunch requested ({self.kiosk_activity})")
            return "launched"
        except Exception as exc:
            self.log(f"[SUP] kiosk relaunch error: {exc}")
            return "error"

    def maybe_daily_export(self):
        day = time.strftime("%Y%m%d")
        if time.strftime("%H%M") < "0010" and self._last_export_day != day:
            self._last_export_day = day
            daily_export(deck_dir=self.deck_dir)

    def run_once(self):
        """Execute a single supervision pass with per-daemon error isolation."""
        self.reap_children()

        for spec in self.manifest:
            try:
                self.supervise_daemon(spec)
            except Exception as exc:
                self.log(f"[SUP] ERROR supervising {spec.name}: {exc}")

        try:
            self.supervise_kiosk()
        except Exception as exc:
            self.log(f"[SUP] ERROR supervising kiosk: {exc}")

        try:
            self.maybe_daily_export()
        except Exception as exc:
            self.log(f"[SUP] ERROR in daily_export: {exc}")

    def request_stop(self, *_args):
        self._stop_requested = True

    def run_forever(self, max_cycles=None):
        """Main resilient supervision loop; catches and logs transient errors."""
        cycles = 0
        while not self._stop_requested:
            try:
                self.run_once()
            except Exception as exc:
                tb = traceback.format_exc().strip().splitlines()[-1]
                self.log(f"[SUP] LOOP ERROR (continuing): {exc} ({tb})")
            cycles += 1
            if max_cycles is not None and cycles >= max_cycles:
                break
            if not self._stop_requested:
                try:
                    self._sleep(self.loop_interval)
                except InterruptedError:
                    pass


def main():
    sup = DeckSupervisor()
    acquired, err = sup.acquire_lock()
    if not acquired:
        sup.log(f"[SUP] exiting: {err}")
        sys.exit(0 if "holds the lock" in err else 1)

    signal.signal(signal.SIGTERM, sup.request_stop)
    signal.signal(signal.SIGINT, sup.request_stop)

    try:
        sup.log(f"[SUP] started pid={os.getpid()} daemons={len(sup.manifest)}")
        sup.run_forever()
    finally:
        sup.reap_children()
        sup.release_lock()


if __name__ == "__main__":
    main()
