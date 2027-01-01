#!/usr/bin/env python3
"""Graduation gate evaluator for promoting vault_sentinel into production.

Modeled on ``deck/lab/gnss_probe/gates.py``. Evaluates recorded on-device
artifacts under ``deck/lab/vault_sentinel/out/`` against:

- Gate 1: On-device capability preflight verified ``/dev/hwrng``, ``debugfs``
          tracepoints, and ``ring_manifest``; signed ledger seals >= 5 real
          ring segments and passes 1-byte file & ledger tamper detection.
- Gate 2: 20-minute (1200s) tracepoint sentinel soak keeps lab CPU < 2.0%,
          combined pipeline RSS < 350 MB, zero OOM events, and leaves zero
          tracepoints enabled after teardown.
- Gate 3: Offline ledger chain & signature verification passes with zero
          synthetic records.
- Gate 4: Production promotion into ``deck/lte_decode.py``,
          ``deck/deck_server.py``, ``deck/rf_watchdog.py``, and
          ``boot/99-deck.sh`` (BLOCKED until Gates 1–3 all PASS).
"""

from __future__ import annotations

import argparse
import os
import stat
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Union

if __package__ in (None, ""):
    sys.path.insert(
        0,
        str(Path(__file__).resolve().parent.parent.parent.parent),
    )

from deck.lab.gates import (
    as_non_negative_int,
    as_positive_int,
    assemble_gate_report,
    evaluate_soak_gate,
    is_strict_true,
    run_gates_cli,
)
from deck.lab.vault_sentinel import (
    CPU_OVERHEAD_BUDGET_PCT,
    DEFAULT_KEY_PATH,
    DEFAULT_LEDGER_PATH,
    DEFAULT_LEGACY_LEDGER_PATH,
    DEFAULT_OUT_DIR,
    DEFAULT_PROBE_REPORT_PATH,
    DEFAULT_RING_DIR,
    DEFAULT_SOAK_REPORT_PATH,
    DEFAULT_TAMPER_REPORT_PATH,
    DEFAULT_USB_EVICTION_KEY_PATH,
    DEFAULT_USB_RING_DIR,
    DEFAULT_USB_STATE_PATH,
    MIN_SEALED_SEGMENTS,
    MIN_SOAK_DURATION_SEC,
    RSS_BUDGET_MB,
)
from deck.lab.vault_sentinel.io_utils import load_json_opt
from deck.lab.vault_sentinel.vault_ledger import (
    is_sqlite_ledger_path,
    sqlite_sidecar_paths,
)
from deck.lab.vault_sentinel.verify import (
    _load_trusted_eviction_key,
    verify_ledger_and_files,
)


