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
import shlex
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
        FAIL_INVALID_QMI_OBSERVATION,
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
    from deck.lab.mainline_probe.collectors import (
        DEFAULT_QMICLI_BIN,
        DEFAULT_QMI_DEVICE,
        DEFAULT_QRTR_NS_BIN,
        collect_live_lte_observation,
    )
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
        FAIL_INVALID_QMI_OBSERVATION,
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
    from .collectors import (
        DEFAULT_QMICLI_BIN,
        DEFAULT_QMI_DEVICE,
        DEFAULT_QRTR_NS_BIN,
        collect_live_lte_observation,
    )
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


def _invalid_observation_payload(
    action: str,
    ts: str,
    observation_path: Optional[str],
    exc: BaseException,
) -> Dict[str, Any]:
    return {
        "module": MODULE_NAME,
        "action": action,
        "timestamp": ts,
        "status": STATUS_FAIL,
        "reason": FAIL_INVALID_QMI_OBSERVATION,
        "error_type": type(exc).__name__,
        "observation_path": str(observation_path) if observation_path is not None else None,
        "detail": str(exc),
    }


def _resolve_parity_evaluation(
    *,
    action: str,
    ts: str,
    qmi_observation_path: Optional[str],
    allow_qmi_only_waiver: bool,
    collect_live: bool,
    qmi_device: str,
    qmicli_bin: str,
    qrtr_ns_bin: str,
    diag_capture_cmd: Optional[Sequence[str]],
    qmi_runner: Optional[Callable[..., Any]],
    diag_runner: Optional[Callable[..., Any]],
    which_fn: Optional[Callable[[str], Optional[str]]],
) -> Dict[str, Any]:
    """Load or collect LTE observation and evaluate parity, returning error payload on bad input."""
    if collect_live and qmi_observation_path:
        return {
            "error_payload": _invalid_observation_payload(
                action,
                ts,
                qmi_observation_path,
                ValueError("Cannot combine --collect-live with --qmi-observation"),
            )
        }

    collection_res: Optional[Dict[str, Any]] = None
    obs: Optional[Dict[str, Any]] = None
    endpoint_scan: Optional[Mapping[str, Any]] = None

    if collect_live:
        collection_res = collect_live_lte_observation(
            device=qmi_device,
            qmicli_bin=qmicli_bin,
            qrtr_ns_bin=qrtr_ns_bin,
            diag_command=diag_capture_cmd,
            qmi_runner=qmi_runner,
            diag_runner=diag_runner,
            which_fn=which_fn,
        )
        endpoint_scan = collection_res.get("endpoints")
        obs = collection_res.get("observation")
    elif qmi_observation_path:
        try:
            obs = load_qmi_observation_file(Path(qmi_observation_path))
        except (FileNotFoundError, json.JSONDecodeError, ValueError) as exc:
            return {
                "error_payload": _invalid_observation_payload(
                    action, ts, qmi_observation_path, exc
                )
            }

    parity_res = evaluate_lte_parity(
        observation=obs,
        allow_qmi_only_waiver=allow_qmi_only_waiver,
        endpoint_scan=endpoint_scan,
    )
    if collection_res is not None and collection_res["status"] == STATUS_STANDBY:
        parity_res = dict(parity_res)
        parity_res["reason"] = collection_res["reason"]
        parity_res["detail"] = collection_res["detail"]

    return {
        "error_payload": None,
        "parity_res": parity_res,
        "collection_res": collection_res,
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
    collect_live: bool = False,
    qmi_device: str = DEFAULT_QMI_DEVICE,
    qmicli_bin: str = DEFAULT_QMICLI_BIN,
    qrtr_ns_bin: str = DEFAULT_QRTR_NS_BIN,
    diag_capture_cmd: Optional[Sequence[str]] = None,
    dts_path: Optional[str] = None,
    panel_manifest_path: Optional[str] = None,
    runner: Optional[Callable[..., Any]] = None,
    qmi_runner: Optional[Callable[..., Any]] = None,
    diag_runner: Optional[Callable[..., Any]] = None,
    which_fn: Optional[Callable[[str], Optional[str]]] = None,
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
            resolved = _resolve_parity_evaluation(
                action=action,
                ts=ts,
                qmi_observation_path=qmi_observation_path,
                allow_qmi_only_waiver=allow_qmi_only_waiver,
                collect_live=collect_live,
                qmi_device=qmi_device,
                qmicli_bin=qmicli_bin,
                qrtr_ns_bin=qrtr_ns_bin,
                diag_capture_cmd=diag_capture_cmd,
                qmi_runner=qmi_runner,
                diag_runner=diag_runner,
                which_fn=which_fn,
            )
            if resolved["error_payload"] is not None:
                payload = resolved["error_payload"]
            else:
                parity_res = resolved["parity_res"]
                payload = {
                    "module": MODULE_NAME,
                    "action": action,
                    "timestamp": ts,
                    "status": parity_res["status"],
                    "reason": parity_res["reason"],
                    "parity": parity_res,
                }
                if resolved["collection_res"] is not None:
                    payload["collection"] = resolved["collection_res"]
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
            resolved = _resolve_parity_evaluation(
                action="status",
                ts=ts,
                qmi_observation_path=qmi_observation_path,
                allow_qmi_only_waiver=allow_qmi_only_waiver,
                collect_live=collect_live,
                qmi_device=qmi_device,
                qmicli_bin=qmicli_bin,
                qrtr_ns_bin=qrtr_ns_bin,
                diag_capture_cmd=diag_capture_cmd,
                qmi_runner=qmi_runner,
                diag_runner=diag_runner,
                which_fn=which_fn,
            )
            if resolved["error_payload"] is not None:
                payload = resolved["error_payload"]
            else:
                parity_res = resolved["parity_res"]
                if not artifacts["valid"]:
                    overall_status = STATUS_FAIL
                    overall_reason = FAIL_ARTIFACT_VALIDATION
                elif parity_res["status"] == STATUS_FAIL:
                    overall_status = STATUS_FAIL
                    overall_reason = parity_res["reason"]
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
                if resolved["collection_res"] is not None:
                    payload["collection"] = resolved["collection_res"]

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


def _add_parity_args(subparser: argparse.ArgumentParser) -> None:
    subparser.add_argument("--qmi-observation", default=None, help="Path to captured QMI/DIAG JSON.")
    subparser.add_argument(
        "--collect-live",
        action="store_true",
        help="Collect live QMI (qrtr://0) and optional DIAG counts via CLI adapters.",
    )
    subparser.add_argument(
        "--qmi-device",
        default=DEFAULT_QMI_DEVICE,
        help="QMI device URI/path passed to qmicli -d (default: qrtr://0).",
    )
    subparser.add_argument(
        "--qmicli-bin",
        default=DEFAULT_QMICLI_BIN,
        help="Path or binary name for qmicli (default: qmicli).",
    )
    subparser.add_argument(
        "--qrtr-ns-bin",
        default=DEFAULT_QRTR_NS_BIN,
        help="Path or binary name for qrtr-ns (default: qrtr-ns).",
    )
    subparser.add_argument(
        "--diag-capture-cmd",
        default=None,
        help="Optional operator-configured DIAG capture command reporting 0xB0C0/0xB112 counts.",
    )
    subparser.add_argument(
        "--allow-qmi-only-waiver",
        action="store_true",
        help="Explicit operator sign-off waiving 0xB0C0/0xB112 /dev/diag gap.",
    )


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
    _add_parity_args(p_status)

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
    _add_parity_args(p_parity)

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

    raw_diag_cmd = getattr(args, "diag_capture_cmd", None)
    diag_cmd = shlex.split(raw_diag_cmd) if raw_diag_cmd else None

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
        collect_live=bool(getattr(args, "collect_live", False)),
        qmi_device=getattr(args, "qmi_device", DEFAULT_QMI_DEVICE),
        qmicli_bin=getattr(args, "qmicli_bin", DEFAULT_QMICLI_BIN),
        qrtr_ns_bin=getattr(args, "qrtr_ns_bin", DEFAULT_QRTR_NS_BIN),
        diag_capture_cmd=diag_cmd,
        dts_path=getattr(args, "dts", None),
        panel_manifest_path=getattr(args, "panel_manifest", None),
    )

    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["status"] in (STATUS_OK, STATUS_STANDBY) else 1


if __name__ == "__main__":
    sys.exit(main())
