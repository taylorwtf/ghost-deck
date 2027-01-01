#!/usr/bin/env python3
"""Isolated lab 9-DOF + barometer fusion daemon.

- Acquires a single-instance flock at /data/local/lab/sensor_probe.lock.
- Runs hardware feasibility discovery, activates available sysfs/IIO sensors,
  and cleanly disables all activated sensors on SIGINT/SIGTERM or exit.
- Reads full EV_ABS + SYN_REPORT 3-axis vectors and IIO pressure/sensor nodes.
- Runs a pure-Python 9-DOF complementary filter + tilt-compensated compass.
- Writes atomic state snapshots to /data/local/lab/sensor_state.json and
  appends structured records to /data/local/lab/sensor_fusion.jsonl.
- Self-healing read loop closes failed fds immediately and re-scans after
  transient errors without crashing or leaking file descriptors.
"""
from __future__ import annotations

import argparse
import os
import signal
import sys
import time
from typing import Any, Dict, List, Optional

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))))

from deck.lab.sensor_probe import (
    DEFAULT_BRIDGE_COORDINATE_FRAME,
    DEFAULT_BRIDGE_SOCKET,
    DEFAULT_BRIDGE_SOCKET_TIMEOUT_SEC,
    DEFAULT_BRIDGE_STALE_SEC,
    DEFAULT_JSONL_BACKUPS,
    DEFAULT_JSONL_FILE,
    DEFAULT_JSONL_MAX_BYTES,
    DEFAULT_LOCK_FILE,
    DEFAULT_MOUNT_ORIENTATION,
    DEFAULT_STATE_FILE,
    ENV_MOUNT_ORIENTATION,
    SENSOR_TYPES,
    STATUS_LIVE,
    STATUS_READY,
    STATUS_STANDBY_BRIDGE_INVALID,
    STATUS_STANDBY_BRIDGE_MISSING,
    STATUS_STANDBY_BRIDGE_STALE,
    STATUS_STANDBY_ENABLE_FAILED,
    STATUS_STANDBY_NO_DATA,
    STATUS_STANDBY_NO_HARDWARE,
    STATUS_STANDBY_READ_ERROR,
    STATUS_STANDBY_SYSFS_UNAVAILABLE,
    STATUS_STOPPED,
    VALID_MOUNT_ORIENTATIONS,
    get_mount_orientation,
    normalize_mount_orientation,
)
from deck.lab.sensor_probe.discovery import (
    BridgeSnapshot,
    HardwareInventory,
    SensorActivator,
    SensorBridgeBackend,
    SensorDescriptor,
    probe_hardware,
    read_iio_sample,
)
from deck.lab.sensor_probe.evdev import (
    EvdevScalarAssembler,
    EvdevVectorAssembler,
    read_nonblocking_events,
)
from deck.lab.sensor_probe.fusion import (
    Complementary9DOFFilter,
    remap_vector_to_body_frame,
)
from deck.lab.sensor_probe.io_utils import (
    LockBusyError,
    RotatingJsonlWriter,
    SingleInstanceLock,
    append_jsonl,
    atomic_write_json,
)

try:
    from deck.lab.validation import (
        argparse_finite_float,
        argparse_positive_float,
        require_bounded_float,
        require_finite_float,
        require_positive_float,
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
        require_positive_float,
    )


class SensorHandle:
    """Manages an active evdev fd, IIO reader, or Android bridge reader for one sensor type."""

    def __init__(self, desc: SensorDescriptor) -> None:
        self.desc = desc
        self.fd: Optional[int] = None
        self.status: str = desc.status
        self.last_error: Optional[str] = None
        self.last_sample_ts: Optional[float] = None
        self.last_bridge_ts: Optional[float] = None
        self.last_accuracy: Optional[int] = None
        self.last_sample: Optional[Dict[str, Any]] = None
        self.sample_count: int = 0
        self.vec_assembler: Optional[EvdevVectorAssembler] = None
        self.scalar_assembler: Optional[EvdevScalarAssembler] = None

        if desc.source_kind == "evdev":
            if desc.sensor_type == "baro":
                self.scalar_assembler = EvdevScalarAssembler(
                    scale=desc.scale, unit=desc.unit, offset=desc.offset
                )
            else:
                self.vec_assembler = EvdevVectorAssembler(
                    scale=desc.scale,
                    unit=desc.unit,
                    offset=(desc.offset, desc.offset, desc.offset),
                )

    def open_evdev(self) -> bool:
        if self.desc.source_kind != "evdev" or not self.desc.evdev_path:
            return False
        self.close()
        try:
            self.fd = os.open(self.desc.evdev_path, os.O_RDONLY | os.O_NONBLOCK)
            self.status = STATUS_STANDBY_NO_DATA
            self.last_error = None
            return True
        except OSError as exc:
            self.fd = None
            self.status = STATUS_STANDBY_READ_ERROR
            self.last_error = str(exc)
            return False

    def close(self) -> None:
        fd = self.fd
        if fd is not None:
            self.fd = None
            try:
                os.close(fd)
            except OSError:
                pass


