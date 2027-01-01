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
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union
from urllib.parse import quote as _url_quote

from . import (
    DEFAULT_HWRNG_PATH,
    DEFAULT_KEY_PATH,
    DEFAULT_LEDGER_PATH,
    DEFAULT_LEGACY_LEDGER_PATH,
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
    validate_regular_file_nofollow,
    write_json_atomic,
    write_jsonl_durable_new,
)

KEY_ALGORITHM = "HMAC-SHA256"
CHECKPOINT_ROW_TYPE = "checkpoint"
SEGMENT_ROW_TYPE = "segment"
SQLITE_MAGIC_HEADER = b"SQLite format 3\x00"
SQLITE_EXTENSIONS = frozenset({".db", ".sqlite", ".sqlite3"})
SQLITE_SIDECAR_SUFFIXES: Tuple[str, ...] = ("-wal", "-shm", "-journal")
SQLITE_BUSY_TIMEOUT_MS = 5000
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


def sqlite_sidecar_paths(db_path: Union[str, Path]) -> Tuple[Path, ...]:
    """Return SQLite WAL/SHM/journal sidecar paths adjacent to ``db_path``."""
    base = os.fspath(db_path)
    return tuple(Path(f"{base}{suffix}") for suffix in SQLITE_SIDECAR_SUFFIXES)


def validate_sqlite_ledger_files(
    db_path: Union[str, Path],
    *,
    allow_missing_db: bool = False,
) -> bool:
    """Validate that ``db_path`` and any present WAL/SHM/journal sidecars are regular non-symlinks.

    Returns ``True`` if ``db_path`` exists, or ``False`` if ``allow_missing_db=True``
    and ``db_path`` is absent. Raises ``LedgerCorruptionError`` on any symlink or
    non-regular file.
    """
    target = Path(db_path)
    try:
        db_exists = validate_regular_file_nofollow(
            target, allow_missing=allow_missing_db
        )
    except FileNotFoundError:
        raise
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise LedgerCorruptionError(
                f"refusing symlink ledger database: {target}",
                err="symlink_rejected",
                file_name=target.name,
                line=0,
            ) from exc
        raise LedgerCorruptionError(
            f"unreadable or non-regular ledger database {target.name}: {exc}",
            err="invalid_ledger_file",
            file_name=target.name,
            line=0,
        ) from exc

    for sidecar in sqlite_sidecar_paths(target):
        try:
            validate_regular_file_nofollow(sidecar, allow_missing=True)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise LedgerCorruptionError(
                    f"refusing symlink SQLite sidecar: {sidecar}",
                    err="symlink_rejected",
                    file_name=sidecar.name,
                    line=0,
                ) from exc
            raise LedgerCorruptionError(
                f"unreadable or non-regular SQLite sidecar {sidecar.name}: {exc}",
                err="invalid_ledger_file",
                file_name=sidecar.name,
                line=0,
            ) from exc

    return db_exists


def is_sqlite_ledger_path(path: Union[str, Path]) -> bool:
    """Return True if ``path`` refers to a SQLite ledger database (by suffix or file magic)."""
    target = Path(path)
    if target.suffix.lower() in SQLITE_EXTENSIONS:
        return True
    try:
        with open_regular_readonly(target, binary=True) as fh:
            header = fh.read(len(SQLITE_MAGIC_HEADER))
        return header == SQLITE_MAGIC_HEADER
    except OSError:
        return False


def _sqlite_uri(db_path: Path, *, mode: str) -> str:
    abs_path = os.path.abspath(os.fspath(db_path))
    return f"file:{_url_quote(abs_path, safe='/:')}?mode={mode}"


