#!/usr/bin/env python3
"""Graduation gate evaluator for promoting power_profile lab module into production.

Modeled on ``deck/lab/gnss_probe/gates.py`` and ``deck/lab/vault_sentinel/gates.py``.
Evaluates either recorded artifacts under ``deck/lab/power_profile/out/`` or a
live/mock sysfs tree (``--sys-root`` / ``--proc-root`` / ``--dry-run``) against:

- Gate 1: Sysfs preflight (full ``/sys`` or targeted bind-mounted subtrees),
          writable ``cpufreq`` governor, ``devfreq`` availability, and at least
          one writable PMIC charging control node.
- Gate 2: Thermal sensor readability and scaling (matching
          ``deck/deck_server.py:L309-L327``) plus real battery telemetry
          (capacity + mW).
- Gate 3: 20-minute (1200s) soak test keeps combined pipeline RSS < 350 MB with
          zero OOM events.
- Gate 4: Production promotion into ``boot/99-deck.sh``,
          ``deck/deck_server.py``, and ``deck/deck_supervisor.py`` (BLOCKED
          until Gates 1–3 all PASS).
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

if __package__ in (None, ""):
    sys.path.insert(
        0,
        str(Path(__file__).resolve().parent.parent.parent.parent),
    )

from deck.lab.gates import (
    DEFAULT_MIN_SOAK_DURATION_SEC,
    DEFAULT_RSS_BUDGET_MB,
    assemble_gate_report,
    evaluate_soak_gate,
    run_gates_cli,
)
from deck.lab.power_profile import (
    DEFAULT_MANIFEST_PATH,
    DEFAULT_OUT_DIR,
    ENV_OPT_IN,
    STATUS_OK,
)
from deck.lab.power_profile.probe import run_capability_probe
from deck.lab.runtime import load_json_opt

DEFAULT_SOAK_FILENAME = "latest_soak.json"
MIN_SOAK_DURATION_SEC = DEFAULT_MIN_SOAK_DURATION_SEC
RSS_BUDGET_MB = DEFAULT_RSS_BUDGET_MB


def _load_or_probe_manifest(
    out_dir: Path,
    *,
    sys_root: Optional[str] = None,
    proc_root: str = "/proc",
    access_fn: Callable[[str, int], bool] = os.access,
) -> Optional[Dict[str, Any]]:
    """Return a capability manifest via live/mock probe or recorded artifact."""
    if sys_root is not None:
        return run_capability_probe(
            sys_root=sys_root,
            proc_root=proc_root,
            env={ENV_OPT_IN: "1"},
            access_fn=access_fn,
            manifest_out=None,
        )
    manifest_path = out_dir / Path(DEFAULT_MANIFEST_PATH).name
    return load_json_opt(manifest_path)


def evaluate_gate_1(
    out_dir: Path,
    *,
    sys_root: Optional[str] = None,
    proc_root: str = "/proc",
    manifest: Optional[Dict[str, Any]] = None,
    access_fn: Callable[[str, int], bool] = os.access,
) -> Dict[str, Any]:
    """Gate 1: Sysfs preflight, cpufreq/devfreq availability, and PMIC writability."""
    gate_name = "sysfs_preflight_and_controls"
    data = (
        manifest
        if manifest is not None
        else _load_or_probe_manifest(
            out_dir, sys_root=sys_root, proc_root=proc_root, access_fn=access_fn
        )
    )
    if not data:
        manifest_path = out_dir / Path(DEFAULT_MANIFEST_PATH).name
        return {
            "gate": 1,
            "name": gate_name,
            "status": "PENDING",
            "reason": f"no capability manifest found at {manifest_path}",
        }

    sysfs = data.get("sysfs") or {}
    cpufreq = data.get("cpufreq") or {}
    devfreq = data.get("devfreq") or {}
    power_supply = data.get("power_supply") or {}

    sysfs_ok = bool(sysfs.get("available")) and data.get("status") == STATUS_OK
    writable_cpu_govs = list(cpufreq.get("writable_governor_paths") or [])
    cpufreq_ok = bool(cpufreq.get("present")) and len(writable_cpu_govs) > 0
    devfreq_count = int(devfreq.get("device_count") or 0)
    devfreq_ok = bool(devfreq.get("present")) and devfreq_count > 0
    writable_devfreq = list(devfreq.get("writable_controls") or [])
    writable_pmic = list(power_supply.get("writable_pmic_controls") or [])
    pmic_ok = len(writable_pmic) > 0

    failures: List[str] = []
    if not sysfs_ok:
        failures.append(
            f"sysfs preflight unavailable ({sysfs.get('reason') or data.get('reason')})"
        )
    if not cpufreq_ok:
        failures.append("no writable cpufreq scaling_governor found")
    if not devfreq_ok:
        failures.append("no devfreq devices found under /sys/class/devfreq")
    if not pmic_ok:
        failures.append("no writable PMIC charging control found")

    details: Dict[str, Any] = {
        "sysfs_mount_mode": sysfs.get("mount_mode"),
        "mounted_subtrees": list(sysfs.get("mounted_subtrees") or []),
        "cpu_count": int(cpufreq.get("cpu_count") or 0),
        "writable_cpu_governor_count": len(writable_cpu_govs),
        "devfreq_device_count": devfreq_count,
        "writable_devfreq_control_count": len(writable_devfreq),
        "writable_pmic_controls": [
            item.get("key") for item in writable_pmic if isinstance(item, dict)
        ],
        "checks": {
            "sysfs_available": sysfs_ok,
            "cpufreq_writable": cpufreq_ok,
            "devfreq_present": devfreq_ok,
            "pmic_writable": pmic_ok,
        },
    }

    if failures:
        return {
            "gate": 1,
            "name": gate_name,
            "status": "FAIL",
            "reason": "; ".join(failures),
            **details,
        }

    return {
        "gate": 1,
        "name": gate_name,
        "status": "PASS",
        "reason": (
            f"sysfs ready ({sysfs.get('mount_mode') or 'direct'}), "
            f"{len(writable_cpu_govs)} writable cpufreq governor(s), "
            f"{devfreq_count} devfreq device(s), "
            f"{len(writable_pmic)} writable PMIC control(s)"
        ),
        **details,
    }


def evaluate_gate_2(
    out_dir: Path,
    *,
    sys_root: Optional[str] = None,
    proc_root: str = "/proc",
    manifest: Optional[Dict[str, Any]] = None,
    access_fn: Callable[[str, int], bool] = os.access,
) -> Dict[str, Any]:
    """Gate 2: Thermal sensor readability/scaling and real battery telemetry."""
    gate_name = "thermal_and_telemetry_readability"
    data = (
        manifest
        if manifest is not None
        else _load_or_probe_manifest(
            out_dir, sys_root=sys_root, proc_root=proc_root, access_fn=access_fn
        )
    )
    if not data:
        manifest_path = out_dir / Path(DEFAULT_MANIFEST_PATH).name
        return {
            "gate": 2,
            "name": gate_name,
            "status": "PENDING",
            "reason": f"no capability manifest found at {manifest_path}",
        }

    sysfs = data.get("sysfs") or {}
    if not sysfs.get("available") or data.get("status") != STATUS_OK:
        return {
            "gate": 2,
            "name": gate_name,
            "status": "FAIL",
            "reason": (
                f"sysfs unavailable ({sysfs.get('reason') or data.get('reason')}); "
                "cannot read thermal zones or battery telemetry"
            ),
            "thermal_zone_count": 0,
        }

    zones = list(data.get("thermal_zones") or [])
    telemetry = data.get("telemetry") or {}
    battery = telemetry.get("battery") or {}
    capacity_pct = battery.get("capacity_pct")
    battery_mw = telemetry.get("mW")
    zram_present = data.get("zram") is not None

    failures: List[str] = []
    if not zones:
        failures.append("no readable scaled thermal zones found")
    else:
        for z in zones:
            z_name = str(z.get("zone") or "")
            z_c = z.get("c")
            if z_name.startswith("pa_therm"):
                failures.append(f"unconnected thermal zone {z_name} was not filtered")
            if not isinstance(z_c, (int, float)) or not (0.0 < float(z_c) < 90.0):
                failures.append(f"thermal zone {z_name} out of valid range: {z_c}")

    if not isinstance(capacity_pct, int) or not (0 <= capacity_pct <= 100):
        failures.append(f"battery capacity_pct unreadable or invalid ({capacity_pct})")
    if not isinstance(battery_mw, (int, float)):
        failures.append("battery mW telemetry unreadable (None)")

    details: Dict[str, Any] = {
        "thermal_zone_count": len(zones),
        "max_temp_c": telemetry.get("max_temp_c"),
        "battery_capacity_pct": capacity_pct,
        "battery_mw": battery_mw,
        "zram_present": zram_present,
    }

    if failures:
        return {
            "gate": 2,
            "name": gate_name,
            "status": "FAIL",
            "reason": "; ".join(failures),
            **details,
        }

    return {
        "gate": 2,
        "name": gate_name,
        "status": "PASS",
        "reason": (
            f"verified {len(zones)} scaled thermal zone(s) "
            f"(max {telemetry.get('max_temp_c')} C) and real battery telemetry "
            f"(capacity={capacity_pct}%, mW={battery_mw})"
        ),
        **details,
    }


def evaluate_gate_3(out_dir: Path) -> Dict[str, Any]:
    """Gate 3: 20-minute soak keeps combined pipeline RSS < 350 MB with zero OOM events."""
    return evaluate_soak_gate(
        out_dir,
        gate_number=3,
        gate_name="soak_20m_rss_under_350mb",
        soak_filename=DEFAULT_SOAK_FILENAME,
        min_duration_sec=MIN_SOAK_DURATION_SEC,
        rss_budget_mb=RSS_BUDGET_MB,
        use_nominal_duration=True,
    )


def evaluate_all_gates(
    out_dir: Path = Path(DEFAULT_OUT_DIR),
    *,
    sys_root: Optional[str] = None,
    proc_root: str = "/proc",
    access_fn: Callable[[str, int], bool] = os.access,
) -> Dict[str, Any]:
    manifest = _load_or_probe_manifest(
        out_dir, sys_root=sys_root, proc_root=proc_root, access_fn=access_fn
    )
    g1 = evaluate_gate_1(
        out_dir,
        sys_root=sys_root,
        proc_root=proc_root,
        manifest=manifest,
        access_fn=access_fn,
    )
    g2 = evaluate_gate_2(
        out_dir,
        sys_root=sys_root,
        proc_root=proc_root,
        manifest=manifest,
        access_fn=access_fn,
    )
    g3 = evaluate_gate_3(out_dir)
    return assemble_gate_report(
        out_dir,
        [g1, g2, g3],
        gate4_name="production_promotion",
        ready_reason=(
            "Gates 1-3 passed; eligible for production promotion into boot/99-deck.sh, "
            "deck/deck_server.py, and deck/deck_supervisor.py"
        ),
        targets=[
            "boot/99-deck.sh (targeted power/thermal sysfs subtree bind-mounts)",
            "deck/deck_server.py (battery guard state & power/thermal telemetry)",
            "deck/deck_supervisor.py (power profile & battery guard lifecycle)",
        ],
    )


def _add_power_cli_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--sys-root",
        default=None,
        help=(
            "Inspect a live or mock sysfs root read-only instead of reading "
            "capability_manifest.json from --out-dir."
        ),
    )
    parser.add_argument(
        "--proc-root",
        default="/proc",
        help="Procfs root containing mounts file when using --sys-root or --dry-run.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run read-only live/mock sysfs preflight without writing any files.",
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    def _eval(args: argparse.Namespace) -> Dict[str, Any]:
        effective_sys_root = args.sys_root
        if args.dry_run and effective_sys_root is None:
            effective_sys_root = "/sys"
        return evaluate_all_gates(
            out_dir=args.out_dir,
            sys_root=effective_sys_root,
            proc_root=args.proc_root,
        )

    return run_gates_cli(
        description="Evaluate power_profile lab graduation gates (Gates 1-4).",
        banner="POWER-PROFILE GATES",
        default_out_dir=Path(DEFAULT_OUT_DIR),
        evaluate_fn=_eval,
        extra_args_fn=_add_power_cli_args,
        argv=argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
