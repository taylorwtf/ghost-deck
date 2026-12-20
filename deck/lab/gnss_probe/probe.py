#!/usr/bin/env python3
"""Dual-path isolated GNSS lab probe: USB-C OTG serial preflight + MSM8953 modem audit.

Requires explicit opt-in ``DECK_LAB_GNSS_PROBE=1``. Without it, exits cleanly
with ``STANDBY_OPT_IN_DISABLED``, ``null`` coordinates, and zero synthetic rows.

Preflight checks:
1. ``/dev/ttyACM*`` and ``/dev/ttyUSB*`` serial nodes and R/W permissions
2. ``/dev/bus/usb`` presence and R/W permissions
3. Kernel serial drivers (``cdc_acm``, ``usbserial``, ``ftdi_sio``, ``cp210x``, ``pl2303``)
4. USB-C OTG VBUS permissions and host-mode sysfs indicators
5. Non-intrusive read-only MSM8953 modem audit (``modem_audit.py``) without ever
   opening ``/dev/diag`` while ``lte_watch.py`` or another process holds it.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

if __package__ in (None, ""):
    sys.path.insert(
        0,
        str(Path(__file__).resolve().parent.parent.parent.parent),
    )

from deck.lab.gnss_probe import (
    DEFAULT_LOCK_PATH,
    DEFAULT_MODEM_AUDIT_PATH,
    DEFAULT_OUT_DIR,
    DEFAULT_PROBE_REPORT_PATH,
    DEFAULT_STATUS_PATH,
    ENV_OPT_IN,
    RSS_BUDGET_MB,
    SERIAL_DRIVER_NAMES,
    STATE_STANDBY_LOCK_CONTENTION,
    STATE_STANDBY_NO_QMI_LOC,
    STATE_STANDBY_NO_USB_SERIAL,
    STATE_STANDBY_OPT_IN_DISABLED,
    STATE_STANDBY_QMI_LOC_PERM_DENIED,
    STATE_STANDBY_USB_PERM_DENIED,
    UNVERIFIED_HARDWARE_ASSUMPTIONS,
)
from deck.lab.gnss_probe.io_utils import (
    acquire_exclusive_lock,
    is_opt_in_enabled,
    measure_pipeline_rss_mb,
    release_exclusive_lock,
    utc_iso,
    write_json_atomic,
)
from deck.lab.gnss_probe.modem_audit import (
    DEFAULT_DIAG_PATH,
    DEFAULT_QMUX_PATHS,
    run_modem_audit,
)
from deck.lab.gnss_probe.nmea_capture import (
    SelfHealingGnssCapture,
    build_status_snapshot,
)
from deck.lab.gnss_probe.qmi_loc_capture import (
    SelfHealingQmiLocCapture,
    discover_qmi_loc_endpoint,
)

SOURCE_CHOICES: Tuple[str, ...] = ("auto", "usb", "qmi-loc")


def scan_serial_devices(
    dev_root: str = "/dev",
    access_fn: Callable[[str, int], bool] = os.access,
) -> Dict[str, Any]:
    """Scan ``/dev/ttyACM*`` and ``/dev/ttyUSB*`` and check R/W permissions."""
    patterns = (
        os.path.join(dev_root, "ttyACM*"),
        os.path.join(dev_root, "ttyUSB*"),
    )
    devices: List[Dict[str, Any]] = []
    for pat in patterns:
        for path in sorted(glob.glob(pat)):
            readable = bool(access_fn(path, os.R_OK))
            writable = bool(access_fn(path, os.W_OK))
            devices.append(
                {
                    "path": path,
                    "readable": readable,
                    "writable": writable,
                    "rw_ok": readable and writable,
                }
            )

    usable = [d["path"] for d in devices if d["rw_ok"]]
    denied = [d["path"] for d in devices if not d["rw_ok"]]
    if usable:
        state = "USB_SERIAL_READY"
    elif denied:
        state = STATE_STANDBY_USB_PERM_DENIED
    else:
        state = STATE_STANDBY_NO_USB_SERIAL

    return {
        "state": state,
        "devices": devices,
        "usable_devices": usable,
        "permission_denied_devices": denied,
    }


def scan_dev_bus_usb(
    usb_bus_root: str = "/dev/bus/usb",
    access_fn: Callable[[str, int], bool] = os.access,
) -> Dict[str, Any]:
    """Check ``/dev/bus/usb`` directory existence and device node R/W permissions."""
    root = Path(usb_bus_root)
    if not root.is_dir():
        return {
            "path": usb_bus_root,
            "present": False,
            "node_count": 0,
            "rw_node_count": 0,
            "nodes": [],
        }

    nodes: List[Dict[str, Any]] = []
    for bus_entry in sorted(root.iterdir()):
        if not bus_entry.is_dir():
            continue
        for dev_entry in sorted(bus_entry.iterdir()):
            p_str = str(dev_entry)
            r_ok = bool(access_fn(p_str, os.R_OK))
            w_ok = bool(access_fn(p_str, os.W_OK))
            nodes.append(
                {
                    "path": p_str,
                    "readable": r_ok,
                    "writable": w_ok,
                    "rw_ok": r_ok and w_ok,
                }
            )

    return {
        "path": usb_bus_root,
        "present": True,
        "node_count": len(nodes),
        "rw_node_count": sum(1 for n in nodes if n["rw_ok"]),
        "nodes": nodes[:32],
    }


def scan_kernel_serial_drivers(
    proc_root: str = "/proc",
    sys_root: str = "/sys",
    driver_names: Sequence[str] = SERIAL_DRIVER_NAMES,
) -> Dict[str, Any]:
    """Check presence of USB serial kernel drivers via ``/proc/modules`` and ``/sys``."""
    loaded_modules: set[str] = set()
    modules_path = Path(proc_root) / "modules"
    if modules_path.is_file():
        try:
            for line in modules_path.read_text(encoding="utf-8", errors="replace").splitlines():
                parts = line.split()
                if parts:
                    loaded_modules.add(parts[0])
        except OSError:
            pass

    sys_driver_dirs = (
        Path(sys_root) / "bus" / "usb" / "drivers",
        Path(sys_root) / "bus" / "usb-serial" / "drivers",
        Path(sys_root) / "module",
    )
    sys_drivers: set[str] = set()
    for ddir in sys_driver_dirs:
        if ddir.is_dir():
            try:
                for entry in ddir.iterdir():
                    sys_drivers.add(entry.name)
            except OSError:
                pass

    results: Dict[str, Dict[str, bool]] = {}
    any_present = False
    for name in driver_names:
        in_proc = name in loaded_modules
        in_sys = name in sys_drivers
        present = in_proc or in_sys
        if present:
            any_present = True
        results[name] = {
            "present": present,
            "proc_modules": in_proc,
            "sysfs": in_sys,
        }

    return {
        "any_serial_driver_present": any_present,
        "drivers": results,
    }


def check_otg_vbus_permissions(
    sys_root: str = "/sys",
    access_fn: Callable[[str, int], bool] = os.access,
) -> Dict[str, Any]:
    """Inspect OTG VBUS / USB power-supply sysfs paths and permissions (read-only)."""
    sys_path = Path(sys_root)
    ps_dir = sys_path / "class" / "power_supply"
    udc_dir = sys_path / "class" / "udc"
    usb_dev_dir = sys_path / "bus" / "usb" / "devices"

    usb_supplies: List[Dict[str, Any]] = []
    if ps_dir.is_dir():
        for entry in sorted(ps_dir.iterdir()):
            if "usb" not in entry.name.lower() and "otg" not in entry.name.lower():
                continue
            vbus_info: Dict[str, Any] = {
                "name": entry.name,
                "path": str(entry),
                "readable": bool(access_fn(str(entry), os.R_OK)),
                "writable": bool(access_fn(str(entry), os.W_OK)),
            }
            for attr in ("online", "present", "voltage_now", "current_now", "type"):
                attr_path = entry / attr
                if attr_path.is_file():
                    try:
                        vbus_info[attr] = attr_path.read_text(
                            encoding="utf-8", errors="replace"
                        ).strip()
                    except OSError:
                        pass
            usb_supplies.append(vbus_info)

    udc_controllers: List[str] = []
    if udc_dir.is_dir():
        try:
            udc_controllers = sorted(p.name for p in udc_dir.iterdir())
        except OSError:
            pass

    return {
        "sysfs_available": sys_path.is_dir(),
        "usb_bus_sysfs_readable": bool(usb_dev_dir.is_dir() and access_fn(str(usb_dev_dir), os.R_OK)),
        "udc_controllers": udc_controllers,
        "usb_power_supplies": usb_supplies,
        "otg_vbus_stability_verified": False,
    }


def run_hardware_preflight(
    dev_root: str = "/dev",
    usb_bus_root: str = "/dev/bus/usb",
    proc_root: str = "/proc",
    sys_root: str = "/sys",
    access_fn: Callable[[str, int], bool] = os.access,
) -> Dict[str, Any]:
    """Run all hardware feasibility preflight checks."""
    serial_scan = scan_serial_devices(dev_root=dev_root, access_fn=access_fn)
    bus_usb = scan_dev_bus_usb(usb_bus_root=usb_bus_root, access_fn=access_fn)
    drivers = scan_kernel_serial_drivers(proc_root=proc_root, sys_root=sys_root)
    otg_vbus = check_otg_vbus_permissions(sys_root=sys_root, access_fn=access_fn)
    rss_mb, rss_breakdown = measure_pipeline_rss_mb(proc_root=proc_root)

    return {
        "ts": utc_iso(),
        "serial_devices": serial_scan,
        "dev_bus_usb": bus_usb,
        "kernel_serial_drivers": drivers,
        "otg_vbus": otg_vbus,
        "rss": {
            "combined_rss_mb": rss_mb,
            "budget_mb": RSS_BUDGET_MB,
            "within_budget": rss_mb < RSS_BUDGET_MB,
            "processes": rss_breakdown,
        },
        "unverified_hardware_assumptions": list(UNVERIFIED_HARDWARE_ASSUMPTIONS),
    }


def run_probe(
    out_dir: Path = DEFAULT_OUT_DIR,
    env: Optional[Mapping[str, str]] = None,
    dev_root: str = "/dev",
    usb_bus_root: str = "/dev/bus/usb",
    proc_root: str = "/proc",
    sys_root: str = "/sys",
    diag_path: str = DEFAULT_DIAG_PATH,
    qmux_paths: Sequence[str] = DEFAULT_QMUX_PATHS,
    lock_path: Optional[Path] = None,
    device_override: Optional[str] = None,
    baud: int = 9600,
    capture_seconds: Optional[float] = 0.0,
    preflight_only: bool = False,
    source: str = "auto",
    access_fn: Callable[[str, int], bool] = os.access,
    reader_factory: Optional[Callable[[str, int], Any]] = None,
    qmi_transport_factory: Optional[Callable[[str, bool], Any]] = None,
) -> Tuple[int, Dict[str, Any]]:
    """Execute the gated dual-path GNSS lab probe and return ``(exit_code, report)``."""
    if source not in SOURCE_CHOICES:
        raise ValueError(f"Unsupported source {source!r}; expected one of {SOURCE_CHOICES}")

    out_path = Path(out_dir)
    status_path = out_path / DEFAULT_STATUS_PATH.name
    probe_report_path = out_path / DEFAULT_PROBE_REPORT_PATH.name
    modem_audit_path = out_path / DEFAULT_MODEM_AUDIT_PATH.name
    effective_lock = Path(lock_path) if lock_path is not None else (out_path / DEFAULT_LOCK_PATH.name)

    # 1. Explicit opt-in guard (zero side effects beyond atomic STANDBY status snapshot)
    if not is_opt_in_enabled(env):
        snap = build_status_snapshot(
            state=STATE_STANDBY_OPT_IN_DISABLED,
            reason=f"{ENV_OPT_IN}=1 is required to run the isolated GNSS lab probe",
            device=None,
            record=None,
            fix_count=0,
        )
        write_json_atomic(status_path, snap)
        report = {
            "ts": utc_iso(),
            "state": STATE_STANDBY_OPT_IN_DISABLED,
            "reason": snap["reason"],
            "synthetic_rows": 0,
            "status": snap,
            "preflight": None,
            "modem_audit": None,
        }
        write_json_atomic(probe_report_path, report)
        return 0, report

    # 2. Single-instance non-blocking flock guard
    lock_fd = acquire_exclusive_lock(effective_lock)
    if lock_fd is None:
        snap = build_status_snapshot(
            state=STATE_STANDBY_LOCK_CONTENTION,
            reason=f"another gnss_probe instance holds {effective_lock}",
            device=None,
            record=None,
            fix_count=0,
        )
        write_json_atomic(status_path, snap)
        report = {
            "ts": utc_iso(),
            "state": STATE_STANDBY_LOCK_CONTENTION,
            "reason": snap["reason"],
            "synthetic_rows": 0,
            "status": snap,
            "preflight": None,
            "modem_audit": None,
        }
        write_json_atomic(probe_report_path, report)
        return 0, report

    try:
        # 3. Hardware feasibility preflight + non-intrusive read-only MSM8953 modem audit
        preflight = run_hardware_preflight(
            dev_root=dev_root,
            usb_bus_root=usb_bus_root,
            proc_root=proc_root,
            sys_root=sys_root,
            access_fn=access_fn,
        )
        modem_audit = run_modem_audit(
            diag_path=diag_path,
            dev_root=dev_root,
            proc_root=proc_root,
            qmux_paths=qmux_paths,
        )
        write_json_atomic(modem_audit_path, modem_audit)

        modem_summary = {
            "qmi_loc_readiness": modem_audit["qmi_loc"]["readiness"],
            "diag_state": modem_audit["diag_gnss"]["state"],
            "diag_busy": modem_audit["diag_gnss"]["diag_busy"],
            "probe_allowed_now": modem_audit["diag_gnss"]["probe_allowed_now"],
        }

        def _find_device() -> Tuple[Optional[str], str]:
            if device_override:
                if not os.path.exists(device_override):
                    return None, STATE_STANDBY_NO_USB_SERIAL
                if not (
                    access_fn(device_override, os.R_OK)
                    and access_fn(device_override, os.W_OK)
                ):
                    return None, STATE_STANDBY_USB_PERM_DENIED
                return device_override, "USB_SERIAL_READY"
            scan = scan_serial_devices(dev_root=dev_root, access_fn=access_fn)
            if scan["usable_devices"]:
                return scan["usable_devices"][0], "USB_SERIAL_READY"
            return None, scan["state"]

        chosen_dev, dev_state = _find_device() if source != "qmi-loc" else (None, STATE_STANDBY_NO_USB_SERIAL)
        rss_mb = preflight["rss"]["combined_rss_mb"]
        qmux_gps_present = bool(modem_audit["qmi_loc"].get("qmux_gps_present"))

        if source == "qmi-loc":
            selected_source = "qmi-loc"
        elif source == "usb":
            selected_source = "usb"
        else:
            # auto: prefer USB serial when present; fall back to qmi-loc when qmux_gps_present=True
            if chosen_dev:
                selected_source = "usb"
            elif qmux_gps_present:
                selected_source = "qmi-loc"
            else:
                selected_source = "usb"

        if selected_source == "qmi-loc":
            def _find_qmi_endpoint() -> Tuple[Optional[str], bool, str]:
                return discover_qmi_loc_endpoint(
                    qmux_paths=qmux_paths,
                    dev_root=dev_root,
                    proc_root=proc_root,
                    access_fn=access_fn,
                    device_override=device_override if source == "qmi-loc" else None,
                )

            qmi_endpoint, _qmi_is_sock, qmi_state = _find_qmi_endpoint()
            if preflight_only or not qmi_endpoint:
                final_state = qmi_state
                reason = (
                    "no_qmi_loc_endpoint_detected"
                    if final_state == STATE_STANDBY_NO_QMI_LOC
                    else (
                        "qmi_loc_permission_denied"
                        if final_state == STATE_STANDBY_QMI_LOC_PERM_DENIED
                        else "preflight_only_complete"
                    )
                )
                snap = build_status_snapshot(
                    state=final_state,
                    reason=reason,
                    device=qmi_endpoint,
                    record=None,
                    fix_count=0,
                    modem_audit_summary=modem_summary,
                    rss_mb=rss_mb,
                )
                write_json_atomic(status_path, snap)
                report = {
                    "ts": utc_iso(),
                    "state": final_state,
                    "reason": reason,
                    "source_requested": source,
                    "source_selected": selected_source,
                    "synthetic_rows": 0,
                    "status": snap,
                    "preflight": preflight,
                    "modem_audit": modem_audit,
                }
                write_json_atomic(probe_report_path, report)
                return 0, report

            # 4b. Run live self-healing QMI LOC capture over qmux_gps / unheld smdcntl
            qmi_capture = SelfHealingQmiLocCapture(
                out_dir=out_path,
                endpoint_finder=_find_qmi_endpoint,
                transport_factory=qmi_transport_factory,
                modem_audit_summary=modem_summary,
            )
            duration = (
                None if (capture_seconds is not None and capture_seconds < 0) else capture_seconds
            )
            snap = qmi_capture.run(duration_seconds=duration, install_signals=True)
            final_state = snap.get("state", qmi_capture.last_state)
            report = {
                "ts": utc_iso(),
                "state": final_state,
                "reason": snap.get("reason", "qmi_loc_capture_complete"),
                "source_requested": source,
                "source_selected": selected_source,
                "synthetic_rows": 0,
                "fix_count": qmi_capture.fix_count,
                "status": snap,
                "preflight": preflight,
                "modem_audit": modem_audit,
            }
            write_json_atomic(probe_report_path, report)
            return 0, report

        if preflight_only or not chosen_dev:
            final_state = (
                STATE_STANDBY_NO_USB_SERIAL
                if dev_state == STATE_STANDBY_NO_USB_SERIAL
                else (
                    STATE_STANDBY_USB_PERM_DENIED
                    if dev_state == STATE_STANDBY_USB_PERM_DENIED
                    else "USB_SERIAL_READY"
                )
            )
            reason = (
                "no_usb_serial_device_detected"
                if final_state == STATE_STANDBY_NO_USB_SERIAL
                else (
                    "usb_serial_permission_denied"
                    if final_state == STATE_STANDBY_USB_PERM_DENIED
                    else "preflight_only_complete"
                )
            )
            snap = build_status_snapshot(
                state=final_state,
                reason=reason,
                device=chosen_dev,
                record=None,
                fix_count=0,
                modem_audit_summary=modem_summary,
                rss_mb=rss_mb,
            )
            write_json_atomic(status_path, snap)
            report = {
                "ts": utc_iso(),
                "state": final_state,
                "reason": reason,
                "source_requested": source,
                "source_selected": selected_source,
                "synthetic_rows": 0,
                "status": snap,
                "preflight": preflight,
                "modem_audit": modem_audit,
            }
            write_json_atomic(probe_report_path, report)
            return 0, report

        # 4a. Run live self-healing USB serial NMEA/UBX capture
        capture = SelfHealingGnssCapture(
            out_dir=out_path,
            baud=baud,
            device_finder=_find_device,
            reader_factory=reader_factory,
            modem_audit_summary=modem_summary,
        )
        duration = None if (capture_seconds is not None and capture_seconds < 0) else capture_seconds
        snap = capture.run(duration_seconds=duration, install_signals=True)
        final_state = snap.get("state", capture.last_state)
        report = {
            "ts": utc_iso(),
            "state": final_state,
            "reason": snap.get("reason", "capture_complete"),
            "source_requested": source,
            "source_selected": selected_source,
            "synthetic_rows": 0,
            "fix_count": capture.fix_count,
            "status": snap,
            "preflight": preflight,
            "modem_audit": modem_audit,
        }
        write_json_atomic(probe_report_path, report)
        return 0, report
    finally:
        release_exclusive_lock(lock_fd)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Isolated dual-path GNSS lab probe (USB-C OTG serial + MSM8953 modem audit)."
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help="Output directory for status.json, gnss_lab.jsonl, and modem_audit.json.",
    )
    parser.add_argument(
        "--source",
        choices=SOURCE_CHOICES,
        default="auto",
        help=(
            "Capture backend: auto (prefer USB serial, fall back to qmi-loc when "
            "qmux_gps is present), usb, or qmi-loc."
        ),
    )
    parser.add_argument("--device", default=None, help="Explicit USB serial or QMI LOC device/socket path.")
    parser.add_argument("--baud", type=int, default=9600, help="Serial baud rate (default: 9600).")
    parser.add_argument(
        "--capture-seconds",
        type=float,
        default=0.0,
        help="Capture duration in seconds (0 = single preflight/check, <0 = run until SIGTERM/SIGINT).",
    )
    parser.add_argument("--preflight-only", action="store_true", help="Run preflight + modem audit only.")
    parser.add_argument("--dev-root", default="/dev")
    parser.add_argument("--usb-bus-root", default="/dev/bus/usb")
    parser.add_argument("--proc-root", default="/proc")
    parser.add_argument("--sys-root", default="/sys")
    parser.add_argument("--diag-path", default=DEFAULT_DIAG_PATH)
    parser.add_argument("--json", action="store_true", help="Emit JSON report to stdout.")
    args = parser.parse_args(argv)

    exit_code, report = run_probe(
        out_dir=args.out_dir,
        dev_root=args.dev_root,
        usb_bus_root=args.usb_bus_root,
        proc_root=args.proc_root,
        sys_root=args.sys_root,
        diag_path=args.diag_path,
        device_override=args.device,
        baud=args.baud,
        capture_seconds=args.capture_seconds,
        preflight_only=args.preflight_only,
        source=args.source,
    )
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(
            f"[GNSS-LAB PROBE] state={report['state']} "
            f"reason={report['reason']} synthetic_rows={report['synthetic_rows']}"
        )
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
