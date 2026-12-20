#!/usr/bin/env python3
"""Dual-mode Wi-Fi monitor lab probe for TB-X704V (prima con_mode=4 & USB AR9271 audit).

Enforces strict safety & ZERO-MOCK preflight sequence before touching wlan0:
1. Explicit opt-in: DECK_LAB_WIFI_MONITOR=1 (else STANDBY_OPT_IN_DISABLED, exit 0).
2. Exclusive flock lockfile (else STANDBY_LOCK_CONTENTION, exit 0).
3. Out-of-band control plane: active ADB or USB RNDIS (else STANDBY_NO_OOB_CONTROL, exit 0).
4. Sysfs con_mode presence: /sys/module/wlan/parameters/con_mode (else STANDBY_SYSFS_ABSENT, exit 0).
5. Independent forked watchdog armed BEFORE writing con_mode=4; guaranteed con_mode=0
   rollback on normal exit, timeout (default 60s, max 300s), SIGINT, SIGTERM, or SIGKILL.
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

try:
    from . import (
        DEFAULT_CON_MODE_PATH,
        DEFAULT_DURATION_SEC,
        DEFAULT_INTERFACE,
        DEFAULT_OUT_DIR,
        DEFAULT_SEGMENT_BYTES,
        ENV_OPT_IN,
        MAX_DURATION_SEC,
        RING_CAP_BYTES,
        RSS_BUDGET_MB,
        STATE_LIVE_MONITOR,
        STATE_STANDBY_CAPTURE_ERROR,
        STATE_STANDBY_FW_REJECTED,
        STATE_STANDBY_LOCK_CONTENTION,
        STATE_STANDBY_NO_OOB_CONTROL,
        STATE_STANDBY_OPT_IN_DISABLED,
        STATE_STANDBY_SYSFS_ABSENT,
        UNVERIFIED_HARDWARE_ASSUMPTIONS,
        acquire_exclusive_lock,
        is_opt_in_enabled,
        measure_pipeline_rss_mb,
        release_exclusive_lock,
        utc_iso,
        write_json_atomic,
    )
    from .capture import capture_monitor_frames
    from .rollback import (
        FirmwareRejectedError,
        RollbackSupervisor,
        SysfsAbsentError,
        check_oob_control_plane,
        read_con_mode,
        write_con_mode,
    )
    from .usb_audit import run_usb_audit
except ImportError:  # pragma: no cover - direct script execution on device
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from __init__ import (  # type: ignore
        DEFAULT_CON_MODE_PATH,
        DEFAULT_DURATION_SEC,
        DEFAULT_INTERFACE,
        DEFAULT_OUT_DIR,
        DEFAULT_SEGMENT_BYTES,
        ENV_OPT_IN,
        MAX_DURATION_SEC,
        RING_CAP_BYTES,
        RSS_BUDGET_MB,
        STATE_LIVE_MONITOR,
        STATE_STANDBY_CAPTURE_ERROR,
        STATE_STANDBY_FW_REJECTED,
        STATE_STANDBY_LOCK_CONTENTION,
        STATE_STANDBY_NO_OOB_CONTROL,
        STATE_STANDBY_OPT_IN_DISABLED,
        STATE_STANDBY_SYSFS_ABSENT,
        UNVERIFIED_HARDWARE_ASSUMPTIONS,
        acquire_exclusive_lock,
        is_opt_in_enabled,
        measure_pipeline_rss_mb,
        release_exclusive_lock,
        utc_iso,
        write_json_atomic,
    )
    from capture import capture_monitor_frames  # type: ignore
    from rollback import (  # type: ignore
        FirmwareRejectedError,
        RollbackSupervisor,
        SysfsAbsentError,
        check_oob_control_plane,
        read_con_mode,
        write_con_mode,
    )
    from usb_audit import run_usb_audit  # type: ignore


def _build_standby_report(
    status: str,
    reason: str,
    interface: str,
    con_mode_path: Path,
    duration_sec: float,
    oob: Optional[Dict[str, Any]] = None,
    guidance: Optional[str] = None,
    rollback: Optional[Dict[str, Any]] = None,
    proc_root: str = "/proc",
) -> Dict[str, Any]:
    rss_mb, _ = measure_pipeline_rss_mb(proc_root=proc_root)
    return {
        "schema_version": 1,
        "ts": utc_iso(),
        "status": status,
        "reason": reason,
        "guidance": guidance,
        "interface": interface,
        "con_mode_path": str(con_mode_path),
        "duration_requested_sec": duration_sec,
        "oob_control_plane": oob,
        "capture": None,
        "rollback": rollback,
        "peak_rss_mb": rss_mb,
        "rss_budget_mb": RSS_BUDGET_MB,
        "unverified_assumptions": list(UNVERIFIED_HARDWARE_ASSUMPTIONS),
    }


def _persist_report(out_dir: Path, report: Dict[str, Any]) -> None:
    write_json_atomic(out_dir / "status.json", report)
    write_json_atomic(out_dir / "latest_probe.json", report)


def run_probe(
    *,
    interface: str = DEFAULT_INTERFACE,
    con_mode_path: Path = DEFAULT_CON_MODE_PATH,
    duration_sec: float = DEFAULT_DURATION_SEC,
    out_dir: Path = DEFAULT_OUT_DIR,
    max_ring_bytes: int = RING_CAP_BYTES,
    segment_bytes: int = DEFAULT_SEGMENT_BYTES,
    env: Optional[Mapping[str, str]] = None,
    oob_checker: Optional[Callable[[], Dict[str, Any]]] = None,
    packet_source: Optional[Iterable[Tuple[float, bytes]]] = None,
    run_interface_bounce: bool = True,
    recovery_timeout_sec: float = 15.0,
    ipv4_fn: Optional[Callable[[str], List[str]]] = None,
    proc_root: str = "/proc",
    include_usb_audit: bool = False,
) -> Dict[str, Any]:
    """Run the dual-mode Wi-Fi monitor probe with full safety guardrails."""
    out_path = Path(out_dir)
    cm_path = Path(con_mode_path)
    clamped_duration = min(max(0.1, float(duration_sec)), MAX_DURATION_SEC)

    # 1. Explicit opt-in check
    if not is_opt_in_enabled(env=env):
        report = _build_standby_report(
            status=STATE_STANDBY_OPT_IN_DISABLED,
            reason=f"explicit opt-in required: set {ENV_OPT_IN}=1",
            guidance=f"Run with `{ENV_OPT_IN}=1 python3 probe.py` over an ADB or USB RNDIS shell.",
            interface=interface,
            con_mode_path=cm_path,
            duration_sec=clamped_duration,
            proc_root=proc_root,
        )
        _persist_report(out_path, report)
        return report

    # 2. Exclusive flock lockfile
    lock_path = out_path / "wifi_monitor_probe.lock"
    lock_fd = acquire_exclusive_lock(lock_path)
    if lock_fd is None:
        report = _build_standby_report(
            status=STATE_STANDBY_LOCK_CONTENTION,
            reason=f"another wifi_monitor_probe instance holds lock {lock_path}",
            interface=interface,
            con_mode_path=cm_path,
            duration_sec=clamped_duration,
            proc_root=proc_root,
        )
        # Do not clobber active probe's latest_probe.json on contention
        return report

    try:
        # 3. Out-of-band control-plane safety check (ADB or USB RNDIS required)
        oob = (
            oob_checker()
            if oob_checker is not None
            else check_oob_control_plane(proc_root=proc_root, env=env)
        )
        if not oob.get("oob_active"):
            reason = (
                "refusing con_mode=4 switch: only Wi-Fi LAN SSH detected; no active ADB or USB RNDIS control plane"
                if oob.get("ssh_only_detected")
                else "refusing con_mode=4 switch: no active ADB daemon or USB RNDIS interface detected"
            )
            report = _build_standby_report(
                status=STATE_STANDBY_NO_OOB_CONTROL,
                reason=reason,
                guidance="Connect over USB ADB (`adb shell`) or enable USB RNDIS before running monitor probe.",
                interface=interface,
                con_mode_path=cm_path,
                duration_sec=clamped_duration,
                oob=oob,
                proc_root=proc_root,
            )
            _persist_report(out_path, report)
            return report

        # 4. Sysfs con_mode presence check (chroot without /sys detection)
        if not cm_path.exists():
            report = _build_standby_report(
                status=STATE_STANDBY_SYSFS_ABSENT,
                reason=f"{cm_path} is absent (Ubuntu chroot omits /sys per boot/99-deck.sh:L482-L540)",
                guidance=(
                    "Run probe.py from the Android host over ADB (where /sys is mounted) "
                    "rather than inside the Ubuntu chroot."
                ),
                interface=interface,
                con_mode_path=cm_path,
                duration_sec=clamped_duration,
                oob=oob,
                proc_root=proc_root,
            )
            _persist_report(out_path, report)
            return report

        initial_con_mode = read_con_mode(cm_path)
        stop_event = threading.Event()
        signal_trigger: Dict[str, Optional[str]] = {"name": None}

        prev_sigint = signal.getsignal(signal.SIGINT)
        prev_sigterm = signal.getsignal(signal.SIGTERM)

        def _handle_stop(signum: int, _frame: Any) -> None:
            signal_trigger["name"] = (
                "SIGINT" if signum == signal.SIGINT else "SIGTERM"
            )
            stop_event.set()

        supervisor = RollbackSupervisor(
            con_mode_path=cm_path,
            interface=interface,
            timeout_sec=clamped_duration,
            grace_sec=5.0,
            out_dir=out_path,
            run_interface_bounce=run_interface_bounce,
            recovery_timeout_sec=recovery_timeout_sec,
            ipv4_fn=ipv4_fn,
        )

        # Install signal handlers only when running in the main thread
        installed_signals = False
        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGINT, _handle_stop)
            signal.signal(signal.SIGTERM, _handle_stop)
            installed_signals = True

        rollback_result: Optional[Dict[str, Any]] = None
        capture_result: Optional[Dict[str, Any]] = None
        status = STATE_LIVE_MONITOR
        reason = "bounded prima monitor probe completed with clean con_mode=0 rollback"

        try:
            # 5. Arm independent forked watchdog BEFORE writing con_mode=4
            supervisor.arm()

            try:
                write_con_mode(4, con_mode_path=cm_path, verify_readback=True)
            except SysfsAbsentError as exc:
                supervisor.disarm()
                report = _build_standby_report(
                    status=STATE_STANDBY_SYSFS_ABSENT,
                    reason=str(exc),
                    guidance="Run probe.py from the Android host over ADB where /sys is mounted.",
                    interface=interface,
                    con_mode_path=cm_path,
                    duration_sec=clamped_duration,
                    oob=oob,
                    proc_root=proc_root,
                )
                _persist_report(out_path, report)
                return report
            except FirmwareRejectedError as exc:
                rollback_result = supervisor.rollback_and_disarm(trigger="fw_rejected")
                report = _build_standby_report(
                    status=STATE_STANDBY_FW_REJECTED,
                    reason=str(exc),
                    guidance=(
                        "WCN firmware rejected prima con_mode=4; use external AR9271 USB dongle "
                        "via usb_audit.py for dual-radio monitor capture."
                    ),
                    interface=interface,
                    con_mode_path=cm_path,
                    duration_sec=clamped_duration,
                    oob=oob,
                    rollback=rollback_result,
                    proc_root=proc_root,
                )
                _persist_report(out_path, report)
                return report

            # 6. Capture raw AF_PACKET radiotap + 802.11 frames
            capture_result = capture_monitor_frames(
                interface=interface,
                duration_sec=clamped_duration,
                out_dir=out_path,
                max_ring_bytes=max_ring_bytes,
                segment_bytes=segment_bytes,
                stop_event=stop_event,
                packet_source=packet_source,
                proc_root=proc_root,
            )
            if capture_result.get("error"):
                status = STATE_STANDBY_CAPTURE_ERROR
                reason = str(capture_result["error"])
        finally:
            if supervisor.armed:
                trigger = signal_trigger["name"] or "normal_exit"
                rollback_result = supervisor.rollback_and_disarm(trigger=trigger)
            if installed_signals:
                signal.signal(signal.SIGINT, prev_sigint)
                signal.signal(signal.SIGTERM, prev_sigterm)

        rss_post, _ = measure_pipeline_rss_mb(proc_root=proc_root)
        peak_rss_mb = max(
            rss_post,
            float((capture_result or {}).get("peak_rss_mb") or 0.0),
        )

        usb_audit_res = run_usb_audit(out_dir=out_path) if include_usb_audit else None

        report = {
            "schema_version": 1,
            "ts": utc_iso(),
            "status": status,
            "reason": reason,
            "interface": interface,
            "con_mode_path": str(cm_path),
            "initial_con_mode": initial_con_mode,
            "duration_requested_sec": clamped_duration,
            "oob_control_plane": oob,
            "capture": capture_result,
            "rollback": rollback_result,
            "usb_audit": usb_audit_res,
            "peak_rss_mb": round(peak_rss_mb, 2),
            "rss_budget_mb": RSS_BUDGET_MB,
            "unverified_assumptions": list(UNVERIFIED_HARDWARE_ASSUMPTIONS),
        }
        _persist_report(out_path, report)
        return report
    finally:
        release_exclusive_lock(lock_fd)


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=(
            "Isolated dual-mode Wi-Fi monitor lab probe (prima con_mode=4 + USB AR9271 audit). "
            f"Requires {ENV_OPT_IN}=1 and active ADB or USB RNDIS control plane."
        )
    )
    p.add_argument(
        "--interface",
        default=DEFAULT_INTERFACE,
        help=f"Wi-Fi interface to capture on (default: {DEFAULT_INTERFACE}).",
    )
    p.add_argument(
        "--con-mode-path",
        type=Path,
        default=DEFAULT_CON_MODE_PATH,
        help=f"Path to prima con_mode sysfs file (default: {DEFAULT_CON_MODE_PATH}).",
    )
    p.add_argument(
        "--duration",
        type=float,
        default=DEFAULT_DURATION_SEC,
        help=f"Monitor capture window in seconds (default: {DEFAULT_DURATION_SEC}, max: {MAX_DURATION_SEC}).",
    )
    p.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help="Output directory for PCAP/JSONL ring and atomic status reports.",
    )
    p.add_argument(
        "--usb-audit",
        action="store_true",
        help="Run read-only USB monitor adapter audit (without touching wlan0) and exit.",
    )
    p.add_argument(
        "--no-bounce",
        action="store_true",
        help="Skip ip link / svc wifi / wpa_cli bounce during rollback.",
    )
    p.add_argument("--json", action="store_true", help="Print full JSON report to stdout.")
    return p


def _print_summary(report: Dict[str, Any]) -> None:
    print(f"[WIFI-MON PROBE] status={report['status']} ({report['reason']})")
    if report.get("guidance"):
        print(f"  guidance         : {report['guidance']}")
    cap = report.get("capture")
    if isinstance(cap, dict):
        fc = cap.get("frame_counts") or {}
        print(
            f"  capture          : raw={cap.get('packets_raw')} radiotap={cap.get('radiotap_valid_packets')} "
            f"beacons={fc.get('beacon')} probe_req={fc.get('probe_req')} "
            f"deauth={fc.get('deauth')} disassoc={fc.get('disassoc')}"
        )
        print(
            f"  rssi_dbm         : min={cap.get('rssi_min_dbm')} max={cap.get('rssi_max_dbm')} "
            f"ring_bytes={cap.get('ring_bytes')}/{cap.get('ring_cap_bytes')}"
        )
    rb = report.get("rollback")
    if isinstance(rb, dict):
        print(
            f"  rollback         : clean={rb.get('clean')} con_mode_after={rb.get('con_mode_after')} "
            f"elapsed={rb.get('recovery_elapsed_sec')}s ipv4={rb.get('ipv4_addresses')}"
        )
    print(f"  rss              : peak={report.get('peak_rss_mb')} MB / {report.get('rss_budget_mb')} MB")


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    if args.usb_audit:
        audit = run_usb_audit(out_dir=args.out_dir)
        if args.json:
            print(json.dumps(audit, indent=2, sort_keys=True))
        else:
            print(f"[WIFI-MON USB AUDIT] status={audit['status']} ({audit['reason']})")
        return 0

    report = run_probe(
        interface=args.interface,
        con_mode_path=args.con_mode_path,
        duration_sec=args.duration,
        out_dir=args.out_dir,
        run_interface_bounce=not args.no_bounce,
    )
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        _print_summary(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
