"""Hardware feasibility discovery, sysfs/IIO scale probing, and sensor activation.

Inspects:
  - /sys mount status via /proc/mounts and directory population
  - /sys/class/sensors/*/enable (and sibling resolution/scale/name attributes)
  - /sys/bus/iio/devices/iio:device* (raw/input/scale/offset/enable attributes)
  - /proc/bus/input/devices -> /dev/input/event* mappings

All paths accept configurable roots (sys_root, proc_root, dev_root) for chroot
execution and deterministic unit testing.
"""
from __future__ import annotations

import dataclasses
import glob
import os
import re
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

try:
    from deck.sensor_bridge import (
        BridgeSensorReading,
        BridgeSnapshot,
        SENSOR_UNITS,
        SensorBridgeBackend,
        _parse_finite_float,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _deck_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    if _deck_dir not in sys.path:
        sys.path.append(_deck_dir)
    from sensor_bridge import (  # type: ignore
        BridgeSensorReading,
        BridgeSnapshot,
        SENSOR_UNITS,
        SensorBridgeBackend,
        _parse_finite_float,
    )

from . import (
    DEFAULT_BRIDGE_FILENAME,
    DEFAULT_BRIDGE_STALE_SEC,
    MAX_BRIDGE_FILE_BYTES,
    SENSOR_TYPES,
    STATUS_LIVE,
    STATUS_READY,
    STATUS_STANDBY_BRIDGE_INVALID,
    STATUS_STANDBY_BRIDGE_MISSING,
    STATUS_STANDBY_BRIDGE_STALE,
    STATUS_STANDBY_NO_HARDWARE,
    STATUS_STANDBY_SYSFS_UNAVAILABLE,
    get_bridge_dir,
)

# Keywords for sensor classification.
# Barometer explicitly includes baro, press, bmp, lps, mpl per lab spec,
# while avoiding false matches on proximity ("prox", "prs").
BARO_KEYWORDS = ("baro", "press", "bmp", "lps", "mpl")
ACCEL_KEYWORDS = ("accel",)
GYRO_KEYWORDS = ("gyro", "anglvel")
MAG_KEYWORDS = ("magn", "compass", "akm", "ak099", "mmc3", "yas5", "bmm")

# Linux IIO ABI prefixes and multipliers to target SI units:
#   in_accel_*    -> m/s^2 (x1.0)
#   in_anglvel_*  -> rad/s (x1.0)
#   in_magn_*     -> Gauss -> uT (x100.0)
#   in_pressure_* -> kPa   -> hPa (x10.0)
IIO_CHANNEL_SPECS: Dict[str, Tuple[str, float, bool]] = {
    # sensor_type: (channel_prefix, iio_to_si_multiplier, is_vector3)
    "accel": ("in_accel", 1.0, True),
    "gyro": ("in_anglvel", 1.0, True),
    "mag": ("in_magn", 100.0, True),
    "baro": ("in_pressure", 10.0, False),
}

_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")


def _read_text(path: str) -> Optional[str]:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read().strip()
    except OSError:
        return None


def _read_float(path: str) -> Optional[float]:
    raw = _read_text(path)
    if raw is None or not raw:
        return None
    try:
        return float(raw.split()[0])
    except (ValueError, IndexError):
        return None


def classify_sensor_name(name: str) -> Optional[str]:
    """Classify a device or sysfs sensor name into accel/gyro/mag/baro or None."""
    if not name:
        return None
    lower = name.lower()
    tokens = set(t for t in _TOKEN_SPLIT_RE.split(lower) if t)

    # Reject proximity sensors before pressure matching ("prs" != pressure)
    if "prox" in lower or "prs" in tokens:
        if not any(k in lower for k in BARO_KEYWORDS):
            return None

    if any(k in lower for k in BARO_KEYWORDS):
        return "baro"
    if any(k in lower for k in ACCEL_KEYWORDS):
        return "accel"
    if any(k in lower for k in GYRO_KEYWORDS):
        return "gyro"
    if any(k in lower for k in MAG_KEYWORDS) or "mag" in tokens:
        return "mag"
    return None


@dataclasses.dataclass
class SysfsMountStatus:
    mounted: bool
    sys_root: str
    reason: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "mounted": self.mounted,
            "sys_root": self.sys_root,
            "reason": self.reason,
        }


