"""Graduation gate evaluator for the isolated modem_ctrl_probe lab spike.

Evaluates recorded on-device artifacts under ``/data/local/lab/modem_ctrl_probe/``:
- Gate 1: Recorded SMD AT / QMI capability probe report
  (``modem_ctrl_lab_report.json``) verifying live read-only DMS or NAS queries
  without disturbing ``rild`` or ``qmuxd``.
- Gate 2: 30-minute soak (``latest_soak.json``, per ``GRADUATION_CRITERIA``)
  keeping combined pipeline RSS under 350 MB with zero OOM events and zero
  production daemon restarts.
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
        DEFAULT_RSS_BUDGET_MB,
        assemble_gate_report,
        evaluate_soak_gate,
        run_gates_cli,
    )
    from deck.lab.modem_ctrl_probe import (
        DEFAULT_OUT_DIR,
        DEFAULT_REPORT_PATH,
        GRADUATION_CRITERIA,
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
        DEFAULT_RSS_BUDGET_MB,
        assemble_gate_report,
        evaluate_soak_gate,
        run_gates_cli,
    )
    from modem_ctrl_probe import (  # type: ignore
        DEFAULT_OUT_DIR,
        DEFAULT_REPORT_PATH,
        GRADUATION_CRITERIA,
    )
    from runtime import (  # type: ignore
        JSON_LOAD_MISSING,
        JSON_LOAD_OK,
        load_json_with_status,
    )

MIN_SOAK_DURATION_SEC = float(
    GRADUATION_CRITERIA.get("min_periodic_polling_minutes", 30)
) * 60.0


def evaluate_gate_1(out_dir: Path) -> Dict[str, Any]:
    """Gate 1: Recorded on-device SMD AT / QMI capability probe report."""
    report_path = Path(out_dir) / Path(DEFAULT_REPORT_PATH).name
    load_res = load_json_with_status(report_path)
    if load_res.status == JSON_LOAD_MISSING:
        return {
            "gate": 1,
            "name": "smd_at_qmi_capability_probe",
            "status": "PENDING",
            "reason": f"no modem control probe report found at {report_path}",
        }
    if load_res.status != JSON_LOAD_OK or load_res.data is None:
        return {
            "gate": 1,
            "name": "smd_at_qmi_capability_probe",
            "status": "FAIL",
            "reason": load_res.reason or f"invalid probe report at {report_path}",
        }

    status = load_res.data.get("overall_status") or load_res.data.get("status")
    if status not in ("PASS", "OK", "LIVE"):
        return {
            "gate": 1,
            "name": "smd_at_qmi_capability_probe",
            "status": "FAIL",
            "reason": (
                f"modem probe status={status!r} (expected verified live DMS/NAS PASS)"
            ),
        }

    return {
        "gate": 1,
        "name": "smd_at_qmi_capability_probe",
        "status": "PASS",
        "reason": f"recorded modem control probe passed (status={status})",
    }


def evaluate_gate_2(out_dir: Path) -> Dict[str, Any]:
    """Gate 2: 30-minute soak keeps combined RSS < 350 MB with 0 OOM and 0 restarts."""
    return evaluate_soak_gate(
        out_dir,
        gate_number=2,
        gate_name="soak_30m_rss_under_350mb",
        soak_filename="latest_soak.json",
        min_duration_sec=MIN_SOAK_DURATION_SEC,
        rss_budget_mb=DEFAULT_RSS_BUDGET_MB,
        use_nominal_duration=False,
        max_production_restarts=0,
    )


def evaluate_all_gates(out_dir: Path = DEFAULT_OUT_DIR) -> Dict[str, Any]:
    """Evaluate modem_ctrl_probe Gates 1-2 and assemble promotion readiness."""
    g1 = evaluate_gate_1(out_dir)
    g2 = evaluate_gate_2(out_dir)
    return assemble_gate_report(
        out_dir,
        [g1, g2],
        gate4_name="production_promotion",
        ready_reason=(
            "Gates 1-2 passed; eligible for read-only modem telemetry promotion"
        ),
        blocked_reason="blocked until Gates 1 and 2 all PASS",
        targets=[
            "deck/modem_log.py (read-only QMI DMS/NAS telemetry)",
            "deck/rf_collector.py (modem truth ledger enrichment)",
        ],
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    return run_gates_cli(
        description="Evaluate modem_ctrl_probe lab graduation gates.",
        banner="MODEM-CTRL-PROBE-LAB GATES",
        default_out_dir=Path(DEFAULT_OUT_DIR),
        evaluate_fn=lambda args: evaluate_all_gates(args.out_dir),
        argv=argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
