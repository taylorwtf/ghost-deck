#!/usr/bin/env python3
"""Centralized Gate 1-4 graduation runner CLI for Ghost Deck moonshot lab modules.

Evaluates graduation readiness across all seven moonshot lab modules using a
declarative module registry and shared primitives from ``deck/lab/gates.py``:
- ``acoustic_probe``
- ``chronometer``
- ``optical_probe``
- ``rtl_sdr`` (delegates to ``deck/lab/rtl_sdr/gates.py``)
- ``sensor_probe``
- ``ultrasonic_modem``
- ``vault_sentinel`` (delegates to ``deck/lab/vault_sentinel/gates.py``)

Guardrails:
- OFFLINE-FIRST: Python 3 standard library only; zero outbound network calls.
- ZERO-MOCK: Never synthesizes passing artifacts; missing artifacts report
  ``PENDING`` and malformed/failing artifacts report ``FAIL``.
- PRODUCTION ISOLATION: Read-only evaluation of lab artifacts; zero changes to
  production daemons.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

if __package__ in (None, ""):
    sys.path.insert(
        0,
        str(Path(__file__).resolve().parent.parent.parent),
    )

from deck.lab.gates import (
    DEFAULT_MIN_SOAK_DURATION_SEC,
    DEFAULT_RSS_BUDGET_MB,
    assemble_gate_report,
    evaluate_soak_gate,
    is_strict_true,
)
from deck.lab.rtl_sdr import DEFAULT_OUT_DIR as RTL_SDR_DEFAULT_OUT_DIR
from deck.lab.rtl_sdr import gates as rtl_sdr_gates
from deck.lab.runtime import (
    JSON_LOAD_MISSING,
    JSON_LOAD_OK,
    lab_runtime_dir,
    load_json_with_status,
)
from deck.lab.vault_sentinel import DEFAULT_OUT_DIR as VAULT_SENTINEL_DEFAULT_OUT_DIR
from deck.lab.vault_sentinel import gates as vault_sentinel_gates
from deck.lab.chronometer import DEFAULT_OUT_DIR as CHRONOMETER_DEFAULT_OUT_DIR


DelegateEvaluator = Callable[..., Dict[str, Any]]


@dataclass(frozen=True)
class ModuleGateSpec:
    """Declarative specification of a moonshot module's Gate 1-4 artifacts."""

    name: str
    default_out_dir: Path
    preflight_report: str
    verification_report: str
    soak_report: str = "latest_soak.json"
    preflight_gate_name: str = "preflight_hardware_probe"
    verification_gate_name: str = "real_signal_verification"
    soak_gate_name: str = "soak_20m_rss_under_350mb"
    min_soak_duration_sec: float = DEFAULT_MIN_SOAK_DURATION_SEC
    rss_budget_mb: float = DEFAULT_RSS_BUDGET_MB
    max_production_restarts: Optional[int] = 0
    production_targets: Tuple[str, ...] = ()
    delegate: Optional[DelegateEvaluator] = None


