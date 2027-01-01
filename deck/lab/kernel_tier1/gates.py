"""Graduation gate evaluator for the isolated kernel_tier1 lab spike.

Evaluates recorded on-device artifacts under ``/data/local/lab/kernel_tier1/``:
- Gate 1: Recorded kernel Tier-1 audit report (``latest_audit.json``) with
  overall ``PASS`` status.
- Gate 2: 20-minute soak (``latest_soak.json``) keeping combined pipeline RSS
  under 350 MB with zero OOM events and zero production daemon restarts.
- Gate 3: Production promotion readiness (``BLOCKED`` until Gates 1-2 ``PASS``).

Guardrails:
- ZERO-MOCK: Missing on-device artifacts report ``PENDING`` and ``BLOCKED``.
- OFFLINE-FIRST: Python 3 standard library only; zero network calls.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Sequence

try:
    from deck.lab.gates import (
        DEFAULT_MIN_SOAK_DURATION_SEC,
        DEFAULT_RSS_BUDGET_MB,
        assemble_gate_report,
        evaluate_soak_gate,
        run_gates_cli,
    )
    from deck.lab.kernel_tier1 import (
        DEFAULT_OUT_DIR,
        DEFAULT_REPORT_PATH,
        STATE_PASS,
    )
    from deck.lab.runtime import (
        JSON_LOAD_MISSING,
        JSON_LOAD_OK,
        load_json_with_status,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _lab_dir not in sys.path:
        sys.path.insert(0, _lab_dir)
    from gates import (  # type: ignore
        DEFAULT_MIN_SOAK_DURATION_SEC,
        DEFAULT_RSS_BUDGET_MB,
        assemble_gate_report,
        evaluate_soak_gate,
        run_gates_cli,
    )
    from kernel_tier1 import (  # type: ignore
        DEFAULT_OUT_DIR,
        DEFAULT_REPORT_PATH,
        STATE_PASS,
    )
    from runtime import (  # type: ignore
        JSON_LOAD_MISSING,
        JSON_LOAD_OK,
        load_json_with_status,
    )


def evaluate_gate_1(out_dir: Path) -> Dict[str, Any]:
    """Gate 1: Recorded on-device kernel Tier-1 audit report."""
    report_path = Path(out_dir) / Path(DEFAULT_REPORT_PATH).name
    load_res = load_json_with_status(report_path)
    if load_res.status == JSON_LOAD_MISSING:
        return {
            "gate": 1,
            "name": "kernel_tier1_audit_preflight",
            "status": "PENDING",
            "reason": f"no kernel audit report found at {report_path}",
        }
    if load_res.status != JSON_LOAD_OK or load_res.data is None:
        return {
            "gate": 1,
            "name": "kernel_tier1_audit_preflight",
            "status": "FAIL",
            "reason": load_res.reason or f"invalid kernel audit report at {report_path}",
        }

    overall = load_res.data.get("overall_status") or load_res.data.get("status")
    if overall != STATE_PASS:
        return {
            "gate": 1,
            "name": "kernel_tier1_audit_preflight",
            "status": "FAIL",
            "reason": f"kernel audit status={overall!r} (expected {STATE_PASS!r})",
        }

    return {
        "gate": 1,
        "name": "kernel_tier1_audit_preflight",
        "status": "PASS",
        "reason": "recorded kernel Tier-1 audit report passed",
    }


def evaluate_gate_2(out_dir: Path) -> Dict[str, Any]:
    """Gate 2: 20-minute soak keeps combined RSS < 350 MB with 0 OOM and 0 restarts."""
    return evaluate_soak_gate(
        out_dir,
        gate_number=2,
        gate_name="soak_20m_rss_under_350mb",
        soak_filename="latest_soak.json",
        min_duration_sec=DEFAULT_MIN_SOAK_DURATION_SEC,
        rss_budget_mb=DEFAULT_RSS_BUDGET_MB,
        use_nominal_duration=False,
        max_production_restarts=0,
    )


def evaluate_all_gates(out_dir: Path = DEFAULT_OUT_DIR) -> Dict[str, Any]:
    """Evaluate kernel_tier1 Gates 1-2 and assemble promotion readiness."""
    g1 = evaluate_gate_1(out_dir)
    g2 = evaluate_gate_2(out_dir)
    return assemble_gate_report(
        out_dir,
        [g1, g2],
        gate4_name="production_promotion",
        ready_reason=(
            "Gates 1-2 passed; eligible for Tier-1 kernel image promotion review"
        ),
        blocked_reason="blocked until Gates 1 and 2 all PASS",
        targets=[
            "boot/ (kernel Tier-1 boot image & DTB verification runbook)",
        ],
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    return run_gates_cli(
        description="Evaluate kernel_tier1 lab graduation gates.",
        banner="KERNEL-TIER1-LAB GATES",
        default_out_dir=Path(DEFAULT_OUT_DIR),
        evaluate_fn=lambda args: evaluate_all_gates(args.out_dir),
        argv=argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
