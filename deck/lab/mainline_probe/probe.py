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
    from deck.lab.mainline_probe.dtb_extractor import extract_from_downstream_dts
    from deck.lab.mainline_probe.feasibility_matrix import build_feasibility_matrix
    from deck.lab.mainline_probe.firmware_staging import check_a506_zap_staging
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
    from .dtb_extractor import extract_from_downstream_dts
    from .feasibility_matrix import build_feasibility_matrix
    from .firmware_staging import check_a506_zap_staging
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
    downstream_input_path: Optional[str] = None,
    output_manifest_path: Optional[str] = None,
    panel_node_filter: Optional[str] = None,
    split_dir: Optional[str] = None,
    squashed_dir: Optional[str] = None,
    dtc_bin: str = "dtc",
    pil_squasher_bin: str = "pil-squasher",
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
        elif action == "extract":
            if not downstream_input_path:
                payload = {
                    "module": MODULE_NAME,
                    "action": action,
                    "timestamp": ts,
                    "status": STATUS_FAIL,
                    "reason": "FAIL_EXTRACTION_ERROR",
                    "detail": "Missing required --input path to downstream .dts or .dtb file.",
                }
            else:
                ext_res = extract_from_downstream_dts(
                    downstream_input_path,
                    output_manifest_path=output_manifest_path,
                    base_manifest_path=panel_manifest_path,
                    draft_dts_path=dts_path,
                    panel_node_filter=panel_node_filter,
                    dtc_bin=dtc_bin,
                    runner=runner,
                )
                payload = {
                    "module": MODULE_NAME,
                    "action": action,
                    "timestamp": ts,
                    "status": ext_res["status"],
                    "reason": ext_res["reason"],
                    "extraction": ext_res,
                }
        elif action == "firmware-check":
            fw_res = check_a506_zap_staging(
                split_dir=split_dir,
                squashed_dir=squashed_dir,
                dts_path=dts_path,
                pil_squasher_bin=pil_squasher_bin,
            )
            payload = {
                "module": MODULE_NAME,
                "action": action,
                "timestamp": ts,
                "status": fw_res["status"],
                "reason": fw_res["reason"],
                "firmware": fw_res,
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

    p_extract = sub.add_parser(
        "extract",
        help="Extract downstream MDSS DSI panel parameters into manifest and DTS gap report.",
    )
    p_extract.add_argument("--input", required=True, help="Path to local downstream .dts or .dtb dump.")
    p_extract.add_argument("--output", default=None, help="Output path for populated panel manifest JSON.")
    p_extract.add_argument("--dts", default=None, help="Optional draft DTS path for UNVERIFIED marker report.")
    p_extract.add_argument("--panel-manifest", default=None, help="Optional base panel manifest JSON path.")
    p_extract.add_argument("--panel-node", default=None, help="Optional panel node name substring filter.")
    p_extract.add_argument("--dtc-bin", default="dtc", help="Optional dtc binary for .dtb decompilation.")

    p_fw = sub.add_parser(
        "firmware-check",
        help="Read-only check of operator-staged a506_zap split PIL segments or squashed .mbn outside Git.",
    )
    p_fw.add_argument("--split-dir", default=None, help="Directory holding a506_zap.{mdt,b00,b01,b02}.")
    p_fw.add_argument("--squashed-dir", default=None, help="Directory holding squashed qcom/msm8953/a506_zap.mbn.")
    p_fw.add_argument("--dts", default=None, help="Optional draft DTS path to cross-check firmware-name.")
    p_fw.add_argument("--pil-squasher-bin", default="pil-squasher", help="Optional pil-squasher binary name.")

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
        dry_run=bool(getattr(args, "dry_run", False)),
        qmi_observation_path=getattr(args, "qmi_observation", None),
        allow_qmi_only_waiver=bool(getattr(args, "allow_qmi_only_waiver", False)),
        dts_path=getattr(args, "dts", None),
        panel_manifest_path=getattr(args, "panel_manifest", None),
        downstream_input_path=getattr(args, "input", None),
        output_manifest_path=getattr(args, "output", None),
        panel_node_filter=getattr(args, "panel_node", None),
        split_dir=getattr(args, "split_dir", None),
        squashed_dir=getattr(args, "squashed_dir", None),
        dtc_bin=getattr(args, "dtc_bin", "dtc"),
        pil_squasher_bin=getattr(args, "pil_squasher_bin", "pil-squasher"),
    )

    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["status"] in (STATUS_OK, STATUS_STANDBY) else 1


if __name__ == "__main__":
    sys.exit(main())
