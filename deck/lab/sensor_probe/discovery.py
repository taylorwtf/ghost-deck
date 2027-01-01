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
import errno
import glob
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    from deck.lab.validation import (
        parse_finite_float as _parse_finite_float,
        require_bounded_float,
        require_finite_float,
        require_int,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _lab_dir not in sys.path:
        sys.path.append(_lab_dir)
    from validation import (  # type: ignore
        parse_finite_float as _parse_finite_float,
        require_bounded_float,
        require_finite_float,
        require_int,
    )

from . import (
    DEFAULT_BRIDGE_COORDINATE_FRAME,
    DEFAULT_BRIDGE_FILENAME,
    DEFAULT_BRIDGE_FUTURE_SKEW_SEC,
    DEFAULT_BRIDGE_STALE_SEC,
    DEFAULT_DUMPSYS_TIMEOUT_SEC,
    MAX_BRIDGE_FILE_BYTES,
    MAX_DUMPSYS_OUTPUT_BYTES,
    SENSOR_TYPES,
    STATUS_LIVE,
    STATUS_READY,
    STATUS_STANDBY_BRIDGE_INVALID,
    STATUS_STANDBY_BRIDGE_MISSING,
    STATUS_STANDBY_BRIDGE_STALE,
    STATUS_STANDBY_NO_HARDWARE,
    STATUS_STANDBY_SENSOR_BRIDGE_REQUIRED,
    STATUS_STANDBY_SYSFS_UNAVAILABLE,
    VALID_COORDINATE_FRAMES,
    get_bridge_dir,
)

# Unit targets per sensor type
SENSOR_UNITS: Dict[str, str] = {
    "accel": "m/s^2",
    "gyro": "rad/s",
    "mag": "uT",
    "baro": "hPa",
}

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
        val = float(raw.split()[0])
    except (ValueError, IndexError):
        return None
    if not math.isfinite(val):
        return None
    return val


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
                    if raw_scale is not None and raw_scale > 0.0 and math.isfinite(raw_scale * si_mult):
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
                    if has_input:
                        # Linux IIO in_pressure_input is in kPa -> *10 = hPa
                        scale = si_mult
                        scale_source = f"iio_{prefix}_input_kpa_to_hpa"
                        offset = 0.0
                    else:
                        raw_scale = _read_float(os.path.join(dev_dir, f"{prefix}_scale"))
                        if raw_scale is not None and raw_scale > 0.0 and math.isfinite(raw_scale * si_mult):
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
                            raw_paths={} if has_input else {"value": raw_p},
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


@dataclasses.dataclass
class BridgeSensorReading:
    """Validated per-sensor reading from the Android SensorManager bridge."""

    sensor_type: str
    status: str
    ts: Optional[float]
    unit: str
    values: Optional[Dict[str, float]] = None
    accuracy: Optional[int] = None
    stale: bool = False
    age_s: Optional[float] = None
    sensor_name: Optional[str] = None
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "sensor_type": self.sensor_type,
            "status": self.status,
            "ts": self.ts,
            "unit": self.unit,
            "values": dict(self.values) if self.values is not None else None,
            "accuracy": self.accuracy,
            "stale": self.stale,
            "age_s": round(self.age_s, 4) if self.age_s is not None else None,
            "sensor_name": self.sensor_name,
            "error": self.error,
        }


@dataclasses.dataclass
class BridgeSnapshot:
    """Validated atomic JSON snapshot from the Android SensorManager bridge."""

    status: str
    bridge_dir: str
    bridge_path: str
    ts: Optional[float] = None
    age_s: Optional[float] = None
    source: Optional[str] = None
    coordinate_frame: Optional[str] = None
    error: Optional[str] = None
    sensors: Dict[str, BridgeSensorReading] = dataclasses.field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status,
            "bridge_dir": self.bridge_dir,
            "bridge_path": self.bridge_path,
            "ts": self.ts,
            "age_s": round(self.age_s, 4) if self.age_s is not None else None,
            "source": self.source,
            "coordinate_frame": self.coordinate_frame,
            "error": self.error,
            "sensors": {k: v.to_dict() for k, v in self.sensors.items()},
        }


