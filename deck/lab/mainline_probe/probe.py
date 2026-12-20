"""CLI orchestrator for ``deck/lab/mainline_probe/``.

Gated behind ``DECK_LAB_MAINLINE_PROBE=1``. Uses ``LabInstanceLock``,
``RotatingJsonlWriter``, and ``lab_runtime_dir`` from ``deck/lab/runtime.py``.
Running without ``DECK_LAB_MAINLINE_PROBE=1`` exits cleanly with ``STANDBY``
and zero filesystem or subprocess side effects.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Sequence

if __package__ in (None, ""):  # pragma: no cover - direct script execution
    _pkg_parent = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    if _pkg_parent not in sys.path:
        sys.path.append(_pkg_parent)
    from deck.lab.mainline_probe import (
        DEFAULT_LOG_BACKUPS,
        DEFAULT_LOG_MAX_BYTES,
        ENV_OPT_IN,
        FAIL_ARTIFACT_VALIDATION,
        LabInstanceLock,
        MODULE_NAME,
        RotatingJsonlWriter,
        STANDBY_OPT_IN_REQUIRED,
        STATUS_FAIL,
        STATUS_OK,
        STATUS_STANDBY,
        lab_runtime_dir,
    )
    from deck.lab.mainline_probe.artifacts import validate_all_offline_artifacts
    from deck.lab.mainline_probe.boot_verify import evaluate_graduation_gates
    from deck.lab.mainline_probe.dtb_ingest import ingest_downstream_dts
    from deck.lab.mainline_probe.feasibility_matrix import build_feasibility_matrix
    from deck.lab.mainline_probe.lte_parity_gate import (
        evaluate_lte_parity,
        load_qmi_observation_file,
    )
    from deck.lab.mainline_probe.ram_boot import detect_fastboot_devices, run_ram_boot
else:
    from . import (
        DEFAULT_LOG_BACKUPS,
        DEFAULT_LOG_MAX_BYTES,
        ENV_OPT_IN,
        FAIL_ARTIFACT_VALIDATION,
        LabInstanceLock,
        MODULE_NAME,
        RotatingJsonlWriter,
        STANDBY_OPT_IN_REQUIRED,
        STATUS_FAIL,
        STATUS_OK,
        STATUS_STANDBY,
        lab_runtime_dir,
    )
    from .artifacts import validate_all_offline_artifacts
    from .boot_verify import evaluate_graduation_gates
    from .dtb_ingest import ingest_downstream_dts
    from .feasibility_matrix import build_feasibility_matrix
    from .lte_parity_gate import evaluate_lte_parity, load_qmi_observation_file
    from .ram_boot import detect_fastboot_devices, run_ram_boot


def _utc_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def is_opt_in_enabled(env: Optional[Mapping[str, str]] = None) -> bool:
    """Return True only when ``DECK_LAB_MAINLINE_PROBE`` is explicitly ``"1"``."""
    source = os.environ if env is None else env
    return source.get(ENV_OPT_IN, "").strip() == "1"


def _standby_opt_in_payload(action: str) -> Dict[str, Any]:
    return {
        "module": MODULE_NAME,
        "action": action,
        "timestamp": _utc_iso(),
        "status": STATUS_STANDBY,
        "reason": STANDBY_OPT_IN_REQUIRED,
        "detail": (
            f"Opt-in required: set {ENV_OPT_IN}=1 to run mainline_probe "
            "(exiting cleanly with zero side effects)."
        ),
    }


def execute_probe(
    action: str = "status",
    *,
    env: Optional[Mapping[str, str]] = None,
    image_path: Optional[str] = None,
    expected_sha256: Optional[str] = None,
    sha256_manifest: Optional[str] = None,
    serial: Optional[str] = None,
    fastboot_bin: str = "fastboot",
    dry_run: bool = False,
    qmi_observation_path: Optional[str] = None,
    allow_qmi_only_waiver: bool = False,
    dts_path: Optional[str] = None,
    panel_manifest_path: Optional[str] = None,
    dts_dump_path: Optional[str] = None,
    output_path: Optional[str] = None,
    lk2nd_log_path: Optional[str] = None,
    dmesg_log_path: Optional[str] = None,
    recovery_json_path: Optional[str] = None,
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Run one mainline_probe action with opt-in gating, flock, and bounded JSONL logging."""
    if not is_opt_in_enabled(env=env):
        return _standby_opt_in_payload(action)

    runtime_dir = lab_runtime_dir(MODULE_NAME, create=True, env=env)
    lock_path = runtime_dir / "mainline_probe.lock"
    log_path = runtime_dir / "mainline_probe.jsonl"

    lock = LabInstanceLock(lock_path)
    lock_res = lock.try_acquire()
    if not lock_res.acquired:
        return {
            "module": MODULE_NAME,
            "action": action,
            "timestamp": _utc_iso(),
            "status": STATUS_STANDBY,
            "reason": lock_res.reason,
            "lock": lock_res.to_dict(),
            "detail": f"Lock unavailable for {MODULE_NAME}: {lock_res.reason}",
        }

    writer = RotatingJsonlWriter(
        log_path,
        max_total_bytes=DEFAULT_LOG_MAX_BYTES,
        backup_count=DEFAULT_LOG_BACKUPS,
    )

    try:
        ts = _utc_iso()
        if action == "validate":
            artifacts = validate_all_offline_artifacts(
                dts_path=dts_path,
                manifest_path=panel_manifest_path,
            )
            payload: Dict[str, Any] = {
                "module": MODULE_NAME,
                "action": action,
                "timestamp": ts,
                "status": STATUS_OK if artifacts["valid"] else STATUS_FAIL,
                "reason": "OK" if artifacts["valid"] else FAIL_ARTIFACT_VALIDATION,
                "artifacts": artifacts,
            }
        elif action == "ram-boot":
            boot_res = run_ram_boot(
                image_path=image_path,
                expected_sha256=expected_sha256,
                manifest_path=sha256_manifest,
                serial=serial,
                fastboot_bin=fastboot_bin,
                dry_run=dry_run,
                runner=runner,
            )
            payload = {
                "module": MODULE_NAME,
                "action": action,
                "timestamp": ts,
                "status": boot_res["status"],
                "reason": boot_res["reason"],
                "ram_boot": boot_res,
            }
        elif action == "parity":
            obs = None
            if qmi_observation_path:
                obs = load_qmi_observation_file(Path(qmi_observation_path))
            parity_res = evaluate_lte_parity(
                observation=obs,
                allow_qmi_only_waiver=allow_qmi_only_waiver,
            )
            payload = {
                "module": MODULE_NAME,
                "action": action,
                "timestamp": ts,
                "status": parity_res["status"],
                "reason": parity_res["reason"],
                "parity": parity_res,
            }
        elif action == "matrix":
            payload = {
                "module": MODULE_NAME,
                "action": action,
                "timestamp": ts,
                "status": STATUS_OK,
                "reason": "OK",
                "matrix": build_feasibility_matrix(),
            }
        elif action == "ingest-dtb":
            ingest_res = ingest_downstream_dts(
                dts_dump_path=dts_dump_path,
                panel_manifest_path=panel_manifest_path,
                output_path=output_path,
            )
            payload = {
                "module": MODULE_NAME,
                "action": action,
                "timestamp": ts,
                "status": ingest_res["status"],
                "reason": ingest_res["reason"],
                "complete": bool(ingest_res.get("complete", False)),
                "dtb_ingest": ingest_res,
            }
        elif action == "verify-boot":
            verify_res = evaluate_graduation_gates(
                lk2nd_log_path=lk2nd_log_path,
                dmesg_log_path=dmesg_log_path,
                recovery_json_path=recovery_json_path,
                qmi_observation_path=qmi_observation_path,
                allow_qmi_only_waiver=allow_qmi_only_waiver,
            )
            payload = {
                "module": MODULE_NAME,
                "action": action,
                "timestamp": ts,
                "status": verify_res["status"],
                "reason": verify_res["reason"],
                "graduation_ready": verify_res["graduation_ready"],
                "missing_gates": verify_res["missing_gates"],
                "missing_gate_details": verify_res["missing_gate_details"],
                "boot_verify": verify_res,
            }
        else:
            # Default "status": offline artifact validation + fastboot/device readiness + parity readiness
            artifacts = validate_all_offline_artifacts(
                dts_path=dts_path,
                manifest_path=panel_manifest_path,
            )
            fb_res = detect_fastboot_devices(
                fastboot_bin=fastboot_bin,
                runner=runner,
            )
            obs = None
            if qmi_observation_path:
                obs = load_qmi_observation_file(Path(qmi_observation_path))
            parity_res = evaluate_lte_parity(
                observation=obs,
                allow_qmi_only_waiver=allow_qmi_only_waiver,
            )
            if not artifacts["valid"]:
                overall_status = STATUS_FAIL
                overall_reason = FAIL_ARTIFACT_VALIDATION
            elif fb_res["status"] != STATUS_OK:
                overall_status = STATUS_STANDBY
                overall_reason = fb_res["reason"]
            elif parity_res["status"] == STATUS_STANDBY:
                overall_status = STATUS_STANDBY
                overall_reason = parity_res["reason"]
            else:
                overall_status = STATUS_OK
                overall_reason = "OK"

            payload = {
                "module": MODULE_NAME,
                "action": "status",
                "timestamp": ts,
                "status": overall_status,
                "reason": overall_reason,
                "runtime_dir": str(runtime_dir),
                "artifacts": artifacts,
                "fastboot": fb_res,
                "parity": parity_res,
                "matrix_summary": {
                    "verified_facts_count": len(build_feasibility_matrix()["verified_facts"]),
                    "unverified_capabilities_count": len(
                        build_feasibility_matrix()["unverified_capabilities"]
                    ),
                },
            }

        log_record: Dict[str, Any] = {
            "timestamp": payload["timestamp"],
            "action": payload["action"],
            "status": payload["status"],
            "reason": payload["reason"],
        }
        if action == "ingest-dtb":
            log_record["complete"] = payload.get("complete", False)
            prov = (payload.get("dtb_ingest") or {}).get("extraction_provenance")
            if isinstance(prov, dict) and prov.get("source_sha256"):
                log_record["source_sha256"] = prov["source_sha256"]
        elif action == "verify-boot":
            log_record["graduation_ready"] = payload.get("graduation_ready", False)
            log_record["missing_gates"] = payload.get("missing_gates", [])
        writer.append(log_record)
        return payload
    finally:
        lock.release()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m deck.lab.mainline_probe",
        description=(
            "Isolated lk2nd RAM-boot probe, TB-X704V mainline DTS validator, "
            "and LTE QMI vs /dev/diag parity gate (requires DECK_LAB_MAINLINE_PROBE=1)."
        ),
    )
    sub = parser.add_subparsers(dest="command")

    p_status = sub.add_parser("status", help="Run offline readiness check (default).")
    p_status.add_argument("--fastboot-bin", default="fastboot")
    p_status.add_argument("--qmi-observation", default=None)
    p_status.add_argument("--allow-qmi-only-waiver", action="store_true")

    p_val = sub.add_parser("validate", help="Validate TB-X704V DTS draft and NT51021B manifest offline.")
    p_val.add_argument("--dts", default=None)
    p_val.add_argument("--panel-manifest", default=None)

    p_boot = sub.add_parser("ram-boot", help="Verify SHA-256 and RAM-boot an image via fastboot boot.")
    p_boot.add_argument("--image", default=None, help="Path to local prebuilt lk2nd/kernel image.")
    p_boot.add_argument("--expected-sha256", default=None, help="Expected 64-hex SHA-256 digest.")
    p_boot.add_argument("--sha256-manifest", default=None, help="Local .sha256 manifest file.")
    p_boot.add_argument("--serial", default=None, help="Optional fastboot device serial.")
    p_boot.add_argument("--fastboot-bin", default="fastboot")
    p_boot.add_argument("--dry-run", action="store_true", help="Verify offline without running fastboot.")

    p_parity = sub.add_parser("parity", help="Evaluate mainline QMI vs /dev/diag LTE telemetry parity.")
    p_parity.add_argument("--qmi-observation", default=None, help="Path to captured QMI/DIAG JSON.")
    p_parity.add_argument(
        "--allow-qmi-only-waiver",
        action="store_true",
        help="Explicit operator sign-off waiving 0xB0C0/0xB112 /dev/diag gap.",
    )

    sub.add_parser("matrix", help="Print structured hardware feasibility matrix and graduation criteria.")

    p_ingest = sub.add_parser(
        "ingest-dtb",
        help="Parse a dtc-dumped downstream DTS file to extract NT51021B timings, DCS commands, and GPIOs.",
    )
    p_ingest.add_argument("--dts-dump", default=None, help="Path to dtc-dumped downstream TB-X704V DTS file.")
    p_ingest.add_argument("--panel-manifest", default=None, help="Optional base NT51021B manifest JSON path.")
    p_ingest.add_argument("--output", default=None, help="Optional output path to write updated manifest JSON.")

    p_verify = sub.add_parser(
        "verify-boot",
        help="Evaluate captured lk2nd, dmesg, LineageOS recovery, and LTE parity evidence against graduation gates.",
    )
    p_verify.add_argument("--lk2nd-log", default=None, help="Path to captured lk2nd USB/serial banner log.")
    p_verify.add_argument("--dmesg-log", default=None, help="Path to captured Linux 7.3.0 uname/dmesg log.")
    p_verify.add_argument("--recovery-json", default=None, help="Path to LineageOS 18.1 cold-reboot recovery JSON.")
    p_verify.add_argument("--qmi-observation", default=None, help="Path to captured mainline QMI/DIAG JSON.")
    p_verify.add_argument(
        "--allow-qmi-only-waiver",
        action="store_true",
        help="Explicit operator sign-off waiving 0xB0C0/0xB112 /dev/diag gap for Step 4.",
    )
    return parser


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    cmd = args.command or "status"

    result = execute_probe(
        action=cmd,
        env=env,
        image_path=getattr(args, "image", None),
        expected_sha256=getattr(args, "expected_sha256", None),
        sha256_manifest=getattr(args, "sha256_manifest", None),
        serial=getattr(args, "serial", None),
        fastboot_bin=getattr(args, "fastboot_bin", "fastboot"),
        dry_run=bool(getattr(args, "dry_run", False)),
        qmi_observation_path=getattr(args, "qmi_observation", None),
        allow_qmi_only_waiver=bool(getattr(args, "allow_qmi_only_waiver", False)),
        dts_path=getattr(args, "dts", None),
        panel_manifest_path=getattr(args, "panel_manifest", None),
        dts_dump_path=getattr(args, "dts_dump", None),
        output_path=getattr(args, "output", None),
        lk2nd_log_path=getattr(args, "lk2nd_log", None),
        dmesg_log_path=getattr(args, "dmesg_log", None),
        recovery_json_path=getattr(args, "recovery_json", None),
    )

    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["status"] in (STATUS_OK, STATUS_STANDBY) else 1


if __name__ == "__main__":
    sys.exit(main())