def _init_sqlite_schema(conn: sqlite3.Connection) -> None:
    """Initialize SQLite WAL vault ledger schema idempotently inside a write transaction."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ledger_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ledger_rows (
                seq INTEGER PRIMARY KEY,
                epoch_id INTEGER NOT NULL,
                epoch_row_idx INTEGER NOT NULL,
                row_type TEXT NOT NULL,
                file_name TEXT,
                size INTEGER,
                sha256 TEXT,
                prev_epoch_file TEXT,
                prev_epoch_seq INTEGER,
                prev_chain_hash TEXT NOT NULL,
                ts TEXT NOT NULL,
                hwrng_nonce TEXT NOT NULL,
                key_id TEXT NOT NULL,
                algorithm TEXT NOT NULL,
                chain_hash TEXT NOT NULL,
                signature TEXT NOT NULL,
                UNIQUE(epoch_id, epoch_row_idx)
            )
            """
        )
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_ledger_rows_file_name
                ON ledger_rows(file_name) WHERE file_name IS NOT NULL
            """
        )
        conn.execute(
            "INSERT OR IGNORE INTO ledger_meta(key, value) VALUES ('schema_version', '1')"
        )
        conn.execute("COMMIT")
    except BaseException:
        try:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def _connect_sqlite_ro(db_path: Path) -> sqlite3.Connection:
    """Open an existing SQLite ledger database read-only after O_NOFOLLOW validation."""
    validate_sqlite_ledger_files(db_path, allow_missing_db=False)
    conn = sqlite3.connect(
        _sqlite_uri(db_path, mode="ro"),
        uri=True,
        timeout=SQLITE_BUSY_TIMEOUT_MS / 1000.0,
    )
    try:
        conn.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
    except BaseException:
        conn.close()
        raise
    return conn


def _connect_sqlite_rw(db_path: Path) -> sqlite3.Connection:
    """Open or create a SQLite WAL ledger database with synchronous=FULL."""
    validate_sqlite_ledger_files(db_path, allow_missing_db=True)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.lstat(db_path)
        existed = True
    except FileNotFoundError:
        existed = False

    if not existed:
        # Initialize schema + WAL mode in a private sibling temp file and
        # atomically link into place (never overwriting an existing DB) so
        # concurrent readers/writers never observe a 0-byte/schema-less DB.
        tmp_path = db_path.parent / (
            f".{db_path.name}.init.{os.getpid()}.{os.urandom(4).hex()}.tmp"
        )
        try:
            init_conn = sqlite3.connect(
                os.fspath(tmp_path),
                timeout=SQLITE_BUSY_TIMEOUT_MS / 1000.0,
                isolation_level=None,
            )
            try:
                init_conn.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
                init_conn.execute("PRAGMA journal_mode=WAL")
                init_conn.execute("PRAGMA synchronous=FULL")
                init_conn.execute("PRAGMA foreign_keys=ON")
                _init_sqlite_schema(init_conn)
            finally:
                init_conn.close()
            try:
                os.link(os.fspath(tmp_path), os.fspath(db_path))
                _fsync_dir(db_path.parent)
            except FileExistsError:
                pass
        finally:
            for p in (tmp_path, *sqlite_sidecar_paths(tmp_path)):
                try:
                    os.unlink(p)
                except FileNotFoundError:
                    pass
        validate_sqlite_ledger_files(db_path, allow_missing_db=False)

    conn = sqlite3.connect(
        os.fspath(db_path),
        timeout=SQLITE_BUSY_TIMEOUT_MS / 1000.0,
        isolation_level=None,
    )
    try:
        conn.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA foreign_keys=ON")
        _init_sqlite_schema(conn)
    except BaseException:
        conn.close()
        raise
    return conn


def _sqlite_row_to_dict(raw_row: Tuple[Any, ...]) -> Dict[str, Any]:
    (
        seq,
        _epoch_id,
        _epoch_row_idx,
        row_type,
        file_name,
        size,
        sha256,
        prev_epoch_file,
        prev_epoch_seq,
        prev_chain_hash,
        ts,
        hwrng_nonce,
        key_id,
        algorithm,
        chain_hash,
        signature,
    ) = raw_row
    if row_type == CHECKPOINT_ROW_TYPE:
        return {
            "row_type": CHECKPOINT_ROW_TYPE,
            "seq": seq,
            "prev_epoch_file": prev_epoch_file,
            "prev_epoch_seq": prev_epoch_seq,
            "prev_chain_hash": prev_chain_hash,
            "ts": ts,
            "hwrng_nonce": hwrng_nonce,
            "key_id": key_id,
            "algorithm": algorithm,
            "chain_hash": chain_hash,
            "signature": signature,
        }
    row_dict: Dict[str, Any] = {
        "seq": seq,
        "file_name": file_name,
        "size": size,
        "sha256": sha256,
        "prev_chain_hash": prev_chain_hash,
        "ts": ts,
        "hwrng_nonce": hwrng_nonce,
        "key_id": key_id,
        "algorithm": algorithm,
        "chain_hash": chain_hash,
        "signature": signature,
    }
    if row_type != SEGMENT_ROW_TYPE:
        row_dict["row_type"] = row_type
    return row_dict


def _insert_sqlite_row(
    conn: sqlite3.Connection,
    *,
    epoch_id: int,
    epoch_row_idx: int,
    entry: Dict[str, Any],
) -> None:
    is_checkpoint = entry.get("row_type") == CHECKPOINT_ROW_TYPE
    conn.execute(
        """
        INSERT INTO ledger_rows (
            seq, epoch_id, epoch_row_idx, row_type,
            file_name, size, sha256,
            prev_epoch_file, prev_epoch_seq,
            prev_chain_hash, ts, hwrng_nonce,
            key_id, algorithm, chain_hash, signature
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            entry["seq"],
            epoch_id,
            epoch_row_idx,
            CHECKPOINT_ROW_TYPE if is_checkpoint else SEGMENT_ROW_TYPE,
            None if is_checkpoint else entry["file_name"],
            None if is_checkpoint else entry["size"],
            None if is_checkpoint else entry["sha256"],
            entry["prev_epoch_file"] if is_checkpoint else None,
            entry["prev_epoch_seq"] if is_checkpoint else None,
            entry["prev_chain_hash"],
            entry["ts"],
            entry["hwrng_nonce"],
            entry["key_id"],
            entry["algorithm"],
            entry["chain_hash"],
            entry["signature"],
        ),
    )