class LabFusionDaemon:
    """Self-healing 9-DOF + barometer lab daemon."""

    def __init__(
        self,
        sys_root: str = "/sys",
        proc_root: str = "/proc",
        dev_root: str = "/dev",
        state_file: str = DEFAULT_STATE_FILE,
        jsonl_file: str = DEFAULT_JSONL_FILE,
        lock_file: str = DEFAULT_LOCK_FILE,
        poll_interval_s: float = 0.05,
        emit_interval_s: float = 0.2,
        rescan_interval_s: float = 5.0,
        alpha: float = 0.96,
        mag_alpha: float = 0.92,
        declination_deg: float = 0.0,
        scale_overrides: Optional[Dict[str, float]] = None,
        jsonl_max_bytes: int = DEFAULT_JSONL_MAX_BYTES,
        jsonl_backups: int = DEFAULT_JSONL_BACKUPS,
        bridge_dir: Optional[str] = None,
        bridge_socket: Optional[str] = None,
        bridge_socket_timeout_sec: float = DEFAULT_BRIDGE_SOCKET_TIMEOUT_SEC,
        bridge_stale_sec: float = DEFAULT_BRIDGE_STALE_SEC,
        backend_mode: str = "auto",
        mount_orientation: Optional[str] = None,
    ) -> None:
        mode = (backend_mode or "auto").strip().lower()
        if mode not in ("auto", "sysfs", "bridge"):
            raise ValueError(f"Unsupported backend_mode: {backend_mode!r}")

        self.mount_orientation = (
            normalize_mount_orientation(mount_orientation)
            if mount_orientation is not None
            else get_mount_orientation()
        )
        self.sys_root = sys_root
        self.proc_root = proc_root
        self.dev_root = dev_root
        self.bridge_dir = bridge_dir
        self.bridge_socket = bridge_socket
        self.bridge_socket_timeout_sec = require_bounded_float(
            bridge_socket_timeout_sec,
            "bridge_socket_timeout_sec",
            min_value=0.01,
            max_value=10.0,
            clamp=True,
        )
        self.bridge_stale_sec = require_bounded_float(
            bridge_stale_sec, "bridge_stale_sec", min_value=0.1, clamp=True
        )
        self.backend_mode = mode
        self.poll_interval_s = require_bounded_float(
            poll_interval_s, "poll_interval_s", min_value=0.005, clamp=True
        )
        self.emit_interval_s = require_bounded_float(
            emit_interval_s, "emit_interval_s", min_value=0.02, clamp=True
        )
        self.rescan_interval_s = require_bounded_float(
            rescan_interval_s, "rescan_interval_s", min_value=0.5, clamp=True
        )
        validated_alpha = require_bounded_float(
            alpha, "alpha", min_value=0.0, max_value=1.0, clamp=True
        )
        validated_mag_alpha = require_bounded_float(
            mag_alpha, "mag_alpha", min_value=0.0, max_value=1.0, clamp=True
        )
        validated_declination_deg = require_finite_float(
            declination_deg, "declination_deg"
        )
        validated_scales: Dict[str, float] = {}
        for key, val in (scale_overrides or {}).items():
            validated_scales[key] = require_finite_float(
                val, f"scale override for '{key}'"
            )
        self.scale_overrides = validated_scales

        self.bridge_backend = SensorBridgeBackend(
            bridge_dir=self.bridge_dir,
            bridge_socket=self.bridge_socket,
            stale_sec=self.bridge_stale_sec,
            socket_timeout_sec=self.bridge_socket_timeout_sec,
        )
        self.last_bridge_snapshot: Optional[BridgeSnapshot] = None
        self.state_file = state_file
        self.jsonl_file = jsonl_file
        self.lock_file = lock_file
        self.jsonl_writer = RotatingJsonlWriter(
            jsonl_file,
            max_total_bytes=jsonl_max_bytes,
            backup_count=jsonl_backups,
        )

        self.activator = SensorActivator()
        self.fusion = Complementary9DOFFilter(
            alpha=validated_alpha,
            mag_alpha=validated_mag_alpha,
            declination_deg=validated_declination_deg,
        )
        self.handles: Dict[str, SensorHandle] = {}
        self.inventory: Optional[HardwareInventory] = None
        self._stop_requested = False
        self._last_rescan_ts = 0.0
        self._rescan_count = 0
        self._error_count = 0
        self._need_rescan = False

    def request_stop(self, signum: Optional[int] = None, _frame: Any = None) -> None:
        self._stop_requested = True

    def _close_all_handles(self) -> None:
        for handle in self.handles.values():
            handle.close()

    def _attach_inventory(self, inventory: HardwareInventory) -> None:
        self.inventory = inventory
        if inventory.bridge is not None:
            self.last_bridge_snapshot = inventory.bridge
        for stype in SENSOR_TYPES:
            desc = inventory.sensors[stype]
            existing = self.handles.get(stype)

            # Keep healthy active handles untouched during rescan
            if (
                existing is not None
                and existing.status in (STATUS_LIVE, STATUS_STANDBY_NO_DATA)
                and existing.desc.source_kind == desc.source_kind
                and existing.desc.evdev_path == desc.evdev_path
                and existing.desc.bridge_path == desc.bridge_path
                and (
                    existing.desc.source_kind != "evdev"
                    or existing.fd is not None
                )
            ):
                continue

            if existing is not None:
                existing.close()

            handle = SensorHandle(desc)
            if desc.status == STATUS_READY:
                if desc.sysfs_enable_path:
                    ok, err = self.activator.enable(stype, desc.sysfs_enable_path)
                    if not ok:
                        handle.status = STATUS_STANDBY_ENABLE_FAILED
                        handle.last_error = err
                        self.handles[stype] = handle
                        continue
                if desc.source_kind == "evdev":
                    handle.open_evdev()
                elif desc.source_kind in ("iio", "android_bridge"):
                    handle.status = STATUS_STANDBY_NO_DATA
            elif desc.source_kind == "android_bridge" and inventory.bridge is not None:
                reading = inventory.bridge.sensors.get(stype)
                handle.last_error = (
                    reading.error if reading is not None else inventory.bridge.error
                )
            self.handles[stype] = handle

    def rescan(self) -> HardwareInventory:
        self._last_rescan_ts = time.monotonic()
        self._rescan_count += 1
        self._need_rescan = False
        inv = probe_hardware(
            sys_root=self.sys_root,
            proc_root=self.proc_root,
            dev_root=self.dev_root,
            scale_overrides=self.scale_overrides,
            bridge_dir=self.bridge_dir,
            bridge_socket=self.bridge_socket,
            bridge_socket_timeout_sec=self.bridge_socket_timeout_sec,
            bridge_stale_sec=self.bridge_stale_sec,
            backend_mode=self.backend_mode,
        )
        self._attach_inventory(inv)
        return inv

    def _poll_bridge(self, now: Optional[float] = None) -> int:
        """Poll Android SensorManager bridge once for all bridge-backed handles."""
        bridge_handles = [
            (stype, h)
            for stype, h in self.handles.items()
            if h.desc.source_kind == "android_bridge"
        ]
        if not bridge_handles:
            return 0

        snap = self.bridge_backend.read_snapshot(now=now)
        self.last_bridge_snapshot = snap

        if snap.status in (
            STATUS_STANDBY_BRIDGE_MISSING,
            STATUS_STANDBY_BRIDGE_STALE,
            STATUS_STANDBY_BRIDGE_INVALID,
        ):
            for _stype, handle in bridge_handles:
                handle.status = snap.status
                handle.last_error = snap.error
            return 0

        new_samples = 0
        for stype, handle in bridge_handles:
            reading = snap.sensors.get(stype)
            if reading is None:
                handle.status = STATUS_STANDBY_NO_HARDWARE
                handle.last_error = "sensor_absent_in_bridge"
                continue
            if reading.status != STATUS_LIVE or reading.values is None or reading.ts is None:
                handle.status = reading.status
                handle.last_error = reading.error
                handle.last_accuracy = reading.accuracy
                continue

            handle.status = STATUS_LIVE
            handle.last_error = None
            handle.last_accuracy = reading.accuracy
            if reading.sensor_name and not handle.desc.device_name:
                handle.desc.device_name = reading.sensor_name

            # Deduplicate unchanged snapshots so gyro integration dt is never double-counted
            if handle.last_bridge_ts is not None and reading.ts == handle.last_bridge_ts:
                continue

            handle.last_bridge_ts = reading.ts
            handle.last_sample_ts = reading.ts
            handle.sample_count += 1
            new_samples += 1

            if stype == "baro":
                pressure = reading.values["pressure_hpa"]
                handle.last_sample = {
                    "pressure_hpa": round(pressure, 3),
                    "unit": reading.unit,
                    "accuracy": reading.accuracy,
                    "stale": False,
                }
                self.fusion.update_pressure(pressure)
            else:
                x = reading.values["x"]
                y = reading.values["y"]
                z = reading.values["z"]
                bx, by, bz = remap_vector_to_body_frame(
                    x,
                    y,
                    z,
                    coordinate_frame=(
                        snap.coordinate_frame or DEFAULT_BRIDGE_COORDINATE_FRAME
                    ),
                    mount_orientation=self.mount_orientation,
                )
                handle.last_sample = {
                    "x": round(bx, 5),
                    "y": round(by, 5),
                    "z": round(bz, 5),
                    "unit": reading.unit,
                    "accuracy": reading.accuracy,
                    "stale": False,
                }
                self._feed_fusion_vector(stype, bx, by, bz, reading.ts)

        return new_samples

    def poll_once(self, now: Optional[float] = None) -> int:
        """Poll all active evdev, IIO, and Android bridge sensors once."""
        new_samples = self._poll_bridge(now=now)
        for stype in SENSOR_TYPES:
            handle = self.handles.get(stype)
            if handle is None or handle.desc.source_kind == "android_bridge":
                continue

            if handle.desc.source_kind == "evdev" and handle.fd is not None:
                try:
                    events = read_nonblocking_events(handle.fd)
                except OSError as exc:
                    # Self-healing: immediately close broken fd so no leak occurs
                    handle.close()
                    handle.status = STATUS_STANDBY_READ_ERROR
                    handle.last_error = str(exc)
                    self._error_count += 1
                    self._need_rescan = True
                    continue

                for ev in events:
                    if handle.vec_assembler is not None:
                        vec = handle.vec_assembler.feed(ev)
                        if vec is not None:
                            new_samples += 1
                            handle.sample_count += 1
                            handle.last_sample_ts = vec.ts
                            handle.status = STATUS_LIVE
                            handle.last_sample = {
                                "x": round(vec.x, 5),
                                "y": round(vec.y, 5),
                                "z": round(vec.z, 5),
                                "raw_x": vec.raw_x,
                                "raw_y": vec.raw_y,
                                "raw_z": vec.raw_z,
                                "unit": vec.unit,
                            }
                            self._feed_fusion_vector(stype, vec.x, vec.y, vec.z, vec.ts)
                    elif handle.scalar_assembler is not None:
                        sc = handle.scalar_assembler.feed(ev)
                        if sc is not None:
                            new_samples += 1
                            handle.sample_count += 1
                            handle.last_sample_ts = sc.ts
                            handle.status = STATUS_LIVE
                            handle.last_sample = {
                                "pressure_hpa": round(sc.value, 3),
                                "raw": sc.raw,
                                "unit": sc.unit,
                            }
                            self.fusion.update_pressure(sc.value)

            elif handle.desc.source_kind == "iio" and handle.status in (
                STATUS_READY,
                STATUS_STANDBY_NO_DATA,
                STATUS_LIVE,
            ):
                try:
                    sample = read_iio_sample(handle.desc)
                except OSError as exc:
                    handle.status = STATUS_STANDBY_READ_ERROR
                    handle.last_error = str(exc)
                    self._error_count += 1
                    self._need_rescan = True
                    continue
                if sample is not None:
                    new_samples += 1
                    handle.sample_count += 1
                    handle.last_sample_ts = sample["ts"]
                    handle.status = STATUS_LIVE
                    if stype == "baro":
                        handle.last_sample = {
                            "pressure_hpa": round(sample["value"], 3),
                            "raw": sample["raw"],
                            "unit": sample["unit"],
                        }
                        self.fusion.update_pressure(sample["value"])
                    else:
                        handle.last_sample = {
                            "x": round(sample["x"], 5),
                            "y": round(sample["y"], 5),
                            "z": round(sample["z"], 5),
                            "raw_x": sample["raw_x"],
                            "raw_y": sample["raw_y"],
                            "raw_z": sample["raw_z"],
                            "unit": sample["unit"],
                        }
                        self._feed_fusion_vector(
                            stype, sample["x"], sample["y"], sample["z"], sample["ts"]
                        )
        return new_samples

    def _feed_fusion_vector(
        self, stype: str, x: float, y: float, z: float, ts: float
    ) -> None:
        if stype == "accel":
            self.fusion.update_accel(x, y, z)
        elif stype == "gyro":
            self.fusion.update_gyro(x, y, z, ts)
        elif stype == "mag":
            self.fusion.update_mag(x, y, z)

    def build_state_snapshot(self, daemon_status: str = "RUNNING") -> Dict[str, Any]:
        now = time.time()
        fused = self.fusion.snapshot()
        sensors_out: Dict[str, Any] = {}
        for stype in SENSOR_TYPES:
            h = self.handles.get(stype)
            if h is None:
                sensors_out[stype] = {
                    "status": STATUS_STANDBY_NO_HARDWARE,
                    "source_kind": "none",
                    "sample_count": 0,
                    "last_sample": None,
                    "last_sample_ts": None,
                    "error": None,
                }
            else:
                sensors_out[stype] = {
                    "status": h.status,
                    "source_kind": h.desc.source_kind,
                    "device_name": h.desc.device_name,
                    "evdev_path": h.desc.evdev_path,
                    "bridge_path": h.desc.bridge_path,
                    "sysfs_enable_path": h.desc.sysfs_enable_path,
                    "scale": h.desc.scale,
                    "scale_source": h.desc.scale_source,
                    "accuracy": h.last_accuracy,
                    "sample_count": h.sample_count,
                    "last_sample": h.last_sample,
                    "last_sample_ts": h.last_sample_ts,
                    "error": h.last_error,
                }

        bridge_summary: Optional[Dict[str, Any]] = None
        if self.last_bridge_snapshot is not None:
            bridge_summary = {
                "status": self.last_bridge_snapshot.status,
                "bridge_dir": self.last_bridge_snapshot.bridge_dir,
                "bridge_path": self.last_bridge_snapshot.bridge_path,
                "ts": self.last_bridge_snapshot.ts,
                "age_s": (
                    round(self.last_bridge_snapshot.age_s, 4)
                    if self.last_bridge_snapshot.age_s is not None
                    else None
                ),
                "source": self.last_bridge_snapshot.source,
                "coordinate_frame": self.last_bridge_snapshot.coordinate_frame,
                "mount_orientation": self.mount_orientation,
                "error": self.last_bridge_snapshot.error,
            }

        return {
            "ts": now,
            "pid": os.getpid(),
            "daemon_status": daemon_status,
            "backend_mode": self.backend_mode,
            "sysfs_mounted": (
                self.inventory.sysfs.mounted if self.inventory else False
            ),
            "sysfs_reason": (
                self.inventory.sysfs.reason if self.inventory else "not_probed"
            ),
            "android_bridge": bridge_summary,
            "orientation": {
                "pitch_deg": fused.pitch_deg,
                "roll_deg": fused.roll_deg,
                "heading_deg": fused.heading_deg,
                "gravity_mps2": fused.gravity_mps2,
            },
            "barometer": {
                "status": sensors_out["baro"]["status"],
                "pressure_hpa": fused.pressure_hpa,
                "altitude_m": fused.altitude_m,
                "altitude_delta_m": fused.altitude_delta_m,
            },
            "sensors": sensors_out,
            "stats": {
                "rescans": self._rescan_count,
                "read_errors": self._error_count,
                "active_enable_nodes": list(self.activator.activated_paths),
            },
        }

    def build_jsonl_record(self) -> Dict[str, Any]:
        fused = self.fusion.snapshot()
        rec: Dict[str, Any] = {
            "ts": time.time(),
            "type": "fusion_tick",
            "pitch_deg": fused.pitch_deg,
            "roll_deg": fused.roll_deg,
            "heading_deg": fused.heading_deg,
            "gravity_mps2": fused.gravity_mps2,
            "pressure_hpa": fused.pressure_hpa,
            "altitude_m": fused.altitude_m,
            "status": {
                stype: (
                    self.handles[stype].status
                    if stype in self.handles
                    else STATUS_STANDBY_NO_HARDWARE
                )
                for stype in SENSOR_TYPES
            },
        }
        for stype in ("accel", "gyro", "mag"):
            h = self.handles.get(stype)
            if h is not None and h.last_sample is not None:
                rec[stype] = {
                    "x": h.last_sample["x"],
                    "y": h.last_sample["y"],
                    "z": h.last_sample["z"],
                }
            else:
                rec[stype] = None
        return rec

    def run(
        self,
        duration_s: Optional[float] = None,
        install_signals: bool = True,
    ) -> int:
        if duration_s is not None:
            duration_s = require_positive_float(duration_s, "duration_s")

        lock = SingleInstanceLock(self.lock_file)
        try:
            lock.acquire()
        except LockBusyError as exc:
            sys.stderr.write(f"[sensor_probe] {exc}\n")
            return 2
        except OSError as exc:
            sys.stderr.write(
                f"[sensor_probe] Lock I/O error for {self.lock_file}: "
                f"{type(exc).__name__}: {exc}\n"
            )
            return 1

        old_sigint = None
        old_sigterm = None
        if install_signals:
            old_sigint = signal.getsignal(signal.SIGINT)
            old_sigterm = signal.getsignal(signal.SIGTERM)
            signal.signal(signal.SIGINT, self.request_stop)
            signal.signal(signal.SIGTERM, self.request_stop)

        start_mono = time.monotonic()
        last_emit_mono = 0.0

        try:
            inv = self.rescan()
            append_jsonl(
                self.jsonl_file,
                {
                    "ts": time.time(),
                    "type": "init",
                    "pid": os.getpid(),
                    "sysfs": inv.sysfs.to_dict(),
                    "sensors": {
                        k: v.to_dict() for k, v in inv.sensors.items()
                    },
                },
                writer=self.jsonl_writer,
            )
            atomic_write_json(self.state_file, self.build_state_snapshot("RUNNING"))

            while not self._stop_requested:
                now_mono = time.monotonic()
                if duration_s is not None and (now_mono - start_mono) >= duration_s:
                    break

                any_standby = (not self.handles) or any(
                    h.status.startswith("STANDBY")
                    for h in self.handles.values()
                )
                if (self._need_rescan or any_standby) and (
                    now_mono - self._last_rescan_ts >= self.rescan_interval_s
                ):
                    self.rescan()

                self.poll_once()

                if now_mono - last_emit_mono >= self.emit_interval_s:
                    atomic_write_json(
                        self.state_file, self.build_state_snapshot("RUNNING")
                    )
                    append_jsonl(
                        self.jsonl_file,
                        self.build_jsonl_record(),
                        writer=self.jsonl_writer,
                    )
                    last_emit_mono = now_mono

                time.sleep(self.poll_interval_s)
        finally:
            try:
                self._close_all_handles()
                disabled = self.activator.disable_all()
                try:
                    final_state = self.build_state_snapshot(STATUS_STOPPED)
                    final_state["disabled_on_exit"] = disabled
                    atomic_write_json(self.state_file, final_state)
                except (ValueError, TypeError) as exc:
                    fallback_state = {
                        "ts": time.time(),
                        "pid": os.getpid(),
                        "daemon_status": STATUS_STOPPED,
                        "backend_mode": self.backend_mode,
                        "disabled_on_exit": disabled,
                        "shutdown_error": f"{type(exc).__name__}: {exc}",
                    }
                    try:
                        atomic_write_json(self.state_file, fallback_state)
                    except (OSError, ValueError, TypeError):
                        pass
                except OSError:
                    pass
                try:
                    append_jsonl(
                        self.jsonl_file,
                        {
                            "ts": time.time(),
                            "type": "shutdown",
                            "pid": os.getpid(),
                            "disabled_on_exit": disabled,
                        },
                        writer=self.jsonl_writer,
                    )
                except (OSError, ValueError, TypeError):
                    pass
            finally:
                try:
                    if install_signals:
                        if old_sigint is not None:
                            signal.signal(signal.SIGINT, old_sigint)
                        if old_sigterm is not None:
                            signal.signal(signal.SIGTERM, old_sigterm)
                finally:
                    lock.release()
        return 0


