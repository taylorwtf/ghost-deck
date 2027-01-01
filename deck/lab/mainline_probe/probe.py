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
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Sequence, Union

if __package__ in (None, ""):  # pragma: no cover - direct script execution
    _pkg_parent = os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    )
    if _pkg_parent not in sys.path:
        sys.path.append(_pkg_parent)
    from deck.lab.mainline_probe import (
        DEFAULT_LOG_BACKUPS,
        DEFAULT_LOG_MAX_BYTES,
        ENV_OPT_IN,
        FAIL_ARTIFACT_VALIDATION,
        FAIL_BUNDLE_WRITE_ERROR,
        FAIL_QMI_OBSERVATION_INVALID,
        LabInstanceLock,
        MODULE_NAME,
        RotatingJsonlWriter,
        STANDBY_OPT_IN_REQUIRED,
        STATUS_FAIL,
        STATUS_OK,
        STATUS_STANDBY,
        UnsafeFilePathError,
        lab_runtime_dir,
        write_json_atomic,
    )
    from deck.lab.mainline_probe.artifacts import validate_all_offline_artifacts
    from deck.lab.mainline_probe.feasibility_matrix import build_feasibility_matrix
    from deck.lab.mainline_probe.lte_parity_gate import (
        evaluate_lte_parity,
        load_qmi_observation_file,
    )
    from deck.lab.mainline_probe.ram_boot import (
        DEFAULT_MAX_DMESG_BYTES,
        DEFAULT_POLL_INTERVAL_S,
        DEFAULT_STAGE1_TIMEOUT_S,
        DEFAULT_STAGE2_TIMEOUT_S,
        DEFAULT_STAGE3_TIMEOUT_S,
        check_no_symlink_components,
        detect_fastboot_devices,
        run_ram_boot,
        run_verify_mainline_pipeline,
    )
    from deck.lab.runtime import ENV_RUNTIME_ROOT
else:
    from . import (
        DEFAULT_LOG_BACKUPS,
        DEFAULT_LOG_MAX_BYTES,
        ENV_OPT_IN,
        FAIL_ARTIFACT_VALIDATION,
        FAIL_BUNDLE_WRITE_ERROR,
        FAIL_QMI_OBSERVATION_INVALID,
        LabInstanceLock,
        MODULE_NAME,
        RotatingJsonlWriter,
        STANDBY_OPT_IN_REQUIRED,
        STATUS_FAIL,
        STATUS_OK,
        STATUS_STANDBY,
        UnsafeFilePathError,
        lab_runtime_dir,
        write_json_atomic,
    )
    from .artifacts import validate_all_offline_artifacts
    from .feasibility_matrix import build_feasibility_matrix
    from .lte_parity_gate import evaluate_lte_parity, load_qmi_observation_file
    from .ram_boot import (
        DEFAULT_MAX_DMESG_BYTES,
        DEFAULT_POLL_INTERVAL_S,
        DEFAULT_STAGE1_TIMEOUT_S,
        DEFAULT_STAGE2_TIMEOUT_S,
        DEFAULT_STAGE3_TIMEOUT_S,
        check_no_symlink_components,
        detect_fastboot_devices,
        run_ram_boot,
        run_verify_mainline_pipeline,
    )
    from ..runtime import ENV_RUNTIME_ROOT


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


def _is_writable_dir(path: Path) -> bool:
    return path.is_dir() and os.access(path, os.W_OK | os.X_OK)


def _is_default_runtime_writable(default_dir: Path) -> bool:
    """Return True when the nearest existing ancestor in /data/local/... is writable."""
    for candidate in (default_dir, default_dir.parent, default_dir.parent.parent):
        if candidate.exists():
            return _is_writable_dir(candidate)
    return False