def evaluate_gate_1(
    out_dir: Path,
    usb_eviction_key_path: Optional[Union[str, Path]] = DEFAULT_USB_EVICTION_KEY_PATH,
) -> Dict[str, Any]:
    """Gate 1: Preflight verified interfaces + >=5 sealed segments + tamper checks."""
    probe_path = out_dir / DEFAULT_PROBE_REPORT_PATH.name
    tamper_path = out_dir / DEFAULT_TAMPER_REPORT_PATH.name
    probe = load_json_opt(probe_path)
    tamper = load_json_opt(tamper_path)

    if not probe or probe.get("preflight") is None:
        return {
            "gate": 1,
            "name": "preflight_and_tamper_detection",
            "status": "PENDING",
            "reason": f"no on-device preflight report found at {probe_path}",
        }
    if not tamper:
        return {
            "gate": 1,
            "name": "preflight_and_tamper_detection",
            "status": "PENDING",
            "reason": f"no tamper check report found at {tamper_path}",
        }

    pre = probe["preflight"]
    failures: List[str] = []
    if not isinstance(pre, dict):
        failures.append(f"preflight section invalid ({type(pre).__name__})")
    else:
        hwrng = pre.get("hwrng")
        if not isinstance(hwrng, dict):
            failures.append(f"preflight hwrng section invalid ({hwrng!r})")
        elif not is_strict_true(hwrng.get("live_read_ok")):
            failures.append(
                f"preflight /dev/hwrng live_read_ok={hwrng.get('live_read_ok')!r}"
            )

        debugfs = pre.get("debugfs")
        if not isinstance(debugfs, dict):
            failures.append(f"preflight debugfs section invalid ({debugfs!r})")
        elif debugfs.get("state") != "DEBUGFS_READY":
            failures.append(f"preflight debugfs state={debugfs.get('state')}")

        ring_manifest = pre.get("ring_manifest")
        if not isinstance(ring_manifest, dict):
            failures.append(
                f"preflight ring_manifest section invalid ({ring_manifest!r})"
            )
        elif not is_strict_true(ring_manifest.get("accessible")):
            failures.append(
                f"preflight ring_manifest accessible={ring_manifest.get('accessible')!r}"
            )

    raw_verified = tamper.get("verified_segments")
    verified_segs = as_non_negative_int(raw_verified)
    if verified_segs is None:
        failures.append(
            f"verified_segments missing or invalid ({raw_verified!r})"
        )
    elif verified_segs < MIN_SEALED_SEGMENTS:
        failures.append(
            f"verified segments {verified_segs} < required {MIN_SEALED_SEGMENTS}"
        )

    raw_live_verified = tamper.get("live_verified_segments")
    live_verified_segs = as_positive_int(raw_live_verified)
    if live_verified_segs is None:
        failures.append(
            f"live_verified_segments missing or invalid ({raw_live_verified!r})"
        )

    if not is_strict_true(tamper.get("passed")):
        failures.append(f"tamper check failed: {tamper.get('reason')}")
    if not is_strict_true(tamper.get("file_tamper_detected")):
        failures.append("1-byte ring file tamper not detected")
    if not is_strict_true(tamper.get("ledger_tamper_detected")):
        failures.append("1-byte ledger row tamper not detected")
    if not is_strict_true(tamper.get("eviction_tamper_detected")):
        failures.append("forged USB eviction tamper not detected")

    _secret, eviction_key_err = _load_trusted_eviction_key(usb_eviction_key_path)
    if eviction_key_err or not _secret:
        failures.append(
            f"eviction key untrusted: {eviction_key_err or 'untrusted eviction key'}"
        )

    if not is_strict_true(tamper.get("eviction_key_trusted")):
        key_detail = tamper.get("eviction_key_error") or "untrusted eviction key"
        failures.append(f"tamper report recorded untrusted eviction key: {key_detail}")

    eviction_tamper_errors = tamper.get("eviction_tamper_errors")
    if not isinstance(eviction_tamper_errors, list):
        failures.append(
            "tamper check missing eviction_tamper_errors (expected eviction_sig_invalid)"
        )
    else:
        eviction_err_codes = {
            e.get("err") for e in eviction_tamper_errors if isinstance(e, dict)
        }
        if "eviction_key_untrusted" in eviction_err_codes:
            failures.append(
                "tamper check eviction_tamper_errors contains eviction_key_untrusted"
            )
        if "eviction_sig_invalid" not in eviction_err_codes:
            failures.append(
                "tamper check eviction_tamper_errors missing eviction_sig_invalid"
            )

    if failures:
        return {
            "gate": 1,
            "name": "preflight_and_tamper_detection",
            "status": "FAIL",
            "reason": "; ".join(failures),
            "verified_segments": verified_segs if verified_segs is not None else 0,
        }

    return {
        "gate": 1,
        "name": "preflight_and_tamper_detection",
        "status": "PASS",
        "reason": (
            f"preflight verified hwrng/debugfs/ring_manifest; {verified_segs} segments "
            "passed 1-byte file & ledger tamper detection"
        ),
        "verified_segments": verified_segs,
    }


