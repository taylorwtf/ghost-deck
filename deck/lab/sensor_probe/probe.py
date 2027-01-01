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
from typing import Any, Callable, Dict, List, Optional, Tuple

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))))

try:
    from deck.brand import (
        add_banner_args,
        print_banner as print_brand_banner,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _deck_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    if _deck_dir not in sys.path:
        sys.path.insert(0, _deck_dir)
    from brand import (  # type: ignore
        add_banner_args,
        print_banner as print_brand_banner,
    )

from deck.lab.sensor_probe import (
    DEFAULT_BRIDGE_STALE_SEC,
    DEFAULT_DUMPSYS_TIMEOUT_SEC,
    SENSOR_TYPES,
    STATUS_READY,
    STATUS_STANDBY_ENABLE_FAILED,
    get_bridge_dir,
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
        argparse_positive_float,
        require_bounded_float,
        require_finite_float,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _lab_dir not in sys.path:
        sys.path.append(_lab_dir)
    from validation import (  # type: ignore
        argparse_finite_float,
        argparse_positive_float,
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

    dumpsys = report.get("dumpsys_sensorservice")
    if isinstance(dumpsys, dict):
        if dumpsys.get("available"):
            dumpsys_val = (
                f"OK ({dumpsys.get('sensor_count', 0)} sensors, "
                f"{len(dumpsys.get('active_sensor_names') or [])} active)"
            )
        else:
            dumpsys_val = f"UNAVAILABLE ({dumpsys.get('error') or 'unavailable'})"
    else:
        dumpsys_val = "NOT INVOKED"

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
        ("dumpsys", dumpsys_val),
        ("input devs", len(report["discovered_input_devices"])),
        ("sysfs nodes", len(report["discovered_sysfs_sensors"])),
        ("iio devices", len(report["discovered_iio_devices"])),
    ]
    lines.extend(render_kv_section(meta_items, width=w, label_width=11))
    lines.append("")

    columns = [
        TableColumn("sensor", "SENSOR", min_width=6, max_width=8, weight=1, wrap=False),
        TableColumn("status", "STATUS", min_width=10, max_width=30, weight=3, wrap=True),
        TableColumn(
            "source",
            "SOURCE",
            min_width=14 if tier == TIER_WIDE else 8,
            max_width=21,
            weight=2,
            wrap=True,
        ),
        TableColumn("scale", "SCALE", min_width=10, max_width=26, weight=2, wrap=True),
        TableColumn("node", "NODE / PATH", min_width=11, max_width=None, weight=4, wrap=True),
    ]
    rows: List[Dict[str, Any]] = []
    for stype in SENSOR_TYPES:
        s = report["sensors"][stype]
        ds = s.get("dumpsys_sensor")
        ds_node = None
        if isinstance(ds, dict) and ds.get("name"):
            ds_node = f"{ds['name']} ({ds['handle']})" if ds.get("handle") else ds["name"]
        node_info = (
            s.get("bridge_path")
            or s["iio_device_path"]
            or s["evdev_path"]
            or s["sysfs_enable_path"]
            or ds_node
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
        notes = []
        if s["sysfs_enable_path"]:
            notes.append(("enable", s["sysfs_enable_path"]))
        if isinstance(ds, dict):
            ds_parts = []
            if ds.get("vendor"):
                ds_parts.append(f"vendor={ds['vendor']}")
            if ds.get("max_range") is not None:
                ds_parts.append(f"maxRange={ds['max_range']}")
            if ds.get("min_delay_us") is not None:
                ds_parts.append(f"minDelay={ds['min_delay_us']}us")
            if ds_parts:
                notes.append(("dumpsys", ", ".join(ds_parts)))
        if notes:
            row["_notes"] = notes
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
    bridge_stale_sec: float = DEFAULT_BRIDGE_STALE_SEC,
    backend_mode: str = "auto",
    now: Optional[float] = None,
    dumpsys_timeout_s: float = DEFAULT_DUMPSYS_TIMEOUT_SEC,
    enable_dumpsys_fallback: bool = True,
    dumpsys_runner: Optional[Callable[[List[str], float], Tuple[int, str, str]]] = None,
) -> Dict[str, Any]:
    validated_bridge_stale_sec = require_bounded_float(
        bridge_stale_sec, "bridge_stale_sec", min_value=0.1, clamp=True
    )
    validated_dumpsys_timeout_s = require_bounded_float(
        dumpsys_timeout_s, "dumpsys_timeout_s", min_value=0.1, clamp=True
    )
    validated_now = require_finite_float(now, "now") if now is not None else None
    inventory = probe_hardware(
        sys_root=sys_root,
        proc_root=proc_root,
        dev_root=dev_root,
        bridge_dir=bridge_dir,
        bridge_stale_sec=validated_bridge_stale_sec,
        backend_mode=backend_mode,
        now=validated_now,
        dumpsys_timeout_s=validated_dumpsys_timeout_s,
        enable_dumpsys_fallback=enable_dumpsys_fallback,
        dumpsys_runner=dumpsys_runner,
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
        type=argparse_finite_float,
        default=DEFAULT_BRIDGE_STALE_SEC,
        help="Maximum bridge snapshot age in seconds before reporting STANDBY_BRIDGE_STALE.",
    )
    parser.add_argument(
        "--backend",
        choices=("auto", "sysfs", "bridge"),
        default="auto",
        help="Discovery backend mode: auto (sysfs/evdev + bridge + dumpsys fallback), sysfs, or bridge.",
    )
    parser.add_argument(
        "--dumpsys-timeout",
        type=argparse_positive_float,
        default=DEFAULT_DUMPSYS_TIMEOUT_SEC,
        help="Timeout in seconds for read-only dumpsys sensorservice fallback probe.",
    )
    parser.add_argument(
        "--no-dumpsys",
        action="store_true",
        help="Disable read-only dumpsys sensorservice fallback when /sys or IIO nodes are absent.",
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
        dumpsys_timeout_s=args.dumpsys_timeout,
        enable_dumpsys_fallback=not args.no_dumpsys,
    )
    if args.output:
        atomic_write_json(args.output, report)
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print_brand_banner(
            "sensor-probe",
            "9-DOF & Barometer Hardware Feasibility Probe",
            json_mode=args.json,
            quiet=args.quiet,
            no_banner=args.no_banner,
        )
        print(format_inventory_table(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
