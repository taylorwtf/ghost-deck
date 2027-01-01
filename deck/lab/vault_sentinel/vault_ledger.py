"""Append-only hash-chained RF ring ledger signed with a /dev/hwrng-seeded key.

Enforces:
- ZERO-MOCK: hardware entropy bytes are read strictly from ``/dev/hwrng``;
  never falls back to software PRNG or synthetic bytes.
- Strict path confinement: ring filenames are validated identically to
  ``deck/deck_server.py:vault_verify`` (no traversal, no symlinks, regular
  files only, bounded streaming SHA-256).
- Read-only production access: opens ``rf.db`` in SQLite URI read-only mode
  (``?mode=ro``) and never writes to ``ring_manifest`` or ring files.
"""

from __future__ import annotations

import errno
import hashlib
import hmac
import json
import os
import re
import select
import sqlite3
import stat
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union

from . import (
    DEFAULT_HWRNG_PATH,
    DEFAULT_KEY_PATH,
    DEFAULT_LEDGER_PATH,
    DEFAULT_LOCK_PATH,
    DEFAULT_OUT_DIR,
    DEFAULT_RFDB_PATH,
    DEFAULT_RING_DIR,
    DEFAULT_USB_RING_DIR,
    HWRNG_KEY_BYTES,
    HWRNG_NONCE_BYTES,
    LEDGER_GENESIS_HASH,
    STATE_DEGRADED_LEDGER_CORRUPT,
    STATE_LIVE_VAULT_SEALED,
    STATE_PREFLIGHT_DEGRADED,
    STATE_STANDBY_LOCK_CONTENTION,
    STATE_STANDBY_NO_HWRNG,
    VAULT_HASH_CHUNK_SIZE,
    VAULT_MAX_FILE_BYTES,
)
from .io_utils import (
    acquire_exclusive_lock,
    append_jsonl_durable,
    open_regular_readonly,
    release_exclusive_lock,
    utc_iso,
    write_json_atomic,
    write_jsonl_durable_new,
)