class SensorBridgeBackend:
    """Read-only chroot reader for Android SensorManager bind-mount snapshots.

    Mirrors the ``com.local.wifiscan`` / ``camera2_bridge`` bind-mount pattern:
    reads ``<bridge_dir>/sensor_bridge.json`` with ``O_NOFOLLOW``, regular-file
    checks, a 64 KiB byte ceiling, and strict staleness/schema validation.
    Never fabricates sensor values on missing, stale, or malformed snapshots.
    """

    def __init__(
        self,
        bridge_dir: Optional[str] = None,
        *,
        filename: str = DEFAULT_BRIDGE_FILENAME,
        stale_sec: float = DEFAULT_BRIDGE_STALE_SEC,
        future_skew_sec: float = DEFAULT_BRIDGE_FUTURE_SKEW_SEC,
        max_file_bytes: int = MAX_BRIDGE_FILE_BYTES,
    ) -> None:
        self.bridge_dir = bridge_dir if bridge_dir is not None else get_bridge_dir()
        self.filename = filename
        self.stale_sec = require_bounded_float(
            stale_sec, "stale_sec", min_value=0.1, clamp=True
        )
        self.future_skew_sec = require_bounded_float(
            future_skew_sec, "future_skew_sec", min_value=0.0, clamp=True
        )
        self.max_file_bytes = require_int(
            max_file_bytes,
            "max_file_bytes",
            min_value=256,
            max_value=MAX_BRIDGE_FILE_BYTES,
            clamp=True,
        )

    @property
    def bridge_path(self) -> str:
        return os.path.join(self.bridge_dir, self.filename)

    def _empty_snapshot(
        self,
        status: str,
        error: str,
        *,
        ts: Optional[float] = None,
        age_s: Optional[float] = None,
        source: Optional[str] = None,
        coordinate_frame: Optional[str] = None,
        stale: bool = False,
    ) -> BridgeSnapshot:
        sensors: Dict[str, BridgeSensorReading] = {}
        for stype in SENSOR_TYPES:
            sensors[stype] = BridgeSensorReading(
                sensor_type=stype,
                status=status,
                ts=ts,
                unit=SENSOR_UNITS[stype],
                values=None,
                accuracy=None,
                stale=stale,
                age_s=age_s,
                sensor_name=None,
                error=error,
            )
        return BridgeSnapshot(
            status=status,
            bridge_dir=self.bridge_dir,
            bridge_path=self.bridge_path,
            ts=ts,
            age_s=age_s,
            source=source,
            coordinate_frame=coordinate_frame,
            error=error,
            sensors=sensors,
        )

    def _read_bounded_regular_file(
        self,
    ) -> Tuple[Optional[bytes], Optional[str], Optional[str]]:
        """Safely open and read bridge_path using lstat + O_NOFOLLOW + fstat."""
        try:
            dir_st = os.lstat(self.bridge_dir)
        except FileNotFoundError:
            return (None, STATUS_STANDBY_BRIDGE_MISSING, "bridge_dir_missing")
        except NotADirectoryError:
            return (None, STATUS_STANDBY_BRIDGE_INVALID, "bridge_dir_not_directory")
        except OSError as exc:
            return (None, STATUS_STANDBY_BRIDGE_INVALID, f"bridge_dir_stat_error:{exc}")

        if stat.S_ISLNK(dir_st.st_mode):
            return (None, STATUS_STANDBY_BRIDGE_INVALID, "bridge_dir_is_symlink")
        if not stat.S_ISDIR(dir_st.st_mode):
            return (None, STATUS_STANDBY_BRIDGE_INVALID, "bridge_dir_not_directory")

        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
        fd: Optional[int] = None
        try:
            fd = os.open(self.bridge_path, flags)
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                return (None, STATUS_STANDBY_BRIDGE_INVALID, "bridge_file_not_regular")
            if st.st_size <= 0:
                return (None, STATUS_STANDBY_BRIDGE_INVALID, "bridge_file_empty")
            if st.st_size > self.max_file_bytes:
                return (
                    None,
                    STATUS_STANDBY_BRIDGE_INVALID,
                    f"bridge_file_too_large:{st.st_size}",
                )

            chunks: List[bytes] = []
            total = 0
            limit = self.max_file_bytes + 1
            while total < limit:
                chunk = os.read(fd, min(8192, limit - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)

            if total == 0:
                return (None, STATUS_STANDBY_BRIDGE_INVALID, "bridge_file_empty")
            if total > self.max_file_bytes:
                return (
                    None,
                    STATUS_STANDBY_BRIDGE_INVALID,
                    f"bridge_file_too_large:{total}",
                )
            return (b"".join(chunks), None, None)
        except FileNotFoundError:
            return (None, STATUS_STANDBY_BRIDGE_MISSING, "bridge_file_missing")
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                return (None, STATUS_STANDBY_BRIDGE_INVALID, "bridge_file_is_symlink")
            if exc.errno == errno.ENOTDIR:
                return (None, STATUS_STANDBY_BRIDGE_INVALID, "bridge_dir_not_directory")
            return (None, STATUS_STANDBY_BRIDGE_INVALID, f"bridge_open_error:{exc}")
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def _parse_sensor_entry(
        self,
        stype: str,
        raw_entry: Any,
        *,
        snap_ts: float,
        ts_now: float,
        effective_stale_sec: float,
        effective_future_skew_sec: Optional[float] = None,
    ) -> BridgeSensorReading:
        expected_unit = SENSOR_UNITS[stype]
        if raw_entry is None:
            return BridgeSensorReading(
                sensor_type=stype,
                status=STATUS_STANDBY_NO_HARDWARE,
                ts=None,
                unit=expected_unit,
                values=None,
                accuracy=None,
                stale=False,
                age_s=None,
                sensor_name=None,
                error="sensor_absent_in_bridge",
            )
        if not isinstance(raw_entry, dict):
            return BridgeSensorReading(
                sensor_type=stype,
                status=STATUS_STANDBY_BRIDGE_INVALID,
                ts=None,
                unit=expected_unit,
                error="sensor_entry_not_object",
            )

        unit = raw_entry.get("unit")
        if unit is not None:
            if not isinstance(unit, str) or unit.strip() != expected_unit:
                return BridgeSensorReading(
                    sensor_type=stype,
                    status=STATUS_STANDBY_BRIDGE_INVALID,
                    ts=None,
                    unit=expected_unit,
                    error=f"unexpected_unit:{unit!r}",
                )

        raw_sensor_ts = raw_entry.get("ts")
        if raw_sensor_ts is None:
            sensor_ts = snap_ts
        else:
            parsed_ts = _parse_finite_float(raw_sensor_ts)
            if parsed_ts is None or parsed_ts < 0.0:
                return BridgeSensorReading(
                    sensor_type=stype,
                    status=STATUS_STANDBY_BRIDGE_INVALID,
                    ts=None,
                    unit=expected_unit,
                    error="invalid_sensor_ts",
                )
            sensor_ts = parsed_ts

        future_tol = (
            min(self.future_skew_sec, effective_stale_sec)
            if effective_future_skew_sec is None
            else min(
                require_bounded_float(
                    effective_future_skew_sec,
                    "effective_future_skew_sec",
                    min_value=0.0,
                    clamp=True,
                ),
                effective_stale_sec,
            )
        )
        sensor_age = ts_now - sensor_ts
        sensor_stale_by_age = (
            sensor_age > effective_stale_sec or sensor_age < -future_tol
        )

        raw_name = raw_entry.get("sensor_name")
        if raw_name is None:
            raw_name = raw_entry.get("name")
        sensor_name = (
            raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else None
        )

        raw_accuracy = raw_entry.get("accuracy")
        accuracy: Optional[int] = None
        if raw_accuracy is not None:
            if isinstance(raw_accuracy, bool) or not isinstance(raw_accuracy, int):
                return BridgeSensorReading(
                    sensor_type=stype,
                    status=STATUS_STANDBY_BRIDGE_INVALID,
                    ts=sensor_ts,
                    unit=expected_unit,
                    age_s=sensor_age,
                    sensor_name=sensor_name,
                    error="invalid_accuracy",
                )
            accuracy = raw_accuracy

        raw_stale = raw_entry.get("stale", False)
        if not isinstance(raw_stale, bool):
            return BridgeSensorReading(
                sensor_type=stype,
                status=STATUS_STANDBY_BRIDGE_INVALID,
                ts=sensor_ts,
                unit=expected_unit,
                accuracy=accuracy,
                age_s=sensor_age,
                sensor_name=sensor_name,
                error="invalid_stale_flag",
            )

        entry_status = raw_entry.get("status")
        if entry_status is not None:
            if not isinstance(entry_status, str):
                return BridgeSensorReading(
                    sensor_type=stype,
                    status=STATUS_STANDBY_BRIDGE_INVALID,
                    ts=sensor_ts,
                    unit=expected_unit,
                    accuracy=accuracy,
                    stale=raw_stale or sensor_stale_by_age,
                    age_s=sensor_age,
                    sensor_name=sensor_name,
                    error="invalid_status",
                )
            st_upper = entry_status.strip().upper()
            if st_upper.startswith("STANDBY"):
                return BridgeSensorReading(
                    sensor_type=stype,
                    status=st_upper,
                    ts=sensor_ts,
                    unit=expected_unit,
                    accuracy=accuracy,
                    stale=raw_stale or sensor_stale_by_age,
                    age_s=sensor_age,
                    sensor_name=sensor_name,
                    error=f"helper_reported_{st_upper.lower()}",
                )
            if st_upper != STATUS_LIVE:
                return BridgeSensorReading(
                    sensor_type=stype,
                    status=STATUS_STANDBY_BRIDGE_INVALID,
                    ts=sensor_ts,
                    unit=expected_unit,
                    accuracy=accuracy,
                    stale=raw_stale or sensor_stale_by_age,
                    age_s=sensor_age,
                    sensor_name=sensor_name,
                    error=f"unexpected_status:{st_upper}" if st_upper else "invalid_status",
                )

        if raw_stale or sensor_stale_by_age:
            stale_err = (
                "sensor_sample_future_skew"
                if (not raw_stale and sensor_age < -future_tol)
                else "sensor_sample_stale"
            )
            return BridgeSensorReading(
                sensor_type=stype,
                status=STATUS_STANDBY_BRIDGE_STALE,
                ts=sensor_ts,
                unit=expected_unit,
                accuracy=accuracy,
                stale=True,
                age_s=sensor_age,
                sensor_name=sensor_name,
                error=stale_err,
            )

        if stype == "baro":
            raw_p = raw_entry.get("pressure_hpa")
            if raw_p is None:
                raw_p = raw_entry.get("value")
            p_val = _parse_finite_float(raw_p)
            if p_val is None or p_val <= 0.0:
                return BridgeSensorReading(
                    sensor_type=stype,
                    status=STATUS_STANDBY_BRIDGE_INVALID,
                    ts=sensor_ts,
                    unit=expected_unit,
                    accuracy=accuracy,
                    age_s=sensor_age,
                    sensor_name=sensor_name,
                    error="invalid_pressure_hpa",
                )
            return BridgeSensorReading(
                sensor_type=stype,
                status=STATUS_LIVE,
                ts=sensor_ts,
                unit=expected_unit,
                values={"pressure_hpa": p_val},
                accuracy=accuracy,
                stale=False,
                age_s=sensor_age,
                sensor_name=sensor_name,
                error=None,
            )

        coords: Dict[str, float] = {}
        for axis in ("x", "y", "z"):
            v = _parse_finite_float(raw_entry.get(axis))
            if v is None:
                return BridgeSensorReading(
                    sensor_type=stype,
                    status=STATUS_STANDBY_BRIDGE_INVALID,
                    ts=sensor_ts,
                    unit=expected_unit,
                    accuracy=accuracy,
                    age_s=sensor_age,
                    sensor_name=sensor_name,
                    error=f"invalid_axis_{axis}",
                )
            coords[axis] = v

        return BridgeSensorReading(
            sensor_type=stype,
            status=STATUS_LIVE,
            ts=sensor_ts,
            unit=expected_unit,
            values=coords,
            accuracy=accuracy,
            stale=False,
            age_s=sensor_age,
            sensor_name=sensor_name,
            error=None,
        )

    def read_snapshot(self, now: Optional[float] = None) -> BridgeSnapshot:
        """Read and validate the current atomic bridge snapshot."""
        ts_now = (
            time.time()
            if now is None
            else require_finite_float(now, "now")
        )
        raw_bytes, err_status, err_msg = self._read_bounded_regular_file()
        if raw_bytes is None:
            return self._empty_snapshot(
                err_status or STATUS_STANDBY_BRIDGE_INVALID,
                err_msg or "bridge_read_failed",
            )

        try:
            doc = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return self._empty_snapshot(
                STATUS_STANDBY_BRIDGE_INVALID, f"invalid_json:{exc}"
            )

        if not isinstance(doc, dict):
            return self._empty_snapshot(
                STATUS_STANDBY_BRIDGE_INVALID, "root_not_object"
            )

        snap_ts = _parse_finite_float(doc.get("ts"))
        if snap_ts is None or snap_ts < 0.0:
            return self._empty_snapshot(
                STATUS_STANDBY_BRIDGE_INVALID, "missing_or_invalid_ts"
            )

        source_raw = doc.get("source")
        source = (
            source_raw.strip()
            if isinstance(source_raw, str) and source_raw.strip()
            else "android_sensor_manager"
        )

        if "coordinate_frame" not in doc:
            coordinate_frame = DEFAULT_BRIDGE_COORDINATE_FRAME
        else:
            raw_frame = doc["coordinate_frame"]
            if not isinstance(raw_frame, str):
                return self._empty_snapshot(
                    STATUS_STANDBY_BRIDGE_INVALID,
                    f"invalid_coordinate_frame:{raw_frame!r}",
                    ts=snap_ts,
                    source=source,
                )
            normalized_frame = raw_frame.strip().lower()
            if normalized_frame not in VALID_COORDINATE_FRAMES:
                return self._empty_snapshot(
                    STATUS_STANDBY_BRIDGE_INVALID,
                    f"invalid_coordinate_frame:{raw_frame!r}",
                    ts=snap_ts,
                    source=source,
                )
            coordinate_frame = normalized_frame

        effective_stale_sec = self.stale_sec
        raw_stale_after = doc.get("stale_after_s")
        if raw_stale_after is not None:
            parsed_stale = _parse_finite_float(raw_stale_after)
            if parsed_stale is None or parsed_stale <= 0.0:
                return self._empty_snapshot(
                    STATUS_STANDBY_BRIDGE_INVALID,
                    "invalid_stale_after_s",
                    ts=snap_ts,
                    source=source,
                    coordinate_frame=coordinate_frame,
                )
            effective_stale_sec = min(self.stale_sec, parsed_stale)

        effective_future_skew_sec = min(self.future_skew_sec, effective_stale_sec)
        age_s = ts_now - snap_ts
        if age_s > effective_stale_sec or age_s < -effective_future_skew_sec:
            if age_s > effective_stale_sec:
                stale_err = f"snapshot_stale:{age_s:.2f}s>{effective_stale_sec:.2f}s"
            else:
                stale_err = (
                    f"snapshot_future_skew:{age_s:.2f}s<-{effective_future_skew_sec:.2f}s"
                )
            return self._empty_snapshot(
                STATUS_STANDBY_BRIDGE_STALE,
                stale_err,
                ts=snap_ts,
                age_s=age_s,
                source=source,
                coordinate_frame=coordinate_frame,
                stale=True,
            )

        raw_status = doc.get("status")
        if raw_status is None:
            helper_status = STATUS_LIVE
        elif not isinstance(raw_status, str):
            return self._empty_snapshot(
                STATUS_STANDBY_BRIDGE_INVALID,
                "invalid_status",
                ts=snap_ts,
                age_s=age_s,
                source=source,
                coordinate_frame=coordinate_frame,
            )
        else:
            helper_status = raw_status.strip().upper()

        if helper_status.startswith("STANDBY"):
            return self._empty_snapshot(
                helper_status,
                str(doc.get("error") or f"helper_reported_{helper_status.lower()}"),
                ts=snap_ts,
                age_s=age_s,
                source=source,
                coordinate_frame=coordinate_frame,
                stale=(helper_status == STATUS_STANDBY_BRIDGE_STALE),
            )
        if helper_status != STATUS_LIVE:
            return self._empty_snapshot(
                STATUS_STANDBY_BRIDGE_INVALID,
                f"unexpected_status:{helper_status}" if helper_status else "invalid_status",
                ts=snap_ts,
                age_s=age_s,
                source=source,
                coordinate_frame=coordinate_frame,
            )

        sensors: Dict[str, BridgeSensorReading] = {}
        for stype in SENSOR_TYPES:
            sensors[stype] = self._parse_sensor_entry(
                stype,
                doc.get(stype),
                snap_ts=snap_ts,
                ts_now=ts_now,
                effective_stale_sec=effective_stale_sec,
                effective_future_skew_sec=effective_future_skew_sec,
            )

        statuses = {r.status for r in sensors.values()}
        if STATUS_LIVE in statuses:
            overall = STATUS_LIVE
            overall_err = None
        elif STATUS_STANDBY_BRIDGE_INVALID in statuses:
            overall = STATUS_STANDBY_BRIDGE_INVALID
            overall_err = "all_bridge_sensors_invalid"
        elif STATUS_STANDBY_BRIDGE_STALE in statuses:
            overall = STATUS_STANDBY_BRIDGE_STALE
            overall_err = "all_bridge_sensors_stale"
        else:
            overall = STATUS_STANDBY_NO_HARDWARE
            overall_err = "no_sensors_in_bridge_snapshot"

        return BridgeSnapshot(
            status=overall,
            bridge_dir=self.bridge_dir,
            bridge_path=self.bridge_path,
            ts=snap_ts,
            age_s=age_s,
            source=source,
            coordinate_frame=coordinate_frame,
            error=overall_err,
            sensors=sensors,
        )


@dataclasses.dataclass
class DumpsysSensorEvent:
    """Single diagnostic sample parsed from ``dumpsys sensorservice`` recent events."""

    sensor_name: str
    sensor_type: Optional[str]
    index: Optional[int]
    ts_s: Optional[float]
    wall_time: Optional[str]
    values: List[float]
    unit: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "sensor_name": self.sensor_name,
            "sensor_type": self.sensor_type,
            "index": self.index,
            "ts_s": self.ts_s,
            "wall_time": self.wall_time,
            "values": list(self.values),
            "unit": self.unit,
        }


