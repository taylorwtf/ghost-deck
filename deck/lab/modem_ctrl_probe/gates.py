#!/usr/bin/env python3
"""Graduation gate evaluator for ``deck/lab/modem_ctrl_probe/``.

Evaluates recorded on-device artifacts against every field in
``GRADUATION_CRITERIA``:
- Gate 1: Verified live DMS or NAS telemetry (``require_verified_live_dms_or_nas``)
- Gate 2: 30-minute periodic polling soak (``min_periodic_polling_minutes=30``),
          zero ``rild``/``qmuxd`` restarts (``max_rild_qmuxd_restarts=0``),
          zero ``/dev/diag`` interference events (``max_diag_interference_events=0``),
          combined RSS < 350 MB, and 0 OOM events
- Gate 3: Operator-verified cold-reboot soak test (``require_cold_reboot_soak_test``)
- Gate 4: Production promotion readiness into ``target_production_files``
          (BLOCKED until Gates 1-3 PASS)
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

if __package__ in (None, ""):  # pragma: no cover - direct script execution inside chroot
    sys.path.insert(
        0,
        str(Path(__file__).resolve().parent.parent.parent.parent),
    )

from deck.lab.gates import (
    assemble_gate_report,
    evaluate_soak_gate,
    run_gates_cli,
)
from deck.lab.modem_ctrl_probe import (
    DEFAULT_REPORT_PATH,
    DEFAULT_SOAK_REPORT_PATH,
    GRADUATION_CRITERIA,
    RSS_BUDGET_MB,
)
from deck.lab.runtime import lab_runtime_dir, load_json_opt

DEFAULT_OUT_DIR = lab_runtime_dir("modem_ctrl_probe")
REQUIRE_LIVE_DMS_OR_NAS = bool(GRADUATION_CRITERIA["require_verified_live_dms_or_nas"])
MIN_SOAK_DURATION_SEC = float(GRADUATION_CRITERIA["min_periodic_polling_minutes"]) * 60.0  # type: ignore[arg-type]
MAX_RILD_QMUXD_RESTARTS = int(GRADUATION_CRITERIA["max_rild_qmuxd_restarts"])  # type: ignore[arg-type]
MAX_DIAG_INTERFERENCE = int(GRADUATION_CRITERIA["max_diag_interference_events"])  # type: ignore[arg-type]
REQUIRE_COLD_REBOOT = bool(GRADUATION_CRITERIA["require_cold_reboot_soak_test"])
TARGET_PRODUCTION_FILES: Sequence[str] = tuple(
    GRADUATION_CRITERIA["target_production_files"]  # type: ignore[arg-type]
)


def _has_verified_dms_or_nas(report: Optional[Dict[str, Any]], soak: Optional[Dict[str, Any]]) -> bool:
    if soak and soak.get("verified_live_dms_or_nas") is True:
        return True
    if not report:
        return False
    if report.get("verified_live_dms_or_nas") is True:
        return True
    for res in report.get("stage2_results") or []:
        if not isinstance(res, dict):
            continue
        if res.get("status") != "VERIFIED":
            continue
        parsed = res.get("parsed_telemetry")
        if isinstance(parsed, dict) and parsed.get("verified") is True:
            if res.get("protocol") in ("QMI_QMUX", "QMI", "DMS", "NAS") or parsed.get("dms") or parsed.get("nas"):
                return True
    return False


def evaluate_gate_1(out_dir: Path) -> Dict[str, Any]:
    """Gate 1: Verified live DMS or NAS telemetry on uncontested modem channel."""
    if not REQUIRE_LIVE_DMS_OR_NAS:
        return {
            "gate": 1,
            "name": "verified_live_dms_or_nas",
            "status": "PASS",
            "reason": "live DMS/NAS requirement disabled",
        }

    report_path = out_dir / Path(DEFAULT_REPORT_PATH).name
    soak_path = out_dir / Path(DEFAULT_SOAK_REPORT_PATH).name
    report = load_json_opt(report_path)
    soak = load_json_opt(soak_path)
    if not report and not soak:
        return {
            "gate": 1,
            "name": "verified_live_dms_or_nas",
            "status": "PENDING",
            "reason": f"no probe or soak report found in {out_dir}",
        }

    if _has_verified_dms_or_nas(report, soak):
        return {
            "gate": 1,
            "name": "verified_live_dms_or_nas",
            "status": "PASS",
            "reason": "verified live QMI DMS/NAS telemetry recorded",
        }

    return {
        "gate": 1,
        "name": "verified_live_dms_or_nas",
        "status": "FAIL",
        "reason": "no verified live QMI DMS or NAS response found in artifacts",
    }


def evaluate_gate_2(out_dir: Path) -> Dict[str, Any]:
    """Gate 2: 30-minute periodic polling soak with 0 rild/qmuxd restarts and 0 /dev/diag interference."""
    return evaluate_soak_gate(
        out_dir,
        gate_number=2,
        gate_name="soak_30m_periodic_polling",
        soak_filename=Path(DEFAULT_SOAK_REPORT_PATH).name,
        min_duration_sec=MIN_SOAK_DURATION_SEC,
        rss_budget_mb=RSS_BUDGET_MB,
        use_nominal_duration=True,
        max_counters={
            "rild_qmuxd_restarts": MAX_RILD_QMUXD_RESTARTS,
            "diag_interference_events": MAX_DIAG_INTERFERENCE,
        },
    )


def evaluate_gate_3(
    out_dir: Path,
    *,
    cold_reboot_verified: bool = False,
) -> Dict[str, Any]:
    """Gate 3: Operator-verified cold-reboot soak test."""
    if not REQUIRE_COLD_REBOOT:
        return {
            "gate": 3,
            "name": "cold_reboot_soak_test",
            "status": "PASS",
            "reason": "cold reboot soak test not required",
        }

    reboot_artifact = load_json_opt(out_dir / "cold_reboot_verified.json")
    soak = load_json_opt(out_dir / Path(DEFAULT_SOAK_REPORT_PATH).name)
    artifact_ok = bool(
        (reboot_artifact and reboot_artifact.get("verified") is True)
        or (soak and soak.get("cold_reboot_verified") is True)
    )
    if cold_reboot_verified or artifact_ok:
        return {
            "gate": 3,
            "name": "cold_reboot_soak_test",
            "status": "PASS",
            "reason": "operator-verified cold reboot soak test recorded",
        }

    if reboot_artifact and reboot_artifact.get("verified") is False:
        return {
            "gate": 3,
            "name": "cold_reboot_soak_test",
            "status": "FAIL",
            "reason": str(reboot_artifact.get("reason") or "cold reboot soak test failed"),
        }

    return {
        "gate": 3,
        "name": "cold_reboot_soak_test",
        "status": "PENDING",
        "reason": (
            f"operator cold-reboot soak verification required (record {out_dir / 'cold_reboot_verified.json'} "
            "or pass --cold-reboot-verified)"
        ),
    }


def evaluate_all_gates(
    out_dir: Path = DEFAULT_OUT_DIR,
    *,
    cold_reboot_verified: bool = False,
) -> Dict[str, Any]:
    g1 = evaluate_gate_1(out_dir)
    g2 = evaluate_gate_2(out_dir)
    g3 = evaluate_gate_3(out_dir, cold_reboot_verified=cold_reboot_verified)
    return assemble_gate_report(
        out_dir,
        [g1, g2, g3],
        gate4_name="production_promotion",
        ready_reason=(
            "Gates 1-3 passed; eligible for production promotion into "
            + ", ".join(TARGET_PRODUCTION_FILES)
        ),
        targets=TARGET_PRODUCTION_FILES,
    )


def _add_extra_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--cold-reboot-verified",
        action="store_true",
        help="Operator attestation that cold-reboot soak test passed on TB-X704V.",
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    return run_gates_cli(
        description="Evaluate modem_ctrl_probe graduation gates (Gates 1-4).",
        banner="MODEM-CTRL-LAB GATES",
        default_out_dir=DEFAULT_OUT_DIR,
        evaluate_fn=lambda args: evaluate_all_gates(
            args.out_dir,
            cold_reboot_verified=bool(args.cold_reboot_verified),
        ),
        extra_args_fn=_add_extra_args,
        argv=argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