def check_sysfs_mount(
    sys_root: str = "/sys",
    proc_mounts_path: str = "/proc/mounts",
) -> SysfsMountStatus:
    """Verify whether sysfs is mounted and visible at sys_root."""
    if not os.path.isdir(sys_root):
        return SysfsMountStatus(False, sys_root, "sys_dir_missing")

    try:
        entries = os.listdir(sys_root)
    except OSError:
        return SysfsMountStatus(False, sys_root, "sys_dir_unreadable")

    if not entries:
        return SysfsMountStatus(False, sys_root, "sys_dir_empty")

    norm_sys = os.path.normpath(sys_root)
    real_sys = os.path.realpath(sys_root)
    mounts_text = _read_text(proc_mounts_path)
    if mounts_text is not None:
        found_sysfs = False
        for line in mounts_text.splitlines():
            parts = line.split()
            if len(parts) < 3:
                continue
            mount_point = os.path.normpath(parts[1])
            fs_type = parts[2]
            if fs_type == "sysfs" and mount_point in (norm_sys, real_sys):
                found_sysfs = True
                break
        if not found_sysfs:
            return SysfsMountStatus(False, sys_root, "not_in_proc_mounts")

    return SysfsMountStatus(True, sys_root, "mounted")


@dataclasses.dataclass
class InputDeviceEntry:
    name: str
    handlers: List[str]
    event_path: Optional[str]
    sysfs: Optional[str]
    sensor_type: Optional[str]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "handlers": list(self.handlers),
            "event_path": self.event_path,
            "sysfs": self.sysfs,
            "sensor_type": self.sensor_type,
        }


def parse_proc_input_devices(
    proc_devices_path: str = "/proc/bus/input/devices",
    dev_root: str = "/dev",
) -> List[InputDeviceEntry]:
    """Parse /proc/bus/input/devices into structured entries."""
    text = _read_text(proc_devices_path)
    if not text:
        return []

    entries: List[InputDeviceEntry] = []
    cur_name: Optional[str] = None
    cur_handlers: List[str] = []
    cur_event: Optional[str] = None
    cur_sysfs: Optional[str] = None

    def flush() -> None:
        nonlocal cur_name, cur_handlers, cur_event, cur_sysfs
        if cur_name is not None:
            entries.append(
                InputDeviceEntry(
                    name=cur_name,
                    handlers=cur_handlers,
                    event_path=cur_event,
                    sysfs=cur_sysfs,
                    sensor_type=classify_sensor_name(cur_name),
                )
            )
        cur_name = None
        cur_handlers = []
        cur_event = None
        cur_sysfs = None

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            flush()
            continue
        if line.startswith("N: Name="):
            cur_name = line[len("N: Name="):].strip().strip('"')
        elif line.startswith("S: Sysfs="):
            cur_sysfs = line[len("S: Sysfs="):].strip()
        elif line.startswith("H: Handlers="):
            cur_handlers = line.split("=", 1)[1].split()
            for tok in cur_handlers:
                if tok.startswith("event"):
                    cur_event = os.path.join(dev_root, "input", tok)
                    break
    flush()
    return entries


@dataclasses.dataclass
class SysfsSensorNode:
    path: str
    name: str
    sensor_type: Optional[str]
    enable_path: Optional[str]
    scale: Optional[float]
    scale_source: Optional[str]
    poll_delay_path: Optional[str]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "path": self.path,
            "name": self.name,
            "sensor_type": self.sensor_type,
            "enable_path": self.enable_path,
            "scale": self.scale,
            "scale_source": self.scale_source,
            "poll_delay_path": self.poll_delay_path,
        }


def _probe_sysfs_scale(node_dir: str) -> Tuple[Optional[float], Optional[str]]:
    for attr in ("scale", "resolution", "sensitivity"):
        val = _read_float(os.path.join(node_dir, attr))
        if val is not None and val > 0.0:
            return (val, f"sysfs_{attr}")
    return (None, None)


