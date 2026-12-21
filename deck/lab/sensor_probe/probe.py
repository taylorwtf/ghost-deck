#!/usr/bin/env python3
"""CLI hardware feasibility probe for TB-X704V chroot 9-DOF + barometer lab.

Inspects /sys mount status, /sys/class/sensors/*/enable,
/sys/bus/iio/devices/iio:device*, and /proc/bus/input/devices.
Never fabricates sensor data; missing hardware or unmounted /sys is explicitly
reported as STANDBY_*.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Dict, List, Optional

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))))

from deck.brand import add_banner_args, format_status, print_banner
from deck.lab.sensor_probe import (
    DEFAULT_BRIDGE_STALE_SEC,
    SENSOR_TYPES,
    STATUS_READY,
    STATUS_STANDBY_ENABLE_FAILED,
    get_bridge_dir,
)
from deck.lab.sensor_probe.discovery import SensorActivator, probe_hardware
from deck.lab.sensor_probe.io_utils import atomic_write_json


def format_inventory_table(report: Dict[str, Any]) -> str:
    sysfs = report["sysfs"]
    bridge = report.get("android_bridge")
    if isinstance(bridge, dict):
        bridge_line = (
            f"android brg : {bridge['status']} ({bridge['bridge_path']}"
            + (f" - {bridge['error']}" if bridge.get("error") else "")
            + ")"
        )
    else:
        bridge_line = "android brg : DISABLED (sysfs-only mode)"
    lines = [
        format_status("sensor-probe", "9-DOF & Barometer Hardware Feasibility Probe"),
        f"sysfs mount : {'OK' if sysfs['mounted'] else 'UNAVAILABLE'} ({sysfs['sys_root']} - {sysfs['reason']})",
        bridge_line,
        f"input devs  : {len(report['discovered_input_devices'])}",
        f"sysfs nodes : {len(report['discovered_sysfs_sensors'])}",
        f"iio devices : {len(report['discovered_iio_devices'])}",
        "",
        f"{'SENSOR':<8} {'STATUS':<28} {'SOURCE':<14} {'SCALE':<26} {'NODE / PATH'}",
        "-" * 96,
    ]
    for stype in SENSOR_TYPES:
        s = report["sensors"][stype]
        node_info = (
            s.get("bridge_path")
            or s["iio_device_path"]
            or s["evdev_path"]
            or s["sysfs_enable_path"]
            or "-"
        )
        scale_str = f"{s['scale']:.6g} ({s['scale_source']})"
        lines.append(
            f"{stype:<8} {s['status']:<28} {s['source_kind']:<14} {scale_str:<26} {node_info}"
        )
        if s["sysfs_enable_path"]:
            lines.append(f"         enable: {s['sysfs_enable_path']}")
    if "activation_test" in report:
        lines.append("")
        lines.append("Activation test (enabled then cleanly disabled):")
        for item in report["activation_test"]:
            lines.append(
                f"  {item['sensor_type']}: enabled={item['enabled']} disabled={item['disabled']} path={item['enable_path']}"
                + (f" error={item['error']}" if item.get("error") else "")
            )
    return "\n".join(lines)


def run_probe(
    sys_root: str = "/sys",
    proc_root: str = "/proc",
    dev_root: str = "/dev",
    test_enable: bool = False,
    *,
    bridge_dir: Optional[str] = None,
    bridge_stale_sec: float = DEFAULT_BRIDGE_STALE_SEC,
    backend_mode: str = "auto",
    now: Optional[float] = None,
) -> Dict[str, Any]:
    inventory = probe_hardware(
        sys_root=sys_root,
        proc_root=proc_root,
        dev_root=dev_root,
        bridge_dir=bridge_dir,
        bridge_stale_sec=bridge_stale_sec,
        backend_mode=backend_mode,
        now=now,
    )
    report = inventory.to_dict()

    if test_enable:
        activator = SensorActivator()
        results: List[Dict[str, Any]] = []
        try:
            for stype in SENSOR_TYPES:
                desc = inventory.sensors[stype]
                if desc.status != STATUS_READY or not desc.sysfs_enable_path:
                    continue
                ok, err = activator.enable(stype, desc.sysfs_enable_path)
                if not ok:
                    report["sensors"][stype]["status"] = STATUS_STANDBY_ENABLE_FAILED
                results.append(
                    {
                        "sensor_type": stype,
                        "enable_path": desc.sysfs_enable_path,
                        "enabled": ok,
                        "disabled": False,
                        "error": err,
                    }
                )
        finally:
            disable_log = activator.disable_all()
            by_path = {d["enable_path"]: d for d in disable_log}
            for item in results:
                d = by_path.get(item["enable_path"])
                if d is not None:
                    item["disabled"] = d["disabled"]
                    if d["error"] and not item["error"]:
                        item["error"] = d["error"]
        report["activation_test"] = results

    return report


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Ghost Deck Lab 9-DOF & barometer hardware feasibility probe."
    )
    parser.add_argument("--sys-root", default="/sys", help="Path to sysfs root (default: /sys)")
    parser.add_argument("--proc-root", default="/proc", help="Path to procfs root (default: /proc)")
    parser.add_argument("--dev-root", default="/dev", help="Path to devfs root (default: /dev)")
    parser.add_argument(
        "--bridge-dir",
        default=get_bridge_dir(),
        help="Path to Android SensorManager bind-mount bridge directory.",
    )
    parser.add_argument(
        "--bridge-stale-sec",
        type=float,
        default=DEFAULT_BRIDGE_STALE_SEC,
        help="Maximum bridge snapshot age in seconds before reporting STANDBY_BRIDGE_STALE.",
    )
    parser.add_argument(
        "--backend",
        choices=("auto", "sysfs", "bridge"),
        default="auto",
        help="Discovery backend mode: auto (sysfs/evdev + bridge), sysfs, or bridge.",
    )
    parser.add_argument(
        "--test-enable",
        action="store_true",
        help="Test enabling discovered sysfs sensor nodes and immediately disable them.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print machine-readable JSON output.",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Optional path to atomically write JSON inventory report.",
    )
    add_banner_args(parser)
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    report = run_probe(
        sys_root=args.sys_root,
        proc_root=args.proc_root,
        dev_root=args.dev_root,
        test_enable=args.test_enable,
        bridge_dir=args.bridge_dir,
        bridge_stale_sec=args.bridge_stale_sec,
        backend_mode=args.backend,
    )
    if args.output:
        atomic_write_json(args.output, report)
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    elif not args.quiet:
        table = format_inventory_table(report)
        if print_banner(
            "sensor-probe",
            "9-DOF & Barometer Hardware Feasibility Probe",
            quiet=args.quiet,
            no_banner=args.no_banner,
            json_mode=args.json,
        ):
            body = table.split("\n", 1)[1] if "\n" in table else ""
            if body:
                print(body)
        else:
            print(table)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
