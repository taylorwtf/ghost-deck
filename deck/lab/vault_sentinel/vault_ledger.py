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
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from . import (
    DEFAULT_HWRNG_PATH,
    DEFAULT_KEY_PATH,
    DEFAULT_LEDGER_PATH,
    DEFAULT_OUT_DIR,
    DEFAULT_RFDB_PATH,
    DEFAULT_RING_DIR,
    DEFAULT_USB_RING_DIR,
    HWRNG_KEY_BYTES,
    HWRNG_NONCE_BYTES,
    LEDGER_GENESIS_HASH,
    STATE_LIVE_VAULT_SEALED,
    STATE_STANDBY_NO_HWRNG,
    VAULT_HASH_CHUNK_SIZE,
    VAULT_MAX_FILE_BYTES,
)
from .io_utils import append_jsonl_durable, load_json_opt, utc_iso, write_json_atomic

KEY_ALGORITHM = "HMAC-SHA256"
CHECKPOINT_ROW_TYPE = "checkpoint"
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


_NODE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_RESERVED_NODE_IDS = frozenset(("usb", ".", ".."))


def _is_valid_node_id(node_id: Any) -> bool:
    if not isinstance(node_id, str) or not node_id:
        return False
    if node_id in _RESERVED_NODE_IDS or "__" in node_id:
        return False
    return bool(_NODE_ID_RE.match(node_id))


def hash_confined_ring_file(
    name: Any,
    ring_dirs: Sequence[Union[str, Path]],
    max_bytes: int = VAULT_MAX_FILE_BYTES,
) -> Dict[str, Any]:
    """Safely locate and stream-hash a ring file confined strictly inside ``ring_dirs``."""
    if not _is_valid_vault_name(name):
        return {"ok": False, "err": "invalid_name", "name": name}

    node_subdir: Optional[str] = None
    if name.startswith("usb__"):
        target_name = name[5:]
        if not _is_valid_vault_name(target_name):
            return {"ok": False, "err": "invalid_name", "name": name}
        search_dirs: Sequence[Union[str, Path]] = [
            d for d in ring_dirs if d and _is_usb_ring_dir(d)
        ]
    elif "__" in name:
        node_id, target_name = name.split("__", 1)
        if not _is_valid_node_id(node_id) or not _is_valid_vault_name(target_name):
            return {"ok": False, "err": "invalid_name", "name": name}
        node_subdir = node_id
        search_dirs = [d for d in ring_dirs if d and _is_usb_ring_dir(d)]
    else:
        target_name = name
        search_dirs = ring_dirs

    fp: Optional[str] = None
    matched_dir: Optional[str] = None
    for d in search_dirs:
        if not d:
            continue
        d_str = str(d)
        if not os.path.isdir(d_str):
            continue
        base_real = os.path.realpath(d_str)
        if node_subdir is not None:
            peer_dir = os.path.join(base_real, node_subdir)
            if os.path.islink(peer_dir):
                return {"ok": False, "err": "invalid_path", "name": name}
            peer_real = os.path.realpath(peer_dir)
            try:
                if (
                    os.path.commonpath([base_real, peer_real]) != base_real
                    or peer_real == base_real
                ):
                    return {"ok": False, "err": "invalid_path", "name": name}
            except ValueError:
                continue
            if not os.path.isdir(peer_real):
                continue
            search_root = peer_real
        else:
            search_root = base_real

        cand = os.path.join(search_root, target_name)
        if os.path.islink(cand):
            return {"ok": False, "err": "invalid_path", "name": name}
        cand_real = os.path.realpath(cand)
        try:
            if (
                os.path.commonpath([search_root, cand_real]) != search_root
                or cand_real == search_root
            ):
                return {"ok": False, "err": "invalid_path", "name": name}
        except ValueError:
            continue
        if os.path.isfile(cand_real):
            fp = cand_real
            matched_dir = base_real
            break

    if not fp:
        return {"ok": False, "err": "missing", "name": name}

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(fp, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return {"ok": False, "err": "invalid_path", "name": name}
        if exc.errno == errno.ENOENT:
            return {"ok": False, "err": "missing", "name": name}
        return {"ok": False, "err": "io_error", "name": name}

    try:
        with os.fdopen(fd, "rb") as fh:
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode):
                return {"ok": False, "err": "invalid_path", "name": name}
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
) -> Tuple[bytes, Dict[str, Any]]:
    """Load an existing offline HMAC-SHA256 signing key or seed one from ``/dev/hwrng``."""
    target = Path(key_path)
    if target.is_file():
        meta = load_json_opt(target)
        if not meta or meta.get("algorithm") != KEY_ALGORITHM:
            raise ValueError(f"invalid signing key metadata at {target}")
        key_hex = meta.get("key_hex")
        if not isinstance(key_hex, str) or len(key_hex) != HWRNG_KEY_BYTES * 2:
            raise ValueError(f"invalid key_hex length at {target}")
        key_bytes = bytes.fromhex(key_hex)
        if meta.get("key_id") != compute_key_id(key_bytes):
            raise ValueError(f"key_id mismatch at {target}")
        return key_bytes, meta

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
    """Read completed ``ring_manifest`` rows from ``rf.db`` in read-only URI mode."""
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


