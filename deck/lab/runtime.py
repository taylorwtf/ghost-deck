"""Shared stdlib-only runtime helpers for experimental Ghost Deck lab modules.

Centralizes:
- Default runtime directory resolution under ``/data/local/lab/<module>/`` with
  an optional ``DECK_LAB_RUNTIME_ROOT`` environment override.
- Non-blocking ``flock`` single-instance lock management with PID recording,
  symlink refusal, and structured ``STANDBY_LOCK_CONTENDED`` reporting.
- Size-capped rotating JSONL writers so continuous telemetry loops stay
  strictly within internal flash budgets on the no-microSD TB-X704V tablet.
- Batched SQLite retention pruning with a clock-sync guard,
  ``PRAGMA wal_checkpoint(TRUNCATE)``, and max database byte ceiling.

Guardrails:
- OFFLINE-FIRST: Python 3 standard library only; zero external dependencies and
  zero network calls.
- ZERO-MOCK: Never synthesizes telemetry; lock contention reports explicit
  ``STANDBY`` / ``STANDBY_LOCK_CONTENDED`` state.
- SELF-HEALING: Automatically creates missing runtime directories and recovers
  cleanly from stale lockfiles or rotated log segments.
"""

from __future__ import annotations

import contextlib
import dataclasses
import errno
import fcntl
import json
import os
import re
import sqlite3
import stat
import sys
import time
import uuid
from pathlib import Path
from typing import (
    Any,
    BinaryIO,
    Dict,
    Iterable,
    Iterator,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    Union,
)

try:
    from deck.lab.validation import (
        require_finite_float,
        require_int,
        require_non_negative_float,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = os.path.dirname(os.path.abspath(__file__))
    if _lab_dir not in sys.path:
        sys.path.insert(0, _lab_dir)
    from validation import (  # type: ignore
        require_finite_float,
        require_int,
        require_non_negative_float,
    )

DEFAULT_RUNTIME_ROOT = "/data/local/lab"
ENV_RUNTIME_ROOT = "DECK_LAB_RUNTIME_ROOT"

STANDBY_LOCK_CONTENDED = "STANDBY_LOCK_CONTENDED"
STANDBY_LOCK_UNSAFE_SYMLINK = "STANDBY_LOCK_UNSAFE_SYMLINK"
STANDBY_LOCK_INVALID_FILE = "STANDBY_LOCK_INVALID_FILE"
STANDBY_LOCK_IO_ERROR_PREFIX = "STANDBY_LOCK_IO_ERROR:"

EVENT_LOG_OK = "OK"
EVENT_LOG_DEGRADED = "DEGRADED"
EVENT_LOG_UNSAFE_SYMLINK = "EVENT_LOG_UNSAFE_SYMLINK"
EVENT_LOG_NON_REGULAR = "EVENT_LOG_NON_REGULAR"
EVENT_LOG_SERIALIZATION_ERROR = "EVENT_LOG_SERIALIZATION_ERROR"
EVENT_LOG_RECORD_TOO_LARGE = "EVENT_LOG_RECORD_TOO_LARGE"
EVENT_LOG_IO_ERROR_PREFIX = "EVENT_LOG_IO_ERROR:"

JSON_LOAD_OK = "OK"
JSON_LOAD_MISSING = "MISSING"
JSON_LOAD_ERROR = "ERROR"

FILE_READ_OK = "OK"
FILE_READ_MISSING = "MISSING"
FILE_READ_UNSAFE_PATH = "UNSAFE_PATH"
FILE_READ_ERROR = "ERROR"

DEFAULT_MAX_JSONL_BYTES = 10 * 1024 * 1024  # 10 MiB total cap per JSONL stream
DEFAULT_JSONL_BACKUPS = 2
DEFAULT_MAX_JSON_READ_BYTES = 2 * 1024 * 1024  # 2 MiB ceiling for shared JSON reads
DEFAULT_MAX_JSONL_READ_BYTES = DEFAULT_MAX_JSONL_BYTES  # 10 MiB ceiling for shared JSONL reads

DEFAULT_SQLITE_RETENTION_S = 7 * 86400  # 7 days
DEFAULT_SQLITE_MAX_BYTES = 50 * 1024 * 1024  # 50 MiB ceiling (well below 250 MB LTE cap)
DEFAULT_SQLITE_PRUNE_BATCH = 1000
DEFAULT_SQLITE_MAX_BATCHES = 20
# 2020-01-01T00:00:00Z; guards against pruning when TB-X704V RTC boots to 1970 epoch.
MIN_SYNCED_EPOCH_S = 1_577_836_800.0

# Explicitly tracked on-device verification items for TB-X704V (LineageOS 18.1 + Ubuntu chroot).
UNVERIFIED_ON_DEVICE_ASSUMPTIONS: Tuple[str, ...] = (
    "/data/local/lab/ mount persistence across cold reboots inside the TB-X704V "
    "Ubuntu 22.04 chroot requires on-device verification.",
    "Cross-chroot flock(2) contention semantics between Android shell and chroot "
    "shells on /data/local/lab/<module>/*.lock require on-device verification.",
)

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_MODULE_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def utc_iso(ts: Optional[float] = None) -> str:
    """Return an ISO-8601 UTC timestamp string."""
    when = time.time() if ts is None else ts
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(when))


def is_opt_in_enabled(
    env_var: str,
    env: Optional[Mapping[str, str]] = None,
) -> bool:
    """Return True iff ``env_var`` is explicitly set to ``"1"``."""
    source = os.environ if env is None else env
    return str(source.get(env_var, "")).strip() == "1"


def get_runtime_root(env: Optional[Mapping[str, str]] = None) -> Path:
    """Resolve the base lab runtime directory, honoring ``DECK_LAB_RUNTIME_ROOT``."""
    source = os.environ if env is None else env
    raw = source.get(ENV_RUNTIME_ROOT, "").strip()
    return Path(raw) if raw else Path(DEFAULT_RUNTIME_ROOT)


def lab_runtime_dir(
    module: str,
    *,
    create: bool = False,
    env: Optional[Mapping[str, str]] = None,
) -> Path:
    """Return ``<runtime_root>/<module>`` (default ``/data/local/lab/<module>``)."""
    name = (module or "").strip()
    if not name or name in (".", "..") or not _MODULE_RE.match(name):
        raise ValueError(f"Invalid lab module name: {module!r}")
    target = get_runtime_root(env=env) / name
    if create:
        os.makedirs(target, exist_ok=True)
    return target


def lab_runtime_path(
    module: str,
    *parts: str,
    create_parent: bool = False,
    env: Optional[Mapping[str, str]] = None,
) -> Path:
    """Return a path inside ``/data/local/lab/<module>/``."""
    target = lab_runtime_dir(module, create=False, env=env).joinpath(*parts)
    if create_parent:
        os.makedirs(target.parent, exist_ok=True)
    return target


@dataclasses.dataclass(frozen=True)
class LockResult:
    """Structured outcome of a non-blocking ``flock`` acquisition attempt."""

    acquired: bool
    status: str
    reason: str
    lock_path: str
    owner_pid: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "acquired": self.acquired,
            "status": self.status,
            "reason": self.reason,
            "lock_path": self.lock_path,
            "owner_pid": self.owner_pid,
        }


@dataclasses.dataclass(frozen=True)
class JsonlAppendResult:
    """Structured outcome of a non-fatal JSONL append attempt."""

    ok: bool
    bytes_written: int
    reason: str
    errno: Optional[int]
    path: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "bytes_written": self.bytes_written,
            "reason": self.reason,
            "errno": self.errno,
            "path": self.path,
        }


def lock_io_error_from_result(res: LockResult) -> Optional[OSError]:
    """Build an ``OSError`` from a ``STANDBY_LOCK_IO_ERROR:<errno>`` ``LockResult``."""
    if not res.reason.startswith(STANDBY_LOCK_IO_ERROR_PREFIX):
        return None
    suffix = res.reason[len(STANDBY_LOCK_IO_ERROR_PREFIX):].strip()
    if suffix:
        try:
            err_no = int(suffix)
            if err_no > 0:
                return OSError(err_no, os.strerror(err_no), res.lock_path)
        except (ValueError, OverflowError):
            pass
    return OSError(f"Lock I/O error ({res.reason}): {res.lock_path}")


