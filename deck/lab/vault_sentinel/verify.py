#!/usr/bin/env python3
"""Standalone offline verifier for the signed RF archaeology vault ledger.

Checks both:
1. Hash-chain continuity & HMAC-SHA256 signatures across every row of
   ``vault_ledger.db`` (or legacy ``vault_ledger.jsonl``) using the offline
   ``/dev/hwrng``-seeded key.
2. Live ring segment files (strict path confinement, no symlinks, size match,
   and streaming SHA-256 digest match).

Zero outbound network calls; Python 3 standard library only.
"""

from __future__ import annotations

import argparse
import errno
import hashlib
import hmac
import json
import os
import sqlite3
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union

if __package__ in (None, ""):
    sys.path.insert(
        0,
        str(Path(__file__).resolve().parent.parent.parent.parent),
    )

from deck.lab.vault_sentinel import (
    DEFAULT_KEY_PATH,
    DEFAULT_LEDGER_PATH,
    DEFAULT_OUT_DIR,
    DEFAULT_RING_DIR,
    DEFAULT_TAMPER_REPORT_PATH,
    DEFAULT_USB_EVICTION_KEY_PATH,
    DEFAULT_USB_RING_DIR,
    DEFAULT_USB_STATE_PATH,
    HWRNG_KEY_BYTES,
    LEDGER_GENESIS_HASH,
    LEGACY_LEDGER_JSONL_NAME,
    VAULT_HASH_CHUNK_SIZE,
    VAULT_MAX_FILE_BYTES,
)
from deck.lab.vault_sentinel.io_utils import (
    copy_regular_file_bounded,
    open_regular_readonly,
    utc_iso,
    write_json_atomic,
)
from deck.lab.vault_sentinel.vault_ledger import (
    CHECKPOINT_CORE_FIELDS,
    CHECKPOINT_ROW_TYPE,
    KEY_ALGORITHM,
    LedgerCorruptionError,
    SQLITE_LEDGER_COLUMNS,
    SQLITE_LEDGER_TABLE,
    _is_usb_ring_dir,
    _is_valid_vault_name,
    _safe_compare_ascii_digest,
    compute_chain_hash,
    compute_entry_signature,
    compute_key_id,
    discover_ledger_epochs,
    discover_ledger_epochs_strict,
    hash_confined_ring_file,
    open_sqlite_ledger_readonly,
    validate_sqlite_ledger_paths,
    validate_sqlite_ledger_schema,
)