MODULE_REGISTRY: Dict[str, ModuleGateSpec] = {
    "acoustic_probe": ModuleGateSpec(
        name="acoustic_probe",
        default_out_dir=lab_runtime_dir("acoustic_probe"),
        preflight_report="lab_acoustic.json",
        verification_report="verification_report.json",
        soak_report="latest_soak.json",
        preflight_gate_name="preflight_alsa_hf_probe",
        verification_gate_name="real_signal_acoustic_verification",
        soak_gate_name="soak_20m_rss_under_350mb",
        production_targets=(
            "deck/rf_collector.py",
            "deck/deck_server.py",
            "deck/index.html",
        ),
    ),
    "chronometer": ModuleGateSpec(
        name="chronometer",
        default_out_dir=CHRONOMETER_DEFAULT_OUT_DIR,
        preflight_report="capabilities.json",
        verification_report="verification_report.json",
        soak_report="latest_soak.json",
        preflight_gate_name="preflight_timekeeping_capabilities",
        verification_gate_name="real_signal_discipline_verification",
        soak_gate_name="soak_20m_rss_under_350mb",
        production_targets=(
            "deck/deck_supervisor.py",
            "deck/rf_collector.py",
            "deck/index.html",
        ),
    ),
    "optical_probe": ModuleGateSpec(
        name="optical_probe",
        default_out_dir=lab_runtime_dir("optical_probe"),
        preflight_report="capability_report.json",
        verification_report="verification_report.json",
        soak_report="latest_soak.json",
        preflight_gate_name="preflight_camera_capability",
        verification_gate_name="real_signal_witness_verification",
        soak_gate_name="soak_20m_rss_under_350mb",
        production_targets=(
            "deck/rf_collector.py",
            "deck/rf_watchdog.py",
            "boot/99-deck.sh",
            "deck/index.html",
        ),
    ),
    "rtl_sdr": ModuleGateSpec(
        name="rtl_sdr",
        default_out_dir=RTL_SDR_DEFAULT_OUT_DIR,
        preflight_report="latest_probe.json",
        verification_report="capture_*.jsonl",
        soak_report="latest_soak.json",
        preflight_gate_name="rtl_test_60s_stability",
        verification_gate_name="real_signal_offline_decode",
        soak_gate_name="soak_20m_rss_under_350mb",
        production_targets=(
            "deck/rf_collector.py:L204",
            "deck/index.html:L906",
            "deck/index.html:L1026",
            "deck/index.html:L1993",
            "deck/amap_es56.js (optional ADS-B tracks)",
        ),
        delegate=rtl_sdr_gates.evaluate_all_gates,
    ),
    "sensor_probe": ModuleGateSpec(
        name="sensor_probe",
        default_out_dir=lab_runtime_dir("sensor_probe"),
        preflight_report="probe_report.json",
        verification_report="verification_report.json",
        soak_report="latest_soak.json",
        preflight_gate_name="preflight_sensor_discovery",
        verification_gate_name="real_signal_fusion_verification",
        soak_gate_name="soak_20m_rss_under_350mb",
        production_targets=(
            "deck/rf_collector.py",
            "deck/deck_server.py",
            "boot/99-deck.sh",
            "deck/index.html",
        ),
    ),
    "ultrasonic_modem": ModuleGateSpec(
        name="ultrasonic_modem",
        default_out_dir=lab_runtime_dir("ultrasonic_modem"),
        preflight_report="hf_sweep_report.json",
        verification_report="verification_report.json",
        soak_report="latest_soak.json",
        preflight_gate_name="preflight_hf_sweep",
        verification_gate_name="real_signal_airgap_verification",
        soak_gate_name="soak_20m_rss_under_350mb",
        production_targets=(
            "deck/rf_collector.py",
            "deck/deck_server.py",
            "deck/talk_ptt.py",
        ),
    ),
    "vault_sentinel": ModuleGateSpec(
        name="vault_sentinel",
        default_out_dir=VAULT_SENTINEL_DEFAULT_OUT_DIR,
        preflight_report="latest_probe.json",
        verification_report="vault_ledger.jsonl",
        soak_report="latest_soak.json",
        preflight_gate_name="preflight_and_tamper_detection",
        verification_gate_name="offline_vault_verification",
        soak_gate_name="soak_20m_cpu_rss_teardown",
        production_targets=(
            "deck/lte_decode.py:L318-L330 (signed hash-chained ring_manifest sealing)",
            "deck/deck_server.py:L548-L626 (/api/vault & /api/verify signature + chain checks)",
            "deck/rf_watchdog.py (curated kernel tracepoint anomaly alerting)",
            "boot/99-deck.sh:L482-L540 (optional read-only /sys and debugfs mount)",
        ),
        delegate=vault_sentinel_gates.evaluate_all_gates,
    ),
}

MOONSHOT_MODULES: Tuple[str, ...] = tuple(sorted(MODULE_REGISTRY.keys()))

_PASS_STATUSES = frozenset({"PASS", "OK", "READY", "LIVE"})


def _is_standby_status(value: Any) -> bool:
    return isinstance(value, str) and value.upper().startswith("STANDBY")