def _estimate_entry_jsonl_bytes(entry: Dict[str, Any]) -> int:
    return len(
        (json.dumps(entry, sort_keys=True, separators=(",", ":")) + "\n").encode(
            "utf-8"
        )
    )


def _logical_epoch_path(db_path: Path, epoch_id: int, is_final: bool) -> Path:
    if is_final:
        return db_path
    return db_path.parent / f"{db_path.stem}.{epoch_id:06d}.jsonl"


def _load_sqlite_ledger_epochs(
    db_path: Path,
) -> Tuple[
    List[Tuple[Path, List[Tuple[int, Dict[str, Any]]]]],
    List[Dict[str, Any]],
    int,
    str,
]:
    """Load existing SQLite WAL ledger rows grouped by epoch_id."""
    db_exists = validate_sqlite_ledger_files(db_path, allow_missing_db=True)
    if not db_exists:
        return [], [], 0, LEDGER_GENESIS_HASH

    conn: Optional[sqlite3.Connection] = None
    try:
        conn = _connect_sqlite_ro(db_path)
        qc = conn.execute("PRAGMA quick_check").fetchall()
        if qc != [("ok",)]:
            detail = "; ".join(str(r[0]) for r in qc) if qc else "quick_check failed"
            raise LedgerCorruptionError(
                f"SQLite integrity check failed for {db_path.name}: {detail}",
                err="database_corrupt",
                file_name=db_path.name,
                line=0,
            )
        raw_rows = conn.execute(
            """
            SELECT
                seq, epoch_id, epoch_row_idx, row_type,
                file_name, size, sha256,
                prev_epoch_file, prev_epoch_seq,
                prev_chain_hash, ts, hwrng_nonce,
                key_id, algorithm, chain_hash, signature
            FROM ledger_rows
            ORDER BY epoch_id ASC, epoch_row_idx ASC, seq ASC
            """
        ).fetchall()
    except sqlite3.DatabaseError as exc:
        raise LedgerCorruptionError(
            f"SQLite ledger database error in {db_path.name}: {exc}",
            err="database_corrupt",
            file_name=db_path.name,
            line=0,
        ) from exc
    finally:
        if conn is not None:
            conn.close()

    if not raw_rows:
        return [], [], 0, LEDGER_GENESIS_HASH

    grouped: Dict[int, List[Tuple[int, Dict[str, Any]]]] = {}
    all_rows: List[Dict[str, Any]] = []
    for raw_row in raw_rows:
        epoch_id = raw_row[1]
        if isinstance(epoch_id, bool) or not isinstance(epoch_id, int) or epoch_id < 1:
            raise LedgerCorruptionError(
                f"SQLite ledger {db_path.name} has invalid epoch_id: {epoch_id!r}",
                err="malformed_row",
                file_name=db_path.name,
                line=int(raw_row[0]) if isinstance(raw_row[0], int) else 0,
            )
        row_dict = _sqlite_row_to_dict(raw_row)
        seq_val = row_dict.get("seq")
        line_no = seq_val if (isinstance(seq_val, int) and not isinstance(seq_val, bool)) else 0
        grouped.setdefault(epoch_id, []).append((line_no, row_dict))
        all_rows.append(row_dict)

    sorted_epoch_ids = sorted(grouped.keys())
    loaded_epochs: List[Tuple[Path, List[Tuple[int, Dict[str, Any]]]]] = []
    for idx, epoch_id in enumerate(sorted_epoch_ids):
        is_final = idx == (len(sorted_epoch_ids) - 1)
        loaded_epochs.append(
            (_logical_epoch_path(db_path, epoch_id, is_final), grouped[epoch_id])
        )

    last = all_rows[-1]
    if isinstance(last.get("seq"), bool) or not isinstance(last.get("seq"), int):
        raise LedgerCorruptionError(
            f"SQLite ledger {db_path.name} has invalid last seq",
            err="malformed_row",
            file_name=db_path.name,
            line=0,
        )
    if not isinstance(last.get("chain_hash"), str) or not last.get("chain_hash"):
        raise LedgerCorruptionError(
            f"SQLite ledger {db_path.name} has invalid last chain_hash",
            err="malformed_row",
            file_name=db_path.name,
            line=0,
        )
    return loaded_epochs, all_rows, int(last["seq"]), str(last["chain_hash"])


