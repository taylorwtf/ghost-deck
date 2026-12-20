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
    from deck.lab.mainline_probe.feasibility_matrix import (
        build_feasibility_matrix,
        summarize_verification_readiness,
    )
    from deck.lab.mainline_probe.ledger import (
        load_verification_ledger,
        update_ledger_step,
    )
    from deck.lab.mainline_probe.lte_parity_gate import (
        evaluate_lte_parity,
        load_qmi_observation_file,
    )
    from deck.lab.mainline_probe.ram_boot import detect_fastboot_devices, run_ram_boot
    from deck.lab.mainline_probe.stages import run_boot_mainline, run_verify_rollback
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
    from .feasibility_matrix import (
        build_feasibility_matrix,
        summarize_verification_readiness,
    )
    from .ledger import load_verification_ledger, update_ledger_step
    from .lte_parity_gate import evaluate_lte_parity, load_qmi_observation_file
    from .ram_boot import detect_fastboot_devices, run_ram_boot
    from .stages import run_boot_mainline, run_verify_rollback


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
    adb_bin: str = "adb",
    serial_device: Optional[str] = None,
    transport: str = "auto",
    verify_banner: bool = False,
    poll_attempts: int = 5,
    poll_interval_s: float = 1.0,
    dry_run: bool = False,
    qmi_observation_path: Optional[str] = None,
    allow_qmi_only_waiver: bool = False,
    dts_path: Optional[str] = None,
    panel_manifest_path: Optional[str] = None,
    runner: Optional[Callable[..., Any]] = None,
    serial_reader: Optional[Callable[..., Any]] = None,
    sleep_fn: Optional[Callable[[float], None]] = None,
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
                verify_banner=verify_banner,
                poll_attempts=poll_attempts,
                poll_interval_s=poll_interval_s,
                runner=runner,
                sleep_fn=sleep_fn,
            )
            if not dry_run and boot_res.get("executed"):
                sha_info = boot_res.get("sha256") or {}
                banner_info = boot_res.get("lk2nd_banner") or {}
                step1_ready = bool(verify_banner and boot_res["status"] == STATUS_OK)
                step1_status = (
                    "VERIFIED"
                    if step1_ready
                    else ("IN_PROGRESS" if (not verify_banner and boot_res["status"] == STATUS_OK) else boot_res["status"])
                )
                update_ledger_step(
                    runtime_dir,
                    1,
                    name="lk2nd_ram_boot_banner",
                    status=step1_status,
                    ready=step1_ready,
                    reason=boot_res["reason"],
                    evidence={
                        "image_sha256": sha_info.get("actual_sha256"),
                        "serial": serial,
                        "banner_fields": banner_info.get("banner_fields", {}),
                        "lk2nd_detected": banner_info.get("lk2nd_detected", False),
                    },
                    updated_at=ts,
                )
            payload = {
                "module": MODULE_NAME,
                "action": action,
                "timestamp": ts,
                "status": boot_res["status"],
                "reason": boot_res["reason"],
                "ram_boot": boot_res,
            }
        elif action == "boot-mainline":
            stage2_res = run_boot_mainline(
                image_path=image_path,
                expected_sha256=expected_sha256,
                manifest_path=sha256_manifest,
                serial=serial,
                fastboot_bin=fastboot_bin,
                adb_bin=adb_bin,
                serial_device=serial_device,
                transport=transport,
                dry_run=dry_run,
                poll_attempts=poll_attempts,
                poll_interval_s=poll_interval_s,
                runner=runner,
                serial_reader=serial_reader,
                sleep_fn=sleep_fn,
            )
            if not dry_run and stage2_res.get("executed"):
                dmesg_scan = stage2_res.get("dmesg_scan") or {}
                boot_info = stage2_res.get("boot") or {}
                sha_info = boot_info.get("sha256") or {}
                step2_ready = bool(
                    stage2_res["status"] == STATUS_OK
                    and stage2_res.get("uname_r")
                    and dmesg_scan.get("all_signals_present")
                )
                step2_status = "VERIFIED" if step2_ready else stage2_res["status"]
                update_ledger_step(
                    runtime_dir,
                    2,
                    name="mainline_linux_dmesg",
                    status=step2_status,
                    ready=step2_ready,
                    reason=stage2_res["reason"],
                    evidence={
                        "image_sha256": sha_info.get("actual_sha256"),
                        "transport": stage2_res.get("transport"),
                        "uname_r": stage2_res.get("uname_r"),
                        "present_signals": dmesg_scan.get("present_signals", []),
                        "missing_signals": dmesg_scan.get("missing_signals", []),
                    },
                    updated_at=ts,
                )
            payload = {
                "module": MODULE_NAME,
                "action": action,
                "timestamp": ts,
                "status": stage2_res["status"],
                "reason": stage2_res["reason"],
                "boot_mainline": stage2_res,
            }
        elif action == "verify-rollback":
            stage3_res = run_verify_rollback(
                serial=serial,
                adb_bin=adb_bin,
                runner=runner,
            )
            if stage3_res["status"] in (STATUS_OK, STATUS_FAIL):
                step3_ready = bool(stage3_res.get("verified"))
                update_ledger_step(
                    runtime_dir,
                    3,
                    name="cold_reboot_lineageos_recovery",
                    status="VERIFIED" if step3_ready else stage3_res["status"],
                    ready=step3_ready,
                    reason=stage3_res["reason"],
                    evidence={
                        "serial": serial,
                        "uname_r": (stage3_res.get("checks", {}).get("uname_r") or {}).get("value"),
                        "failed_checks": stage3_res.get("failed_checks", []),
                    },
                    updated_at=ts,
                )
            payload = {
                "module": MODULE_NAME,
                "action": action,
                "timestamp": ts,
                "status": stage3_res["status"],
                "reason": stage3_res["reason"],
                "verify_rollback": stage3_res,
            }
        elif action == "parity":
            obs = None
            if qmi_observation_path:
                obs = load_qmi_observation_file(Path(qmi_observation_path))
            parity_res = evaluate_lte_parity(
                observation=obs,
                allow_qmi_only_waiver=allow_qmi_only_waiver,
            )
            if obs is not None:
                step4_ready = bool(parity_res.get("graduation_allowed"))
                update_ledger_step(
                    runtime_dir,
                    4,
                    name="lte_parity_report",
                    status="VERIFIED" if step4_ready else parity_res["status"],
                    ready=step4_ready,
                    reason=parity_res["reason"],
                    evidence={
                        "verdict": parity_res.get("verdict"),
                        "present_qmi_fields": parity_res.get("present_qmi_fields", []),
                        "missing_diag_frames": parity_res.get("missing_diag_frames", []),
                    },
                    updated_at=ts,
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
            ledger = load_verification_ledger(runtime_dir)
            payload = {
                "module": MODULE_NAME,
                "action": action,
                "timestamp": ts,
                "status": STATUS_OK,
                "reason": "OK",
                "matrix": build_feasibility_matrix(ledger=ledger),
            }
        else:
            # Default "status": offline artifact validation + fastboot/device readiness + parity readiness + ledger
            artifacts = validate_all_offline_artifacts(
                dts_path=dts_path,
                manifest_path=panel_manifest_path,
            )
            fb_res = detect_fastboot_devices(
                serial=serial,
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
            ledger = load_verification_ledger(runtime_dir)
            matrix = build_feasibility_matrix(ledger=ledger)
            readiness = summarize_verification_readiness(ledger)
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
                "verification_readiness": readiness,
                "matrix_summary": {
                    "verified_facts_count": len(matrix["verified_facts"]),
                    "unverified_capabilities_count": len(matrix["unverified_capabilities"]),
                    "ready_steps_count": readiness["ready_count"],
                    "total_steps_count": readiness["total_steps"],
                },
            }

        writer.append(
            {
                "timestamp": payload["timestamp"],
                "action": payload["action"],
                "status": payload["status"],
                "reason": payload["reason"],
            }
        )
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
    p_status.add_argument("--serial", default=None, help="Optional fastboot device serial.")
    p_status.add_argument("--fastboot-bin", default="fastboot")
    p_status.add_argument("--qmi-observation", default=None)
    p_status.add_argument("--allow-qmi-only-waiver", action="store_true")

    p_val = sub.add_parser("validate", help="Validate TB-X704V DTS draft and NT51021B manifest offline.")
    p_val.add_argument("--dts", default=None)
    p_val.add_argument("--panel-manifest", default=None)

    p_boot = sub.add_parser("ram-boot", help="Stage 1: Verify SHA-256 and RAM-boot an image via fastboot boot.")
    p_boot.add_argument("--image", default=None, help="Path to local prebuilt lk2nd/kernel image.")
    p_boot.add_argument("--expected-sha256", default=None, help="Expected 64-hex SHA-256 digest.")
    p_boot.add_argument("--sha256-manifest", default=None, help="Local .sha256 manifest file.")
    p_boot.add_argument("--serial", default=None, help="Optional fastboot device serial.")
    p_boot.add_argument("--fastboot-bin", default="fastboot")
    p_boot.add_argument("--dry-run", action="store_true", help="Verify offline without running fastboot.")
    p_boot.add_argument(
        "--verify-banner",
        action="store_true",
        help="Poll fastboot re-enumeration and capture lk2nd banner fields via fastboot getvar.",
    )
    p_boot.add_argument("--poll-attempts", type=int, default=5, help="Max re-enumeration poll attempts.")
    p_boot.add_argument("--poll-interval-s", type=float, default=1.0, help="Seconds between poll attempts.")

    p_mainline = sub.add_parser(
        "boot-mainline",
        help="Stage 2: Verify SHA-256, RAM-boot Linux 7.3.0, and capture uname -r and dmesg.",
    )
    p_mainline.add_argument("--image", default=None, help="Path to local stage-2 Linux 7.3.0 boot image.")
    p_mainline.add_argument("--expected-sha256", default=None, help="Expected 64-hex SHA-256 digest.")
    p_mainline.add_argument("--sha256-manifest", default=None, help="Local .sha256 manifest file.")
    p_mainline.add_argument("--serial", default=None, help="Optional fastboot/adb device serial.")
    p_mainline.add_argument("--fastboot-bin", default="fastboot")
    p_mainline.add_argument("--adb-bin", default="adb")
    p_mainline.add_argument("--serial-device", default=None, help="Optional host serial console path (e.g. /dev/ttyUSB0).")
    p_mainline.add_argument(
        "--transport",
        choices=("auto", "adb", "serial"),
        default="auto",
        help="Read-only log capture transport (default: auto).",
    )
    p_mainline.add_argument("--dry-run", action="store_true", help="Verify offline without running fastboot.")
    p_mainline.add_argument("--poll-attempts", type=int, default=5, help="Max adb attach poll attempts.")
    p_mainline.add_argument("--poll-interval-s", type=float, default=1.0, help="Seconds between poll attempts.")

    p_rollback = sub.add_parser(
        "verify-rollback",
        help="Stage 3: Verify cold-reboot recovery to LineageOS 18.1 via read-only adb checks.",
    )
    p_rollback.add_argument("--serial", default=None, help="Optional adb device serial.")
    p_rollback.add_argument("--adb-bin", default="adb")

    p_parity = sub.add_parser("parity", help="Stage 4: Evaluate mainline QMI vs /dev/diag LTE telemetry parity.")
    p_parity.add_argument("--qmi-observation", default=None, help="Path to captured QMI/DIAG JSON.")
    p_parity.add_argument(
        "--allow-qmi-only-waiver",
        action="store_true",
        help="Explicit operator sign-off waiving 0xB0C0/0xB112 /dev/diag gap.",
    )

    sub.add_parser("matrix", help="Print structured hardware feasibility matrix and graduation criteria.")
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
        adb_bin=getattr(args, "adb_bin", "adb"),
        serial_device=getattr(args, "serial_device", None),
        transport=getattr(args, "transport", "auto"),
        verify_banner=bool(getattr(args, "verify_banner", False)),
        poll_attempts=int(getattr(args, "poll_attempts", 5)),
        poll_interval_s=float(getattr(args, "poll_interval_s", 1.0)),
        dry_run=bool(getattr(args, "dry_run", False)),
        qmi_observation_path=getattr(args, "qmi_observation", None),
        allow_qmi_only_waiver=bool(getattr(args, "allow_qmi_only_waiver", False)),
        dts_path=getattr(args, "dts", None),
        panel_manifest_path=getattr(args, "panel_manifest", None),
    )

    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["status"] in (STATUS_OK, STATUS_STANDBY) else 1


if __name__ == "__main__":
    sys.exit(main())