def _evaluate_preflight_gate(spec: ModuleGateSpec, out_dir: Path) -> Dict[str, Any]:
    """Evaluate Gate 1 (preflight / capability report) for a registry module."""
    preflight_path = out_dir / spec.preflight_report
    load_res = load_json_with_status(preflight_path)
    if load_res.status == JSON_LOAD_MISSING:
        return {
            "gate": 1,
            "name": spec.preflight_gate_name,
            "status": "PENDING",
            "reason": f"no preflight report found at {preflight_path}",
            "artifact": str(preflight_path),
        }
    if load_res.status != JSON_LOAD_OK or load_res.data is None:
        return {
            "gate": 1,
            "name": spec.preflight_gate_name,
            "status": "FAIL",
            "reason": load_res.reason or f"invalid preflight report at {preflight_path}",
            "artifact": str(preflight_path),
        }

    data = load_res.data
    status = data.get("status")
    if data.get("standby") is True or _is_standby_status(status):
        reason_detail = data.get("reason") or status or "STANDBY"
        return {
            "gate": 1,
            "name": spec.preflight_gate_name,
            "status": "PENDING",
            "reason": f"preflight report is in standby ({reason_detail})",
            "artifact": str(preflight_path),
        }

    # Ultrasonic Stage 1 sweep format: verify Stage 1 sub-gates when present.
    stage1_gates = data.get("stage1_graduation_gates")
    if isinstance(stage1_gates, dict):
        passband_gate = stage1_gates.get("stage_1_passband_above_18khz")
        duplex_gate = stage1_gates.get("stage_1_duplex_characterization")
        pb_status = passband_gate.get("status") if isinstance(passband_gate, dict) else None
        dx_status = duplex_gate.get("status") if isinstance(duplex_gate, dict) else None
        if pb_status == "PASS" and dx_status == "PASS":
            return {
                "gate": 1,
                "name": spec.preflight_gate_name,
                "status": "PASS",
                "reason": "Stage 1 HF passband and duplex characterization passed",
                "artifact": str(preflight_path),
            }
        return {
            "gate": 1,
            "name": spec.preflight_gate_name,
            "status": "FAIL",
            "reason": (
                f"Stage 1 sweep gates failed "
                f"(passband={pb_status!r}, duplex={dx_status!r})"
            ),
            "artifact": str(preflight_path),
        }

    # Chronometer capabilities.json format: verify can_discipline when present.
    if spec.name == "chronometer" and "can_discipline" in data and status is None:
        if is_strict_true(data.get("can_discipline")):
            return {
                "gate": 1,
                "name": spec.preflight_gate_name,
                "status": "PASS",
                "reason": "chronometer capability probe confirmed clock discipline support",
                "artifact": str(preflight_path),
            }
        return {
            "gate": 1,
            "name": spec.preflight_gate_name,
            "status": "FAIL",
            "reason": (
                f"chronometer capability probe reported can_discipline="
                f"{data.get('can_discipline')!r}"
            ),
            "artifact": str(preflight_path),
        }

    # Sensor probe inventory format: verify at least one READY/LIVE sensor without enable failure.
    if spec.name == "sensor_probe" and isinstance(data.get("sensors"), dict) and status is None:
        sensors = data["sensors"]
        sensor_statuses = [
            s.get("status") for s in sensors.values() if isinstance(s, dict)
        ]
        if any(s == "STANDBY_ENABLE_FAILED" for s in sensor_statuses):
            return {
                "gate": 1,
                "name": spec.preflight_gate_name,
                "status": "FAIL",
                "reason": "sensor preflight reported STANDBY_ENABLE_FAILED",
                "artifact": str(preflight_path),
            }
        if any(s in _PASS_STATUSES for s in sensor_statuses):
            return {
                "gate": 1,
                "name": spec.preflight_gate_name,
                "status": "PASS",
                "reason": "sensor discovery preflight verified live/ready hardware sensors",
                "artifact": str(preflight_path),
            }
        if sensor_statuses and all(_is_standby_status(s) for s in sensor_statuses):
            return {
                "gate": 1,
                "name": spec.preflight_gate_name,
                "status": "PENDING",
                "reason": "sensor discovery preflight reported all sensors in standby",
                "artifact": str(preflight_path),
            }

    # Generic strict pass/fail check shared across preflight reports.
    if "passed" in data:
        if is_strict_true(data.get("passed")) and status not in ("FAIL", "ERROR"):
            return {
                "gate": 1,
                "name": spec.preflight_gate_name,
                "status": "PASS",
                "reason": f"preflight report passed ({preflight_path.name})",
                "artifact": str(preflight_path),
            }
        return {
            "gate": 1,
            "name": spec.preflight_gate_name,
            "status": "FAIL",
            "reason": (
                f"preflight report failed (passed={data.get('passed')!r}, "
                f"status={status!r})"
            ),
            "artifact": str(preflight_path),
        }

    if isinstance(status, str) and status.upper() in _PASS_STATUSES:
        return {
            "gate": 1,
            "name": spec.preflight_gate_name,
            "status": "PASS",
            "reason": f"preflight report status={status} ({preflight_path.name})",
            "artifact": str(preflight_path),
        }

    return {
        "gate": 1,
        "name": spec.preflight_gate_name,
        "status": "FAIL",
        "reason": f"preflight report did not pass (status={status!r})",
        "artifact": str(preflight_path),
    }