def scan_sysfs_sensors(sys_root: str = "/sys") -> List[SysfsSensorNode]:
    """Scan /sys/class/sensors/* for enable controls and scale metadata."""
    nodes: List[SysfsSensorNode] = []
    pattern = os.path.join(sys_root, "class", "sensors", "*")
    for sensor_dir in sorted(glob.glob(pattern)):
        if not os.path.isdir(sensor_dir):
            continue
        name = _read_text(os.path.join(sensor_dir, "name")) or os.path.basename(
            sensor_dir
        )
        enable_path: Optional[str] = None
        for candidate in ("enable", "enable_device"):
            cpath = os.path.join(sensor_dir, candidate)
            if os.path.exists(cpath):
                enable_path = cpath
                break
        poll_delay = os.path.join(sensor_dir, "poll_delay")
        poll_delay_path = poll_delay if os.path.exists(poll_delay) else None
        scale, scale_source = _probe_sysfs_scale(sensor_dir)
        nodes.append(
            SysfsSensorNode(
                path=sensor_dir,
                name=name,
                sensor_type=classify_sensor_name(name)
                or classify_sensor_name(os.path.basename(sensor_dir)),
                enable_path=enable_path,
                scale=scale,
                scale_source=scale_source,
                poll_delay_path=poll_delay_path,
            )
        )
    return nodes


@dataclasses.dataclass
class IioSensorNode:
    path: str
    name: str
    sensor_type: str
    channel_prefix: str
    is_vector3: bool
    raw_paths: Dict[str, str]
    input_path: Optional[str]
    scale: float
    scale_source: str
    offset: float
    enable_path: Optional[str]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "path": self.path,
            "name": self.name,
            "sensor_type": self.sensor_type,
            "channel_prefix": self.channel_prefix,
            "is_vector3": self.is_vector3,
            "raw_paths": dict(self.raw_paths),
            "input_path": self.input_path,
            "scale": self.scale,
            "scale_source": self.scale_source,
            "offset": self.offset,
            "enable_path": self.enable_path,
        }