@dataclasses.dataclass
class DumpsysSensorEntry:
    """Structured sensor capability entry parsed from ``dumpsys sensorservice``."""

    handle: Optional[str]
    name: str
    vendor: Optional[str]
    version: Optional[int]
    type_name: Optional[str]
    type_id: Optional[int]
    sensor_type: Optional[str]
    max_range: Optional[float] = None
    resolution: Optional[float] = None
    min_delay_us: Optional[int] = None
    max_delay_us: Optional[int] = None
    min_rate_hz: Optional[float] = None
    max_rate_hz: Optional[float] = None
    reporting_mode: Optional[str] = None
    wake_up: Optional[bool] = None
    active: bool = False
    recent_events: List[DumpsysSensorEvent] = dataclasses.field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "handle": self.handle,
            "name": self.name,
            "vendor": self.vendor,
            "version": self.version,
            "type_name": self.type_name,
            "type_id": self.type_id,
            "sensor_type": self.sensor_type,
            "max_range": self.max_range,
            "resolution": self.resolution,
            "min_delay_us": self.min_delay_us,
            "max_delay_us": self.max_delay_us,
            "min_rate_hz": self.min_rate_hz,
            "max_rate_hz": self.max_rate_hz,
            "reporting_mode": self.reporting_mode,
            "wake_up": self.wake_up,
            "active": self.active,
            "recent_events": [ev.to_dict() for ev in self.recent_events],
        }