def _evaluate_verification_gate(spec: ModuleGateSpec, out_dir: Path) -> Dict[str, Any]:
    """Evaluate Gate 2 (real-signal offline verification report) for a registry module."""
    verify_path = out_dir / spec.verification_report
    load_res = load_json_with_status(verify_path)
    if load_res.status == JSON_LOAD_MISSING:
        return {
            "gate": 2,
            "name": spec.verification_gate_name,
            "status": "PENDING",
            "reason": f"no verification report found at {verify_path}",
            "artifact": str(verify_path),
        }
    if load_res.status != JSON_LOAD_OK or load_res.data is None:
        return {
            "gate": 2,
            "name": spec.verification_gate_name,
            "status": "FAIL",
            "reason": load_res.reason or f"invalid verification report at {verify_path}",
            "artifact": str(verify_path),
        }

    data = load_res.data
    status = data.get("status")
    if data.get("standby") is True or _is_standby_status(status):
        return {
            "gate": 2,
            "name": spec.verification_gate_name,
            "status": "PENDING",
            "reason": f"verification report is in standby ({status or 'STANDBY'})",
            "artifact": str(verify_path),
        }

    # ZERO-MOCK guardrail: reject any verification report flagging synthetic records.
    if data.get("synthetic") is True:
        return {
            "gate": 2,
            "name": spec.verification_gate_name,
            "status": "FAIL",
            "reason": "verification report flagged synthetic data",
            "artifact": str(verify_path),
        }
    raw_synthetic = data.get("synthetic_records")
    if raw_synthetic is not None and (
        isinstance(raw_synthetic, bool)
        or not isinstance(raw_synthetic, int)
        or raw_synthetic != 0
    ):
        return {
            "gate": 2,
            "name": spec.verification_gate_name,
            "status": "FAIL",
            "reason": f"verification report contains synthetic_records={raw_synthetic!r}",
            "artifact": str(verify_path),
        }

    if "passed" in data:
        if is_strict_true(data.get("passed")) and status not in ("FAIL", "ERROR"):
            return {
                "gate": 2,
                "name": spec.verification_gate_name,
                "status": "PASS",
                "reason": f"offline verification passed ({verify_path.name})",
                "artifact": str(verify_path),
            }
        return {
            "gate": 2,
            "name": spec.verification_gate_name,
            "status": "FAIL",
            "reason": (
                f"offline verification failed (passed={data.get('passed')!r}, "
                f"status={status!r})"
            ),
            "artifact": str(verify_path),
        }

    if isinstance(status, str) and status.upper() in ("PASS", "OK"):
        return {
            "gate": 2,
            "name": spec.verification_gate_name,
            "status": "PASS",
            "reason": f"offline verification status={status} ({verify_path.name})",
            "artifact": str(verify_path),
        }

    return {
        "gate": 2,
        "name": spec.verification_gate_name,
        "status": "FAIL",
        "reason": f"verification report missing passing status/passed field (status={status!r})",
        "artifact": str(verify_path),
    }


def resolve_module_out_dir(
    spec: ModuleGateSpec,
    *,
    out_dir: Optional[Union[str, Path]] = None,
    artifacts_root: Optional[Union[str, Path]] = None,
) -> Path:
    """Resolve the artifact directory for a module."""
    if out_dir is not None:
        return Path(out_dir)
    if artifacts_root is not None:
        return Path(artifacts_root) / spec.name
    return spec.default_out_dir