def scan_iio_devices(sys_root: str = "/sys") -> List[IioSensorNode]:
    """Scan /sys/bus/iio/devices/iio:device* for inertial and pressure channels."""
    results: List[IioSensorNode] = []
    pattern = os.path.join(sys_root, "bus", "iio", "devices", "iio:device*")
    for dev_dir in sorted(glob.glob(pattern)):
        if not os.path.isdir(dev_dir):
            continue
        name = _read_text(os.path.join(dev_dir, "name")) or os.path.basename(
            dev_dir
        )
        enable_path: Optional[str] = None
        for candidate in ("enable", "power_enable", os.path.join("buffer", "enable")):
            cpath = os.path.join(dev_dir, candidate)
            if os.path.exists(cpath):
                # Only treat non-buffer enable as a direct power enable unless needed
                if candidate != os.path.join("buffer", "enable"):
                    enable_path = cpath
                    break

        matched_any_channel = False
        for sensor_type, (prefix, si_mult, is_vec3) in IIO_CHANNEL_SPECS.items():
            if is_vec3:
                raw_paths = {}
                for axis in ("x", "y", "z"):
                    p = os.path.join(dev_dir, f"{prefix}_{axis}_raw")
                    if os.path.exists(p):
                        raw_paths[axis] = p
                if len(raw_paths) == 3:
                    matched_any_channel = True
                    raw_scale = _read_float(os.path.join(dev_dir, f"{prefix}_scale"))
                    if raw_scale is not None and raw_scale > 0.0:
                        scale = raw_scale * si_mult
                        scale_source = f"iio_{prefix}_scale"
                    else:
                        scale = si_mult
                        scale_source = "iio_default"
                    offset = _read_float(os.path.join(dev_dir, f"{prefix}_offset")) or 0.0
                    results.append(
                        IioSensorNode(
                            path=dev_dir,
                            name=name,
                            sensor_type=sensor_type,
                            channel_prefix=prefix,
                            is_vector3=True,
                            raw_paths=raw_paths,
                            input_path=None,
                            scale=scale,
                            scale_source=scale_source,
                            offset=offset,
                            enable_path=enable_path,
                        )
                    )
            else:
                input_p = os.path.join(dev_dir, f"{prefix}_input")
                raw_p = os.path.join(dev_dir, f"{prefix}_raw")
                has_input = os.path.exists(input_p)
                has_raw = os.path.exists(raw_p)
                if has_input or has_raw:
                    matched_any_channel = True
                    raw_scale = _read_float(os.path.join(dev_dir, f"{prefix}_scale"))
                    if has_input and not has_raw:
                        # Linux IIO in_pressure_input is in kPa -> *10 = hPa
                        scale = si_mult
                        scale_source = f"iio_{prefix}_input_kpa_to_hpa"
                    elif raw_scale is not None and raw_scale > 0.0:
                        scale = raw_scale * si_mult
                        scale_source = f"iio_{prefix}_scale"
                    else:
                        scale = si_mult
                        scale_source = "iio_default"
                    offset = _read_float(os.path.join(dev_dir, f"{prefix}_offset")) or 0.0
                    results.append(
                        IioSensorNode(
                            path=dev_dir,
                            name=name,
                            sensor_type=sensor_type,
                            channel_prefix=prefix,
                            is_vector3=False,
                            raw_paths={"value": raw_p} if has_raw else {},
                            input_path=input_p if has_input else None,
                            scale=scale,
                            scale_source=scale_source,
                            offset=offset,
                            enable_path=enable_path,
                        )
                    )

        # Fallback: IIO device named after a sensor but with non-standard channel names
        if not matched_any_channel:
            classified = classify_sensor_name(name)
            if classified is not None:
                prefix, si_mult, is_vec3 = IIO_CHANNEL_SPECS[classified]
                results.append(
                    IioSensorNode(
                        path=dev_dir,
                        name=name,
                        sensor_type=classified,
                        channel_prefix=prefix,
                        is_vector3=is_vec3,
                        raw_paths={},
                        input_path=None,
                        scale=si_mult,
                        scale_source="iio_name_only",
                        offset=0.0,
                        enable_path=enable_path,
                    )
                )
    return results


# BridgeSensorReading, BridgeSnapshot, _parse_finite_float, and
# SensorBridgeBackend are imported and re-exported from deck.sensor_bridge.


@dataclasses.dataclass
class SensorDescriptor:
    sensor_type: str
    status: str
    source_kind: str  # "evdev", "iio", "android_bridge", "none"
    device_name: Optional[str]
    evdev_path: Optional[str]
    sysfs_enable_path: Optional[str]
    iio_node: Optional[IioSensorNode]
    scale: float
    scale_source: str
    offset: float
    unit: str
    bridge_path: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "sensor_type": self.sensor_type,
            "status": self.status,
            "source_kind": self.source_kind,
            "device_name": self.device_name,
            "evdev_path": self.evdev_path,
            "sysfs_enable_path": self.sysfs_enable_path,
            "iio_device_path": self.iio_node.path if self.iio_node else None,
            "bridge_path": self.bridge_path,
            "scale": self.scale,
            "scale_source": self.scale_source,
            "offset": self.offset,
            "unit": self.unit,
        }


@dataclasses.dataclass
class HardwareInventory:
    ts: float
    sysfs: SysfsMountStatus
    sensors: Dict[str, SensorDescriptor]
    input_devices: List[InputDeviceEntry]
    sysfs_sensor_nodes: List[SysfsSensorNode]
    iio_devices: List[IioSensorNode]
    bridge: Optional[BridgeSnapshot] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ts": self.ts,
            "sysfs": self.sysfs.to_dict(),
            "android_bridge": self.bridge.to_dict() if self.bridge else None,
            "sensors": {k: v.to_dict() for k, v in self.sensors.items()},
            "discovered_input_devices": [d.to_dict() for d in self.input_devices],
            "discovered_sysfs_sensors": [s.to_dict() for s in self.sysfs_sensor_nodes],
            "discovered_iio_devices": [i.to_dict() for i in self.iio_devices],
        }


