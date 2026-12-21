#!/usr/bin/env python3
"""Standalone offline verifier for the signed RF archaeology vault ledger.

Checks both:
1. Hash-chain continuity & HMAC-SHA256 signatures across every row of
   ``vault_ledger.jsonl`` using the offline ``/dev/hwrng``-seeded key.
2. Live ring segment files (strict path confinement, no symlinks, size match,
   and streaming SHA-256 digest match).

Zero outbound network calls; Python 3 standard library only.
"""

from __future__ import annotations

import argparse
import hmac
import json
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Union

if __package__ in (None, ""):
    sys.path.insert(
        0,
        str(Path(__file__).resolve().parent.parent.parent.parent),
    )

from deck.brand import add_banner_args, format_status, print_banner
from deck.lab.vault_sentinel import (
    DEFAULT_KEY_PATH,
    DEFAULT_LEDGER_PATH,
    DEFAULT_OUT_DIR,
    DEFAULT_RING_DIR,
    DEFAULT_TAMPER_REPORT_PATH,
    DEFAULT_USB_RING_DIR,
    HWRNG_KEY_BYTES,
    LEDGER_GENESIS_HASH,
    VAULT_MAX_FILE_BYTES,
)
from deck.lab.vault_sentinel.io_utils import load_json_opt, utc_iso, write_json_atomic
from deck.lab.vault_sentinel.vault_ledger import (
    KEY_ALGORITHM,
    compute_chain_hash,
    compute_entry_signature,
    compute_key_id,
    hash_confined_ring_file,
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
    if not key_path.is_file():
        return None, None, f"missing signing key at {key_path}"
    meta = load_json_opt(key_path)
    if not meta:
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


def verify_ledger_and_files(
    ledger_path: Union[str, Path] = DEFAULT_LEDGER_PATH,
    key_path: Union[str, Path] = DEFAULT_KEY_PATH,
    ring_dirs: Sequence[Union[str, Path]] = (DEFAULT_RING_DIR, DEFAULT_USB_RING_DIR),
    max_file_bytes: int = VAULT_MAX_FILE_BYTES,
    check_files: bool = True,
) -> Dict[str, Any]:
    """Verify hash-chain continuity, HMAC-SHA256 signatures, and ring file digests."""
    l_path = Path(ledger_path)
    k_path = Path(key_path)
    errors: List[Dict[str, Any]] = []

    key_bytes, key_id, key_err = _load_key(k_path)
    if key_err or key_bytes is None or key_id is None:
        errors.append(
            {"line": 0, "err": "key_error", "detail": key_err or "invalid key"}
        )
        return {
            "ts": utc_iso(),
            "passed": False,
            "verified_count": 0,
            "total_rows": 0,
            "key_id": key_id,
            "head_chain_hash": LEDGER_GENESIS_HASH,
            "errors": errors,
            "synthetic_records": 0,
        }

    if not l_path.is_file():
        errors.append({"line": 0, "err": "ledger_missing", "detail": str(l_path)})
        return {
            "ts": utc_iso(),
            "passed": False,
            "verified_count": 0,
            "total_rows": 0,
            "key_id": key_id,
            "head_chain_hash": LEDGER_GENESIS_HASH,
            "errors": errors,
            "synthetic_records": 0,
        }

    expected_seq = 1
    expected_prev = LEDGER_GENESIS_HASH
    verified_count = 0
    total_rows = 0

    with open(l_path, "r", encoding="utf-8") as fh:
        for line_no, raw in enumerate(fh, start=1):
            text = raw.strip()
            if not text:
                continue
            total_rows += 1
            try:
                row = json.loads(text)
            except ValueError as exc:
                errors.append(
                    {"line": line_no, "err": "malformed_row", "detail": str(exc)}
                )
                continue
            if not isinstance(row, dict):
                errors.append(
                    {"line": line_no, "err": "malformed_row", "detail": "not an object"}
                )
                continue

            missing = [
                f for f in CORE_FIELDS + ("chain_hash", "signature") if f not in row
            ]
            if missing:
                errors.append(
                    {
                        "line": line_no,
                        "err": "missing_fields",
                        "detail": ",".join(missing),
                    }
                )
                continue

            row_ok = True
            if row["seq"] != expected_seq:
                errors.append(
                    {
                        "line": line_no,
                        "err": "sequence_gap",
                        "detail": f"expected seq={expected_seq}, got {row['seq']}",
                    }
                )
                row_ok = False

            if row["prev_chain_hash"] != expected_prev:
                errors.append(
                    {
                        "line": line_no,
                        "err": "prev_hash_mismatch",
                        "detail": f"expected prev={expected_prev}, got {row['prev_chain_hash']}",
                    }
                )
                row_ok = False

            if row["key_id"] != key_id:
                errors.append(
                    {
                        "line": line_no,
                        "err": "key_id_mismatch",
                        "detail": f"expected key_id={key_id}, got {row['key_id']}",
                    }
                )
                row_ok = False

            nonce_hex = row["hwrng_nonce"]
            if not isinstance(nonce_hex, str) or len(nonce_hex) < 16:
                errors.append(
                    {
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
                            "line": line_no,
                            "err": "invalid_nonce",
                            "detail": "non-hex hwrng_nonce",
                        }
                    )
                    row_ok = False

            entry_core = {k: row[k] for k in CORE_FIELDS}
            recomputed_chain = compute_chain_hash(entry_core)
            if not hmac.compare_digest(recomputed_chain, str(row["chain_hash"])):
                errors.append(
                    {
                        "line": line_no,
                        "err": "chain_hash_mismatch",
                        "file_name": row.get("file_name"),
                    }
                )
                row_ok = False

            recomputed_sig = compute_entry_signature(
                key_bytes, entry_core, str(row["chain_hash"])
            )
            if not hmac.compare_digest(recomputed_sig, str(row["signature"])):
                errors.append(
                    {
                        "line": line_no,
                        "err": "signature_mismatch",
                        "file_name": row.get("file_name"),
                    }
                )
                row_ok = False

            if check_files:
                hashed = hash_confined_ring_file(
                    row["file_name"],
                    ring_dirs=ring_dirs,
                    max_bytes=max_file_bytes,
                )
                if not hashed["ok"]:
                    errors.append(
                        {
                            "line": line_no,
                            "err": f"file_{hashed.get('err', 'error')}",
                            "file_name": row.get("file_name"),
                        }
                    )
                    row_ok = False
                else:
                    if int(hashed["size"]) != int(row["size"]):
                        errors.append(
                            {
                                "line": line_no,
                                "err": "file_size_mismatch",
                                "file_name": row.get("file_name"),
                                "expected": row["size"],
                                "actual": hashed["size"],
                            }
                        )
                        row_ok = False
                    if not hmac.compare_digest(
                        str(hashed["sha256"]), str(row["sha256"])
                    ):
                        errors.append(
                            {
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

    passed = (total_rows > 0) and (len(errors) == 0) and (verified_count == total_rows)
    return {
        "ts": utc_iso(),
        "passed": passed,
        "verified_count": verified_count,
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
) -> Dict[str, Any]:
    """Non-destructively verify 1-byte tamper detection on copies of a ring file and ledger row."""
    baseline = verify_ledger_and_files(
        ledger_path=ledger_path,
        key_path=key_path,
        ring_dirs=ring_dirs,
        check_files=True,
    )
    if not baseline["passed"]:
        report = {
            "ts": utc_iso(),
            "passed": False,
            "reason": "baseline_verification_failed",
            "baseline": baseline,
            "file_tamper_detected": False,
            "ledger_tamper_detected": False,
        }
        if out_dir is not None:
            write_json_atomic(Path(out_dir) / DEFAULT_TAMPER_REPORT_PATH.name, report)
        return report

    with tempfile.TemporaryDirectory(prefix="vault_tamper_check_") as tmp:
        tmp_path = Path(tmp)
        tmp_ring = tmp_path / "ring"
        tmp_ring.mkdir()
        tmp_ledger = tmp_path / "vault_ledger.jsonl"
        tmp_key = tmp_path / "vault_key.json"
        shutil.copy2(ledger_path, tmp_ledger)
        shutil.copy2(key_path, tmp_key)

        rows = [
            json.loads(line)
            for line in tmp_ledger.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        # Copy referenced ring files into isolated temp dir
        first_file_dst: Optional[Path] = None
        for row in rows:
            fname = row["file_name"]
            for d in ring_dirs:
                src = Path(d) / fname
                if src.is_file() and not src.is_symlink():
                    dst = tmp_ring / fname
                    shutil.copy2(src, dst)
                    if first_file_dst is None:
                        first_file_dst = dst
                    break

        # Test 1: 1-byte tamper on ring file copy
        file_tamper_detected = False
        file_tamper_errors: List[Dict[str, Any]] = []
        if first_file_dst is not None and first_file_dst.stat().st_size > 0:
            raw = bytearray(first_file_dst.read_bytes())
            raw[0] ^= 0x01
            first_file_dst.write_bytes(bytes(raw))
            res = verify_ledger_and_files(
                ledger_path=tmp_ledger,
                key_path=tmp_key,
                ring_dirs=(tmp_ring,),
                check_files=True,
            )
            file_tamper_detected = not res["passed"]
            file_tamper_errors = res["errors"]
            # Restore ring file copy
            raw[0] ^= 0x01
            first_file_dst.write_bytes(bytes(raw))

        # Test 2: 1-byte tamper on ledger row copy
        ledger_raw = bytearray(tmp_ledger.read_bytes())
        # Flip a byte inside the first row's sha256 value (or near start of line)
        idx = ledger_raw.find(b'"sha256":"')
        if idx != -1:
            target_idx = idx + len(b'"sha256":"')
            ledger_raw[target_idx] = (
                ord("a") if ledger_raw[target_idx] != ord("a") else ord("b")
            )
        else:
            ledger_raw[0] ^= 0x01
        tmp_ledger.write_bytes(bytes(ledger_raw))
        res_ledger = verify_ledger_and_files(
            ledger_path=tmp_ledger,
            key_path=tmp_key,
            ring_dirs=(tmp_ring,),
            check_files=True,
        )
        ledger_tamper_detected = not res_ledger["passed"]
        ledger_tamper_errors = res_ledger["errors"]

    passed = bool(file_tamper_detected and ledger_tamper_detected)
    report = {
        "ts": utc_iso(),
        "passed": passed,
        "reason": (
            "1-byte file and ledger tamper both detected"
            if passed
            else "tamper detection check failed"
        ),
        "verified_segments": baseline["verified_count"],
        "file_tamper_detected": file_tamper_detected,
        "file_tamper_errors": file_tamper_errors,
        "ledger_tamper_detected": ledger_tamper_detected,
        "ledger_tamper_errors": ledger_tamper_errors,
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
        help="Lab output directory containing vault_ledger.jsonl and vault_key.json.",
    )
    parser.add_argument(
        "--ledger",
        type=Path,
        default=None,
        help="Explicit path to vault_ledger.jsonl (overrides --out-dir).",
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
    add_banner_args(parser)
    args = parser.parse_args(argv)

    ledger_path = args.ledger or (args.out_dir / DEFAULT_LEDGER_PATH.name)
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
    )
    if args.tamper_check:
        tamper = run_tamper_detection_check(
            ledger_path=ledger_path,
            key_path=key_path,
            ring_dirs=ring_dirs,
            out_dir=args.out_dir,
        )
        result["tamper_check"] = tamper
        ok = bool(result["passed"] and tamper["passed"])
    else:
        ok = bool(result["passed"])

    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    elif not args.quiet:
        summary = (
            f"passed={ok} verified={result['verified_count']}/{result['total_rows']} "
            f"key_id={result['key_id']} errors={len(result['errors'])}"
        )
        if not print_banner(
            "vault-sentinel-verify",
            summary,
            quiet=args.quiet,
            no_banner=args.no_banner,
            json_mode=args.json,
        ):
            print(format_status("vault-sentinel-verify", summary))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