@dataclasses.dataclass
class DumpsysSensorSnapshot:
    """Read-only inventory and diagnostic sample snapshot from ``dumpsys sensorservice``."""

    available: bool
    returncode: Optional[int]
    error: Optional[str]
    command: List[str] = dataclasses.field(default_factory=lambda: ["dumpsys", "sensorservice"])
    sensors: List[DumpsysSensorEntry] = dataclasses.field(default_factory=list)
    active_sensor_names: List[str] = dataclasses.field(default_factory=list)
    recent_events: Dict[str, List[DumpsysSensorEvent]] = dataclasses.field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "available": self.available,
            "returncode": self.returncode,
            "error": self.error,
            "command": list(self.command),
            "sensor_count": len(self.sensors),
            "active_sensor_names": list(self.active_sensor_names),
            "sensors": [s.to_dict() for s in self.sensors],
            "recent_events": {
                name: [ev.to_dict() for ev in evs]
                for name, evs in self.recent_events.items()
            },
        }


# Android primary hardware sensor type mappings (exclude virtual/uncalibrated types)
ANDROID_PRIMARY_SENSOR_TYPE_MAP: Dict[str, str] = {
    "android.sensor.accelerometer": "accel",
    "android.sensor.gyroscope": "gyro",
    "android.sensor.magnetic_field": "mag",
    "android.sensor.pressure": "baro",
}