class LockContentionError(RuntimeError):
    """Raised when a non-blocking ``flock`` lock is already held by another instance."""

    def __init__(
        self,
        lock_path: str,
        *,
        owner_pid: Optional[int] = None,
        reason: str = STANDBY_LOCK_CONTENDED,
        message: Optional[str] = None,
    ) -> None:
        self.lock_path = lock_path
        self.owner_pid = owner_pid
        self.status = "STANDBY"
        self.reason = reason
        detail = message or (
            f"{reason}: {lock_path}"
            + (f" (owner_pid={owner_pid})" if owner_pid is not None else "")
        )
        super().__init__(detail)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "acquired": False,
            "status": self.status,
            "reason": self.reason,
            "lock_path": self.lock_path,
            "owner_pid": self.owner_pid,
        }


def _read_pid_from_fd(fd: int) -> Optional[int]:
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        raw = os.read(fd, 64).decode("ascii", "ignore").strip()
        if not raw:
            return None
        first_token = raw.splitlines()[0].strip()
        if ":" in first_token:
            first_token = first_token.rsplit(":", 1)[-1].strip()
        return int(first_token)
    except (OSError, ValueError):
        return None


class LabInstanceLock:
    """Reusable non-blocking ``flock`` single-instance guard for lab daemons."""

    def __init__(self, lock_path: Union[str, os.PathLike[str]]) -> None:
        self.lock_path = os.fspath(lock_path)
        self._fd: Optional[int] = None

    @property
    def locked(self) -> bool:
        return self._fd is not None

    def try_acquire(self) -> LockResult:
        """Attempt to acquire an exclusive non-blocking ``flock`` and record PID."""
        if self._fd is not None:
            return LockResult(
                acquired=True,
                status="ACQUIRED",
                reason="OK",
                lock_path=self.lock_path,
                owner_pid=os.getpid(),
            )

        abs_path = os.path.abspath(self.lock_path)
        parent = os.path.dirname(abs_path)
        if parent:
            try:
                os.makedirs(parent, exist_ok=True)
            except OSError as exc:
                return LockResult(
                    acquired=False,
                    status="STANDBY",
                    reason=f"{STANDBY_LOCK_IO_ERROR_PREFIX}{exc.errno}",
                    lock_path=self.lock_path,
                    owner_pid=None,
                )

        try:
            pre_st = os.lstat(abs_path)
        except FileNotFoundError:
            pre_st = None
        except OSError as exc:
            return LockResult(
                acquired=False,
                status="STANDBY",
                reason=f"{STANDBY_LOCK_IO_ERROR_PREFIX}{exc.errno}",
                lock_path=self.lock_path,
                owner_pid=None,
            )

        if pre_st is not None:
            if stat.S_ISLNK(pre_st.st_mode):
                return LockResult(
                    acquired=False,
                    status="STANDBY",
                    reason=STANDBY_LOCK_UNSAFE_SYMLINK,
                    lock_path=self.lock_path,
                    owner_pid=None,
                )
            if not stat.S_ISREG(pre_st.st_mode):
                return LockResult(
                    acquired=False,
                    status="STANDBY",
                    reason=STANDBY_LOCK_INVALID_FILE,
                    lock_path=self.lock_path,
                    owner_pid=None,
                )

        flags = os.O_CREAT | os.O_RDWR
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        if hasattr(os, "O_NONBLOCK"):
            flags |= os.O_NONBLOCK

        try:
            fd = os.open(abs_path, flags, 0o600)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                return LockResult(
                    acquired=False,
                    status="STANDBY",
                    reason=STANDBY_LOCK_UNSAFE_SYMLINK,
                    lock_path=self.lock_path,
                    owner_pid=None,
                )
            if exc.errno in (errno.EISDIR, errno.ENXIO):
                return LockResult(
                    acquired=False,
                    status="STANDBY",
                    reason=STANDBY_LOCK_INVALID_FILE,
                    lock_path=self.lock_path,
                    owner_pid=None,
                )
            return LockResult(
                acquired=False,
                status="STANDBY",
                reason=f"{STANDBY_LOCK_IO_ERROR_PREFIX}{exc.errno}",
                lock_path=self.lock_path,
                owner_pid=None,
            )

        try:
            st = os.fstat(fd)
        except OSError as exc:
            try:
                os.close(fd)
            except OSError:
                pass
            return LockResult(
                acquired=False,
                status="STANDBY",
                reason=f"{STANDBY_LOCK_IO_ERROR_PREFIX}{exc.errno}",
                lock_path=self.lock_path,
                owner_pid=None,
            )

        if not stat.S_ISREG(st.st_mode):
            try:
                os.close(fd)
            except OSError:
                pass
            return LockResult(
                acquired=False,
                status="STANDBY",
                reason=STANDBY_LOCK_INVALID_FILE,
                lock_path=self.lock_path,
                owner_pid=None,
            )

        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            owner_pid = _read_pid_from_fd(fd)
            try:
                os.close(fd)
            except OSError:
                pass
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                return LockResult(
                    acquired=False,
                    status="STANDBY",
                    reason=STANDBY_LOCK_CONTENDED,
                    lock_path=self.lock_path,
                    owner_pid=owner_pid,
                )
            return LockResult(
                acquired=False,
                status="STANDBY",
                reason=f"{STANDBY_LOCK_IO_ERROR_PREFIX}{exc.errno}",
                lock_path=self.lock_path,
                owner_pid=owner_pid,
            )

        pid = os.getpid()
        try:
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, f"{pid}\n".encode("ascii"))
            os.fsync(fd)
        except OSError as exc:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass
            return LockResult(
                acquired=False,
                status="STANDBY",
                reason=f"{STANDBY_LOCK_IO_ERROR_PREFIX}{exc.errno}",
                lock_path=self.lock_path,
                owner_pid=None,
            )

        self._fd = fd
        return LockResult(
            acquired=True,
            status="ACQUIRED",
            reason="OK",
            lock_path=self.lock_path,
            owner_pid=pid,
        )

    def acquire(self) -> LockResult:
        """Acquire the lock or raise ``LockContentionError`` if busy/unavailable."""
        res = self.try_acquire()
        if not res.acquired:
            raise LockContentionError(
                res.lock_path,
                owner_pid=res.owner_pid,
                reason=res.reason,
            )
        return res

    def release(self) -> None:
        """Release the ``flock`` and close the descriptor cleanly (idempotent)."""
        fd = self._fd
        if fd is None:
            return
        self._fd = None
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass

    def __enter__(self) -> "LabInstanceLock":
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


def acquire_exclusive_lock(
    lockfile_path: Union[str, os.PathLike[str]],
) -> Optional[int]:
    """Acquire a non-blocking exclusive ``flock`` via ``LabInstanceLock``.

    Refuses symlinks via ``os.path.islink`` and ``os.O_NOFOLLOW`` with mode
    ``0o600``. Returns the open file descriptor on success, or ``None`` on
    contention or unsafe path.
    """
    lock = LabInstanceLock(lockfile_path)
    res = lock.try_acquire()
    if not res.acquired:
        return None
    fd = lock._fd
    lock._fd = None
    return fd


def release_exclusive_lock(fd: Optional[int]) -> None:
    """Release and close an exclusive lock file descriptor."""
    if fd is None:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass


def is_lock_held(lock_path: Union[str, os.PathLike[str]]) -> bool:
    """Return True if another process currently holds an ``flock`` on ``lock_path``."""
    path = os.fspath(lock_path)
    try:
        pre_st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(pre_st.st_mode) or not stat.S_ISREG(pre_st.st_mode):
        return False
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    try:
        fd = os.open(path, flags)
    except OSError:
        return False
    try:
        try:
            st = os.fstat(fd)
        except OSError:
            return False
        if not stat.S_ISREG(st.st_mode):
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                return True
            return False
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


