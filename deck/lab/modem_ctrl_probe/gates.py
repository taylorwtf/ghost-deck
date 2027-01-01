#!/usr/bin/env python3
"""Graduation gate evaluator for promoting modem_ctrl_probe into production.

Evaluates recorded artifacts in ``/data/local/lab/modem_ctrl_probe/`` (or
``--out-dir``) against ``GRADUATION_CRITERIA`` in ``deck/lab/modem_ctrl_probe/__init__.py``:
- Gate 1: Verified live DMS or NAS channel without fabricating values.
- Gate 2: 30-minute periodic polling soak keeps combined RSS < 350 MB with
          0 OOM events, 0 production restarts, 0 ``rild``/``qmuxd`` restarts,
          and 0 ``/dev/diag`` interference events.
- Gate 3: Cold reboot soak test verified.
- Gate 4: Production promotion into ``deck/rf_collector.py``, ``deck/modem_log.py``,
          ``deck/amap_es56.js``, and ``deck/index.html`` (BLOCKED until Gates 1-3 PASS).
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

if __package__ in (None, ""):  # pragma: no cover - direct script execution inside chroot
    _repo_root = Path(__file__).resolve().parent.parent.parent.parent
    if str(_repo_root) not in sys.path:
        sys.path.insert(0, str(_repo_root))

from deck.lab.gates import (
    as_non_negative_int,
    assemble_gate_report,
    evaluate_soak_gate,
    is_strict_true,
    run_gates_cli,
)
from deck.lab.modem_ctrl_probe import (
    DEFAULT_OUT_DIR,
    DEFAULT_REPORT_PATH,
    DEFAULT_SOAK_REPORT_PATH,
    GRADUATION_CRITERIA,
    RSS_BUDGET_MB,
)
from deck.lab.runtime import (
    JSON_LOAD_MISSING,
    JSON_LOAD_OK,
    load_json_with_status,
)

REQUIRE_LIVE_DMS_OR_NAS = bool(GRADUATION_CRITERIA["require_verified_live_dms_or_nas"])
MIN_SOAK_DURATION_SEC = float(GRADUATION_CRITERIA["min_periodic_polling_minutes"]) * 60.0
MAX_RILD_QMUXD_RESTARTS = int(GRADUATION_CRITERIA["max_rild_qmuxd_restarts"])
MAX_DIAG_INTERFERENCE_EVENTS = int(GRADUATION_CRITERIA["max_diag_interference_events"])
REQUIRE_COLD_REBOOT_SOAK = bool(GRADUATION_CRITERIA["require_cold_reboot_soak_test"])


def evaluate_gate_1(out_dir: Path) -> Dict[str, Any]:
    """Gate 1: Verified live DMS or NAS query on an uncontested channel."""
    probe_path = out_dir / Path(DEFAULT_REPORT_PATH).name
    load_res = load_json_with_status(probe_path)
    if load_res.status == JSON_LOAD_MISSING:
        return {
            "gate": 1,
            "name": "verified_live_dms_or_nas",
            "status": "PENDING",
            "reason": f"no probe report found at {probe_path}",
        }
    if load_res.status != JSON_LOAD_OK or load_res.data is None:
        return {
            "gate": 1,
            "name": "verified_live_dms_or_nas",
            "status": "FAIL",
            "reason": load_res.reason or f"invalid probe report at {probe_path}",
        }

    report = load_res.data
    failures: List[str] = []
    if report.get("status") != "PASS":
        failures.append(f"probe status={report.get('status')!r} (expected 'PASS')")
    verified_channels = report.get("verified_channels")
    if not isinstance(verified_channels, list) or len(verified_channels) == 0:
        failures.append("verified_channels is empty (no live DMS/NAS channel verified)")
    if report.get("synthetic_values") not in (0, None):
        failures.append(f"synthetic_values={report.get('synthetic_values')!r} must be 0")

    if failures:
        return {
            "gate": 1,
            "name": "verified_live_dms_or_nas",
            "status": "FAIL",
            "reason": "; ".join(failures),
        }

    return {
        "gate": 1,
        "name": "verified_live_dms_or_nas",
        "status": "PASS",
        "reason": f"verified {len(verified_channels)} live DMS/NAS channel(s)",
        "verified_channels": list(verified_channels),
    }


def evaluate_gate_2(out_dir: Path) -> Dict[str, Any]:
    """Gate 2: 30-min periodic soak with 0 rild/qmuxd restarts and 0 /dev/diag interference."""
    soak_name = Path(DEFAULT_SOAK_REPORT_PATH).name
    base = evaluate_soak_gate(
        out_dir,
        gate_number=2,
        gate_name="soak_30m_polling_and_daemon_stability",
        soak_filename=soak_name,
        min_duration_sec=MIN_SOAK_DURATION_SEC,
        rss_budget_mb=RSS_BUDGET_MB,
        use_nominal_duration=True,
        max_production_restarts=0,
    )
    if base["status"] == "PENDING":
        return base

    load_res = load_json_with_status(out_dir / soak_name)
    if load_res.status != JSON_LOAD_OK or load_res.data is None:
        return base
    soak = load_res.data

    domain_failures: List[str] = []
    if base["status"] != "PASS":
        domain_failures.append(str(base.get("reason") or "base soak gate failed"))

    rild_qmuxd_restarts = as_non_negative_int(soak.get("rild_qmuxd_restarts"))
    if rild_qmuxd_restarts is None:
        domain_failures.append("rild_qmuxd_restarts is missing or invalid in soak report")
    elif rild_qmuxd_restarts > MAX_RILD_QMUXD_RESTARTS:
        domain_failures.append(
            f"rild/qmuxd restarts {rild_qmuxd_restarts} > allowed {MAX_RILD_QMUXD_RESTARTS}"
        )

    diag_events = as_non_negative_int(soak.get("diag_interference_events"))
    if diag_events is None:
        domain_failures.append("diag_interference_events is missing or invalid in soak report")
    elif diag_events > MAX_DIAG_INTERFERENCE_EVENTS:
        domain_failures.append(
            f"/dev/diag interference events {diag_events} > allowed {MAX_DIAG_INTERFERENCE_EVENTS}"
        )

    if REQUIRE_LIVE_DMS_OR_NAS and not is_strict_true(soak.get("live_dms_or_nas_verified")):
        domain_failures.append("live_dms_or_nas_verified is not True in soak report")

    result = dict(base)
    result["rild_qmuxd_restarts"] = rild_qmuxd_restarts
    result["diag_interference_events"] = diag_events
    if domain_failures:
        result["status"] = "FAIL"
        result["reason"] = "; ".join(domain_failures)
    else:
        result["status"] = "PASS"
        result["reason"] = (
            f"{base['reason']}; 0 rild/qmuxd restarts; 0 /dev/diag interference events"
        )
    return result


def evaluate_gate_3(out_dir: Path) -> Dict[str, Any]:
    """Gate 3: Cold reboot soak test verified."""
    if not REQUIRE_COLD_REBOOT_SOAK:
        return {
            "gate": 3,
            "name": "cold_reboot_soak_test",
            "status": "PASS",
            "reason": "cold reboot soak test not required by criteria",
        }

    soak_res = load_json_with_status(out_dir / Path(DEFAULT_SOAK_REPORT_PATH).name)
    if soak_res.status == JSON_LOAD_OK and soak_res.data is not None:
        if is_strict_true(soak_res.data.get("cold_reboot_soak_verified")):
            return {
                "gate": 3,
                "name": "cold_reboot_soak_test",
                "status": "PASS",
                "reason": "cold reboot soak verified in latest_soak.json",
            }

    reboot_path = out_dir / "cold_reboot_soak.json"
    reboot_res = load_json_with_status(reboot_path)
    if reboot_res.status == JSON_LOAD_MISSING:
        return {
            "gate": 3,
            "name": "cold_reboot_soak_test",
            "status": "PENDING",
            "reason": f"cold reboot soak not verified (no {reboot_path})",
        }
    if reboot_res.status != JSON_LOAD_OK or reboot_res.data is None:
        return {
            "gate": 3,
            "name": "cold_reboot_soak_test",
            "status": "FAIL",
            "reason": reboot_res.reason or f"invalid {reboot_path}",
        }
    if reboot_res.data.get("status") == "PASS":
        return {
            "gate": 3,
            "name": "cold_reboot_soak_test",
            "status": "PASS",
            "reason": f"cold reboot soak verified in {reboot_path.name}",
        }
    return {
        "gate": 3,
        "name": "cold_reboot_soak_test",
        "status": "FAIL",
        "reason": f"cold reboot soak artifact failed ({reboot_res.data.get('status')!r})",
    }


def evaluate_all_gates(out_dir: Path = Path(DEFAULT_OUT_DIR)) -> Dict[str, Any]:
    g1 = evaluate_gate_1(out_dir)
    g2 = evaluate_gate_2(out_dir)
    g3 = evaluate_gate_3(out_dir)
    targets = list(GRADUATION_CRITERIA["target_production_files"])  # type: ignore[arg-type]
    return assemble_gate_report(
        out_dir,
        [g1, g2, g3],
        gate4_name="production_promotion",
        ready_reason=(
            "Gates 1-3 passed; eligible for production promotion into "
            + ", ".join(targets)
        ),
        targets=targets,
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    return run_gates_cli(
        description="Evaluate modem_ctrl_probe graduation gates (Gates 1-4).",
        banner="MODEM-CTRL GATES",
        default_out_dir=Path(DEFAULT_OUT_DIR),
        evaluate_fn=lambda args: evaluate_all_gates(args.out_dir),
        argv=argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