ANDROID_PRIMARY_SENSOR_TYPE_IDS: Dict[int, str] = {
    1: "accel",  # TYPE_ACCELEROMETER
    4: "gyro",   # TYPE_GYROSCOPE
    2: "mag",    # TYPE_MAGNETIC_FIELD
    6: "baro",   # TYPE_PRESSURE
}

_DUMPSYS_SENSOR_HEADER_RE = re.compile(
    r"^\s*(0x[0-9a-fA-F]+)\)\s+(.+?)\s*\|\s*(.*?)\s*\|\s*ver:\s*(\d+)\s*\|\s*type:\s*([^|(]*?)(?:\((\d+)\))?\s*(?:\||$)"
)
_DUMPSYS_ACTIVE_HANDLE_RE = re.compile(
    r"^\s*(.+?)\s*\(\s*handle\s*=\s*(0x[0-9a-fA-F]+)\b", re.IGNORECASE
)
_DUMPSYS_ACTIVE_PREFIX_HANDLE_RE = re.compile(
    r"^\s*(0x[0-9a-fA-F]+)\)\s+(.+?)(?:\s*\(|$)"
)
_DUMPSYS_RECENT_HEADER_RE = re.compile(
    r"^\s*(.+?):\s*last\s+(\d+)\s+events?\s*$", re.IGNORECASE
)
_DUMPSYS_RECENT_EVENT_RE = re.compile(
    r"^\s*(\d+)\s*\(\s*ts\s*=\s*([^,\s)]+)(?:\s*,\s*wall\s*=\s*([^)\s]+))?\s*\)\s*(.*)$"
)
_DUMPSYS_MAX_RANGE_RE = re.compile(
    r"\bmaxRange\s*[:=]\s*([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)", re.IGNORECASE
)
_DUMPSYS_RESOLUTION_RE = re.compile(
    r"\bresolution\s*[:=]\s*([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)", re.IGNORECASE
)
_DUMPSYS_MIN_DELAY_RE = re.compile(
    r"\bminDelay\s*[:=]\s*(\d+)\s*(?:us)?\b", re.IGNORECASE
)
_DUMPSYS_MAX_DELAY_RE = re.compile(
    r"\bmaxDelay\s*[:=]\s*(\d+)\s*(?:us)?\b", re.IGNORECASE
)
_DUMPSYS_MIN_RATE_RE = re.compile(
    r"\bminRate\s*[:=]\s*([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)\s*Hz\b", re.IGNORECASE
)
_DUMPSYS_MAX_RATE_RE = re.compile(
    r"\bmaxRate\s*[:=]\s*([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)\s*Hz\b", re.IGNORECASE
)
_DUMPSYS_REPORTING_MODE_RE = re.compile(
    r"\b(continuous|on-change|one-shot|special-trigger)\b", re.IGNORECASE
)
_MAX_RECENT_EVENTS_PER_SENSOR = 20


def classify_android_sensor_type(
    type_name: Optional[str],
    type_id: Optional[int],
    name: str,
) -> Optional[str]:
    """Classify an Android sensorservice entry into accel/gyro/mag/baro or None."""
    norm_type = (type_name or "").strip().lower()
    if norm_type:
        if norm_type in ANDROID_PRIMARY_SENSOR_TYPE_MAP:
            return ANDROID_PRIMARY_SENSOR_TYPE_MAP[norm_type]
        # Explicit non-primary Android sensor types (uncalibrated, gravity, linear_acceleration,
        # rotation_vector, proximity, light, etc.) must NOT masquerade as primary hardware slots.
        if norm_type.startswith("android.sensor."):
            return None
    if type_id is not None:
        if type_id in ANDROID_PRIMARY_SENSOR_TYPE_IDS:
            return ANDROID_PRIMARY_SENSOR_TYPE_IDS[type_id]
        # Non-primary standard Android type IDs (< 65536 = SENSOR_TYPE_DEVICE_PRIVATE_BASE)
        if 0 < type_id < 65536:
            return None
    lower_name = (name or "").lower()
    if "uncalibrated" in lower_name or "linear" in lower_name or "gravity" in lower_name:
        return None
    return classify_sensor_name(name)


def _normalize_handle(handle: Optional[str]) -> Optional[str]:
    if not handle:
        return None
    try:
        return f"0x{int(handle, 16):08x}"
    except ValueError:
        return handle.strip().lower()


def _apply_dumpsys_metadata_line(entry: DumpsysSensorEntry, line: str) -> None:
    """Extract capability fields from a Sensor List metadata continuation line."""
    m = _DUMPSYS_MAX_RANGE_RE.search(line)
    if m:
        val = _parse_finite_float(m.group(1), allow_str=True)
        if val is not None and val > 0.0:
            entry.max_range = val

    m = _DUMPSYS_RESOLUTION_RE.search(line)
    if m:
        val = _parse_finite_float(m.group(1), allow_str=True)
        if val is not None and val > 0.0:
            entry.resolution = val

    m = _DUMPSYS_MIN_DELAY_RE.search(line)
    if m:
        try:
            entry.min_delay_us = int(m.group(1))
        except ValueError:
            pass

    m = _DUMPSYS_MAX_DELAY_RE.search(line)
    if m:
        try:
            entry.max_delay_us = int(m.group(1))
        except ValueError:
            pass

    m = _DUMPSYS_MIN_RATE_RE.search(line)
    if m:
        val = _parse_finite_float(m.group(1), allow_str=True)
        if val is not None and val >= 0.0:
            entry.min_rate_hz = val

    m = _DUMPSYS_MAX_RATE_RE.search(line)
    if m:
        val = _parse_finite_float(m.group(1), allow_str=True)
        if val is not None and val > 0.0:
            entry.max_rate_hz = val

    m = _DUMPSYS_REPORTING_MODE_RE.search(line)
    if m and entry.reporting_mode is None:
        entry.reporting_mode = m.group(1).lower()

    lower = line.lower()
    if "non-wakeup" in lower:
        entry.wake_up = False
    elif re.search(r"\bwakeup\b", lower):
        entry.wake_up = True

    # Derive min_delay_us <-> max_rate_hz when only one is present (e.g. LineageOS 18.1)
    if entry.min_delay_us is None and entry.max_rate_hz is not None and entry.max_rate_hz > 0.0:
        entry.min_delay_us = int(round(1_000_000.0 / entry.max_rate_hz))
    if entry.max_rate_hz is None and entry.min_delay_us is not None and entry.min_delay_us > 0:
        entry.max_rate_hz = round(1_000_000.0 / float(entry.min_delay_us), 2)
    if entry.max_delay_us is None and entry.min_rate_hz is not None and entry.min_rate_hz > 0.0:
        entry.max_delay_us = int(round(1_000_000.0 / entry.min_rate_hz))


