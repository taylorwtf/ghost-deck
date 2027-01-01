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
        FAIL_QMI_OBSERVATION_INVALID,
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
    from deck.lab.mainline_probe.dtb_panel_extractor import (
        DEFAULT_DEVICE_MODEL,
        extract_panel_manifest_from_dtb,
    )
    from deck.lab.mainline_probe.feasibility_matrix import build_feasibility_matrix
    from deck.lab.mainline_probe.lte_parity_gate import (
        evaluate_lte_parity,
        load_qmi_observation_file,
    )
    from deck.lab.mainline_probe.ram_boot import detect_fastboot_devices, run_ram_boot
    from deck.lab.runtime import ENV_RUNTIME_ROOT
else:
    from . import (
        DEFAULT_LOG_BACKUPS,
        DEFAULT_LOG_MAX_BYTES,
        ENV_OPT_IN,
        FAIL_ARTIFACT_VALIDATION,
        FAIL_QMI_OBSERVATION_INVALID,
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
    from .dtb_panel_extractor import (
        DEFAULT_DEVICE_MODEL,
        extract_panel_manifest_from_dtb,
    )
    from .feasibility_matrix import build_feasibility_matrix
    from .lte_parity_gate import evaluate_lte_parity, load_qmi_observation_file
    from .ram_boot import detect_fastboot_devices, run_ram_boot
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
    serial: Optional[str] = None,
    fastboot_bin: str = "fastboot",
    dry_run: bool = False,
    qmi_observation_path: Optional[str] = None,
    allow_qmi_only_waiver: bool = False,
    dts_path: Optional[str] = None,
    panel_manifest_path: Optional[str] = None,
    kernel_dts_dir: Optional[str] = None,
    dtb_path: Optional[str] = None,
    output_manifest_path: Optional[str] = None,
    device_model: str = DEFAULT_DEVICE_MODEL,
    panel_node: Optional[str] = None,
    cpp_bin: str = "cpp",
    dtc_bin: str = "dtc",
    runner: Optional[Callable[..., Any]] = None,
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
                kernel_dts_dir=kernel_dts_dir,
                cpp_bin=cpp_bin,
                dtc_bin=dtc_bin,
            )
            art_status = artifacts.get(
                "status", STATUS_OK if artifacts["valid"] else STATUS_FAIL
            )
            art_reason = artifacts.get(
                "reason", "OK" if artifacts["valid"] else FAIL_ARTIFACT_VALIDATION
            )
            if art_status == STATUS_FAIL:
                art_reason = FAIL_ARTIFACT_VALIDATION
            payload: Dict[str, Any] = {
                "module": MODULE_NAME,
                "action": action,
                "timestamp": ts,
                "status": art_status,
                "reason": art_reason,
                "artifacts": artifacts,
            }
        elif action == "extract-panel":
            if not dtb_path:
                payload = {
                    "module": MODULE_NAME,
                    "action": action,
                    "timestamp": ts,
                    "status": STATUS_FAIL,
                    "reason": "FAIL_DTB_MISSING",
                    "detail": "Missing required --dtb path for extract-panel.",
                }
            else:
                ext_res = extract_panel_manifest_from_dtb(
                    dtb_path,
                    template_manifest_path=panel_manifest_path,
                    output_path=output_manifest_path or panel_manifest_path,
                    device_model=device_model,
                    panel_node=panel_node,
                    dtc_bin=dtc_bin,
                )
                payload = {
                    "module": MODULE_NAME,
                    "action": action,
                    "timestamp": ts,
                    "status": ext_res["status"],
                    "reason": ext_res["reason"],
                    "extraction": ext_res,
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
                kernel_dts_dir=kernel_dts_dir,
                cpp_bin=cpp_bin,
                dtc_bin=dtc_bin,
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
                art_status = artifacts.get(
                    "status", STATUS_OK if artifacts["valid"] else STATUS_FAIL
                )
                if art_status == STATUS_FAIL:
                    overall_status = STATUS_FAIL
                    overall_reason = FAIL_ARTIFACT_VALIDATION
                elif fb_res["status"] == STATUS_FAIL:
                    overall_status = fb_res["status"]
                    overall_reason = fb_res["reason"]
                elif parity_res["status"] == STATUS_FAIL:
                    overall_status = parity_res["status"]
                    overall_reason = parity_res["reason"]
                elif fb_res["status"] != STATUS_OK:
                    overall_status = fb_res["status"]
                    overall_reason = fb_res["reason"]
                elif art_status == STATUS_STANDBY:
                    overall_status = STATUS_STANDBY
                    overall_reason = str(artifacts.get("reason") or "STANDBY_DTC_MISSING")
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
    p_status.add_argument("--kernel-dts-dir", default=None)

    p_val = sub.add_parser("validate", help="Validate TB-X704V DTS draft via cpp+dtc and NT51021B manifest.")
    p_val.add_argument("--runtime-dir", default=argparse.SUPPRESS, help=runtime_dir_help)
    p_val.add_argument("--dts", default=None)
    p_val.add_argument("--panel-manifest", default=None)
    p_val.add_argument(
        "--kernel-dts-dir",
        default=None,
        help="Optional Linux kernel DTS/include tree directory (defaults to vendored dts_stubs/).",
    )

    p_ext = sub.add_parser(
        "extract-panel",
        help="Decompile a downstream binary .dtb via dtc and update nt51021b_panel_manifest.json.",
    )
    p_ext.add_argument("--runtime-dir", default=argparse.SUPPRESS, help=runtime_dir_help)
    p_ext.add_argument("--dtb", required=True, help="Path to downstream binary .dtb file.")
    p_ext.add_argument("--panel-manifest", default=None, help="Template panel manifest JSON path.")
    p_ext.add_argument("--output", default=None, help="Destination path for updated panel manifest JSON.")
    p_ext.add_argument("--device-model", default=DEFAULT_DEVICE_MODEL)
    p_ext.add_argument("--panel-node", default=None, help="Optional MDSS panel node substring filter.")
    p_ext.add_argument("--dtc-bin", default="dtc", help="Path or binary name for dtc.")

    p_boot = sub.add_parser("ram-boot", help="Verify SHA-256 and RAM-boot an image via fastboot boot.")
    p_boot.add_argument("--runtime-dir", default=argparse.SUPPRESS, help=runtime_dir_help)
    p_boot.add_argument("--image", default=None, help="Path to local prebuilt lk2nd/kernel image.")
    p_boot.add_argument("--expected-sha256", default=None, help="Expected 64-hex SHA-256 digest.")
    p_boot.add_argument("--sha256-manifest", default=None, help="Local .sha256 manifest file.")
    p_boot.add_argument("--serial", default=None, help="Optional fastboot device serial.")
    p_boot.add_argument("--fastboot-bin", default="fastboot")
    p_boot.add_argument("--dry-run", action="store_true", help="Verify offline without running fastboot.")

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
        serial=getattr(args, "serial", None),
        fastboot_bin=getattr(args, "fastboot_bin", "fastboot"),
        dry_run=bool(getattr(args, "dry_run", False)),
        qmi_observation_path=getattr(args, "qmi_observation", None),
        allow_qmi_only_waiver=bool(getattr(args, "allow_qmi_only_waiver", False)),
        dts_path=getattr(args, "dts", None),
        panel_manifest_path=getattr(args, "panel_manifest", None),
        kernel_dts_dir=getattr(args, "kernel_dts_dir", None),
        dtb_path=getattr(args, "dtb", None),
        output_manifest_path=getattr(args, "output", None),
        device_model=getattr(args, "device_model", DEFAULT_DEVICE_MODEL),
        panel_node=getattr(args, "panel_node", None),
        dtc_bin=getattr(args, "dtc_bin", "dtc"),
    )

    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["status"] in (STATUS_OK, STATUS_STANDBY) else 1


if __name__ == "__main__":
    sys.exit(main())