def resolve_runtime_dir(
    runtime_dir: Optional[Union[str, os.PathLike[str]]] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> Path:
    """Resolve the mainline_probe runtime directory without creating it.

    Precedence:
    1. Explicit ``--runtime-dir`` (never falls back if unwritable).
    2. Explicit ``DECK_LAB_RUNTIME_ROOT`` (never falls back if unwritable).
    3. Default ``/data/local/lab/mainline_probe`` when ``/data/local/lab`` or
       ``/data/local`` exists and is writable (TB-X704V on-device default).
    4. Host fallback under ``tempfile.gettempdir()`` when no explicit root is
       configured and ``/data/local`` is unavailable.
    """
    if runtime_dir is not None:
        explicit = os.fspath(runtime_dir).strip()
        if explicit:
            return Path(explicit)

    source = os.environ if env is None else env
    if source.get(ENV_RUNTIME_ROOT, "").strip():
        return lab_runtime_dir(MODULE_NAME, create=False, env=source)

    default_dir = lab_runtime_dir(MODULE_NAME, create=False, env=source)
    if _is_default_runtime_writable(default_dir):
        return default_dir

    return Path(tempfile.gettempdir()) / "ghost_deck_lab" / MODULE_NAME


def execute_probe(
    action: str = "status",
    *,
    env: Optional[Mapping[str, str]] = None,
    runtime_dir: Optional[Union[str, os.PathLike[str]]] = None,
    image_path: Optional[str] = None,
    expected_sha256: Optional[str] = None,
    sha256_manifest: Optional[str] = None,
    lk2nd_image_path: Optional[str] = None,
    lk2nd_expected_sha256: Optional[str] = None,
    lk2nd_sha256_manifest: Optional[str] = None,
    kernel_image_path: Optional[str] = None,
    kernel_expected_sha256: Optional[str] = None,
    kernel_sha256_manifest: Optional[str] = None,
    serial: Optional[str] = None,
    fastboot_bin: str = "fastboot",
    adb_bin: str = "adb",
    serial_console_path: Optional[str] = None,
    bundle_out: Optional[Union[str, os.PathLike[str]]] = None,
    stage1_timeout_s: float = DEFAULT_STAGE1_TIMEOUT_S,
    stage2_timeout_s: float = DEFAULT_STAGE2_TIMEOUT_S,
    stage3_timeout_s: float = DEFAULT_STAGE3_TIMEOUT_S,
    poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
    max_dmesg_bytes: int = DEFAULT_MAX_DMESG_BYTES,
    dry_run: bool = False,
    qmi_observation_path: Optional[str] = None,
    allow_qmi_only_waiver: bool = False,
    dts_path: Optional[str] = None,
    panel_manifest_path: Optional[str] = None,
    runner: Optional[Callable[..., Any]] = None,
    serial_reader: Optional[Callable[[str, int], bytes]] = None,
    clock: Optional[Callable[[], float]] = None,
    sleep: Optional[Callable[[float], None]] = None,
) -> Dict[str, Any]:
    """Run one mainline_probe action with opt-in gating, flock, and bounded JSONL logging."""
    if not is_opt_in_enabled(env=env):
        return _standby_opt_in_payload(action)

    resolved_runtime_dir = resolve_runtime_dir(runtime_dir=runtime_dir, env=env)
    lock_path = resolved_runtime_dir / "mainline_probe.lock"
    log_path = resolved_runtime_dir / "mainline_probe.jsonl"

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
        elif action == "verify-mainline":
            bundle = run_verify_mainline_pipeline(
                lk2nd_image_path=lk2nd_image_path,
                lk2nd_expected_sha256=lk2nd_expected_sha256,
                lk2nd_manifest_path=lk2nd_sha256_manifest,
                kernel_image_path=kernel_image_path,
                kernel_expected_sha256=kernel_expected_sha256,
                kernel_manifest_path=kernel_sha256_manifest,
                manifest_path=sha256_manifest,
                serial=serial,
                fastboot_bin=fastboot_bin,
                adb_bin=adb_bin,
                serial_console_path=serial_console_path,
                dry_run=dry_run,
                stage1_timeout_s=stage1_timeout_s,
                stage2_timeout_s=stage2_timeout_s,
                stage3_timeout_s=stage3_timeout_s,
                poll_interval_s=poll_interval_s,
                max_dmesg_bytes=max_dmesg_bytes,
                runner=runner,
                serial_reader=serial_reader,
                clock=clock,
                sleep=sleep,
            )
            bundle["timestamp"] = ts
            target_bundle_path: Optional[Path] = None
            if bundle_out is not None and os.fspath(bundle_out).strip():
                target_bundle_path = Path(os.fspath(bundle_out).strip())
            elif not dry_run:
                target_bundle_path = resolved_runtime_dir / "verification_bundle.json"

            payload = {
                "module": MODULE_NAME,
                "action": action,
                "timestamp": ts,
                "status": bundle["status"],
                "reason": bundle["reason"],
                "runtime_dir": str(resolved_runtime_dir),
                "bundle_path": str(target_bundle_path) if target_bundle_path is not None else None,
                "verification_bundle": bundle,
            }
            if target_bundle_path is not None:
                try:
                    check_no_symlink_components(target_bundle_path)
                    write_json_atomic(target_bundle_path, bundle)
                except (UnsafeFilePathError, OSError, ValueError) as exc:
                    payload["status"] = STATUS_FAIL
                    payload["reason"] = FAIL_BUNDLE_WRITE_ERROR
                    payload["bundle_error"] = str(exc)
                    payload["detail"] = f"Failed to write verification bundle {target_bundle_path}: {exc}"
        elif action == "parity":
            obs = None
            obs_error: Optional[str] = None
            if qmi_observation_path:
                try:
                    obs = load_qmi_observation_file(Path(qmi_observation_path))
                except (OSError, ValueError, json.JSONDecodeError) as exc:
                    obs_error = str(exc)
            if obs_error is not None:
                payload = {
                    "module": MODULE_NAME,
                    "action": action,
                    "timestamp": ts,
                    "status": STATUS_FAIL,
                    "reason": FAIL_QMI_OBSERVATION_INVALID,
                    "detail": obs_error,
                    "error": obs_error,
                    "qmi_observation_path": str(qmi_observation_path),
                }
            else:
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
            obs_error = None
            if qmi_observation_path:
                try:
                    obs = load_qmi_observation_file(Path(qmi_observation_path))
                except (OSError, ValueError, json.JSONDecodeError) as exc:
                    obs_error = str(exc)
            if obs_error is not None:
                payload = {
                    "module": MODULE_NAME,
                    "action": "status",
                    "timestamp": ts,
                    "status": STATUS_FAIL,
                    "reason": FAIL_QMI_OBSERVATION_INVALID,
                    "detail": obs_error,
                    "error": obs_error,
                    "qmi_observation_path": str(qmi_observation_path),
                    "runtime_dir": str(resolved_runtime_dir),
                    "artifacts": artifacts,
                    "fastboot": fb_res,
                }
            else:
                parity_res = evaluate_lte_parity(
                    observation=obs,
                    allow_qmi_only_waiver=allow_qmi_only_waiver,
                )
                if not artifacts["valid"]:
                    overall_status = STATUS_FAIL
                    overall_reason = FAIL_ARTIFACT_VALIDATION
                elif fb_res["status"] == STATUS_FAIL:
                    overall_status = STATUS_FAIL
                    overall_reason = fb_res["reason"]
                elif parity_res["status"] == STATUS_FAIL:
                    overall_status = STATUS_FAIL
                    overall_reason = parity_res["reason"]
                elif fb_res["status"] != STATUS_OK:
                    overall_status = fb_res["status"]
                    overall_reason = fb_res["reason"]
                elif parity_res["status"] != STATUS_OK:
                    overall_status = parity_res["status"]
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
                    "runtime_dir": str(resolved_runtime_dir),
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
    runtime_dir_help = (
        "Override runtime directory for lock/JSONL state "
        "(takes precedence over DECK_LAB_RUNTIME_ROOT and host fallback)."
    )
    parser.add_argument("--runtime-dir", default=None, help=runtime_dir_help)
    sub = parser.add_subparsers(dest="command")

    p_status = sub.add_parser("status", help="Run offline readiness check (default).")
    p_status.add_argument("--runtime-dir", default=argparse.SUPPRESS, help=runtime_dir_help)
    p_status.add_argument("--fastboot-bin", default="fastboot")
    p_status.add_argument("--qmi-observation", default=None)
    p_status.add_argument("--allow-qmi-only-waiver", action="store_true")

    p_val = sub.add_parser("validate", help="Validate TB-X704V DTS draft and NT51021B manifest offline.")
    p_val.add_argument("--runtime-dir", default=argparse.SUPPRESS, help=runtime_dir_help)
    p_val.add_argument("--dts", default=None)
    p_val.add_argument("--panel-manifest", default=None)

    p_boot = sub.add_parser("ram-boot", help="Verify SHA-256 and RAM-boot an image via fastboot boot.")
    p_boot.add_argument("--runtime-dir", default=argparse.SUPPRESS, help=runtime_dir_help)
    p_boot.add_argument("--image", default=None, help="Path to local prebuilt lk2nd/kernel image.")
    p_boot.add_argument("--expected-sha256", default=None, help="Expected 64-hex SHA-256 digest.")
    p_boot.add_argument("--sha256-manifest", default=None, help="Local .sha256 manifest file.")
    p_boot.add_argument("--serial", default=None, help="Optional fastboot device serial.")
    p_boot.add_argument("--fastboot-bin", default="fastboot")
    p_boot.add_argument("--dry-run", action="store_true", help="Verify offline without running fastboot.")

    p_verify = sub.add_parser(
        "verify-mainline",
        help="Run stateful two-stage lk2nd + Linux 7.3.0 verification and LineageOS 18.1 rollback check.",
    )
    p_verify.add_argument("--runtime-dir", default=argparse.SUPPRESS, help=runtime_dir_help)
    p_verify.add_argument("--lk2nd-image", default=None, help="Path to stage-1 lk2nd-msm8953.img.")
    p_verify.add_argument("--lk2nd-sha256", default=None, help="Expected 64-hex SHA-256 for stage-1 lk2nd.")
    p_verify.add_argument(
        "--lk2nd-sha256-manifest",
        default=None,
        help="Local .sha256 manifest for stage-1 lk2nd image.",
    )
    p_verify.add_argument("--kernel-image", default=None, help="Path to stage-2 Linux 7.3.0 boot image.")
    p_verify.add_argument(
        "--kernel-sha256",
        default=None,
        help="Expected 64-hex SHA-256 for stage-2 Linux 7.3.0 image.",
    )
    p_verify.add_argument(
        "--kernel-sha256-manifest",
        default=None,
        help="Local .sha256 manifest for stage-2 Linux 7.3.0 image.",
    )
    p_verify.add_argument(
        "--sha256-manifest",
        default=None,
        help="Optional shared .sha256 manifest covering both stage-1 and stage-2 images.",
    )
    p_verify.add_argument("--serial", default=None, help="Target fastboot/adb device serial.")
    p_verify.add_argument("--fastboot-bin", default="fastboot")
    p_verify.add_argument("--adb-bin", default="adb")
    p_verify.add_argument(
        "--serial-console",
        default=None,
        help="Optional serial console device path for read-only stage-2 dmesg capture.",
    )
    p_verify.add_argument(
        "--bundle-out",
        default=None,
        help="Optional output path for structured JSON verification bundle.",
    )
    p_verify.add_argument(
        "--stage1-timeout",
        type=float,
        default=DEFAULT_STAGE1_TIMEOUT_S,
        help="Timeout (seconds) waiting for stage-1 lk2nd fastboot re-enumeration.",
    )
    p_verify.add_argument(
        "--stage2-timeout",
        type=float,
        default=DEFAULT_STAGE2_TIMEOUT_S,
        help="Timeout (seconds) waiting for stage-2 adb or serial console log capture.",
    )
    p_verify.add_argument(
        "--stage3-timeout",
        type=float,
        default=DEFAULT_STAGE3_TIMEOUT_S,
        help="Timeout (seconds) waiting for cold-reboot recovery to LineageOS 18.1.",
    )
    p_verify.add_argument(
        "--poll-interval",
        type=float,
        default=DEFAULT_POLL_INTERVAL_S,
        help="Polling interval (seconds) for USB/adb/serial readiness checks.",
    )
    p_verify.add_argument(
        "--max-dmesg-bytes",
        type=int,
        default=DEFAULT_MAX_DMESG_BYTES,
        help="Maximum bytes retained from stage-2 dmesg capture.",
    )
    p_verify.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate both images, checksums, and fastboot commands without invoking subprocesses.",
    )

    p_parity = sub.add_parser("parity", help="Evaluate mainline QMI vs /dev/diag LTE telemetry parity.")
    p_parity.add_argument("--runtime-dir", default=argparse.SUPPRESS, help=runtime_dir_help)
    p_parity.add_argument("--qmi-observation", default=None, help="Path to captured QMI/DIAG JSON.")
    p_parity.add_argument(
        "--allow-qmi-only-waiver",
        action="store_true",
        help="Explicit operator sign-off waiving 0xB0C0/0xB112 /dev/diag gap.",
    )

    p_matrix = sub.add_parser(
        "matrix", help="Print structured hardware feasibility matrix and graduation criteria."
    )
    p_matrix.add_argument("--runtime-dir", default=argparse.SUPPRESS, help=runtime_dir_help)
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
        runtime_dir=getattr(args, "runtime_dir", None),
        image_path=getattr(args, "image", None),
        expected_sha256=getattr(args, "expected_sha256", None),
        sha256_manifest=getattr(args, "sha256_manifest", None),
        lk2nd_image_path=getattr(args, "lk2nd_image", None),
        lk2nd_expected_sha256=getattr(args, "lk2nd_sha256", None),
        lk2nd_sha256_manifest=getattr(args, "lk2nd_sha256_manifest", None),
        kernel_image_path=getattr(args, "kernel_image", None),
        kernel_expected_sha256=getattr(args, "kernel_sha256", None),
        kernel_sha256_manifest=getattr(args, "kernel_sha256_manifest", None),
        serial=getattr(args, "serial", None),
        fastboot_bin=getattr(args, "fastboot_bin", "fastboot"),
        adb_bin=getattr(args, "adb_bin", "adb"),
        serial_console_path=getattr(args, "serial_console", None),
        bundle_out=getattr(args, "bundle_out", None),
        stage1_timeout_s=getattr(args, "stage1_timeout", DEFAULT_STAGE1_TIMEOUT_S),
        stage2_timeout_s=getattr(args, "stage2_timeout", DEFAULT_STAGE2_TIMEOUT_S),
        stage3_timeout_s=getattr(args, "stage3_timeout", DEFAULT_STAGE3_TIMEOUT_S),
        poll_interval_s=getattr(args, "poll_interval", DEFAULT_POLL_INTERVAL_S),
        max_dmesg_bytes=getattr(args, "max_dmesg_bytes", DEFAULT_MAX_DMESG_BYTES),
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