def parse_dumpsys_sensorservice(
    output: str,
    *,
    command: Optional[List[str]] = None,
    returncode: Optional[int] = 0,
    available: bool = True,
    error: Optional[str] = None,
) -> DumpsysSensorSnapshot:
    """Parse LineageOS 18.1 / Android ``dumpsys sensorservice`` text into structured data."""
    text = (output or "")[:MAX_DUMPSYS_OUTPUT_BYTES]
    sensors: List[DumpsysSensorEntry] = []
    active_handles: set[str] = set()
    active_names: List[str] = []
    active_names_set: set[str] = set()
    recent_events: Dict[str, List[DumpsysSensorEvent]] = {}

    section: str = "header"
    current_entry: Optional[DumpsysSensorEntry] = None
    current_recent_sensor: Optional[str] = None

    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue

        lower = stripped.lower()
        if lower.startswith("sensor list:"):
            section = "sensor_list"
            current_entry = None
            current_recent_sensor = None
            continue
        if lower.startswith("active sensors:"):
            section = "active_sensors"
            current_entry = None
            current_recent_sensor = None
            continue
        if lower.startswith("recent sensor events:"):
            section = "recent_events"
            current_entry = None
            current_recent_sensor = None
            continue
        if lower.startswith(
            (
                "fusion states",
                "sensor privacy:",
                "previous registrations:",
                "socket buffer size:",
                "direct connections:",
                "active connections:",
                "sensor device:",
            )
        ):
            section = "other"
            current_entry = None
            current_recent_sensor = None
            continue

        if section == "sensor_list":
            header_m = _DUMPSYS_SENSOR_HEADER_RE.match(raw_line)
            if header_m:
                handle_raw = _normalize_handle(header_m.group(1))
                name = header_m.group(2).strip()
                vendor = header_m.group(3).strip() or None
                try:
                    version: Optional[int] = int(header_m.group(4))
                except ValueError:
                    version = None
                type_name = header_m.group(5).strip() or None
                type_id: Optional[int] = None
                if header_m.group(6):
                    try:
                        type_id = int(header_m.group(6))
                    except ValueError:
                        type_id = None
                sensor_type = classify_android_sensor_type(type_name, type_id, name)
                current_entry = DumpsysSensorEntry(
                    handle=handle_raw,
                    name=name,
                    vendor=vendor,
                    version=version,
                    type_name=type_name,
                    type_id=type_id,
                    sensor_type=sensor_type,
                )
                # Also inspect the header line itself in case inline fields exist
                _apply_dumpsys_metadata_line(current_entry, raw_line)
                sensors.append(current_entry)
            elif current_entry is not None and (raw_line.startswith((" ", "\t"))):
                _apply_dumpsys_metadata_line(current_entry, stripped)
            continue

        if section == "active_sensors":
            if lower in ("none", "(none)", "no active sensors"):
                continue
            m_handle = _DUMPSYS_ACTIVE_HANDLE_RE.match(raw_line)
            if m_handle:
                sname = m_handle.group(1).strip()
                hnorm = _normalize_handle(m_handle.group(2))
                if hnorm:
                    active_handles.add(hnorm)
                if sname and sname not in active_names_set:
                    active_names.append(sname)
                    active_names_set.add(sname)
                continue
            m_prefix = _DUMPSYS_ACTIVE_PREFIX_HANDLE_RE.match(raw_line)
            if m_prefix:
                hnorm = _normalize_handle(m_prefix.group(1))
                sname = m_prefix.group(2).strip()
                if hnorm:
                    active_handles.add(hnorm)
                if sname and sname not in active_names_set:
                    active_names.append(sname)
                    active_names_set.add(sname)
                continue
            continue

        if section == "recent_events":
            m_hdr = _DUMPSYS_RECENT_HEADER_RE.match(raw_line)
            if m_hdr:
                current_recent_sensor = m_hdr.group(1).strip()
                recent_events.setdefault(current_recent_sensor, [])
                continue
            if current_recent_sensor is not None:
                m_ev = _DUMPSYS_RECENT_EVENT_RE.match(raw_line)
                if m_ev:
                    ev_list = recent_events.setdefault(current_recent_sensor, [])
                    if len(ev_list) >= _MAX_RECENT_EVENTS_PER_SENSOR:
                        continue
                    try:
                        idx: Optional[int] = int(m_ev.group(1))
                    except ValueError:
                        idx = None
                    ts_val = _parse_finite_float(m_ev.group(2), allow_str=True)
                    wall_time = m_ev.group(3).strip() if m_ev.group(3) else None
                    raw_vals = m_ev.group(4).strip()
                    vals: List[float] = []
                    for tok in raw_vals.split(","):
                        tok_s = tok.strip()
                        if not tok_s:
                            continue
                        fv = _parse_finite_float(tok_s, allow_str=True)
                        if fv is not None:
                            vals.append(fv)
                    if vals:
                        ev_list.append(
                            DumpsysSensorEvent(
                                sensor_name=current_recent_sensor,
                                sensor_type=None,
                                index=idx,
                                ts_s=ts_val,
                                wall_time=wall_time,
                                values=vals,
                                unit=None,
                            )
                        )

    # Link active status and recent events back onto sensor entries
    by_name: Dict[str, DumpsysSensorEntry] = {}
    for entry in sensors:
        if (entry.handle and entry.handle in active_handles) or (
            entry.name in active_names_set
        ):
            entry.active = True
        if entry.name not in by_name:
            by_name[entry.name] = entry

    for sname, ev_list in recent_events.items():
        matched = by_name.get(sname)
        stype = matched.sensor_type if matched is not None else classify_sensor_name(sname)
        unit = SENSOR_UNITS.get(stype) if stype else None
        for ev in ev_list:
            ev.sensor_type = stype
            ev.unit = unit
        if matched is not None:
            matched.recent_events = list(ev_list)

    return DumpsysSensorSnapshot(
        available=available,
        returncode=returncode,
        error=error,
        command=list(command) if command is not None else ["dumpsys", "sensorservice"],
        sensors=sensors,
        active_sensor_names=active_names,
        recent_events=recent_events,
    )