def atomic_write_bytes(
    path: Union[str, os.PathLike[str]],
    data: Union[bytes, bytearray, memoryview],
    *,
    mode: Optional[int] = None,
    dir_mode: Optional[int] = None,
    prefix: str = ".tmp_lab_",
) -> None:
    """Atomically write bytes via exclusive ``0o600`` temp file + ``os.fsync`` + ``os.replace``.

    Refuses symlink targets (including broken symlinks) with ``OSError(errno.ELOOP)``.
    """
    abs_path = os.path.abspath(os.fspath(path))
    if os.path.islink(abs_path):
        raise OSError(errno.ELOOP, "Refusing atomic write to symlink", abs_path)
    parent = os.path.dirname(abs_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
        if dir_mode is not None:
            try:
                os.chmod(parent, dir_mode)
            except OSError:
                pass
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd: Optional[int] = None
    tmp_path: Optional[str] = None
    try:
        for _ in range(32):
            candidate = os.path.join(
                parent, f"{prefix}{os.getpid()}_{uuid.uuid4().hex[:8]}.tmp"
            )
            try:
                fd = os.open(candidate, flags, 0o600)
            except FileExistsError:
                continue
            tmp_path = candidate
            break
        if fd is None or tmp_path is None:
            raise FileExistsError(
                errno.EEXIST,
                "Failed to allocate unique temporary file",
                parent,
            )
        handle = os.fdopen(fd, "wb")
        fd = None
        with handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(tmp_path, mode)
        if os.path.islink(abs_path):
            raise OSError(errno.ELOOP, "Refusing atomic write to symlink", abs_path)
        os.replace(tmp_path, abs_path)
    except BaseException:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def atomic_write_text(
    path: Union[str, os.PathLike[str]],
    content: str,
    *,
    mode: Optional[int] = None,
    dir_mode: Optional[int] = None,
    prefix: str = ".tmp_lab_",
) -> None:
    """Atomically write UTF-8 text via exclusive ``0o600`` temp file + ``os.fsync`` + ``os.replace``.

    Refuses symlink targets (including broken symlinks) with ``OSError(errno.ELOOP)``.
    """
    atomic_write_bytes(
        path,
        content.encode("utf-8"),
        mode=mode,
        dir_mode=dir_mode,
        prefix=prefix,
    )


def write_json_atomic(
    path: Union[str, os.PathLike[str]],
    payload: Any,
    *,
    indent: Optional[int] = 2,
    sort_keys: bool = True,
    separators: Optional[Tuple[str, str]] = None,
    mode: Optional[int] = None,
    dir_mode: Optional[int] = None,
    prefix: str = ".tmp_lab_",
) -> None:
    """Atomically write JSON to ``path`` via ``atomic_write_text``."""
    text = (
        json.dumps(
            payload,
            indent=indent,
            sort_keys=sort_keys,
            separators=separators,
            allow_nan=False,
        )
        + "\n"
    )
    atomic_write_text(path, text, mode=mode, dir_mode=dir_mode, prefix=prefix)


def read_regular_file_bytes(
    path: Union[str, os.PathLike[str]],
    *,
    max_bytes: int,
) -> bytes:
    """Read a regular file with parent lstat, ``O_NOFOLLOW | O_NONBLOCK``, ``S_ISREG``, and byte cap.

    Raises ``OSError`` (including ``errno.ELOOP`` for symlinks, ``errno.EISDIR`` for directories,
    ``errno.ENOTDIR`` for non-directory parents, and ``errno.EINVAL`` for FIFOs/device nodes)
    or ``ValueError`` when ``max_bytes`` is invalid or exceeded.
    """
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 0:
        raise ValueError(f"max_bytes must be a non-negative integer, got {max_bytes!r}")

    path_str = os.fspath(path)
    parent_dir = os.path.dirname(path_str) or "."
    dir_st = os.lstat(parent_dir)
    if stat.S_ISLNK(dir_st.st_mode):
        raise OSError(errno.ELOOP, "Refusing read through symlink parent directory", parent_dir)
    if not stat.S_ISDIR(dir_st.st_mode):
        raise OSError(errno.ENOTDIR, "Parent path is not a directory", parent_dir)

    pre_st = os.lstat(path_str)
    if stat.S_ISLNK(pre_st.st_mode):
        raise OSError(errno.ELOOP, "Refusing read of symlink", path_str)
    if stat.S_ISDIR(pre_st.st_mode):
        raise OSError(errno.EISDIR, "Refusing read of directory", path_str)
    if not stat.S_ISREG(pre_st.st_mode):
        raise OSError(errno.EINVAL, "Refusing read of non-regular file", path_str)

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path_str, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            if stat.S_ISDIR(st.st_mode):
                raise OSError(errno.EISDIR, "Refusing read of directory", path_str)
            raise OSError(errno.EINVAL, "Refusing read of non-regular file", path_str)
        if st.st_size > max_bytes:
            raise ValueError(
                f"file exceeds maximum allowed size ({st.st_size} > {max_bytes} bytes): {path_str}"
            )
        chunks: List[bytes] = []
        total = 0
        while True:
            remaining = max_bytes - total
            chunk = os.read(fd, min(65536, remaining + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(
                    f"file exceeds maximum allowed size (> {max_bytes} bytes): {path_str}"
                )
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def read_bounded_regular_file(
    path: Union[str, os.PathLike[str]],
    *,
    max_bytes: int,
) -> Tuple[Optional[bytes], Optional[str]]:
    """Read a regular file without following symlinks or blocking on special files.

    Checks ``os.lstat`` before opening, opens with ``O_RDONLY | O_NOFOLLOW | O_NONBLOCK``,
    verifies ``stat.S_ISREG`` on ``os.fstat(fd)``, and enforces ``max_bytes`` via both an
    early ``st_size`` check and a bounded ``os.read`` loop (so procfs files with
    ``st_size == 0`` are still size-capped).

    Returns ``(data, error_token)`` where ``error_token`` uses structured prefixes:
    ``MISSING_FILE:``, ``UNSAFE_SYMLINK:``, ``NOT_REGULAR_FILE:``,
    ``OPEN_ERROR:<errno>:``, ``READ_ERROR:<errno>:``, or ``FILE_TOO_LARGE:``.
    """
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 0:
        raise ValueError(f"max_bytes must be a non-negative integer, got {max_bytes!r}")

    p_str = os.fspath(path)
    try:
        pre_st = os.lstat(p_str)
    except FileNotFoundError:
        return None, f"MISSING_FILE:{p_str}"
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return None, f"MISSING_FILE:{p_str}"
        return None, f"OPEN_ERROR:{exc.errno}:{p_str}"

    if stat.S_ISLNK(pre_st.st_mode):
        return None, f"UNSAFE_SYMLINK:{p_str}"
    if not stat.S_ISREG(pre_st.st_mode):
        return None, f"NOT_REGULAR_FILE:{p_str}"

    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK

    try:
        fd = os.open(p_str, flags)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return None, f"MISSING_FILE:{p_str}"
        if exc.errno == errno.ELOOP:
            return None, f"UNSAFE_SYMLINK:{p_str}"
        if exc.errno in (errno.EISDIR, errno.ENXIO):
            return None, f"NOT_REGULAR_FILE:{p_str}"
        return None, f"OPEN_ERROR:{exc.errno}:{p_str}"

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, f"NOT_REGULAR_FILE:{p_str}"
        if st.st_size > max_bytes:
            return None, f"FILE_TOO_LARGE:{st.st_size}>{max_bytes}:{p_str}"
        chunks: List[bytes] = []
        total = 0
        while True:
            remaining = max_bytes - total
            try:
                chunk = os.read(fd, min(65536, remaining + 1))
            except InterruptedError:
                continue
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                return None, f"FILE_TOO_LARGE:>{max_bytes}:{p_str}"
            chunks.append(chunk)
        return b"".join(chunks), None
    except OSError as exc:
        return None, f"READ_ERROR:{exc.errno}:{p_str}"
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


@dataclasses.dataclass(frozen=True)
class JsonLoadResult:
    """Structured outcome of ``load_json_with_status``."""

    status: str
    data: Optional[Dict[str, Any]] = None
    reason: Optional[str] = None


@dataclasses.dataclass(frozen=True)
class FileReadBytesResult:
    """Structured outcome of ``read_regular_file_bytes_with_status``."""

    status: str
    data: Optional[bytes] = None
    reason: Optional[str] = None
    size_bytes: Optional[int] = None


@dataclasses.dataclass(frozen=True)
class FileReadTextResult:
    """Structured outcome of ``read_regular_file_text_with_status``."""

    status: str
    text: Optional[str] = None
    reason: Optional[str] = None
    size_bytes: Optional[int] = None


class UnsafeFilePathError(ValueError):
    """Raised when a path is a symlink, directory, FIFO, or non-regular file."""


def _open_regular_file_fd(
    path_str: str,
    *,
    max_bytes: Optional[int] = None,
    phase_out: Optional[List[str]] = None,
) -> Tuple[int, os.stat_result]:
    """Open ``path_str`` with ``O_RDONLY | O_NOFOLLOW | O_NONBLOCK`` and verify ``S_ISREG``.

    Returns ``(fd, os.fstat(fd))``. Always closes ``fd`` if validation fails.
    Raises:
    - ``FileNotFoundError`` for ``ENOENT``.
    - ``UnsafeFilePathError`` for symlinks, directories, FIFOs, device nodes,
      or other non-regular files.
    - ``ValueError`` if ``max_bytes`` is invalid or ``st_size > max_bytes``.
    - ``OSError`` for permission or other I/O errors.
    """
    if max_bytes is not None:
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 0:
            raise ValueError(f"invalid max_bytes ({max_bytes!r}) for {path_str}")

    if phase_out is not None:
        phase_out[:] = ["stat"]
    pre_st = os.lstat(path_str)
    if stat.S_ISLNK(pre_st.st_mode):
        raise UnsafeFilePathError(f"refusing symlink at {path_str}")
    if stat.S_ISDIR(pre_st.st_mode):
        raise UnsafeFilePathError(f"path is a directory, not a regular file: {path_str}")
    if not stat.S_ISREG(pre_st.st_mode):
        raise UnsafeFilePathError(f"path is not a regular file: {path_str}")

    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK

    if phase_out is not None:
        phase_out[:] = ["open"]
    try:
        fd = os.open(path_str, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise UnsafeFilePathError(f"refusing symlink at {path_str}") from exc
        if exc.errno == errno.EISDIR:
            raise UnsafeFilePathError(
                f"path is a directory, not a regular file: {path_str}"
            ) from exc
        if exc.errno == errno.ENXIO:
            raise UnsafeFilePathError(f"path is not a regular file: {path_str}") from exc
        raise

    if phase_out is not None:
        phase_out[:] = ["stat"]
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            if stat.S_ISDIR(st.st_mode):
                raise UnsafeFilePathError(
                    f"path is a directory, not a regular file: {path_str}"
                )
            raise UnsafeFilePathError(f"path is not a regular file: {path_str}")
        if max_bytes is not None and st.st_size > max_bytes:
            raise ValueError(
                f"file exceeds {max_bytes} byte limit ({st.st_size} bytes): {path_str}"
            )
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise

    return fd, st


@contextlib.contextmanager
def open_regular_file_stream(
    path: Union[str, os.PathLike[str]],
    *,
    max_bytes: Optional[int] = None,
) -> Iterator[Tuple[BinaryIO, os.stat_result]]:
    """Yield ``(binary_stream, os.fstat(fd))`` for a validated regular file.

    Opens ``path`` with ``O_RDONLY | O_NOFOLLOW | O_NONBLOCK`` and verifies
    ``stat.S_ISREG`` and optional ``max_bytes`` on the opened descriptor before
    yielding the stream.
    """
    path_str = os.fspath(path)
    fd, st = _open_regular_file_fd(path_str, max_bytes=max_bytes)
    try:
        stream = os.fdopen(fd, "rb")
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    try:
        yield stream, st
    finally:
        stream.close()


def read_regular_file_bytes_with_status(
    path: Union[str, os.PathLike[str]],
    *,
    max_bytes: int = DEFAULT_MAX_JSON_READ_BYTES,
) -> FileReadBytesResult:
    """Read a regular file without following leaf symlinks or blocking on special files.

    Enforces ``max_bytes`` via both ``os.fstat(fd).st_size`` and bounded ``os.read``
    loops (reading at most ``max_bytes + 1`` bytes), distinguishing four structured
    outcomes: ``FILE_READ_OK``, ``FILE_READ_MISSING`` (``ENOENT``),
    ``FILE_READ_UNSAFE_PATH`` (symlinks, FIFOs, directories, and device nodes),
    and ``FILE_READ_ERROR`` (size cap exceeded, permission error, or I/O error).
    """
    path_str = os.fspath(path)
    phase: List[str] = ["stat"]
    try:
        fd, _st = _open_regular_file_fd(
            path_str, max_bytes=max_bytes, phase_out=phase
        )
    except FileNotFoundError:
        return FileReadBytesResult(status=FILE_READ_MISSING, data=None, reason=None)
    except UnsafeFilePathError as exc:
        return FileReadBytesResult(
            status=FILE_READ_UNSAFE_PATH, data=None, reason=str(exc)
        )
    except ValueError as exc:
        return FileReadBytesResult(status=FILE_READ_ERROR, data=None, reason=str(exc))
    except OSError as exc:
        return FileReadBytesResult(
            status=FILE_READ_ERROR,
            data=None,
            reason=f"cannot {phase[0]} {path_str}: {exc.strerror or exc}",
        )

    try:
        chunks: List[bytes] = []
        total = 0
        while True:
            remaining = max_bytes - total
            chunk = os.read(fd, min(65536, remaining + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                return FileReadBytesResult(
                    status=FILE_READ_ERROR,
                    data=None,
                    reason=f"file exceeds {max_bytes} byte limit: {path_str}",
                )
            chunks.append(chunk)
        raw = b"".join(chunks)
        return FileReadBytesResult(
            status=FILE_READ_OK,
            data=raw,
            reason=None,
            size_bytes=len(raw),
        )
    except OSError as exc:
        return FileReadBytesResult(
            status=FILE_READ_ERROR,
            data=None,
            reason=f"cannot read {path_str}: {exc.strerror or exc}",
        )
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def read_regular_file_text_with_status(
    path: Union[str, os.PathLike[str]],
    *,
    max_bytes: int = DEFAULT_MAX_JSON_READ_BYTES,
    encoding: str = "utf-8",
    errors: str = "strict",
) -> FileReadTextResult:
    """Read and strictly decode a bounded regular text file with structured status."""
    raw_res = read_regular_file_bytes_with_status(path, max_bytes=max_bytes)
    if raw_res.status != FILE_READ_OK or raw_res.data is None:
        return FileReadTextResult(
            status=raw_res.status,
            text=None,
            reason=raw_res.reason,
            size_bytes=raw_res.size_bytes,
        )
    path_str = os.fspath(path)
    try:
        text = raw_res.data.decode(encoding, errors=errors)
    except UnicodeDecodeError as exc:
        return FileReadTextResult(
            status=FILE_READ_ERROR,
            text=None,
            reason=f"invalid {encoding} encoding in {path_str}: {exc}",
            size_bytes=raw_res.size_bytes,
        )
    return FileReadTextResult(
        status=FILE_READ_OK,
        text=text,
        reason=None,
        size_bytes=raw_res.size_bytes,
    )


def _read_regular_file_bytes_with_status(
    path: Union[str, os.PathLike[str]],
    *,
    max_bytes: int,
) -> Tuple[Optional[bytes], str, Optional[str]]:
    """Backward-compatible internal wrapper mapping file read status to ``JSON_LOAD_*``."""
    res = read_regular_file_bytes_with_status(path, max_bytes=max_bytes)
    if res.status == FILE_READ_OK:
        return res.data, JSON_LOAD_OK, None
    if res.status == FILE_READ_MISSING:
        return None, JSON_LOAD_MISSING, None
    return None, JSON_LOAD_ERROR, res.reason


def _read_regular_file_bytes(
    path: Union[str, os.PathLike[str]],
    *,
    max_bytes: int,
) -> Optional[bytes]:
    """Read a regular file without following leaf symlinks or blocking on special files.

    Enforces ``max_bytes`` via both ``os.fstat(fd).st_size`` and bounded ``os.read``
    loops, returning ``None`` on refusal or I/O error and always closing ``fd``.
    """
    raw, _status, _reason = _read_regular_file_bytes_with_status(
        path, max_bytes=max_bytes
    )
    return raw


def _reject_json_constant(token: str) -> Any:
    """Reject non-standard RFC 8259 JSON constants (NaN, Infinity, -Infinity)."""
    raise ValueError(f"non-standard JSON constant not allowed: {token}")


def load_json_with_status(
    path: Union[str, os.PathLike[str]],
    *,
    max_bytes: int = DEFAULT_MAX_JSON_READ_BYTES,
) -> JsonLoadResult:
    """Load a JSON object file, distinguishing missing files from invalid/unreadable ones."""
    text_res = read_regular_file_text_with_status(
        path,
        max_bytes=max_bytes,
        encoding="utf-8",
        errors="strict",
    )
    if text_res.status == FILE_READ_MISSING:
        return JsonLoadResult(status=JSON_LOAD_MISSING, data=None, reason=None)
    if text_res.status != FILE_READ_OK or text_res.text is None:
        return JsonLoadResult(
            status=JSON_LOAD_ERROR,
            data=None,
            reason=text_res.reason,
        )
    path_str = os.fspath(path)
    try:
        data = json.loads(text_res.text, parse_constant=_reject_json_constant)
    except ValueError as exc:
        return JsonLoadResult(
            status=JSON_LOAD_ERROR,
            data=None,
            reason=f"invalid JSON at {path_str}: {exc}",
        )
    if not isinstance(data, dict):
        return JsonLoadResult(
            status=JSON_LOAD_ERROR,
            data=None,
            reason=(
                f"expected JSON object at {path_str}, got {type(data).__name__}"
            ),
        )
    return JsonLoadResult(status=JSON_LOAD_OK, data=data, reason=None)


def load_json_opt(
    path: Union[str, os.PathLike[str]],
    *,
    max_bytes: int = DEFAULT_MAX_JSON_READ_BYTES,
) -> Optional[Dict[str, Any]]:
    """Load a JSON object file if present, regular, bounded, and valid, else return None."""
    res = load_json_with_status(path, max_bytes=max_bytes)
    if res.status != JSON_LOAD_OK:
        return None
    return res.data


def load_jsonl(
    path: Union[str, os.PathLike[str]],
    *,
    skip_invalid: bool = False,
    max_bytes: int = DEFAULT_MAX_JSONL_READ_BYTES,
) -> List[Dict[str, Any]]:
    """Read a regular, size-bounded JSONL file into a list of dicts, skipping blank lines."""
    raw = _read_regular_file_bytes(path, max_bytes=max_bytes)
    if raw is None:
        return []
    out: List[Dict[str, Any]] = []
    for raw_line in raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n").split(b"\n"):
        if not raw_line.strip():
            continue
        try:
            text = raw_line.decode("utf-8", errors="strict").strip()
            if not text:
                continue
            obj = json.loads(text, parse_constant=_reject_json_constant)
        except (UnicodeDecodeError, ValueError):
            if skip_invalid:
                continue
            raise
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _read_vmrss_kb(status_path: Path) -> Optional[int]:
    try:
        text = status_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("VmRSS:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                return int(parts[1])
    return None


def measure_self_rss_mb(
    proc_root: Union[str, os.PathLike[str]] = "/proc",
) -> Optional[float]:
    """Return current process VmRSS in MiB, or None if unreadable."""
    kb = _read_vmrss_kb(Path(proc_root) / str(os.getpid()) / "status")
    if kb is None:
        return None
    return round(kb / 1024.0, 2)


def measure_pipeline_rss_mb(
    proc_root: Union[str, os.PathLike[str]] = "/proc",
    patterns: Sequence[str] = (),
) -> Tuple[float, Dict[str, float]]:
    """Measure combined RSS (MiB) of matching processes in ``proc_root``."""
    root = Path(proc_root)
    if not root.is_dir():
        return 0.0, {}

    per_proc: Dict[str, float] = {}
    total_kb = 0
    my_pid = os.getpid()

    for entry in os.listdir(root):
        if not entry.isdigit():
            continue
        pid = int(entry)
        pdir = root / entry
        try:
            raw_cmd = (pdir / "cmdline").read_bytes()
        except OSError:
            continue
        cmdline = " ".join(
            tok.decode("utf-8", "replace") for tok in raw_cmd.split(b"\0") if tok
        )
        matched = pid == my_pid or any(pat in cmdline for pat in patterns)
        if not matched:
            continue
        kb = _read_vmrss_kb(pdir / "status")
        if kb is None:
            continue
        total_kb += kb
        label = f"{pid}:{cmdline[:60]}" if cmdline else f"{pid}:self"
        per_proc[label] = round(kb / 1024.0, 2)

    return round(total_kb / 1024.0, 2), per_proc


def append_regular_bytes(
    path: Union[str, os.PathLike[str]],
    data: Union[bytes, bytearray, memoryview],
    *,
    mode: int = 0o644,
    fsync: bool = False,
    create_parent: bool = True,
) -> int:
    """Safely append raw bytes to a regular file, refusing symlinks and special files.

    Raises ``OSError(errno.ELOOP, ...)`` when ``path`` is a symlink and
    ``OSError(errno.EINVAL, ...)`` when ``path`` (or the opened descriptor) is
    not a regular file. Always closes raw file descriptors cleanly on error.
    """
    path_str = os.fspath(path)
    if os.path.islink(path_str):
        raise OSError(errno.ELOOP, "refusing symlink target", path_str)

    try:
        pre_st = os.lstat(path_str)
    except FileNotFoundError:
        pre_st = None

    if pre_st is not None:
        if stat.S_ISLNK(pre_st.st_mode):
            raise OSError(errno.ELOOP, "refusing symlink target", path_str)
        if not stat.S_ISREG(pre_st.st_mode):
            raise OSError(errno.EINVAL, "not a regular file", path_str)

    if create_parent:
        parent = os.path.dirname(os.path.abspath(path_str))
        if parent:
            os.makedirs(parent, exist_ok=True)

    payload = bytes(data)
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_APPEND
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        fd = os.open(path_str, flags, mode)
    except OSError as exc:
        if exc.errno in (errno.EISDIR, errno.ENXIO):
            raise OSError(errno.EINVAL, "not a regular file", path_str) from exc
        raise

    fd_owned = True
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, "not a regular file", path_str)
        fh = os.fdopen(fd, "ab")
        fd_owned = False
        with fh:
            fh.write(payload)
            fh.flush()
            if fsync:
                os.fsync(fh.fileno())
    except BaseException:
        if fd_owned:
            try:
                os.close(fd)
            except OSError:
                pass
        raise
    return len(payload)


class _RecordTooLargeError(ValueError):
    """Internal ValueError subclass for JSONL records exceeding writer caps."""


def _is_regular_file_nofollow(path: str) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode)


def _validate_rotation_dst(path: str) -> None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        raise OSError(errno.ELOOP, "refusing symlink rotation target", path)
    if not stat.S_ISREG(st.st_mode):
        raise OSError(errno.EINVAL, "not a regular file", path)


class RotatingJsonlWriter:
    """Size-bounded rotating JSONL writer keeping total bytes strictly capped.

    Supports configuring either ``max_file_bytes`` (per segment) or
    ``max_total_bytes`` (aggregate cap across active file + ``backup_count``
    rotated archives ``.1 .. .N``).
    """

    def __init__(
        self,
        path: Union[str, os.PathLike[str]],
        *,
        max_file_bytes: Optional[int] = None,
        backup_count: int = DEFAULT_JSONL_BACKUPS,
        max_total_bytes: Optional[int] = None,
    ) -> None:
        if backup_count < 0:
            raise ValueError("backup_count must be >= 0")
        self.path = os.fspath(path)
        self.backup_count = int(backup_count)

        if max_file_bytes is not None:
            if int(max_file_bytes) < 256:
                raise ValueError("max_file_bytes must be >= 256")
            self.max_file_bytes = int(max_file_bytes)
            self.segment_cap = self.max_file_bytes
            if max_total_bytes is not None:
                if int(max_total_bytes) < 256:
                    raise ValueError("max_total_bytes must be >= 256")
                if self.max_file_bytes > int(max_total_bytes):
                    raise ValueError("max_file_bytes must be <= max_total_bytes")
                self.max_total_bytes = int(max_total_bytes)
            else:
                self.max_total_bytes = self.segment_cap * (self.backup_count + 1)
        elif max_total_bytes is not None:
            if int(max_total_bytes) < 512:
                raise ValueError("max_total_bytes must be >= 512")
            self.max_total_bytes = int(max_total_bytes)
            self.segment_cap = max(256, self.max_total_bytes // (self.backup_count + 1))
            self.max_file_bytes = self.segment_cap
        else:
            self.max_total_bytes = DEFAULT_MAX_JSONL_BYTES
            self.segment_cap = max(256, self.max_total_bytes // (self.backup_count + 1))
            self.max_file_bytes = self.segment_cap

    def _rotate(self) -> None:
        if self.backup_count == 0:
            if _is_regular_file_nofollow(self.path):
                try:
                    os.unlink(self.path)
                except OSError:
                    pass
            return

        moves: List[Tuple[str, str]] = []
        for idx in range(self.backup_count, 1, -1):
            src = f"{self.path}.{idx - 1}"
            dst = f"{self.path}.{idx}"
            if _is_regular_file_nofollow(src):
                moves.append((src, dst))

        if _is_regular_file_nofollow(self.path):
            moves.append((self.path, f"{self.path}.1"))

        for _src, dst in moves:
            _validate_rotation_dst(dst)

        for src, dst in moves:
            _validate_rotation_dst(dst)
            os.replace(src, dst)

    def _enforce_total_cap(self, reserve_bytes: int = 0) -> None:
        budget = max(0, self.max_total_bytes - max(0, reserve_bytes))
        for idx in range(self.backup_count, 0, -1):
            if self.total_bytes() <= budget:
                return
            candidate = f"{self.path}.{idx}"
            if _is_regular_file_nofollow(candidate):
                try:
                    os.unlink(candidate)
                except OSError:
                    pass

    def append(self, record: Any) -> int:
        """Append one compact JSON record, rotating before exceeding the cap."""
        abs_path = os.path.abspath(self.path)
        if os.path.islink(abs_path):
            raise OSError(errno.ELOOP, "refusing symlink target", self.path)

        try:
            st = os.lstat(abs_path)
        except FileNotFoundError:
            current_size = 0
        else:
            if stat.S_ISLNK(st.st_mode):
                raise OSError(errno.ELOOP, "refusing symlink target", self.path)
            if not stat.S_ISREG(st.st_mode):
                raise OSError(errno.EINVAL, "not a regular file", self.path)
            current_size = st.st_size

        line = (
            json.dumps(
                record,
                separators=(",", ":"),
                sort_keys=True,
                allow_nan=False,
            )
            + "\n"
        ).encode("utf-8")

        max_record_bytes = min(self.segment_cap, self.max_total_bytes)
        if len(line) > max_record_bytes:
            raise _RecordTooLargeError(
                f"serialized JSONL record ({len(line)} bytes) exceeds cap "
                f"({max_record_bytes} bytes)"
            )

        parent = os.path.dirname(abs_path)
        if parent:
            os.makedirs(parent, exist_ok=True)

        if current_size > 0 and (
            current_size + len(line) > self.segment_cap
            or current_size + len(line) > self.max_total_bytes
        ):
            self._rotate()

        if self.total_bytes() + len(line) > self.max_total_bytes:
            self._enforce_total_cap(reserve_bytes=len(line))

        append_regular_bytes(abs_path, line, create_parent=False)

        if self.total_bytes() > self.max_total_bytes:
            self._enforce_total_cap()

        return len(line)

    def try_append(self, record: Any) -> JsonlAppendResult:
        """Append one compact JSON record, catching errors into a structured result.

        Delegates to :meth:`append` so symlink, non-regular file, rotation,
        serialization, and total-byte cap checks remain identical without
        raising ``OSError``, ``ValueError``, or ``TypeError``.
        """
        try:
            written = self.append(record)
        except _RecordTooLargeError:
            return JsonlAppendResult(
                ok=False,
                bytes_written=0,
                reason=EVENT_LOG_RECORD_TOO_LARGE,
                errno=None,
                path=self.path,
            )
        except (ValueError, TypeError):
            return JsonlAppendResult(
                ok=False,
                bytes_written=0,
                reason=EVENT_LOG_SERIALIZATION_ERROR,
                errno=None,
                path=self.path,
            )
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                reason = EVENT_LOG_UNSAFE_SYMLINK
            elif exc.errno == errno.EINVAL:
                reason = EVENT_LOG_NON_REGULAR
            else:
                reason = f"{EVENT_LOG_IO_ERROR_PREFIX}{exc.errno}"
            return JsonlAppendResult(
                ok=False,
                bytes_written=0,
                reason=reason,
                errno=exc.errno,
                path=self.path,
            )
        return JsonlAppendResult(
            ok=True,
            bytes_written=written,
            reason=EVENT_LOG_OK,
            errno=None,
            path=self.path,
        )

    write = append

    def total_bytes(self) -> int:
        """Return aggregate bytes on disk across active file and rotated backups."""
        total = 0
        paths = [self.path] + [
            f"{self.path}.{i}" for i in range(1, self.backup_count + 1)
        ]
        for p in paths:
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                total += st.st_size
        return total


def append_jsonl(
    path: Union[str, os.PathLike[str]],
    record: Any,
    *,
    max_file_bytes: Optional[int] = None,
    max_total_bytes: Optional[int] = None,
    backup_count: int = DEFAULT_JSONL_BACKUPS,
    writer: Optional[RotatingJsonlWriter] = None,
) -> int:
    """Append a single compact JSON record through ``RotatingJsonlWriter``."""
    target_writer = writer or RotatingJsonlWriter(
        path,
        max_file_bytes=max_file_bytes,
        max_total_bytes=max_total_bytes,
        backup_count=backup_count,
    )
    return target_writer.append(record)


def _validate_identifier(name: str, kind: str) -> str:
    if not name or not _IDENT_RE.match(name):
        raise ValueError(f"Invalid SQLite {kind} identifier: {name!r}")
    return name


def _resolve_db_path(
    conn: sqlite3.Connection, db_path: Optional[Union[str, os.PathLike[str]]]
) -> Optional[str]:
    if db_path is not None:
        return os.fspath(db_path)
    try:
        for row in conn.execute("PRAGMA database_list"):
            if len(row) >= 3 and row[1] == "main" and row[2]:
                return str(row[2])
    except sqlite3.Error:
        pass
    return None


def _regular_file_bytes(path: Union[str, os.PathLike[str]]) -> int:
    """Return file size in bytes iff ``path`` is a regular file (never following symlinks)."""
    try:
        st = os.lstat(path)
    except OSError:
        return 0
    return st.st_size if stat.S_ISREG(st.st_mode) else 0


def sqlite_db_bytes(db_path: Union[str, os.PathLike[str]]) -> int:
    """Return total bytes occupied by a SQLite DB plus its ``-wal`` and ``-shm`` files."""
    base = os.fspath(db_path)
    return sum(_regular_file_bytes(base + suffix) for suffix in ("", "-wal", "-shm"))


def _sqlite_live_bytes(
    conn: sqlite3.Connection, db_path: Union[str, os.PathLike[str]]
) -> int:
    """Estimate post-VACUUM SQLite DB bytes from live (non-freelist) pages plus ``-shm``."""
    base = os.fspath(db_path)
    if _regular_file_bytes(base) == 0:
        return _regular_file_bytes(base + "-shm")
    try:
        page_count_row = conn.execute("PRAGMA page_count").fetchone()
        freelist_row = conn.execute("PRAGMA freelist_count").fetchone()
        page_size_row = conn.execute("PRAGMA page_size").fetchone()
    except sqlite3.Error:
        return sqlite_db_bytes(db_path)
    if not page_count_row or not freelist_row or not page_size_row:
        return sqlite_db_bytes(db_path)
    live_pages = max(0, int(page_count_row[0]) - int(freelist_row[0]))
    live_bytes = live_pages * int(page_size_row[0])
    live_bytes += _regular_file_bytes(base + "-shm")
    return live_bytes


def _get_auto_vacuum_mode(conn: sqlite3.Connection) -> Optional[int]:
    try:
        row = conn.execute("PRAGMA auto_vacuum").fetchone()
    except sqlite3.Error:
        return None
    if not row:
        return None
    try:
        return int(row[0])
    except (TypeError, ValueError):
        return None


def _get_freelist_count(conn: sqlite3.Connection) -> int:
    try:
        row = conn.execute("PRAGMA freelist_count").fetchone()
    except sqlite3.Error:
        return 0
    if not row:
        return 0
    try:
        return max(0, int(row[0]))
    except (TypeError, ValueError):
        return 0


def _try_incremental_vacuum(conn: sqlite3.Connection) -> bool:
    """Reclaim freelist pages incrementally when ``auto_vacuum=INCREMENTAL`` is active."""
    if _get_auto_vacuum_mode(conn) != 2:
        return False
    if _get_freelist_count(conn) <= 0:
        return False
    try:
        conn.execute("PRAGMA incremental_vacuum").fetchall()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return True
    except sqlite3.OperationalError:
        return False


def _allocate_proportional_batches(
    table_counts: Sequence[Tuple[str, str, int]],
    budget: int,
) -> List[Tuple[str, str, int]]:
    """Allocate up to ``budget`` deletions proportionally by table row count.

    Uses largest-remainder rounding so the sum of allocations equals
    ``min(budget, total_rows)`` and no table is allocated more rows than it
    currently has. Returned entries are ordered by descending allocation (then
    descending row count) with zero-allocation tables omitted so the largest
    contributors absorb deletions first.
    """
    non_empty = [(tbl, col, cnt) for tbl, col, cnt in table_counts if cnt > 0]
    if not non_empty or budget <= 0:
        return []
    total_rows = sum(cnt for _, _, cnt in non_empty)
    round_budget = min(budget, total_rows)
    if len(non_empty) == 1:
        tbl, col, _ = non_empty[0]
        return [(tbl, col, round_budget)]

    allocs: List[int] = []
    remainders: List[Tuple[int, int, int]] = []  # (-rem, -cnt, idx)
    for idx, (_tbl, _col, cnt) in enumerate(non_empty):
        num = round_budget * cnt
        alloc = num // total_rows
        rem = num % total_rows
        allocs.append(alloc)
        remainders.append((-rem, -cnt, idx))

    leftover = round_budget - sum(allocs)
    if leftover > 0:
        remainders.sort()
        for _, _, idx in remainders[:leftover]:
            allocs[idx] += 1

    plan = [
        (non_empty[idx][0], non_empty[idx][1], allocs[idx], non_empty[idx][2])
        for idx in range(len(non_empty))
        if allocs[idx] > 0
    ]
    plan.sort(key=lambda item: (-item[2], -item[3]))
    return [(tbl, col, alloc) for tbl, col, alloc, _ in plan]


def prune_sqlite_tables(
    conn: sqlite3.Connection,
    tables: Sequence[Union[str, Tuple[str, str], Tuple[str, str, float]]],
    *,
    now: Optional[float] = None,
    retention_s: float = DEFAULT_SQLITE_RETENTION_S,
    table_retention_s: Optional[Mapping[str, float]] = None,
    max_db_bytes: Optional[int] = DEFAULT_SQLITE_MAX_BYTES,
    db_path: Optional[Union[str, os.PathLike[str]]] = None,
    batch_size: int = DEFAULT_SQLITE_PRUNE_BATCH,
    max_batches: int = DEFAULT_SQLITE_MAX_BATCHES,
    min_valid_epoch: float = MIN_SYNCED_EPOCH_S,
    skip_missing_tables: bool = False,
    always_checkpoint: bool = False,
    size_cap_exclude_tables: Optional[Iterable[str]] = None,
    table_tiers: Optional[Mapping[str, int]] = None,
    table_min_recency_s: Optional[Mapping[str, float]] = None,
) -> Dict[str, Any]:
    """Prune expired SQLite rows in bounded batches with clock-sync and size guards.

    ``tables`` entries may be ``table_name`` (defaults to column ``"ts"``),
    ``(table_name, ts_col)``, or ``(table_name, ts_col, per_table_retention_s)``.
    Optional ``table_retention_s`` also maps table names to per-table retention
    windows when not specified inline in a 3-tuple.
    Optional ``size_cap_exclude_tables`` specifies table names that participate
    in time-based retention (Step 2) but are excluded from size-cap eviction
    (Step 4).
    Optional ``table_tiers`` maps table names to integer size-cap eviction tiers
    (lower tier pruned first; defaults to ``0``).
    Optional ``table_min_recency_s`` maps table names to a minimum recency floor
    in seconds during size-cap pruning so rows with ``<ts_col> >= now - floor``
    are never evicted by size-cap rounds.

    Steps:
    1. Skip pruning if ``now`` is before clock sync (``now < max(max_retention_s, min_valid_epoch)``).
    2. Delete expired rows (``<ts_col> < now - table_retention``) in bounded batches per table.
    3. Run ``PRAGMA wal_checkpoint(TRUNCATE)`` when rows were deleted (or ``always_checkpoint``).
    4. If ``max_db_bytes`` is set and total DB bytes exceed the ceiling, allocate
       each size-cap round proportionally by current eligible row count across
       non-excluded tables per ascending eviction tier (stopping as soon as
       estimated live bytes fall at or below the ceiling), checkpoint WAL,
       prefer ``PRAGMA incremental_vacuum``, and fall back to ``VACUUM`` only if
       disk usage still exceeds the ceiling.
    """
    ts_now = time.time() if now is None else require_finite_float(now, "now")
    default_retention = require_non_negative_float(retention_s, "retention_s")
    validated_min_epoch = require_non_negative_float(
        min_valid_epoch, "min_valid_epoch"
    )
    batch_lim = require_int(batch_size, "batch_size", min_value=1)
    rounds_lim = require_int(max_batches, "max_batches", min_value=1)
    validated_max_db_bytes = (
        None
        if max_db_bytes is None
        else require_int(max_db_bytes, "max_db_bytes", min_value=0)
    )

    validated_table_retention: Dict[str, float] = {}
    if table_retention_s is not None:
        for tbl_key, win_val in table_retention_s.items():
            validated_table_retention[tbl_key] = require_non_negative_float(
                win_val, f"table_retention_s[{tbl_key!r}]"
            )

    validated_size_cap_exclude: set[str] = set()
    if size_cap_exclude_tables is not None:
        if isinstance(size_cap_exclude_tables, (str, bytes)):
            raise ValueError(
                "size_cap_exclude_tables must be a collection of table names, not str/bytes"
            )
        try:
            exclude_iter = iter(size_cap_exclude_tables)
        except TypeError as exc:
            raise ValueError(
                f"size_cap_exclude_tables must be an iterable of table names, got {size_cap_exclude_tables!r}"
            ) from exc
        for tbl_key in exclude_iter:
            if not isinstance(tbl_key, str):
                raise ValueError(
                    f"size_cap_exclude_tables entries must be str, got {tbl_key!r}"
                )
            validated_size_cap_exclude.add(_validate_identifier(tbl_key, "table"))

    validated_table_tiers: Dict[str, int] = {}
    if table_tiers is not None:
        for tbl_key, tier_val in table_tiers.items():
            validated_table_tiers[tbl_key] = require_int(
                tier_val, f"table_tiers[{tbl_key!r}]", min_value=0
            )

    validated_table_min_recency: Dict[str, float] = {}
    if table_min_recency_s is not None:
        for tbl_key, floor_val in table_min_recency_s.items():
            validated_table_min_recency[tbl_key] = require_non_negative_float(
                floor_val, f"table_min_recency_s[{tbl_key!r}]"
            )

    normalized: list[Tuple[str, str, float]] = []
    for entry in tables:
        if isinstance(entry, tuple):
            if len(entry) == 3:
                tbl, col, win_raw = entry
                win = require_non_negative_float(
                    win_raw, f"tables[{tbl!r}] retention_s"
                )
            elif len(entry) == 2:
                tbl, col = entry
                win = validated_table_retention.get(tbl, default_retention)
            else:
                raise ValueError(f"Invalid table spec tuple length: {entry!r}")
        else:
            tbl, col = entry, "ts"
            win = validated_table_retention.get(tbl, default_retention)
        normalized.append(
            (_validate_identifier(tbl, "table"), _validate_identifier(col, "column"), win)
        )

    resolved_path = _resolve_db_path(conn, db_path)

    max_retention = max((win for _, _, win in normalized), default=default_retention)
    effective_min_epoch = max(default_retention, max_retention, validated_min_epoch)
    if ts_now < effective_min_epoch:
        return {
            "skipped": True,
            "reason": "clock_unsynced",
            "deleted": 0,
            "size_pruned": 0,
            "per_table": {tbl: 0 for tbl, _, _ in normalized},
            "db_bytes": sqlite_db_bytes(resolved_path) if resolved_path else None,
        }

    if skip_missing_tables:
        existing = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        active = [(tbl, col, win) for tbl, col, win in normalized if tbl in existing]
    else:
        active = normalized

    per_table: Dict[str, int] = {tbl: 0 for tbl, _, _ in normalized}
    total_deleted = 0

    for tbl, col, win in active:
        cutoff = ts_now - win
        for _ in range(rounds_lim):
            cur = conn.execute(
                f"DELETE FROM {tbl} WHERE rowid IN ("
                f"SELECT rowid FROM {tbl} WHERE {col} < ? LIMIT ?"
                f")",
                (cutoff, batch_lim),
            )
            deleted = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
            conn.commit()
            per_table[tbl] += deleted
            total_deleted += deleted
            if deleted < batch_lim:
                break

    if total_deleted > 0 or always_checkpoint:
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.OperationalError:
            pass

    size_pruned = 0
    if (
        validated_max_db_bytes is not None
        and validated_max_db_bytes > 0
        and resolved_path
        and active
    ):
        ceiling = validated_max_db_bytes
        if sqlite_db_bytes(resolved_path) > ceiling:
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.OperationalError:
                pass
        if sqlite_db_bytes(resolved_path) > ceiling:
            size_cap_active = [
                item for item in active if item[0] not in validated_size_cap_exclude
            ]
            tier_groups: Dict[int, List[Tuple[str, str, float]]] = {}
            for item in size_cap_active:
                tbl = item[0]
                tier = validated_table_tiers.get(tbl, 0)
                tier_groups.setdefault(tier, []).append(item)

            rounds_used = 0
            ceiling_reached = _sqlite_live_bytes(conn, resolved_path) <= ceiling
            for tier in sorted(tier_groups):
                if ceiling_reached or rounds_used >= rounds_lim:
                    break
                tier_tables = tier_groups[tier]
                while rounds_used < rounds_lim and not ceiling_reached:
                    if _sqlite_live_bytes(conn, resolved_path) <= ceiling:
                        ceiling_reached = True
                        break
                    table_counts: List[Tuple[str, str, int]] = []
                    for tbl, col, _ in tier_tables:
                        min_rec = validated_table_min_recency.get(tbl, 0.0)
                        if min_rec > 0.0:
                            cnt_row = conn.execute(
                                f"SELECT COUNT(*) FROM {tbl} WHERE {col} < ?",
                                (ts_now - min_rec,),
                            ).fetchone()
                        else:
                            cnt_row = conn.execute(
                                f"SELECT COUNT(*) FROM {tbl}"
                            ).fetchone()
                        cnt = int(cnt_row[0]) if cnt_row and cnt_row[0] else 0
                        table_counts.append((tbl, col, cnt))
                    round_plan = _allocate_proportional_batches(table_counts, batch_lim)
                    if not round_plan:
                        break
                    round_deleted = 0
                    for tbl, col, tbl_limit in round_plan:
                        if _sqlite_live_bytes(conn, resolved_path) <= ceiling:
                            ceiling_reached = True
                            break
                        min_rec = validated_table_min_recency.get(tbl, 0.0)
                        if min_rec > 0.0:
                            cur = conn.execute(
                                f"DELETE FROM {tbl} WHERE rowid IN ("
                                f"SELECT rowid FROM {tbl} WHERE {col} < ? "
                                f"ORDER BY {col} ASC, rowid ASC LIMIT ?"
                                f")",
                                (ts_now - min_rec, tbl_limit),
                            )
                        else:
                            cur = conn.execute(
                                f"DELETE FROM {tbl} WHERE rowid IN ("
                                f"SELECT rowid FROM {tbl} ORDER BY {col} ASC, rowid ASC LIMIT ?"
                                f")",
                                (tbl_limit,),
                            )
                        deleted = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
                        conn.commit()
                        per_table[tbl] += deleted
                        total_deleted += deleted
                        size_pruned += deleted
                        round_deleted += deleted
                        if deleted > 0 and _sqlite_live_bytes(conn, resolved_path) <= ceiling:
                            ceiling_reached = True
                            break
                    if round_deleted == 0:
                        break
                    rounds_used += 1
            if size_pruned > 0:
                try:
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except sqlite3.OperationalError:
                    pass
            if sqlite_db_bytes(resolved_path) > ceiling:
                _try_incremental_vacuum(conn)
            if sqlite_db_bytes(resolved_path) > ceiling and (
                size_pruned > 0
                or total_deleted > 0
                or _get_freelist_count(conn) > 0
                or _get_auto_vacuum_mode(conn) not in (None, 2)
            ):
                try:
                    if _get_auto_vacuum_mode(conn) != 2:
                        conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
                    conn.execute("VACUUM")
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except sqlite3.OperationalError:
                    pass

    return {
        "skipped": False,
        "reason": "ok",
        "deleted": total_deleted,
        "size_pruned": size_pruned,
        "per_table": per_table,
        "db_bytes": sqlite_db_bytes(resolved_path) if resolved_path else None,
    }


__all__ = [
    "DEFAULT_JSONL_BACKUPS",
    "DEFAULT_MAX_JSONL_BYTES",
    "DEFAULT_MAX_JSONL_READ_BYTES",
    "DEFAULT_MAX_JSON_READ_BYTES",
    "DEFAULT_RUNTIME_ROOT",
    "DEFAULT_SQLITE_MAX_BATCHES",
    "DEFAULT_SQLITE_MAX_BYTES",
    "DEFAULT_SQLITE_PRUNE_BATCH",
    "DEFAULT_SQLITE_RETENTION_S",
    "ENV_RUNTIME_ROOT",
    "EVENT_LOG_DEGRADED",
    "EVENT_LOG_IO_ERROR_PREFIX",
    "EVENT_LOG_NON_REGULAR",
    "EVENT_LOG_OK",
    "EVENT_LOG_RECORD_TOO_LARGE",
    "EVENT_LOG_SERIALIZATION_ERROR",
    "EVENT_LOG_UNSAFE_SYMLINK",
    "FILE_READ_ERROR",
    "FILE_READ_MISSING",
    "FILE_READ_OK",
    "FILE_READ_UNSAFE_PATH",
    "FileReadBytesResult",
    "FileReadTextResult",
    "JSON_LOAD_ERROR",
    "JSON_LOAD_MISSING",
    "JSON_LOAD_OK",
    "JsonLoadResult",
    "JsonlAppendResult",
    "LabInstanceLock",
    "LockContentionError",
    "LockResult",
    "MIN_SYNCED_EPOCH_S",
    "RotatingJsonlWriter",
    "STANDBY_LOCK_CONTENDED",
    "STANDBY_LOCK_INVALID_FILE",
    "STANDBY_LOCK_IO_ERROR_PREFIX",
    "STANDBY_LOCK_UNSAFE_SYMLINK",
    "UNVERIFIED_ON_DEVICE_ASSUMPTIONS",
    "UnsafeFilePathError",
    "acquire_exclusive_lock",
    "append_jsonl",
    "append_regular_bytes",
    "atomic_write_text",
    "get_runtime_root",
    "is_lock_held",
    "is_opt_in_enabled",
    "lab_runtime_dir",
    "lab_runtime_path",
    "load_json_opt",
    "load_json_with_status",
    "load_jsonl",
    "lock_io_error_from_result",
    "measure_pipeline_rss_mb",
    "measure_self_rss_mb",
    "open_regular_file_stream",
    "prune_sqlite_tables",
    "read_bounded_regular_file",
    "read_regular_file_bytes",
    "read_regular_file_bytes_with_status",
    "read_regular_file_text_with_status",
    "release_exclusive_lock",
    "sqlite_db_bytes",
    "utc_iso",
    "write_json_atomic",
]