def _parse_scale_overrides(items: Optional[List[str]]) -> Dict[str, float]:
    out: Dict[str, float] = {}
    for item in items or []:
        if "=" not in item:
            raise argparse.ArgumentTypeError(
                f"Invalid --scale value '{item}', expected sensor=float (e.g. accel=0.001)"
            )
        key, val = item.split("=", 1)
        key = key.strip().lower()
        if key not in SENSOR_TYPES:
            raise argparse.ArgumentTypeError(
                f"Unknown sensor '{key}', expected one of {SENSOR_TYPES}"
            )
        try:
            parsed = require_finite_float(val, f"--scale value for '{key}'")
        except ValueError as exc:
            raise argparse.ArgumentTypeError(str(exc)) from exc
        out[key] = parsed
    return out


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Isolated chroot lab 9-DOF + barometer fusion daemon."
    )
    parser.add_argument("--sys-root", default="/sys")
    parser.add_argument("--proc-root", default="/proc")
    parser.add_argument("--dev-root", default="/dev")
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
    )
    parser.add_argument(
        "--backend",
        choices=("auto", "sysfs", "bridge"),
        default="auto",
        help="Sensor backend mode: auto (sysfs/evdev + bridge), sysfs, or bridge.",
    )
    parser.add_argument(
        "--mount-orientation",
        choices=VALID_MOUNT_ORIENTATIONS,
        default=None,
        help=(
            "Static tablet mounting orientation for android_sensor_manager bridge "
            f"vectors (default: {DEFAULT_MOUNT_ORIENTATION}, or env {ENV_MOUNT_ORIENTATION})."
        ),
    )
    parser.add_argument("--state-file", default=DEFAULT_STATE_FILE)
    parser.add_argument("--jsonl-file", default=DEFAULT_JSONL_FILE)
    parser.add_argument("--jsonl-max-bytes", type=int, default=DEFAULT_JSONL_MAX_BYTES)
    parser.add_argument("--jsonl-backups", type=int, default=DEFAULT_JSONL_BACKUPS)
    parser.add_argument("--lock-file", default=DEFAULT_LOCK_FILE)
    parser.add_argument("--poll-interval", type=argparse_finite_float, default=0.05)
    parser.add_argument("--emit-interval", type=argparse_finite_float, default=0.2)
    parser.add_argument("--rescan-interval", type=argparse_finite_float, default=5.0)
    parser.add_argument("--duration", type=argparse_positive_float, default=None)
    parser.add_argument("--alpha", type=argparse_finite_float, default=0.96)
    parser.add_argument("--mag-alpha", type=argparse_finite_float, default=0.92)
    parser.add_argument("--declination-deg", type=argparse_finite_float, default=0.0)
    parser.add_argument(
        "--scale",
        action="append",
        default=[],
        help="Optional per-sensor SI scale override, e.g. --scale accel=0.00980665",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        overrides = _parse_scale_overrides(args.scale)
        mount_orientation = (
            normalize_mount_orientation(args.mount_orientation)
            if args.mount_orientation is not None
            else get_mount_orientation()
        )
    except (argparse.ArgumentTypeError, ValueError) as exc:
        parser.error(str(exc))
    daemon = LabFusionDaemon(
        sys_root=args.sys_root,
        proc_root=args.proc_root,
        dev_root=args.dev_root,
        state_file=args.state_file,
        jsonl_file=args.jsonl_file,
        lock_file=args.lock_file,
        poll_interval_s=args.poll_interval,
        emit_interval_s=args.emit_interval,
        rescan_interval_s=args.rescan_interval,
        alpha=args.alpha,
        mag_alpha=args.mag_alpha,
        declination_deg=args.declination_deg,
        scale_overrides=overrides,
        jsonl_max_bytes=args.jsonl_max_bytes,
        jsonl_backups=args.jsonl_backups,
        bridge_dir=args.bridge_dir,
        bridge_socket=args.bridge_socket,
        bridge_socket_timeout_sec=args.bridge_socket_timeout_sec,
        bridge_stale_sec=args.bridge_stale_sec,
        backend_mode=args.backend,
        mount_orientation=mount_orientation,
    )
    return daemon.run(duration_s=args.duration)


if __name__ == "__main__":
    raise SystemExit(main())