def _resolve_dumpsys_binary(dumpsys_bin: Optional[str] = None) -> str:
    """Resolve the Android ``dumpsys`` binary path, defaulting to ``dumpsys``."""
    if dumpsys_bin:
        return dumpsys_bin
    found = shutil.which("dumpsys")
    if found:
        return found
    for candidate in ("/system/bin/dumpsys", "/system/xbin/dumpsys"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return "dumpsys"


def run_dumpsys_sensorservice(
    timeout_s: float = DEFAULT_DUMPSYS_TIMEOUT_SEC,
    *,
    runner: Optional[Callable[[List[str], float], Tuple[int, str, str]]] = None,
    dumpsys_bin: Optional[str] = None,
) -> DumpsysSensorSnapshot:
    """Run ``dumpsys sensorservice`` safely with a short timeout and parse its output."""
    validated_timeout = require_bounded_float(
        timeout_s, "dumpsys_timeout_s", min_value=0.1, clamp=True
    )
    cmd = [_resolve_dumpsys_binary(dumpsys_bin), "sensorservice"]

    if runner is not None:
        try:
            rc, stdout, stderr = runner(cmd, validated_timeout)
        except FileNotFoundError:
            return DumpsysSensorSnapshot(
                available=False,
                returncode=None,
                error="dumpsys_not_found",
                command=cmd,
            )
        except subprocess.TimeoutExpired:
            return DumpsysSensorSnapshot(
                available=False,
                returncode=None,
                error="dumpsys_timeout",
                command=cmd,
            )
        except OSError as exc:
            return DumpsysSensorSnapshot(
                available=False,
                returncode=None,
                error=f"dumpsys_os_error:{exc}",
                command=cmd,
            )
        except Exception as exc:
            return DumpsysSensorSnapshot(
                available=False,
                returncode=None,
                error=f"dumpsys_runner_error:{exc}",
                command=cmd,
            )
    else:
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=validated_timeout,
                check=False,
            )
            rc, stdout, stderr = proc.returncode, proc.stdout, proc.stderr
        except FileNotFoundError:
            return DumpsysSensorSnapshot(
                available=False,
                returncode=None,
                error="dumpsys_not_found",
                command=cmd,
            )
        except subprocess.TimeoutExpired:
            return DumpsysSensorSnapshot(
                available=False,
                returncode=None,
                error="dumpsys_timeout",
                command=cmd,
            )
        except OSError as exc:
            return DumpsysSensorSnapshot(
                available=False,
                returncode=None,
                error=f"dumpsys_os_error:{exc}",
                command=cmd,
            )

    if rc != 0:
        err_msg = (stderr or f"exit_code_{rc}").strip()[:200]
        return parse_dumpsys_sensorservice(
            stdout or "",
            command=cmd,
            returncode=rc,
            available=False,
            error=err_msg,
        )

    return parse_dumpsys_sensorservice(
        stdout or "",
        command=cmd,
        returncode=0,
        available=True,
        error=None,
    )


def _select_dumpsys_sensors_by_type(
    snapshot: DumpsysSensorSnapshot,
) -> Dict[str, DumpsysSensorEntry]:
    """Select the best representative dumpsys sensor per canonical sensor type."""
    selected: Dict[str, Tuple[Tuple[int, int, int, int], DumpsysSensorEntry]] = {}
    for idx, entry in enumerate(snapshot.sensors):
        stype = entry.sensor_type
        if stype not in SENSOR_TYPES:
            continue
        is_exact_android_type = 0 if (
            (entry.type_name or "").strip().lower() in ANDROID_PRIMARY_SENSOR_TYPE_MAP
            or (entry.type_id in ANDROID_PRIMARY_SENSOR_TYPE_IDS)
        ) else 1
        is_wakeup = 1 if entry.wake_up is True else 0
        is_inactive = 0 if entry.active else 1
        rank = (is_exact_android_type, is_wakeup, is_inactive, idx)
        prev = selected.get(stype)
        if prev is None or rank < prev[0]:
            selected[stype] = (rank, entry)
    return {stype: pair[1] for stype, pair in selected.items()}


def _dumpsys_descriptor_for_sensor(
    stype: str,
    entry: DumpsysSensorEntry,
    *,
    unit: str,
    overrides: Dict[str, float],
) -> SensorDescriptor:
    if stype in overrides:
        scale = overrides[stype]
        scale_src = "override"
    elif entry.resolution is not None and entry.resolution > 0.0:
        scale = entry.resolution
        scale_src = "dumpsys_resolution"
    else:
        scale = 1.0
        scale_src = "dumpsys_sensorservice"
    return SensorDescriptor(
        sensor_type=stype,
        status=STATUS_STANDBY_SENSOR_BRIDGE_REQUIRED,
        source_kind="dumpsys_sensorservice",
        device_name=entry.name,
        evdev_path=None,
        sysfs_enable_path=None,
        iio_node=None,
        scale=scale,
        scale_source=scale_src,
        offset=0.0,
        unit=unit,
        bridge_path=None,
        dumpsys_sensor=entry,
    )


