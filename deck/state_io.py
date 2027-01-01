#!/usr/bin/env python3
"""Stdlib-only atomic JSON state I/O and bounded rotating JSONL logging."""

import contextlib
import errno
import fcntl
import json
import os
import stat
import threading
import time


DEFAULT_RUN_DIR = "/root/deck/run"
LAUNCH_LOCK_NAME = "launch.lock"
DAEMON_LOCK_NAMES = {
    "deck_supervisor": "deck_supervisor.lock",
    "lte_watch": "lte_watch.lock",
    "rf_collector": "rf_collector.lock",
    "rf_watchdog": "rf_watchdog.lock",
    "usb_pull": "usb_pull.lock",
    "lte_decode": "lte_decode.lock",
    "kiosk": "kiosk.lock",
    "battery_shed_ui": "battery_shed_ui.lock",
    "battery_shed_daemons": "battery_shed_daemons.lock",
}


def daemon_lock_path(name, run_dir=None):
    """Return canonical /root/deck/run/<name>.lock path for a daemon or guard."""
    base_dir = run_dir if run_dir is not None else os.environ.get("DECK_RUN_DIR", DEFAULT_RUN_DIR)
    key = os.path.basename(str(name))
    if key.endswith(".py"):
        key = key[:-3]
    filename = DAEMON_LOCK_NAMES.get(key, f"{key}.lock")
    return os.path.join(base_dir, filename)


def launch_lock_path(run_dir=None):
    """Return canonical shared launch serialization lock path under run_dir."""
    base_dir = run_dir if run_dir is not None else os.environ.get("DECK_RUN_DIR", DEFAULT_RUN_DIR)
    return os.path.join(base_dir, LAUNCH_LOCK_NAME)


def ensure_lock_dir(lock_dir, create_dir=True):
    """Validate (and optionally create) a 0700 lock directory, refusing symlinks."""
    if not lock_dir:
        return
    if os.path.islink(lock_dir):
        raise OSError(errno.ELOOP, "Refusing symlink lock directory", lock_dir)
    if not os.path.lexists(lock_dir):
        if not create_dir:
            raise OSError(errno.ENOENT, "Lockfile directory does not exist", lock_dir)
        os.makedirs(lock_dir, mode=0o700, exist_ok=True)
    st = os.lstat(lock_dir)
    if stat.S_ISLNK(st.st_mode):
        raise OSError(errno.ELOOP, "Refusing symlink lock directory", lock_dir)
    if not stat.S_ISDIR(st.st_mode):
        raise OSError(errno.ENOTDIR, "Lockfile parent is not a directory", lock_dir)
    if create_dir:
        os.chmod(lock_dir, 0o700)


def acquire_daemon_lock(lock_path, create_dir=True):
    """Acquire a non-blocking exclusive flock on lock_path and record the current PID.

    Refuses symlinks on both the lock directory and lockfile (O_NOFOLLOW),
    enforces mode 0700 on created lock directories and 0600 on the lockfile,
    and returns an open file object (or None if another process holds the lock).
    """
    lock_dir = os.path.dirname(lock_path)
    if lock_dir:
        ensure_lock_dir(lock_dir, create_dir=create_dir)

    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lock_path, flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, "Lockfile is not a regular file", lock_path)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                os.close(fd)
                return None
            raise
        os.fchmod(fd, 0o600)
        lf = os.fdopen(fd, "r+")
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise

    try:
        lf.seek(0)
        lf.truncate(0)
        lf.write(f"{os.getpid()}\n")
        lf.flush()
    except Exception:
        lf.close()
        raise
    return lf


def is_lock_held(lock_path):
    """Non-blocking probe: return True iff another process holds an flock on lock_path.

    Does not create or truncate lock_path. Refuses symlinks with OSError(ELOOP).
    """
    lock_dir = os.path.dirname(lock_path)
    if lock_dir and os.path.islink(lock_dir):
        raise OSError(errno.ELOOP, "Refusing symlink lock directory", lock_dir)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(lock_path, flags)
    except FileNotFoundError:
        return False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, "Lockfile is not a regular file", lock_path)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                return True
            raise
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        return False
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


@contextlib.contextmanager
def launch_lock(lock_path=None, timeout=5.0, poll_interval=0.05, create_dir=True):
    """Acquire the shared launch serialization lock with bounded non-blocking retries.

    Yields the open lock file object if acquired within timeout, or None on timeout.
    Always releases the lock on context exit.
    """
    path = lock_path if lock_path is not None else launch_lock_path()
    deadline = time.monotonic() + max(0.0, float(timeout))
    lf = None
    while True:
        lf = acquire_daemon_lock(path, create_dir=create_dir)
        if lf is not None:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(poll_interval, remaining))
    try:
        yield lf
    finally:
        if lf is not None:
            try:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            lf.close()