KEY_ALGORITHM = "HMAC-SHA256"
CHECKPOINT_ROW_TYPE = "checkpoint"
SEGMENT_CORE_FIELDS = (
    "seq",
    "file_name",
    "size",
    "sha256",
    "prev_chain_hash",
    "ts",
    "hwrng_nonce",
    "key_id",
    "algorithm",
)
CHECKPOINT_CORE_FIELDS = (
    "row_type",
    "seq",
    "prev_epoch_file",
    "prev_epoch_seq",
    "prev_chain_hash",
    "ts",
    "hwrng_nonce",
    "key_id",
    "algorithm",
)
SQLITE_LEDGER_TABLE = "vault_ledger"
SQLITE_LEDGER_COLUMNS: Tuple[str, ...] = SEGMENT_CORE_FIELDS + (
    "chain_hash",
    "signature",
)
SQLITE_LEDGER_TRIGGERS: Tuple[str, ...] = (
    "vault_ledger_no_update",
    "vault_ledger_no_delete",
)
_SQLITE_LEDGER_DDL_STATEMENTS: Tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS vault_ledger (
        seq INTEGER PRIMARY KEY,
        file_name TEXT UNIQUE NOT NULL,
        size INTEGER NOT NULL,
        sha256 TEXT NOT NULL,
        prev_chain_hash TEXT NOT NULL,
        ts TEXT NOT NULL,
        hwrng_nonce TEXT NOT NULL,
        key_id TEXT NOT NULL,
        algorithm TEXT NOT NULL,
        chain_hash TEXT NOT NULL,
        signature TEXT NOT NULL
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS vault_ledger_no_update
    BEFORE UPDATE ON vault_ledger
    BEGIN
        SELECT RAISE(ABORT, 'vault_ledger is append-only: UPDATE forbidden');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS vault_ledger_no_delete
    BEFORE DELETE ON vault_ledger
    BEGIN
        SELECT RAISE(ABORT, 'vault_ledger is append-only: DELETE forbidden');
    END
    """,
)


class HwrngUnavailableError(RuntimeError):
    """Raised when ``/dev/hwrng`` is missing, unreadable, or yields no entropy."""


class LedgerCorruptionError(RuntimeError):
    """Raised when a ledger epoch, staging file, or key is symlinked, truncated, or malformed."""

    def __init__(
        self,
        message: str,
        *,
        err: str = "malformed_row",
        file_name: Optional[str] = None,
        line: int = 0,
    ) -> None:
        super().__init__(message)
        self.err = err
        self.file_name = file_name
        self.line = line


def _is_valid_vault_name(name: Any) -> bool:
    """Validate ring filename with strict path confinement (matching deck_server.py)."""
    if not isinstance(name, str) or not name or name in (".", ".."):
        return False
    if "\x00" in name or "/" in name or "\\" in name:
        return False
    return os.path.basename(name) == name


def _is_usb_ring_dir(d: Union[str, Path]) -> bool:
    d_str = str(d)
    if not d_str:
        return False
    return (
        os.path.basename(os.path.normpath(d_str)) == "usb_ring"
        or os.path.normpath(d_str) == os.path.normpath(DEFAULT_USB_RING_DIR)
    )


def _locate_confined_ring_file(
    name: Any,
    ring_dirs: Sequence[Union[str, Path]],
) -> Dict[str, Any]:
    """Locate a ring file confined strictly inside ``ring_dirs`` without reading it."""
    if not _is_valid_vault_name(name):
        return {"ok": False, "err": "invalid_name", "name": name}

    if name.startswith("usb__"):
        target_name = name[5:]
        if not _is_valid_vault_name(target_name):
            return {"ok": False, "err": "invalid_name", "name": name}
        search_dirs: Sequence[Union[str, Path]] = [
            d for d in ring_dirs if d and _is_usb_ring_dir(d)
        ]
    else:
        target_name = name
        search_dirs = ring_dirs

    fp: Optional[str] = None
    matched_dir: Optional[str] = None
    file_id: Optional[Tuple[int, int]] = None
    for d in search_dirs:
        if not d:
            continue
        d_str = str(d)
        if not os.path.isdir(d_str):
            continue
        base_real = os.path.realpath(d_str)
        cand = os.path.join(base_real, target_name)
        try:
            st = os.lstat(cand)
        except FileNotFoundError:
            continue
        except OSError:
            return {"ok": False, "err": "io_error", "name": name}
        if stat.S_ISLNK(st.st_mode):
            return {"ok": False, "err": "invalid_path", "name": name}
        cand_real = os.path.realpath(cand)
        try:
            if os.path.commonpath([base_real, cand_real]) != base_real:
                return {"ok": False, "err": "invalid_path", "name": name}
        except ValueError:
            continue
        if not stat.S_ISREG(st.st_mode):
            return {"ok": False, "err": "invalid_path", "name": name}
        fp = cand_real
        matched_dir = base_real
        file_id = (st.st_dev, st.st_ino)
        break

    if not fp or file_id is None:
        return {"ok": False, "err": "missing", "name": name}

    return {
        "ok": True,
        "name": name,
        "resolved_path": fp,
        "ring_dir": matched_dir,
        "file_id": file_id,
    }


def hash_confined_ring_file(
    name: Any,
    ring_dirs: Sequence[Union[str, Path]],
    max_bytes: int = VAULT_MAX_FILE_BYTES,
) -> Dict[str, Any]:
    """Safely locate and stream-hash a ring file confined strictly inside ``ring_dirs``."""
    located = _locate_confined_ring_file(name, ring_dirs=ring_dirs)
    if not located["ok"]:
        return located
    fp = str(located["resolved_path"])
    matched_dir = located["ring_dir"]

    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        fd = os.open(fp, flags)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EISDIR, errno.ENXIO):
            return {"ok": False, "err": "invalid_path", "name": name}
        if exc.errno == errno.ENOENT:
            return {"ok": False, "err": "missing", "name": name}
        return {"ok": False, "err": "io_error", "name": name}

    file_id: Optional[Tuple[int, int]] = None
    try:
        with os.fdopen(fd, "rb") as fh:
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode):
                return {"ok": False, "err": "invalid_path", "name": name}
            file_id = (st.st_dev, st.st_ino)
            if st.st_size > max_bytes:
                return {"ok": False, "err": "too_large", "name": name}
            sha256 = hashlib.sha256()
            total = 0
            while True:
                chunk = fh.read(VAULT_HASH_CHUNK_SIZE)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    return {"ok": False, "err": "too_large", "name": name}
                sha256.update(chunk)
    except OSError:
        return {"ok": False, "err": "io_error", "name": name}

    return {
        "ok": True,
        "name": name,
        "size": total,
        "sha256": sha256.hexdigest(),
        "ring_dir": matched_dir,
        "resolved_path": fp,
        "file_id": file_id,
    }


def read_hwrng_bytes(
    hwrng_path: Union[str, Path] = DEFAULT_HWRNG_PATH,
    nbytes: int = HWRNG_NONCE_BYTES,
    timeout_sec: float = 1.0,
) -> bytes:
    """Read ``nbytes`` of hardware entropy strictly from ``hwrng_path``.

    ZERO-MOCK: never falls back to ``os.urandom`` or software PRNG.
    Raises ``HwrngUnavailableError`` if the node is absent, a symlink,
    unreadable, times out, or returns fewer than ``nbytes``.
    """
    if nbytes <= 0:
        raise ValueError("nbytes must be positive")
    path_str = str(hwrng_path)
    if not os.path.exists(path_str):
        raise HwrngUnavailableError(f"hwrng node absent: {path_str}")
    if os.path.islink(path_str):
        raise HwrngUnavailableError(f"refusing symlink hwrng node: {path_str}")

    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path_str, flags)
    except OSError as exc:
        raise HwrngUnavailableError(f"cannot open {path_str}: {exc}") from exc

    buf = bytearray()
    deadline = time.monotonic() + max(0.05, float(timeout_sec))
    try:
        st = os.fstat(fd)
        if not (
            stat.S_ISCHR(st.st_mode)
            or stat.S_ISREG(st.st_mode)
            or stat.S_ISFIFO(st.st_mode)
        ):
            raise HwrngUnavailableError(f"unsupported hwrng file type at {path_str}")

        while len(buf) < nbytes:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise HwrngUnavailableError(
                    f"timed out reading {nbytes} bytes from {path_str} (got {len(buf)})"
                )
            try:
                rlist, _, _ = select.select([fd], [], [], min(remaining, 0.2))
            except (OSError, ValueError) as exc:
                raise HwrngUnavailableError(
                    f"select failed on {path_str}: {exc}"
                ) from exc
            if not rlist:
                continue
            try:
                chunk = os.read(fd, nbytes - len(buf))
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR):
                    continue
                raise HwrngUnavailableError(
                    f"read failed on {path_str}: {exc}"
                ) from exc
            if not chunk:
                raise HwrngUnavailableError(
                    f"EOF reading {nbytes} bytes from {path_str} (got {len(buf)})"
                )
            buf.extend(chunk)
    finally:
        try:
            os.close(fd)
        except OSError:
            pass

    return bytes(buf)


def probe_hwrng(
    hwrng_path: Union[str, Path] = DEFAULT_HWRNG_PATH,
    timeout_sec: float = 0.25,
) -> Dict[str, Any]:
    """Read-only capability check for ``/dev/hwrng`` without crashing if absent."""
    path_str = str(hwrng_path)
    exists = os.path.exists(path_str)
    is_link = os.path.islink(path_str)
    readable = bool(exists and not is_link and os.access(path_str, os.R_OK))
    mode_oct: Optional[str] = None
    is_char = False
    if exists and not is_link:
        try:
            st = os.stat(path_str)
            mode_oct = oct(stat.S_IMODE(st.st_mode))
            is_char = stat.S_ISCHR(st.st_mode)
        except OSError:
            pass

    live_read_ok = False
    err: Optional[str] = None
    if readable:
        try:
            sample = read_hwrng_bytes(path_str, nbytes=1, timeout_sec=timeout_sec)
            live_read_ok = len(sample) == 1
        except HwrngUnavailableError as exc:
            err = str(exc)
    elif not exists:
        err = "missing"
    elif is_link:
        err = "symlink_rejected"
    else:
        err = "permission_denied"

    return {
        "path": path_str,
        "exists": exists,
        "is_symlink": is_link,
        "is_char_device": is_char,
        "mode": mode_oct,
        "readable": readable,
        "live_read_ok": live_read_ok,
        "state": "HWRNG_READY" if live_read_ok else STATE_STANDBY_NO_HWRNG,
        "error": err,
    }


def compute_key_id(key_bytes: bytes) -> str:
    """Return a non-secret 16-hex-char fingerprint for ``key_bytes``."""
    return hashlib.sha256(key_bytes).hexdigest()[:16]


def anchor_or_load_signing_key(
    key_path: Union[str, Path] = DEFAULT_KEY_PATH,
    hwrng_path: Union[str, Path] = DEFAULT_HWRNG_PATH,
    timeout_sec: float = 1.0,
    allow_create: bool = True,
) -> Tuple[bytes, Dict[str, Any]]:
    """Load an existing offline HMAC-SHA256 signing key or seed one from ``/dev/hwrng``."""
    target = Path(key_path)
    if target.is_symlink():
        raise LedgerCorruptionError(
            f"refusing symlink signing key at {target}",
            err="symlink_rejected",
            file_name=target.name,
            line=0,
        )
    if target.exists():
        try:
            with open_regular_readonly(target) as fh:
                meta = json.load(fh)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise LedgerCorruptionError(
                    f"refusing symlink signing key at {target}",
                    err="symlink_rejected",
                    file_name=target.name,
                    line=0,
                ) from exc
            raise LedgerCorruptionError(
                f"unreadable or non-regular signing key at {target}: {exc}",
                err="invalid_key_file",
                file_name=target.name,
                line=0,
            ) from exc
        except ValueError as exc:
            raise LedgerCorruptionError(
                f"invalid signing key metadata at {target}: {exc}",
                err="invalid_key_file",
                file_name=target.name,
                line=0,
            ) from exc
        if not isinstance(meta, dict) or meta.get("algorithm") != KEY_ALGORITHM:
            raise LedgerCorruptionError(
                f"invalid signing key metadata at {target}",
                err="invalid_key_file",
                file_name=target.name,
                line=0,
            )
        key_hex = meta.get("key_hex")
        if not isinstance(key_hex, str) or len(key_hex) != HWRNG_KEY_BYTES * 2:
            raise LedgerCorruptionError(
                f"invalid key_hex length at {target}",
                err="invalid_key_file",
                file_name=target.name,
                line=0,
            )
        try:
            key_bytes = bytes.fromhex(key_hex)
        except ValueError as exc:
            raise LedgerCorruptionError(
                f"non-hex key_hex at {target}",
                err="invalid_key_file",
                file_name=target.name,
                line=0,
            ) from exc
        if len(key_bytes) != HWRNG_KEY_BYTES:
            raise LedgerCorruptionError(
                f"invalid key_hex length at {target}",
                err="invalid_key_file",
                file_name=target.name,
                line=0,
            )
        if meta.get("key_id") != compute_key_id(key_bytes):
            raise LedgerCorruptionError(
                f"key_id mismatch at {target}",
                err="key_id_mismatch",
                file_name=target.name,
                line=0,
            )
        return key_bytes, meta

    if not allow_create:
        raise LedgerCorruptionError(
            f"missing signing key for existing ledger at {target}",
            err="missing_key",
            file_name=target.name,
            line=0,
        )

    key_bytes = read_hwrng_bytes(
        hwrng_path=hwrng_path,
        nbytes=HWRNG_KEY_BYTES,
        timeout_sec=timeout_sec,
    )
    meta = {
        "algorithm": KEY_ALGORITHM,
        "key_id": compute_key_id(key_bytes),
        "key_hex": key_bytes.hex(),
        "key_bytes": len(key_bytes),
        "entropy_source": str(hwrng_path),
        "created_at": utc_iso(),
    }
    write_json_atomic(target, meta, mode=0o600)
    return key_bytes, meta


def canonical_entry_bytes(entry_core: Dict[str, Any]) -> bytes:
    """Serialize the deterministic core ledger fields for hashing/signing."""
    return json.dumps(entry_core, sort_keys=True, separators=(",", ":")).encode("utf-8")


def compute_chain_hash(entry_core: Dict[str, Any]) -> str:
    """Compute SHA-256 chain hash over canonical ledger core fields."""
    return hashlib.sha256(canonical_entry_bytes(entry_core)).hexdigest()


def compute_entry_signature(
    key_bytes: bytes,
    entry_core: Dict[str, Any],
    chain_hash: str,
) -> str:
    """Compute HMAC-SHA256 signature binding ``entry_core`` and ``chain_hash``."""
    mac = hmac.new(key_bytes, digestmod=hashlib.sha256)
    mac.update(canonical_entry_bytes(entry_core))
    mac.update(b"|")
    mac.update(chain_hash.encode("ascii"))
    return mac.hexdigest()


def _safe_compare_ascii_digest(expected: str, actual: Any) -> bool:
    """Compare ASCII digests in constant time, failing closed on non-str/non-ASCII inputs."""
    return (
        isinstance(expected, str)
        and expected.isascii()
        and isinstance(actual, str)
        and actual.isascii()
        and hmac.compare_digest(expected, actual)
    )


def _get_local_node_id() -> str:
    """Return local node_id consistent with deck/rfdb_fleet.py."""
    try:
        from deck.rfdb_fleet import get_local_node_id

        return get_local_node_id()
    except ImportError:
        try:
            from rfdb_fleet import get_local_node_id

            return get_local_node_id()
        except ImportError:
            raw = os.environ.get("DECK_NODE_ID", "").strip()
            if raw and re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$", raw):
                return raw
            return "tb-x704v"


def _get_local_ring_node_ids() -> Tuple[str, ...]:
    """Return deduplicated local and USB DIAG node_ids consistent with deck/rfdb_fleet.py."""
    try:
        from deck.rfdb_fleet import get_local_ring_node_ids

        return get_local_ring_node_ids()
    except ImportError:
        try:
            from rfdb_fleet import get_local_ring_node_ids

            return get_local_ring_node_ids()
        except ImportError:
            local = _get_local_node_id()
            if local == "i9-com3":
                return (local,)
            return (local, "i9-com3")


def _ring_manifest_has_node_id(conn: sqlite3.Connection) -> bool:
    cols = [r[1] for r in conn.execute("PRAGMA table_info(ring_manifest)").fetchall()]
    return "node_id" in cols


def probe_ring_manifest(
    rfdb_path: Union[str, Path] = DEFAULT_RFDB_PATH,
    ring_dirs: Sequence[Union[str, Path]] = (DEFAULT_RING_DIR, DEFAULT_USB_RING_DIR),
) -> Dict[str, Any]:
    """Read-only probe of ``rf.db`` ``ring_manifest`` table and ring directories."""
    db_str = str(rfdb_path)
    db_exists = os.path.isfile(db_str)
    db_readable = bool(db_exists and os.access(db_str, os.R_OK))
    table_exists = False
    row_count = 0
    err: Optional[str] = None

    if db_readable:
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = sqlite3.connect(f"file:{db_str}?mode=ro", uri=True, timeout=5)
            cur = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='ring_manifest'"
            )
            table_exists = cur.fetchone() is not None
            if table_exists:
                if _ring_manifest_has_node_id(conn):
                    ring_nodes = _get_local_ring_node_ids()
                    placeholders = ",".join("?" for _ in ring_nodes)
                    row = conn.execute(
                        f"SELECT COUNT(*) FROM ring_manifest WHERE node_id IN ({placeholders})",
                        ring_nodes,
                    ).fetchone()
                else:
                    row = conn.execute("SELECT COUNT(*) FROM ring_manifest").fetchone()
                row_count = int(row[0]) if row else 0
        except sqlite3.Error as exc:
            err = str(exc)
        finally:
            if conn is not None:
                conn.close()
    elif not db_exists:
        err = "rfdb_missing"
    else:
        err = "rfdb_unreadable"

    dir_info: List[Dict[str, Any]] = []
    for d in ring_dirs:
        d_str = str(d)
        dir_info.append(
            {
                "path": d_str,
                "exists": os.path.isdir(d_str),
                "readable": bool(os.path.isdir(d_str) and os.access(d_str, os.R_OK)),
            }
        )

    return {
        "rfdb_path": db_str,
        "rfdb_exists": db_exists,
        "rfdb_readable": db_readable,
        "ring_manifest_exists": table_exists,
        "ring_manifest_rows": row_count,
        "ring_dirs": dir_info,
        "accessible": bool(db_readable and table_exists),
        "error": err,
    }


def read_ring_manifest_rows(
    rfdb_path: Union[str, Path] = DEFAULT_RFDB_PATH,
) -> List[Dict[str, Any]]:
    """Read completed local and USB DIAG ``ring_manifest`` rows from ``rf.db`` in read-only URI mode."""
    db_str = str(rfdb_path)
    if not os.path.isfile(db_str):
        return []
    conn = sqlite3.connect(f"file:{db_str}?mode=ro", uri=True, timeout=5)
    try:
        cur = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='ring_manifest'"
        )
        if cur.fetchone() is None:
            return []
        if _ring_manifest_has_node_id(conn):
            ring_nodes = _get_local_ring_node_ids()
            placeholders = ",".join("?" for _ in ring_nodes)
            rows = conn.execute(
                "SELECT path, size, sha, ts FROM ring_manifest "
                f"WHERE node_id IN ({placeholders}) ORDER BY ts ASC, path ASC",
                ring_nodes,
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT path, size, sha, ts FROM ring_manifest ORDER BY ts ASC, path ASC"
            ).fetchall()
    finally:
        conn.close()

    out: List[Dict[str, Any]] = []
    for path, size, sha, ts in rows:
        out.append(
            {
                "file_name": path,
                "manifest_size": size,
                "manifest_sha": sha,
                "manifest_ts": ts,
            }
        )
    return out


def _fsync_dir(dir_path: Path) -> None:
    """Best-effort fsync on a directory after atomic rename."""
    try:
        fd = os.open(str(dir_path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def discover_ledger_epochs_strict(
    ledger_path: Union[str, Path],
) -> Tuple[List[Path], List[Path]]:
    """Return ``(epoch_paths, symlink_paths)`` in chronological order.

    Any matching archived epoch or active ledger path that is a symlink is
    reported in ``symlink_paths`` instead of being silently omitted.
    """
    active = Path(ledger_path)
    parent = active.parent
    archived: List[Tuple[int, Path]] = []
    symlinks: List[Path] = []
    if parent.is_dir():
        pattern = re.compile(
            rf"^{re.escape(active.stem)}\.(\d+){re.escape(active.suffix)}$"
        )
        for entry in parent.iterdir():
            m = pattern.match(entry.name)
            if not m:
                continue
            if entry.is_symlink():
                symlinks.append(entry)
                continue
            archived.append((int(m.group(1)), entry))
    archived.sort(key=lambda item: (item[0], item[1].name))
    symlinks.sort(key=lambda p: p.name)
    epochs = [p for _, p in archived]
    if active.is_symlink():
        symlinks.append(active)
    elif active.exists():
        epochs.append(active)
    return epochs, symlinks


def discover_ledger_epochs(ledger_path: Union[str, Path]) -> List[Path]:
    """Return all ledger epoch files in chronological order, ending with ``ledger_path``."""
    epochs, _symlinks = discover_ledger_epochs_strict(ledger_path)
    return epochs


def _rollover_staging_path(ledger_path: Path) -> Path:
    """Return the protected sibling staging path used during epoch rollover."""
    return ledger_path.parent / f"{ledger_path.stem}.rollover.staging{ledger_path.suffix}"


def _next_epoch_archive_path(ledger_path: Path) -> Path:
    """Return the next sequential archived epoch filename for ``ledger_path``."""
    parent = ledger_path.parent
    pattern = re.compile(
        rf"^{re.escape(ledger_path.stem)}\.(\d+){re.escape(ledger_path.suffix)}$"
    )
    max_num = 0
    if parent.is_dir():
        for entry in parent.iterdir():
            m = pattern.match(entry.name)
            if m:
                max_num = max(max_num, int(m.group(1)))
    next_num = max_num + 1
    return parent / f"{ledger_path.stem}.{next_num:06d}{ledger_path.suffix}"


def _load_existing_ledger_epochs(
    ledger_path: Path,
) -> Tuple[
    List[Tuple[Path, List[Tuple[int, Dict[str, Any]]]]],
    List[Dict[str, Any]],
    int,
    str,
]:
    """Load existing ledger rows grouped by epoch with 1-based line numbers."""
    epoch_paths, symlink_paths = discover_ledger_epochs_strict(ledger_path)
    if symlink_paths:
        sym = symlink_paths[0]
        raise LedgerCorruptionError(
            f"refusing symlink ledger epoch: {sym}",
            err="symlink_rejected",
            file_name=sym.name,
            line=0,
        )
    if not epoch_paths:
        return [], [], 0, LEDGER_GENESIS_HASH
    loaded_epochs: List[Tuple[Path, List[Tuple[int, Dict[str, Any]]]]] = []
    rows: List[Dict[str, Any]] = []
    for epoch_path in epoch_paths:
        try:
            fh = open_regular_readonly(epoch_path)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise LedgerCorruptionError(
                    f"refusing symlink ledger epoch: {epoch_path}",
                    err="symlink_rejected",
                    file_name=epoch_path.name,
                    line=0,
                ) from exc
            raise LedgerCorruptionError(
                f"unreadable or non-regular ledger epoch {epoch_path.name}: {exc}",
                err="invalid_ledger_file",
                file_name=epoch_path.name,
                line=0,
            ) from exc
        epoch_rows: List[Tuple[int, Dict[str, Any]]] = []
        with fh:
            for line_no, raw in enumerate(fh, start=1):
                text = raw.strip()
                if not text:
                    continue
                try:
                    obj = json.loads(text)
                except ValueError as exc:
                    raise LedgerCorruptionError(
                        f"malformed JSON in {epoch_path.name} line {line_no}: {exc}",
                        err="malformed_row",
                        file_name=epoch_path.name,
                        line=line_no,
                    ) from exc
                if not isinstance(obj, dict):
                    raise LedgerCorruptionError(
                        f"ledger {epoch_path.name} line {line_no} is not a JSON object",
                        err="malformed_row",
                        file_name=epoch_path.name,
                        line=line_no,
                    )
                missing = [f for f in ("seq", "chain_hash") if f not in obj]
                if missing:
                    raise LedgerCorruptionError(
                        f"ledger {epoch_path.name} line {line_no} missing required fields: {','.join(missing)}",
                        err="missing_fields",
                        file_name=epoch_path.name,
                        line=line_no,
                    )
                if isinstance(obj["seq"], bool) or not isinstance(obj["seq"], int):
                    raise LedgerCorruptionError(
                        f"ledger {epoch_path.name} line {line_no} has invalid seq",
                        err="malformed_row",
                        file_name=epoch_path.name,
                        line=line_no,
                    )
                if not isinstance(obj["chain_hash"], str) or not obj["chain_hash"]:
                    raise LedgerCorruptionError(
                        f"ledger {epoch_path.name} line {line_no} has invalid chain_hash",
                        err="malformed_row",
                        file_name=epoch_path.name,
                        line=line_no,
                    )
                if obj.get("row_type") != CHECKPOINT_ROW_TYPE and (
                    "file_name" not in obj or not isinstance(obj["file_name"], str)
                ):
                    raise LedgerCorruptionError(
                        f"ledger {epoch_path.name} line {line_no} missing required field: file_name",
                        err="missing_fields",
                        file_name=epoch_path.name,
                        line=line_no,
                    )
                epoch_rows.append((line_no, obj))
                rows.append(obj)
        if not epoch_rows and epoch_path != ledger_path:
            raise LedgerCorruptionError(
                f"epoch {epoch_path.name} contains no rows",
                err="empty_epoch",
                file_name=epoch_path.name,
                line=0,
            )
        loaded_epochs.append((epoch_path, epoch_rows))
    if not rows:
        return loaded_epochs, [], 0, LEDGER_GENESIS_HASH
    last = rows[-1]
    return loaded_epochs, rows, int(last["seq"]), str(last["chain_hash"])


def _load_existing_ledger(ledger_path: Path) -> Tuple[List[Dict[str, Any]], int, str]:
    """Load existing ledger rows across all epochs and return ``(rows, last_seq, last_chain_hash)``."""
    _loaded_epochs, rows, last_seq, last_chain_hash = _load_existing_ledger_epochs(
        ledger_path
    )
    return rows, last_seq, last_chain_hash


def _verify_loaded_ledger_epochs(
    loaded_epochs: Sequence[Tuple[Path, Sequence[Tuple[int, Dict[str, Any]]]]],
    *,
    ledger_path: Path,
    key_bytes: bytes,
    key_id: str,
) -> None:
    """Verify hash-chain continuity, checkpoints, and HMAC signatures across loaded epochs."""
    expected_seq = 1
    expected_prev = LEDGER_GENESIS_HASH
    prev_epoch_path: Optional[Path] = None
    prev_epoch_last_seq = 0
    seen_file_names: Set[str] = set()

    for epoch_idx, (epoch_path, epoch_rows) in enumerate(loaded_epochs):
        if not epoch_rows:
            if epoch_path != ledger_path:
                raise LedgerCorruptionError(
                    f"epoch {epoch_path.name} contains no rows",
                    err="empty_epoch",
                    file_name=epoch_path.name,
                    line=0,
                )
            continue

        epoch_row_idx = 0
        for line_no, row in epoch_rows:
            epoch_row_idx += 1
            is_checkpoint = row.get("row_type") == CHECKPOINT_ROW_TYPE
            core_fields = (
                CHECKPOINT_CORE_FIELDS if is_checkpoint else SEGMENT_CORE_FIELDS
            )
            allowed_keys = set(core_fields) | {"chain_hash", "signature"}

            missing = [
                f for f in core_fields + ("chain_hash", "signature") if f not in row
            ]
            if missing:
                raise LedgerCorruptionError(
                    f"ledger {epoch_path.name} line {line_no} missing required fields: {','.join(missing)}",
                    err="missing_fields",
                    file_name=epoch_path.name,
                    line=line_no,
                )

            unexpected = sorted(set(row.keys()) - allowed_keys)
            if unexpected:
                raise LedgerCorruptionError(
                    f"ledger {epoch_path.name} line {line_no} has unexpected keys: {','.join(unexpected)}",
                    err="unexpected_keys",
                    file_name=epoch_path.name,
                    line=line_no,
                )

            if epoch_idx > 0 and epoch_row_idx == 1 and not is_checkpoint:
                raise LedgerCorruptionError(
                    f"epoch {epoch_path.name} must start with a signed checkpoint row",
                    err="missing_checkpoint",
                    file_name=epoch_path.name,
                    line=line_no,
                )

            if is_checkpoint:
                if epoch_idx == 0 or epoch_row_idx != 1:
                    raise LedgerCorruptionError(
                        "checkpoint row is only allowed as first row of a rolled-over epoch",
                        err="unexpected_checkpoint",
                        file_name=epoch_path.name,
                        line=line_no,
                    )
                if (
                    prev_epoch_path is None
                    or row["prev_epoch_file"] != prev_epoch_path.name
                ):
                    raise LedgerCorruptionError(
                        f"expected prev_epoch_file={prev_epoch_path.name if prev_epoch_path else None}, "
                        f"got {row['prev_epoch_file']}",
                        err="checkpoint_prev_epoch_mismatch",
                        file_name=epoch_path.name,
                        line=line_no,
                    )
                if (
                    isinstance(row["prev_epoch_seq"], bool)
                    or row["prev_epoch_seq"] != prev_epoch_last_seq
                ):
                    raise LedgerCorruptionError(
                        f"expected prev_epoch_seq={prev_epoch_last_seq}, "
                        f"got {row['prev_epoch_seq']}",
                        err="checkpoint_prev_seq_mismatch",
                        file_name=epoch_path.name,
                        line=line_no,
                    )

            if isinstance(row["seq"], bool) or row["seq"] != expected_seq:
                raise LedgerCorruptionError(
                    f"expected seq={expected_seq}, got {row['seq']}",
                    err="sequence_gap",
                    file_name=epoch_path.name,
                    line=line_no,
                )

            if row["prev_chain_hash"] != expected_prev:
                raise LedgerCorruptionError(
                    f"expected prev={expected_prev}, got {row['prev_chain_hash']}",
                    err="prev_hash_mismatch",
                    file_name=epoch_path.name,
                    line=line_no,
                )

            if row["key_id"] != key_id:
                raise LedgerCorruptionError(
                    f"expected key_id={key_id}, got {row['key_id']}",
                    err="key_id_mismatch",
                    file_name=epoch_path.name,
                    line=line_no,
                )

            if row["algorithm"] != KEY_ALGORITHM:
                raise LedgerCorruptionError(
                    f"expected algorithm={KEY_ALGORITHM}, got {row['algorithm']}",
                    err="invalid_algorithm",
                    file_name=epoch_path.name,
                    line=line_no,
                )

            nonce_hex = row["hwrng_nonce"]
            if not isinstance(nonce_hex, str) or len(nonce_hex) < 16:
                raise LedgerCorruptionError(
                    f"ledger {epoch_path.name} line {line_no} has missing/short hwrng_nonce",
                    err="invalid_nonce",
                    file_name=epoch_path.name,
                    line=line_no,
                )
            try:
                bytes.fromhex(nonce_hex)
            except ValueError as exc:
                raise LedgerCorruptionError(
                    f"ledger {epoch_path.name} line {line_no} has non-hex hwrng_nonce",
                    err="invalid_nonce",
                    file_name=epoch_path.name,
                    line=line_no,
                ) from exc

            entry_core = {k: row[k] for k in core_fields}
            recomputed_chain = compute_chain_hash(entry_core)
            row_chain_hash = row["chain_hash"]
            if not _safe_compare_ascii_digest(recomputed_chain, row_chain_hash):
                raise LedgerCorruptionError(
                    f"chain_hash mismatch in {epoch_path.name} line {line_no}",
                    err="chain_hash_mismatch",
                    file_name=epoch_path.name,
                    line=line_no,
                )

            recomputed_sig = compute_entry_signature(
                key_bytes, entry_core, row_chain_hash
            )
            row_signature = row["signature"]
            if not _safe_compare_ascii_digest(recomputed_sig, row_signature):
                raise LedgerCorruptionError(
                    f"signature mismatch in {epoch_path.name} line {line_no}",
                    err="signature_mismatch",
                    file_name=epoch_path.name,
                    line=line_no,
                )

            if not is_checkpoint:
                row_fname = row["file_name"]
                if isinstance(row_fname, str):
                    if row_fname in seen_file_names:
                        raise LedgerCorruptionError(
                            f"duplicate file_name={row_fname} in {epoch_path.name} line {line_no}",
                            err="duplicate_file_name",
                            file_name=epoch_path.name,
                            line=line_no,
                        )
                    seen_file_names.add(row_fname)

            expected_seq += 1
            expected_prev = row_chain_hash

        prev_epoch_path = epoch_path
        prev_epoch_last_seq = expected_seq - 1


def _build_checkpoint_entry(
    prev_epoch_file: str,
    prev_epoch_seq: int,
    prev_chain_hash: str,
    key_bytes: bytes,
    key_id: str,
    hwrng_path: Union[str, Path],
    hwrng_timeout_sec: float,
) -> Tuple[Dict[str, Any], int, str]:
    """Build and sign a checkpoint row linking to ``prev_epoch_file``."""
    ckpt_nonce = read_hwrng_bytes(
        hwrng_path=hwrng_path,
        nbytes=HWRNG_NONCE_BYTES,
        timeout_sec=hwrng_timeout_sec,
    )
    ckpt_seq = prev_epoch_seq + 1
    ckpt_core: Dict[str, Any] = {
        "row_type": CHECKPOINT_ROW_TYPE,
        "seq": ckpt_seq,
        "prev_epoch_file": prev_epoch_file,
        "prev_epoch_seq": prev_epoch_seq,
        "prev_chain_hash": prev_chain_hash,
        "ts": utc_iso(),
        "hwrng_nonce": ckpt_nonce.hex(),
        "key_id": key_id,
        "algorithm": KEY_ALGORITHM,
    }
    ckpt_chain_hash = compute_chain_hash(ckpt_core)
    ckpt_signature = compute_entry_signature(key_bytes, ckpt_core, ckpt_chain_hash)
    ckpt_entry = dict(ckpt_core)
    ckpt_entry["chain_hash"] = ckpt_chain_hash
    ckpt_entry["signature"] = ckpt_signature
    return ckpt_entry, ckpt_seq, ckpt_chain_hash


def _validate_staged_checkpoint(
    staging_path: Path,
    expected_prev_file: str,
    expected_prev_seq: int,
    expected_prev_chain_hash: str,
    key_bytes: bytes,
    key_id: str,
) -> Optional[Dict[str, Any]]:
    """Return parsed checkpoint row if ``staging_path`` holds a single valid signed checkpoint."""
    try:
        fh = open_regular_readonly(staging_path)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise LedgerCorruptionError(
                f"refusing symlink rollover staging file: {staging_path}",
                err="symlink_rejected",
                file_name=staging_path.name,
                line=0,
            ) from exc
        return None

    with fh:
        lines = [line.strip() for line in fh if line.strip()]
    if len(lines) != 1:
        return None
    try:
        row = json.loads(lines[0])
    except ValueError:
        return None
    if not isinstance(row, dict):
        return None

    required = set(CHECKPOINT_CORE_FIELDS) | {"chain_hash", "signature"}
    if set(row.keys()) != required:
        return None
    if row.get("row_type") != CHECKPOINT_ROW_TYPE:
        return None
    if row.get("prev_epoch_file") != expected_prev_file:
        return None
    if isinstance(row.get("prev_epoch_seq"), bool) or row.get("prev_epoch_seq") != expected_prev_seq:
        return None
    if isinstance(row.get("seq"), bool) or row.get("seq") != expected_prev_seq + 1:
        return None
    if row.get("prev_chain_hash") != expected_prev_chain_hash:
        return None
    if row.get("key_id") != key_id or row.get("algorithm") != KEY_ALGORITHM:
        return None

    nonce_hex = row.get("hwrng_nonce")
    if not isinstance(nonce_hex, str) or len(nonce_hex) < 16:
        return None
    try:
        bytes.fromhex(nonce_hex)
    except ValueError:
        return None

    entry_core = {k: row[k] for k in CHECKPOINT_CORE_FIELDS}
    recomputed_chain = compute_chain_hash(entry_core)
    row_chain_hash = row["chain_hash"]
    if not _safe_compare_ascii_digest(recomputed_chain, row_chain_hash):
        return None
    recomputed_sig = compute_entry_signature(
        key_bytes, entry_core, row_chain_hash
    )
    if not _safe_compare_ascii_digest(recomputed_sig, row["signature"]):
        return None
    return row


def _recover_incomplete_rollover(
    ledger_path: Path,
    last_seq: int,
    prev_chain_hash: str,
    key_bytes: bytes,
    key_id: str,
    hwrng_path: Union[str, Path],
    hwrng_timeout_sec: float,
) -> Tuple[int, str]:
    """Recover any interrupted epoch rollover before appending new segment rows."""
    staging_path = _rollover_staging_path(ledger_path)
    if staging_path.is_symlink():
        raise LedgerCorruptionError(
            f"refusing symlink rollover staging file: {staging_path}",
            err="symlink_rejected",
            file_name=staging_path.name,
            line=0,
        )

    epoch_paths, symlink_paths = discover_ledger_epochs_strict(ledger_path)
    if symlink_paths:
        sym = symlink_paths[0]
        raise LedgerCorruptionError(
            f"refusing symlink ledger epoch: {sym}",
            err="symlink_rejected",
            file_name=sym.name,
            line=0,
        )

    archived_epochs = [p for p in epoch_paths if p != ledger_path]
    active_non_empty = False
    if ledger_path.exists():
        try:
            active_non_empty = ledger_path.stat().st_size > 0
        except OSError:
            active_non_empty = False

    if active_non_empty or not archived_epochs:
        # Active ledger is intact (or no rollover has happened yet): clean up any stale staging file.
        if staging_path.exists():
            try:
                staging_path.unlink()
                _fsync_dir(ledger_path.parent)
            except OSError:
                pass
        return last_seq, prev_chain_hash

    # Archived epochs exist, but active ledger_path is missing (or 0-byte empty).
    last_archived = archived_epochs[-1]
    if staging_path.exists():
        valid_ckpt = _validate_staged_checkpoint(
            staging_path=staging_path,
            expected_prev_file=last_archived.name,
            expected_prev_seq=last_seq,
            expected_prev_chain_hash=prev_chain_hash,
            key_bytes=key_bytes,
            key_id=key_id,
        )
        if valid_ckpt is not None:
            os.replace(str(staging_path), str(ledger_path))
            _fsync_dir(ledger_path.parent)
            return int(valid_ckpt["seq"]), str(valid_ckpt["chain_hash"])
        # Leftover staging file was partial/stale: remove and mint a fresh checkpoint.
        try:
            staging_path.unlink()
        except OSError:
            pass

    ckpt_entry, ckpt_seq, ckpt_chain_hash = _build_checkpoint_entry(
        prev_epoch_file=last_archived.name,
        prev_epoch_seq=last_seq,
        prev_chain_hash=prev_chain_hash,
        key_bytes=key_bytes,
        key_id=key_id,
        hwrng_path=hwrng_path,
        hwrng_timeout_sec=hwrng_timeout_sec,
    )
    try:
        write_jsonl_durable_new(staging_path, ckpt_entry)
        _fsync_dir(ledger_path.parent)
    except OSError:
        try:
            staging_path.unlink()
        except OSError:
            pass
        raise
    os.replace(str(staging_path), str(ledger_path))
    _fsync_dir(ledger_path.parent)
    return ckpt_seq, ckpt_chain_hash


def sqlite_ledger_sidecar_paths(ledger_path: Union[str, Path]) -> Tuple[Path, Path]:
    """Return ``(wal_path, shm_path)`` sibling paths for a SQLite WAL ledger."""
    base = os.fspath(ledger_path)
    return Path(f"{base}-wal"), Path(f"{base}-shm")


def validate_sqlite_ledger_paths(
    ledger_path: Union[str, Path],
    *,
    allow_missing: bool = False,
) -> None:
    """Validate SQLite ledger DB and WAL/SHM sidecars are regular files (no symlinks/FIFOs)."""
    db_path = Path(ledger_path)
    wal_path, shm_path = sqlite_ledger_sidecar_paths(db_path)

    for idx, candidate in enumerate((db_path, wal_path, shm_path)):
        try:
            st = os.lstat(candidate)
        except FileNotFoundError:
            if idx == 0 and not allow_missing:
                raise LedgerCorruptionError(
                    f"missing SQLite ledger at {candidate}",
                    err="ledger_missing",
                    file_name=candidate.name,
                    line=0,
                )
            continue
        except OSError as exc:
            raise LedgerCorruptionError(
                f"unreadable SQLite ledger artifact {candidate.name}: {exc}",
                err="invalid_ledger_file",
                file_name=candidate.name,
                line=0,
            ) from exc
        if stat.S_ISLNK(st.st_mode):
            raise LedgerCorruptionError(
                f"refusing symlink SQLite ledger artifact: {candidate}",
                err="symlink_rejected",
                file_name=candidate.name,
                line=0,
            )
        if not stat.S_ISREG(st.st_mode):
            raise LedgerCorruptionError(
                f"refusing non-regular SQLite ledger artifact: {candidate}",
                err="invalid_ledger_file",
                file_name=candidate.name,
                line=0,
            )


def _sqlite_readonly_uri(ledger_path: Union[str, Path]) -> str:
    quoted = urllib.parse.quote(os.fspath(ledger_path), safe="/")
    return f"file:{quoted}?mode=ro"


def open_sqlite_ledger_readonly(ledger_path: Union[str, Path]) -> sqlite3.Connection:
    """Open an existing SQLite vault ledger strictly in read-only URI mode (``?mode=ro``)."""
    db_path = Path(ledger_path)
    validate_sqlite_ledger_paths(db_path, allow_missing=False)
    return sqlite3.connect(_sqlite_readonly_uri(db_path), uri=True, timeout=5)


def validate_sqlite_ledger_schema(
    conn: sqlite3.Connection,
    ledger_name: str,
    *,
    require_triggers: bool = False,
) -> None:
    """Verify ``vault_ledger`` table exists with exact columns (and optional immutability triggers)."""
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
        (SQLITE_LEDGER_TABLE,),
    ).fetchone()
    if row is None:
        raise LedgerCorruptionError(
            f"SQLite ledger {ledger_name} missing required table {SQLITE_LEDGER_TABLE}",
            err="missing_table",
            file_name=ledger_name,
            line=0,
        )

    cols = [
        str(r[1])
        for r in conn.execute(f"PRAGMA table_info({SQLITE_LEDGER_TABLE})").fetchall()
    ]
    missing = [c for c in SQLITE_LEDGER_COLUMNS if c not in cols]
    if missing:
        raise LedgerCorruptionError(
            f"SQLite ledger {ledger_name} missing required columns: {','.join(missing)}",
            err="missing_columns",
            file_name=ledger_name,
            line=0,
        )
    unexpected = sorted(set(cols) - set(SQLITE_LEDGER_COLUMNS))
    if unexpected:
        raise LedgerCorruptionError(
            f"SQLite ledger {ledger_name} has unexpected columns: {','.join(unexpected)}",
            err="unexpected_columns",
            file_name=ledger_name,
            line=0,
        )

    if require_triggers:
        triggers = {
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name=?",
                (SQLITE_LEDGER_TABLE,),
            ).fetchall()
        }
        missing_triggers = [t for t in SQLITE_LEDGER_TRIGGERS if t not in triggers]
        if missing_triggers:
            raise LedgerCorruptionError(
                f"SQLite ledger {ledger_name} missing immutability triggers: {','.join(missing_triggers)}",
                err="missing_triggers",
                file_name=ledger_name,
                line=0,
            )


def _open_sqlite_ledger_rw(ledger_path: Path) -> sqlite3.Connection:
    """Open or initialize ``vault_ledger.db`` with WAL mode, FULL sync, schema, and triggers."""
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    validate_sqlite_ledger_paths(ledger_path, allow_missing=True)
    conn = sqlite3.connect(str(ledger_path), timeout=5)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA foreign_keys=ON")
        for stmt in _SQLITE_LEDGER_DDL_STATEMENTS:
            conn.execute(stmt)
        conn.commit()
        validate_sqlite_ledger_schema(conn, ledger_path.name, require_triggers=True)
    except BaseException:
        conn.close()
        raise
    return conn


def _inspect_existing_sqlite_ledger(
    ledger_path: Path,
) -> Tuple[bool, int, Set[str], Optional[Dict[str, Any]], int, str]:
    """Inspect an existing SQLite ledger using indexed queries only.

    Returns ``(db_exists, existing_count, already_sealed, head_row, last_seq, prev_chain_hash)``.
    """
    validate_sqlite_ledger_paths(ledger_path, allow_missing=True)
    if not ledger_path.exists():
        return False, 0, set(), None, 0, LEDGER_GENESIS_HASH

    conn: Optional[sqlite3.Connection] = None
    try:
        conn = open_sqlite_ledger_readonly(ledger_path)
        validate_sqlite_ledger_schema(conn, ledger_path.name, require_triggers=True)
        count_row = conn.execute(
            f"SELECT COUNT(*) FROM {SQLITE_LEDGER_TABLE}"
        ).fetchone()
        existing_count = int(count_row[0]) if count_row else 0
        already_sealed = {
            str(r[0])
            for r in conn.execute(
                f"SELECT file_name FROM {SQLITE_LEDGER_TABLE}"
            ).fetchall()
            if isinstance(r[0], str)
        }
        cols_sql = ", ".join(SQLITE_LEDGER_COLUMNS)
        head_tuple = conn.execute(
            f"SELECT {cols_sql} FROM {SQLITE_LEDGER_TABLE} ORDER BY seq DESC LIMIT 1"
        ).fetchone()
    except LedgerCorruptionError:
        raise
    except sqlite3.Error as exc:
        raise LedgerCorruptionError(
            f"corrupt SQLite ledger {ledger_path.name}: {exc}",
            err="sqlite_error",
            file_name=ledger_path.name,
            line=0,
        ) from exc
    finally:
        if conn is not None:
            conn.close()

    if head_tuple is None:
        return True, 0, already_sealed, None, 0, LEDGER_GENESIS_HASH

    head_row = dict(zip(SQLITE_LEDGER_COLUMNS, head_tuple))
    head_seq = head_row["seq"]
    if isinstance(head_seq, bool) or not isinstance(head_seq, int) or head_seq != existing_count:
        raise LedgerCorruptionError(
            f"expected head seq={existing_count}, got {head_seq}",
            err="sequence_gap",
            file_name=ledger_path.name,
            line=int(head_seq) if isinstance(head_seq, int) and not isinstance(head_seq, bool) else 0,
        )
    head_hash = head_row["chain_hash"]
    if not isinstance(head_hash, str) or not head_hash:
        raise LedgerCorruptionError(
            f"SQLite ledger {ledger_path.name} head row has invalid chain_hash",
            err="malformed_row",
            file_name=ledger_path.name,
            line=head_seq,
        )
    return True, existing_count, already_sealed, head_row, head_seq, head_hash


def _verify_sqlite_head_row(
    head_row: Dict[str, Any],
    *,
    ledger_name: str,
    key_bytes: bytes,
    key_id: str,
) -> None:
    """Validate cryptographic integrity of the latest SQLite ledger row in O(1)."""
    line_no = int(head_row["seq"])
    if head_row["key_id"] != key_id:
        raise LedgerCorruptionError(
            f"expected key_id={key_id}, got {head_row['key_id']}",
            err="key_id_mismatch",
            file_name=ledger_name,
            line=line_no,
        )
    if head_row["algorithm"] != KEY_ALGORITHM:
        raise LedgerCorruptionError(
            f"expected algorithm={KEY_ALGORITHM}, got {head_row['algorithm']}",
            err="invalid_algorithm",
            file_name=ledger_name,
            line=line_no,
        )
    nonce_hex = head_row["hwrng_nonce"]
    if not isinstance(nonce_hex, str) or len(nonce_hex) < 16:
        raise LedgerCorruptionError(
            f"ledger {ledger_name} row {line_no} has missing/short hwrng_nonce",
            err="invalid_nonce",
            file_name=ledger_name,
            line=line_no,
        )
    try:
        bytes.fromhex(nonce_hex)
    except ValueError as exc:
        raise LedgerCorruptionError(
            f"ledger {ledger_name} row {line_no} has non-hex hwrng_nonce",
            err="invalid_nonce",
            file_name=ledger_name,
            line=line_no,
        ) from exc

    entry_core = {k: head_row[k] for k in SEGMENT_CORE_FIELDS}
    recomputed_chain = compute_chain_hash(entry_core)
    row_chain_hash = head_row["chain_hash"]
    if not _safe_compare_ascii_digest(recomputed_chain, row_chain_hash):
        raise LedgerCorruptionError(
            f"chain_hash mismatch in {ledger_name} row {line_no}",
            err="chain_hash_mismatch",
            file_name=ledger_name,
            line=line_no,
        )
    recomputed_sig = compute_entry_signature(key_bytes, entry_core, row_chain_hash)
    if not _safe_compare_ascii_digest(recomputed_sig, head_row["signature"]):
        raise LedgerCorruptionError(
            f"signature mismatch in {ledger_name} row {line_no}",
            err="signature_mismatch",
            file_name=ledger_name,
            line=line_no,
        )


def seal_ring_manifest(
    out_dir: Union[str, Path] = DEFAULT_OUT_DIR,
    rfdb_path: Union[str, Path] = DEFAULT_RFDB_PATH,
    ring_dirs: Sequence[Union[str, Path]] = (DEFAULT_RING_DIR, DEFAULT_USB_RING_DIR),
    hwrng_path: Union[str, Path] = DEFAULT_HWRNG_PATH,
    max_file_bytes: int = VAULT_MAX_FILE_BYTES,
    hwrng_timeout_sec: float = 1.0,
    max_epoch_bytes: Optional[int] = None,
    lock_path: Optional[Union[str, Path]] = None,
    lock_held: bool = False,
) -> Dict[str, Any]:
    """Seal newly completed ``ring_manifest`` segments into the SQLite WAL hash-chained ledger.

    ZERO-MOCK: if ``/dev/hwrng`` is unavailable when anchoring a key or sealing a
    segment, returns ``STANDBY_NO_HWRNG`` and writes zero synthetic entries.
    ``max_epoch_bytes`` is accepted for backward compatibility and ignored because
    the SQLite WAL ledger never rotates.
    """
    _ = max_epoch_bytes
    out_path = Path(out_dir)
    ledger_path = out_path / DEFAULT_LEDGER_PATH.name
    key_path = out_path / DEFAULT_KEY_PATH.name
    effective_lock = (
        Path(lock_path) if lock_path is not None else (out_path / DEFAULT_LOCK_PATH.name)
    )

    acquired_fd: Optional[int] = None
    if not lock_held:
        acquired_fd = acquire_exclusive_lock(effective_lock)
        if acquired_fd is None:
            return {
                "ts": utc_iso(),
                "state": STATE_STANDBY_LOCK_CONTENTION,
                "reason": f"another vault_sentinel instance holds {effective_lock}",
                "sealed_new": 0,
                "total_sealed": 0,
                "skipped": [],
                "key_id": None,
                "ledger_path": str(ledger_path),
                "synthetic_records": 0,
            }

    conn: Optional[sqlite3.Connection] = None
    try:
        manifest_rows = read_ring_manifest_rows(rfdb_path=rfdb_path)
        try:
            (
                db_exists,
                existing_sealed_count,
                already_sealed,
                head_row,
                last_seq,
                prev_chain_hash,
            ) = _inspect_existing_sqlite_ledger(ledger_path)
        except LedgerCorruptionError as exc:
            return {
                "ts": utc_iso(),
                "state": STATE_DEGRADED_LEDGER_CORRUPT,
                "reason": str(exc),
                "error": {
                    "err": exc.err,
                    "file": exc.file_name,
                    "line": exc.line,
                    "detail": str(exc),
                },
                "sealed_new": 0,
                "total_sealed": 0,
                "skipped": [],
                "key_id": None,
                "ledger_path": str(ledger_path),
                "synthetic_records": 0,
            }

        if existing_sealed_count == 0 and not db_exists and not manifest_rows:
            return {
                "ts": utc_iso(),
                "state": STATE_PREFLIGHT_DEGRADED,
                "reason": "no ring_manifest segments available to seal",
                "sealed_new": 0,
                "total_sealed": 0,
                "skipped": [],
                "key_id": None,
                "ledger_path": str(ledger_path),
                "synthetic_records": 0,
            }

        key_bytes: Optional[bytes] = None
        key_id: Optional[str] = None
        if existing_sealed_count > 0 or key_path.exists() or key_path.is_symlink():
            try:
                key_bytes, key_meta = anchor_or_load_signing_key(
                    key_path=key_path,
                    hwrng_path=hwrng_path,
                    timeout_sec=hwrng_timeout_sec,
                    allow_create=False,
                )
            except HwrngUnavailableError as exc:
                return {
                    "ts": utc_iso(),
                    "state": STATE_STANDBY_NO_HWRNG,
                    "reason": str(exc),
                    "sealed_new": 0,
                    "total_sealed": existing_sealed_count,
                    "skipped": [],
                    "key_id": None,
                    "ledger_path": str(ledger_path),
                    "synthetic_records": 0,
                }
            except LedgerCorruptionError as exc:
                return {
                    "ts": utc_iso(),
                    "state": STATE_DEGRADED_LEDGER_CORRUPT,
                    "reason": str(exc),
                    "error": {
                        "err": exc.err,
                        "file": exc.file_name,
                        "line": exc.line,
                        "detail": str(exc),
                    },
                    "sealed_new": 0,
                    "total_sealed": existing_sealed_count,
                    "skipped": [],
                    "key_id": None,
                    "ledger_path": str(ledger_path),
                    "synthetic_records": 0,
                }

            key_id = str(key_meta["key_id"])

            if head_row is not None:
                try:
                    _verify_sqlite_head_row(
                        head_row,
                        ledger_name=ledger_path.name,
                        key_bytes=key_bytes,
                        key_id=key_id,
                    )
                except LedgerCorruptionError as exc:
                    return {
                        "ts": utc_iso(),
                        "state": STATE_DEGRADED_LEDGER_CORRUPT,
                        "reason": str(exc),
                        "error": {
                            "err": exc.err,
                            "file": exc.file_name,
                            "line": exc.line,
                            "detail": str(exc),
                        },
                        "sealed_new": 0,
                        "total_sealed": existing_sealed_count,
                        "skipped": [],
                        "key_id": key_id,
                        "ledger_path": str(ledger_path),
                        "synthetic_records": 0,
                    }

        already_sealed_paths: Set[str] = set()
        already_sealed_file_ids: Set[Tuple[int, int]] = set()
        for existing_name in already_sealed:
            loc = _locate_confined_ring_file(existing_name, ring_dirs=ring_dirs)
            if loc["ok"]:
                already_sealed_paths.add(str(loc["resolved_path"]))
                loc_file_id = loc.get("file_id")
                if isinstance(loc_file_id, tuple) and len(loc_file_id) == 2:
                    already_sealed_file_ids.add(loc_file_id)

        sealed_new = 0
        skipped: List[Dict[str, Any]] = []

        for row in manifest_rows:
            fname = row["file_name"]
            if fname in already_sealed:
                continue

            hashed = hash_confined_ring_file(
                fname,
                ring_dirs=ring_dirs,
                max_bytes=max_file_bytes,
            )
            if not hashed["ok"]:
                skipped.append(
                    {"file_name": fname, "reason": hashed.get("err", "hash_error")}
                )
                continue

            resolved_path = hashed.get("resolved_path")
            if isinstance(resolved_path, str) and resolved_path in already_sealed_paths:
                skipped.append(
                    {"file_name": fname, "reason": "duplicate_resolved_path"}
                )
                continue

            file_id = hashed.get("file_id")
            if (
                isinstance(file_id, tuple)
                and len(file_id) == 2
                and file_id in already_sealed_file_ids
            ):
                skipped.append(
                    {"file_name": fname, "reason": "duplicate_inode"}
                )
                continue

            manifest_sha = row.get("manifest_sha")
            if isinstance(manifest_sha, str) and manifest_sha:
                if (
                    manifest_sha != hashed["sha256"]
                    and manifest_sha != hashed["sha256"][:32]
                ):
                    skipped.append(
                        {"file_name": fname, "reason": "manifest_sha_mismatch"}
                    )
                    continue

            try:
                nonce = read_hwrng_bytes(
                    hwrng_path=hwrng_path,
                    nbytes=HWRNG_NONCE_BYTES,
                    timeout_sec=hwrng_timeout_sec,
                )
            except HwrngUnavailableError as exc:
                return {
                    "ts": utc_iso(),
                    "state": STATE_STANDBY_NO_HWRNG,
                    "reason": str(exc),
                    "sealed_new": sealed_new,
                    "total_sealed": existing_sealed_count + sealed_new,
                    "skipped": skipped,
                    "key_id": key_id,
                    "ledger_path": str(ledger_path),
                    "synthetic_records": 0,
                }

            if key_bytes is None or key_id is None:
                try:
                    key_bytes, key_meta = anchor_or_load_signing_key(
                        key_path=key_path,
                        hwrng_path=hwrng_path,
                        timeout_sec=hwrng_timeout_sec,
                        allow_create=True,
                    )
                except HwrngUnavailableError as exc:
                    return {
                        "ts": utc_iso(),
                        "state": STATE_STANDBY_NO_HWRNG,
                        "reason": str(exc),
                        "sealed_new": sealed_new,
                        "total_sealed": existing_sealed_count + sealed_new,
                        "skipped": skipped,
                        "key_id": None,
                        "ledger_path": str(ledger_path),
                        "synthetic_records": 0,
                    }
                except LedgerCorruptionError as exc:
                    return {
                        "ts": utc_iso(),
                        "state": STATE_DEGRADED_LEDGER_CORRUPT,
                        "reason": str(exc),
                        "error": {
                            "err": exc.err,
                            "file": exc.file_name,
                            "line": exc.line,
                            "detail": str(exc),
                        },
                        "sealed_new": sealed_new,
                        "total_sealed": existing_sealed_count + sealed_new,
                        "skipped": skipped,
                        "key_id": None,
                        "ledger_path": str(ledger_path),
                        "synthetic_records": 0,
                    }
                key_id = str(key_meta["key_id"])

            if conn is None:
                try:
                    conn = _open_sqlite_ledger_rw(ledger_path)
                except (LedgerCorruptionError, sqlite3.Error) as exc:
                    err_code = exc.err if isinstance(exc, LedgerCorruptionError) else "sqlite_error"
                    err_file = exc.file_name if isinstance(exc, LedgerCorruptionError) else ledger_path.name
                    return {
                        "ts": utc_iso(),
                        "state": STATE_DEGRADED_LEDGER_CORRUPT,
                        "reason": str(exc),
                        "error": {
                            "err": err_code,
                            "file": err_file,
                            "line": 0,
                            "detail": str(exc),
                        },
                        "sealed_new": sealed_new,
                        "total_sealed": existing_sealed_count + sealed_new,
                        "skipped": skipped,
                        "key_id": key_id,
                        "ledger_path": str(ledger_path),
                        "synthetic_records": 0,
                    }

            ts_now = utc_iso()
            seq = last_seq + 1
            entry_core: Dict[str, Any] = {
                "seq": seq,
                "file_name": fname,
                "size": int(hashed["size"]),
                "sha256": str(hashed["sha256"]),
                "prev_chain_hash": prev_chain_hash,
                "ts": ts_now,
                "hwrng_nonce": nonce.hex(),
                "key_id": key_id,
                "algorithm": KEY_ALGORITHM,
            }
            chain_hash = compute_chain_hash(entry_core)
            signature = compute_entry_signature(key_bytes, entry_core, chain_hash)

            conn.execute(
                f"INSERT INTO {SQLITE_LEDGER_TABLE} ("
                "seq, file_name, size, sha256, prev_chain_hash, ts, "
                "hwrng_nonce, key_id, algorithm, chain_hash, signature"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    seq,
                    fname,
                    int(hashed["size"]),
                    str(hashed["sha256"]),
                    prev_chain_hash,
                    ts_now,
                    nonce.hex(),
                    key_id,
                    KEY_ALGORITHM,
                    chain_hash,
                    signature,
                ),
            )
            conn.commit()
            already_sealed.add(fname)
            if isinstance(resolved_path, str):
                already_sealed_paths.add(resolved_path)
            if isinstance(file_id, tuple) and len(file_id) == 2:
                already_sealed_file_ids.add(file_id)
            last_seq = seq
            prev_chain_hash = chain_hash
            sealed_new += 1

        total_sealed = existing_sealed_count + sealed_new
        if total_sealed > 0:
            state = STATE_LIVE_VAULT_SEALED
            reason = f"sealed {sealed_new} new segment(s) ({total_sealed} total)"
        else:
            state = STATE_PREFLIGHT_DEGRADED
            reason = (
                f"no segments sealed (0 total, {len(skipped)} skipped)"
                if skipped
                else "no segments sealed (0 total)"
            )

        return {
            "ts": utc_iso(),
            "state": state,
            "reason": reason,
            "sealed_new": sealed_new,
            "total_sealed": total_sealed,
            "skipped": skipped,
            "key_id": key_id,
            "head_chain_hash": prev_chain_hash,
            "ledger_path": str(ledger_path),
            "key_path": str(key_path),
            "synthetic_records": 0,
        }
    finally:
        if conn is not None:
            conn.close()
        release_exclusive_lock(acquired_fd)
