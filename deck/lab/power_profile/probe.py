#!/usr/bin/env python3
"""Stage 1 read-only sysfs capability probe and real-signal power/thermal benchmark.

Inspects (strictly read-only, zero sysfs writes):
  - ``/sys/devices/system/cpu/cpu*/cpufreq/*``
  - ``/sys/class/devfreq/*`` (``governor``, ``available_governors``, ``min_freq``, ``max_freq``)
  - ``/sys/class/power_supply/battery/*`` (telemetry + PMIC charging controls)
  - ``/sys/class/power_supply/usb/*`` (telemetry + PMIC charging controls)
  - ``/sys/class/thermal/thermal_zone*`` (matching ``deck/deck_server.py:L309-L327``)
  - ``/sys/block/zram0/mm_stat`` (matching ``deck/deck_server.py:L329-L334``)

Requires explicit opt-in ``DECK_LAB_POWER_PROFILE=1``. Without it, or when
``/sys`` is missing/unmounted (e.g., inside the Ubuntu chroot), exits cleanly
with ``STANDBY`` and zero sysfs writes or fabricated values.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

if __package__ in (None, ""):
    sys.path.insert(
        0,
        str(Path(__file__).resolve().parent.parent.parent.parent),
    )

from deck.lab.power_profile import (
    BATTERY_TELEMETRY_ATTRS,
    CPUFREQ_CONTROL_ATTRS,
    CPUFREQ_INFO_ATTRS,
    DEFAULT_BENCHMARK_LOG_PATH,
    DEFAULT_MANIFEST_PATH,
    DEVFREQ_CONTROL_ATTRS,
    DEVFREQ_INFO_ATTRS,
    ENV_OPT_IN,
    PMIC_CONTROL_ATTRS,
    STANDBY_OPT_IN_DISABLED,
    STANDBY_SYSFS_UNAVAILABLE,
    STATUS_OK,
    STATUS_STANDBY,
    UNVERIFIED_HARDWARE_ASSUMPTIONS,
    USB_TELEMETRY_ATTRS,
    VERIFY_UNVERIFIED,
)
from deck.lab.power_profile.io_utils import (
    append_jsonl,
    atomic_write_json,
    check_sysfs_available,
    inspect_sysfs_node,
    is_opt_in_enabled,
    safe_read_text,
    utc_iso,
)

_CPU_INDEX_RE = re.compile(r"cpu(\d+)$")


def _cpu_index(cpu_name: str) -> Optional[int]:
    m = _CPU_INDEX_RE.search(cpu_name)
    return int(m.group(1)) if m else None


def _cpu_sort_key(path: str) -> tuple[int, str]:
    base = os.path.basename(os.path.dirname(path))
    idx = _cpu_index(base)
    return (idx if idx is not None else 9999, path)


def _cpu_name_sort_key(cpu_name: str) -> tuple[int, str]:
    idx = _cpu_index(cpu_name)
    return (idx if idx is not None else 9999, cpu_name)


def parse_cpu_id_list(raw: Optional[str]) -> List[int]:
    """Parse space/comma-separated CPU IDs or ``a-b`` ranges into sorted unique ints."""
    if not raw:
        return []
    ids: set[int] = set()
    for token in re.split(r"[\s,]+", raw.strip()):
        if not token:
            continue
        if "-" in token:
            parts = token.split("-", 1)
            if parts[0].isdigit() and parts[1].isdigit():
                lo, hi = int(parts[0]), int(parts[1])
                if lo <= hi:
                    ids.update(range(lo, hi + 1))
                continue
        if token.isdigit():
            ids.add(int(token))
    return sorted(ids)


def resolve_cpufreq_policy_key(
    cpu_dir: str,
    attrs: Mapping[str, Any],
) -> tuple[str, List[int], List[int], str]:
    """Return ``(policy_key, related_cpus, affected_cpus, real_cdir)`` for a cpufreq dir."""
    real_cdir = os.path.realpath(cpu_dir) if cpu_dir else ""
    related = parse_cpu_id_list(attrs.get("related_cpus", {}).get("value"))
    affected = parse_cpu_id_list(attrs.get("affected_cpus", {}).get("value"))
    if related:
        key = "related:" + ",".join(str(i) for i in related)
    elif affected:
        key = "affected:" + ",".join(str(i) for i in affected)
    else:
        key = f"path:{real_cdir}"
    return key, related, affected, real_cdir


def _has_usable_cpufreq_control(cinfo: Mapping[str, Any]) -> bool:
    attrs = cinfo.get("attributes", {})
    for attr_name in ("scaling_governor", "scaling_min_freq", "scaling_max_freq"):
        node = attrs.get(attr_name, {})
        if node.get("write_eligible") and node.get("value") is not None:
            return True
    return False


def select_cpufreq_policy_leader(
    member_cpus: Sequence[str],
    cpus_map: Mapping[str, Mapping[str, Any]],
) -> str:
    """Select the canonical leader CPU for a shared cpufreq policy.

    Prefers the lowest-numbered online CPU with a usable writable control,
    falling back to the first online CPU, and finally the first member CPU.
    """
    ordered = sorted(member_cpus, key=_cpu_name_sort_key)
    online_members = [
        cpu for cpu in ordered if cpus_map.get(cpu, {}).get("online", True)
    ]
    for cpu in online_members:
        if _has_usable_cpufreq_control(cpus_map.get(cpu, {})):
            return cpu
    if online_members:
        return online_members[0]
    for cpu in ordered:
        if _has_usable_cpufreq_control(cpus_map.get(cpu, {})):
            return cpu
    return ordered[0]


def read_thermal_zones(sys_root: str = "/sys") -> List[Dict[str, Any]]:
    """Read and scale thermal zones using exact ``deck/deck_server.py:L309-L327`` rules."""
    out: List[Dict[str, Any]] = []
    pattern = os.path.join(sys_root, "class", "thermal", "thermal_zone*")
    for zone_dir in sorted(glob.glob(pattern)):
        raw_temp = safe_read_text(os.path.join(zone_dir, "temp"))
        typ = safe_read_text(os.path.join(zone_dir, "type")) or os.path.basename(
            zone_dir
        )
        if not (raw_temp and raw_temp.lstrip("-").isdigit()):
            continue
        val = int(raw_temp)
        if typ.startswith("tsens"):
            scaled = val / 10.0  # msm tsens: deci-degrees
        elif typ in ("xo_therm", "xo_therm_buf", "case_therm"):
            scaled = val / 1.0  # whole degrees
        elif typ.startswith("pa_therm"):
            continue  # unconnected on this board
        else:
            scaled = val / 1000.0  # bms/pmu/charger: milli-degrees
        if 0 < scaled < 90:
            out.append(
                {
                    "zone": typ,
                    "path": zone_dir,
                    "c": round(scaled, 1),
                }
            )
    return out


def read_zram_stats(sys_root: str = "/sys") -> Optional[Dict[str, Any]]:
    """Read ``/sys/block/zram0/mm_stat`` using exact ``deck/deck_server.py:L329-L334`` rules."""
    mm_path = os.path.join(sys_root, "block", "zram0", "mm_stat")
    mm = safe_read_text(mm_path)
    if not mm:
        return None
    parts = mm.split()
    if len(parts) < 5:
        return None
    try:
        orig, compr, same, mem_used, max_used = map(int, parts[:5])
    except ValueError:
        return None
    return {
        "path": mm_path,
        "orig_mb": orig >> 20,
        "compr_mb": compr >> 20,
        "same_pages": same,
        "used_mb": mem_used >> 20,
        "max_used_mb": max_used >> 20,
        "ratio": round(orig / max(compr + same, 1), 2),
    }


def read_battery_telemetry(sys_root: str = "/sys") -> Dict[str, Any]:
    """Read real battery telemetry and compute ``mW`` using ``deck/deck_server.py:L336-L341``."""
    bat_dir = os.path.join(sys_root, "class", "power_supply", "battery")
    data: Dict[str, Any] = {
        k: safe_read_text(os.path.join(bat_dir, k))
        for k in ("capacity", "voltage_now", "current_now", "temp", "status", "charge_full")
    }
    try:
        data["mW"] = int(int(data["current_now"]) * int(data["voltage_now"]) / 1e9)
    except (TypeError, ValueError):
        data["mW"] = None
    try:
        data["capacity_pct"] = int(data["capacity"]) if data["capacity"] is not None else None
    except ValueError:
        data["capacity_pct"] = None
    return data


def probe_cpufreq(
    sys_root: str = "/sys",
    access_fn: Callable[[str, int], bool] = os.access,
    sysfs_available: bool = True,
) -> Dict[str, Any]:
    """Inspect ``/sys/devices/system/cpu/cpu*/cpufreq/*`` read-only."""
    if not sysfs_available:
        return {
            "present": False,
            "cpu_count": 0,
            "policy_count": 0,
            "writable_governor_paths": [],
            "cpus": {},
            "policies": {},
        }

    pattern = os.path.join(sys_root, "devices", "system", "cpu", "cpu*", "cpufreq")
    cpufreq_dirs = sorted(glob.glob(pattern), key=_cpu_sort_key)
    cpus: Dict[str, Dict[str, Any]] = {}
    policy_members: Dict[str, List[str]] = {}
    policy_meta: Dict[str, tuple[List[int], List[int]]] = {}

    for cdir in cpufreq_dirs:
        cpu_name = os.path.basename(os.path.dirname(cdir))
        cpu_idx = _cpu_index(cpu_name)
        if cpu_idx is None:
            continue
        attrs: Dict[str, Any] = {}
        for attr in CPUFREQ_CONTROL_ATTRS + CPUFREQ_INFO_ATTRS:
            info = inspect_sysfs_node(
                os.path.join(cdir, attr),
                access_fn=access_fn,
                sysfs_available=True,
            )
            attrs[attr] = info

        policy_key, related, affected, real_cdir = resolve_cpufreq_policy_key(
            cdir, attrs
        )
        online_raw = safe_read_text(os.path.join(os.path.dirname(cdir), "online"))
        if online_raw == "0":
            is_online = False
        elif affected and cpu_idx not in affected:
            is_online = False
        else:
            is_online = True

        cpus[cpu_name] = {
            "path": cdir,
            "realpath": real_cdir,
            "policy_key": policy_key,
            "online": is_online,
            "attributes": attrs,
        }
        policy_members.setdefault(policy_key, []).append(cpu_name)
        if policy_key not in policy_meta:
            policy_meta[policy_key] = (related, affected)

    policies: Dict[str, Dict[str, Any]] = {}
    writable_govs: List[str] = []
    for policy_key, members in policy_members.items():
        ordered_members = sorted(members, key=_cpu_name_sort_key)
        leader_cpu = select_cpufreq_policy_leader(ordered_members, cpus)
        leader_info = cpus[leader_cpu]
        related, affected = policy_meta[policy_key]
        online_members = [
            cpu for cpu in ordered_members if cpus[cpu].get("online", True)
        ]
        policies[policy_key] = {
            "policy_key": policy_key,
            "leader_cpu": leader_cpu,
            "cpus": ordered_members,
            "online_cpus": online_members,
            "path": leader_info["path"],
            "realpath": leader_info["realpath"],
            "related_cpus": related,
            "affected_cpus": affected,
        }
        gov_info = leader_info["attributes"].get("scaling_governor", {})
        if gov_info.get("write_eligible"):
            writable_govs.append(gov_info["path"])

    return {
        "present": len(cpus) > 0,
        "cpu_count": len(cpus),
        "policy_count": len(policies),
        "writable_governor_paths": writable_govs,
        "cpus": cpus,
        "policies": policies,
    }


def probe_devfreq(
    sys_root: str = "/sys",
    access_fn: Callable[[str, int], bool] = os.access,
    sysfs_available: bool = True,
) -> Dict[str, Any]:
    """Inspect ``/sys/class/devfreq/*`` read-only, tracking verification of controls."""
    if not sysfs_available:
        return {
            "present": False,
            "device_count": 0,
            "verification_status": VERIFY_UNVERIFIED,
            "writable_controls": [],
            "devices": {},
        }

    devfreq_root = os.path.join(sys_root, "class", "devfreq")
    devices: Dict[str, Dict[str, Any]] = {}
    writable_controls: List[Dict[str, str]] = []

    if os.path.isdir(devfreq_root):
        try:
            names = sorted(os.listdir(devfreq_root))
        except OSError:
            names = []
        for name in names:
            ddir = os.path.join(devfreq_root, name)
            if not os.path.isdir(ddir):
                continue
            attrs: Dict[str, Any] = {}
            for attr in DEVFREQ_CONTROL_ATTRS + DEVFREQ_INFO_ATTRS:
                info = inspect_sysfs_node(
                    os.path.join(ddir, attr),
                    access_fn=access_fn,
                    sysfs_available=True,
                )
                attrs[attr] = info
                if attr in DEVFREQ_CONTROL_ATTRS and info.get("write_eligible"):
                    writable_controls.append(
                        {"device": name, "attribute": attr, "path": info["path"]}
                    )
            devices[name] = {
                "path": ddir,
                "attributes": attrs,
            }

    return {
        "present": len(devices) > 0,
        "device_count": len(devices),
        "verification_status": "verified" if devices else "none_found",
        "writable_controls": writable_controls,
        "devices": devices,
    }


def probe_power_supplies(
    sys_root: str = "/sys",
    access_fn: Callable[[str, int], bool] = os.access,
    sysfs_available: bool = True,
) -> Dict[str, Any]:
    """Inspect ``battery`` and ``usb`` power supplies and PMIC charging control write eligibility."""
    ps_root = os.path.join(sys_root, "class", "power_supply")
    bat_dir = os.path.join(ps_root, "battery")
    usb_dir = os.path.join(ps_root, "usb")

    battery_attrs: Dict[str, Any] = {}
    usb_attrs: Dict[str, Any] = {}
    pmic_controls: Dict[str, Dict[str, Any]] = {}
    writable_pmic_controls: List[Dict[str, str]] = []

    for attr in BATTERY_TELEMETRY_ATTRS:
        battery_attrs[attr] = inspect_sysfs_node(
            os.path.join(bat_dir, attr),
            access_fn=access_fn,
            sysfs_available=sysfs_available,
        )

    for attr in USB_TELEMETRY_ATTRS:
        usb_attrs[attr] = inspect_sysfs_node(
            os.path.join(usb_dir, attr),
            access_fn=access_fn,
            sysfs_available=sysfs_available,
        )

    for supply_name, supply_dir in (("battery", bat_dir), ("usb", usb_dir)):
        for attr in PMIC_CONTROL_ATTRS:
            key = f"{supply_name}/{attr}"
            info = inspect_sysfs_node(
                os.path.join(supply_dir, attr),
                access_fn=access_fn,
                sysfs_available=sysfs_available,
            )
            pmic_controls[key] = info
            if info.get("write_eligible"):
                writable_pmic_controls.append(
                    {
                        "key": key,
                        "supply": supply_name,
                        "attribute": attr,
                        "path": info["path"],
                    }
                )

    return {
        "battery_present": sysfs_available and os.path.isdir(bat_dir),
        "usb_present": sysfs_available and os.path.isdir(usb_dir),
        "battery": battery_attrs,
        "usb": usb_attrs,
        "pmic_controls": pmic_controls,
        "writable_pmic_controls": writable_pmic_controls,
    }


def sample_telemetry(sys_root: str = "/sys") -> Dict[str, Any]:
    """Capture one real-signal telemetry snapshot (mW, thermals, zram, governors).

    Never synthesizes fake values; missing/unreadable metrics are reported as ``None``
    or empty collections.
    """
    ts = time.time()
    bat = read_battery_telemetry(sys_root=sys_root)
    thermals = read_thermal_zones(sys_root=sys_root)
    zram = read_zram_stats(sys_root=sys_root)
    max_temp_c = max((z["c"] for z in thermals), default=None)

    cpu_govs: Dict[str, Optional[str]] = {}
    pattern = os.path.join(
        sys_root, "devices", "system", "cpu", "cpu*", "cpufreq", "scaling_governor"
    )
    for gpath in sorted(glob.glob(pattern)):
        cpu_name = os.path.basename(os.path.dirname(os.path.dirname(gpath)))
        if _CPU_INDEX_RE.match(cpu_name):
            cpu_govs[cpu_name] = safe_read_text(gpath)

    devfreq_govs: Dict[str, Optional[str]] = {}
    df_root = os.path.join(sys_root, "class", "devfreq")
    if os.path.isdir(df_root):
        try:
            for name in sorted(os.listdir(df_root)):
                gpath = os.path.join(df_root, name, "governor")
                if os.path.isfile(gpath):
                    devfreq_govs[name] = safe_read_text(gpath)
        except OSError:
            pass

    return {
        "ts": round(ts, 3),
        "utc": utc_iso(ts),
        "battery": bat,
        "mW": bat["mW"],
        "thermal_zones": thermals,
        "max_temp_c": max_temp_c,
        "zram": zram,
        "cpu_governors": cpu_govs,
        "devfreq_governors": devfreq_govs,
    }


def run_capability_probe(
    *,
    sys_root: str = "/sys",
    proc_root: str = "/proc",
    env: Optional[Mapping[str, str]] = None,
    access_fn: Callable[[str, int], bool] = os.access,
    manifest_out: Optional[str] = None,
) -> Dict[str, Any]:
    """Run Stage 1 read-only sysfs capability inventory.

    Returns a JSON-serializable manifest dictionary. Writes zero sysfs nodes.
    """
    now = utc_iso()
    if not is_opt_in_enabled(env):
        return {
            "stage": "stage1_probe",
            "status": STATUS_STANDBY,
            "reason": STANDBY_OPT_IN_DISABLED,
            "opt_in_env": ENV_OPT_IN,
            "utc": now,
            "sysfs": {"sys_root": sys_root, "available": False, "reason": "opt_in_disabled"},
            "unverified_hardware_assumptions": list(UNVERIFIED_HARDWARE_ASSUMPTIONS),
            "message": f"Set {ENV_OPT_IN}=1 to enable read-only sysfs probing.",
        }

    sysfs_status = check_sysfs_available(sys_root=sys_root, proc_root=proc_root)
    if not sysfs_status["available"]:
        power_supplies = probe_power_supplies(
            sys_root=sys_root, access_fn=access_fn, sysfs_available=False
        )
        devfreq = probe_devfreq(
            sys_root=sys_root, access_fn=access_fn, sysfs_available=False
        )
        manifest: Dict[str, Any] = {
            "stage": "stage1_probe",
            "status": STATUS_STANDBY,
            "reason": STANDBY_SYSFS_UNAVAILABLE,
            "utc": now,
            "sysfs": sysfs_status,
            "cpufreq": probe_cpufreq(
                sys_root=sys_root, access_fn=access_fn, sysfs_available=False
            ),
            "devfreq": devfreq,
            "power_supply": power_supplies,
            "thermal_zones": [],
            "zram": None,
            "telemetry": None,
            "unverified_hardware_assumptions": list(UNVERIFIED_HARDWARE_ASSUMPTIONS),
            "message": (
                f"Sysfs root {sys_root} is unavailable ({sysfs_status['reason']}); "
                "entering STANDBY without fabricating telemetry."
            ),
        }
        if manifest_out:
            try:
                atomic_write_json(manifest_out, manifest)
            except OSError:
                pass
        return manifest

    cpufreq = probe_cpufreq(sys_root=sys_root, access_fn=access_fn, sysfs_available=True)
    devfreq = probe_devfreq(sys_root=sys_root, access_fn=access_fn, sysfs_available=True)
    power_supplies = probe_power_supplies(
        sys_root=sys_root, access_fn=access_fn, sysfs_available=True
    )
    telemetry = sample_telemetry(sys_root=sys_root)

    manifest = {
        "stage": "stage1_probe",
        "status": STATUS_OK,
        "reason": "probe_complete",
        "utc": now,
        "sysfs": sysfs_status,
        "cpufreq": cpufreq,
        "devfreq": devfreq,
        "power_supply": power_supplies,
        "thermal_zones": telemetry["thermal_zones"],
        "zram": telemetry["zram"],
        "telemetry": telemetry,
        "summary": {
            "cpu_count": cpufreq["cpu_count"],
            "policy_count": cpufreq["policy_count"],
            "writable_cpu_governor_count": len(cpufreq["writable_governor_paths"]),
            "devfreq_device_count": devfreq["device_count"],
            "writable_devfreq_control_count": len(devfreq["writable_controls"]),
            "writable_pmic_control_count": len(power_supplies["writable_pmic_controls"]),
            "writable_pmic_keys": [
                item["key"] for item in power_supplies["writable_pmic_controls"]
            ],
            "thermal_zone_count": len(telemetry["thermal_zones"]),
            "zram_present": telemetry["zram"] is not None,
            "mW": telemetry["mW"],
            "max_temp_c": telemetry["max_temp_c"],
        },
        "unverified_hardware_assumptions": list(UNVERIFIED_HARDWARE_ASSUMPTIONS),
    }

    if manifest_out:
        try:
            atomic_write_json(manifest_out, manifest)
        except OSError as exc:
            manifest["manifest_write_error"] = f"{type(exc).__name__}: {exc}"

    return manifest


def run_benchmark(
    *,
    duration_seconds: float,
    interval_seconds: float = 5.0,
    sys_root: str = "/sys",
    proc_root: str = "/proc",
    log_path: str = DEFAULT_BENCHMARK_LOG_PATH,
    env: Optional[Mapping[str, str]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
    max_samples: Optional[int] = None,
) -> Dict[str, Any]:
    """Run Stage 1 real-signal baseline benchmark, logging mW and thermals to JSONL."""
    if not is_opt_in_enabled(env):
        return {
            "stage": "stage1_benchmark",
            "status": STATUS_STANDBY,
            "reason": STANDBY_OPT_IN_DISABLED,
            "utc": utc_iso(),
            "samples": 0,
            "log_path": log_path,
        }

    sysfs_status = check_sysfs_available(sys_root=sys_root, proc_root=proc_root)
    if not sysfs_status["available"]:
        return {
            "stage": "stage1_benchmark",
            "status": STATUS_STANDBY,
            "reason": STANDBY_SYSFS_UNAVAILABLE,
            "utc": utc_iso(),
            "sysfs": sysfs_status,
            "samples": 0,
            "log_path": log_path,
        }

    interval = max(0.05, float(interval_seconds))
    duration = max(0.0, float(duration_seconds))
    start = monotonic_fn()
    deadline = start + duration

    samples = 0
    mw_values: List[int] = []
    temp_values: List[float] = []
    write_errors: List[str] = []

    while True:
        snap = sample_telemetry(sys_root=sys_root)
        record = {
            "event": "baseline_sample",
            "sample_index": samples,
            **snap,
        }
        try:
            append_jsonl(log_path, record)
        except OSError as exc:
            write_errors.append(f"{type(exc).__name__}: {exc}")

        samples += 1
        if snap["mW"] is not None:
            mw_values.append(int(snap["mW"]))
        if snap["max_temp_c"] is not None:
            temp_values.append(float(snap["max_temp_c"]))

        if max_samples is not None and samples >= max_samples:
            break
        now_mono = monotonic_fn()
        if now_mono >= deadline:
            break
        remaining = deadline - now_mono
        sleep_fn(min(interval, remaining))

    return {
        "stage": "stage1_benchmark",
        "status": STATUS_OK,
        "reason": "benchmark_complete",
        "utc": utc_iso(),
        "log_path": log_path,
        "duration_seconds": round(monotonic_fn() - start, 3),
        "samples": samples,
        "valid_mw_samples": len(mw_values),
        "mw_stats": {
            "min": min(mw_values) if mw_values else None,
            "max": max(mw_values) if mw_values else None,
            "mean": round(sum(mw_values) / len(mw_values), 2) if mw_values else None,
        },
        "max_temp_c_stats": {
            "min": min(temp_values) if temp_values else None,
            "max": max(temp_values) if temp_values else None,
            "mean": round(sum(temp_values) / len(temp_values), 2) if temp_values else None,
        },
        "write_errors": write_errors,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Stage 1 read-only sysfs capability probe and real-signal mW/thermal "
            "benchmark (requires DECK_LAB_POWER_PROFILE=1)."
        )
    )
    parser.add_argument(
        "--sys-root",
        default="/sys",
        help="Sysfs root path (default: /sys).",
    )
    parser.add_argument(
        "--proc-root",
        default="/proc",
        help="Procfs root path for /proc/mounts check (default: /proc).",
    )
    parser.add_argument(
        "--manifest-out",
        default=None,
        help=f"Optional path to write JSON capability manifest (e.g. {DEFAULT_MANIFEST_PATH}).",
    )
    parser.add_argument(
        "--benchmark-seconds",
        type=float,
        default=0.0,
        help="If > 0, run real-signal baseline mW/thermal benchmark for N seconds.",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=5.0,
        help="Sampling interval in seconds for benchmark mode (default: 5.0).",
    )
    parser.add_argument(
        "--log-path",
        default=DEFAULT_BENCHMARK_LOG_PATH,
        help=f"JSONL log file for benchmark samples (default: {DEFAULT_BENCHMARK_LOG_PATH}).",
    )
    parser.add_argument(
        "--max-samples",
        type=int,
        default=None,
        help="Optional cap on benchmark sample count.",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    manifest = run_capability_probe(
        sys_root=args.sys_root,
        proc_root=args.proc_root,
        manifest_out=args.manifest_out,
    )
    output: Dict[str, Any] = manifest
    if args.benchmark_seconds > 0 and manifest["status"] == STATUS_OK:
        bench = run_benchmark(
            duration_seconds=args.benchmark_seconds,
            interval_seconds=args.interval,
            sys_root=args.sys_root,
            proc_root=args.proc_root,
            log_path=args.log_path,
            max_samples=args.max_samples,
        )
        output = {
            "status": bench["status"],
            "probe": manifest,
            "benchmark": bench,
        }
    print(json.dumps(output, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