def _current_sqlite_epoch_state(
    conn: sqlite3.Connection,
) -> Tuple[int, str, int, int, int]:
    """Return ``(last_seq, prev_chain_hash, epoch_id, epoch_row_idx, epoch_bytes)`` inside a tx."""
    last = conn.execute(
        """
        SELECT seq, chain_hash, epoch_id, epoch_row_idx
        FROM ledger_rows
        ORDER BY seq DESC
        LIMIT 1
        """
    ).fetchone()
    if last is None:
        return 0, LEDGER_GENESIS_HASH, 1, 0, 0
    last_seq, prev_chain_hash, epoch_id, epoch_row_idx = last
    epoch_raw_rows = conn.execute(
        """
        SELECT
            seq, epoch_id, epoch_row_idx, row_type,
            file_name, size, sha256,
            prev_epoch_file, prev_epoch_seq,
            prev_chain_hash, ts, hwrng_nonce,
            key_id, algorithm, chain_hash, signature
        FROM ledger_rows
        WHERE epoch_id = ?
        ORDER BY epoch_row_idx ASC, seq ASC
        """,
        (epoch_id,),
    ).fetchall()
    epoch_bytes = sum(
        _estimate_entry_jsonl_bytes(_sqlite_row_to_dict(r)) for r in epoch_raw_rows
    )
    return int(last_seq), str(prev_chain_hash), int(epoch_id), int(epoch_row_idx), epoch_bytes


