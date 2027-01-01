#!/usr/bin/env python3
"""Graduation gate evaluator for promoting net_mesh_probe into production.

Evaluates recorded artifacts in ``/data/local/lab/net_mesh_probe/`` (or
``--out-dir``) against ``GRADUATION_CRITERIA`` in ``deck/lab/net_mesh_probe/__init__.py``:
- Gate 1: Stage 2 WireGuard + HTB QoS verified with shaped control p95 < 100.0 ms,
          clean teardown, and zero interference.
- Gate 2: 30-minute (1800s) soak keeps combined RSS < 350 MB, 0 OOM events,
          0 production restarts, 0 Android ``netd`` route/qdisc resets, and
          shaped control p95 < 100.0 ms.
- Gate 3: Cold reboot clean recovery verified.
- Gate 4: Production promotion into ``deck/rndis_keep.py``, ``boot/99-deck.sh``,
          and ``deck/deck_server.py`` (BLOCKED until Gates 1-3 all PASS).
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
    as_finite_number,
    as_non_negative_int,
    assemble_gate_report,
    evaluate_soak_gate,
    is_strict_false,
    is_strict_true,
    run_gates_cli,
)
from deck.lab.net_mesh_probe import (
    DEFAULT_REPORT_PATH,
    DEFAULT_RUNTIME_DIR,
    DEFAULT_SOAK_REPORT_PATH,
    GRADUATION_CRITERIA,
    RSS_BUDGET_MB,
    SOAK_DURATION_S,
)
from deck.lab.runtime import (
    JSON_LOAD_MISSING,
    JSON_LOAD_OK,
    load_json_with_status,
)

MIN_SOAK_DURATION_SEC = float(GRADUATION_CRITERIA["soak_test_minutes"]) * 60.0
MAX_NETD_RESETS = int(GRADUATION_CRITERIA["max_netd_route_or_qdisc_resets"])
MAX_CONTROL_P95_MS = float(GRADUATION_CRITERIA["max_control_api_p95_ms_under_bulk_load"])
REQUIRE_COLD_REBOOT = bool(GRADUATION_CRITERIA["require_cold_reboot_clean_recovery"])


def evaluate_gate_1(out_dir: Path) -> Dict[str, Any]:
    """Gate 1: Stage 2 WireGuard + HTB QoS verified with p95 < 100.0 ms & clean teardown."""
    probe_path = out_dir / Path(DEFAULT_REPORT_PATH).name
    load_res = load_json_with_status(probe_path)
    if load_res.status == JSON_LOAD_MISSING:
        return {
            "gate": 1,
            "name": "stage2_wg_and_htb_qos",
            "status": "PENDING",
            "reason": f"no probe report found at {probe_path}",
        }
    if load_res.status != JSON_LOAD_OK or load_res.data is None:
        return {
            "gate": 1,
            "name": "stage2_wg_and_htb_qos",
            "status": "FAIL",
            "reason": load_res.reason or f"invalid probe report at {probe_path}",
        }

    report = load_res.data
    stage2 = report.get("stage2") if isinstance(report.get("stage2"), dict) else {}
    wg = stage2.get("wireguard") if isinstance(stage2.get("wireguard"), dict) else {}
    htb = stage2.get("htb_qos") if isinstance(stage2.get("htb_qos"), dict) else {}
    teardown = report.get("teardown") if isinstance(report.get("teardown"), dict) else {}
    teardown_ver = (
        teardown.get("verification")
        if isinstance(teardown.get("verification"), dict)
        else {}
    )
    ni = report.get("non_interference") if isinstance(report.get("non_interference"), dict) else {}

    failures: List[str] = []
    if report.get("status") != "VERIFIED":
        failures.append(f"probe status={report.get('status')!r} (expected 'VERIFIED')")
    if wg.get("status") != "VERIFIED":
        failures.append(f"wireguard status={wg.get('status')!r} (expected 'VERIFIED')")
    if htb.get("status") != "VERIFIED":
        failures.append(f"htb_qos status={htb.get('status')!r} (expected 'VERIFIED')")

    shaped = htb.get("shaped") if isinstance(htb.get("shaped"), dict) else {}
    rtt_ms = shaped.get("rtt_ms") if isinstance(shaped.get("rtt_ms"), dict) else {}
    p95 = as_finite_number(rtt_ms.get("p95"))
    if p95 is None:
        failures.append("shaped control p95 latency is missing or non-numeric")
    elif p95 >= MAX_CONTROL_P95_MS:
        failures.append(f"shaped control p95 {p95} ms >= {MAX_CONTROL_P95_MS} ms limit")

    if not is_strict_true(teardown_ver.get("clean")):
        failures.append("teardown verification is not clean")
    if not is_strict_false(ni.get("interference_detected")):
        failures.append("non-interference check did not confirm interference_detected=False")

    if failures:
        return {
            "gate": 1,
            "name": "stage2_wg_and_htb_qos",
            "status": "FAIL",
            "reason": "; ".join(failures),
            "shaped_p95_ms": p95,
        }

    return {
        "gate": 1,
        "name": "stage2_wg_and_htb_qos",
        "status": "PASS",
        "reason": (
            f"Stage 2 WireGuard + HTB QoS verified (shaped p95={p95} ms "
            f"< {MAX_CONTROL_P95_MS} ms, clean teardown, zero interference)"
        ),
        "shaped_p95_ms": p95,
    }


def evaluate_gate_2(out_dir: Path) -> Dict[str, Any]:
    """Gate 2: 30-minute soak (RSS < 350 MB, 0 OOM, 0 netd resets, p95 < 100.0 ms)."""
    soak_name = Path(DEFAULT_SOAK_REPORT_PATH).name
    base = evaluate_soak_gate(
        out_dir,
        gate_number=2,
        gate_name="soak_30m_rss_and_netd_stability",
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

    route_resets = as_non_negative_int(soak.get("netd_route_resets"))
    qdisc_resets = as_non_negative_int(soak.get("netd_qdisc_resets"))
    total_resets = as_non_negative_int(soak.get("netd_total_resets"))
    if route_resets is None or qdisc_resets is None or total_resets is None:
        domain_failures.append("netd reset counters are missing or invalid in soak report")
    elif total_resets > MAX_NETD_RESETS or (route_resets + qdisc_resets) > MAX_NETD_RESETS:
        domain_failures.append(
            f"netd resets {max(total_resets, route_resets + qdisc_resets)} > allowed {MAX_NETD_RESETS}"
        )

    max_p95 = as_finite_number(soak.get("max_shaped_control_p95_ms"))
    if max_p95 is None:
        domain_failures.append("max_shaped_control_p95_ms is missing or non-numeric")
    elif max_p95 >= MAX_CONTROL_P95_MS:
        domain_failures.append(
            f"max shaped control p95 {max_p95} ms >= {MAX_CONTROL_P95_MS} ms limit"
        )

    if not is_strict_true(soak.get("teardown_clean")):
        domain_failures.append("soak teardown_clean is not True")
    if not is_strict_false(soak.get("interference_detected")):
        domain_failures.append("soak interference_detected is not False")

    result = dict(base)
    result["netd_total_resets"] = total_resets
    result["max_shaped_control_p95_ms"] = max_p95
    if domain_failures:
        result["status"] = "FAIL"
        result["reason"] = "; ".join(domain_failures)
    else:
        result["status"] = "PASS"
        result["reason"] = (
            f"{base['reason']}; 0 netd resets; max p95 {max_p95} ms < {MAX_CONTROL_P95_MS} ms"
        )
    return result


def evaluate_gate_3(out_dir: Path) -> Dict[str, Any]:
    """Gate 3: Cold reboot clean recovery verified."""
    if not REQUIRE_COLD_REBOOT:
        return {
            "gate": 3,
            "name": "cold_reboot_clean_recovery",
            "status": "PASS",
            "reason": "cold reboot recovery not required by criteria",
        }

    soak_res = load_json_with_status(out_dir / Path(DEFAULT_SOAK_REPORT_PATH).name)
    if soak_res.status == JSON_LOAD_OK and soak_res.data is not None:
        if is_strict_true(soak_res.data.get("cold_reboot_verified")):
            return {
                "gate": 3,
                "name": "cold_reboot_clean_recovery",
                "status": "PASS",
                "reason": "cold reboot clean recovery verified in latest_soak.json",
            }

    reboot_path = out_dir / "cold_reboot_recovery.json"
    reboot_res = load_json_with_status(reboot_path)
    if reboot_res.status == JSON_LOAD_MISSING:
        return {
            "gate": 3,
            "name": "cold_reboot_clean_recovery",
            "status": "PENDING",
            "reason": f"cold reboot clean recovery not verified (no {reboot_path})",
        }
    if reboot_res.status != JSON_LOAD_OK or reboot_res.data is None:
        return {
            "gate": 3,
            "name": "cold_reboot_clean_recovery",
            "status": "FAIL",
            "reason": reboot_res.reason or f"invalid {reboot_path}",
        }
    if reboot_res.data.get("status") == "PASS" and is_strict_true(
        reboot_res.data.get("clean_recovery")
    ):
        return {
            "gate": 3,
            "name": "cold_reboot_clean_recovery",
            "status": "PASS",
            "reason": f"cold reboot clean recovery verified in {reboot_path.name}",
        }
    return {
        "gate": 3,
        "name": "cold_reboot_clean_recovery",
        "status": "FAIL",
        "reason": f"cold reboot recovery artifact failed ({reboot_res.data.get('status')!r})",
    }


def evaluate_all_gates(out_dir: Path = Path(DEFAULT_RUNTIME_DIR)) -> Dict[str, Any]:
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
        description="Evaluate net_mesh_probe graduation gates (Gates 1-4).",
        banner="NET-MESH GATES",
        default_out_dir=Path(DEFAULT_RUNTIME_DIR),
        evaluate_fn=lambda args: evaluate_all_gates(args.out_dir),
        argv=argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
