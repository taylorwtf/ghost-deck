#!/usr/bin/env python3
"""Graduation gate evaluator for ``deck/lab/net_mesh_probe/``.

Evaluates recorded on-device artifacts against all thresholds in
``GRADUATION_CRITERIA``:
- Gate 1: Stage 2 WireGuard handshake + HTB QoS verification with shaped control
          API p95 < 100.0 ms, clean teardown, and zero non-interference regressions
- Gate 2: 30-minute soak (1800s) with combined RSS < 350 MB, 0 OOM events,
          0 Android ``netd`` route/qdisc resets, and shaped control p95 < 100.0 ms
- Gate 3: Operator-recorded cold-reboot clean recovery verification
- Gate 4: Production promotion readiness (BLOCKED until Gates 1-3 PASS)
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
from deck.lab.net_mesh_probe import (
    DEFAULT_REPORT_PATH,
    DEFAULT_RUNTIME_DIR,
    DEFAULT_SOAK_REPORT_PATH,
    GRADUATION_CRITERIA,
    RSS_BUDGET_MB,
)
from deck.lab.runtime import load_json_opt

MIN_SOAK_DURATION_SEC = float(GRADUATION_CRITERIA["soak_test_minutes"]) * 60.0  # type: ignore[arg-type]
MAX_NETD_RESETS = int(GRADUATION_CRITERIA["max_netd_route_or_qdisc_resets"])  # type: ignore[arg-type]
MAX_CONTROL_P95_MS = float(GRADUATION_CRITERIA["max_control_api_p95_ms_under_bulk_load"])  # type: ignore[arg-type]
REQUIRE_COLD_REBOOT = bool(GRADUATION_CRITERIA["require_cold_reboot_clean_recovery"])
TARGET_PRODUCTION_FILES: Sequence[str] = tuple(
    GRADUATION_CRITERIA["target_production_files"]  # type: ignore[arg-type]
)


def evaluate_gate_1(out_dir: Path) -> Dict[str, Any]:
    """Gate 1: Stage 2 WireGuard + HTB QoS verified with p95 < 100.0 ms."""
    report_path = out_dir / Path(DEFAULT_REPORT_PATH).name
    report = load_json_opt(report_path)
    if not report:
        return {
            "gate": 1,
            "name": "stage2_wireguard_and_htb_qos",
            "status": "PENDING",
            "reason": f"no probe report found at {report_path}",
        }

    stage2 = report.get("stage2") if isinstance(report.get("stage2"), dict) else {}
    wg = stage2.get("wireguard") if isinstance(stage2.get("wireguard"), dict) else {}
    htb = stage2.get("htb_qos") if isinstance(stage2.get("htb_qos"), dict) else {}
    shaped = htb.get("shaped") if isinstance(htb.get("shaped"), dict) else {}
    rtt = shaped.get("rtt_ms") if isinstance(shaped.get("rtt_ms"), dict) else {}
    p95 = rtt.get("p95")
    ni = report.get("non_interference") if isinstance(report.get("non_interference"), dict) else {}
    teardown = report.get("teardown") if isinstance(report.get("teardown"), dict) else {}
    td_clean = bool((teardown.get("verification") or {}).get("clean", False))

    failures: List[str] = []
    if not stage2.get("executed"):
        failures.append("stage2 not executed")
    if wg.get("status") != "VERIFIED":
        failures.append(f"wireguard status={wg.get('status')}")
    if htb.get("status") != "VERIFIED":
        failures.append(f"htb_qos status={htb.get('status')} ({htb.get('reason')})")
    if p95 is None:
        failures.append("missing shaped control p95 latency")
    elif float(p95) >= MAX_CONTROL_P95_MS:
        failures.append(f"shaped control p95 {p95} ms >= {MAX_CONTROL_P95_MS} ms")
    if ni.get("interference_detected"):
        failures.append("production non-interference regression detected")
    if not td_clean:
        failures.append("teardown verification not clean")

    if failures:
        return {
            "gate": 1,
            "name": "stage2_wireguard_and_htb_qos",
            "status": "FAIL",
            "reason": "; ".join(failures),
            "shaped_control_p95_ms": p95,
        }

    return {
        "gate": 1,
        "name": "stage2_wireguard_and_htb_qos",
        "status": "PASS",
        "reason": f"Stage 2 WG + HTB verified (control p95={p95} ms < {MAX_CONTROL_P95_MS} ms)",
        "shaped_control_p95_ms": p95,
    }


def evaluate_gate_2(out_dir: Path) -> Dict[str, Any]:
    """Gate 2: 30-minute soak with 0 netd resets, p95 < 100 ms, RSS < 350 MB, 0 OOM."""
    return evaluate_soak_gate(
        out_dir,
        gate_number=2,
        gate_name="soak_30m_netd_and_qos",
        soak_filename=Path(DEFAULT_SOAK_REPORT_PATH).name,
        min_duration_sec=MIN_SOAK_DURATION_SEC,
        rss_budget_mb=RSS_BUDGET_MB,
        use_nominal_duration=True,
        max_counters={"netd_route_or_qdisc_resets": MAX_NETD_RESETS},
        strict_max_metrics={"shaped_control_p95_ms": MAX_CONTROL_P95_MS},
    )


def evaluate_gate_3(
    out_dir: Path,
    *,
    cold_reboot_verified: bool = False,
) -> Dict[str, Any]:
    """Gate 3: Operator-verified cold-reboot clean recovery."""
    if not REQUIRE_COLD_REBOOT:
        return {
            "gate": 3,
            "name": "cold_reboot_clean_recovery",
            "status": "PASS",
            "reason": "cold reboot check not required",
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
            "name": "cold_reboot_clean_recovery",
            "status": "PASS",
            "reason": "operator-verified cold reboot clean recovery recorded",
        }

    if reboot_artifact and reboot_artifact.get("verified") is False:
        return {
            "gate": 3,
            "name": "cold_reboot_clean_recovery",
            "status": "FAIL",
            "reason": str(reboot_artifact.get("reason") or "cold reboot recovery failed"),
        }

    return {
        "gate": 3,
        "name": "cold_reboot_clean_recovery",
        "status": "PENDING",
        "reason": (
            f"operator cold-reboot verification required (record {out_dir / 'cold_reboot_verified.json'} "
            "or pass --cold-reboot-verified)"
        ),
    }


def evaluate_all_gates(
    out_dir: Path = Path(DEFAULT_RUNTIME_DIR),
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
        help="Operator attestation that cold-reboot clean recovery passed on TB-X704V.",
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    return run_gates_cli(
        description="Evaluate net_mesh_probe graduation gates (Gates 1-4).",
        banner="NET-MESH-LAB GATES",
        default_out_dir=Path(DEFAULT_RUNTIME_DIR),
        evaluate_fn=lambda args: evaluate_all_gates(
            args.out_dir,
            cold_reboot_verified=bool(args.cold_reboot_verified),
        ),
        extra_args_fn=_add_extra_args,
        argv=argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
