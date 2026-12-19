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
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple, Union

try:
    from deck import safe_io
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _deck_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _deck_dir not in sys.path:
        sys.path.insert(0, _deck_dir)
    import safe_io

DEFAULT_RUNTIME_ROOT = "/data/local/lab"
ENV_RUNTIME_ROOT = "DECK_LAB_RUNTIME_ROOT"

STANDBY_LOCK_CONTENDED = "STANDBY_LOCK_CONTENDED"

DEFAULT_MAX_JSONL_BYTES = 10 * 1024 * 1024  # 10 MiB total cap per JSONL stream
DEFAULT_JSONL_BACKUPS = 2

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
            os.makedirs(parent, exist_ok=True)

        if os.path.islink(abs_path):
            return LockResult(
                acquired=False,
                status="STANDBY",
                reason="STANDBY_LOCK_UNSAFE_SYMLINK",
                lock_path=self.lock_path,
                owner_pid=None,
            )

        flags = os.O_CREAT | os.O_RDWR
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW

        try:
            fd = os.open(abs_path, flags, 0o600)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                return LockResult(
                    acquired=False,
                    status="STANDBY",
                    reason="STANDBY_LOCK_UNSAFE_SYMLINK",
                    lock_path=self.lock_path,
                    owner_pid=None,
                )
            return LockResult(
                acquired=False,
                status="STANDBY",
                reason=f"STANDBY_LOCK_IO_ERROR:{exc.errno}",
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
                reason=f"STANDBY_LOCK_IO_ERROR:{exc.errno}",
                lock_path=self.lock_path,
                owner_pid=owner_pid,
            )

        pid = os.getpid()
        try:
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, f"{pid}\n".encode("ascii"))
            os.fsync(fd)
        except OSError:
            pass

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