def evaluate_module(
    module_name: str,
    *,
    out_dir: Optional[Union[str, Path]] = None,
    artifacts_root: Optional[Union[str, Path]] = None,
    delegate_kwargs: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Evaluate Gates 1-4 for a single registered moonshot module."""
    if module_name not in MODULE_REGISTRY:
        valid = ", ".join(MOONSHOT_MODULES)
        raise KeyError(f"Unknown moonshot module {module_name!r}; expected one of: {valid}")

    spec = MODULE_REGISTRY[module_name]
    resolved_dir = resolve_module_out_dir(
        spec, out_dir=out_dir, artifacts_root=artifacts_root
    )
    artifact_paths = {
        "preflight": str(resolved_dir / spec.preflight_report),
        "verification": str(resolved_dir / spec.verification_report),
        "soak": str(resolved_dir / spec.soak_report),
    }

    if spec.delegate is not None:
        kwargs = dict(delegate_kwargs) if delegate_kwargs else {}
        report = spec.delegate(out_dir=resolved_dir, **kwargs)
        return {
            "module": spec.name,
            "delegated": True,
            "artifacts": artifact_paths,
            **report,
        }

    g1 = _evaluate_preflight_gate(spec, resolved_dir)
    g2 = _evaluate_verification_gate(spec, resolved_dir)
    g3 = evaluate_soak_gate(
        resolved_dir,
        gate_number=3,
        gate_name=spec.soak_gate_name,
        soak_filename=spec.soak_report,
        min_duration_sec=spec.min_soak_duration_sec,
        rss_budget_mb=spec.rss_budget_mb,
        use_nominal_duration=True,
        max_production_restarts=spec.max_production_restarts,
    )
    report = assemble_gate_report(
        resolved_dir,
        [g1, g2, g3],
        gate4_name="production_promotion",
        ready_reason=(
            f"Gates 1-3 passed for {spec.name}; eligible for production promotion"
        ),
        targets=spec.production_targets,
    )
    return {
        "module": spec.name,
        "delegated": False,
        "artifacts": artifact_paths,
        **report,
    }


def evaluate_all_modules(
    *,
    artifacts_root: Optional[Union[str, Path]] = None,
    out_dirs: Optional[Mapping[str, Union[str, Path]]] = None,
    delegate_kwargs_by_module: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    """Evaluate Gates 1-4 across all seven registered moonshot modules."""
    results: Dict[str, Dict[str, Any]] = {}
    for name in MOONSHOT_MODULES:
        mod_out_dir = out_dirs.get(name) if out_dirs else None
        mod_kwargs = (
            delegate_kwargs_by_module.get(name)
            if delegate_kwargs_by_module
            else None
        )
        results[name] = evaluate_module(
            name,
            out_dir=mod_out_dir,
            artifacts_root=artifacts_root,
            delegate_kwargs=mod_kwargs,
        )

    ready_count = sum(1 for r in results.values() if r.get("graduation_ready") is True)
    total_count = len(results)
    return {
        "graduation_ready": ready_count == total_count and total_count > 0,
        "total_modules": total_count,
        "ready_modules": ready_count,
        "blocked_modules": total_count - ready_count,
        "modules": results,
    }


def build_arg_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for the centralized graduation runner."""
    parser = argparse.ArgumentParser(
        description=(
            "Evaluate Gate 1-4 graduation readiness across Ghost Deck moonshot "
            "lab modules."
        ),
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--module",
        choices=list(MOONSHOT_MODULES),
        default=None,
        help="Evaluate a single moonshot module.",
    )
    mode.add_argument(
        "--all",
        action="store_true",
        help="Evaluate all seven moonshot modules.",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="Override artifact directory for --module.",
    )
    parser.add_argument(
        "--artifacts-root",
        type=Path,
        default=None,
        help=(
            "Override base artifact directory; resolves each module to "
            "<artifacts-root>/<module>."
        ),
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON summary.",
    )
    return parser


def _print_module_summary(result: Dict[str, Any]) -> None:
    banner = result["module"].upper()
    print(f"[{banner}] graduation_ready={result['graduation_ready']} out_dir={result['out_dir']}")
    for g in result["gates"]:
        print(f"  Gate {g['gate']} ({g['name']}): {g['status']} — {g['reason']}")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.module is None and not args.all:
        parser.error("specify --module <name> or --all")
    if args.all and args.out_dir is not None:
        parser.error("--out-dir can only be used with --module; use --artifacts-root with --all")

    if args.module is not None:
        result = evaluate_module(
            args.module,
            out_dir=args.out_dir,
            artifacts_root=args.artifacts_root,
        )
        if args.json:
            print(json.dumps(result, indent=2, sort_keys=True))
        else:
            _print_module_summary(result)
        return 0 if result["graduation_ready"] else 1

    summary = evaluate_all_modules(artifacts_root=args.artifacts_root)
    if args.json:
        print(json.dumps(summary, indent=2, sort_keys=True))
    else:
        print(
            f"[MOONSHOT GRADUATION] ready={summary['ready_modules']}/{summary['total_modules']} "
            f"graduation_ready={summary['graduation_ready']}"
        )
        for name in MOONSHOT_MODULES:
            _print_module_summary(summary["modules"][name])
    return 0 if summary["graduation_ready"] else 1


__all__ = [
    "MODULE_REGISTRY",
    "MOONSHOT_MODULES",
    "ModuleGateSpec",
    "build_arg_parser",
    "evaluate_all_modules",
    "evaluate_module",
    "main",
    "resolve_module_out_dir",
]


if __name__ == "__main__":
    raise SystemExit(main())