def _find_input_sysfs_enable(
    sys_root: str, input_entry: InputDeviceEntry
) -> Tuple[Optional[str], Optional[float], Optional[str]]:
    """Inspect /sys/<input_entry.sysfs>/device/enable and scale attributes."""
    if not input_entry.sysfs:
        return (None, None, None)
    rel = input_entry.sysfs.lstrip("/")
    candidates = [
        os.path.join(sys_root, rel, "device"),
        os.path.join(sys_root, rel),
    ]
    for base in candidates:
        if not os.path.isdir(base):
            continue
        for attr in ("enable", "enable_device"):
            ep = os.path.join(base, attr)
            if os.path.exists(ep):
                scale, scale_src = _probe_sysfs_scale(base)
                return (ep, scale, scale_src)
    return (None, None, None)


def _bridge_descriptor_for_sensor(
    stype: str,
    bridge_snap: BridgeSnapshot,
    *,
    unit: str,
) -> SensorDescriptor:
    reading = bridge_snap.sensors.get(stype)
    if reading is not None and reading.status == STATUS_LIVE:
        return SensorDescriptor(
            sensor_type=stype,
            status=STATUS_READY,
            source_kind="android_bridge",
            device_name=reading.sensor_name or f"android_sensor_manager:{stype}",
            evdev_path=None,
            sysfs_enable_path=None,
            iio_node=None,
            scale=1.0,
            scale_source="android_sensor_manager_si",
            offset=0.0,
            unit=unit,
            bridge_path=bridge_snap.bridge_path,
        )
    status = reading.status if reading is not None else bridge_snap.status
    return SensorDescriptor(
        sensor_type=stype,
        status=status,
        source_kind="android_bridge",
        device_name=reading.sensor_name if reading is not None else None,
        evdev_path=None,
        sysfs_enable_path=None,
        iio_node=None,
        scale=1.0,
        scale_source="android_sensor_manager_si",
        offset=0.0,
        unit=unit,
        bridge_path=bridge_snap.bridge_path,
    )


