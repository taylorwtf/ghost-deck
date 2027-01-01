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
    validate_finite_seconds,
)

_CPU_INDEX_RE = re.compile(r"cpu(\d+)$")


def _cpu_sort_key(path: str) -> tuple[int, str]:
    base = os.path.basename(os.path.dirname(path))
    m = _CPU_INDEX_RE.search(base)
    return (int(m.group(1)) if m else 9999, path)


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
        parsed_capacity = int(data["capacity"]) if data["capacity"] is not None else None
    except ValueError:
        parsed_capacity = None
    data["capacity_pct"] = (
        parsed_capacity
        if parsed_capacity is not None and 0 <= parsed_capacity <= 100
        else None
    )
    return data


def _parse_optional_int(raw: Optional[str]) -> Optional[int]:
    """Parse a sysfs integer string, returning None if missing or non-numeric."""
    if raw is None or raw == "":
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _parse_optional_bool(raw: Optional[str]) -> Optional[bool]:
    """Parse a 0/1 sysfs flag into an optional boolean, returning None otherwise."""
    val = _parse_optional_int(raw)
    if val in (0, 1):
        return bool(val)
    return None


def _summarize_numeric(values: Sequence[float | int]) -> Dict[str, Any]:
    """Return min/max/mean summary stats or None fields when values is empty."""
    if not values:
        return {"min": None, "max": None, "mean": None}
    return {
        "min": min(values),
        "max": max(values),
        "mean": round(sum(values) / len(values), 2),
    }


def read_usb_telemetry(sys_root: str = "/sys") -> Dict[str, Any]:
    """Read real USB power-supply telemetry from ``/sys/class/power_supply/usb/*``.

    Reads all attributes in ``USB_TELEMETRY_ATTRS`` using ``safe_read_text``,
    parses ``online``/``present`` into optional booleans and numeric attributes
    into optional integers, and computes ``mW`` only when both ``voltage_now``
    and ``current_now`` are valid integers. Missing, unreadable, or non-numeric
    fields are reported as ``None`` (ZERO-MOCK, SELF-HEALING).
    """
    usb_dir = os.path.join(sys_root, "class", "power_supply", "usb")
    raw_values: Dict[str, Optional[str]] = {}
    for attr in USB_TELEMETRY_ATTRS:
        try:
            raw_values[attr] = safe_read_text(os.path.join(usb_dir, attr))
        except OSError:
            raw_values[attr] = None

    data: Dict[str, Any] = {}
    for attr in USB_TELEMETRY_ATTRS:
        raw = raw_values.get(attr)
        if attr in ("online", "present"):
            data[attr] = _parse_optional_bool(raw)
        elif attr == "type":
            data[attr] = raw if raw else None
        else:
            data[attr] = _parse_optional_int(raw)

    voltage_now = data.get("voltage_now")
    current_now = data.get("current_now")
    if (
        isinstance(voltage_now, int)
        and not isinstance(voltage_now, bool)
        and isinstance(current_now, int)
        and not isinstance(current_now, bool)
    ):
        data["mW"] = int(int(current_now) * int(voltage_now) / 1e9)
    else:
        data["mW"] = None
    return data