def atomic_write_json(path, data, **dump_kwargs):
    """Atomically write JSON data to path using a PID-qualified temp file, fsync, and os.replace."""
    abs_path = os.path.abspath(path)
    parent = os.path.dirname(abs_path)
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)
    base = os.path.basename(abs_path)
    tmp_path = os.path.join(
        parent,
        ".%s.%d.%d.tmp" % (base, os.getpid(), threading.get_ident()),
    )
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, **dump_kwargs)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, abs_path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def atomic_update_json(path, updater, default=None, lock_path=None, **dump_kwargs):
    """Perform a locked read-modify-write cycle on a JSON file using fcntl.flock(LOCK_EX)."""
    abs_path = os.path.abspath(path)
    parent = os.path.dirname(abs_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    lk = lock_path if lock_path is not None else abs_path + ".lock"
    lk_parent = os.path.dirname(os.path.abspath(lk))
    if lk_parent:
        os.makedirs(lk_parent, exist_ok=True)

    with open(lk, "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            current = None
            loaded = False
            try:
                with open(abs_path, "r", encoding="utf-8") as fh:
                    current = json.load(fh)
                    loaded = True
            except Exception:
                loaded = False
            if not loaded:
                if callable(default):
                    current = default()
                elif default is not None:
                    current = json.loads(json.dumps(default))
                else:
                    current = {}

            updated = updater(current)
            if updated is None:
                updated = current
            atomic_write_json(abs_path, updated, **dump_kwargs)
            return updated
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


class RotatingJsonlWriter:
    """Thread-safe size-bounded rotating JSONL/text writer with rotated backup files.

    Reuses the bounded segment + aggregate cap design from ``deck/lab/runtime.py``
    while preserving ``max_bytes``/``write``/``write_record`` compatibility for
    existing core daemons.
    """

    def __init__(
        self,
        path,
        max_bytes=10 * 1024 * 1024,
        backup_count=1,
        *,
        max_file_bytes=None,
        max_total_bytes=None,
        keep_open=True,
        compact=False,
        file_lock=False,
        lock_path=None,
        lock_timeout=None,
    ):
        if backup_count < 0:
            raise ValueError("backup_count must be non-negative")
        if lock_timeout is not None and float(lock_timeout) < 0:
            raise ValueError("lock_timeout must be non-negative")
        self.path = os.fspath(path)
        self.backup_count = int(backup_count)
        self.keep_open = bool(keep_open)
        self.compact = bool(compact)
        self.file_lock = bool(file_lock) or (lock_path is not None)
        self.lock_path = (
            os.fspath(lock_path)
            if lock_path is not None
            else (os.path.abspath(self.path) + ".lock" if self.file_lock else None)
        )
        self.lock_timeout = None if lock_timeout is None else float(lock_timeout)

        if max_file_bytes is not None:
            seg = int(max_file_bytes)
            if seg <= 0:
                raise ValueError("max_file_bytes must be positive")
            self.max_bytes = seg
            self.max_file_bytes = seg
            self.segment_cap = seg
            if max_total_bytes is not None:
                tot = int(max_total_bytes)
                if tot <= 0:
                    raise ValueError("max_total_bytes must be positive")
                self.max_total_bytes = tot
            else:
                self.max_total_bytes = seg * (self.backup_count + 1)
        elif max_total_bytes is not None:
            tot = int(max_total_bytes)
            if tot <= 0:
                raise ValueError("max_total_bytes must be positive")
            self.max_total_bytes = tot
            self.segment_cap = max(1, tot // (self.backup_count + 1))
            self.max_bytes = self.segment_cap
            self.max_file_bytes = self.segment_cap
        else:
            seg = int(max_bytes)
            if seg <= 0:
                raise ValueError("max_bytes must be positive")
            self.max_bytes = seg
            self.max_file_bytes = seg
            self.segment_cap = seg
            self.max_total_bytes = seg * (self.backup_count + 1)

        self._fh = None
        self._lock = threading.Lock()

    def _ensure_parent(self):
        parent = os.path.dirname(os.path.abspath(self.path))
        if parent:
            os.makedirs(parent, exist_ok=True)

    @contextlib.contextmanager
    def _file_lock_ctx(self):
        if not self.file_lock or not self.lock_path:
            yield
            return
        lk_parent = os.path.dirname(os.path.abspath(self.lock_path))
        if lk_parent:
            os.makedirs(lk_parent, exist_ok=True)
        with open(self.lock_path, "a+", encoding="utf-8") as lock_fh:
            fd = lock_fh.fileno()
            if self.lock_timeout is None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            else:
                deadline = time.monotonic() + self.lock_timeout
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except OSError as exc:
                        if exc.errno not in (errno.EACCES, errno.EAGAIN):
                            raise
                        if time.monotonic() >= deadline:
                            raise TimeoutError(
                                "Timed out acquiring lock %s" % self.lock_path
                            ) from exc
                        time.sleep(0.005)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)

    def _ensure_open_unlocked(self):
        if self._fh is None or self._fh.closed:
            self._ensure_parent()
            self._fh = open(self.path, "a", encoding="utf-8")

    def _current_size_unlocked(self):
        if self._fh is not None and not self._fh.closed:
            try:
                self._fh.flush()
                return os.fstat(self._fh.fileno()).st_size
            except OSError:
                pass
        try:
            return os.path.getsize(self.path)
        except OSError:
            return 0

    def _close_unlocked(self):
        if self._fh is not None and not self._fh.closed:
            try:
                self._fh.flush()
            finally:
                self._fh.close()
        self._fh = None

    def _rotate_unlocked(self):
        self._close_unlocked()
        if os.path.islink(self.path):
            return
        if self.backup_count == 0:
            try:
                os.unlink(self.path)
            except OSError:
                pass
            return
        for idx in range(self.backup_count - 1, 0, -1):
            src = "%s.%d" % (self.path, idx)
            dst = "%s.%d" % (self.path, idx + 1)
            if os.path.isfile(src) and not os.path.islink(src):
                os.replace(src, dst)
        if os.path.isfile(self.path) and not os.path.islink(self.path):
            os.replace(self.path, "%s.1" % self.path)

    def _total_bytes_unlocked(self):
        total = 0
        paths = [self.path] + [
            "%s.%d" % (self.path, i) for i in range(1, self.backup_count + 1)
        ]
        for p in paths:
            try:
                if not os.path.islink(p):
                    total += os.path.getsize(p)
            except OSError:
                pass
        return total

    def _enforce_total_cap_unlocked(self):
        for idx in range(self.backup_count, 0, -1):
            if self._total_bytes_unlocked() <= self.max_total_bytes:
                return
            candidate = "%s.%d" % (self.path, idx)
            if os.path.lexists(candidate) and not os.path.islink(candidate):
                try:
                    os.unlink(candidate)
                except OSError:
                    pass

    def total_bytes(self):
        """Return aggregate bytes on disk across active file and rotated backups."""
        with self._lock:
            return self._total_bytes_unlocked()

    def write(self, text):
        if not isinstance(text, str):
            text = str(text)
        encoded_len = len(text.encode("utf-8"))
        with self._lock:
            with self._file_lock_ctx():
                if self.keep_open:
                    self._ensure_open_unlocked()
                    cur_size = self._current_size_unlocked()
                    if cur_size > 0 and cur_size + encoded_len > self.segment_cap:
                        self._rotate_unlocked()
                        self._ensure_open_unlocked()
                    self._fh.write(text)
                    self._fh.flush()
                else:
                    self._ensure_parent()
                    cur_size = self._current_size_unlocked()
                    if cur_size > 0 and cur_size + encoded_len > self.segment_cap:
                        self._rotate_unlocked()
                    with open(self.path, "a", encoding="utf-8") as fh:
                        fh.write(text)
                        fh.flush()
                if self._total_bytes_unlocked() > self.max_total_bytes:
                    self._enforce_total_cap_unlocked()
                return len(text)

    def write_record(self, rec):
        if self.compact:
            line = json.dumps(rec, separators=(",", ":"), sort_keys=True) + "\n"
        else:
            line = json.dumps(rec, sort_keys=True) + "\n"
        return self.write(line)

    def append(self, rec):
        """Append one JSON record, rotating before exceeding the cap."""
        return self.write_record(rec)

    def flush(self):
        with self._lock:
            if self._fh is not None and not self._fh.closed:
                self._fh.flush()

    def close(self):
        with self._lock:
            self._close_unlocked()

    def __enter__(self):
        if self.keep_open:
            with self._lock:
                self._ensure_open_unlocked()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()
        return False