def evaluate_gate_2(out_dir: Path) -> Dict[str, Any]:
    """Gate 2: 20-minute soak keeps lab CPU < 2%, RSS < 350 MB, and 0 enabled tracepoints."""
    res = evaluate_soak_gate(
        out_dir,
        gate_number=2,
        gate_name="soak_20m_cpu_rss_teardown",
        soak_filename=DEFAULT_SOAK_REPORT_PATH.name,
        min_duration_sec=MIN_SOAK_DURATION_SEC,
        rss_budget_mb=RSS_BUDGET_MB,
        use_nominal_duration=False,
        max_cpu_pct=CPU_OVERHEAD_BUDGET_PCT,
        require_zero_tracepoints=True,
    )
    if res.get("status") == "PENDING":
        return res

    soak = load_json_opt(out_dir / DEFAULT_SOAK_REPORT_PATH.name)
    if soak is None:
        if res.get("status") == "FAIL":
            return res
        soak = {}
    extra_failures: List[str] = []

    raw_tpe = soak.get("trace_pipe_errors")
    if (
        "trace_pipe_errors" not in soak
        or isinstance(raw_tpe, bool)
        or not isinstance(raw_tpe, int)
    ):
        extra_failures.append(f"trace_pipe_errors missing or invalid ({raw_tpe!r})")
    elif raw_tpe != 0:
        extra_failures.append(f"trace_pipe_errors={raw_tpe} (must be 0)")

    raw_polls = soak.get("polls")
    if (
        "polls" not in soak
        or isinstance(raw_polls, bool)
        or not isinstance(raw_polls, int)
    ):
        extra_failures.append(f"polls missing or invalid ({raw_polls!r})")
    elif raw_polls <= 0:
        extra_failures.append(f"polls={raw_polls} (must be > 0)")

    teardown = soak.get("teardown")
    if not isinstance(teardown, dict) or not isinstance(
        teardown.get("failed_paths"), list
    ):
        extra_failures.append("teardown.failed_paths missing or invalid")
    elif teardown["failed_paths"]:
        extra_failures.append(
            f"teardown failed_paths non-empty ({len(teardown['failed_paths'])} path(s))"
        )

    if soak.get("oom_observable") is not True:
        extra_failures.append(
            f"oom_observable={soak.get('oom_observable')!r} (must be True)"
        )

    if extra_failures:
        if res.get("status") == "FAIL":
            res["reason"] = "; ".join([res["reason"], *extra_failures])
        else:
            res["status"] = "FAIL"
            res["reason"] = "; ".join(extra_failures)

    return res


def evaluate_gate_3(
    out_dir: Path,
    ring_dirs: Optional[Sequence[Union[str, Path]]] = None,
    check_files: bool = True,
    usb_state_path: Optional[Union[str, Path]] = DEFAULT_USB_STATE_PATH,
    usb_eviction_key_path: Optional[Union[str, Path]] = DEFAULT_USB_EVICTION_KEY_PATH,
) -> Dict[str, Any]:
    """Gate 3: Offline chain, signature, and ring-file verification."""
    ledger_path = out_dir / DEFAULT_LEDGER_PATH.name
    legacy_ledger_path = out_dir / DEFAULT_LEGACY_LEDGER_PATH.name
    key_path = out_dir / DEFAULT_KEY_PATH.name

    # Fall back to legacy vault_ledger.jsonl only if vault_ledger.db and its
    # sidecars are all completely absent (not even as symlinks/special files).
    db_or_sidecar_present = False
    for probe_path in (ledger_path, *sqlite_sidecar_paths(ledger_path)):
        try:
            os.lstat(probe_path)
            db_or_sidecar_present = True
            break
        except FileNotFoundError:
            continue
        except OSError:
            db_or_sidecar_present = True
            break

    if not db_or_sidecar_present:
        try:
            os.lstat(legacy_ledger_path)
            ledger_path = legacy_ledger_path
        except FileNotFoundError:
            pass
        except OSError:
            ledger_path = legacy_ledger_path

    has_missing = False
    has_non_regular = False
    for artifact_path in (ledger_path, key_path):
        try:
            st = os.lstat(artifact_path)
        except FileNotFoundError:
            has_missing = True
        except OSError:
            has_non_regular = True
        else:
            if not stat.S_ISREG(st.st_mode):
                has_non_regular = True

    if is_sqlite_ledger_path(ledger_path):
        for sidecar_path in sqlite_sidecar_paths(ledger_path):
            try:
                st = os.lstat(sidecar_path)
            except FileNotFoundError:
                continue
            except OSError:
                has_non_regular = True
            else:
                if not stat.S_ISREG(st.st_mode):
                    has_non_regular = True

    if has_missing and not has_non_regular and not db_or_sidecar_present:
        return {
            "gate": 3,
            "name": "offline_vault_verification",
            "status": "PENDING",
            "reason": f"ledger or key missing under {out_dir}",
        }
    if has_missing and not has_non_regular and db_or_sidecar_present:
        # Either key_path is missing (with a valid regular DB -> PENDING),
        # or vault_ledger.db itself is missing while sidecar(s) remain (FAIL).
        try:
            os.lstat(ledger_path)
            db_exists = True
        except OSError:
            db_exists = False
        if db_exists:
            return {
                "gate": 3,
                "name": "offline_vault_verification",
                "status": "PENDING",
                "reason": f"ledger or key missing under {out_dir}",
            }

    effective_rings = (
        tuple(ring_dirs)
        if ring_dirs is not None
        else (DEFAULT_RING_DIR, DEFAULT_USB_RING_DIR)
    )
    res = verify_ledger_and_files(
        ledger_path=ledger_path,
        key_path=key_path,
        ring_dirs=effective_rings,
        check_files=check_files,
        usb_state_path=usb_state_path,
        usb_eviction_key_path=usb_eviction_key_path,
    )
    failures: List[str] = []
    if not res["passed"]:
        failures.append(f"offline verification failed ({len(res['errors'])} error(s))")
    if res["verified_count"] < MIN_SEALED_SEGMENTS:
        failures.append(
            f"verified segments {res['verified_count']} < required {MIN_SEALED_SEGMENTS}"
        )
    if res.get("synthetic_records", 0) != 0:
        failures.append("synthetic records detected")

    if failures:
        return {
            "gate": 3,
            "name": "offline_vault_verification",
            "status": "FAIL",
            "reason": "; ".join(failures),
            "verified_count": res["verified_count"],
            "live_verified_count": res["live_verified_count"],
            "evicted_count": res["evicted_count"],
            "errors": res["errors"],
        }

    return {
        "gate": 3,
        "name": "offline_vault_verification",
        "status": "PASS",
        "reason": (
            f"verified {res['verified_count']} sealed segments offline "
            f"(live={res['live_verified_count']}, evicted={res['evicted_count']}, "
            f"key_id={res['key_id']}, 0 errors)"
        ),
        "verified_count": res["verified_count"],
        "live_verified_count": res["live_verified_count"],
        "evicted_count": res["evicted_count"],
        "key_id": res["key_id"],
    }