def discover_ledger_epochs(ledger_path: Union[str, Path]) -> List[Path]:
    """Return all ledger epoch files in chronological order, ending with ``ledger_path``."""
    active = Path(ledger_path)
    parent = active.parent
    archived: List[Tuple[int, Path]] = []
    if parent.is_dir():
        pattern = re.compile(
            rf"^{re.escape(active.stem)}\.(\d+){re.escape(active.suffix)}$"
        )
        for entry in parent.iterdir():
            if entry.is_symlink() or not entry.is_file():
                continue
            m = pattern.match(entry.name)
            if m:
                archived.append((int(m.group(1)), entry))
    archived.sort(key=lambda item: (item[0], item[1].name))
    epochs = [p for _, p in archived]
    if active.is_file() and not active.is_symlink():
        epochs.append(active)
    return epochs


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


def _load_existing_ledger(ledger_path: Path) -> Tuple[List[Dict[str, Any]], int, str]:
    """Load existing ledger rows across all epochs and return ``(rows, last_seq, last_chain_hash)``."""
    epoch_paths = discover_ledger_epochs(ledger_path)
    if not epoch_paths:
        return [], 0, LEDGER_GENESIS_HASH
    rows: List[Dict[str, Any]] = []
    for epoch_path in epoch_paths:
        with open(epoch_path, "r", encoding="utf-8") as fh:
            for line_no, raw in enumerate(fh, start=1):
                text = raw.strip()
                if not text:
                    continue
                obj = json.loads(text)
                if not isinstance(obj, dict):
                    raise ValueError(
                        f"ledger {epoch_path.name} line {line_no} is not a JSON object"
                    )
                rows.append(obj)
    if not rows:
        return [], 0, LEDGER_GENESIS_HASH
    last = rows[-1]
    return rows, int(last["seq"]), str(last["chain_hash"])


