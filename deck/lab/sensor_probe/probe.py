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

from deck.lab.sensor_probe import (
    DEFAULT_BRIDGE_SOCKET,
    DEFAULT_BRIDGE_SOCKET_TIMEOUT_SEC,
    DEFAULT_BRIDGE_STALE_SEC,
    SENSOR_TYPES,
    STATUS_READY,
    STATUS_STANDBY_ENABLE_FAILED,
)
from deck.lab.sensor_probe.discovery import SensorActivator, probe_hardware
from deck.lab.sensor_probe.io_utils import atomic_write_json
from deck.lab.terminal_layout import (
    TIER_NARROW,
    TIER_WIDE,
    TableColumn,
    render_banner,
    render_kv_cards,
    render_kv_section,
    render_table,
    resolve_terminal_width,
    select_layout_tier,
    wrap_text,
)

try:
    from deck.lab.validation import (
        argparse_finite_float,
        require_bounded_float,
        require_finite_float,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _lab_dir not in sys.path:
        sys.path.append(_lab_dir)
    from validation import (  # type: ignore
        argparse_finite_float,
        require_bounded_float,
        require_finite_float,
    )


def format_inventory_table(report: Dict[str, Any], width: Optional[int] = None) -> str:
    w = resolve_terminal_width(width)
    tier = select_layout_tier(w)
    sysfs = report["sysfs"]
    bridge = report.get("android_bridge")
    if isinstance(bridge, dict):
        bridge_val = (
            f"{bridge['status']} ({bridge['bridge_path']}"
            + (f" - {bridge['error']}" if bridge.get("error") else "")
            + ")"
        )
    else:
        bridge_val = "DISABLED (sysfs-only mode)"

    lines: List[str] = []
    lines.extend(
        render_banner(
            "Ghost Deck Lab 9-DOF & Barometer Hardware Feasibility Probe",
            width=w,
            compact_title="Ghost Deck 9-DOF & Baro Probe",
        )
    )
    meta_items = [
        (
            "sysfs mount",
            f"{'OK' if sysfs['mounted'] else 'UNAVAILABLE'} ({sysfs['sys_root']} - {sysfs['reason']})",
        ),
        ("android brg", bridge_val),
        ("input devs", len(report["discovered_input_devices"])),
        ("sysfs nodes", len(report["discovered_sysfs_sensors"])),
        ("iio devices", len(report["discovered_iio_devices"])),
    ]
    lines.extend(render_kv_section(meta_items, width=w, label_width=11))
    lines.append("")

    columns = [
        TableColumn("sensor", "SENSOR", min_width=6, max_width=8, weight=1, wrap=False),
        TableColumn("status", "STATUS", min_width=10, max_width=28, weight=3, wrap=True),
        TableColumn(
            "source",
            "SOURCE",
            min_width=14 if tier == TIER_WIDE else 8,
            max_width=14,
            weight=2,
            wrap=True,
        ),
        TableColumn("scale", "SCALE", min_width=10, max_width=26, weight=2, wrap=True),
        TableColumn("node", "NODE / PATH", min_width=11, max_width=None, weight=4, wrap=True),
    ]
    rows: List[Dict[str, Any]] = []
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
        row: Dict[str, Any] = {
            "sensor": stype,
            "status": s["status"],
            "source": s["source_kind"],
            "scale": scale_str,
            "node": node_info,
        }
        if s["sysfs_enable_path"]:
            row["_notes"] = [("enable", s["sysfs_enable_path"])]
        rows.append(row)

    lines.extend(
        render_table(
            columns,
            rows,
            width=w,
            card_title_key="sensor",
            row_notes_key="_notes",
        )
    )

    if "activation_test" in report:
        lines.append("")
        lines.extend(wrap_text("Activation test (enabled then cleanly disabled):", w))
        if tier == TIER_NARROW:
            act_cards = []
            for item in report["activation_test"]:
                fields = [
                    ("enabled", item["enabled"]),
                    ("disabled", item["disabled"]),
                    ("path", item["enable_path"]),
                ]
                if item.get("error"):
                    fields.append(("error", item["error"]))
                act_cards.append((item["sensor_type"], fields))
            lines.extend(render_kv_cards(act_cards, width=w))
        else:
            for item in report["activation_test"]:
                act_text = (
                    f"{item['sensor_type']}: enabled={item['enabled']} "
                    f"disabled={item['disabled']} path={item['enable_path']}"
                    + (f" error={item['error']}" if item.get("error") else "")
                )
                lines.extend(
                    wrap_text(
                        act_text,
                        w,
                        initial_indent="  ",
                        subsequent_indent="    ",
                    )
                )
    return "\n".join(lines)


def run_probe(
    sys_root: str = "/sys",
    proc_root: str = "/proc",
    dev_root: str = "/dev",
    test_enable: bool = False,
    *,
    bridge_dir: Optional[str] = None,
    bridge_socket: Optional[str] = None,
    bridge_socket_timeout_sec: float = DEFAULT_BRIDGE_SOCKET_TIMEOUT_SEC,
    bridge_stale_sec: float = DEFAULT_BRIDGE_STALE_SEC,
    backend_mode: str = "auto",
    now: Optional[float] = None,
) -> Dict[str, Any]:
    validated_bridge_stale_sec = require_bounded_float(
        bridge_stale_sec, "bridge_stale_sec", min_value=0.1, clamp=True
    )
    validated_now = require_finite_float(now, "now") if now is not None else None
    inventory = probe_hardware(
        sys_root=sys_root,
        proc_root=proc_root,
        dev_root=dev_root,
        bridge_dir=bridge_dir,
        bridge_socket=bridge_socket,
        bridge_socket_timeout_sec=bridge_socket_timeout_sec,
        bridge_stale_sec=validated_bridge_stale_sec,
        backend_mode=backend_mode,
        now=validated_now,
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
        "--bridge-socket",
        default=None,
        help=(
            "Android SensorManager abstract Unix socket name "
            f"(default: @{DEFAULT_BRIDGE_SOCKET}, or env DECK_LAB_SENSOR_BRIDGE_SOCKET)."
        ),
    )
    parser.add_argument(
        "--bridge-socket-timeout-sec",
        type=argparse_finite_float,
        default=DEFAULT_BRIDGE_SOCKET_TIMEOUT_SEC,
        help="Non-blocking socket connect/read timeout in seconds.",
    )
    parser.add_argument(
        "--bridge-dir",
        default=None,
        help="Optional legacy file-bridge directory override (disables socket transport unless --bridge-socket is set).",
    )
    parser.add_argument(
        "--bridge-stale-sec",
        type=argparse_finite_float,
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
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    report = run_probe(
        sys_root=args.sys_root,
        proc_root=args.proc_root,
        dev_root=args.dev_root,
        test_enable=args.test_enable,
        bridge_dir=args.bridge_dir,
        bridge_socket=args.bridge_socket,
        bridge_socket_timeout_sec=args.bridge_socket_timeout_sec,
        bridge_stale_sec=args.bridge_stale_sec,
        backend_mode=args.backend,
    )
    if args.output:
        atomic_write_json(args.output, report)
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(format_inventory_table(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