@dataclasses.dataclass
class SensorDescriptor:
    sensor_type: str
    status: str
    source_kind: str  # "evdev", "iio", "android_bridge", "dumpsys_sensorservice", "none"
    device_name: Optional[str]
    evdev_path: Optional[str]
    sysfs_enable_path: Optional[str]
    iio_node: Optional[IioSensorNode]
    scale: float
    scale_source: str
    offset: float
    unit: str
    bridge_path: Optional[str] = None
    dumpsys_sensor: Optional[DumpsysSensorEntry] = None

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
            "dumpsys_sensor": self.dumpsys_sensor.to_dict() if self.dumpsys_sensor else None,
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
    dumpsys: Optional[DumpsysSensorSnapshot] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ts": self.ts,
            "sysfs": self.sysfs.to_dict(),
            "android_bridge": self.bridge.to_dict() if self.bridge else None,
            "dumpsys_sensorservice": self.dumpsys.to_dict() if self.dumpsys else None,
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
    dumpsys_timeout_s: float = DEFAULT_DUMPSYS_TIMEOUT_SEC,
    enable_dumpsys_fallback: bool = True,
    dumpsys_runner: Optional[Callable[[List[str], float], Tuple[int, str, str]]] = None,
) -> HardwareInventory:
    """Run full hardware feasibility probe across /sys, IIO, evdev, Android bridge, and dumpsys."""
    mode = (backend_mode or "auto").strip().lower()
    if mode not in ("auto", "sysfs", "bridge"):
        raise ValueError(f"Unsupported backend_mode: {backend_mode!r}")

    validated_bridge_stale_sec = require_bounded_float(
        bridge_stale_sec, "bridge_stale_sec", min_value=0.1, clamp=True
    )
    validated_dumpsys_timeout_s = require_bounded_float(
        dumpsys_timeout_s, "dumpsys_timeout_s", min_value=0.1, clamp=True
    )
    validated_now = (
        require_finite_float(now, "now") if now is not None else None
    )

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
            stale_sec=validated_bridge_stale_sec,
        ).read_snapshot(now=validated_now)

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

    # Invoke read-only dumpsys sensorservice fallback when /sys or IIO nodes are absent
    # and the Android SensorManager bridge is not yet active.
    dumpsys_snap: Optional[DumpsysSensorSnapshot] = None
    dumpsys_by_type: Dict[str, DumpsysSensorEntry] = {}
    bridge_active = (
        bridge_snap is not None and bridge_snap.status != STATUS_STANDBY_BRIDGE_MISSING
    )
    if (
        mode == "auto"
        and enable_dumpsys_fallback
        and not bridge_active
        and (not sysfs_status.mounted or not iio_devices)
    ):
        needs_fallback = (not sysfs_status.mounted) or any(
            (stype not in iio_by_type) and (stype not in evdev_by_type)
            for stype in SENSOR_TYPES
        )
        if needs_fallback:
            dumpsys_snap = run_dumpsys_sensorservice(
                timeout_s=validated_dumpsys_timeout_s,
                runner=dumpsys_runner,
            )
            if dumpsys_snap.available:
                dumpsys_by_type = _select_dumpsys_sensors_by_type(dumpsys_snap)

    sensors: Dict[str, SensorDescriptor] = {}
    for stype in SENSOR_TYPES:
        unit = SENSOR_UNITS[stype]
        if mode == "bridge" and bridge_snap is not None:
            sensors[stype] = _bridge_descriptor_for_sensor(stype, bridge_snap, unit=unit)
            continue

        ev_entry = evdev_by_type.get(stype)
        sf_node = sysfs_by_type.get(stype)
        ii_node = iio_by_type.get(stype)
        ds_entry = dumpsys_by_type.get(stype)

        if not sysfs_status.mounted:
            # Prefer Android SensorManager bridge when active, or surface bridge stale/invalid
            if bridge_snap is not None and bridge_snap.status != STATUS_STANDBY_BRIDGE_MISSING:
                sensors[stype] = _bridge_descriptor_for_sensor(
                    stype, bridge_snap, unit=unit
                )
                continue
            # Fall back to dumpsys sensorservice inventory when reachable (read-only)
            if ds_entry is not None:
                sensors[stype] = _dumpsys_descriptor_for_sensor(
                    stype, ds_entry, unit=unit, overrides=overrides
                )
                continue
            # Chroot /sys unmounted and no bridge/dumpsys: report STANDBY_SYSFS_UNAVAILABLE explicitly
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

        # Fall back to Android SensorManager bridge whenever a bridge snapshot
        # exists (even if individual sensor fields are still null during warmup
        # or the snapshot is temporarily stale/invalid).
        if bridge_snap is not None and bridge_snap.status != STATUS_STANDBY_BRIDGE_MISSING:
            sensors[stype] = _bridge_descriptor_for_sensor(stype, bridge_snap, unit=unit)
            continue

        # Fall back to dumpsys sensorservice inventory when reachable (read-only)
        if ds_entry is not None:
            sensors[stype] = _dumpsys_descriptor_for_sensor(
                stype, ds_entry, unit=unit, overrides=overrides
            )
            continue

        # No evdev, IIO, bridge, or dumpsys channels found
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
        ts=time.time() if validated_now is None else validated_now,
        sysfs=sysfs_status,
        sensors=sensors,
        input_devices=input_devices,
        sysfs_sensor_nodes=sysfs_nodes,
        iio_devices=iio_devices,
        bridge=bridge_snap,
        dumpsys=dumpsys_snap,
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
        x = (raw_vals["x"] + desc.offset) * desc.scale
        y = (raw_vals["y"] + desc.offset) * desc.scale
        z = (raw_vals["z"] + desc.offset) * desc.scale
        if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(z)):
            raise OSError(f"Non-finite IIO scaled sample for {desc.sensor_type}")
        return {
            "ts": ts,
            "x": x,
            "y": y,
            "z": z,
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
        scaled = val * desc.scale
        if not math.isfinite(scaled):
            raise OSError(f"Non-finite IIO scaled input: {node.input_path}")
        return {
            "ts": ts,
            "raw": val,
            "value": scaled,
            "unit": desc.unit,
        }
    raw_path = node.raw_paths.get("value")
    if raw_path:
        raw_val = _read_float(raw_path)
        if raw_val is None:
            raise OSError(f"Failed reading IIO raw: {raw_path}")
        scaled = (raw_val + desc.offset) * desc.scale
        if not math.isfinite(scaled):
            raise OSError(f"Non-finite IIO scaled raw: {raw_path}")
        return {
            "ts": ts,
            "raw": raw_val,
            "value": scaled,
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