def probe_hardware(
    sys_root: str = "/sys",
    proc_root: str = "/proc",
    dev_root: str = "/dev",
    scale_overrides: Optional[Dict[str, float]] = None,
    *,
    bridge_dir: Optional[str] = None,
    bridge_stale_sec: float = DEFAULT_BRIDGE_STALE_SEC,
    backend_mode: str = "auto",
    now: Optional[float] = None,
) -> HardwareInventory:
    """Run full hardware feasibility probe across /sys, IIO, evdev, and Android bridge."""
    mode = (backend_mode or "auto").strip().lower()
    if mode not in ("auto", "sysfs", "bridge"):
        raise ValueError(f"Unsupported backend_mode: {backend_mode!r}")

    overrides = scale_overrides or {}
    mounts_path = os.path.join(proc_root, "mounts")
    input_devices_path = os.path.join(proc_root, "bus", "input", "devices")

    sysfs_status = check_sysfs_mount(sys_root=sys_root, proc_mounts_path=mounts_path)
    input_devices = parse_proc_input_devices(
        proc_devices_path=input_devices_path, dev_root=dev_root
    )
    sysfs_nodes = scan_sysfs_sensors(sys_root) if sysfs_status.mounted else []
    iio_devices = scan_iio_devices(sys_root) if sysfs_status.mounted else []

    bridge_snap: Optional[BridgeSnapshot] = None
    if mode in ("auto", "bridge"):
        bridge_snap = SensorBridgeBackend(
            bridge_dir=bridge_dir,
            stale_sec=bridge_stale_sec,
        ).read_snapshot(now=now)

    evdev_by_type: Dict[str, InputDeviceEntry] = {}
    for entry in input_devices:
        if entry.sensor_type and entry.event_path and entry.sensor_type not in evdev_by_type:
            evdev_by_type[entry.sensor_type] = entry

    sysfs_by_type: Dict[str, SysfsSensorNode] = {}
    for snode in sysfs_nodes:
        if snode.sensor_type and snode.sensor_type not in sysfs_by_type:
            sysfs_by_type[snode.sensor_type] = snode

    iio_by_type: Dict[str, IioSensorNode] = {}
    for inode in iio_devices:
        if inode.sensor_type not in iio_by_type:
            iio_by_type[inode.sensor_type] = inode

    sensors: Dict[str, SensorDescriptor] = {}
    for stype in SENSOR_TYPES:
        unit = SENSOR_UNITS[stype]
        if mode == "bridge" and bridge_snap is not None:
            sensors[stype] = _bridge_descriptor_for_sensor(stype, bridge_snap, unit=unit)
            continue

        ev_entry = evdev_by_type.get(stype)
        sf_node = sysfs_by_type.get(stype)
        ii_node = iio_by_type.get(stype)

        if not sysfs_status.mounted:
            # Prefer Android SensorManager bridge when active, or surface bridge stale/invalid
            if bridge_snap is not None and bridge_snap.status != STATUS_STANDBY_BRIDGE_MISSING:
                sensors[stype] = _bridge_descriptor_for_sensor(
                    stype, bridge_snap, unit=unit
                )
                continue
            # Chroot /sys unmounted and no bridge: report STANDBY_SYSFS_UNAVAILABLE explicitly
            sensors[stype] = SensorDescriptor(
                sensor_type=stype,
                status=STATUS_STANDBY_SYSFS_UNAVAILABLE,
                source_kind="evdev" if ev_entry else "none",
                device_name=ev_entry.name if ev_entry else None,
                evdev_path=ev_entry.event_path if ev_entry else None,
                sysfs_enable_path=None,
                iio_node=None,
                scale=overrides.get(stype, 1.0),
                scale_source="override" if stype in overrides else "unavailable_sysfs",
                offset=0.0,
                unit=unit,
            )
            continue

        # Prefer IIO when direct readable channels exist (especially for baro or IIO IMUs)
        if ii_node is not None and (ii_node.raw_paths or ii_node.input_path):
            scale = overrides.get(stype, ii_node.scale)
            scale_src = "override" if stype in overrides else ii_node.scale_source
            enable_path = (
                sf_node.enable_path if sf_node and sf_node.enable_path else ii_node.enable_path
            )
            sensors[stype] = SensorDescriptor(
                sensor_type=stype,
                status=STATUS_READY,
                source_kind="iio",
                device_name=ii_node.name,
                evdev_path=ev_entry.event_path if ev_entry else None,
                sysfs_enable_path=enable_path,
                iio_node=ii_node,
                scale=scale,
                scale_source=scale_src,
                offset=ii_node.offset,
                unit=unit,
            )
            continue

        if ev_entry is not None:
            enable_path = sf_node.enable_path if sf_node else None
            probed_scale = sf_node.scale if sf_node else None
            probed_src = sf_node.scale_source if sf_node else None

            if enable_path is None or probed_scale is None:
                in_ep, in_scale, in_src = _find_input_sysfs_enable(sys_root, ev_entry)
                if enable_path is None:
                    enable_path = in_ep
                if probed_scale is None:
                    probed_scale = in_scale
                    probed_src = in_src

            if stype in overrides:
                scale = overrides[stype]
                scale_src = "override"
            elif probed_scale is not None:
                scale = probed_scale
                scale_src = probed_src or "sysfs_scale"
            else:
                scale = 1.0
                scale_src = "unscaled_raw"

            sensors[stype] = SensorDescriptor(
                sensor_type=stype,
                status=STATUS_READY,
                source_kind="evdev",
                device_name=ev_entry.name,
                evdev_path=ev_entry.event_path,
                sysfs_enable_path=enable_path,
                iio_node=None,
                scale=scale,
                scale_source=scale_src,
                offset=0.0,
                unit=unit,
            )
            continue

        # Fall back to Android SensorManager bridge if it provides this sensor
        if (
            bridge_snap is not None
            and bridge_snap.sensors.get(stype) is not None
            and bridge_snap.sensors[stype].status == STATUS_LIVE
        ):
            sensors[stype] = _bridge_descriptor_for_sensor(stype, bridge_snap, unit=unit)
            continue

        # No evdev, IIO, or bridge channels found
        sensors[stype] = SensorDescriptor(
            sensor_type=stype,
            status=STATUS_STANDBY_NO_HARDWARE,
            source_kind="none",
            device_name=sf_node.name if sf_node else None,
            evdev_path=None,
            sysfs_enable_path=sf_node.enable_path if sf_node else None,
            iio_node=None,
            scale=overrides.get(stype, 1.0),
            scale_source="none",
            offset=0.0,
            unit=unit,
        )

    return HardwareInventory(
        ts=time.time() if now is None else float(now),
        sysfs=sysfs_status,
        sensors=sensors,
        input_devices=input_devices,
        sysfs_sensor_nodes=sysfs_nodes,
        iio_devices=iio_devices,
        bridge=bridge_snap,
    )