def evaluate_all_gates(
    out_dir: Path = DEFAULT_OUT_DIR,
    ring_dirs: Optional[Sequence[Union[str, Path]]] = None,
    check_files: bool = True,
    usb_state_path: Optional[Union[str, Path]] = DEFAULT_USB_STATE_PATH,
    usb_eviction_key_path: Optional[Union[str, Path]] = DEFAULT_USB_EVICTION_KEY_PATH,
) -> Dict[str, Any]:
    g1 = evaluate_gate_1(out_dir, usb_eviction_key_path=usb_eviction_key_path)
    g2 = evaluate_gate_2(out_dir)
    g3 = evaluate_gate_3(
        out_dir,
        ring_dirs=ring_dirs,
        check_files=check_files,
        usb_state_path=usb_state_path,
        usb_eviction_key_path=usb_eviction_key_path,
    )
    return assemble_gate_report(
        out_dir,
        [g1, g2, g3],
        gate4_name="production_promotion",
        ready_reason=(
            "Gates 1-3 passed; eligible for production promotion into deck/lte_decode.py, "
            "deck/deck_server.py, deck/rf_watchdog.py, and boot/99-deck.sh"
        ),
        targets=[
            "deck/lte_decode.py:L318-L330 (signed hash-chained ring_manifest sealing)",
            "deck/deck_server.py:L548-L626 (/api/vault & /api/verify signature + chain checks)",
            "deck/rf_watchdog.py (curated kernel tracepoint anomaly alerting)",
            "boot/99-deck.sh:L482-L540 (optional read-only /sys and debugfs mount)",
        ],
    )


def _add_vault_cli_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--ring-dir",
        action="append",
        dest="ring_dirs",
        default=None,
        help="Ring directory for Gate 3 file verification.",
    )
    parser.add_argument(
        "--usb-state",
        type=Path,
        default=Path(DEFAULT_USB_STATE_PATH),
        help="Path to read-only usb_pull_state.json for Gate 3 USB eviction cross-reference.",
    )
    parser.add_argument(
        "--usb-eviction-key",
        type=Path,
        default=Path(DEFAULT_USB_EVICTION_KEY_PATH),
        help="Path to root-only (0600/0400) key file for Gate 1 & Gate 3 USB eviction HMAC verification.",
    )
    parser.add_argument(
        "--chain-only",
        action="store_true",
        help="Verify chain/signatures only in Gate 3.",
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    return run_gates_cli(
        description="Evaluate vault_sentinel lab graduation gates (Gates 1-4).",
        banner="VAULT-SENTINEL GATES",
        default_out_dir=DEFAULT_OUT_DIR,
        evaluate_fn=lambda args: evaluate_all_gates(
            out_dir=args.out_dir,
            ring_dirs=args.ring_dirs,
            check_files=not args.chain_only,
            usb_state_path=args.usb_state,
            usb_eviction_key_path=args.usb_eviction_key,
        ),
        extra_args_fn=_add_vault_cli_args,
        argv=argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