def is_lock_held(lock_path: Union[str, os.PathLike[str]]) -> bool:
    """Return True if another process currently holds an ``flock`` on ``lock_path``."""
    path = os.fspath(lock_path)
    if not os.path.exists(path) or os.path.islink(path):
        return False
    fd = os.open(path, os.O_RDONLY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                return True
            raise
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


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
            try:
                os.unlink(self.path)
            except OSError:
                pass
            return

        for idx in range(self.backup_count, 1, -1):
            src = f"{self.path}.{idx - 1}"
            dst = f"{self.path}.{idx}"
            if os.path.exists(src):
                os.replace(src, dst)

        if os.path.exists(self.path):
            os.replace(self.path, f"{self.path}.1")

    def _enforce_total_cap(self) -> None:
        for idx in range(self.backup_count, 0, -1):
            if self.total_bytes() <= self.max_total_bytes:
                return
            candidate = f"{self.path}.{idx}"
            if os.path.exists(candidate):
                try:
                    os.unlink(candidate)
                except OSError:
                    pass

    def append(self, record: Any) -> int:
        """Append one compact JSON record, rotating before exceeding the cap."""
        abs_path = os.path.abspath(self.path)
        parent = os.path.dirname(abs_path)
        if parent:
            os.makedirs(parent, exist_ok=True)

        line_str = json.dumps(record, separators=(",", ":"), sort_keys=True) + "\n"
        line_bytes = line_str.encode("utf-8")

        try:
            st = os.lstat(self.path)
        except FileNotFoundError:
            current_size = 0
        else:
            if stat.S_ISLNK(st.st_mode):
                raise OSError(errno.ELOOP, "Refusing symlink target", self.path)
            if not stat.S_ISREG(st.st_mode):
                raise OSError(errno.EINVAL, "Refusing non-regular target", self.path)
            current_size = st.st_size

        if current_size > 0 and current_size + len(line_bytes) > self.segment_cap:
            self._rotate()

        with safe_io.open_nofollow_append(self.path, create_parent=True) as fh:
            fh.write(line_str)
            fh.flush()

        if self.total_bytes() > self.max_total_bytes:
            self._enforce_total_cap()

        return len(line_bytes)

    write = append

    def total_bytes(self) -> int:
        """Return aggregate bytes on disk across active file and rotated backups."""
        total = 0
        paths = [self.path] + [
            f"{self.path}.{i}" for i in range(1, self.backup_count + 1)
        ]
        for p in paths:
            try:
                total += os.path.getsize(p)
            except OSError:
                pass
        return total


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


def sqlite_db_bytes(db_path: Union[str, os.PathLike[str]]) -> int:
    """Return total bytes occupied by a SQLite DB plus its ``-wal`` and ``-shm`` files."""
    base = os.fspath(db_path)
    total = 0
    for suffix in ("", "-wal", "-shm"):
        try:
            total += os.path.getsize(base + suffix)
        except OSError:
            pass
    return total


def prune_sqlite_tables(
    conn: sqlite3.Connection,
    tables: Sequence[Union[str, Tuple[str, str]]],
    *,
    now: Optional[float] = None,
    retention_s: float = DEFAULT_SQLITE_RETENTION_S,
    max_db_bytes: Optional[int] = DEFAULT_SQLITE_MAX_BYTES,
    db_path: Optional[Union[str, os.PathLike[str]]] = None,
    batch_size: int = DEFAULT_SQLITE_PRUNE_BATCH,
    max_batches: int = DEFAULT_SQLITE_MAX_BATCHES,
    min_valid_epoch: float = MIN_SYNCED_EPOCH_S,
) -> Dict[str, Any]:
    """Prune expired SQLite rows in bounded batches with clock-sync and size guards.

    Steps:
    1. Skip pruning if ``now`` is before clock sync (``now < max(retention_s, min_valid_epoch)``).
    2. Delete expired rows (``<ts_col> < now - retention_s``) in bounded batches per table.
    3. Run ``PRAGMA wal_checkpoint(TRUNCATE)`` when rows were deleted.
    4. If ``max_db_bytes`` is set and total DB bytes exceed the ceiling, delete
       oldest rows in bounded batches across ``tables``, checkpoint WAL, and
       ``VACUUM`` if needed to reclaim disk pages.
    """
    ts_now = time.time() if now is None else float(now)
    retention = max(0.0, float(retention_s))
    batch_lim = max(1, int(batch_size))
    rounds_lim = max(1, int(max_batches))

    resolved_path = _resolve_db_path(conn, db_path)

    normalized: list[Tuple[str, str]] = []
    for entry in tables:
        if isinstance(entry, tuple):
            tbl, col = entry
        else:
            tbl, col = entry, "ts"
        normalized.append(
            (_validate_identifier(tbl, "table"), _validate_identifier(col, "column"))
        )

    effective_min_epoch = max(retention, float(min_valid_epoch))
    if ts_now < effective_min_epoch:
        return {
            "skipped": True,
            "reason": "clock_unsynced",
            "deleted": 0,
            "per_table": {tbl: 0 for tbl, _ in normalized},
            "db_bytes": sqlite_db_bytes(resolved_path) if resolved_path else None,
        }

    cutoff = ts_now - retention
    per_table: Dict[str, int] = {tbl: 0 for tbl, _ in normalized}
    total_deleted = 0

    for tbl, col in normalized:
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

    if total_deleted > 0:
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.OperationalError:
            pass

    size_pruned = 0
    if max_db_bytes is not None and max_db_bytes > 0 and resolved_path:
        ceiling = int(max_db_bytes)
        if sqlite_db_bytes(resolved_path) > ceiling:
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.OperationalError:
                pass
        for _ in range(rounds_lim):
            if sqlite_db_bytes(resolved_path) <= ceiling:
                break
            round_deleted = 0
            for tbl, col in normalized:
                cur = conn.execute(
                    f"DELETE FROM {tbl} WHERE rowid IN ("
                    f"SELECT rowid FROM {tbl} ORDER BY {col} ASC, rowid ASC LIMIT ?"
                    f")",
                    (batch_lim,),
                )
                deleted = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
                conn.commit()
                per_table[tbl] += deleted
                total_deleted += deleted
                size_pruned += deleted
                round_deleted += deleted
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.OperationalError:
                pass
            if sqlite_db_bytes(resolved_path) > ceiling and round_deleted > 0:
                try:
                    conn.execute("VACUUM")
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except sqlite3.OperationalError:
                    pass
            if round_deleted == 0:
                break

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
    "DEFAULT_RUNTIME_ROOT",
    "DEFAULT_SQLITE_MAX_BATCHES",
    "DEFAULT_SQLITE_MAX_BYTES",
    "DEFAULT_SQLITE_PRUNE_BATCH",
    "DEFAULT_SQLITE_RETENTION_S",
    "ENV_RUNTIME_ROOT",
    "LabInstanceLock",
    "LockContentionError",
    "LockResult",
    "MIN_SYNCED_EPOCH_S",
    "RotatingJsonlWriter",
    "STANDBY_LOCK_CONTENDED",
    "UNVERIFIED_ON_DEVICE_ASSUMPTIONS",
    "get_runtime_root",
    "is_lock_held",
    "lab_runtime_dir",
    "lab_runtime_path",
    "prune_sqlite_tables",
    "sqlite_db_bytes",
]