def migrate_jsonl_to_sqlite(
    jsonl_path: Union[str, Path],
    db_path: Union[str, Path],
    *,
    key_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Atomically migrate a legacy JSONL ledger (including archived epochs) into SQLite WAL."""
    src_jsonl = Path(jsonl_path)
    dst_db = Path(db_path)

    loaded_epochs, rows, _last_seq, _last_hash = _load_existing_ledger_epochs(src_jsonl)
    if key_path is not None and rows:
        key_bytes, key_meta = anchor_or_load_signing_key(
            key_path=key_path,
            allow_create=False,
        )
        _verify_loaded_ledger_epochs(
            loaded_epochs,
            ledger_path=src_jsonl,
            key_bytes=key_bytes,
            key_id=str(key_meta["key_id"]),
        )

    conn = _connect_sqlite_rw(dst_db)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing_count = conn.execute("SELECT COUNT(*) FROM ledger_rows").fetchone()[0]
            if existing_count > 0:
                raise LedgerCorruptionError(
                    f"destination SQLite ledger {dst_db.name} is not empty ({existing_count} rows)",
                    err="migration_target_nonempty",
                    file_name=dst_db.name,
                    line=0,
                )
            for epoch_id, (_epoch_path, epoch_rows) in enumerate(loaded_epochs, start=1):
                for epoch_row_idx, (_line_no, row) in enumerate(epoch_rows, start=1):
                    _insert_sqlite_row(
                        conn,
                        epoch_id=epoch_id,
                        epoch_row_idx=epoch_row_idx,
                        entry=row,
                    )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    except sqlite3.DatabaseError as exc:
        raise LedgerCorruptionError(
            f"SQLite migration failed for {dst_db.name}: {exc}",
            err="database_corrupt",
            file_name=dst_db.name,
            line=0,
        ) from exc
    finally:
        conn.close()

    return {
        "migrated_rows": len(rows),
        "epochs": len(loaded_epochs),
        "source_path": str(src_jsonl),
        "db_path": str(dst_db),
    }


def _write_jsonl_rows_durable(target: Path, rows: Sequence[Dict[str, Any]]) -> None:
    """Write ``rows`` as compact JSONL to ``target`` refusing symlinks and special files."""
    target_str = os.fspath(target)
    if os.path.islink(target_str):
        raise OSError(errno.ELOOP, "refusing symlink target", target_str)
    try:
        pre_st = os.lstat(target_str)
    except FileNotFoundError:
        pre_st = None
    if pre_st is not None:
        if stat.S_ISLNK(pre_st.st_mode):
            raise OSError(errno.ELOOP, "refusing symlink target", target_str)
        if not stat.S_ISREG(pre_st.st_mode):
            raise OSError(errno.EINVAL, "not a regular file", target_str)

    target.parent.mkdir(parents=True, exist_ok=True)
    payload = "".join(
        json.dumps(r, sort_keys=True, separators=(",", ":")) + "\n" for r in rows
    ).encode("utf-8")
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_TRUNC
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    fd = os.open(target_str, flags, 0o644)
    fd_owned = True
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, "not a regular file", target_str)
        fh = os.fdopen(fd, "wb")
        fd_owned = False
        with fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
    except BaseException:
        if fd_owned:
            try:
                os.close(fd)
            except OSError:
                pass
        raise


def export_ledger_to_jsonl(
    db_path: Union[str, Path],
    out_jsonl_path: Union[str, Path],
    *,
    multi_epoch: bool = False,
) -> Dict[str, Any]:
    """Export a SQLite WAL vault ledger to plain-text JSONL snapshot file(s) offline."""
    src_db = Path(db_path)
    dst_jsonl = Path(out_jsonl_path)
    loaded_epochs, all_rows, _last_seq, _last_hash = _load_sqlite_ledger_epochs(src_db)

    output_paths: List[str] = []
    if multi_epoch and len(loaded_epochs) > 1:
        for idx, (_epoch_path, epoch_rows) in enumerate(loaded_epochs, start=1):
            is_final = idx == len(loaded_epochs)
            out_file = (
                dst_jsonl
                if is_final
                else (dst_jsonl.parent / f"{dst_jsonl.stem}.{idx:06d}{dst_jsonl.suffix}")
            )
            _write_jsonl_rows_durable(out_file, [row for _line, row in epoch_rows])
            output_paths.append(str(out_file))
    else:
        _write_jsonl_rows_durable(dst_jsonl, all_rows)
        output_paths.append(str(dst_jsonl))

    return {
        "exported_rows": len(all_rows),
        "epochs": len(loaded_epochs),
        "db_path": str(src_db),
        "output_paths": output_paths,
    }


def _seal_sqlite_segment_atomic(
    conn: sqlite3.Connection,
    *,
    ledger_path: Path,
    fname: str,
    file_size: int,
    file_sha256: str,
    nonce_hex: str,
    key_bytes: bytes,
    key_id: str,
    hwrng_path: Union[str, Path],
    hwrng_timeout_sec: float,
    max_epoch_bytes: Optional[int],
) -> Optional[Tuple[int, str]]:
    """Atomically seal one segment (plus optional epoch rollover checkpoint) in SQLite WAL.

    Returns ``(seq, chain_hash)`` if committed, or ``None`` if a concurrent
    writer already sealed ``fname``.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        dup = conn.execute(
            "SELECT 1 FROM ledger_rows WHERE file_name = ? LIMIT 1",
            (fname,),
        ).fetchone()
        if dup is not None:
            conn.execute("ROLLBACK")
            return None

        last_seq, prev_chain_hash, epoch_id, epoch_row_idx, epoch_bytes = (
            _current_sqlite_epoch_state(conn)
        )
        ts_now = utc_iso()
        seq = last_seq + 1
        entry_core: Dict[str, Any] = {
            "seq": seq,
            "file_name": fname,
            "size": file_size,
            "sha256": file_sha256,
            "prev_chain_hash": prev_chain_hash,
            "ts": ts_now,
            "hwrng_nonce": nonce_hex,
            "key_id": key_id,
            "algorithm": KEY_ALGORITHM,
        }
        chain_hash = compute_chain_hash(entry_core)
        signature = compute_entry_signature(key_bytes, entry_core, chain_hash)
        full_entry = dict(entry_core)
        full_entry["chain_hash"] = chain_hash
        full_entry["signature"] = signature

        probe_len = _estimate_entry_jsonl_bytes(full_entry)
        if (
            max_epoch_bytes is not None
            and max_epoch_bytes > 0
            and epoch_bytes > 0
            and (epoch_bytes + probe_len) > max_epoch_bytes
        ):
            prev_epoch_name = f"{ledger_path.stem}.{epoch_id:06d}.jsonl"
            ckpt_entry, ckpt_seq, ckpt_chain_hash = _build_checkpoint_entry(
                prev_epoch_file=prev_epoch_name,
                prev_epoch_seq=last_seq,
                prev_chain_hash=prev_chain_hash,
                key_bytes=key_bytes,
                key_id=key_id,
                hwrng_path=hwrng_path,
                hwrng_timeout_sec=hwrng_timeout_sec,
            )
            new_epoch_id = epoch_id + 1
            _insert_sqlite_row(
                conn,
                epoch_id=new_epoch_id,
                epoch_row_idx=1,
                entry=ckpt_entry,
            )

            seq = ckpt_seq + 1
            entry_core = {
                "seq": seq,
                "file_name": fname,
                "size": file_size,
                "sha256": file_sha256,
                "prev_chain_hash": ckpt_chain_hash,
                "ts": ts_now,
                "hwrng_nonce": nonce_hex,
                "key_id": key_id,
                "algorithm": KEY_ALGORITHM,
            }
            chain_hash = compute_chain_hash(entry_core)
            signature = compute_entry_signature(key_bytes, entry_core, chain_hash)
            full_entry = dict(entry_core)
            full_entry["chain_hash"] = chain_hash
            full_entry["signature"] = signature

            _insert_sqlite_row(
                conn,
                epoch_id=new_epoch_id,
                epoch_row_idx=2,
                entry=full_entry,
            )
        else:
            _insert_sqlite_row(
                conn,
                epoch_id=epoch_id,
                epoch_row_idx=epoch_row_idx + 1,
                entry=full_entry,
            )

        conn.execute("COMMIT")
        return seq, chain_hash
    except BaseException:
        try:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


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
    """
    out_path = Path(out_dir)
    ledger_path = out_path / DEFAULT_LEDGER_PATH.name
    legacy_jsonl_path = out_path / DEFAULT_LEGACY_LEDGER_PATH.name
    key_path = out_path / DEFAULT_KEY_PATH.name
    effective_lock = (
        Path(lock_path) if lock_path is not None else (out_path / DEFAULT_LOCK_PATH.name)
    )

    def _corrupt_response(
        exc: LedgerCorruptionError,
        *,
        sealed_new_cnt: int = 0,
        total_sealed_cnt: int = 0,
        skipped_list: Optional[List[Dict[str, Any]]] = None,
        kid: Optional[str] = None,
    ) -> Dict[str, Any]:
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
            "sealed_new": sealed_new_cnt,
            "total_sealed": total_sealed_cnt,
            "skipped": skipped_list if skipped_list is not None else [],
            "key_id": kid,
            "ledger_path": str(ledger_path),
            "synthetic_records": 0,
        }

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
        needs_legacy_migration = False
        active_verify_path = ledger_path
        try:
            db_exists = validate_sqlite_ledger_files(ledger_path, allow_missing_db=True)
            if db_exists:
                loaded_epochs, existing_rows, last_seq, prev_chain_hash = (
                    _load_sqlite_ledger_epochs(ledger_path)
                )
            else:
                legacy_epochs, legacy_symlinks = discover_ledger_epochs_strict(
                    legacy_jsonl_path
                )
                if legacy_symlinks:
                    sym = legacy_symlinks[0]
                    raise LedgerCorruptionError(
                        f"refusing symlink ledger epoch: {sym}",
                        err="symlink_rejected",
                        file_name=sym.name,
                        line=0,
                    )
                if legacy_epochs:
                    loaded_epochs, existing_rows, last_seq, prev_chain_hash = (
                        _load_existing_ledger_epochs(legacy_jsonl_path)
                    )
                    needs_legacy_migration = True
                    active_verify_path = legacy_jsonl_path
                else:
                    loaded_epochs, existing_rows, last_seq, prev_chain_hash = (
                        [],
                        [],
                        0,
                        LEDGER_GENESIS_HASH,
                    )
        except LedgerCorruptionError as exc:
            return _corrupt_response(exc)

        existing_segment_rows = [
            r for r in existing_rows if r.get("row_type") != CHECKPOINT_ROW_TYPE
        ]
        existing_sealed_count = len(existing_segment_rows)
        already_sealed = {
            str(r["file_name"]) for r in existing_segment_rows if "file_name" in r
        }

        if existing_sealed_count == 0 and not existing_rows and not manifest_rows:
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
        if existing_rows or key_path.exists() or key_path.is_symlink():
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
                return _corrupt_response(exc, total_sealed_cnt=existing_sealed_count)

            key_id = str(key_meta["key_id"])

            try:
                _verify_loaded_ledger_epochs(
                    loaded_epochs,
                    ledger_path=active_verify_path,
                    key_bytes=key_bytes,
                    key_id=key_id,
                )
                if needs_legacy_migration:
                    last_seq, prev_chain_hash = _recover_incomplete_rollover(
                        ledger_path=legacy_jsonl_path,
                        last_seq=last_seq,
                        prev_chain_hash=prev_chain_hash,
                        key_bytes=key_bytes,
                        key_id=key_id,
                        hwrng_path=hwrng_path,
                        hwrng_timeout_sec=hwrng_timeout_sec,
                    )
                    migrate_jsonl_to_sqlite(
                        legacy_jsonl_path,
                        ledger_path,
                        key_path=key_path,
                    )
            except HwrngUnavailableError as exc:
                return {
                    "ts": utc_iso(),
                    "state": STATE_STANDBY_NO_HWRNG,
                    "reason": str(exc),
                    "sealed_new": 0,
                    "total_sealed": existing_sealed_count,
                    "skipped": [],
                    "key_id": key_id,
                    "ledger_path": str(ledger_path),
                    "synthetic_records": 0,
                }
            except LedgerCorruptionError as exc:
                return _corrupt_response(
                    exc,
                    total_sealed_cnt=existing_sealed_count,
                    kid=key_id,
                )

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
                    return _corrupt_response(
                        exc,
                        sealed_new_cnt=sealed_new,
                        total_sealed_cnt=existing_sealed_count + sealed_new,
                        skipped_list=skipped,
                        kid=None,
                    )
                key_id = str(key_meta["key_id"])

            try:
                if conn is None:
                    conn = _connect_sqlite_rw(ledger_path)
                committed = _seal_sqlite_segment_atomic(
                    conn,
                    ledger_path=ledger_path,
                    fname=fname,
                    file_size=int(hashed["size"]),
                    file_sha256=str(hashed["sha256"]),
                    nonce_hex=nonce.hex(),
                    key_bytes=key_bytes,
                    key_id=key_id,
                    hwrng_path=hwrng_path,
                    hwrng_timeout_sec=hwrng_timeout_sec,
                    max_epoch_bytes=max_epoch_bytes,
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
            except LedgerCorruptionError as exc:
                return _corrupt_response(
                    exc,
                    sealed_new_cnt=sealed_new,
                    total_sealed_cnt=existing_sealed_count + sealed_new,
                    skipped_list=skipped,
                    kid=key_id,
                )
            except sqlite3.DatabaseError as exc:
                return _corrupt_response(
                    LedgerCorruptionError(
                        f"SQLite ledger write error in {ledger_path.name}: {exc}",
                        err="database_corrupt",
                        file_name=ledger_path.name,
                        line=0,
                    ),
                    sealed_new_cnt=sealed_new,
                    total_sealed_cnt=existing_sealed_count + sealed_new,
                    skipped_list=skipped,
                    kid=key_id,
                )

            already_sealed.add(fname)
            if isinstance(resolved_path, str):
                already_sealed_paths.add(resolved_path)
            if isinstance(file_id, tuple) and len(file_id) == 2:
                already_sealed_file_ids.add(file_id)
            if committed is not None:
                last_seq, prev_chain_hash = committed
                sealed_new += 1

        total_sealed = existing_sealed_count + sealed_new
        if conn is not None:
            try:
                cnt_row = conn.execute(
                    "SELECT COUNT(*) FROM ledger_rows WHERE row_type = 'segment'"
                ).fetchone()
                if cnt_row is not None:
                    total_sealed = int(cnt_row[0])
                head_row = conn.execute(
                    "SELECT chain_hash FROM ledger_rows ORDER BY seq DESC LIMIT 1"
                ).fetchone()
                if head_row is not None and isinstance(head_row[0], str):
                    prev_chain_hash = head_row[0]
            except sqlite3.DatabaseError:
                pass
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
            try:
                conn.close()
            except sqlite3.Error:
                pass
        release_exclusive_lock(acquired_fd)
