"""Shared pure-Python stdlib reader for the Android SensorManager SLPI/QMI bridge.

Used by both production ``deck/sensor_daemon.py`` and lab ``deck/lab/sensor_probe``
so both share one validated parser and security contract.

Mirrors the ``com.local.wifiscan`` bind-mount bridge pattern:
- Reads ``<bridge_dir>/sensor_bridge.json`` (default
  ``/data/adb/edge-core/sensor_bridge/sensor_bridge.json``, overridable via
  ``SENSOR_BRIDGE_DIR`` or ``DECK_LAB_SENSOR_BRIDGE_DIR``).
- Enforces ``lstat`` directory checks, ``O_NOFOLLOW | O_NONBLOCK`` open,
  ``fstat`` regular-file verification, a strict 64 KiB size cap, SI unit
  validation, and staleness thresholds.
- ZERO-MOCK: missing, stale, or malformed snapshots produce explicit
  ``STANDBY_BRIDGE_*`` status codes with ``None`` readings.
"""
from __future__ import annotations

import dataclasses
import errno
import json
import math
import os
import stat
import time
from typing import Any, Dict, List, Mapping, Optional, Tuple

ENV_SENSOR_BRIDGE_DIR = "SENSOR_BRIDGE_DIR"
ENV_LAB_SENSOR_BRIDGE_DIR = "DECK_LAB_SENSOR_BRIDGE_DIR"
DEFAULT_BRIDGE_DIR = "/data/adb/edge-core/sensor_bridge"
DEFAULT_BRIDGE_FILENAME = "sensor_bridge.json"
MAX_BRIDGE_FILE_BYTES = 64 * 1024  # 64 KiB strict ceiling
DEFAULT_BRIDGE_STALE_SEC = 5.0

SENSOR_TYPES: Tuple[str, ...] = ("accel", "gyro", "mag", "baro")

SENSOR_UNITS: Dict[str, str] = {
    "accel": "m/s^2",
    "gyro": "rad/s",
    "mag": "uT",
    "baro": "hPa",
}

STATUS_LIVE = "LIVE"
STATUS_STANDBY_NO_HARDWARE = "STANDBY_NO_HARDWARE"
STATUS_STANDBY_BRIDGE_MISSING = "STANDBY_BRIDGE_MISSING"
STATUS_STANDBY_BRIDGE_STALE = "STANDBY_BRIDGE_STALE"
STATUS_STANDBY_BRIDGE_INVALID = "STANDBY_BRIDGE_INVALID"


def get_bridge_dir(env: Optional[Mapping[str, str]] = None) -> str:
    """Resolve Android SensorManager bridge directory, honoring env overrides.

    Checks ``SENSOR_BRIDGE_DIR`` first, then ``DECK_LAB_SENSOR_BRIDGE_DIR``,
    falling back to ``/data/adb/edge-core/sensor_bridge``.
    """
    source = os.environ if env is None else env
    for key in (ENV_SENSOR_BRIDGE_DIR, ENV_LAB_SENSOR_BRIDGE_DIR):
        raw = source.get(key, "").strip()
        if raw:
            return raw
    return DEFAULT_BRIDGE_DIR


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
            "error": self.error,
            "sensors": {k: v.to_dict() for k, v in self.sensors.items()},
        }


def _parse_finite_float(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    fval = float(value)
    if not math.isfinite(fval):
        return None
    return fval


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
        max_file_bytes: int = MAX_BRIDGE_FILE_BYTES,
    ) -> None:
        self.bridge_dir = bridge_dir if bridge_dir is not None else get_bridge_dir()
        self.filename = filename
        self.stale_sec = max(0.1, float(stale_sec))
        self.max_file_bytes = max(256, min(MAX_BRIDGE_FILE_BYTES, int(max_file_bytes)))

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

        sensor_age = ts_now - sensor_ts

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
        if isinstance(entry_status, str) and entry_status.strip().upper().startswith("STANDBY"):
            st_upper = entry_status.strip().upper()
            return BridgeSensorReading(
                sensor_type=stype,
                status=st_upper,
                ts=sensor_ts,
                unit=expected_unit,
                accuracy=accuracy,
                stale=raw_stale or (sensor_age > effective_stale_sec),
                age_s=sensor_age,
                sensor_name=sensor_name,
                error=f"helper_reported_{st_upper.lower()}",
            )

        if raw_stale or sensor_age > effective_stale_sec:
            return BridgeSensorReading(
                sensor_type=stype,
                status=STATUS_STANDBY_BRIDGE_STALE,
                ts=sensor_ts,
                unit=expected_unit,
                accuracy=accuracy,
                stale=True,
                age_s=sensor_age,
                sensor_name=sensor_name,
                error="sensor_sample_stale",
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
        ts_now = time.time() if now is None else float(now)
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
                )
            effective_stale_sec = min(self.stale_sec, parsed_stale)

        age_s = ts_now - snap_ts
        if age_s > effective_stale_sec:
            return self._empty_snapshot(
                STATUS_STANDBY_BRIDGE_STALE,
                f"snapshot_stale:{age_s:.2f}s>{effective_stale_sec:.2f}s",
                ts=snap_ts,
                age_s=age_s,
                source=source,
                stale=True,
            )

        helper_status = str(doc.get("status") or STATUS_LIVE).strip().upper()
        if helper_status.startswith("STANDBY"):
            return self._empty_snapshot(
                helper_status,
                str(doc.get("error") or f"helper_reported_{helper_status.lower()}"),
                ts=snap_ts,
                age_s=age_s,
                source=source,
                stale=(helper_status == STATUS_STANDBY_BRIDGE_STALE),
            )

        sensors: Dict[str, BridgeSensorReading] = {}
        for stype in SENSOR_TYPES:
            sensors[stype] = self._parse_sensor_entry(
                stype,
                doc.get(stype),
                snap_ts=snap_ts,
                ts_now=ts_now,
                effective_stale_sec=effective_stale_sec,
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
            error=overall_err,
            sensors=sensors,
        )