def compute_charge_path_metrics(
    battery: Optional[Mapping[str, Any]],
    usb: Optional[Mapping[str, Any]],
) -> Dict[str, Any]:
    """Derive charge-path metrics from real battery and USB telemetry readings.

    Uses ``battery["status"]`` to normalize charge vs. discharge polarity across
    kernel conventions (e.g., Qualcomm negative-when-charging vs. standard
    positive-when-charging). Returns ``None`` for derived metrics whenever
    required inputs are missing, USB is offline, or USB input power is <= 0.
    """
    bat_map = battery if isinstance(battery, Mapping) else {}
    usb_map = usb if isinstance(usb, Mapping) else {}

    raw_online = usb_map.get("online")
    usb_online: Optional[bool]
    if isinstance(raw_online, bool):
        usb_online = raw_online
    elif isinstance(raw_online, int) and raw_online in (0, 1):
        usb_online = bool(raw_online)
    elif isinstance(raw_online, str):
        usb_online = _parse_optional_bool(raw_online.strip())
    else:
        usb_online = None

    raw_usb_mw = usb_map.get("mW")
    usb_mw = (
        raw_usb_mw
        if isinstance(raw_usb_mw, int) and not isinstance(raw_usb_mw, bool)
        else None
    )

    raw_bat_mw = bat_map.get("mW")
    bat_mw = (
        raw_bat_mw
        if isinstance(raw_bat_mw, int) and not isinstance(raw_bat_mw, bool)
        else None
    )

    net_system_mw: Optional[int] = None
    charge_efficiency_pct: Optional[float] = None

    raw_status = bat_map.get("status")
    status_norm = (
        raw_status.strip().lower()
        if isinstance(raw_status, str) and raw_status.strip()
        else None
    )

    if (
        usb_online is True
        and usb_mw is not None
        and usb_mw > 0
        and bat_mw is not None
        and status_norm is not None
    ):
        if status_norm == "charging":
            bat_charge_mw = abs(bat_mw)
            net_system_mw = usb_mw - bat_charge_mw
            charge_efficiency_pct = round((bat_charge_mw / usb_mw) * 100.0, 2)
        elif status_norm == "discharging":
            net_system_mw = usb_mw + abs(bat_mw)
        elif status_norm == "not charging":
            net_system_mw = usb_mw if bat_mw == 0 else usb_mw + abs(bat_mw)
        elif status_norm == "full":
            if bat_mw == 0:
                net_system_mw = usb_mw

    return {
        "usb_online": usb_online,
        "usb_mW": usb_mw,
        "battery_mW": bat_mw,
        "net_system_mW": net_system_mw,
        "charge_efficiency_pct": charge_efficiency_pct,
    }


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
            "writable_governor_paths": [],
            "cpus": {},
        }

    pattern = os.path.join(sys_root, "devices", "system", "cpu", "cpu*", "cpufreq")
    cpufreq_dirs = sorted(glob.glob(pattern), key=_cpu_sort_key)
    cpus: Dict[str, Dict[str, Any]] = {}
    writable_govs: List[str] = []

    for cdir in cpufreq_dirs:
        cpu_name = os.path.basename(os.path.dirname(cdir))
        if not _CPU_INDEX_RE.match(cpu_name):
            continue
        attrs: Dict[str, Any] = {}
        for attr in CPUFREQ_CONTROL_ATTRS + CPUFREQ_INFO_ATTRS:
            info = inspect_sysfs_node(
                os.path.join(cdir, attr),
                access_fn=access_fn,
                sysfs_available=True,
            )
            attrs[attr] = info
        gov_info = attrs.get("scaling_governor", {})
        if gov_info.get("write_eligible"):
            writable_govs.append(gov_info["path"])
        cpus[cpu_name] = {
            "path": cdir,
            "attributes": attrs,
        }

    return {
        "present": len(cpus) > 0,
        "cpu_count": len(cpus),
        "writable_governor_paths": writable_govs,
        "cpus": cpus,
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
    usb = read_usb_telemetry(sys_root=sys_root)
    charge_path = compute_charge_path_metrics(bat, usb)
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
        "usb": usb,
        "charge_path": charge_path,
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
            "usb_online": telemetry["charge_path"]["usb_online"],
            "usb_mW": telemetry["charge_path"]["usb_mW"],
            "net_system_mW": telemetry["charge_path"]["net_system_mW"],
            "charge_efficiency_pct": telemetry["charge_path"]["charge_efficiency_pct"],
            "usb_mw_stats": _summarize_numeric(
                [telemetry["charge_path"]["usb_mW"]]
                if telemetry["charge_path"]["usb_mW"] is not None
                else []
            ),
            "net_system_mw_stats": _summarize_numeric(
                [telemetry["charge_path"]["net_system_mW"]]
                if telemetry["charge_path"]["net_system_mW"] is not None
                else []
            ),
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
    validated_duration = validate_finite_seconds(
        duration_seconds, "duration_seconds"
    )
    validated_interval = validate_finite_seconds(
        interval_seconds, "interval_seconds"
    )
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

    interval = max(0.05, validated_interval)
    duration = max(0.0, validated_duration)
    start = monotonic_fn()
    deadline = start + duration

    samples = 0
    mw_values: List[int] = []
    temp_values: List[float] = []
    usb_mw_values: List[int] = []
    net_system_mw_values: List[int] = []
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
        cp = snap.get("charge_path") or {}
        if cp.get("usb_mW") is not None:
            usb_mw_values.append(int(cp["usb_mW"]))
        if cp.get("net_system_mW") is not None:
            net_system_mw_values.append(int(cp["net_system_mW"]))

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
        "mw_stats": _summarize_numeric(mw_values),
        "max_temp_c_stats": _summarize_numeric(temp_values),
        "valid_usb_mw_samples": len(usb_mw_values),
        "usb_mw_stats": _summarize_numeric(usb_mw_values),
        "valid_net_system_mw_samples": len(net_system_mw_values),
        "net_system_mw_stats": _summarize_numeric(net_system_mw_values),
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
    try:
        validate_finite_seconds(args.benchmark_seconds, "--benchmark-seconds")
        validate_finite_seconds(args.interval, "--interval")
    except ValueError as exc:
        print(
            json.dumps(
                {
                    "stage": "stage1_benchmark",
                    "status": STATUS_STANDBY,
                    "reason": "invalid_timing_argument",
                    "message": str(exc),
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 2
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