CORE_FIELDS = (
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


def _load_key(key_path: Path) -> tuple[Optional[bytes], Optional[str], Optional[str]]:
    if key_path.is_symlink():
        return None, None, f"symlink_rejected: refusing symlink signing key at {key_path}"
    try:
        fh = open_regular_readonly(key_path)
    except FileNotFoundError:
        return None, None, f"missing signing key at {key_path}"
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, None, f"symlink_rejected: refusing symlink signing key at {key_path}"
        return None, None, f"invalid signing key file at {key_path}: {exc}"
    try:
        with fh:
            meta = json.load(fh)
    except (OSError, ValueError):
        return None, None, f"malformed signing key JSON at {key_path}"
    if not isinstance(meta, dict) or not meta:
        return None, None, f"malformed signing key JSON at {key_path}"
    if meta.get("algorithm") != KEY_ALGORITHM:
        return None, None, f"unsupported key algorithm: {meta.get('algorithm')}"
    key_hex = meta.get("key_hex")
    if not isinstance(key_hex, str) or len(key_hex) != HWRNG_KEY_BYTES * 2:
        return None, None, "invalid key_hex length"
    try:
        key_bytes = bytes.fromhex(key_hex)
    except ValueError:
        return None, None, "non-hex key_hex"
    expected_id = compute_key_id(key_bytes)
    if meta.get("key_id") != expected_id:
        return None, None, "key_id fingerprint mismatch"
    return key_bytes, expected_id, None


EVICTION_SIG_VERSION = 1
_EVICTION_KEY_DOMAIN = b"ghost-deck:usb-eviction-key:v1"
_EVICTION_MSG_DOMAIN = "ghost-deck:usb-eviction-state"
_MAX_EVICTION_KEY_BYTES = 4096


def _compute_usb_eviction_signature(
    secret: str,
    evicted: Sequence[str],
    version: int = EVICTION_SIG_VERSION,
) -> str:
    """Compute domain-separated HMAC-SHA256 over canonical USB eviction list."""
    subkey = hmac.new(
        secret.encode("utf-8"), _EVICTION_KEY_DOMAIN, hashlib.sha256
    ).digest()
    canonical = json.dumps(
        {
            "domain": _EVICTION_MSG_DOMAIN,
            "evicted": list(evicted),
            "version": int(version),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hmac.new(subkey, canonical, hashlib.sha256).hexdigest()


def _load_trusted_eviction_key(
    key_path: Optional[Union[str, Path]],
) -> tuple[Optional[str], Optional[str]]:
    """Load root-only (0600/0400) USB eviction HMAC key with O_NOFOLLOW and ownership checks."""
    if not key_path:
        return None, "missing eviction key path"
    target = Path(key_path)
    if target.is_symlink():
        return None, f"refusing symlink eviction key at {target}"
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    try:
        fd = os.open(str(target), flags)
    except FileNotFoundError:
        return None, f"missing eviction key at {target}"
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, f"refusing symlink eviction key at {target}"
        return None, f"unreadable eviction key at {target}: {exc}"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, f"refusing non-regular eviction key at {target}"
        expected_uid = 0 if os.geteuid() == 0 else os.geteuid()
        if st.st_uid != expected_uid:
            return (
                None,
                f"untrusted eviction key owner at {target}: expected uid {expected_uid}, got {st.st_uid}",
            )
        mode = stat.S_IMODE(st.st_mode)
        if mode not in (0o600, 0o400):
            return (
                None,
                f"untrusted eviction key permissions at {target}: mode {oct(mode)} (require 0o600 or 0o400)",
            )
        if st.st_size > _MAX_EVICTION_KEY_BYTES:
            return None, f"oversized eviction key at {target}"
        chunks: List[bytes] = []
        total = 0
        limit = _MAX_EVICTION_KEY_BYTES + 1
        while total < limit:
            chunk = os.read(fd, min(4096, limit - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > _MAX_EVICTION_KEY_BYTES:
            return None, f"oversized eviction key stream at {target}"
        try:
            secret = b"".join(chunks).decode("utf-8").strip()
        except UnicodeDecodeError:
            return None, f"non-UTF-8 eviction key at {target}"
        if not secret:
            return None, f"empty eviction key at {target}"
        return secret, None
    finally:
        os.close(fd)


def _load_evicted_usb_files(
    usb_state_path: Optional[Union[str, Path]],
    usb_eviction_key_path: Optional[Union[str, Path]] = DEFAULT_USB_EVICTION_KEY_PATH,
) -> tuple[frozenset[str], Optional[Dict[str, Any]]]:
    """Read and HMAC-verify evicted USB ring bare filenames from ``usb_pull_state.json`` (fail-closed)."""
    if not usb_state_path:
        return frozenset(), None
    target = Path(usb_state_path)
    if target.is_symlink():
        return frozenset(), {
            "file": target.name,
            "line": 0,
            "err": "eviction_sig_invalid",
            "detail": f"refusing symlink usb_pull_state at {target}",
        }
    try:
        fh = open_regular_readonly(target)
    except FileNotFoundError:
        return frozenset(), None
    except OSError as exc:
        detail = (
            f"refusing symlink usb_pull_state at {target}"
            if exc.errno == errno.ELOOP
            else f"invalid usb_pull_state file at {target}: {exc}"
        )
        return frozenset(), {
            "file": target.name,
            "line": 0,
            "err": "eviction_sig_invalid",
            "detail": detail,
        }
    try:
        with fh:
            meta = json.load(fh)
    except (OSError, ValueError):
        return frozenset(), {
            "file": target.name,
            "line": 0,
            "err": "eviction_sig_invalid",
            "detail": f"malformed usb_pull_state JSON at {target}",
        }
    if not isinstance(meta, dict):
        return frozenset(), {
            "file": target.name,
            "line": 0,
            "err": "eviction_sig_invalid",
            "detail": f"invalid usb_pull_state JSON object at {target}",
        }
    evicted_raw = meta.get("evicted")
    if evicted_raw is None or (isinstance(evicted_raw, list) and len(evicted_raw) == 0):
        return frozenset(), None
    if not isinstance(evicted_raw, list) or not all(
        isinstance(name, str) for name in evicted_raw
    ):
        return frozenset(), {
            "file": target.name,
            "line": 0,
            "err": "eviction_sig_invalid",
            "detail": "invalid evicted list in usb_pull_state.json",
        }

    secret, key_err = _load_trusted_eviction_key(usb_eviction_key_path)
    if key_err or not secret:
        return frozenset(), {
            "file": target.name,
            "line": 0,
            "err": "eviction_key_untrusted",
            "detail": key_err or "untrusted eviction key",
        }

    sig_ver = meta.get("eviction_sig_version")
    sig_val = meta.get("eviction_sig")
    if isinstance(sig_ver, bool) or sig_ver != EVICTION_SIG_VERSION:
        return frozenset(), {
            "file": target.name,
            "line": 0,
            "err": "eviction_sig_invalid",
            "detail": f"missing or unsupported eviction_sig_version: {sig_ver!r}",
        }
    if not isinstance(sig_val, str) or not sig_val.isascii() or len(sig_val) != 64:
        return frozenset(), {
            "file": target.name,
            "line": 0,
            "err": "eviction_sig_invalid",
            "detail": "missing or malformed eviction_sig",
        }
    expected_sig = _compute_usb_eviction_signature(
        secret, evicted_raw, version=EVICTION_SIG_VERSION
    )
    if not _safe_compare_ascii_digest(expected_sig, sig_val.lower()):
        return frozenset(), {
            "file": target.name,
            "line": 0,
            "err": "eviction_sig_invalid",
            "detail": "eviction HMAC-SHA256 signature mismatch",
        }

    return (
        frozenset(name for name in evicted_raw if _is_valid_vault_name(name)),
        None,
    )


_SQLITE_MAGIC = b"SQLite format 3\x00"


def _is_sqlite_ledger_path(ledger_path: Path) -> bool:
    """Return True if ``ledger_path`` should be verified as a SQLite database."""
    suffix = ledger_path.suffix.lower()
    if suffix == ".jsonl":
        return False
    if suffix in (".db", ".sqlite", ".sqlite3"):
        return True
    try:
        with open_regular_readonly(ledger_path, binary=True) as fh:
            return fh.read(len(_SQLITE_MAGIC)) == _SQLITE_MAGIC
    except OSError:
        return False


def _verify_sqlite_ledger_and_files(
    l_path: Path,
    *,
    key_bytes: bytes,
    key_id: str,
    ring_dirs: Sequence[Union[str, Path]],
    max_file_bytes: int,
    check_files: bool,
    usb_state_path: Optional[Union[str, Path]],
    usb_eviction_key_path: Optional[Union[str, Path]],
) -> Dict[str, Any]:
    """Verify a SQLite WAL ``vault_ledger.db`` strictly in read-only URI mode."""
    errors: List[Dict[str, Any]] = []
    try:
        validate_sqlite_ledger_paths(l_path, allow_missing=False)
    except LedgerCorruptionError as exc:
        errors.append(
            {
                "file": exc.file_name or l_path.name,
                "line": exc.line,
                "err": exc.err,
                "detail": str(exc),
            }
        )
        return {
            "ts": utc_iso(),
            "passed": False,
            "verified_count": 0,
            "live_verified_count": 0,
            "evicted_count": 0,
            "verified_checkpoints": 0,
            "epochs_verified": 0,
            "total_rows": 0,
            "key_id": key_id,
            "head_chain_hash": LEDGER_GENESIS_HASH,
            "errors": errors,
            "synthetic_records": 0,
        }

    conn: Optional[sqlite3.Connection] = None
    try:
        conn = open_sqlite_ledger_readonly(l_path)
        validate_sqlite_ledger_schema(conn, l_path.name, require_triggers=False)
        cols_sql = ", ".join(SQLITE_LEDGER_COLUMNS)
        db_rows = conn.execute(
            f"SELECT {cols_sql} FROM {SQLITE_LEDGER_TABLE} ORDER BY seq ASC"
        ).fetchall()
    except LedgerCorruptionError as exc:
        errors.append(
            {
                "file": exc.file_name or l_path.name,
                "line": exc.line,
                "err": exc.err,
                "detail": str(exc),
            }
        )
        return {
            "ts": utc_iso(),
            "passed": False,
            "verified_count": 0,
            "live_verified_count": 0,
            "evicted_count": 0,
            "verified_checkpoints": 0,
            "epochs_verified": 0,
            "total_rows": 0,
            "key_id": key_id,
            "head_chain_hash": LEDGER_GENESIS_HASH,
            "errors": errors,
            "synthetic_records": 0,
        }
    except sqlite3.Error as exc:
        errors.append(
            {
                "file": l_path.name,
                "line": 0,
                "err": "sqlite_error",
                "detail": str(exc),
            }
        )
        return {
            "ts": utc_iso(),
            "passed": False,
            "verified_count": 0,
            "live_verified_count": 0,
            "evicted_count": 0,
            "verified_checkpoints": 0,
            "epochs_verified": 0,
            "total_rows": 0,
            "key_id": key_id,
            "head_chain_hash": LEDGER_GENESIS_HASH,
            "errors": errors,
            "synthetic_records": 0,
        }
    finally:
        if conn is not None:
            conn.close()

    if check_files:
        evicted_usb_files, eviction_err = _load_evicted_usb_files(
            usb_state_path,
            usb_eviction_key_path=usb_eviction_key_path,
        )
        if eviction_err is not None:
            errors.append(eviction_err)
    else:
        evicted_usb_files = frozenset()

    expected_seq = 1
    expected_prev = LEDGER_GENESIS_HASH
    verified_count = 0
    live_verified_count = 0
    evicted_count = 0
    total_rows = 0
    seen_file_names: Set[str] = set()
    seen_resolved_paths: Set[str] = set()
    seen_file_ids: Set[Tuple[int, int]] = set()

    for line_no, raw_tuple in enumerate(db_rows, start=1):
        total_rows += 1
        row = dict(zip(SQLITE_LEDGER_COLUMNS, raw_tuple))
        row_ok = True

        if isinstance(row["seq"], bool) or row["seq"] != expected_seq:
            errors.append(
                {
                    "file": l_path.name,
                    "line": line_no,
                    "err": "sequence_gap",
                    "detail": f"expected seq={expected_seq}, got {row['seq']}",
                }
            )
            row_ok = False

        if row["prev_chain_hash"] != expected_prev:
            errors.append(
                {
                    "file": l_path.name,
                    "line": line_no,
                    "err": "prev_hash_mismatch",
                    "detail": f"expected prev={expected_prev}, got {row['prev_chain_hash']}",
                }
            )
            row_ok = False

        if row["key_id"] != key_id:
            errors.append(
                {
                    "file": l_path.name,
                    "line": line_no,
                    "err": "key_id_mismatch",
                    "detail": f"expected key_id={key_id}, got {row['key_id']}",
                }
            )
            row_ok = False

        if row["algorithm"] != KEY_ALGORITHM:
            errors.append(
                {
                    "file": l_path.name,
                    "line": line_no,
                    "err": "invalid_algorithm",
                    "detail": (
                        f"expected algorithm={KEY_ALGORITHM}, got {row['algorithm']}"
                    ),
                }
            )
            row_ok = False

        nonce_hex = row["hwrng_nonce"]
        if not isinstance(nonce_hex, str) or len(nonce_hex) < 16:
            errors.append(
                {
                    "file": l_path.name,
                    "line": line_no,
                    "err": "invalid_nonce",
                    "detail": "missing/short hwrng_nonce",
                }
            )
            row_ok = False
        else:
            try:
                bytes.fromhex(nonce_hex)
            except ValueError:
                errors.append(
                    {
                        "file": l_path.name,
                        "line": line_no,
                        "err": "invalid_nonce",
                        "detail": "non-hex hwrng_nonce",
                    }
                )
                row_ok = False

        entry_core = {k: row[k] for k in CORE_FIELDS}
        recomputed_chain = compute_chain_hash(entry_core)
        row_chain_hash = row["chain_hash"]
        if not _safe_compare_ascii_digest(recomputed_chain, row_chain_hash):
            errors.append(
                {
                    "file": l_path.name,
                    "line": line_no,
                    "err": "chain_hash_mismatch",
                    "file_name": row.get("file_name"),
                }
            )
            row_ok = False

        if isinstance(row_chain_hash, str) and row_chain_hash.isascii():
            recomputed_sig = compute_entry_signature(
                key_bytes, entry_core, row_chain_hash
            )
            sig_ok = _safe_compare_ascii_digest(recomputed_sig, row["signature"])
        else:
            sig_ok = False
        if not sig_ok:
            errors.append(
                {
                    "file": l_path.name,
                    "line": line_no,
                    "err": "signature_mismatch",
                    "file_name": row.get("file_name"),
                }
            )
            row_ok = False

        row_evicted = False
        row_fname = row.get("file_name")
        if isinstance(row_fname, str):
            if row_fname in seen_file_names:
                errors.append(
                    {
                        "file": l_path.name,
                        "line": line_no,
                        "err": "duplicate_file_name",
                        "file_name": row_fname,
                    }
                )
                row_ok = False
            else:
                seen_file_names.add(row_fname)

        if check_files:
            hashed = hash_confined_ring_file(
                row["file_name"],
                ring_dirs=ring_dirs,
                max_bytes=max_file_bytes,
            )
            if not hashed["ok"]:
                err_code = hashed.get("err", "error")
                fname = row.get("file_name")
                if (
                    err_code == "missing"
                    and isinstance(fname, str)
                    and fname.startswith("usb__")
                    and fname[5:] in evicted_usb_files
                ):
                    row_evicted = True
                else:
                    errors.append(
                        {
                            "file": l_path.name,
                            "line": line_no,
                            "err": f"file_{err_code}",
                            "file_name": fname,
                        }
                    )
                    row_ok = False
            else:
                resolved_path = hashed.get("resolved_path")
                dup_resolved_path = False
                if isinstance(resolved_path, str):
                    if resolved_path in seen_resolved_paths:
                        errors.append(
                            {
                                "file": l_path.name,
                                "line": line_no,
                                "err": "duplicate_resolved_path",
                                "file_name": row.get("file_name"),
                                "resolved_path": resolved_path,
                            }
                        )
                        row_ok = False
                        dup_resolved_path = True
                    else:
                        seen_resolved_paths.add(resolved_path)
                file_id = hashed.get("file_id")
                if isinstance(file_id, tuple) and len(file_id) == 2:
                    if file_id in seen_file_ids:
                        if not dup_resolved_path:
                            errors.append(
                                {
                                    "file": l_path.name,
                                    "line": line_no,
                                    "err": "duplicate_inode",
                                    "file_name": row.get("file_name"),
                                    "resolved_path": resolved_path,
                                    "file_id": list(file_id),
                                }
                            )
                            row_ok = False
                    else:
                        seen_file_ids.add(file_id)
                row_size = row["size"]
                if (
                    isinstance(row_size, bool)
                    or not isinstance(row_size, int)
                    or int(hashed["size"]) != row_size
                ):
                    errors.append(
                        {
                            "file": l_path.name,
                            "line": line_no,
                            "err": "file_size_mismatch",
                            "file_name": row.get("file_name"),
                            "expected": row_size,
                            "actual": hashed["size"],
                        }
                    )
                    row_ok = False
                if not _safe_compare_ascii_digest(
                    str(hashed["sha256"]), row["sha256"]
                ):
                    errors.append(
                        {
                            "file": l_path.name,
                            "line": line_no,
                            "err": "file_sha_mismatch",
                            "file_name": row.get("file_name"),
                        }
                    )
                    row_ok = False

        expected_seq += 1
        expected_prev = str(row["chain_hash"])
        if row_ok:
            verified_count += 1
            if row_evicted:
                evicted_count += 1
            elif check_files:
                live_verified_count += 1

    if check_files and verified_count > 0 and live_verified_count == 0:
        errors.append(
            {
                "line": 0,
                "err": "no_live_segments",
                "detail": "at least one live verified ring segment is required",
            }
        )

    passed = (
        (verified_count > 0)
        and (not check_files or live_verified_count > 0)
        and (len(errors) == 0)
        and (verified_count == total_rows)
    )
    return {
        "ts": utc_iso(),
        "passed": passed,
        "verified_count": verified_count,
        "live_verified_count": live_verified_count,
        "evicted_count": evicted_count,
        "verified_checkpoints": 0,
        "epochs_verified": 1,
        "total_rows": total_rows,
        "key_id": key_id,
        "head_chain_hash": expected_prev,
        "errors": errors,
        "synthetic_records": 0,
    }


def verify_ledger_and_files(
    ledger_path: Union[str, Path] = DEFAULT_LEDGER_PATH,
    key_path: Union[str, Path] = DEFAULT_KEY_PATH,
    ring_dirs: Sequence[Union[str, Path]] = (DEFAULT_RING_DIR, DEFAULT_USB_RING_DIR),
    max_file_bytes: int = VAULT_MAX_FILE_BYTES,
    check_files: bool = True,
    usb_state_path: Optional[Union[str, Path]] = DEFAULT_USB_STATE_PATH,
    usb_eviction_key_path: Optional[Union[str, Path]] = DEFAULT_USB_EVICTION_KEY_PATH,
) -> Dict[str, Any]:
    """Verify hash-chain continuity, HMAC-SHA256 signatures, and ring file digests."""
    l_path = Path(ledger_path)
    k_path = Path(key_path)
    errors: List[Dict[str, Any]] = []

    key_bytes, key_id, key_err = _load_key(k_path)
    if key_err or key_bytes is None or key_id is None:
        err_code = (
            "symlink_rejected"
            if (key_err and key_err.startswith("symlink_rejected:"))
            else "key_error"
        )
        errors.append(
            {
                "file": k_path.name,
                "line": 0,
                "err": err_code,
                "detail": key_err or "invalid key",
            }
        )
        return {
            "ts": utc_iso(),
            "passed": False,
            "verified_count": 0,
            "live_verified_count": 0,
            "evicted_count": 0,
            "total_rows": 0,
            "key_id": key_id,
            "head_chain_hash": LEDGER_GENESIS_HASH,
            "errors": errors,
            "synthetic_records": 0,
        }

    if l_path.is_symlink():
        errors.append(
            {
                "file": l_path.name,
                "line": 0,
                "err": "symlink_rejected",
                "detail": f"refusing symlink ledger at {l_path}",
            }
        )
        return {
            "ts": utc_iso(),
            "passed": False,
            "verified_count": 0,
            "live_verified_count": 0,
            "evicted_count": 0,
            "total_rows": 0,
            "key_id": key_id,
            "head_chain_hash": LEDGER_GENESIS_HASH,
            "errors": errors,
            "synthetic_records": 0,
        }

    if not l_path.exists():
        errors.append({"line": 0, "err": "ledger_missing", "detail": str(l_path)})
        return {
            "ts": utc_iso(),
            "passed": False,
            "verified_count": 0,
            "live_verified_count": 0,
            "evicted_count": 0,
            "total_rows": 0,
            "key_id": key_id,
            "head_chain_hash": LEDGER_GENESIS_HASH,
            "errors": errors,
            "synthetic_records": 0,
        }

    if _is_sqlite_ledger_path(l_path):
        return _verify_sqlite_ledger_and_files(
            l_path,
            key_bytes=key_bytes,
            key_id=key_id,
            ring_dirs=ring_dirs,
            max_file_bytes=max_file_bytes,
            check_files=check_files,
            usb_state_path=usb_state_path,
            usb_eviction_key_path=usb_eviction_key_path,
        )

    epoch_paths, symlink_paths = discover_ledger_epochs_strict(l_path)
    if symlink_paths:
        for sym in symlink_paths:
            errors.append(
                {
                    "file": sym.name,
                    "line": 0,
                    "err": "symlink_rejected",
                    "detail": f"refusing symlink ledger epoch at {sym}",
                }
            )
        return {
            "ts": utc_iso(),
            "passed": False,
            "verified_count": 0,
            "live_verified_count": 0,
            "evicted_count": 0,
            "total_rows": 0,
            "key_id": key_id,
            "head_chain_hash": LEDGER_GENESIS_HASH,
            "errors": errors,
            "synthetic_records": 0,
        }

    if not epoch_paths or epoch_paths[-1] != l_path:
        errors.append({"line": 0, "err": "ledger_missing", "detail": str(l_path)})
        return {
            "ts": utc_iso(),
            "passed": False,
            "verified_count": 0,
            "live_verified_count": 0,
            "evicted_count": 0,
            "total_rows": 0,
            "key_id": key_id,
            "head_chain_hash": LEDGER_GENESIS_HASH,
            "errors": errors,
            "synthetic_records": 0,
        }

    if check_files:
        evicted_usb_files, eviction_err = _load_evicted_usb_files(
            usb_state_path,
            usb_eviction_key_path=usb_eviction_key_path,
        )
        if eviction_err is not None:
            errors.append(eviction_err)
    else:
        evicted_usb_files = frozenset()
    expected_seq = 1
    expected_prev = LEDGER_GENESIS_HASH
    verified_count = 0
    live_verified_count = 0
    evicted_count = 0
    verified_checkpoints = 0
    total_rows = 0
    prev_epoch_path: Optional[Path] = None
    prev_epoch_last_seq = 0
    seen_file_names: Set[str] = set()
    seen_resolved_paths: Set[str] = set()
    seen_file_ids: Set[Tuple[int, int]] = set()

    for epoch_idx, epoch_path in enumerate(epoch_paths):
        epoch_row_idx = 0
        try:
            fh = open_regular_readonly(epoch_path)
        except OSError as exc:
            err_code = "symlink_rejected" if exc.errno == errno.ELOOP else "invalid_ledger_file"
            errors.append(
                {
                    "file": epoch_path.name,
                    "line": 0,
                    "err": err_code,
                    "detail": f"{exc}",
                }
            )
            return {
                "ts": utc_iso(),
                "passed": False,
                "verified_count": verified_count,
                "live_verified_count": live_verified_count,
                "evicted_count": evicted_count,
                "verified_checkpoints": verified_checkpoints,
                "epochs_verified": epoch_idx,
                "total_rows": total_rows,
                "key_id": key_id,
                "head_chain_hash": expected_prev,
                "errors": errors,
                "synthetic_records": 0,
            }
        with fh:
            for line_no, raw in enumerate(fh, start=1):
                text = raw.strip()
                if not text:
                    continue
                total_rows += 1
                epoch_row_idx += 1
                try:
                    row = json.loads(text)
                except ValueError as exc:
                    errors.append(
                        {
                            "file": epoch_path.name,
                            "line": line_no,
                            "err": "malformed_row",
                            "detail": str(exc),
                        }
                    )
                    continue
                if not isinstance(row, dict):
                    errors.append(
                        {
                            "file": epoch_path.name,
                            "line": line_no,
                            "err": "malformed_row",
                            "detail": "not an object",
                        }
                    )
                    continue

                is_checkpoint = row.get("row_type") == CHECKPOINT_ROW_TYPE
                core_fields = CHECKPOINT_CORE_FIELDS if is_checkpoint else CORE_FIELDS
                allowed_keys = set(core_fields) | {"chain_hash", "signature"}

                missing = [
                    f for f in core_fields + ("chain_hash", "signature") if f not in row
                ]
                if missing:
                    errors.append(
                        {
                            "file": epoch_path.name,
                            "line": line_no,
                            "err": "missing_fields",
                            "detail": ",".join(missing),
                        }
                    )
                    continue

                row_ok = True
                unexpected = sorted(set(row.keys()) - allowed_keys)
                if unexpected:
                    errors.append(
                        {
                            "file": epoch_path.name,
                            "line": line_no,
                            "err": "unexpected_keys",
                            "detail": ",".join(unexpected),
                        }
                    )
                    row_ok = False

                if epoch_idx > 0 and epoch_row_idx == 1 and not is_checkpoint:
                    errors.append(
                        {
                            "file": epoch_path.name,
                            "line": line_no,
                            "err": "missing_checkpoint",
                            "detail": (
                                f"epoch {epoch_path.name} must start with a signed checkpoint row"
                            ),
                        }
                    )
                    row_ok = False

                if is_checkpoint:
                    if epoch_idx == 0 or epoch_row_idx != 1:
                        errors.append(
                            {
                                "file": epoch_path.name,
                                "line": line_no,
                                "err": "unexpected_checkpoint",
                                "detail": (
                                    "checkpoint row is only allowed as first row of a rolled-over epoch"
                                ),
                            }
                        )
                        row_ok = False
                    else:
                        if prev_epoch_path is None or row["prev_epoch_file"] != prev_epoch_path.name:
                            errors.append(
                                {
                                    "file": epoch_path.name,
                                    "line": line_no,
                                    "err": "checkpoint_prev_epoch_mismatch",
                                    "detail": (
                                        f"expected prev_epoch_file={prev_epoch_path.name if prev_epoch_path else None}, "
                                        f"got {row['prev_epoch_file']}"
                                    ),
                                }
                            )
                            row_ok = False
                        if (
                            isinstance(row["prev_epoch_seq"], bool)
                            or row["prev_epoch_seq"] != prev_epoch_last_seq
                        ):
                            errors.append(
                                {
                                    "file": epoch_path.name,
                                    "line": line_no,
                                    "err": "checkpoint_prev_seq_mismatch",
                                    "detail": (
                                        f"expected prev_epoch_seq={prev_epoch_last_seq}, "
                                        f"got {row['prev_epoch_seq']}"
                                    ),
                                }
                            )
                            row_ok = False

                if isinstance(row["seq"], bool) or row["seq"] != expected_seq:
                    errors.append(
                        {
                            "file": epoch_path.name,
                            "line": line_no,
                            "err": "sequence_gap",
                            "detail": f"expected seq={expected_seq}, got {row['seq']}",
                        }
                    )
                    row_ok = False

                if row["prev_chain_hash"] != expected_prev:
                    errors.append(
                        {
                            "file": epoch_path.name,
                            "line": line_no,
                            "err": "prev_hash_mismatch",
                            "detail": f"expected prev={expected_prev}, got {row['prev_chain_hash']}",
                        }
                    )
                    row_ok = False

                if row["key_id"] != key_id:
                    errors.append(
                        {
                            "file": epoch_path.name,
                            "line": line_no,
                            "err": "key_id_mismatch",
                            "detail": f"expected key_id={key_id}, got {row['key_id']}",
                        }
                    )
                    row_ok = False

                if row["algorithm"] != KEY_ALGORITHM:
                    errors.append(
                        {
                            "file": epoch_path.name,
                            "line": line_no,
                            "err": "invalid_algorithm",
                            "detail": (
                                f"expected algorithm={KEY_ALGORITHM}, got {row['algorithm']}"
                            ),
                        }
                    )
                    row_ok = False

                nonce_hex = row["hwrng_nonce"]
                if not isinstance(nonce_hex, str) or len(nonce_hex) < 16:
                    errors.append(
                        {
                            "file": epoch_path.name,
                            "line": line_no,
                            "err": "invalid_nonce",
                            "detail": "missing/short hwrng_nonce",
                        }
                    )
                    row_ok = False
                else:
                    try:
                        bytes.fromhex(nonce_hex)
                    except ValueError:
                        errors.append(
                            {
                                "file": epoch_path.name,
                                "line": line_no,
                                "err": "invalid_nonce",
                                "detail": "non-hex hwrng_nonce",
                            }
                        )
                        row_ok = False

                entry_core = {k: row[k] for k in core_fields}
                recomputed_chain = compute_chain_hash(entry_core)
                row_chain_hash = row["chain_hash"]
                if not _safe_compare_ascii_digest(recomputed_chain, row_chain_hash):
                    errors.append(
                        {
                            "file": epoch_path.name,
                            "line": line_no,
                            "err": "chain_hash_mismatch",
                            "file_name": row.get("file_name"),
                        }
                    )
                    row_ok = False

                if isinstance(row_chain_hash, str) and row_chain_hash.isascii():
                    recomputed_sig = compute_entry_signature(
                        key_bytes, entry_core, row_chain_hash
                    )
                    sig_ok = _safe_compare_ascii_digest(recomputed_sig, row["signature"])
                else:
                    sig_ok = False
                if not sig_ok:
                    errors.append(
                        {
                            "file": epoch_path.name,
                            "line": line_no,
                            "err": "signature_mismatch",
                            "file_name": row.get("file_name"),
                        }
                    )
                    row_ok = False

                row_evicted = False
                if not is_checkpoint:
                    row_fname = row.get("file_name")
                    if isinstance(row_fname, str):
                        if row_fname in seen_file_names:
                            errors.append(
                                {
                                    "file": epoch_path.name,
                                    "line": line_no,
                                    "err": "duplicate_file_name",
                                    "file_name": row_fname,
                                }
                            )
                            row_ok = False
                        else:
                            seen_file_names.add(row_fname)

                if check_files and not is_checkpoint:
                    hashed = hash_confined_ring_file(
                        row["file_name"],
                        ring_dirs=ring_dirs,
                        max_bytes=max_file_bytes,
                    )
                    if not hashed["ok"]:
                        err_code = hashed.get("err", "error")
                        fname = row.get("file_name")
                        if (
                            err_code == "missing"
                            and isinstance(fname, str)
                            and fname.startswith("usb__")
                            and fname[5:] in evicted_usb_files
                        ):
                            row_evicted = True
                        else:
                            errors.append(
                                {
                                    "file": epoch_path.name,
                                    "line": line_no,
                                    "err": f"file_{err_code}",
                                    "file_name": fname,
                                }
                            )
                            row_ok = False
                    else:
                        resolved_path = hashed.get("resolved_path")
                        dup_resolved_path = False
                        if isinstance(resolved_path, str):
                            if resolved_path in seen_resolved_paths:
                                errors.append(
                                    {
                                        "file": epoch_path.name,
                                        "line": line_no,
                                        "err": "duplicate_resolved_path",
                                        "file_name": row.get("file_name"),
                                        "resolved_path": resolved_path,
                                    }
                                )
                                row_ok = False
                                dup_resolved_path = True
                            else:
                                seen_resolved_paths.add(resolved_path)
                        file_id = hashed.get("file_id")
                        if isinstance(file_id, tuple) and len(file_id) == 2:
                            if file_id in seen_file_ids:
                                if not dup_resolved_path:
                                    errors.append(
                                        {
                                            "file": epoch_path.name,
                                            "line": line_no,
                                            "err": "duplicate_inode",
                                            "file_name": row.get("file_name"),
                                            "resolved_path": resolved_path,
                                            "file_id": list(file_id),
                                        }
                                    )
                                    row_ok = False
                            else:
                                seen_file_ids.add(file_id)
                        row_size = row["size"]
                        if (
                            isinstance(row_size, bool)
                            or not isinstance(row_size, int)
                            or int(hashed["size"]) != row_size
                        ):
                            errors.append(
                                {
                                    "file": epoch_path.name,
                                    "line": line_no,
                                    "err": "file_size_mismatch",
                                    "file_name": row.get("file_name"),
                                    "expected": row_size,
                                    "actual": hashed["size"],
                                }
                            )
                            row_ok = False
                        if not _safe_compare_ascii_digest(
                            str(hashed["sha256"]), row["sha256"]
                        ):
                            errors.append(
                                {
                                    "file": epoch_path.name,
                                    "line": line_no,
                                    "err": "file_sha_mismatch",
                                    "file_name": row.get("file_name"),
                                }
                            )
                            row_ok = False

                expected_seq += 1
                expected_prev = str(row["chain_hash"])
                if row_ok:
                    if is_checkpoint:
                        verified_checkpoints += 1
                    else:
                        verified_count += 1
                        if row_evicted:
                            evicted_count += 1
                        elif check_files:
                            live_verified_count += 1

        if epoch_row_idx == 0:
            errors.append(
                {
                    "file": epoch_path.name,
                    "line": 0,
                    "err": "empty_epoch",
                    "detail": f"epoch {epoch_path.name} contains no rows",
                }
            )
        prev_epoch_path = epoch_path
        prev_epoch_last_seq = expected_seq - 1

    if check_files and verified_count > 0 and live_verified_count == 0:
        errors.append(
            {
                "line": 0,
                "err": "no_live_segments",
                "detail": "at least one live verified ring segment is required",
            }
        )

    passed = (
        (verified_count > 0)
        and (not check_files or live_verified_count > 0)
        and (len(errors) == 0)
        and ((verified_count + verified_checkpoints) == total_rows)
    )
    return {
        "ts": utc_iso(),
        "passed": passed,
        "verified_count": verified_count,
        "live_verified_count": live_verified_count,
        "evicted_count": evicted_count,
        "verified_checkpoints": verified_checkpoints,
        "epochs_verified": len(epoch_paths),
        "total_rows": total_rows,
        "key_id": key_id,
        "head_chain_hash": expected_prev,
        "errors": errors,
        "synthetic_records": 0,
    }


def run_tamper_detection_check(
    ledger_path: Union[str, Path] = DEFAULT_LEDGER_PATH,
    key_path: Union[str, Path] = DEFAULT_KEY_PATH,
    ring_dirs: Sequence[Union[str, Path]] = (DEFAULT_RING_DIR, DEFAULT_USB_RING_DIR),
    out_dir: Optional[Union[str, Path]] = None,
    usb_state_path: Optional[Union[str, Path]] = DEFAULT_USB_STATE_PATH,
    usb_eviction_key_path: Optional[Union[str, Path]] = DEFAULT_USB_EVICTION_KEY_PATH,
) -> Dict[str, Any]:
    """Non-destructively verify 1-byte file, ledger, and forged-eviction tamper detection."""
    baseline = verify_ledger_and_files(
        ledger_path=ledger_path,
        key_path=key_path,
        ring_dirs=ring_dirs,
        check_files=True,
        usb_state_path=usb_state_path,
        usb_eviction_key_path=usb_eviction_key_path,
    )
    if not baseline["passed"]:
        _, baseline_key_err = _load_trusted_eviction_key(usb_eviction_key_path)
        report = {
            "ts": utc_iso(),
            "passed": False,
            "reason": "baseline_verification_failed",
            "baseline": baseline,
            "file_tamper_detected": False,
            "ledger_tamper_detected": False,
            "eviction_tamper_detected": False,
            "eviction_key_trusted": baseline_key_err is None,
            "eviction_key_error": baseline_key_err,
        }
        if out_dir is not None:
            write_json_atomic(Path(out_dir) / DEFAULT_TAMPER_REPORT_PATH.name, report)
        return report

    with tempfile.TemporaryDirectory(prefix="vault_tamper_check_") as tmp:
        tmp_path = Path(tmp)
        src_ledger = Path(ledger_path)
        tmp_ledger = tmp_path / src_ledger.name
        tmp_key = tmp_path / "vault_key.json"
        is_sqlite = _is_sqlite_ledger_path(src_ledger)
        copy_regular_file_bounded(
            key_path,
            tmp_key,
            max_bytes=VAULT_MAX_FILE_BYTES,
            chunk_size=VAULT_HASH_CHUNK_SIZE,
        )

        rows: List[Dict[str, Any]] = []
        if is_sqlite:
            # Copy live SQLite WAL database into an isolated temp DB via read-only
            # backup API so live DB and WAL sidecars in out/ are never mutated.
            src_conn = open_sqlite_ledger_readonly(src_ledger)
            try:
                dst_conn = sqlite3.connect(str(tmp_ledger), timeout=5)
                try:
                    src_conn.backup(dst_conn)
                finally:
                    dst_conn.close()
            finally:
                src_conn.close()

            ro_tmp = open_sqlite_ledger_readonly(tmp_ledger)
            try:
                cols_sql = ", ".join(SQLITE_LEDGER_COLUMNS)
                for tup in ro_tmp.execute(
                    f"SELECT {cols_sql} FROM {SQLITE_LEDGER_TABLE} ORDER BY seq ASC"
                ).fetchall():
                    rows.append(dict(zip(SQLITE_LEDGER_COLUMNS, tup)))
            finally:
                ro_tmp.close()
        else:
            epoch_paths = discover_ledger_epochs(src_ledger)
            for epoch_src in epoch_paths:
                copy_regular_file_bounded(
                    epoch_src,
                    tmp_path / epoch_src.name,
                    max_bytes=VAULT_MAX_FILE_BYTES,
                    chunk_size=VAULT_HASH_CHUNK_SIZE,
                )
            for epoch_src in epoch_paths:
                copied_epoch = tmp_path / epoch_src.name
                for line in copied_epoch.read_text(encoding="utf-8").splitlines():
                    if line.strip():
                        rows.append(json.loads(line))

        # Copy only a single live non-evicted ring segment into an isolated overlay dir
        first_file_dst: Optional[Path] = None
        overlay_dir: Optional[Path] = None
        for row in rows:
            if row.get("row_type") == CHECKPOINT_ROW_TYPE:
                continue
            fname = row["file_name"]
            if not _is_valid_vault_name(fname):
                continue
            if fname.startswith("usb__"):
                target_name = fname[5:]
                if not _is_valid_vault_name(target_name):
                    continue
                for d in ring_dirs:
                    if not d or not _is_usb_ring_dir(d):
                        continue
                    src = Path(d) / target_name
                    candidate_overlay = tmp_path / "usb_ring"
                    candidate_overlay.mkdir(exist_ok=True)
                    candidate_dst = candidate_overlay / target_name
                    try:
                        copied_bytes = copy_regular_file_bounded(
                            src,
                            candidate_dst,
                            max_bytes=VAULT_MAX_FILE_BYTES,
                            chunk_size=VAULT_HASH_CHUNK_SIZE,
                        )
                    except (OSError, ValueError):
                        continue
                    if copied_bytes <= 0:
                        try:
                            candidate_dst.unlink()
                        except OSError:
                            pass
                        continue
                    overlay_dir = candidate_overlay
                    first_file_dst = candidate_dst
                    break
            else:
                for d in ring_dirs:
                    if not d:
                        continue
                    src = Path(d) / fname
                    candidate_overlay = (
                        tmp_path / "usb_ring"
                        if _is_usb_ring_dir(d)
                        else tmp_path / "ring"
                    )
                    candidate_overlay.mkdir(exist_ok=True)
                    candidate_dst = candidate_overlay / fname
                    try:
                        copied_bytes = copy_regular_file_bounded(
                            src,
                            candidate_dst,
                            max_bytes=VAULT_MAX_FILE_BYTES,
                            chunk_size=VAULT_HASH_CHUNK_SIZE,
                        )
                    except (OSError, ValueError):
                        continue
                    if copied_bytes <= 0:
                        try:
                            candidate_dst.unlink()
                        except OSError:
                            pass
                        continue
                    overlay_dir = candidate_overlay
                    first_file_dst = candidate_dst
                    break
            if first_file_dst is not None:
                break

        # Test 1: 1-byte tamper on single copied ring file overlaid ahead of live ring_dirs
        file_tamper_detected = False
        file_tamper_errors: List[Dict[str, Any]] = []
        if first_file_dst is not None and overlay_dir is not None:
            with open(first_file_dst, "r+b") as fh:
                b0 = fh.read(1)
                if not b0:
                    raise ValueError(f"copied ring segment is empty: {first_file_dst}")
                fh.seek(0)
                fh.write(bytes([b0[0] ^ 0x01]))
            try:
                res = verify_ledger_and_files(
                    ledger_path=tmp_ledger,
                    key_path=tmp_key,
                    ring_dirs=(overlay_dir, *ring_dirs),
                    check_files=True,
                    usb_state_path=usb_state_path,
                    usb_eviction_key_path=usb_eviction_key_path,
                )
                file_tamper_detected = not res["passed"]
                file_tamper_errors = res["errors"]
            finally:
                try:
                    first_file_dst.unlink()
                except OSError:
                    pass

        # Test 2: Forged USB eviction check on a temporary copy of usb_pull_state.json
        forged_state: Dict[str, Any] = {"status": "ok", "evicted": []}
        if usb_state_path:
            try:
                with open_regular_readonly(usb_state_path) as state_fh:
                    loaded_state = json.load(state_fh)
                if isinstance(loaded_state, dict):
                    forged_state = dict(loaded_state)
            except (OSError, ValueError):
                pass
        forged_evicted = [
            x for x in (forged_state.get("evicted") or []) if isinstance(x, str)
        ] if isinstance(forged_state.get("evicted"), list) else []
        forged_target = "forged_eviction_probe.dlf"
        for row in rows:
            if row.get("row_type") == CHECKPOINT_ROW_TYPE:
                continue
            fname = row.get("file_name")
            if isinstance(fname, str) and fname.startswith("usb__"):
                bare = fname[5:]
                if _is_valid_vault_name(bare) and bare not in forged_evicted:
                    forged_target = bare
                    break
        forged_evicted.append(forged_target)
        forged_state["evicted"] = forged_evicted
        forged_state["eviction_sig_version"] = EVICTION_SIG_VERSION
        existing_sig = forged_state.get("eviction_sig")
        if isinstance(existing_sig, str) and len(existing_sig) == 64:
            forged_state["eviction_sig"] = (
                ("0" if existing_sig[0] != "0" else "1") + existing_sig[1:]
            )
        else:
            forged_state["eviction_sig"] = "0" * 64
        tmp_forged_usb_state = tmp_path / "usb_pull_state.json"
        tmp_forged_usb_state.write_text(
            json.dumps(forged_state, sort_keys=True), encoding="utf-8"
        )
        res_evict = verify_ledger_and_files(
            ledger_path=tmp_ledger,
            key_path=tmp_key,
            ring_dirs=ring_dirs,
            check_files=True,
            usb_state_path=tmp_forged_usb_state,
            usb_eviction_key_path=usb_eviction_key_path,
        )
        eviction_tamper_errors = res_evict["errors"]
        eviction_err_codes = {
            e.get("err") for e in eviction_tamper_errors if isinstance(e, dict)
        }
        eviction_key_untrusted_details = [
            str(e.get("detail") or "untrusted eviction key")
            for e in eviction_tamper_errors
            if isinstance(e, dict) and e.get("err") == "eviction_key_untrusted"
        ]
        eviction_key_untrusted = bool(eviction_key_untrusted_details)
        eviction_key_trusted = (not eviction_key_untrusted) and (
            "eviction_sig_invalid" in eviction_err_codes
        )
        eviction_key_error: Optional[str] = (
            eviction_key_untrusted_details[0] if eviction_key_untrusted else None
        )
        eviction_tamper_detected = (
            (not res_evict["passed"])
            and ("eviction_sig_invalid" in eviction_err_codes)
            and (not eviction_key_untrusted)
        )

        # Test 3: 1-byte tamper on ledger copy (no ring files copied to /tmp)
        ledger_raw = bytearray(tmp_ledger.read_bytes())
        if is_sqlite:
            target_idx = -1
            if rows and isinstance(rows[0].get("sha256"), str):
                needle = rows[0]["sha256"].encode("ascii", errors="ignore")
                if needle:
                    target_idx = ledger_raw.find(needle)
            if target_idx != -1:
                ledger_raw[target_idx] = (
                    ord("a") if ledger_raw[target_idx] != ord("a") else ord("b")
                )
            elif ledger_raw:
                ledger_raw[0] ^= 0x01
        else:
            # Flip a byte inside the first row's sha256 value (or near start of line)
            idx = ledger_raw.find(b'"sha256":"')
            if idx != -1:
                target_idx = idx + len(b'"sha256":"')
                ledger_raw[target_idx] = (
                    ord("a") if ledger_raw[target_idx] != ord("a") else ord("b")
                )
            elif ledger_raw:
                ledger_raw[0] ^= 0x01
        tmp_ledger.write_bytes(bytes(ledger_raw))
        res_ledger = verify_ledger_and_files(
            ledger_path=tmp_ledger,
            key_path=tmp_key,
            ring_dirs=ring_dirs,
            check_files=True,
            usb_state_path=usb_state_path,
            usb_eviction_key_path=usb_eviction_key_path,
        )
        ledger_tamper_detected = not res_ledger["passed"]
        ledger_tamper_errors = res_ledger["errors"]

    passed = bool(
        file_tamper_detected and ledger_tamper_detected and eviction_tamper_detected
    )
    if passed:
        reason = "1-byte file, ledger, and forged-eviction tamper all detected"
    elif eviction_key_untrusted and eviction_key_error:
        reason = f"eviction key untrusted: {eviction_key_error}"
    else:
        reason = "tamper detection check failed"
    report = {
        "ts": utc_iso(),
        "passed": passed,
        "reason": reason,
        "verified_segments": baseline["verified_count"],
        "live_verified_segments": baseline["live_verified_count"],
        "evicted_segments": baseline["evicted_count"],
        "file_tamper_detected": file_tamper_detected,
        "file_tamper_errors": file_tamper_errors,
        "ledger_tamper_detected": ledger_tamper_detected,
        "ledger_tamper_errors": ledger_tamper_errors,
        "eviction_tamper_detected": eviction_tamper_detected,
        "eviction_tamper_errors": eviction_tamper_errors,
        "eviction_key_trusted": eviction_key_trusted,
        "eviction_key_error": eviction_key_error,
    }
    if out_dir is not None:
        write_json_atomic(Path(out_dir) / DEFAULT_TAMPER_REPORT_PATH.name, report)
    return report


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Offline verifier for signed RF archaeology vault ledger and ring segments."
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help="Lab output directory containing vault_ledger.db and vault_key.json.",
    )
    parser.add_argument(
        "--ledger",
        type=Path,
        default=None,
        help="Explicit path to vault_ledger.db (or legacy vault_ledger.jsonl; overrides --out-dir).",
    )
    parser.add_argument(
        "--key",
        type=Path,
        default=None,
        help="Explicit path to vault_key.json (overrides --out-dir).",
    )
    parser.add_argument(
        "--ring-dir",
        action="append",
        dest="ring_dirs",
        default=None,
        help="Ring directory to verify files against (may be repeated).",
    )
    parser.add_argument(
        "--usb-state",
        type=Path,
        default=Path(DEFAULT_USB_STATE_PATH),
        help="Path to read-only usb_pull_state.json for USB ring eviction cross-reference.",
    )
    parser.add_argument(
        "--usb-eviction-key",
        type=Path,
        default=Path(DEFAULT_USB_EVICTION_KEY_PATH),
        help="Path to root-only (0600/0400) key file for USB eviction HMAC-SHA256 verification.",
    )
    parser.add_argument(
        "--chain-only",
        action="store_true",
        help="Verify hash-chain and HMAC signatures without checking ring files on disk.",
    )
    parser.add_argument(
        "--tamper-check",
        action="store_true",
        help="Also run non-destructive 1-byte file and ledger tamper self-check on temp copies.",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON report.")
    args = parser.parse_args(argv)

    if args.ledger is not None:
        ledger_path = args.ledger
    else:
        ledger_path = args.out_dir / DEFAULT_LEDGER_PATH.name
        legacy_path = args.out_dir / LEGACY_LEDGER_JSONL_NAME
        if not ledger_path.exists() and not ledger_path.is_symlink() and (
            legacy_path.exists() or legacy_path.is_symlink()
        ):
            ledger_path = legacy_path
    key_path = args.key or (args.out_dir / DEFAULT_KEY_PATH.name)
    ring_dirs = (
        tuple(args.ring_dirs)
        if args.ring_dirs
        else (DEFAULT_RING_DIR, DEFAULT_USB_RING_DIR)
    )

    result = verify_ledger_and_files(
        ledger_path=ledger_path,
        key_path=key_path,
        ring_dirs=ring_dirs,
        check_files=not args.chain_only,
        usb_state_path=args.usb_state,
        usb_eviction_key_path=args.usb_eviction_key,
    )
    if args.tamper_check:
        tamper = run_tamper_detection_check(
            ledger_path=ledger_path,
            key_path=key_path,
            ring_dirs=ring_dirs,
            out_dir=args.out_dir,
            usb_state_path=args.usb_state,
            usb_eviction_key_path=args.usb_eviction_key,
        )
        result["tamper_check"] = tamper
        ok = bool(result["passed"] and tamper["passed"])
    else:
        ok = bool(result["passed"])

    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(
            f"[VAULT-VERIFY] passed={ok} verified={result['verified_count']}/{result['total_rows']} "
            f"live={result['live_verified_count']} evicted={result['evicted_count']} "
            f"key_id={result['key_id']} errors={len(result['errors'])}"
        )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