def seal_ring_manifest(
    out_dir: Union[str, Path] = DEFAULT_OUT_DIR,
    rfdb_path: Union[str, Path] = DEFAULT_RFDB_PATH,
    ring_dirs: Sequence[Union[str, Path]] = (DEFAULT_RING_DIR, DEFAULT_USB_RING_DIR),
    hwrng_path: Union[str, Path] = DEFAULT_HWRNG_PATH,
    max_file_bytes: int = VAULT_MAX_FILE_BYTES,
    hwrng_timeout_sec: float = 1.0,
    max_epoch_bytes: Optional[int] = None,
) -> Dict[str, Any]:
    """Seal newly completed ``ring_manifest`` segments into the signed hash-chained ledger.

    ZERO-MOCK: if ``/dev/hwrng`` is unavailable when anchoring a key or sealing a
    segment, returns ``STANDBY_NO_HWRNG`` and writes zero synthetic entries.
    """
    out_path = Path(out_dir)
    ledger_path = out_path / DEFAULT_LEDGER_PATH.name
    key_path = out_path / DEFAULT_KEY_PATH.name

    manifest_rows = read_ring_manifest_rows(rfdb_path=rfdb_path)
    existing_rows, last_seq, prev_chain_hash = _load_existing_ledger(ledger_path)
    existing_segment_rows = [
        r for r in existing_rows if r.get("row_type") != CHECKPOINT_ROW_TYPE
    ]
    existing_sealed_count = len(existing_segment_rows)
    already_sealed = {
        str(r["file_name"]) for r in existing_segment_rows if "file_name" in r
    }

    try:
        key_bytes, key_meta = anchor_or_load_signing_key(
            key_path=key_path,
            hwrng_path=hwrng_path,
            timeout_sec=hwrng_timeout_sec,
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

    key_id = str(key_meta["key_id"])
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

        manifest_sha = row.get("manifest_sha")
        if isinstance(manifest_sha, str) and manifest_sha:
            if (
                manifest_sha != hashed["sha256"]
                and manifest_sha != hashed["sha256"][:32]
            ):
                skipped.append({"file_name": fname, "reason": "manifest_sha_mismatch"})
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
        full_entry = dict(entry_core)
        full_entry["chain_hash"] = chain_hash
        full_entry["signature"] = signature

        if max_epoch_bytes is not None and max_epoch_bytes > 0 and ledger_path.is_file():
            try:
                cur_size = ledger_path.stat().st_size
            except OSError:
                cur_size = 0
            probe_len = len(
                (json.dumps(full_entry, sort_keys=True, separators=(",", ":")) + "\n").encode(
                    "utf-8"
                )
            )
            if cur_size > 0 and (cur_size + probe_len) > max_epoch_bytes:
                try:
                    ckpt_nonce = read_hwrng_bytes(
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

                archive_path = _next_epoch_archive_path(ledger_path)
                os.replace(str(ledger_path), str(archive_path))
                _fsync_dir(ledger_path.parent)

                ckpt_seq = last_seq + 1
                ckpt_core: Dict[str, Any] = {
                    "row_type": CHECKPOINT_ROW_TYPE,
                    "seq": ckpt_seq,
                    "prev_epoch_file": archive_path.name,
                    "prev_epoch_seq": last_seq,
                    "prev_chain_hash": prev_chain_hash,
                    "ts": utc_iso(),
                    "hwrng_nonce": ckpt_nonce.hex(),
                    "key_id": key_id,
                    "algorithm": KEY_ALGORITHM,
                }
                ckpt_chain_hash = compute_chain_hash(ckpt_core)
                ckpt_signature = compute_entry_signature(
                    key_bytes, ckpt_core, ckpt_chain_hash
                )
                ckpt_entry = dict(ckpt_core)
                ckpt_entry["chain_hash"] = ckpt_chain_hash
                ckpt_entry["signature"] = ckpt_signature
                append_jsonl_durable(ledger_path, ckpt_entry)

                last_seq = ckpt_seq
                prev_chain_hash = ckpt_chain_hash

                # Recompute segment row linked to the new checkpoint
                seq = last_seq + 1
                entry_core = {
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
                full_entry = dict(entry_core)
                full_entry["chain_hash"] = chain_hash
                full_entry["signature"] = signature

        append_jsonl_durable(ledger_path, full_entry)
        already_sealed.add(fname)
        last_seq = seq
        prev_chain_hash = chain_hash
        sealed_new += 1

    return {
        "ts": utc_iso(),
        "state": STATE_LIVE_VAULT_SEALED,
        "reason": f"sealed {sealed_new} new segment(s) ({existing_sealed_count + sealed_new} total)",
        "sealed_new": sealed_new,
        "total_sealed": existing_sealed_count + sealed_new,
        "skipped": skipped,
        "key_id": key_id,
        "head_chain_hash": prev_chain_hash,
        "ledger_path": str(ledger_path),
        "key_path": str(key_path),
        "synthetic_records": 0,
    }