def read_iio_sample(desc: SensorDescriptor) -> Optional[Dict[str, Any]]:
    """Read a live SI-scaled sample from an IIO sensor node, or None on missing/error."""
    node = desc.iio_node
    if node is None:
        return None
    ts = time.time()
    if node.is_vector3:
        if len(node.raw_paths) < 3:
            return None
        raw_vals: Dict[str, float] = {}
        for axis in ("x", "y", "z"):
            val = _read_float(node.raw_paths[axis])
            if val is None:
                raise OSError(f"Failed reading IIO axis {axis}: {node.raw_paths[axis]}")
            raw_vals[axis] = val
        return {
            "ts": ts,
            "x": (raw_vals["x"] + desc.offset) * desc.scale,
            "y": (raw_vals["y"] + desc.offset) * desc.scale,
            "z": (raw_vals["z"] + desc.offset) * desc.scale,
            "raw_x": raw_vals["x"],
            "raw_y": raw_vals["y"],
            "raw_z": raw_vals["z"],
            "unit": desc.unit,
        }

    # Scalar (e.g. barometer)
    if node.input_path and os.path.exists(node.input_path):
        val = _read_float(node.input_path)
        if val is None:
            raise OSError(f"Failed reading IIO input: {node.input_path}")
        # in_pressure_input is in kPa -> convert via desc.scale (default 10.0 -> hPa)
        return {
            "ts": ts,
            "raw": val,
            "value": val * desc.scale,
            "unit": desc.unit,
        }
    raw_path = node.raw_paths.get("value")
    if raw_path:
        raw_val = _read_float(raw_path)
        if raw_val is None:
            raise OSError(f"Failed reading IIO raw: {raw_path}")
        return {
            "ts": ts,
            "raw": raw_val,
            "value": (raw_val + desc.offset) * desc.scale,
            "unit": desc.unit,
        }
    return None


class SensorActivator:
    """Tracks and manages sysfs/IIO enable writes with guaranteed cleanup on exit."""

    def __init__(self) -> None:
        self._activated: List[Tuple[str, str, Optional[str]]] = []

    @property
    def activated_paths(self) -> List[str]:
        return [p for _, p, _ in self._activated]

    def enable(self, sensor_type: str, enable_path: str) -> Tuple[bool, Optional[str]]:
        """Write '1' to enable_path and record it for cleanup."""
        for _, existing, _ in self._activated:
            if existing == enable_path:
                return (True, None)
        prev = _read_text(enable_path)
        try:
            with open(enable_path, "w", encoding="ascii") as handle:
                handle.write("1\n")
                handle.flush()
        except OSError as exc:
            return (False, str(exc))
        self._activated.append((sensor_type, enable_path, prev))
        return (True, None)

    def disable_all(self) -> List[Dict[str, Any]]:
        """Disable all sensors activated by this instance (writes '0')."""
        results: List[Dict[str, Any]] = []
        while self._activated:
            sensor_type, enable_path, prev = self._activated.pop()
            error: Optional[str] = None
            try:
                with open(enable_path, "w", encoding="ascii") as handle:
                    handle.write("0\n")
                    handle.flush()
            except OSError as exc:
                error = str(exc)
            results.append(
                {
                    "sensor_type": sensor_type,
                    "enable_path": enable_path,
                    "previous": prev,
                    "disabled": error is None,
                    "error": error,
                }
            )
        return results
