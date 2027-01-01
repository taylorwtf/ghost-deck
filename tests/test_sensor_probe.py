#!/usr/bin/env python3
"""Unit and integration tests for the isolated lab 9-DOF + barometer probe."""
from __future__ import annotations

import argparse
import contextlib
import errno
import io
import json
import math
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from deck.lab.sensor_probe import (  # noqa: E402
    COORDINATE_FRAME_ANDROID_SENSOR_MANAGER,
    COORDINATE_FRAME_BODY_FLU,
    DEFAULT_MOUNT_ORIENTATION,
    ENV_MOUNT_ORIENTATION,
    MAX_BRIDGE_FILE_BYTES,
    STATUS_LIVE,
    STATUS_READY,
    STATUS_STANDBY_BRIDGE_INVALID,
    STATUS_STANDBY_BRIDGE_MISSING,
    STATUS_STANDBY_BRIDGE_STALE,
    STATUS_STANDBY_NO_HARDWARE,
    STATUS_STANDBY_READ_ERROR,
    STATUS_STANDBY_SENSOR_BRIDGE_REQUIRED,
    STATUS_STANDBY_SYSFS_UNAVAILABLE,
    STATUS_STOPPED,
    VALID_MOUNT_ORIENTATIONS,
    get_mount_orientation,
)
from deck.lab.sensor_probe.discovery import (  # noqa: E402
    SensorActivator,
    SensorBridgeBackend,
    _read_float,
    classify_android_sensor_type,
    classify_sensor_name,
    parse_dumpsys_sensorservice,
    probe_hardware,
    read_iio_sample,
    run_dumpsys_sensorservice,
)
from deck.lab.sensor_probe.evdev import (  # noqa: E402
    ABS_PRESSURE,
    ABS_X,
    ABS_Y,
    ABS_Z,
    EV_ABS,
    EV_SYN,
    SYN_DROPPED,
    SYN_REPORT,
    EvdevScalarAssembler,
    EvdevVectorAssembler,
    pack_input_event,
    unpack_input_events,
)
from deck.lab.sensor_probe.fusion import (  # noqa: E402
    Complementary9DOFFilter,
    accel_to_roll_pitch_rad,
    pressure_to_altitude_m,
    remap_vector_to_body_frame,
    tilt_compensated_heading_rad,
)
from deck.lab.sensor_probe.fusion_daemon import (  # noqa: E402
    LabFusionDaemon,
    _parse_scale_overrides,
    build_arg_parser,
    main as fusion_daemon_main,
)
from deck.lab.runtime import (  # noqa: E402
    STANDBY_LOCK_IO_ERROR_PREFIX,
    STANDBY_LOCK_UNSAFE_SYMLINK,
    LockResult,
    RotatingJsonlWriter,
)
from deck.lab.sensor_probe.io_utils import (  # noqa: E402
    LockBusyError,
    SingleInstanceLock,
    atomic_write_json,
    is_lock_held,
)
from deck.lab.sensor_probe.probe import (  # noqa: E402
    build_arg_parser as build_probe_arg_parser,
    format_inventory_table,
    main as probe_main,
    run_probe,
)
from deck.lab.validation import (  # noqa: E402
    argparse_bounded_float,
    argparse_finite_float,
    argparse_non_negative_float,
    argparse_positive_float,
    parse_finite_float,
    parse_non_negative_float,
    require_bounded_float,
    require_finite_float,
    require_int,
    require_non_negative_float,
    require_positive_float,
)
from deck.lab.sensor_probe.verify import (  # noqa: E402
    DEFAULT_MAX_ENABLE_NODE_READ_BYTES,
    DEFAULT_MAX_JSON_READ_BYTES,
    DEFAULT_MAX_JSONL_READ_BYTES,
    _read_enable_node,
    build_arg_parser as build_verify_arg_parser,
    load_jsonl,
    main as verify_main,
    verify_barometer,
    verify_gravity,
    verify_heading_sweep,
    verify_run,
    verify_shutdown_cleanup,
)


def _write_file(path: str, content: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(content)


def _write_bytes(path: str, data: bytes) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(data)


def _rotate_body_vector(
    vx: float, vy: float, vz: float, roll_rad: float, pitch_rad: float
) -> tuple[float, float, float]:
    """Compute R_x(roll) * R_y(pitch) * [vx, vy, vz]^T matching fusion.py convention."""
    cp, sp = math.cos(pitch_rad), math.sin(pitch_rad)
    cr, sr = math.cos(roll_rad), math.sin(roll_rad)
    # R_y(pitch) * v
    x1 = cp * vx - sp * vz
    y1 = vy
    z1 = sp * vx + cp * vz
    # R_x(roll) * v1
    x2 = x1
    y2 = cr * y1 + sr * z1
    z2 = -sr * y1 + cr * z1
    return (x2, y2, z2)


class TestClassificationAndDiscovery(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_lab_sensor_")
        self.sys_root = os.path.join(self.tmpdir, "sys")
        self.proc_root = os.path.join(self.tmpdir, "proc")
        self.dev_root = os.path.join(self.tmpdir, "dev")
        os.makedirs(self.proc_root, exist_ok=True)
        os.makedirs(os.path.join(self.dev_root, "input"), exist_ok=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _create_mounted_sysfs(self) -> None:
        os.makedirs(os.path.join(self.sys_root, "class", "sensors"), exist_ok=True)
        _write_file(
            os.path.join(self.proc_root, "mounts"),
            f"proc /proc proc rw 0 0\nsysfs {self.sys_root} sysfs rw 0 0\n",
        )

    def test_classify_barometer_keywords_and_reject_proximity(self) -> None:
        for name in (
            "bmp280-pressure",
            "lps22hb_baro",
            "mpl3115a2",
            "qti-pressure-sensor",
            "Barometer Sensor",
        ):
            self.assertEqual(classify_sensor_name(name), "baro", msg=name)

        # Proximity sensors must NOT be misclassified as barometer
        for prox_name in ("proximity", "stk3x1x-prs", "apds9930_prox"):
            self.assertIsNone(classify_sensor_name(prox_name), msg=prox_name)

        self.assertEqual(classify_sensor_name("bmi160-accel"), "accel")
        self.assertEqual(classify_sensor_name("bmi160-gyro"), "gyro")
        self.assertEqual(classify_sensor_name("ak09911-compass"), "mag")
        self.assertEqual(classify_sensor_name("mmc3416x_mag"), "mag")

    def test_unmounted_sysfs_reports_standby_sysfs_unavailable(self) -> None:
        # Simulate boot/99-deck.sh chroot where /proc and /dev are mounted, /sys is not
        os.makedirs(self.sys_root, exist_ok=True)  # empty dir, not in /proc/mounts
        _write_file(
            os.path.join(self.proc_root, "mounts"),
            "proc /proc proc rw 0 0\ndevtmpfs /dev devtmpfs rw 0 0\n",
        )
        _write_file(
            os.path.join(self.proc_root, "bus", "input", "devices"),
            'I: Bus=0018 Vendor=0000 Product=0000 Version=0000\n'
            'N: Name="bmi160-accel"\n'
            'H: Handlers=event2\n\n',
        )

        inv = probe_hardware(
            sys_root=self.sys_root, proc_root=self.proc_root, dev_root=self.dev_root
        )
        self.assertFalse(inv.sysfs.mounted)
        for stype in ("accel", "gyro", "mag", "baro"):
            self.assertEqual(
                inv.sensors[stype].status, STATUS_STANDBY_SYSFS_UNAVAILABLE
            )

    def test_discovery_with_evdev_sysfs_and_absent_barometer(self) -> None:
        self._create_mounted_sysfs()
        _write_file(
            os.path.join(self.proc_root, "bus", "input", "devices"),
            'N: Name="bmi160-accel"\n'
            'S: Sysfs=/class/input/input1\n'
            'H: Handlers=event1\n\n'
            'N: Name="bmi160-gyro"\n'
            'S: Sysfs=/class/input/input2\n'
            'H: Handlers=event2\n\n'
            'N: Name="ak09911-compass"\n'
            'S: Sysfs=/class/input/input3\n'
            'H: Handlers=event3\n\n',
        )
        _write_file(
            os.path.join(self.sys_root, "class", "sensors", "bmi160-accel", "name"),
            "bmi160-accel\n",
        )
        _write_file(
            os.path.join(self.sys_root, "class", "sensors", "bmi160-accel", "enable"),
            "0\n",
        )
        _write_file(
            os.path.join(self.sys_root, "class", "sensors", "bmi160-accel", "resolution"),
            "0.0023956\n",
        )
        _write_file(
            os.path.join(self.sys_root, "class", "sensors", "bmi160-gyro", "enable"),
            "0\n",
        )
        _write_file(
            os.path.join(self.sys_root, "class", "sensors", "bmi160-gyro", "scale"),
            "0.001065\n",
        )
        _write_file(
            os.path.join(self.sys_root, "class", "sensors", "ak09911-compass", "enable"),
            "0\n",
        )
        _write_file(
            os.path.join(self.sys_root, "class", "sensors", "ak09911-compass", "scale"),
            "0.15\n",
        )

        report = run_probe(
            sys_root=self.sys_root,
            proc_root=self.proc_root,
            dev_root=self.dev_root,
            test_enable=True,
        )
        self.assertTrue(report["sysfs"]["mounted"])
        self.assertEqual(report["sensors"]["accel"]["status"], STATUS_READY)
        self.assertAlmostEqual(report["sensors"]["accel"]["scale"], 0.0023956, places=6)
        self.assertEqual(report["sensors"]["gyro"]["status"], STATUS_READY)
        self.assertEqual(report["sensors"]["mag"]["status"], STATUS_READY)
        # Barometer absent -> STANDBY_NO_HARDWARE
        self.assertEqual(
            report["sensors"]["baro"]["status"], STATUS_STANDBY_NO_HARDWARE
        )
        # test_enable enabled and cleanly restored every enable node to 0
        self.assertEqual(len(report["activation_test"]), 3)
        for item in report["activation_test"]:
            self.assertTrue(item["enabled"])
            self.assertTrue(item["disabled"])
            with open(item["enable_path"], "r", encoding="ascii") as handle:
                self.assertEqual(handle.read().strip(), "0")

    def test_iio_discovery_and_si_scaling(self) -> None:
        self._create_mounted_sysfs()
        # IIO magnetometer (Gauss -> uT x100)
        mag_dir = os.path.join(self.sys_root, "bus", "iio", "devices", "iio:device0")
        _write_file(os.path.join(mag_dir, "name"), "ak09911\n")
        _write_file(os.path.join(mag_dir, "in_magn_x_raw"), "200\n")
        _write_file(os.path.join(mag_dir, "in_magn_y_raw"), "0\n")
        _write_file(os.path.join(mag_dir, "in_magn_z_raw"), "-400\n")
        _write_file(os.path.join(mag_dir, "in_magn_scale"), "0.0015\n")  # Gauss/LSB

        # IIO barometer (kPa -> hPa x10)
        baro_dir = os.path.join(self.sys_root, "bus", "iio", "devices", "iio:device1")
        _write_file(os.path.join(baro_dir, "name"), "bmp280\n")
        _write_file(os.path.join(baro_dir, "in_pressure_input"), "101.325\n")  # kPa

        inv = probe_hardware(
            sys_root=self.sys_root, proc_root=self.proc_root, dev_root=self.dev_root
        )
        self.assertEqual(inv.sensors["mag"].status, STATUS_READY)
        self.assertEqual(inv.sensors["mag"].source_kind, "iio")
        # 0.0015 Gauss/LSB * 100 = 0.15 uT/LSB -> 200 * 0.15 = 30.0 uT
        mag_sample = read_iio_sample(inv.sensors["mag"])
        self.assertIsNotNone(mag_sample)
        self.assertAlmostEqual(mag_sample["x"], 30.0, places=4)
        self.assertAlmostEqual(mag_sample["z"], -60.0, places=4)

        self.assertEqual(inv.sensors["baro"].status, STATUS_READY)
        baro_sample = read_iio_sample(inv.sensors["baro"])
        self.assertIsNotNone(baro_sample)
        self.assertAlmostEqual(baro_sample["value"], 1013.25, places=3)

    def test_iio_dual_channel_barometer_prefers_input_scaling(self) -> None:
        self._create_mounted_sysfs()
        # Dual-channel LPS22HB-style barometer exposing both input and raw + scale
        baro_dir = os.path.join(self.sys_root, "bus", "iio", "devices", "iio:device0")
        input_path = os.path.join(baro_dir, "in_pressure_input")
        _write_file(os.path.join(baro_dir, "name"), "lps22hb\n")
        _write_file(input_path, "101.325\n")  # kPa (already scaled)
        _write_file(os.path.join(baro_dir, "in_pressure_raw"), "4150272\n")
        _write_file(
            os.path.join(baro_dir, "in_pressure_scale"), "0.000244140625\n"
        )  # 1/4096 kPa/LSB
        _write_file(os.path.join(baro_dir, "in_pressure_offset"), "100\n")

        inv = probe_hardware(
            sys_root=self.sys_root, proc_root=self.proc_root, dev_root=self.dev_root
        )
        baro_desc = inv.sensors["baro"]
        self.assertEqual(baro_desc.status, STATUS_READY)
        self.assertEqual(baro_desc.source_kind, "iio")
        self.assertAlmostEqual(baro_desc.scale, 10.0, places=6)
        self.assertEqual(baro_desc.scale_source, "iio_in_pressure_input_kpa_to_hpa")
        self.assertAlmostEqual(baro_desc.offset, 0.0, places=6)
        self.assertIsNotNone(baro_desc.iio_node)
        self.assertEqual(baro_desc.iio_node.input_path, input_path)
        self.assertEqual(baro_desc.iio_node.raw_paths, {})

        # Verify no double-scaling on initial reading
        sample_low = read_iio_sample(baro_desc)
        self.assertIsNotNone(sample_low)
        self.assertAlmostEqual(sample_low["value"], 1013.25, places=3)

        # Simulate elevation change (-0.02 kPa = -0.20 hPa) and verify_barometer passes
        _write_file(input_path, "101.305\n")
        sample_high = read_iio_sample(baro_desc)
        self.assertIsNotNone(sample_high)
        self.assertAlmostEqual(sample_high["value"], 1013.05, places=3)

        ticks = [
            {"pressure_hpa": sample_low["value"], "status": {"baro": STATUS_LIVE}},
            {"pressure_hpa": sample_high["value"], "status": {"baro": STATUS_LIVE}},
        ]
        verdict = verify_barometer(ticks)
        self.assertTrue(verdict["passed"])
        self.assertEqual(verdict["reason"], "ok")
        self.assertAlmostEqual(verdict["delta_hpa"], 0.2, places=3)

        # If in_pressure_input disappears at runtime, must NOT fall back to raw_path with input scale
        os.unlink(input_path)
        self.assertIsNone(read_iio_sample(baro_desc))

    def test_iio_raw_only_barometer_applies_raw_scale_and_offset(self) -> None:
        self._create_mounted_sysfs()
        baro_dir = os.path.join(self.sys_root, "bus", "iio", "devices", "iio:device0")
        raw_path = os.path.join(baro_dir, "in_pressure_raw")
        _write_file(os.path.join(baro_dir, "name"), "lps22hb\n")
        # (4150172 + 100) * (1/40960) kPa * 10 = 1013.25 hPa
        _write_file(raw_path, "4150172\n")
        _write_file(os.path.join(baro_dir, "in_pressure_offset"), "100\n")
        _write_file(
            os.path.join(baro_dir, "in_pressure_scale"), "0.0000244140625\n"
        )

        inv = probe_hardware(
            sys_root=self.sys_root, proc_root=self.proc_root, dev_root=self.dev_root
        )
        baro_desc = inv.sensors["baro"]
        self.assertEqual(baro_desc.status, STATUS_READY)
        self.assertEqual(baro_desc.source_kind, "iio")
        self.assertAlmostEqual(baro_desc.scale, 0.0000244140625 * 10.0, places=9)
        self.assertEqual(baro_desc.scale_source, "iio_in_pressure_scale")
        self.assertAlmostEqual(baro_desc.offset, 100.0, places=6)
        self.assertIsNotNone(baro_desc.iio_node)
        self.assertIsNone(baro_desc.iio_node.input_path)
        self.assertEqual(baro_desc.iio_node.raw_paths, {"value": raw_path})

        baro_sample = read_iio_sample(baro_desc)
        self.assertIsNotNone(baro_sample)
        self.assertAlmostEqual(baro_sample["value"], 1013.25, places=3)


class TestEvdevFrameAssembly(unittest.TestCase):
    def test_ev_abs_syn_report_vector_assembly_and_partial_updates(self) -> None:
        # Recorded fixture: 2 frames (second frame only updates ABS_X, retaining Y and Z)
        raw_bytes = b"".join(
            [
                pack_input_event(1000.1, EV_ABS, ABS_X, 10),
                pack_input_event(1000.1, EV_ABS, ABS_Y, -20),
                pack_input_event(1000.1, EV_ABS, ABS_Z, 4096),
                pack_input_event(1000.1, EV_SYN, SYN_REPORT, 0),
                pack_input_event(1000.2, EV_ABS, ABS_X, 15),
                pack_input_event(1000.2, EV_SYN, SYN_REPORT, 0),
            ]
        )
        events = unpack_input_events(raw_bytes)
        self.assertEqual(len(events), 6)

        scale = 9.80665 / 4096.0
        assembler = EvdevVectorAssembler(scale=scale, unit="m/s^2")
        samples = [s for s in (assembler.feed(ev) for ev in events) if s is not None]
        self.assertEqual(len(samples), 2)
        self.assertEqual((samples[0].raw_x, samples[0].raw_y, samples[0].raw_z), (10, -20, 4096))
        self.assertAlmostEqual(samples[0].z, 9.80665, places=4)
        self.assertEqual((samples[1].raw_x, samples[1].raw_y, samples[1].raw_z), (15, -20, 4096))

    def test_syn_dropped_resets_until_full_frame(self) -> None:
        assembler = EvdevVectorAssembler(scale=1.0, unit="m/s^2")
        events = unpack_input_events(
            b"".join(
                [
                    pack_input_event(1.0, EV_ABS, ABS_X, 1),
                    pack_input_event(1.0, EV_ABS, ABS_Y, 2),
                    pack_input_event(1.0, EV_ABS, ABS_Z, 3),
                    pack_input_event(1.0, EV_SYN, SYN_REPORT, 0),
                    pack_input_event(1.1, EV_SYN, SYN_DROPPED, 0),
                    pack_input_event(1.2, EV_ABS, ABS_X, 9),
                    pack_input_event(1.2, EV_SYN, SYN_REPORT, 0),  # incomplete after drop
                    pack_input_event(1.3, EV_ABS, ABS_Y, 8),
                    pack_input_event(1.3, EV_ABS, ABS_Z, 7),
                    pack_input_event(1.3, EV_SYN, SYN_REPORT, 0),  # complete again
                ]
            )
        )
        samples = [s for s in (assembler.feed(ev) for ev in events) if s is not None]
        self.assertEqual(len(samples), 2)
        self.assertEqual((samples[1].raw_x, samples[1].raw_y, samples[1].raw_z), (9, 8, 7))

    def test_pressure_scalar_assembly(self) -> None:
        assembler = EvdevScalarAssembler(scale=0.01, unit="hPa")
        events = unpack_input_events(
            pack_input_event(5.0, EV_ABS, ABS_PRESSURE, 101325)
            + pack_input_event(5.0, EV_SYN, SYN_REPORT, 0)
        )
        samples = [s for s in (assembler.feed(ev) for ev in events) if s is not None]
        self.assertEqual(len(samples), 1)
        self.assertAlmostEqual(samples[0].value, 1013.25, places=3)


class TestFusionMath(unittest.TestCase):
    def test_zero_mock_defaults_are_none(self) -> None:
        flt = Complementary9DOFFilter()
        snap = flt.snapshot()
        self.assertIsNone(snap.pitch_deg)
        self.assertIsNone(snap.roll_deg)
        self.assertIsNone(snap.heading_deg)
        self.assertIsNone(snap.gravity_mps2)
        self.assertIsNone(snap.pressure_hpa)
        self.assertIsNone(snap.altitude_m)

    def test_accel_roll_pitch_recovery(self) -> None:
        roll_true = math.radians(25.0)
        pitch_true = math.radians(-18.0)
        ax, ay, az = _rotate_body_vector(0.0, 0.0, 9.81, roll_true, pitch_true)
        rp = accel_to_roll_pitch_rad(ax, ay, az)
        self.assertIsNotNone(rp)
        self.assertAlmostEqual(math.degrees(rp[0]), 25.0, places=3)
        self.assertAlmostEqual(math.degrees(rp[1]), -18.0, places=3)

    def test_tilt_compensated_heading_all_cardinals_while_tilted(self) -> None:
        # Earth field in world frame (horizontal=25 uT, vertical=-40 uT dip)
        b_h = 25.0
        b_u = -40.0
        roll_rad = math.radians(25.0)
        pitch_rad = math.radians(-20.0)

        for true_heading_deg in (0.0, 45.0, 90.0, 135.0, 180.0, 225.0, 270.0, 315.0):
            psi = math.radians(true_heading_deg)
            m_world = (b_h * math.cos(psi), b_h * math.sin(psi), b_u)
            mx, my, mz = _rotate_body_vector(*m_world, roll_rad, pitch_rad)
            computed = tilt_compensated_heading_rad(mx, my, mz, roll_rad, pitch_rad)
            self.assertIsNotNone(computed)
            computed_deg = math.degrees(computed) % 360.0
            err = abs((computed_deg - true_heading_deg + 180.0) % 360.0 - 180.0)
            self.assertLess(err, 0.01, msg=f"heading {true_heading_deg}: got {computed_deg}")

    def test_360_rotation_with_gyro_wrap_smoothness(self) -> None:
        flt = Complementary9DOFFilter(alpha=0.95, mag_alpha=0.90)
        flt.update_accel(0.0, 0.0, 9.81)
        # Rotate clockwise at 30 deg/s for 12 seconds (360 deg total)
        rate_deg_s = 30.0
        gz = -math.radians(rate_deg_s)
        dt = 0.1
        headings = []
        for step in range(121):
            t = step * dt
            true_hdg = (step * dt * rate_deg_s) % 360.0
            psi = math.radians(true_hdg)
            flt.update_gyro(0.0, 0.0, gz, t)
            flt.update_accel(0.0, 0.0, 9.81)
            flt.update_mag(25.0 * math.cos(psi), 25.0 * math.sin(psi), -40.0)
            headings.append(flt.snapshot().heading_deg)
        # Check final heading wraps cleanly back near 0/360
        err_end = abs((headings[-1] - 0.0 + 180.0) % 360.0 - 180.0)
        self.assertLess(err_end, 2.0)

    def test_tilted_360_yaw_sweep_zyx_kinematics(self) -> None:
        # 20 Hz 360-degree clockwise world yaw sweep while tilted in roll/pitch.
        rate_deg_s = 30.0
        omega_z_world = -math.radians(rate_deg_s)  # clockwise about world +Z
        dt = 0.05  # 20 Hz
        steps = int(round(360.0 / (rate_deg_s * dt)))
        b_h = 25.0
        b_u = -40.0

        for roll_deg, pitch_deg in (
            (30.0, 0.0),
            (0.0, 30.0),
            (25.0, -20.0),
            (-35.0, 30.0),
        ):
            roll_rad = math.radians(roll_deg)
            pitch_rad = math.radians(pitch_deg)
            ax, ay, az = _rotate_body_vector(0.0, 0.0, 9.81, roll_rad, pitch_rad)
            gx, gy, gz = _rotate_body_vector(
                0.0, 0.0, omega_z_world, roll_rad, pitch_rad
            )

            flt = Complementary9DOFFilter(alpha=0.96, mag_alpha=0.92)
            flt.update_accel(ax, ay, az)
            mx0, my0, mz0 = _rotate_body_vector(b_h, 0.0, b_u, roll_rad, pitch_rad)
            flt.update_mag(mx0, my0, mz0)

            max_roll_err = 0.0
            max_pitch_err = 0.0
            max_hdg_err = 0.0
            for step in range(steps + 1):
                t = step * dt
                true_hdg = (step * dt * rate_deg_s) % 360.0
                psi = math.radians(true_hdg)
                m_world = (b_h * math.cos(psi), b_h * math.sin(psi), b_u)
                mx, my, mz = _rotate_body_vector(*m_world, roll_rad, pitch_rad)

                flt.update_gyro(gx, gy, gz, t)
                flt.update_accel(ax, ay, az)
                flt.update_mag(mx, my, mz)
                snap = flt.snapshot()

                self.assertIsNotNone(snap.roll_deg)
                self.assertIsNotNone(snap.pitch_deg)
                self.assertIsNotNone(snap.heading_deg)
                max_roll_err = max(
                    max_roll_err,
                    abs((snap.roll_deg - roll_deg + 180.0) % 360.0 - 180.0),
                )
                max_pitch_err = max(max_pitch_err, abs(snap.pitch_deg - pitch_deg))
                max_hdg_err = max(
                    max_hdg_err,
                    abs((snap.heading_deg - true_hdg + 180.0) % 360.0 - 180.0),
                )

            msg = f"tilt=({roll_deg}, {pitch_deg})"
            self.assertLess(max_roll_err, 1.0, msg=msg)
            self.assertLess(max_pitch_err, 1.0, msg=msg)
            self.assertLess(max_hdg_err, 1.0, msg=msg)

    def test_roll_wraps_within_documented_bounds_gyro_and_accel(self) -> None:
        # 1. Continuous roll integration at +1.0 and -1.0 rad/s for 10 s (~572.958 deg)
        for rate in (1.0, -1.0):
            flt = Complementary9DOFFilter(alpha=1.0)
            flt.update_accel(0.0, 0.0, 9.81)
            dt = 0.05
            for step in range(201):
                flt.update_gyro(rate, 0.0, 0.0, step * dt)
                snap = flt.snapshot()
                self.assertIsNotNone(snap.roll_deg)
                self.assertGreaterEqual(snap.roll_deg, -180.0)
                self.assertLessEqual(snap.roll_deg, 180.0)
            expected_deg = math.degrees(
                ((rate * 10.0 + math.pi) % (2.0 * math.pi)) - math.pi
            )
            err = abs((flt.snapshot().roll_deg - expected_deg + 180.0) % 360.0 - 180.0)
            self.assertLess(err, 0.1)

        # 2. Accelerometer fusion crossing the +/- 180 deg seam wraps into [-180, 180]
        flt_acc = Complementary9DOFFilter(alpha=0.5)
        ax_init, ay_init, az_init = _rotate_body_vector(
            0.0, 0.0, 9.81, math.radians(179.0), 0.0
        )
        flt_acc.update_accel(ax_init, ay_init, az_init)
        ax_cross, ay_cross, az_cross = _rotate_body_vector(
            0.0, 0.0, 9.81, math.radians(-175.0), 0.0
        )
        for _ in range(10):
            flt_acc.update_accel(ax_cross, ay_cross, az_cross)
            snap = flt_acc.snapshot()
            self.assertIsNotNone(snap.roll_deg)
            self.assertGreaterEqual(snap.roll_deg, -180.0)
            self.assertLessEqual(snap.roll_deg, 180.0)
        self.assertAlmostEqual(flt_acc.snapshot().roll_deg, -175.0, delta=0.5)

    def test_near_vertical_pitch_gimbal_lock_guard(self) -> None:
        for pitch_deg in (89.9, -89.9):
            flt = Complementary9DOFFilter(alpha=1.0, mag_alpha=1.0)
            ax, ay, az = _rotate_body_vector(
                0.0, 0.0, 9.81, math.radians(15.0), math.radians(pitch_deg)
            )
            flt.update_accel(ax, ay, az)
            flt.update_mag(25.0, 0.0, -40.0)

            flt.update_gyro(0.1, 0.2, 0.3, 0.0)
            flt.update_gyro(0.1, 0.2, 0.3, 0.05)
            snap = flt.snapshot()

            self.assertIsNotNone(snap.roll_deg)
            self.assertIsNotNone(snap.pitch_deg)
            self.assertIsNotNone(snap.heading_deg)
            self.assertTrue(math.isfinite(snap.roll_deg))
            self.assertTrue(math.isfinite(snap.pitch_deg))
            self.assertTrue(math.isfinite(snap.heading_deg))
            self.assertGreaterEqual(snap.roll_deg, -180.0)
            self.assertLessEqual(snap.roll_deg, 180.0)
            self.assertGreaterEqual(snap.pitch_deg, -90.0)
            self.assertLessEqual(snap.pitch_deg, 90.0)
            self.assertGreaterEqual(snap.heading_deg, 0.0)
            self.assertLess(snap.heading_deg, 360.0)

    def test_heading_gyro_before_accel_init_falls_back_to_zero_tilt(self) -> None:
        flt = Complementary9DOFFilter(alpha=0.96, mag_alpha=0.92)
        flt.update_mag(25.0, 0.0, -40.0)  # Heading 0 deg, no accel yet
        flt.update_gyro(0.2, -0.3, -math.radians(30.0), 0.0)
        flt.update_gyro(0.2, -0.3, -math.radians(30.0), 0.5)
        snap = flt.snapshot()
        self.assertIsNone(snap.roll_deg)
        self.assertIsNone(snap.pitch_deg)
        self.assertIsNotNone(snap.heading_deg)
        self.assertAlmostEqual(snap.heading_deg, 15.0, delta=0.05)

    def test_pressure_altitude_delta(self) -> None:
        alt_sea = pressure_to_altitude_m(1013.25)
        alt_up = pressure_to_altitude_m(1012.05)  # ~10 m higher
        self.assertAlmostEqual(alt_sea, 0.0, places=2)
        self.assertGreater(alt_up - alt_sea, 9.0)
        self.assertLess(alt_up - alt_sea, 11.0)

    def test_math_helpers_reject_non_finite_inputs(self) -> None:
        bad_vals = (float("nan"), float("inf"), float("-inf"))
        for bad in bad_vals:
            self.assertIsNone(accel_to_roll_pitch_rad(bad, 0.0, 9.81))
            self.assertIsNone(accel_to_roll_pitch_rad(0.0, bad, 9.81))
            self.assertIsNone(accel_to_roll_pitch_rad(0.0, 0.0, bad))

            self.assertIsNone(tilt_compensated_heading_rad(bad, 0.0, -40.0, 0.0, 0.0))
            self.assertIsNone(tilt_compensated_heading_rad(25.0, bad, -40.0, 0.0, 0.0))
            self.assertIsNone(tilt_compensated_heading_rad(25.0, 0.0, bad, 0.0, 0.0))
            self.assertIsNone(tilt_compensated_heading_rad(25.0, 0.0, -40.0, bad, 0.0))
            self.assertIsNone(tilt_compensated_heading_rad(25.0, 0.0, -40.0, 0.0, bad))

            self.assertIsNone(pressure_to_altitude_m(bad))
            self.assertIsNone(pressure_to_altitude_m(1013.25, sea_level_hpa=bad))

        # Overflowing vector norms and pressure ratios also return None
        self.assertIsNone(accel_to_roll_pitch_rad(1e200, 0.0, 9.81))
        self.assertIsNone(tilt_compensated_heading_rad(1e200, 0.0, -40.0, 0.0, 0.0))
        self.assertIsNone(pressure_to_altitude_m(1e308, sea_level_hpa=1e-308))

    def test_filter_first_sample_non_finite_preserves_none_defaults(self) -> None:
        bad_vals = (float("nan"), float("inf"), float("-inf"))
        for bad in bad_vals:
            flt = Complementary9DOFFilter()
            flt.update_accel(bad, 0.0, 9.81)
            flt.update_accel(0.0, bad, 9.81)
            flt.update_accel(0.0, 0.0, bad)
            flt.update_gyro(bad, 0.0, 0.0, 1.0)
            flt.update_gyro(0.0, bad, 0.0, 1.0)
            flt.update_gyro(0.0, 0.0, bad, 1.0)
            flt.update_gyro(0.0, 0.0, 0.0, bad)
            flt.update_mag(bad, 0.0, -40.0)
            flt.update_mag(25.0, bad, -40.0)
            flt.update_mag(25.0, 0.0, bad)
            flt.update_pressure(bad)

            snap = flt.snapshot()
            self.assertIsNone(snap.roll_deg)
            self.assertIsNone(snap.pitch_deg)
            self.assertIsNone(snap.heading_deg)
            self.assertIsNone(snap.gravity_mps2)
            self.assertIsNone(snap.pressure_hpa)
            self.assertIsNone(snap.altitude_m)
            self.assertIsNone(snap.altitude_delta_m)
            self.assertIsNone(flt._last_gyro_ts)
            self.assertIsNone(flt._baseline_altitude_m)

    def test_filter_survives_non_finite_injections_and_recovers(self) -> None:
        bad_vals = (float("nan"), float("inf"), float("-inf"))
        flt = Complementary9DOFFilter(alpha=0.96, mag_alpha=0.92)
        ax0, ay0, az0 = _rotate_body_vector(
            0.0, 0.0, 9.81, math.radians(15.0), math.radians(-10.0)
        )
        mx0, my0, mz0 = _rotate_body_vector(
            25.0, 0.0, -40.0, math.radians(15.0), math.radians(-10.0)
        )
        flt.update_accel(ax0, ay0, az0)
        flt.update_mag(mx0, my0, mz0)
        flt.update_gyro(0.0, 0.0, 0.0, 10.0)
        flt.update_pressure(1013.25)

        baseline = flt.snapshot()
        self.assertIsNotNone(baseline.roll_deg)
        self.assertIsNotNone(baseline.pitch_deg)
        self.assertIsNotNone(baseline.heading_deg)
        self.assertIsNotNone(baseline.gravity_mps2)
        self.assertIsNotNone(baseline.pressure_hpa)
        self.assertAlmostEqual(baseline.altitude_delta_m, 0.0, places=3)

        for bad in bad_vals:
            flt.update_accel(bad, ay0, az0)
            flt.update_accel(ax0, bad, az0)
            flt.update_accel(ax0, ay0, bad)
            flt.update_gyro(bad, 0.0, 0.0, 10.05)
            flt.update_gyro(0.0, bad, 0.0, 10.05)
            flt.update_gyro(0.0, 0.0, bad, 10.05)
            flt.update_gyro(0.0, 0.0, 0.0, bad)
            flt.update_mag(bad, my0, mz0)
            flt.update_mag(mx0, bad, mz0)
            flt.update_mag(mx0, my0, bad)
            flt.update_pressure(bad)

            after = flt.snapshot()
            self.assertEqual(after, baseline, msg=f"state corrupted by {bad!r}")
            self.assertEqual(flt._last_gyro_ts, 10.0)

        # Overflowing finite gyro rates must not poison state
        flt.update_gyro(0.0, 1.7e308, 1.7e308, 10.05)
        after_overflow = flt.snapshot()
        self.assertTrue(math.isfinite(after_overflow.roll_deg))
        self.assertTrue(math.isfinite(after_overflow.pitch_deg))
        self.assertTrue(math.isfinite(after_overflow.heading_deg))
        self.assertEqual(after_overflow, baseline)

        # Subsequent valid samples fuse normally (including barometer delta and gyro dt)
        flt.update_pressure(1012.05)
        for step in range(1, 1001):
            t = 10.05 + step * 0.02
            flt.update_gyro(0.0, 0.0, 0.0, t)
            flt.update_accel(0.0, 0.0, 9.81)
            flt.update_mag(0.0, 25.0, -40.0)  # East -> 90 deg

        recovered = flt.snapshot()
        for field_name in (
            "roll_deg",
            "pitch_deg",
            "heading_deg",
            "gravity_mps2",
            "pressure_hpa",
            "altitude_m",
            "altitude_delta_m",
        ):
            val = getattr(recovered, field_name)
            self.assertIsNotNone(val, msg=field_name)
            self.assertTrue(math.isfinite(val), msg=f"{field_name}={val!r}")
        self.assertAlmostEqual(recovered.roll_deg, 0.0, delta=0.5)
        self.assertAlmostEqual(recovered.pitch_deg, 0.0, delta=0.5)
        self.assertAlmostEqual(recovered.heading_deg, 90.0, delta=0.5)
        self.assertGreater(recovered.altitude_delta_m, 9.0)
        self.assertLess(recovered.altitude_delta_m, 11.0)

    def test_gyro_non_finite_timestamp_preserves_last_ts_for_next_dt(self) -> None:
        flt = Complementary9DOFFilter(alpha=1.0, mag_alpha=1.0)
        flt.update_accel(0.0, 0.0, 9.81)
        flt.update_mag(25.0, 0.0, -40.0)
        flt.update_gyro(0.0, 0.0, 0.0, 5.0)

        for bad_ts in (float("nan"), float("inf"), float("-inf")):
            flt.update_gyro(0.0, 0.0, -math.radians(30.0), bad_ts)
            self.assertEqual(flt._last_gyro_ts, 5.0)
            self.assertAlmostEqual(flt.snapshot().heading_deg, 0.0, places=3)

        # Next valid sample at t=5.5 computes dt=0.5s -> 15 deg clockwise heading
        flt.update_gyro(0.0, 0.0, -math.radians(30.0), 5.5)
        self.assertEqual(flt._last_gyro_ts, 5.5)
        self.assertAlmostEqual(flt.snapshot().heading_deg, 15.0, delta=0.05)


class TestIOAndDaemonLifecycle(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_lab_daemon_")
        self.sys_root = os.path.join(self.tmpdir, "sys")
        self.proc_root = os.path.join(self.tmpdir, "proc")
        self.dev_root = os.path.join(self.tmpdir, "dev")
        self.lab_dir = os.path.join(self.tmpdir, "lab")
        os.makedirs(os.path.join(self.sys_root, "class", "sensors"), exist_ok=True)
        os.makedirs(os.path.join(self.dev_root, "input"), exist_ok=True)
        os.makedirs(self.lab_dir, exist_ok=True)
        _write_file(
            os.path.join(self.proc_root, "mounts"),
            f"sysfs {self.sys_root} sysfs rw 0 0\n",
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_flock_single_instance_and_atomic_json(self) -> None:
        lock_path = os.path.join(self.lab_dir, "test.lock")
        lock1 = SingleInstanceLock(lock_path)
        lock2 = SingleInstanceLock(lock_path)
        lock1.acquire()
        self.assertTrue(is_lock_held(lock_path))
        with self.assertRaises(LockBusyError):
            lock2.acquire()
        lock1.release()
        self.assertFalse(is_lock_held(lock_path))
        lock2.acquire()
        lock2.release()

        state_path = os.path.join(self.lab_dir, "state.json")
        atomic_write_json(state_path, {"status": "OK", "val": 42})
        with open(state_path, "r", encoding="utf-8") as handle:
            self.assertEqual(json.load(handle), {"status": "OK", "val": 42})
        leftover_tmps = [
            f for f in os.listdir(self.lab_dir) if f.startswith(".tmp_sensor_state_")
        ]
        self.assertEqual(leftover_tmps, [])

    def test_lock_io_error_and_unsafe_symlink_handling(self) -> None:
        bad_lock = "/dev/null/cannot_create/test.lock"
        lock = SingleInstanceLock(bad_lock)
        with self.assertRaises(NotADirectoryError) as ctx:
            lock.acquire()
        self.assertEqual(ctx.exception.errno, errno.ENOTDIR)
        self.assertEqual(ctx.exception.filename, bad_lock)
        self.assertFalse(lock.locked)

        # None or non-integer errno suffixes raise OSError cleanly without ValueError.
        for raw_reason in (
            f"{STANDBY_LOCK_IO_ERROR_PREFIX}None",
            f"{STANDBY_LOCK_IO_ERROR_PREFIX}bad",
        ):
            synthetic_res = LockResult(
                acquired=False,
                status="STANDBY",
                reason=raw_reason,
                lock_path=bad_lock,
                owner_pid=None,
            )
            with mock.patch.object(lock, "try_acquire", return_value=synthetic_res):
                with self.assertRaises(OSError) as err_ctx:
                    lock.acquire()
            self.assertIn(raw_reason, str(err_ctx.exception))
            self.assertIn(bad_lock, str(err_ctx.exception))

        # Symlink lockfile still raises LockBusyError with accurate unsafe-symlink message.
        target = os.path.join(self.lab_dir, "victim.txt")
        _write_file(target, "SAFE\n")
        sym_lock = os.path.join(self.lab_dir, "sym.lock")
        os.symlink(target, sym_lock)
        with self.assertRaises(LockBusyError) as sym_ctx:
            SingleInstanceLock(sym_lock).acquire()
        self.assertEqual(sym_ctx.exception.reason, STANDBY_LOCK_UNSAFE_SYMLINK)
        self.assertIn("Unsafe symlink lockfile rejected", str(sym_ctx.exception))

        # LabFusionDaemon.run logs an I/O error (not lock contention) and exits cleanly.
        daemon = LabFusionDaemon(
            sys_root=self.sys_root,
            proc_root=self.proc_root,
            dev_root=self.dev_root,
            state_file=os.path.join(self.lab_dir, "state.json"),
            jsonl_file=os.path.join(self.lab_dir, "fusion.jsonl"),
            lock_file=bad_lock,
        )
        stderr_buf = io.StringIO()
        with contextlib.redirect_stderr(stderr_buf):
            rc = daemon.run(duration_s=0.1, install_signals=False)
        stderr_text = stderr_buf.getvalue()
        self.assertEqual(rc, 1)
        self.assertIn("Lock I/O error", stderr_text)
        self.assertIn("NotADirectoryError", stderr_text)
        self.assertNotIn("Lock already held", stderr_text)

    def test_daemon_end_to_end_and_clean_disable_on_exit(self) -> None:
        # Prepare evdev binary fixtures for accel + mag, plus IIO barometer
        accel_ev = os.path.join(self.dev_root, "input", "event1")
        mag_ev = os.path.join(self.dev_root, "input", "event2")
        _write_bytes(
            accel_ev,
            pack_input_event(100.0, EV_ABS, ABS_X, 0)
            + pack_input_event(100.0, EV_ABS, ABS_Y, 0)
            + pack_input_event(100.0, EV_ABS, ABS_Z, 9810)
            + pack_input_event(100.0, EV_SYN, SYN_REPORT, 0),
        )
        _write_bytes(
            mag_ev,
            pack_input_event(100.0, EV_ABS, ABS_X, 0)
            + pack_input_event(100.0, EV_ABS, ABS_Y, 250)  # East -> 90 deg
            + pack_input_event(100.0, EV_ABS, ABS_Z, -400)
            + pack_input_event(100.0, EV_SYN, SYN_REPORT, 0),
        )
        _write_file(
            os.path.join(self.proc_root, "bus", "input", "devices"),
            'N: Name="bmi160-accel"\nH: Handlers=event1\n\n'
            'N: Name="ak09911-compass"\nH: Handlers=event2\n\n',
        )
        accel_enable = os.path.join(
            self.sys_root, "class", "sensors", "bmi160-accel", "enable"
        )
        mag_enable = os.path.join(
            self.sys_root, "class", "sensors", "ak09911-compass", "enable"
        )
        _write_file(accel_enable, "0\n")
        _write_file(
            os.path.join(self.sys_root, "class", "sensors", "bmi160-accel", "scale"),
            "0.001\n",
        )
        _write_file(mag_enable, "0\n")
        _write_file(
            os.path.join(self.sys_root, "class", "sensors", "ak09911-compass", "scale"),
            "0.1\n",
        )
        # IIO barometer
        baro_dir = os.path.join(self.sys_root, "bus", "iio", "devices", "iio:device0")
        _write_file(os.path.join(baro_dir, "name"), "bmp280\n")
        _write_file(os.path.join(baro_dir, "in_pressure_input"), "101.250\n")

        state_file = os.path.join(self.lab_dir, "sensor_state.json")
        jsonl_file = os.path.join(self.lab_dir, "sensor_fusion.jsonl")
        lock_file = os.path.join(self.lab_dir, "sensor_probe.lock")

        daemon = LabFusionDaemon(
            sys_root=self.sys_root,
            proc_root=self.proc_root,
            dev_root=self.dev_root,
            state_file=state_file,
            jsonl_file=jsonl_file,
            lock_file=lock_file,
            poll_interval_s=0.01,
            emit_interval_s=0.03,
        )
        rc = daemon.run(duration_s=0.12, install_signals=False)
        self.assertEqual(rc, 0)

        # Lock must be released and enable nodes must be disabled ('0')
        self.assertFalse(is_lock_held(lock_file))
        with open(accel_enable, "r", encoding="ascii") as h:
            self.assertEqual(h.read().strip(), "0")
        with open(mag_enable, "r", encoding="ascii") as h:
            self.assertEqual(h.read().strip(), "0")

        with open(state_file, "r", encoding="utf-8") as h:
            state = json.load(h)
        self.assertEqual(state["daemon_status"], STATUS_STOPPED)
        self.assertAlmostEqual(state["orientation"]["gravity_mps2"], 9.81, places=2)
        self.assertAlmostEqual(state["orientation"]["heading_deg"], 90.0, places=1)
        self.assertAlmostEqual(state["barometer"]["pressure_hpa"], 1012.5, places=2)
        self.assertEqual(state["sensors"]["gyro"]["status"], STATUS_STANDBY_NO_HARDWARE)

    def test_self_healing_closes_fd_and_rescans_on_read_error(self) -> None:
        accel_ev = os.path.join(self.dev_root, "input", "event1")
        _write_bytes(accel_ev, b"")
        _write_file(
            os.path.join(self.proc_root, "bus", "input", "devices"),
            'N: Name="bmi160-accel"\nH: Handlers=event1\n\n',
        )
        daemon = LabFusionDaemon(
            sys_root=self.sys_root,
            proc_root=self.proc_root,
            dev_root=self.dev_root,
            state_file=os.path.join(self.lab_dir, "s.json"),
            jsonl_file=os.path.join(self.lab_dir, "f.jsonl"),
            lock_file=os.path.join(self.lab_dir, "l.lock"),
        )
        daemon.rescan()
        handle = daemon.handles["accel"]
        self.assertIsNotNone(handle.fd)
        old_fd = handle.fd

        with mock.patch(
            "deck.lab.sensor_probe.fusion_daemon.read_nonblocking_events",
            side_effect=OSError(errno.EIO, "transient I/O error"),
        ):
            daemon.poll_once()

        # Broken fd closed immediately, marked STANDBY_READ_ERROR, rescan flagged
        self.assertIsNone(handle.fd)
        self.assertEqual(handle.status, STATUS_STANDBY_READ_ERROR)
        self.assertTrue(daemon._need_rescan)
        self.assertEqual(daemon._error_count, 1)
        # Verify old_fd is genuinely closed (os.fstat raises EBADF)
        with self.assertRaises(OSError):
            os.fstat(old_fd)

        # Rescan recovers without crashing
        daemon.rescan()
        self.assertIsNotNone(daemon.handles["accel"].fd)
        daemon._close_all_handles()

    def test_subprocess_sigterm_disables_sensors_and_releases_lock(self) -> None:
        accel_ev = os.path.join(self.dev_root, "input", "event1")
        _write_bytes(accel_ev, b"")
        _write_file(
            os.path.join(self.proc_root, "bus", "input", "devices"),
            'N: Name="bmi160-accel"\nH: Handlers=event1\n\n',
        )
        accel_enable = os.path.join(
            self.sys_root, "class", "sensors", "bmi160-accel", "enable"
        )
        _write_file(accel_enable, "0\n")

        state_file = os.path.join(self.lab_dir, "sig_state.json")
        jsonl_file = os.path.join(self.lab_dir, "sig_fusion.jsonl")
        lock_file = os.path.join(self.lab_dir, "sig.lock")

        proc = subprocess.Popen(
            [
                sys.executable,
                os.path.join(REPO_ROOT, "deck", "lab", "sensor_probe", "fusion_daemon.py"),
                "--sys-root",
                self.sys_root,
                "--proc-root",
                self.proc_root,
                "--dev-root",
                self.dev_root,
                "--state-file",
                state_file,
                "--jsonl-file",
                jsonl_file,
                "--lock-file",
                lock_file,
                "--poll-interval",
                "0.02",
                "--emit-interval",
                "0.05",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            deadline = time.monotonic() + 5.0
            enabled = False
            while time.monotonic() < deadline:
                with open(accel_enable, "r", encoding="ascii") as handle:
                    if handle.read().strip() == "1":
                        enabled = True
                        break
                time.sleep(0.02)
            self.assertTrue(enabled, "Daemon did not enable sysfs sensor node")
            self.assertTrue(is_lock_held(lock_file), "Daemon did not hold flock")

            proc.send_signal(signal.SIGTERM)
            rc = proc.wait(timeout=5.0)
            self.assertEqual(rc, 0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5.0)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()

        with open(accel_enable, "r", encoding="ascii") as handle:
            self.assertEqual(handle.read().strip(), "0")
        self.assertFalse(is_lock_held(lock_file))
        with open(state_file, "r", encoding="utf-8") as handle:
            state = json.load(handle)
        self.assertEqual(state["daemon_status"], STATUS_STOPPED)
        self.assertEqual(len(state["disabled_on_exit"]), 1)
        self.assertTrue(state["disabled_on_exit"][0]["disabled"])


class TestVerificationScript(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_lab_verify_")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _build_valid_ticks(self, with_baro: bool) -> list[dict]:
        ticks = []
        base_ts = 1700000000.0
        # 36 seconds, 1 Hz, sweeping 0..360 deg smoothly (10 deg/s)
        for i in range(37):
            rec = {
                "ts": base_ts + i,
                "type": "fusion_tick",
                "gravity_mps2": 9.81 + 0.02 * math.sin(i),
                "heading_deg": (i * 10.0) % 360.0,
                "pitch_deg": 0.5,
                "roll_deg": -0.3,
                "pressure_hpa": (1013.25 - 0.01 * i) if with_baro else None,
                "status": {
                    "accel": STATUS_LIVE,
                    "gyro": STATUS_LIVE,
                    "mag": STATUS_LIVE,
                    "baro": STATUS_LIVE if with_baro else STATUS_STANDBY_NO_HARDWARE,
                },
            }
            ticks.append(rec)
        return ticks

    def test_verify_run_passes_with_live_baro_and_standby_baro(self) -> None:
        for with_baro in (True, False):
            jsonl_path = os.path.join(self.tmpdir, f"fusion_{with_baro}.jsonl")
            state_path = os.path.join(self.tmpdir, f"state_{with_baro}.json")
            enable_path = os.path.join(self.tmpdir, f"enable_{with_baro}")
            _write_file(enable_path, "0\n")

            with open(jsonl_path, "w", encoding="utf-8") as handle:
                for rec in self._build_valid_ticks(with_baro=with_baro):
                    handle.write(json.dumps(rec) + "\n")
            atomic_write_json(
                state_path,
                {
                    "daemon_status": STATUS_STOPPED,
                    "barometer": {
                        "status": STATUS_LIVE
                        if with_baro
                        else STATUS_STANDBY_NO_HARDWARE
                    },
                    "disabled_on_exit": [
                        {"enable_path": enable_path, "disabled": True}
                    ],
                },
            )

            report = verify_run(
                jsonl_file=jsonl_path,
                state_file=state_path,
                lock_file=os.path.join(self.tmpdir, "nonexistent.lock"),
            )
            self.assertTrue(report["passed"], msg=json.dumps(report, indent=2))

    def test_verify_fails_on_bad_gravity_or_zero_mock_violation(self) -> None:
        bad_grav_ticks = [
            {"ts": 100.0 + i, "type": "fusion_tick", "gravity_mps2": 4.2}
            for i in range(40)
        ]
        self.assertFalse(verify_gravity(bad_grav_ticks)["passed"])

        # Zero-mock violation: barometer status says STANDBY_NO_HARDWARE but emitted pressure
        fake_baro_ticks = [
            {
                "ts": 100.0 + i,
                "type": "fusion_tick",
                "pressure_hpa": 1013.25 + 0.1 * i,
                "status": {"baro": STATUS_STANDBY_NO_HARDWARE},
            }
            for i in range(5)
        ]
        baro_res = verify_barometer(fake_baro_ticks)
        self.assertFalse(baro_res["passed"])
        self.assertIn("zero_mock_violation", baro_res["reason"])

        # Incomplete heading sweep fails
        partial_hdg = [
            {"ts": 100.0 + i, "type": "fusion_tick", "heading_deg": float(i * 5)}
            for i in range(20)
        ]
        self.assertFalse(verify_heading_sweep(partial_hdg)["passed"])

    def test_verify_gravity_rejects_blackouts_standby_outages_and_reboot_gaps(self) -> None:
        # 1. Two-sample 35-second blackout fails closed
        blackout_ticks = [
            {"ts": 1000.0, "type": "fusion_tick", "gravity_mps2": 9.81},
            {"ts": 1035.0, "type": "fusion_tick", "gravity_mps2": 9.81},
        ]
        res_blackout = verify_gravity(blackout_ticks)
        self.assertFalse(res_blackout["passed"])
        self.assertEqual(res_blackout["reason"], "insufficient_consecutive_gravity_window")
        self.assertEqual(res_blackout["sample_count"], 2)
        self.assertEqual(res_blackout["max_consecutive_s"], 0.0)
        self.assertEqual(res_blackout["max_gap_s"], 2.0)
        self.assertEqual(res_blackout["observed_max_gap_s"], 35.0)
        self.assertEqual(res_blackout["gap_breaks"], 1)
        self.assertEqual(res_blackout["best_window_samples"], 1)
        self.assertEqual(res_blackout["required_min_samples"], 16)

        # 2. 34-second STANDBY_BRIDGE_STALE outage between valid readings fails closed
        standby_ticks = [{"ts": 2000.0, "type": "fusion_tick", "gravity_mps2": 9.81}]
        for i in range(1, 35):
            standby_ticks.append(
                {
                    "ts": 2000.0 + i,
                    "type": "fusion_tick",
                    "gravity_mps2": None,
                    "status": {"accel": STATUS_STANDBY_BRIDGE_STALE},
                }
            )
        standby_ticks.append({"ts": 2035.0, "type": "fusion_tick", "gravity_mps2": 9.81})
        res_standby = verify_gravity(standby_ticks)
        self.assertFalse(res_standby["passed"])
        self.assertEqual(res_standby["sample_count"], 2)
        self.assertEqual(res_standby["max_consecutive_s"], 0.0)
        self.assertEqual(res_standby["observed_max_gap_s"], 1.0)
        self.assertEqual(res_standby["gap_breaks"], 0)
        self.assertEqual(res_standby["best_window_samples"], 1)

        # 3. 3600-second reboot gap fails closed
        reboot_ticks = [
            {"ts": 3000.0, "type": "fusion_tick", "gravity_mps2": 9.81},
            {"ts": 6600.0, "type": "fusion_tick", "gravity_mps2": 9.81},
        ]
        res_reboot = verify_gravity(reboot_ticks)
        self.assertFalse(res_reboot["passed"])
        self.assertEqual(res_reboot["observed_max_gap_s"], 3600.0)
        self.assertEqual(res_reboot["gap_breaks"], 1)
        self.assertEqual(res_reboot["best_window_samples"], 1)

    def test_verify_gravity_passes_continuous_window_after_gap_and_existing_1hz_fixture(self) -> None:
        # Valid 34s continuous 1 Hz window after an earlier 100s gap passes
        ticks_after_gap = [
            {"ts": 100.0, "type": "fusion_tick", "gravity_mps2": 9.81},
        ] + [
            {"ts": 200.0 + i, "type": "fusion_tick", "gravity_mps2": 9.81}
            for i in range(35)
        ]
        res_after_gap = verify_gravity(ticks_after_gap)
        self.assertTrue(res_after_gap["passed"])
        self.assertEqual(res_after_gap["reason"], "ok")
        self.assertEqual(res_after_gap["gap_breaks"], 1)
        self.assertEqual(res_after_gap["observed_max_gap_s"], 100.0)
        self.assertEqual(res_after_gap["max_consecutive_s"], 34.0)
        self.assertEqual(res_after_gap["best_window_samples"], 35)
        self.assertEqual(res_after_gap["required_min_samples"], 16)

        # Existing 1 Hz continuous fixture passes with expected gap/sample metadata
        fixture_res = verify_gravity(self._build_valid_ticks(with_baro=True))
        self.assertTrue(fixture_res["passed"])
        self.assertEqual(fixture_res["max_gap_s"], 2.0)
        self.assertEqual(fixture_res["observed_max_gap_s"], 1.0)
        self.assertEqual(fixture_res["gap_breaks"], 0)
        self.assertEqual(fixture_res["max_consecutive_s"], 36.0)
        self.assertEqual(fixture_res["best_window_samples"], 37)
        self.assertEqual(fixture_res["required_min_samples"], 16)

    def test_verify_gravity_edge_cases_and_cli_forwarding(self) -> None:
        # Preserves no_gravity_samples when only standby/missing-gravity ticks exist
        no_grav = verify_gravity(
            [
                {"ts": 10.0, "type": "fusion_tick", "gravity_mps2": None},
                {"ts": None, "type": "fusion_tick", "gravity_mps2": 9.81},
                {"ts": "not-a-number", "type": "fusion_tick", "gravity_mps2": 9.81},
            ]
        )
        self.assertFalse(no_grav["passed"])
        self.assertEqual(no_grav["reason"], "no_gravity_samples")
        self.assertEqual(no_grav["sample_count"], 0)

        # Guards against non-positive max_gap_s and min_duration_s without ZeroDivisionError
        ticks = self._build_valid_ticks(with_baro=False)
        res_zero_gap = verify_gravity(ticks, min_duration_s=30.0, max_gap_s=0.0)
        self.assertFalse(res_zero_gap["passed"])
        res_zero_dur = verify_gravity(ticks[:1], min_duration_s=0.0, max_gap_s=0.0)
        self.assertTrue(res_zero_dur["passed"])
        self.assertEqual(res_zero_dur["required_min_samples"], 1)

        # CLI flags --max-gravity-gap and --min-gravity-samples forward through verify_run
        jsonl_path = os.path.join(self.tmpdir, "fusion_cli_grav.jsonl")
        with open(jsonl_path, "w", encoding="utf-8") as handle:
            for rec in ticks:
                handle.write(json.dumps(rec) + "\n")

        args = build_verify_arg_parser().parse_args(
            [
                "--jsonl-file",
                jsonl_path,
                "--skip-shutdown-check",
                "--max-gravity-gap",
                "0.5",
                "--min-gravity-samples",
                "50",
            ]
        )
        self.assertEqual(args.max_gravity_gap, 0.5)
        self.assertEqual(args.min_gravity_samples, 50)

        report_strict = verify_run(
            jsonl_file=jsonl_path,
            state_file=None,
            lock_file=None,
            check_shutdown=False,
            max_gravity_gap_s=2.0,
            min_gravity_samples=50,
        )
        self.assertFalse(report_strict["passed"])
        self.assertFalse(report_strict["gravity"]["passed"])
        self.assertEqual(report_strict["gravity"]["required_min_samples"], 50)
        self.assertEqual(report_strict["gravity"]["best_window_samples"], 37)

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = verify_main(
                [
                    "--jsonl-file",
                    jsonl_path,
                    "--skip-shutdown-check",
                    "--max-gravity-gap",
                    "0.5",
                    "--json",
                ]
            )
        self.assertEqual(rc, 1)
        cli_report = json.loads(buf.getvalue())
        self.assertFalse(cli_report["gravity"]["passed"])
        self.assertEqual(cli_report["gravity"]["max_gap_s"], 0.5)
        self.assertEqual(cli_report["gravity"]["gap_breaks"], 36)

    def test_verify_shutdown_cleanup_clean_stopped_states_and_dedup(self) -> None:
        enable_path = os.path.join(self.tmpdir, "enable_clean")
        _write_file(enable_path, "0\n")
        absent_ok = os.path.join(self.tmpdir, "absent_ok")
        lock_path = os.path.join(self.tmpdir, "clean.lock")

        # Clean STOPPED state with overlapping disabled_on_exit and active_enable_nodes
        res = verify_shutdown_cleanup(
            state={
                "daemon_status": STATUS_STOPPED,
                "disabled_on_exit": [
                    {"enable_path": enable_path, "disabled": True},
                    {"enable_path": absent_ok, "disabled": True},
                ],
                "stats": {"active_enable_nodes": [enable_path]},
            },
            lock_file=lock_path,
        )
        self.assertTrue(res["passed"])
        self.assertEqual(res["reason"], "ok")
        self.assertTrue(res["lock_released"])
        self.assertTrue(res["state_present"])
        self.assertEqual(res["daemon_status"], STATUS_STOPPED)
        self.assertTrue(res["clean_exit_recorded"])
        self.assertTrue(res["enable_nodes_disabled"])
        self.assertEqual(len(res["enable_checks"]), 2)
        self.assertEqual(res["enable_checks"][0]["enable_path"], enable_path)
        self.assertEqual(res["enable_checks"][0]["current_value"], "0")
        self.assertTrue(res["enable_checks"][1]["disabled"])

        # Clean STOPPED state with empty disabled_on_exit (e.g. Android bridge / standby)
        res_empty = verify_shutdown_cleanup(
            state={
                "daemon_status": STATUS_STOPPED,
                "disabled_on_exit": [],
                "stats": {"active_enable_nodes": []},
            },
            lock_file=lock_path,
        )
        self.assertTrue(res_empty["passed"])
        self.assertEqual(res_empty["reason"], "ok")
        self.assertTrue(res_empty["clean_exit_recorded"])
        self.assertEqual(res_empty["enable_checks"], [])

    def test_verify_shutdown_cleanup_fails_closed_on_crash_missing_or_lock(self) -> None:
        enable_stuck = os.path.join(self.tmpdir, "enable_stuck")
        _write_file(enable_stuck, "1\n")
        enable_absent = os.path.join(self.tmpdir, "enable_absent")
        lock_path = os.path.join(self.tmpdir, "crash.lock")

        # 1. Crashed RUNNING state with active enable node still reading '1'
        res_running = verify_shutdown_cleanup(
            state={
                "daemon_status": "RUNNING",
                "stats": {"active_enable_nodes": [enable_stuck, enable_absent]},
            },
            lock_file=lock_path,
        )
        self.assertFalse(res_running["passed"])
        self.assertEqual(res_running["reason"], "daemon_not_stopped")
        self.assertTrue(res_running["state_present"])
        self.assertEqual(res_running["daemon_status"], "RUNNING")
        self.assertFalse(res_running["clean_exit_recorded"])
        self.assertFalse(res_running["enable_nodes_disabled"])
        self.assertEqual(len(res_running["enable_checks"]), 2)
        self.assertEqual(res_running["enable_checks"][0]["current_value"], "1")
        self.assertFalse(res_running["enable_checks"][0]["disabled"])
        self.assertIsNone(res_running["enable_checks"][1]["current_value"])
        self.assertFalse(res_running["enable_checks"][1]["disabled"])

        # 2. Missing state (None) fails closed
        res_missing = verify_shutdown_cleanup(state=None, lock_file=lock_path)
        self.assertFalse(res_missing["passed"])
        self.assertEqual(res_missing["reason"], "missing_state")
        self.assertFalse(res_missing["state_present"])
        self.assertIsNone(res_missing["daemon_status"])
        self.assertFalse(res_missing["clean_exit_recorded"])

        # 3. STOPPED state missing disabled_on_exit fails closed
        res_no_disabled = verify_shutdown_cleanup(
            state={"daemon_status": STATUS_STOPPED},
            lock_file=lock_path,
        )
        self.assertFalse(res_no_disabled["passed"])
        self.assertEqual(res_no_disabled["reason"], "missing_disabled_on_exit")
        self.assertTrue(res_no_disabled["state_present"])
        self.assertFalse(res_no_disabled["clean_exit_recorded"])

        # 4. STOPPED state with disabled_on_exit node still reading '1' fails closed
        res_still_active = verify_shutdown_cleanup(
            state={
                "daemon_status": STATUS_STOPPED,
                "disabled_on_exit": [{"enable_path": enable_stuck, "disabled": True}],
            },
            lock_file=lock_path,
        )
        self.assertFalse(res_still_active["passed"])
        self.assertEqual(res_still_active["reason"], "enable_nodes_still_active")
        self.assertTrue(res_still_active["clean_exit_recorded"])
        self.assertFalse(res_still_active["enable_nodes_disabled"])

        # 5. Held flock fails closed even on clean STOPPED state
        lock = SingleInstanceLock(lock_path)
        lock.acquire()
        try:
            res_locked = verify_shutdown_cleanup(
                state={
                    "daemon_status": STATUS_STOPPED,
                    "disabled_on_exit": [],
                },
                lock_file=lock_path,
            )
            self.assertFalse(res_locked["passed"])
            self.assertEqual(res_locked["reason"], "lock_still_held")
            self.assertFalse(res_locked["lock_released"])
        finally:
            lock.release()

    def test_verify_run_missing_state_fails_and_skip_shutdown_passes(self) -> None:
        jsonl_path = os.path.join(self.tmpdir, "fusion_missing_state.jsonl")
        missing_state_path = os.path.join(self.tmpdir, "does_not_exist.json")
        lock_path = os.path.join(self.tmpdir, "missing_state.lock")

        with open(jsonl_path, "w", encoding="utf-8") as handle:
            for rec in self._build_valid_ticks(with_baro=True):
                handle.write(json.dumps(rec) + "\n")

        report_fail = verify_run(
            jsonl_file=jsonl_path,
            state_file=missing_state_path,
            lock_file=lock_path,
            check_shutdown=True,
        )
        self.assertFalse(report_fail["passed"])
        self.assertFalse(report_fail["shutdown_cleanup"]["passed"])
        self.assertEqual(report_fail["shutdown_cleanup"]["reason"], "missing_state")

        report_skip = verify_run(
            jsonl_file=jsonl_path,
            state_file=missing_state_path,
            lock_file=lock_path,
            check_shutdown=False,
        )
        self.assertTrue(report_skip["passed"])
        self.assertEqual(
            report_skip["shutdown_cleanup"],
            {"passed": True, "skipped": True},
        )

    def test_verify_run_loads_rotated_backups_chronologically(self) -> None:
        jsonl_path = os.path.join(self.tmpdir, "sensor_fusion.jsonl")
        ticks = self._build_valid_ticks(with_baro=True)

        # Configure a small segment cap so RotatingJsonlWriter splits ticks across .2, .1, and active.
        sample_line_bytes = len(
            (json.dumps(ticks[0], separators=(",", ":"), sort_keys=True) + "\n").encode("utf-8")
        )
        max_file_bytes = max(256, sample_line_bytes * 14)
        writer = RotatingJsonlWriter(
            jsonl_path,
            max_file_bytes=max_file_bytes,
            backup_count=2,
        )
        for rec in ticks:
            writer.append(rec)

        self.assertTrue(os.path.isfile(f"{jsonl_path}.2"))
        self.assertTrue(os.path.isfile(f"{jsonl_path}.1"))
        self.assertTrue(os.path.isfile(jsonl_path))

        # Unrelated sibling files with non-numeric suffixes must be ignored.
        _write_file(f"{jsonl_path}.lock", "not-json\n")
        _write_file(f"{jsonl_path}.tmp", '{"ts": 1, "type": "fusion_tick"}\n')
        _write_file(f"{jsonl_path}.bak", '{"ts": 2, "type": "fusion_tick"}\n')

        loaded = load_jsonl(jsonl_path)
        self.assertEqual(len(loaded), len(ticks))
        self.assertEqual([r["ts"] for r in loaded], [r["ts"] for r in ticks])

        report = verify_run(
            jsonl_file=jsonl_path,
            state_file=None,
            lock_file=None,
            check_shutdown=False,
        )
        self.assertTrue(report["passed"], msg=json.dumps(report, indent=2))
        self.assertEqual(report["tick_count"], len(ticks))

    def test_load_jsonl_skips_truncated_utf8_corrupt_and_non_dict_lines(self) -> None:
        jsonl_path = os.path.join(self.tmpdir, "corrupt_fusion.jsonl")
        ticks = self._build_valid_ticks(with_baro=False)

        with open(jsonl_path, "wb") as handle:
            for rec in ticks[:18]:
                handle.write((json.dumps(rec) + "\n").encode("utf-8"))
            # Non-dict JSON values should be ignored cleanly.
            handle.write(b'[1, 2, 3]\n"plain string"\n42\ntrue\nnull\n')
            # Truncated JSON line + invalid UTF-8 bytes simulating power loss.
            handle.write(b'{"ts": 1700000018.0, "type": "fusion_tick", "note": "\xe2\x82')
            handle.write(b"\n")
            for rec in ticks[18:]:
                handle.write((json.dumps(rec) + "\n").encode("utf-8"))
            # Truncated trailing line without newline.
            handle.write(b'{"ts": 1700000099.0, "type": "fusion_')

        loaded = load_jsonl(jsonl_path)
        self.assertEqual(len(loaded), len(ticks))

        report = verify_run(
            jsonl_file=jsonl_path,
            state_file=None,
            lock_file=None,
            check_shutdown=False,
        )
        self.assertTrue(report["passed"], msg=json.dumps(report, indent=2))
        self.assertEqual(report["tick_count"], len(ticks))

    def test_load_jsonl_missing_active_with_backups_and_edge_cases(self) -> None:
        # 1. Special glob characters in path + multi-digit numeric ordering + missing active file.
        special_dir = os.path.join(self.tmpdir, "run[1]*?")
        os.makedirs(special_dir, exist_ok=True)
        jsonl_path = os.path.join(special_dir, "sensor[0].jsonl")

        _write_file(f"{jsonl_path}.10", json.dumps({"seq": 1}) + "\n")
        _write_file(f"{jsonl_path}.2", json.dumps({"seq": 2}) + "\n")
        _write_file(f"{jsonl_path}.1", json.dumps({"seq": 3}) + "\n")
        _write_file(f"{jsonl_path}.lock", json.dumps({"seq": 999}) + "\n")
        os.makedirs(f"{jsonl_path}.3", exist_ok=True)

        self.assertFalse(os.path.exists(jsonl_path))
        loaded = load_jsonl(jsonl_path)
        self.assertEqual([r["seq"] for r in loaded], [1, 2, 3])

        # 2. Missing active file AND no numeric backups raises FileNotFoundError (even with .lock).
        missing_path = os.path.join(self.tmpdir, "does_not_exist.jsonl")
        _write_file(f"{missing_path}.lock", json.dumps({"seq": 1}) + "\n")
        with self.assertRaises(FileNotFoundError):
            load_jsonl(missing_path)

        # 3. Nonexistent parent directory also raises FileNotFoundError.
        with self.assertRaises(FileNotFoundError):
            load_jsonl(os.path.join(self.tmpdir, "no_such_dir", "sensor_fusion.jsonl"))

    def test_verify_barometer_per_tick_zero_mock_and_invalid_samples(self) -> None:
        # 1. Mixed LIVE and STANDBY_NO_HARDWARE where a STANDBY tick emits pressure must fail ZERO-MOCK.
        mixed_violation_ticks = [
            {"pressure_hpa": 1013.25, "status": {"baro": STATUS_LIVE}},
            {"pressure_hpa": 1013.10, "status": {"baro": STATUS_LIVE}},
            {"pressure_hpa": 1012.95, "status": {"baro": STATUS_STANDBY_NO_HARDWARE}},
        ]
        res_mixed = verify_barometer(mixed_violation_ticks)
        self.assertFalse(res_mixed["passed"])
        self.assertEqual(
            res_mixed["reason"], "zero_mock_violation_pressure_emitted_while_standby"
        )
        self.assertEqual(res_mixed["standby_pressure_violations"], 1)
        json.dumps(res_mixed, allow_nan=False)

        # 2. Mixed LIVE and clean STANDBY (pressure_hpa=None) still passes when LIVE delta is valid.
        mixed_clean_ticks = [
            {"pressure_hpa": None, "status": {"baro": STATUS_STANDBY_NO_HARDWARE}},
            {"pressure_hpa": 1013.25, "status": {"baro": STATUS_LIVE}},
            {"pressure_hpa": 1013.05, "status": {"baro": STATUS_LIVE}},
        ]
        res_clean = verify_barometer(mixed_clean_ticks)
        self.assertTrue(res_clean["passed"])
        self.assertEqual(res_clean["reason"], "ok")
        json.dumps(res_clean, allow_nan=False)

        # 3. Non-finite, boolean, and non-numeric pressure_hpa values fail with invalid_pressure_sample.
        for bad_val in (
            float("nan"),
            float("inf"),
            float("-inf"),
            "NaN",
            "Infinity",
            True,
            False,
            "not-a-pressure",
            {"hpa": 1013.0},
        ):
            bad_ticks = [
                {"pressure_hpa": 1013.25, "status": {"baro": STATUS_LIVE}},
                {"pressure_hpa": bad_val, "status": {"baro": STATUS_LIVE}},
            ]
            res_bad = verify_barometer(bad_ticks)
            self.assertFalse(res_bad["passed"], msg=f"bad_val={bad_val!r}")
            self.assertEqual(
                res_bad["reason"], "invalid_pressure_sample", msg=f"bad_val={bad_val!r}"
            )
            self.assertEqual(res_bad["invalid_sample_count"], 1, msg=f"bad_val={bad_val!r}")
            json.dumps(res_bad, allow_nan=False)

        # 4. Non-dict tick entries and non-dict status fields are handled safely.
        malformed_shape_ticks = [
            "not-a-dict",
            None,
            {"pressure_hpa": 1013.25, "status": "LIVE"},
            {"pressure_hpa": 1013.05, "status": {"baro": STATUS_LIVE}},
        ]
        res_shape = verify_barometer(malformed_shape_ticks)  # type: ignore[arg-type]
        self.assertTrue(res_shape["passed"])
        self.assertEqual(res_shape["reason"], "ok")
        json.dumps(res_shape, allow_nan=False)

    def test_verify_heading_sweep_rejects_malformed_boolean_and_nonfinite_samples(self) -> None:
        base_ticks = self._build_valid_ticks(with_baro=False)

        for bad_val in (
            "bad",
            True,
            False,
            float("nan"),
            float("inf"),
            float("-inf"),
            "Infinity",
            [],
        ):
            ticks = [dict(rec) for rec in base_ticks]
            ticks[5]["heading_deg"] = bad_val
            res = verify_heading_sweep(ticks)
            self.assertFalse(res["passed"], msg=f"bad_val={bad_val!r}")
            self.assertEqual(
                res["reason"], "invalid_heading_sample", msg=f"bad_val={bad_val!r}"
            )
            self.assertEqual(res["invalid_sample_count"], 1, msg=f"bad_val={bad_val!r}")
            json.dumps(res, allow_nan=False)

        # Multiple invalid samples are counted accurately, and non-dict entries do not crash.
        mixed_ticks: list = ["not-a-dict", None] + [dict(rec) for rec in base_ticks]
        mixed_ticks[3]["heading_deg"] = "bad"
        mixed_ticks[4]["heading_deg"] = float("nan")
        res_multi = verify_heading_sweep(mixed_ticks)
        self.assertFalse(res_multi["passed"])
        self.assertEqual(res_multi["reason"], "invalid_heading_sample")
        self.assertEqual(res_multi["invalid_sample_count"], 2)
        json.dumps(res_multi, allow_nan=False)

    def test_verify_run_handles_corrupt_and_non_dict_state_files(self) -> None:
        jsonl_path = os.path.join(self.tmpdir, "fusion_corrupt_state.jsonl")
        lock_path = os.path.join(self.tmpdir, "corrupt_state.lock")
        with open(jsonl_path, "w", encoding="utf-8") as handle:
            for rec in self._build_valid_ticks(with_baro=True):
                handle.write(json.dumps(rec) + "\n")

        # 1. Truncated JSON, valid non-dict JSON roots, and invalid UTF-8 bytes
        cases = [
            ("truncated.json", b'{"daemon_status": "STOPPED"'),
            ("list_root.json", b"[]\n"),
            ("null_root.json", b"null\n"),
            ("int_root.json", b"42\n"),
            ("invalid_utf8.json", b'{"daemon_status": "\xff\xfe"}\n'),
        ]
        for filename, payload in cases:
            state_path = os.path.join(self.tmpdir, filename)
            _write_bytes(state_path, payload)
            report = verify_run(
                jsonl_file=jsonl_path,
                state_file=state_path,
                lock_file=lock_path,
                check_shutdown=True,
            )
            self.assertFalse(report["passed"], msg=filename)
            self.assertFalse(report["shutdown_cleanup"]["passed"], msg=filename)
            self.assertEqual(
                report["shutdown_cleanup"]["reason"],
                "corrupt_state_file",
                msg=filename,
            )
            self.assertFalse(report["shutdown_cleanup"]["state_present"], msg=filename)
            self.assertIn("state_error", report["shutdown_cleanup"], msg=filename)
            json.dumps(report, allow_nan=False)

        # 2. Unreadable state_file (directory path -> OSError) returns corrupt_state_file
        dir_state_path = os.path.join(self.tmpdir, "state_dir.json")
        os.makedirs(dir_state_path, exist_ok=True)
        report_dir = verify_run(
            jsonl_file=jsonl_path,
            state_file=dir_state_path,
            lock_file=lock_path,
            check_shutdown=True,
        )
        self.assertFalse(report_dir["passed"])
        self.assertEqual(
            report_dir["shutdown_cleanup"]["reason"], "corrupt_state_file"
        )
        self.assertIn("state_error", report_dir["shutdown_cleanup"])
        json.dumps(report_dir, allow_nan=False)

    def test_verify_gravity_overflow_safe_hypot_and_rejects_boolean_accel(self) -> None:
        # 1. Large finite accel vector (1e200) must not raise OverflowError; fails cleanly.
        huge_ticks = [
            {
                "ts": 100.0,
                "type": "fusion_tick",
                "gravity_mps2": None,
                "accel": {"x": 1e200, "y": 1e200, "z": 1e200},
            }
        ]
        res_huge = verify_gravity(huge_ticks, min_duration_s=0.0, max_gap_s=0.0)
        self.assertFalse(res_huge["passed"])
        self.assertEqual(res_huge["reason"], "insufficient_consecutive_gravity_window")
        self.assertEqual(res_huge["sample_count"], 1)
        self.assertEqual(res_huge["out_of_bounds_count"], 1)
        json.dumps(res_huge, allow_nan=False)

        # 2. Vector whose hypot overflows to +inf is rejected as non-finite without crashing.
        overflow_hypot_ticks = [
            {
                "ts": 100.0,
                "type": "fusion_tick",
                "gravity_mps2": None,
                "accel": {"x": 1.5e308, "y": 1.5e308, "z": 1.5e308},
            }
        ]
        res_overflow = verify_gravity(
            overflow_hypot_ticks, min_duration_s=0.0, max_gap_s=0.0
        )
        self.assertFalse(res_overflow["passed"])
        self.assertEqual(res_overflow["reason"], "no_gravity_samples")
        self.assertEqual(res_overflow["sample_count"], 0)
        json.dumps(res_overflow, allow_nan=False)

        # 3. Boolean x, y, or z accel axes are rejected.
        for bad_accel in (
            {"x": True, "y": 0.0, "z": 9.81},
            {"x": 0.0, "y": False, "z": 9.81},
            {"x": 0.0, "y": 9.81, "z": True},
        ):
            bool_ticks = [
                {
                    "ts": 100.0,
                    "type": "fusion_tick",
                    "gravity_mps2": None,
                    "accel": bad_accel,
                }
            ]
            res_bool = verify_gravity(bool_ticks, min_duration_s=0.0, max_gap_s=0.0)
            self.assertFalse(res_bool["passed"], msg=f"bad_accel={bad_accel!r}")
            self.assertEqual(
                res_bool["reason"], "no_gravity_samples", msg=f"bad_accel={bad_accel!r}"
            )
            self.assertEqual(res_bool["sample_count"], 0, msg=f"bad_accel={bad_accel!r}")

        # 4. Valid numeric string accel axes still pass.
        str_ticks = [
            {
                "ts": 100.0,
                "type": "fusion_tick",
                "gravity_mps2": None,
                "accel": {"x": "0.0", "y": "0.0", "z": "9.81"},
            }
        ]
        res_str = verify_gravity(str_ticks, min_duration_s=0.0, max_gap_s=0.0)
        self.assertTrue(res_str["passed"])
        self.assertEqual(res_str["reason"], "ok")
        self.assertEqual(res_str["sample_count"], 1)

    def test_verify_barometer_rejects_non_positive_pressures_and_invalid_thresholds(
        self,
    ) -> None:
        for bad_pressure in (-500.0, 0.0, -0.0, "-500.0", "0.0"):
            bad_ticks = [
                {"pressure_hpa": 1013.25, "status": {"baro": STATUS_LIVE}},
                {"pressure_hpa": bad_pressure, "status": {"baro": STATUS_LIVE}},
            ]
            res = verify_barometer(bad_ticks)
            self.assertFalse(res["passed"], msg=f"bad_pressure={bad_pressure!r}")
            self.assertEqual(
                res["reason"],
                "invalid_pressure_sample",
                msg=f"bad_pressure={bad_pressure!r}",
            )
            self.assertEqual(
                res["invalid_sample_count"], 1, msg=f"bad_pressure={bad_pressure!r}"
            )
            json.dumps(res, allow_nan=False)

        valid_ticks = [
            {"pressure_hpa": 1013.25, "status": {"baro": STATUS_LIVE}},
            {"pressure_hpa": 1013.05, "status": {"baro": STATUS_LIVE}},
        ]
        for bad_threshold in (
            0.0,
            -0.05,
            float("nan"),
            float("inf"),
            float("-inf"),
            True,
            False,
        ):
            with self.assertRaises(
                ValueError, msg=f"min_delta_hpa={bad_threshold!r}"
            ):
                verify_barometer(valid_ticks, min_delta_hpa=bad_threshold)  # type: ignore[arg-type]

    def test_verify_shutdown_cleanup_rejects_non_boolean_disabled_flags(self) -> None:
        absent_path = os.path.join(self.tmpdir, "absent_enable_node")
        lock_path = os.path.join(self.tmpdir, "shutdown_flag.lock")
        for bad_flag in ("false", "true", 1, 0, None, False):
            res = verify_shutdown_cleanup(
                state={
                    "daemon_status": STATUS_STOPPED,
                    "disabled_on_exit": [
                        {"enable_path": absent_path, "disabled": bad_flag}
                    ],
                },
                lock_file=lock_path,
            )
            self.assertFalse(res["passed"], msg=f"bad_flag={bad_flag!r}")
            self.assertEqual(
                res["reason"],
                "enable_nodes_still_active",
                msg=f"bad_flag={bad_flag!r}",
            )
            self.assertFalse(
                res["enable_checks"][0]["disabled"], msg=f"bad_flag={bad_flag!r}"
            )

    def test_verify_api_threshold_validation(self) -> None:
        ticks = self._build_valid_ticks(with_baro=False)

        for bad_non_neg in (-0.1, float("nan"), float("inf"), float("-inf"), True, False):
            with self.assertRaises(ValueError):
                verify_gravity(ticks, min_duration_s=bad_non_neg)  # type: ignore[arg-type]
            with self.assertRaises(ValueError):
                verify_gravity(ticks, max_gap_s=bad_non_neg)  # type: ignore[arg-type]
            with self.assertRaises(ValueError):
                verify_gravity(ticks, tolerance=bad_non_neg)  # type: ignore[arg-type]
            with self.assertRaises(ValueError):
                verify_heading_sweep(ticks, cardinal_tolerance_deg=bad_non_neg)  # type: ignore[arg-type]

        for bad_pos in (0.0, -1.0, float("nan"), float("inf"), float("-inf"), True, False):
            with self.assertRaises(ValueError):
                verify_gravity(ticks, target_g=bad_pos)  # type: ignore[arg-type]
            with self.assertRaises(ValueError):
                verify_heading_sweep(ticks, max_step_deg=bad_pos)  # type: ignore[arg-type]

        for bad_samples in (0, -1, True, False, 1.5, float("nan")):
            with self.assertRaises(ValueError):
                verify_gravity(ticks, min_samples=bad_samples)  # type: ignore[arg-type]

    def test_verify_cli_arg_validation_and_strict_json_output(self) -> None:
        parser = build_verify_arg_parser()
        invalid_argvs = [
            ["--min-gravity-duration", "-1"],
            ["--min-gravity-duration", "nan"],
            ["--min-gravity-duration", "inf"],
            ["--min-gravity-duration", "-inf"],
            ["--max-gravity-gap", "-0.5"],
            ["--max-gravity-gap", "nan"],
            ["--max-gravity-gap", "inf"],
            ["--min-baro-delta", "0"],
            ["--min-baro-delta", "-0.05"],
            ["--min-baro-delta", "nan"],
            ["--min-baro-delta", "inf"],
            ["--min-gravity-samples", "0"],
            ["--min-gravity-samples", "-3"],
            ["--min-gravity-samples", "1.5"],
            ["--min-gravity-samples", "nan"],
        ]
        for argv in invalid_argvs:
            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit, msg=f"argv={argv!r}") as ctx:
                    parser.parse_args(argv)
            self.assertEqual(ctx.exception.code, 2, msg=f"argv={argv!r}")

        parsed = parser.parse_args(
            [
                "--min-gravity-duration",
                "0",
                "--max-gravity-gap",
                "0",
                "--min-gravity-samples",
                "1",
                "--min-baro-delta",
                "0.01",
            ]
        )
        self.assertEqual(parsed.min_gravity_duration, 0.0)
        self.assertEqual(parsed.max_gravity_gap, 0.0)
        self.assertEqual(parsed.min_gravity_samples, 1)
        self.assertAlmostEqual(parsed.min_baro_delta, 0.01)

        # main(--json) emits strict RFC 8259 JSON without NaN/Infinity.
        jsonl_path = os.path.join(self.tmpdir, "strict_json.jsonl")
        with open(jsonl_path, "w", encoding="utf-8") as handle:
            for rec in self._build_valid_ticks(with_baro=True):
                handle.write(json.dumps(rec) + "\n")

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = verify_main(
                [
                    "--jsonl-file",
                    jsonl_path,
                    "--skip-shutdown-check",
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)

        def _reject_nonfinite(constant: str) -> None:
            raise ValueError(f"Non-standard JSON constant: {constant}")

        loaded = json.loads(out.getvalue(), parse_constant=_reject_nonfinite)
        self.assertTrue(loaded["passed"])

        # Verify allow_nan=False is enforced in main() if a NaN ever appeared in report.
        with mock.patch(
            "deck.lab.sensor_probe.verify.verify_run",
            return_value={"passed": False, "bad": float("nan")},
        ):
            with contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(ValueError):
                    verify_main(["--jsonl-file", jsonl_path, "--json"])

    def test_verify_file_readers_reject_fifos_without_blocking(self) -> None:
        if not hasattr(os, "mkfifo"):
            self.skipTest("os.mkfifo is not available on this platform")

        # 1. Active JSONL FIFO raises OSError immediately without blocking.
        fifo_jsonl = os.path.join(self.tmpdir, "active.jsonl")
        os.mkfifo(fifo_jsonl)
        t0 = time.monotonic()
        with self.assertRaises(OSError):
            load_jsonl(fifo_jsonl)
        self.assertLess(time.monotonic() - t0, 1.0)

        # 2. Rotated .1 JSONL FIFO is skipped without blocking; regular active file still loads.
        mixed_jsonl = os.path.join(self.tmpdir, "mixed_fifo.jsonl")
        os.mkfifo(f"{mixed_jsonl}.1")
        _write_file(mixed_jsonl, json.dumps({"seq": 1}) + "\n")
        t0 = time.monotonic()
        loaded = load_jsonl(mixed_jsonl)
        self.assertLess(time.monotonic() - t0, 1.0)
        self.assertEqual(loaded, [{"seq": 1}])

        # 3. State file FIFO fails closed as corrupt_state_file without blocking.
        valid_jsonl = os.path.join(self.tmpdir, "valid_for_fifo_state.jsonl")
        with open(valid_jsonl, "w", encoding="utf-8") as handle:
            for rec in self._build_valid_ticks(with_baro=True):
                handle.write(json.dumps(rec) + "\n")
        fifo_state = os.path.join(self.tmpdir, "state.fifo.json")
        os.mkfifo(fifo_state)
        lock_path = os.path.join(self.tmpdir, "fifo_state.lock")

        t0 = time.monotonic()
        report = verify_run(
            jsonl_file=valid_jsonl,
            state_file=fifo_state,
            lock_file=lock_path,
            check_shutdown=True,
        )
        self.assertLess(time.monotonic() - t0, 1.0)
        self.assertFalse(report["passed"])
        self.assertEqual(report["shutdown_cleanup"]["reason"], "corrupt_state_file")
        self.assertIn("state_error", report["shutdown_cleanup"])
        json.dumps(report, allow_nan=False)

        # 4. Enable-node FIFO returns None without blocking and fails shutdown cleanup closed.
        fifo_enable = os.path.join(self.tmpdir, "enable.fifo")
        os.mkfifo(fifo_enable)
        t0 = time.monotonic()
        self.assertIsNone(_read_enable_node(fifo_enable))
        res_shutdown = verify_shutdown_cleanup(
            state={
                "daemon_status": STATUS_STOPPED,
                "disabled_on_exit": [
                    {"enable_path": fifo_enable, "disabled": True}
                ],
                "stats": {"active_enable_nodes": [fifo_enable]},
            },
            lock_file=lock_path,
        )
        self.assertLess(time.monotonic() - t0, 1.0)
        self.assertFalse(res_shutdown["passed"])
        self.assertEqual(res_shutdown["reason"], "enable_nodes_still_active")
        self.assertFalse(res_shutdown["enable_nodes_disabled"])

    def test_verify_file_readers_reject_symlinks(self) -> None:
        if not hasattr(os, "symlink"):
            self.skipTest("os.symlink is not available on this platform")

        # 1. Active JSONL symlink (pointing to a valid file or dangling) raises OSError,
        # even when a regular rotated backup exists.
        real_jsonl = os.path.join(self.tmpdir, "real_target.jsonl")
        _write_file(real_jsonl, json.dumps({"seq": 99}) + "\n")
        sym_jsonl = os.path.join(self.tmpdir, "sym_active.jsonl")
        _write_file(f"{sym_jsonl}.1", json.dumps({"seq": 1}) + "\n")
        os.symlink(real_jsonl, sym_jsonl)
        with self.assertRaises(OSError):
            load_jsonl(sym_jsonl)

        dangling_jsonl = os.path.join(self.tmpdir, "dangling_active.jsonl")
        os.symlink(os.path.join(self.tmpdir, "does_not_exist.jsonl"), dangling_jsonl)
        with self.assertRaises(OSError):
            load_jsonl(dangling_jsonl)

        # 2. Rotated .1 JSONL symlink is skipped; regular .2 and active files still load.
        rot_jsonl = os.path.join(self.tmpdir, "rot_sym.jsonl")
        _write_file(f"{rot_jsonl}.2", json.dumps({"seq": 1}) + "\n")
        os.symlink(real_jsonl, f"{rot_jsonl}.1")
        _write_file(rot_jsonl, json.dumps({"seq": 2}) + "\n")
        loaded = load_jsonl(rot_jsonl)
        self.assertEqual([r["seq"] for r in loaded], [1, 2])

        # 3. State file symlinks (valid target and dangling) fail closed as corrupt_state_file.
        valid_jsonl = os.path.join(self.tmpdir, "valid_for_sym_state.jsonl")
        with open(valid_jsonl, "w", encoding="utf-8") as handle:
            for rec in self._build_valid_ticks(with_baro=True):
                handle.write(json.dumps(rec) + "\n")
        real_state = os.path.join(self.tmpdir, "real_state.json")
        _write_file(
            real_state,
            json.dumps({"daemon_status": STATUS_STOPPED, "disabled_on_exit": []}),
        )
        sym_state = os.path.join(self.tmpdir, "sym_state.json")
        os.symlink(real_state, sym_state)
        dangling_state = os.path.join(self.tmpdir, "dangling_state.json")
        os.symlink(os.path.join(self.tmpdir, "no_such_state.json"), dangling_state)
        lock_path = os.path.join(self.tmpdir, "sym_state.lock")

        for sp in (sym_state, dangling_state):
            report = verify_run(
                jsonl_file=valid_jsonl,
                state_file=sp,
                lock_file=lock_path,
                check_shutdown=True,
            )
            self.assertFalse(report["passed"], msg=sp)
            self.assertEqual(
                report["shutdown_cleanup"]["reason"], "corrupt_state_file", msg=sp
            )
            self.assertIn("state_error", report["shutdown_cleanup"], msg=sp)
            json.dumps(report, allow_nan=False)

        # 4. Enable-node symlinks (spoofed "0" target and dangling) fail shutdown cleanup closed.
        real_zero = os.path.join(self.tmpdir, "real_zero_enable")
        _write_file(real_zero, "0\n")
        sym_enable = os.path.join(self.tmpdir, "sym_enable")
        os.symlink(real_zero, sym_enable)
        dangling_enable = os.path.join(self.tmpdir, "dangling_enable")
        os.symlink(os.path.join(self.tmpdir, "missing_enable_target"), dangling_enable)

        self.assertIsNone(_read_enable_node(sym_enable))
        self.assertIsNone(_read_enable_node(dangling_enable))

        for ep in (sym_enable, dangling_enable):
            res_disabled = verify_shutdown_cleanup(
                state={
                    "daemon_status": STATUS_STOPPED,
                    "disabled_on_exit": [{"enable_path": ep, "disabled": True}],
                },
                lock_file=lock_path,
            )
            self.assertFalse(res_disabled["passed"], msg=ep)
            self.assertEqual(
                res_disabled["reason"], "enable_nodes_still_active", msg=ep
            )

            res_active = verify_shutdown_cleanup(
                state={
                    "daemon_status": STATUS_STOPPED,
                    "disabled_on_exit": [],
                    "stats": {"active_enable_nodes": [ep]},
                },
                lock_file=lock_path,
            )
            self.assertFalse(res_active["passed"], msg=ep)
            self.assertEqual(
                res_active["reason"], "enable_nodes_still_active", msg=ep
            )

    def test_verify_file_readers_enforce_size_caps(self) -> None:
        # 1. load_jsonl enforces single-segment and cumulative multi-segment byte caps.
        cap_jsonl = os.path.join(self.tmpdir, "capped.jsonl")
        seg_payload = (json.dumps({"seq": 1, "pad": "x" * 100}) + "\n").encode("utf-8")
        seg_len = len(seg_payload)
        _write_bytes(f"{cap_jsonl}.2", seg_payload)
        _write_bytes(f"{cap_jsonl}.1", seg_payload)
        _write_bytes(cap_jsonl, seg_payload)

        # Exact cumulative fit succeeds.
        loaded_exact = load_jsonl(cap_jsonl, max_bytes=seg_len * 3)
        self.assertEqual(len(loaded_exact), 3)

        # Cumulative size exceeding cap raises ValueError even though each segment fits individually.
        with self.assertRaises(ValueError):
            load_jsonl(cap_jsonl, max_bytes=seg_len * 3 - 1)

        # Default constant cap is respected when max_bytes is omitted.
        with mock.patch(
            "deck.lab.sensor_probe.verify.DEFAULT_MAX_JSONL_READ_BYTES",
            seg_len * 2,
        ):
            with self.assertRaises(ValueError):
                load_jsonl(cap_jsonl)

        # 2. verify_run rejects state files larger than DEFAULT_MAX_JSON_READ_BYTES (2 MiB).
        valid_jsonl = os.path.join(self.tmpdir, "valid_for_big_state.jsonl")
        with open(valid_jsonl, "w", encoding="utf-8") as handle:
            for rec in self._build_valid_ticks(with_baro=True):
                handle.write(json.dumps(rec) + "\n")
        oversized_state = os.path.join(self.tmpdir, "oversized_state.json")
        padding = "a" * (DEFAULT_MAX_JSON_READ_BYTES + 1)
        _write_file(
            oversized_state,
            json.dumps(
                {
                    "daemon_status": STATUS_STOPPED,
                    "disabled_on_exit": [],
                    "pad": padding,
                }
            ),
        )
        lock_path = os.path.join(self.tmpdir, "big_state.lock")
        report = verify_run(
            jsonl_file=valid_jsonl,
            state_file=oversized_state,
            lock_file=lock_path,
            check_shutdown=True,
        )
        self.assertFalse(report["passed"])
        self.assertEqual(report["shutdown_cleanup"]["reason"], "corrupt_state_file")
        self.assertIn("state_error", report["shutdown_cleanup"])
        self.assertIn("ValueError", report["shutdown_cleanup"]["state_error"])

        # 3. _read_enable_node allows up to 4096 bytes (sysfs PAGE_SIZE) and rejects 4097 bytes.
        exact_enable = os.path.join(self.tmpdir, "enable_4096")
        _write_bytes(
            exact_enable,
            b"0" + b" " * (DEFAULT_MAX_ENABLE_NODE_READ_BYTES - 2) + b"\n",
        )
        self.assertEqual(
            os.stat(exact_enable).st_size, DEFAULT_MAX_ENABLE_NODE_READ_BYTES
        )
        self.assertEqual(_read_enable_node(exact_enable), "0")

        oversized_enable = os.path.join(self.tmpdir, "enable_4097")
        _write_bytes(
            oversized_enable,
            b"0" + b" " * (DEFAULT_MAX_ENABLE_NODE_READ_BYTES - 1) + b"\n",
        )
        self.assertEqual(
            os.stat(oversized_enable).st_size, DEFAULT_MAX_ENABLE_NODE_READ_BYTES + 1
        )
        self.assertIsNone(_read_enable_node(oversized_enable))

        res_big_enable = verify_shutdown_cleanup(
            state={
                "daemon_status": STATUS_STOPPED,
                "disabled_on_exit": [
                    {"enable_path": oversized_enable, "disabled": True}
                ],
            },
            lock_file=lock_path,
        )
        self.assertFalse(res_big_enable["passed"])
        self.assertEqual(res_big_enable["reason"], "enable_nodes_still_active")

    def test_read_enable_node_rejects_non_ascii_bytes_without_crashing(self) -> None:
        lock_path = os.path.join(self.tmpdir, "non_ascii_enable.lock")
        for idx, payload in enumerate((b"\xff\xfe\n", b"0\x80\n", b"\xc3\xa9\n")):
            enable_path = os.path.join(self.tmpdir, f"non_ascii_enable_{idx}")
            _write_bytes(enable_path, payload)
            self.assertIsNone(_read_enable_node(enable_path), msg=f"payload={payload!r}")
            res = verify_shutdown_cleanup(
                state={
                    "daemon_status": STATUS_STOPPED,
                    "disabled_on_exit": [
                        {"enable_path": enable_path, "disabled": True}
                    ],
                },
                lock_file=lock_path,
            )
            self.assertFalse(res["passed"], msg=f"payload={payload!r}")
            self.assertEqual(
                res["reason"], "enable_nodes_still_active", msg=f"payload={payload!r}"
            )
            json.dumps(res, allow_nan=False)


class TestAndroidSensorBridge(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_lab_bridge_")
        self.sys_root = os.path.join(self.tmpdir, "sys")
        self.proc_root = os.path.join(self.tmpdir, "proc")
        self.dev_root = os.path.join(self.tmpdir, "dev")
        self.lab_dir = os.path.join(self.tmpdir, "lab")
        self.bridge_dir = os.path.join(self.tmpdir, "sensor_bridge")
        os.makedirs(self.sys_root, exist_ok=True)  # unmounted /sys like TB-X704V chroot
        os.makedirs(self.proc_root, exist_ok=True)
        os.makedirs(os.path.join(self.dev_root, "input"), exist_ok=True)
        os.makedirs(self.lab_dir, exist_ok=True)
        _write_file(
            os.path.join(self.proc_root, "mounts"),
            "proc /proc proc rw 0 0\ndevtmpfs /dev devtmpfs rw 0 0\n",
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write_bridge_snapshot(self, payload: dict) -> str:
        os.makedirs(self.bridge_dir, exist_ok=True)
        path = os.path.join(self.bridge_dir, "sensor_bridge.json")
        atomic_write_json(path, payload)
        return path

    def _valid_payload(
        self,
        ts: float,
        *,
        accel: tuple[float, float, float] = (0.0, 0.0, 9.81),
        gyro: tuple[float, float, float] = (0.0, 0.0, 0.0),
        mag: tuple[float, float, float] = (0.0, 25.0, -40.0),
        baro_hpa: float | None = 1013.25,
        coordinate_frame: object = ...,
    ) -> dict:
        doc: dict = {
            "schema_version": 1,
            "ts": ts,
            "source": "android_sensor_manager",
            "status": "LIVE",
            "stale_after_s": 5.0,
            "accel": {
                "x": accel[0],
                "y": accel[1],
                "z": accel[2],
                "unit": "m/s^2",
                "ts": ts,
                "accuracy": 3,
                "stale": False,
                "sensor_name": "BMI160 Accelerometer",
            },
            "gyro": {
                "x": gyro[0],
                "y": gyro[1],
                "z": gyro[2],
                "unit": "rad/s",
                "ts": ts,
                "accuracy": 3,
                "stale": False,
                "sensor_name": "BMI160 Gyroscope",
            },
            "mag": {
                "x": mag[0],
                "y": mag[1],
                "z": mag[2],
                "unit": "uT",
                "ts": ts,
                "accuracy": 2,
                "stale": False,
                "sensor_name": "AK09911 Magnetometer",
            },
            "baro": (
                {
                    "pressure_hpa": baro_hpa,
                    "unit": "hPa",
                    "ts": ts,
                    "accuracy": 3,
                    "stale": False,
                    "sensor_name": "BMP280 Barometer",
                }
                if baro_hpa is not None
                else None
            ),
        }
        if coordinate_frame is not ...:
            doc["coordinate_frame"] = coordinate_frame
        return doc

    def test_missing_bridge_dir_and_missing_file_report_standby_bridge_missing(self) -> None:
        backend = SensorBridgeBackend(bridge_dir=self.bridge_dir, stale_sec=5.0)
        snap = backend.read_snapshot(now=1700000000.0)
        self.assertEqual(snap.status, STATUS_STANDBY_BRIDGE_MISSING)
        self.assertEqual(snap.error, "bridge_dir_missing")
        for stype in ("accel", "gyro", "mag", "baro"):
            self.assertEqual(snap.sensors[stype].status, STATUS_STANDBY_BRIDGE_MISSING)
            self.assertIsNone(snap.sensors[stype].values)

        # Directory exists, file missing
        os.makedirs(self.bridge_dir, exist_ok=True)
        snap2 = backend.read_snapshot(now=1700000000.0)
        self.assertEqual(snap2.status, STATUS_STANDBY_BRIDGE_MISSING)
        self.assertEqual(snap2.error, "bridge_file_missing")

    def test_valid_bridge_snapshot_with_and_without_baro(self) -> None:
        now = 1700000100.0
        self._write_bridge_snapshot(self._valid_payload(now - 0.1, baro_hpa=None))
        backend = SensorBridgeBackend(bridge_dir=self.bridge_dir, stale_sec=5.0)
        snap = backend.read_snapshot(now=now)
        self.assertEqual(snap.status, STATUS_LIVE)
        self.assertEqual(snap.sensors["accel"].status, STATUS_LIVE)
        self.assertEqual(snap.sensors["accel"].accuracy, 3)
        self.assertEqual(snap.sensors["accel"].sensor_name, "BMI160 Accelerometer")
        self.assertAlmostEqual(snap.sensors["accel"].values["z"], 9.81, places=3)
        self.assertEqual(snap.sensors["gyro"].status, STATUS_LIVE)
        self.assertEqual(snap.sensors["mag"].status, STATUS_LIVE)
        self.assertEqual(snap.sensors["mag"].accuracy, 2)
        self.assertEqual(snap.sensors["baro"].status, STATUS_STANDBY_NO_HARDWARE)
        self.assertIsNone(snap.sensors["baro"].values)

    def test_stale_top_level_and_per_sensor_timestamps(self) -> None:
        now = 1700000200.0
        # Top-level stale (> 5s old)
        self._write_bridge_snapshot(self._valid_payload(now - 12.0))
        backend = SensorBridgeBackend(bridge_dir=self.bridge_dir, stale_sec=5.0)
        snap = backend.read_snapshot(now=now)
        self.assertEqual(snap.status, STATUS_STANDBY_BRIDGE_STALE)
        for stype in ("accel", "gyro", "mag", "baro"):
            self.assertEqual(snap.sensors[stype].status, STATUS_STANDBY_BRIDGE_STALE)
            self.assertTrue(snap.sensors[stype].stale)
            self.assertIsNone(snap.sensors[stype].values)

        # Fresh top-level, but mag has stale per-sensor ts and baro has stale=True
        payload = self._valid_payload(now - 0.2)
        payload["mag"]["ts"] = now - 8.0
        payload["baro"]["stale"] = True
        self._write_bridge_snapshot(payload)
        snap2 = backend.read_snapshot(now=now)
        self.assertEqual(snap2.status, STATUS_LIVE)
        self.assertEqual(snap2.sensors["accel"].status, STATUS_LIVE)
        self.assertEqual(snap2.sensors["gyro"].status, STATUS_LIVE)
        self.assertEqual(snap2.sensors["mag"].status, STATUS_STANDBY_BRIDGE_STALE)
        self.assertIsNone(snap2.sensors["mag"].values)
        self.assertEqual(snap2.sensors["baro"].status, STATUS_STANDBY_BRIDGE_STALE)
        self.assertIsNone(snap2.sensors["baro"].values)

    def test_clock_steps_future_timestamps_and_subsecond_jitter(self) -> None:
        now = 1700000250.0
        backend = SensorBridgeBackend(bridge_dir=self.bridge_dir, stale_sec=5.0)

        # 1. Small sub-second negative jitter (e.g. -0.4s) is tolerated as LIVE
        self._write_bridge_snapshot(self._valid_payload(now + 0.4))
        snap_jitter = backend.read_snapshot(now=now)
        self.assertEqual(snap_jitter.status, STATUS_LIVE)
        for stype in ("accel", "gyro", "mag", "baro"):
            self.assertEqual(snap_jitter.sensors[stype].status, STATUS_LIVE)
            self.assertFalse(snap_jitter.sensors[stype].stale)

        # 2. Top-level future timestamp beyond default 1.0s tolerance -> STANDBY_BRIDGE_STALE
        self._write_bridge_snapshot(self._valid_payload(now + 2.5))
        snap_future = backend.read_snapshot(now=now)
        self.assertEqual(snap_future.status, STATUS_STANDBY_BRIDGE_STALE)
        self.assertIn("future_skew", snap_future.error or "")
        for stype in ("accel", "gyro", "mag", "baro"):
            self.assertEqual(snap_future.sensors[stype].status, STATUS_STANDBY_BRIDGE_STALE)
            self.assertTrue(snap_future.sensors[stype].stale)
            self.assertIsNone(snap_future.sensors[stype].values)

        # 3. Backward clock step (-60s) with 30s-frozen snapshot (age_s = -30.0s)
        # must NEVER report LIVE
        self._write_bridge_snapshot(self._valid_payload(now + 30.0))
        snap_back = backend.read_snapshot(now=now)
        self.assertEqual(snap_back.status, STATUS_STANDBY_BRIDGE_STALE)
        self.assertAlmostEqual(snap_back.age_s, -30.0, places=3)
        for stype in ("accel", "gyro", "mag", "baro"):
            self.assertEqual(snap_back.sensors[stype].status, STATUS_STANDBY_BRIDGE_STALE)
            self.assertTrue(snap_back.sensors[stype].stale)
            self.assertIsNone(snap_back.sensors[stype].values)

        # 4. Future-skew tolerance is capped by effective_stale_sec
        payload_tight = self._valid_payload(now + 0.7)
        payload_tight["stale_after_s"] = 0.5
        self._write_bridge_snapshot(payload_tight)
        snap_tight_reject = backend.read_snapshot(now=now)
        self.assertEqual(snap_tight_reject.status, STATUS_STANDBY_BRIDGE_STALE)

        payload_tight_ok = self._valid_payload(now + 0.3)
        payload_tight_ok["stale_after_s"] = 0.5
        self._write_bridge_snapshot(payload_tight_ok)
        snap_tight_ok = backend.read_snapshot(now=now)
        self.assertEqual(snap_tight_ok.status, STATUS_LIVE)

        # 5. Fresh top-level ts, but per-sensor future ts rejected while others stay LIVE
        payload_mixed = self._valid_payload(now - 0.1)
        payload_mixed["mag"]["ts"] = now + 2.5
        payload_mixed["baro"]["ts"] = now + 0.3
        self._write_bridge_snapshot(payload_mixed)
        snap_mixed = backend.read_snapshot(now=now)
        self.assertEqual(snap_mixed.status, STATUS_LIVE)
        self.assertEqual(snap_mixed.sensors["accel"].status, STATUS_LIVE)
        self.assertEqual(snap_mixed.sensors["gyro"].status, STATUS_LIVE)
        self.assertEqual(snap_mixed.sensors["baro"].status, STATUS_LIVE)
        self.assertEqual(snap_mixed.sensors["mag"].status, STATUS_STANDBY_BRIDGE_STALE)
        self.assertTrue(snap_mixed.sensors["mag"].stale)
        self.assertIsNone(snap_mixed.sensors["mag"].values)

        # 6. End-to-end forward (+10s) and backward (-60s) wall-clock steps in LabFusionDaemon
        t0 = 1700001000.0
        self._write_bridge_snapshot(self._valid_payload(t0))
        daemon = LabFusionDaemon(
            sys_root=self.sys_root,
            proc_root=self.proc_root,
            dev_root=self.dev_root,
            state_file=os.path.join(self.lab_dir, "sensor_state_clock.json"),
            jsonl_file=os.path.join(self.lab_dir, "sensor_fusion_clock.jsonl"),
            lock_file=os.path.join(self.lab_dir, "sensor_probe_clock.lock"),
            bridge_dir=self.bridge_dir,
            bridge_stale_sec=5.0,
            backend_mode="auto",
        )
        daemon.rescan()
        self.assertEqual(daemon.poll_once(now=t0 + 0.05), 4)
        self.assertEqual(daemon.handles["accel"].status, STATUS_LIVE)

        # +10s forward wall-clock step before bridge re-anchors -> STANDBY_BRIDGE_STALE
        self.assertEqual(daemon.poll_once(now=t0 + 10.0), 0)
        self.assertEqual(daemon.handles["accel"].status, STATUS_STANDBY_BRIDGE_STALE)

        # Bridge re-anchors to new wall clock -> recovers to LIVE
        t_fwd = t0 + 10.05
        self._write_bridge_snapshot(self._valid_payload(t_fwd))
        self.assertEqual(daemon.poll_once(now=t_fwd + 0.05), 4)
        self.assertEqual(daemon.handles["accel"].status, STATUS_LIVE)

        # -60s backward wall-clock step while frozen snapshot remains at t_fwd -> STANDBY_BRIDGE_STALE
        t_back = t_fwd - 60.0
        self.assertEqual(daemon.poll_once(now=t_back), 0)
        self.assertEqual(daemon.handles["accel"].status, STATUS_STANDBY_BRIDGE_STALE)

        # Bridge re-anchors to stepped-back wall clock -> recovers to LIVE
        self._write_bridge_snapshot(self._valid_payload(t_back + 0.02))
        self.assertEqual(daemon.poll_once(now=t_back + 0.05), 4)
        self.assertEqual(daemon.handles["accel"].status, STATUS_LIVE)

    def test_malformed_oversized_and_non_regular_payloads_rejected(self) -> None:
        now = 1700000300.0
        os.makedirs(self.bridge_dir, exist_ok=True)
        bridge_path = os.path.join(self.bridge_dir, "sensor_bridge.json")
        backend = SensorBridgeBackend(bridge_dir=self.bridge_dir, stale_sec=5.0)

        # 1. Invalid JSON
        _write_file(bridge_path, "{bad json")
        snap = backend.read_snapshot(now=now)
        self.assertEqual(snap.status, STATUS_STANDBY_BRIDGE_INVALID)

        # 2. Non-object JSON root
        _write_file(bridge_path, "[1, 2, 3]")
        self.assertEqual(
            backend.read_snapshot(now=now).status, STATUS_STANDBY_BRIDGE_INVALID
        )

        # 3. Missing / boolean ts
        _write_file(bridge_path, json.dumps({"ts": True, "accel": None}))
        self.assertEqual(
            backend.read_snapshot(now=now).status, STATUS_STANDBY_BRIDGE_INVALID
        )

        # 4. Unit mismatch and invalid values (bool/negative pressure)
        bad_payload = self._valid_payload(now)
        bad_payload["accel"]["unit"] = "g"
        bad_payload["gyro"]["x"] = True
        bad_payload["mag"]["z"] = "nan"
        bad_payload["baro"]["pressure_hpa"] = -10.0
        _write_file(bridge_path, json.dumps(bad_payload))
        snap_bad = backend.read_snapshot(now=now)
        self.assertEqual(snap_bad.status, STATUS_STANDBY_BRIDGE_INVALID)
        for stype in ("accel", "gyro", "mag", "baro"):
            self.assertEqual(snap_bad.sensors[stype].status, STATUS_STANDBY_BRIDGE_INVALID)
            self.assertIsNone(snap_bad.sensors[stype].values)

        # 5. Oversized file (> 64 KiB)
        oversized = {"ts": now, "pad": "x" * (MAX_BRIDGE_FILE_BYTES + 128)}
        _write_file(bridge_path, json.dumps(oversized))
        snap_big = backend.read_snapshot(now=now)
        self.assertEqual(snap_big.status, STATUS_STANDBY_BRIDGE_INVALID)
        self.assertIn("too_large", snap_big.error or "")

        # 6. Empty file
        _write_file(bridge_path, "")
        self.assertEqual(
            backend.read_snapshot(now=now).status, STATUS_STANDBY_BRIDGE_INVALID
        )

        # 7. Non-regular file (FIFO) must not block and must return INVALID
        os.remove(bridge_path)
        os.mkfifo(bridge_path)
        snap_fifo = backend.read_snapshot(now=now)
        self.assertEqual(snap_fifo.status, STATUS_STANDBY_BRIDGE_INVALID)
        self.assertEqual(snap_fifo.error, "bridge_file_not_regular")

    def test_symlinks_rejected_with_o_nofollow_and_lstat(self) -> None:
        now = 1700000400.0
        os.makedirs(self.bridge_dir, exist_ok=True)
        real_file = os.path.join(self.tmpdir, "real_bridge.json")
        atomic_write_json(real_file, self._valid_payload(now))

        # Symlinked sensor_bridge.json -> rejected via O_NOFOLLOW
        sym_file = os.path.join(self.bridge_dir, "sensor_bridge.json")
        os.symlink(real_file, sym_file)
        backend = SensorBridgeBackend(bridge_dir=self.bridge_dir, stale_sec=5.0)
        snap = backend.read_snapshot(now=now)
        self.assertEqual(snap.status, STATUS_STANDBY_BRIDGE_INVALID)
        self.assertEqual(snap.error, "bridge_file_is_symlink")

        # Symlinked bridge directory -> rejected via lstat
        sym_dir = os.path.join(self.tmpdir, "sym_bridge_dir")
        os.symlink(self.bridge_dir, sym_dir)
        backend_sym_dir = SensorBridgeBackend(bridge_dir=sym_dir, stale_sec=5.0)
        snap_dir = backend_sym_dir.read_snapshot(now=now)
        self.assertEqual(snap_dir.status, STATUS_STANDBY_BRIDGE_INVALID)
        self.assertEqual(snap_dir.error, "bridge_dir_is_symlink")

    def test_probe_detects_both_sysfs_and_android_bridge_read_only(self) -> None:
        now = 1700000500.0
        self._write_bridge_snapshot(self._valid_payload(now, baro_hpa=None))

        # Unmounted /sys + active Android bridge -> bridge sensors READY, baro STANDBY_NO_HARDWARE
        report = run_probe(
            sys_root=self.sys_root,
            proc_root=self.proc_root,
            dev_root=self.dev_root,
            bridge_dir=self.bridge_dir,
            now=now,
        )
        self.assertFalse(report["sysfs"]["mounted"])
        self.assertEqual(report["android_bridge"]["status"], STATUS_LIVE)
        self.assertEqual(report["sensors"]["accel"]["status"], STATUS_READY)
        self.assertEqual(report["sensors"]["accel"]["source_kind"], "android_bridge")
        self.assertEqual(report["sensors"]["gyro"]["status"], STATUS_READY)
        self.assertEqual(report["sensors"]["mag"]["status"], STATUS_READY)
        self.assertEqual(report["sensors"]["baro"]["status"], STATUS_STANDBY_NO_HARDWARE)

        table = format_inventory_table(report)
        self.assertIn("android brg : LIVE", table)
        self.assertIn("android_bridge", table)

        # Mounted /sys with evdev accel + bridge providing gyro/mag -> hybrid detection
        os.makedirs(os.path.join(self.sys_root, "class", "sensors"), exist_ok=True)
        _write_file(
            os.path.join(self.proc_root, "mounts"),
            f"sysfs {self.sys_root} sysfs rw 0 0\n",
        )
        _write_file(
            os.path.join(self.proc_root, "bus", "input", "devices"),
            'N: Name="bmi160-accel"\nH: Handlers=event1\n\n',
        )
        hybrid = run_probe(
            sys_root=self.sys_root,
            proc_root=self.proc_root,
            dev_root=self.dev_root,
            bridge_dir=self.bridge_dir,
            now=now,
        )
        self.assertTrue(hybrid["sysfs"]["mounted"])
        self.assertEqual(hybrid["sensors"]["accel"]["source_kind"], "evdev")
        self.assertEqual(hybrid["sensors"]["gyro"]["source_kind"], "android_bridge")
        self.assertEqual(hybrid["sensors"]["mag"]["source_kind"], "android_bridge")

    def test_fusion_daemon_bridge_live_orientation_and_standby_transition(self) -> None:
        t0 = time.time()
        # Initial flat North snapshot in raw Android SensorManager frame
        self._write_bridge_snapshot(
            self._valid_payload(
                t0,
                accel=(0.0, 0.0, 9.81),
                gyro=(0.0, 0.0, 0.0),
                mag=(0.0, 25.0, -40.0),
                baro_hpa=1013.25,
            )
        )

        daemon = LabFusionDaemon(
            sys_root=self.sys_root,
            proc_root=self.proc_root,
            dev_root=self.dev_root,
            state_file=os.path.join(self.lab_dir, "sensor_state.json"),
            jsonl_file=os.path.join(self.lab_dir, "sensor_fusion.jsonl"),
            lock_file=os.path.join(self.lab_dir, "sensor_probe.lock"),
            bridge_dir=self.bridge_dir,
            bridge_stale_sec=2.0,
            backend_mode="auto",
        )
        daemon.rescan()
        n1 = daemon.poll_once(now=t0 + 0.05)
        self.assertEqual(n1, 4)
        snap1 = daemon.build_state_snapshot("RUNNING")
        self.assertEqual(snap1["sensors"]["accel"]["status"], STATUS_LIVE)
        self.assertEqual(snap1["sensors"]["accel"]["source_kind"], "android_bridge")
        self.assertEqual(
            snap1["android_bridge"]["coordinate_frame"],
            COORDINATE_FRAME_ANDROID_SENSOR_MANAGER,
        )
        self.assertEqual(
            snap1["android_bridge"]["mount_orientation"],
            DEFAULT_MOUNT_ORIENTATION,
        )
        self.assertAlmostEqual(snap1["orientation"]["gravity_mps2"], 9.81, places=2)
        self.assertAlmostEqual(snap1["orientation"]["heading_deg"], 0.0, places=1)
        self.assertAlmostEqual(snap1["barometer"]["pressure_hpa"], 1013.25, places=2)

        # Duplicate poll with same snapshot ts must not double-count samples
        n_dup = daemon.poll_once(now=t0 + 0.1)
        self.assertEqual(n_dup, 0)
        self.assertEqual(daemon.handles["accel"].sample_count, 1)

        # Tilted + rotated East snapshot (converted from body_flu to Android portrait: (-y_b, x_b, z_b))
        roll_rad = math.radians(20.0)
        pitch_rad = math.radians(-10.0)
        ax_b, ay_b, az_b = _rotate_body_vector(0.0, 0.0, 9.81, roll_rad, pitch_rad)
        mx_b, my_b, mz_b = _rotate_body_vector(0.0, 25.0, -40.0, roll_rad, pitch_rad)
        t1 = t0 + 0.2
        self._write_bridge_snapshot(
            self._valid_payload(
                t1,
                accel=(-ay_b, ax_b, az_b),
                gyro=(0.0, 0.0, -0.5),
                mag=(-my_b, mx_b, mz_b),
                baro_hpa=1012.05,
            )
        )
        n2 = daemon.poll_once(now=t1 + 0.05)
        self.assertEqual(n2, 4)
        snap2 = daemon.build_state_snapshot("RUNNING")
        self.assertNotAlmostEqual(snap2["orientation"]["roll_deg"], 0.0, places=2)
        self.assertGreater(snap2["orientation"]["heading_deg"], 1.0)
        self.assertGreater(snap2["barometer"]["altitude_delta_m"], 9.0)

        # Helper stops -> snapshot becomes stale -> clean STANDBY_BRIDGE_STALE transition
        n3 = daemon.poll_once(now=t1 + 10.0)
        self.assertEqual(n3, 0)
        snap3 = daemon.build_state_snapshot("RUNNING")
        self.assertEqual(snap3["android_bridge"]["status"], STATUS_STANDBY_BRIDGE_STALE)
        for stype in ("accel", "gyro", "mag", "baro"):
            self.assertEqual(snap3["sensors"][stype]["status"], STATUS_STANDBY_BRIDGE_STALE)

        # Helper resumes with fresh snapshot -> recovers cleanly to LIVE
        t2 = t1 + 10.5
        self._write_bridge_snapshot(self._valid_payload(t2))
        n4 = daemon.poll_once(now=t2 + 0.05)
        self.assertEqual(n4, 4)
        self.assertEqual(daemon.handles["accel"].status, STATUS_LIVE)

        # Bridge file removed -> clean STANDBY_BRIDGE_MISSING transition
        os.remove(os.path.join(self.bridge_dir, "sensor_bridge.json"))
        n5 = daemon.poll_once(now=t2 + 0.1)
        self.assertEqual(n5, 0)
        for stype in ("accel", "gyro", "mag", "baro"):
            self.assertEqual(daemon.handles[stype].status, STATUS_STANDBY_BRIDGE_MISSING)

    def test_android_helper_apk_layout_and_java_hardening_contract(self) -> None:
        helper_dir = os.path.join(
            REPO_ROOT, "deck", "lab", "sensor_probe", "android_helper"
        )
        manifest_path = os.path.join(helper_dir, "AndroidManifest.xml")
        strings_path = os.path.join(
            helper_dir, "src", "main", "res", "values", "strings.xml"
        )
        java_pkg_dir = os.path.join(
            helper_dir,
            "src",
            "main",
            "java",
            "com",
            "local",
            "sensorbridge",
        )
        java_path = os.path.join(java_pkg_dir, "SensorBridgeService.java")
        anchor_java_path = os.path.join(java_pkg_dir, "EventTimeAnchor.java")
        legacy_java_path = os.path.join(helper_dir, "SensorBridgeService.java")
        build_sh_path = os.path.join(helper_dir, "build.sh")
        ctl_sh_path = os.path.join(helper_dir, "sensor_bridge_ctl.sh")

        self.assertTrue(os.path.isfile(manifest_path))
        self.assertTrue(os.path.isfile(strings_path))
        self.assertTrue(os.path.isfile(java_path))
        self.assertTrue(os.path.isfile(anchor_java_path))
        self.assertFalse(
            os.path.exists(legacy_java_path),
            "Legacy root-level SensorBridgeService.java should be moved into src/main/java/",
        )
        self.assertTrue(os.path.isfile(build_sh_path))
        self.assertTrue(os.access(build_sh_path, os.X_OK), "build.sh must be executable")
        self.assertTrue(os.path.isfile(ctl_sh_path))

        with open(manifest_path, "r", encoding="utf-8") as fh:
            manifest = fh.read()
        self.assertIn('package="com.local.sensorbridge"', manifest)
        self.assertIn('android:name=".SensorBridgeService"', manifest)
        self.assertIn('android:exported="false"', manifest)
        self.assertNotIn('android:exported="true"', manifest)
        self.assertIn('android:label="@string/app_name"', manifest)
        self.assertNotIn("android.permission.INTERNET", manifest)

        with open(strings_path, "r", encoding="utf-8") as fh:
            strings_xml = fh.read()
        self.assertIn('<string name="app_name">', strings_xml)

        with open(build_sh_path, "r", encoding="utf-8") as fh:
            build_sh = fh.read()
        for token in ("aapt2", "javac", "d8", "zipalign", "apksigner"):
            self.assertIn(token, build_sh)
        # Persistent keystore contract: outside BUILD_DIR, conditional keytool, 0600 perms
        self.assertIn("KEYSTORE_PATH", build_sh)
        self.assertIn(".ghostdeck-sensor-bridge/debug.keystore", build_sh)
        self.assertNotIn('KEYSTORE="${BUILD_DIR}/debug.keystore"', build_sh)
        self.assertIn('if [ ! -f "$KEYSTORE" ]', build_sh)
        self.assertIn('chmod 0600 "$KEYSTORE"', build_sh)

        # Syntax check both shell scripts
        bash_check = subprocess.run(
            ["bash", "-n", build_sh_path],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(bash_check.returncode, 0, bash_check.stderr)
        sh_check = subprocess.run(
            ["sh", "-n", ctl_sh_path],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(sh_check.returncode, 0, sh_check.stderr)

        # Verify Java hardening requirements:
        # 1) unique temporary file + owner-only 0600 permissions before renameTo, startup temp cleanup
        # 2) no 20 Hz fsync (getFD().sync())
        # 3) rate-limited Log.w on IOException
        # 4) monotonic event.timestamp anchored via SystemClock.elapsedRealtimeNanos()
        # 5) onStartCommand() calls startForegroundIfSupported()
        # 6) wall-clock step & per-slot event drift re-anchoring (>0.5s), monotonic slot staleness, elapsed_realtime_ns
        with open(java_path, "r", encoding="utf-8") as fh:
            java_src = fh.read()
        with open(anchor_java_path, "r", encoding="utf-8") as fh:
            anchor_java_src = fh.read()
        self.assertNotIn("setReadable(true, false)", java_src)
        self.assertNotIn("String TEMP_FILENAME", java_src)
        self.assertNotIn("new File(dir, TEMP_FILENAME)", java_src)
        self.assertIn("File.createTempFile(", java_src)
        self.assertIn("Os.chmod(tmpFile.getPath(), 0600)", java_src)
        self.assertLess(
            java_src.index("Os.chmod(tmpFile.getPath(), 0600)"),
            java_src.index("tmpFile.renameTo(targetFile)"),
        )
        self.assertIn("cleanupStaleTempFiles()", java_src)
        self.assertNotIn("getFD().sync()", java_src)
        self.assertIn("android.util.Log", java_src)
        self.assertIn("Log.w(", java_src)
        self.assertIn("event.timestamp", java_src)
        self.assertIn("SystemClock.elapsedRealtimeNanos()", java_src)
        on_start_idx = java_src.index("public int onStartCommand(")
        on_bind_idx = java_src.index("public IBinder onBind(")
        self.assertIn("startForegroundIfSupported()", java_src[on_start_idx:on_bind_idx])
        self.assertIn("CLOCK_STEP_REANCHOR_THRESHOLD_S = 0.5", java_src)
        self.assertIn("EVENT_DRIFT_REANCHOR_THRESHOLD_S = 0.5", java_src)
        self.assertIn("EventTimeAnchor", java_src)
        self.assertNotIn("import android.", anchor_java_src)
        self.assertIn("Math.abs(", anchor_java_src)
        self.assertIn("slot.lastMonoNs", java_src)
        self.assertIn('root.put("elapsed_realtime_ns",', java_src)

        # If JDK + Android SDK platform jar are installed, verify Java 8 compilation
        javac = shutil.which("javac")
        sdk_root = (
            os.environ.get("ANDROID_HOME")
            or os.environ.get("ANDROID_SDK_ROOT")
            or "/opt/android-sdk"
        )
        platforms_dir = os.path.join(sdk_root, "platforms")
        android_jar = None
        if os.path.isdir(platforms_dir):
            candidates = sorted(
                d for d in os.listdir(platforms_dir) if d.startswith("android-")
            )
            if candidates:
                jar_path = os.path.join(platforms_dir, candidates[-1], "android.jar")
                if os.path.isfile(jar_path):
                    android_jar = jar_path
        if javac and android_jar:
            classes_dir = os.path.join(self.tmpdir, "sensorbridge_classes")
            os.makedirs(classes_dir, exist_ok=True)
            java_sources = sorted(
                os.path.join(java_pkg_dir, name)
                for name in os.listdir(java_pkg_dir)
                if name.endswith(".java")
            )
            self.assertGreaterEqual(len(java_sources), 2)
            proc = subprocess.run(
                [
                    javac,
                    "-source",
                    "1.8",
                    "-target",
                    "1.8",
                    "-Xlint:-options",
                    "-classpath",
                    android_jar,
                    "-d",
                    classes_dir,
                    *java_sources,
                ],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"javac failed:\n{proc.stderr}")

            # Verify build.sh persists and reuses keystore via KEYSTORE_PATH across rebuilds
            build_tools_dir = os.path.join(sdk_root, "build-tools")
            keytool = shutil.which("keytool")
            if keytool and os.path.isdir(build_tools_dir) and os.listdir(build_tools_dir):
                helper_copy = os.path.join(self.tmpdir, "android_helper_copy")
                shutil.copytree(
                    helper_dir,
                    helper_copy,
                    ignore=shutil.ignore_patterns("build"),
                )
                ks_path = os.path.join(self.tmpdir, "persisted_ks", "debug.keystore")
                build_env = os.environ.copy()
                build_env["ANDROID_HOME"] = sdk_root
                build_env["KEYSTORE_PATH"] = ks_path
                build_env["HOME"] = ""

                run1 = subprocess.run(
                    ["bash", os.path.join(helper_copy, "build.sh")],
                    capture_output=True,
                    text=True,
                    env=build_env,
                    timeout=60,
                    check=False,
                )
                self.assertEqual(run1.returncode, 0, f"build.sh run1 failed:\n{run1.stderr}")
                self.assertTrue(os.path.isfile(ks_path))
                self.assertEqual(os.stat(ks_path).st_mode & 0o777, 0o600)
                with open(ks_path, "rb") as fh:
                    ks_bytes_1 = fh.read()
                ks_ino_1 = os.stat(ks_path).st_ino

                run2 = subprocess.run(
                    ["bash", os.path.join(helper_copy, "build.sh")],
                    capture_output=True,
                    text=True,
                    env=build_env,
                    timeout=60,
                    check=False,
                )
                self.assertEqual(run2.returncode, 0, f"build.sh run2 failed:\n{run2.stderr}")
                with open(ks_path, "rb") as fh:
                    ks_bytes_2 = fh.read()
                self.assertEqual(ks_ino_1, os.stat(ks_path).st_ino)
                self.assertEqual(ks_bytes_1, ks_bytes_2)
                self.assertEqual(os.stat(ks_path).st_mode & 0o777, 0o600)

    def test_android_helper_event_time_anchor_reanchors_on_drift_and_preserves_staleness(
        self,
    ) -> None:
        javac = shutil.which("javac")
        java_bin = shutil.which("java")
        if not javac or not java_bin:
            self.skipTest("JDK (javac/java) not available")

        anchor_java_path = os.path.join(
            REPO_ROOT,
            "deck",
            "lab",
            "sensor_probe",
            "android_helper",
            "src",
            "main",
            "java",
            "com",
            "local",
            "sensorbridge",
            "EventTimeAnchor.java",
        )
        harness_dir = os.path.join(self.tmpdir, "anchor_harness")
        classes_dir = os.path.join(harness_dir, "classes")
        os.makedirs(classes_dir, exist_ok=True)
        harness_src_path = os.path.join(harness_dir, "EventTimeAnchorHarness.java")

        harness_code = r"""
import com.local.sensorbridge.EventTimeAnchor;
import java.util.Locale;

public final class EventTimeAnchorHarness {
    private static void emit(String name, double snapTs, double sensorTs) {
        System.out.printf(Locale.US, "%s %.6f %.6f%n", name, snapTs, sensorTs);
    }

    public static void main(String[] args) {
        final long SEC = 1_000_000_000L;
        final double W0 = 1700000000.0;

        // 1) Live deltas: preserve sub-0.5s hardware timestamp delta despite handler jitter
        EventTimeAnchor live = new EventTimeAnchor(0.5, 0.5);
        double live0 = live.eventTimestampToWallSec("accel", 100 * SEC, 100 * SEC, W0);
        double live1 = live.eventTimestampToWallSec(
                "accel", 100 * SEC + 20_000_000L, 100 * SEC + 35_000_000L, W0 + 0.035);
        double liveZero = live.eventTimestampToWallSec(
                "accel", 0L, 100 * SEC + 50_000_000L, W0 + 0.050);
        double liveNeg = live.eventTimestampToWallSec(
                "accel", -5000L, 100 * SEC + 60_000_000L, W0 + 0.060);
        double live2 = live.eventTimestampToWallSec(
                "accel", 100 * SEC + 70_000_000L, 100 * SEC + 70_000_000L, W0 + 0.070);
        emit("live_0", W0, live0);
        emit("live_1", W0 + 0.035, live1);
        emit("live_zero", W0 + 0.050, liveZero);
        emit("live_neg", W0 + 0.060, liveNeg);
        emit("live_2", W0 + 0.070, live2);

        // 2) Cached first event (1.5s old): first live event re-anchors instead of future skew
        EventTimeAnchor cached = new EventTimeAnchor(0.5, 0.5);
        double cachedFirst = cached.eventTimestampToWallSec(
                "accel", 98_500_000_000L, 100 * SEC, W0);
        double cachedLive = cached.eventTimestampToWallSec(
                "accel", 100_050_000_000L, 100_050_000_000L, W0 + 0.05);
        double cachedNext = cached.eventTimestampToWallSec(
                "accel", 100_100_000_000L, 100_100_000_000L, W0 + 0.10);
        emit("cached_first", W0, cachedFirst);
        emit("cached_live", W0 + 0.05, cachedLive);
        emit("cached_next", W0 + 0.10, cachedNext);

        // 3) Deep-sleep suspend wakeup (10s suspend where event.timestamp pauses)
        EventTimeAnchor suspend = new EventTimeAnchor(0.5, 0.5);
        suspend.eventTimestampToWallSec("gyro", 100 * SEC, 100 * SEC, W0);
        double afterWake = suspend.eventTimestampToWallSec(
                "gyro", 100_050_000_000L, 110_050_000_000L, W0 + 10.05);
        double afterWakeNext = suspend.eventTimestampToWallSec(
                "gyro", 100_100_000_000L, 110_100_000_000L, W0 + 10.10);
        emit("suspend_wake", W0 + 10.05, afterWake);
        emit("suspend_next", W0 + 10.10, afterWakeNext);

        // 4) Wall-clock step forward (+4.0s) and backward (-3.0s) resets all four slots
        EventTimeAnchor step = new EventTimeAnchor(0.5, 0.5);
        String[] slots = new String[] {"accel", "gyro", "mag", "baro"};
        for (int i = 0; i < slots.length; i++) {
            step.eventTimestampToWallSec(slots[i], (100 + i * 10) * SEC, 100 * SEC, W0);
        }
        double stepFwdSnap = step.currentAnchoredWallSec(101 * SEC, W0 + 5.0);
        for (int i = 0; i < slots.length; i++) {
            double ts = step.eventTimestampToWallSec(
                    slots[i], (101 + i * 10) * SEC, 101 * SEC, W0 + 5.0);
            emit("step_fwd_" + slots[i], stepFwdSnap, ts);
        }
        double stepBackSnap = step.currentAnchoredWallSec(102 * SEC, W0 + 2.0);
        for (int i = 0; i < slots.length; i++) {
            double ts = step.eventTimestampToWallSec(
                    slots[i], (102 + i * 10) * SEC, 102 * SEC, W0 + 2.0);
            emit("step_back_" + slots[i], stepBackSnap, ts);
        }

        // 5) Multi-sensor isolation: independent clock domains and isolated drift re-anchoring
        EventTimeAnchor multi = new EventTimeAnchor(0.5, 0.5);
        multi.eventTimestampToWallSec("accel", 100 * SEC, 100 * SEC, W0);
        multi.eventTimestampToWallSec("mag", 5 * SEC, 100 * SEC, W0);
        // Mag drifts by 8s; accel only has 10ms handler jitter and should keep its exact +20ms delta
        double multiMagDrifted = multi.eventTimestampToWallSec(
                "mag", 5_020_000_000L, 108_020_000_000L, W0 + 8.02);
        double multiAccelUnchanged = multi.eventTimestampToWallSec(
                "accel", 108_020_000_000L, 108_030_000_000L, W0 + 8.03);
        emit("multi_mag_drifted", W0 + 8.02, multiMagDrifted);
        emit("multi_accel_isolated", W0 + 8.03, multiAccelUnchanged);

        // 6) Halted sensor: accel stops firing at W0 while snapshot advances 6.0s
        EventTimeAnchor halted = new EventTimeAnchor(0.5, 0.5);
        double haltedAccelTs = halted.eventTimestampToWallSec("accel", 100 * SEC, 100 * SEC, W0);
        double haltedGyroLive = halted.eventTimestampToWallSec(
                "gyro", 106 * SEC, 106 * SEC, W0 + 6.0);
        double haltedSnap = halted.currentAnchoredWallSec(106 * SEC, W0 + 6.0);
        emit("halted_accel", haltedSnap, haltedAccelTs);
        emit("halted_gyro", haltedSnap, haltedGyroLive);
    }
}
"""
        _write_file(harness_src_path, harness_code)

        compile_proc = subprocess.run(
            [
                javac,
                "-source",
                "1.8",
                "-target",
                "1.8",
                "-Xlint:-options",
                "-d",
                classes_dir,
                anchor_java_path,
                harness_src_path,
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(compile_proc.returncode, 0, f"javac failed:\n{compile_proc.stderr}")

        run_proc = subprocess.run(
            [java_bin, "-cp", classes_dir, "EventTimeAnchorHarness"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(run_proc.returncode, 0, f"java harness failed:\n{run_proc.stderr}")

        results = {}
        for line in run_proc.stdout.strip().splitlines():
            name, snap_str, sensor_str = line.split()
            results[name] = (float(snap_str), float(sensor_str))

        backend = SensorBridgeBackend(bridge_dir=self.bridge_dir, stale_sec=5.0)
        w0 = 1700000000.0

        # 1) Live deltas & non-positive event.timestamp fallback
        self.assertAlmostEqual(results["live_0"][1], w0, places=6)
        self.assertAlmostEqual(results["live_1"][1], w0 + 0.020, places=6)
        self.assertAlmostEqual(results["live_zero"][1], w0 + 0.050, places=6)
        self.assertAlmostEqual(results["live_neg"][1], w0 + 0.060, places=6)
        self.assertAlmostEqual(results["live_2"][1], w0 + 0.070, places=6)

        payload_live = self._valid_payload(results["live_2"][0])
        payload_live["accel"]["ts"] = results["live_2"][1]
        self._write_bridge_snapshot(payload_live)
        snap_live = backend.read_snapshot(now=results["live_2"][0])
        self.assertEqual(snap_live.status, STATUS_LIVE)
        self.assertEqual(snap_live.sensors["accel"].status, STATUS_LIVE)

        # 2) Cached first event recovers on first live event without future skew
        for key in ("cached_first", "cached_live", "cached_next"):
            snap_ts, accel_ts = results[key]
            self.assertAlmostEqual(accel_ts, snap_ts, places=6)
            payload = self._valid_payload(snap_ts)
            payload["accel"]["ts"] = accel_ts
            self._write_bridge_snapshot(payload)
            snap = backend.read_snapshot(now=snap_ts)
            self.assertEqual(snap.status, STATUS_LIVE)
            self.assertEqual(snap.sensors["accel"].status, STATUS_LIVE)
            self.assertIsNone(snap.sensors["accel"].error)

        # 3) Deep-sleep suspend wakeup recovers automatically
        for key in ("suspend_wake", "suspend_next"):
            snap_ts, gyro_ts = results[key]
            self.assertAlmostEqual(gyro_ts, snap_ts, places=6)
            payload = self._valid_payload(snap_ts)
            payload["gyro"]["ts"] = gyro_ts
            self._write_bridge_snapshot(payload)
            snap = backend.read_snapshot(now=snap_ts)
            self.assertEqual(snap.status, STATUS_LIVE)
            self.assertEqual(snap.sensors["gyro"].status, STATUS_LIVE)
            self.assertIsNone(snap.sensors["gyro"].error)

        # 4) Forward and backward wall-clock steps reset all four slots
        for prefix in ("step_fwd_", "step_back_"):
            snap_ts = results[f"{prefix}accel"][0]
            payload = self._valid_payload(snap_ts)
            for stype in ("accel", "gyro", "mag", "baro"):
                slot_snap_ts, slot_ts = results[f"{prefix}{stype}"]
                self.assertAlmostEqual(slot_ts, slot_snap_ts, places=6)
                payload[stype]["ts"] = slot_ts
            self._write_bridge_snapshot(payload)
            snap = backend.read_snapshot(now=snap_ts)
            self.assertEqual(snap.status, STATUS_LIVE)
            for stype in ("accel", "gyro", "mag", "baro"):
                self.assertEqual(snap.sensors[stype].status, STATUS_LIVE)

        # 5) Multi-sensor isolation: mag re-anchors while accel preserves its exact delta
        mag_snap_ts, mag_ts = results["multi_mag_drifted"]
        accel_snap_ts, accel_ts = results["multi_accel_isolated"]
        self.assertAlmostEqual(mag_ts, mag_snap_ts, places=6)
        self.assertAlmostEqual(accel_ts, w0 + 8.020, places=6)
        payload_multi = self._valid_payload(accel_snap_ts)
        payload_multi["mag"]["ts"] = mag_ts
        payload_multi["accel"]["ts"] = accel_ts
        self._write_bridge_snapshot(payload_multi)
        snap_multi = backend.read_snapshot(now=accel_snap_ts)
        self.assertEqual(snap_multi.status, STATUS_LIVE)
        self.assertEqual(snap_multi.sensors["mag"].status, STATUS_LIVE)
        self.assertEqual(snap_multi.sensors["accel"].status, STATUS_LIVE)

        # 6) Halted sensor still reports STANDBY_BRIDGE_STALE after 5.0s
        halted_snap_ts, halted_accel_ts = results["halted_accel"]
        _, halted_gyro_ts = results["halted_gyro"]
        payload_halted = self._valid_payload(halted_snap_ts)
        payload_halted["accel"]["ts"] = halted_accel_ts
        payload_halted["accel"]["stale"] = False
        payload_halted["gyro"]["ts"] = halted_gyro_ts
        self._write_bridge_snapshot(payload_halted)
        snap_partial = backend.read_snapshot(now=halted_snap_ts)
        self.assertEqual(snap_partial.status, STATUS_LIVE)
        self.assertEqual(snap_partial.sensors["accel"].status, STATUS_STANDBY_BRIDGE_STALE)
        self.assertEqual(snap_partial.sensors["accel"].error, "sensor_sample_stale")
        self.assertEqual(snap_partial.sensors["gyro"].status, STATUS_LIVE)

        payload_all_halted = self._valid_payload(halted_snap_ts)
        for stype in ("accel", "gyro", "mag", "baro"):
            payload_all_halted[stype]["ts"] = halted_accel_ts
            payload_all_halted[stype]["stale"] = False
        self._write_bridge_snapshot(payload_all_halted)
        snap_all_halted = backend.read_snapshot(now=halted_snap_ts)
        self.assertEqual(snap_all_halted.status, STATUS_STANDBY_BRIDGE_STALE)
        self.assertEqual(snap_all_halted.error, "all_bridge_sensors_stale")

    def test_sensor_bridge_ctl_mount_ownership_and_symlink_guards(self) -> None:
        ctl_sh_path = os.path.join(
            REPO_ROOT,
            "deck",
            "lab",
            "sensor_probe",
            "android_helper",
            "sensor_bridge_ctl.sh",
        )
        mock_bin = os.path.join(self.tmpdir, "mock_bin")
        os.makedirs(mock_bin, exist_ok=True)
        call_log = os.path.join(self.tmpdir, "calls.log")
        uid_map = os.path.join(self.tmpdir, "uid_map.txt")
        proc_mounts = os.path.join(self.tmpdir, "proc_mounts")
        _write_file(proc_mounts, "")

        # Mock stat: reads "<path> <uid> <gid>" lines from UID_MAP
        stat_mock = os.path.join(mock_bin, "stat")
        _write_file(
            stat_mock,
            "#!/bin/sh\n"
            'fmt="$2"\n'
            'path="$3"\n'
            'while read -r p u g; do\n'
            '  if [ "$p" = "$path" ]; then\n'
            '    if [ "$fmt" = "%u" ]; then printf "%s\\n" "$u"; exit 0; fi\n'
            '    if [ "$fmt" = "%g" ]; then printf "%s\\n" "$g"; exit 0; fi\n'
            '  fi\n'
            'done < "$UID_MAP"\n'
            'exit 1\n',
        )
        os.chmod(stat_mock, 0o755)

        chown_mock = os.path.join(mock_bin, "chown")
        _write_file(
            chown_mock,
            "#!/bin/sh\n"
            'printf "chown %s\\n" "$*" >> "$CALL_LOG"\n'
            "exit 0\n",
        )
        os.chmod(chown_mock, 0o755)

        mount_mock = os.path.join(mock_bin, "mount")
        _write_file(
            mount_mock,
            "#!/bin/sh\n"
            'printf "mount %s\\n" "$*" >> "$CALL_LOG"\n'
            "exit 0\n",
        )
        os.chmod(mount_mock, 0o755)

        def run_ctl(
            pkg_dir: str,
            dst_dir: str,
            src_dir: str | None = None,
            uid_entries: list[tuple[str, int, int]] | None = None,
        ) -> tuple[subprocess.CompletedProcess[str], list[str]]:
            _write_file(call_log, "")
            _write_file(
                uid_map,
                "".join(f"{p} {u} {g}\n" for p, u, g in (uid_entries or [])),
            )
            env = os.environ.copy()
            env["PATH"] = f"{mock_bin}:{env.get('PATH', '/usr/bin:/bin')}"
            env["CALL_LOG"] = call_log
            env["UID_MAP"] = uid_map
            env["BRIDGE_PKG_DIR"] = pkg_dir
            env["BRIDGE_DST"] = dst_dir
            env["PROC_MOUNTS"] = proc_mounts
            if src_dir is not None:
                env["BRIDGE_SRC"] = src_dir
            else:
                env.pop("BRIDGE_SRC", None)
            proc = subprocess.run(
                ["sh", ctl_sh_path, "mount"],
                capture_output=True,
                text=True,
                env=env,
                timeout=10,
                check=False,
            )
            with open(call_log, "r", encoding="utf-8") as fh:
                calls = [line.strip() for line in fh if line.strip()]
            return proc, calls

        dst_dir = os.path.join(self.tmpdir, "chroot_dst")

        # 1) Missing package dir -> refused
        missing_pkg = os.path.join(self.tmpdir, "missing_pkg")
        proc, calls = run_ctl(missing_pkg, dst_dir)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("does not exist", proc.stderr)
        self.assertEqual(calls, [])

        # 2) Symlink package dir -> refused
        real_pkg = os.path.join(self.tmpdir, "real_pkg")
        os.makedirs(real_pkg, exist_ok=True)
        sym_pkg = os.path.join(self.tmpdir, "sym_pkg")
        os.symlink(real_pkg, sym_pkg)
        proc, calls = run_ctl(sym_pkg, dst_dir, uid_entries=[(sym_pkg, 10123, 10123)])
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("symlink", proc.stderr)
        self.assertEqual(calls, [])

        # 3) Root-owned (uid 0) package dir -> refused without creating files/ or mounting
        root_pkg = os.path.join(self.tmpdir, "root_pkg")
        os.makedirs(root_pkg, exist_ok=True)
        proc, calls = run_ctl(root_pkg, dst_dir, uid_entries=[(root_pkg, 0, 0)])
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("uid 0", proc.stderr)
        self.assertFalse(os.path.exists(os.path.join(root_pkg, "files")))
        self.assertEqual(calls, [])

        # 4) Fresh install (non-zero package UID/GID, files/ does not exist yet)
        fresh_pkg = os.path.join(self.tmpdir, "fresh_pkg")
        os.makedirs(fresh_pkg, exist_ok=True)
        fresh_files = os.path.join(fresh_pkg, "files")
        proc, calls = run_ctl(fresh_pkg, dst_dir, uid_entries=[(fresh_pkg, 10123, 10123)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(os.path.isdir(fresh_files))
        self.assertEqual(os.stat(fresh_files).st_mode & 0o777, 0o700)
        self.assertEqual(
            calls,
            [
                f"chown -h 10123:10123 {fresh_files}",
                f"mount -o bind {fresh_files} {dst_dir}",
            ],
        )

        # 5) Existing root-owned 0755 files/ -> repaired via chown -h before chmod 700 and bind-mount
        repair_pkg = os.path.join(self.tmpdir, "repair_pkg")
        repair_files = os.path.join(repair_pkg, "files")
        os.makedirs(repair_files, exist_ok=True)
        os.chmod(repair_files, 0o755)
        proc, calls = run_ctl(
            repair_pkg,
            dst_dir,
            uid_entries=[(repair_pkg, 10200, 10200), (repair_files, 0, 0)],
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(os.stat(repair_files).st_mode & 0o777, 0o700)
        self.assertEqual(
            calls,
            [
                f"chown -h 10200:10200 {repair_files}",
                f"mount -o bind {repair_files} {dst_dir}",
            ],
        )

    def test_staggered_bridge_startup_race_auto_mode_with_sysfs_mounted(self) -> None:
        # Simulate TB-X704V chroot with /sys mounted (boot/99-deck.sh) and CONFIG_IIO=n
        os.makedirs(os.path.join(self.sys_root, "class", "sensors"), exist_ok=True)
        _write_file(
            os.path.join(self.proc_root, "mounts"),
            f"sysfs {self.sys_root} sysfs rw 0 0\n",
        )

        # Snapshot 1: accel arrived first; gyro, mag, and baro are still null
        t0 = time.time()
        snap1_payload = self._valid_payload(t0, baro_hpa=None)
        snap1_payload["gyro"] = None
        snap1_payload["mag"] = None
        self._write_bridge_snapshot(snap1_payload)

        # probe_hardware in default auto mode must still bind null bridge sensors
        # to android_bridge while keeping their ZERO-MOCK STANDBY_NO_HARDWARE status
        inv = probe_hardware(
            sys_root=self.sys_root,
            proc_root=self.proc_root,
            dev_root=self.dev_root,
            bridge_dir=self.bridge_dir,
            backend_mode="auto",
            now=t0 + 0.01,
        )
        self.assertTrue(inv.sysfs.mounted)
        self.assertEqual(inv.sensors["accel"].source_kind, "android_bridge")
        self.assertEqual(inv.sensors["accel"].status, STATUS_READY)
        for stype in ("gyro", "mag", "baro"):
            self.assertEqual(inv.sensors[stype].source_kind, "android_bridge")
            self.assertEqual(inv.sensors[stype].status, STATUS_STANDBY_NO_HARDWARE)

        # Run LabFusionDaemon in default auto mode; 50 ms later emit Snapshot 2
        # with accel, gyro, mag, and baro all LIVE
        state_file = os.path.join(self.lab_dir, "sensor_state.json")
        daemon = LabFusionDaemon(
            sys_root=self.sys_root,
            proc_root=self.proc_root,
            dev_root=self.dev_root,
            state_file=state_file,
            jsonl_file=os.path.join(self.lab_dir, "sensor_fusion.jsonl"),
            lock_file=os.path.join(self.lab_dir, "sensor_probe.lock"),
            bridge_dir=self.bridge_dir,
            bridge_stale_sec=5.0,
            backend_mode="auto",
            poll_interval_s=0.01,
            emit_interval_s=0.02,
            rescan_interval_s=0.5,
        )

        def emit_second_snapshot() -> None:
            time.sleep(0.05)
            self._write_bridge_snapshot(
                self._valid_payload(
                    time.time(),
                    accel=(0.0, 0.0, 9.81),
                    gyro=(0.01, -0.02, 0.03),
                    mag=(25.0, 0.0, -40.0),
                    baro_hpa=1013.25,
                )
            )

        writer_thread = threading.Thread(target=emit_second_snapshot, daemon=True)
        writer_thread.start()
        rc = daemon.run(duration_s=0.3, install_signals=False)
        writer_thread.join(timeout=2.0)
        self.assertEqual(rc, 0)

        for stype in ("accel", "gyro", "mag", "baro"):
            self.assertEqual(daemon.handles[stype].desc.source_kind, "android_bridge")
            self.assertEqual(daemon.handles[stype].status, STATUS_LIVE)
            self.assertGreaterEqual(daemon.handles[stype].sample_count, 1)

        with open(state_file, "r", encoding="utf-8") as fh:
            final_state = json.load(fh)
        self.assertIsNotNone(final_state["orientation"]["roll_deg"])
        self.assertIsNotNone(final_state["orientation"]["pitch_deg"])
        self.assertIsNotNone(final_state["orientation"]["heading_deg"])
        self.assertAlmostEqual(
            final_state["barometer"]["pressure_hpa"], 1013.25, places=2
        )

    def test_daemon_run_continues_rescanning_while_any_sensor_is_standby(self) -> None:
        # /sys mounted with a live IIO accel node, while Android bridge does not exist yet.
        # accel goes LIVE immediately; gyro/mag start as source_kind="none" STANDBY.
        iio_dev = os.path.join(self.sys_root, "bus", "iio", "devices", "iio:device0")
        _write_file(os.path.join(iio_dev, "name"), "bmi160-accel\n")
        _write_file(os.path.join(iio_dev, "in_accel_x_raw"), "0\n")
        _write_file(os.path.join(iio_dev, "in_accel_y_raw"), "0\n")
        _write_file(os.path.join(iio_dev, "in_accel_z_raw"), "9810\n")
        _write_file(os.path.join(iio_dev, "in_accel_scale"), "0.001\n")
        _write_file(
            os.path.join(self.proc_root, "mounts"),
            f"sysfs {self.sys_root} sysfs rw 0 0\n",
        )

        daemon = LabFusionDaemon(
            sys_root=self.sys_root,
            proc_root=self.proc_root,
            dev_root=self.dev_root,
            state_file=os.path.join(self.lab_dir, "sensor_state.json"),
            jsonl_file=os.path.join(self.lab_dir, "sensor_fusion.jsonl"),
            lock_file=os.path.join(self.lab_dir, "sensor_probe.lock"),
            bridge_dir=self.bridge_dir,
            bridge_stale_sec=5.0,
            backend_mode="auto",
            poll_interval_s=0.01,
            emit_interval_s=0.05,
            rescan_interval_s=0.5,
        )

        def start_bridge_late() -> None:
            time.sleep(0.12)
            self._write_bridge_snapshot(self._valid_payload(time.time(), baro_hpa=None))

        thread = threading.Thread(target=start_bridge_late, daemon=True)
        thread.start()
        rc = daemon.run(duration_s=0.75, install_signals=False)
        thread.join(timeout=2.0)
        self.assertEqual(rc, 0)

        self.assertGreaterEqual(daemon._rescan_count, 2)
        self.assertEqual(daemon.handles["accel"].desc.source_kind, "iio")
        self.assertEqual(daemon.handles["accel"].status, STATUS_LIVE)
        self.assertEqual(daemon.handles["gyro"].desc.source_kind, "android_bridge")
        self.assertEqual(daemon.handles["gyro"].status, STATUS_LIVE)
        self.assertEqual(daemon.handles["mag"].desc.source_kind, "android_bridge")
        self.assertEqual(daemon.handles["mag"].status, STATUS_LIVE)
        self.assertEqual(daemon.handles["baro"].status, STATUS_STANDBY_NO_HARDWARE)

    def _make_bridge_daemon(
        self, *, mount_orientation: str | None = None
    ) -> LabFusionDaemon:
        daemon = LabFusionDaemon(
            sys_root=self.sys_root,
            proc_root=self.proc_root,
            dev_root=self.dev_root,
            state_file=os.path.join(self.lab_dir, "sensor_state.json"),
            jsonl_file=os.path.join(self.lab_dir, "sensor_fusion.jsonl"),
            lock_file=os.path.join(self.lab_dir, "sensor_probe.lock"),
            bridge_dir=self.bridge_dir,
            bridge_stale_sec=5.0,
            backend_mode="bridge",
            mount_orientation=mount_orientation,
        )
        daemon.rescan()
        return daemon

    def test_remap_vector_right_handed_all_orientations_and_body_flu(self) -> None:
        v = (2.0, 3.0, 5.0)
        expected = {
            "portrait": (3.0, -2.0, 5.0),
            "landscape": (2.0, 3.0, 5.0),
            "portrait_inverted": (-3.0, 2.0, 5.0),
            "landscape_inverted": (-2.0, -3.0, 5.0),
        }
        for orientation, exp in expected.items():
            self.assertEqual(
                remap_vector_to_body_frame(
                    *v,
                    coordinate_frame=COORDINATE_FRAME_ANDROID_SENSOR_MANAGER,
                    mount_orientation=orientation,
                ),
                exp,
                msg=orientation,
            )
            # Verify determinant == +1 via right-handed basis cross product: (R*ex) x (R*ey) == R*ez
            ex = remap_vector_to_body_frame(1.0, 0.0, 0.0, mount_orientation=orientation)
            ey = remap_vector_to_body_frame(0.0, 1.0, 0.0, mount_orientation=orientation)
            ez = remap_vector_to_body_frame(0.0, 0.0, 1.0, mount_orientation=orientation)
            cross = (
                ex[1] * ey[2] - ex[2] * ey[1],
                ex[2] * ey[0] - ex[0] * ey[2],
                ex[0] * ey[1] - ex[1] * ey[0],
            )
            self.assertEqual(cross, ez, msg=f"not right-handed for {orientation}")

            # body_flu bypasses Android remap for any mount_orientation
            self.assertEqual(
                remap_vector_to_body_frame(
                    *v,
                    coordinate_frame=COORDINATE_FRAME_BODY_FLU,
                    mount_orientation=orientation,
                ),
                v,
                msg=f"body_flu should pass through for {orientation}",
            )

        with self.assertRaises(ValueError):
            remap_vector_to_body_frame(1.0, 2.0, 3.0, coordinate_frame="ned")
        with self.assertRaises(ValueError):
            remap_vector_to_body_frame(1.0, 2.0, 3.0, mount_orientation="upside_down")

    def test_coordinate_frame_metadata_validation_and_defaults(self) -> None:
        now = 1700001000.0
        backend = SensorBridgeBackend(bridge_dir=self.bridge_dir, stale_sec=5.0)

        # Missing coordinate_frame defaults to android_sensor_manager
        self._write_bridge_snapshot(self._valid_payload(now))
        snap_default = backend.read_snapshot(now=now + 0.05)
        self.assertEqual(snap_default.status, STATUS_LIVE)
        self.assertEqual(
            snap_default.coordinate_frame, COORDINATE_FRAME_ANDROID_SENSOR_MANAGER
        )
        self.assertEqual(
            snap_default.to_dict()["coordinate_frame"],
            COORDINATE_FRAME_ANDROID_SENSOR_MANAGER,
        )

        # Explicit valid coordinate_frame values (including whitespace/case normalization)
        for raw_frame, expected_frame in (
            ("android_sensor_manager", COORDINATE_FRAME_ANDROID_SENSOR_MANAGER),
            ("  BODY_FLU ", COORDINATE_FRAME_BODY_FLU),
        ):
            self._write_bridge_snapshot(
                self._valid_payload(now, coordinate_frame=raw_frame)
            )
            snap = backend.read_snapshot(now=now + 0.05)
            self.assertEqual(snap.status, STATUS_LIVE, msg=raw_frame)
            self.assertEqual(snap.coordinate_frame, expected_frame, msg=raw_frame)

        # Invalid or non-string coordinate_frame values yield STATUS_STANDBY_BRIDGE_INVALID
        for bad_frame in ("", "ned", "enu", None, 123, True, ["body_flu"], {"a": 1}):
            self._write_bridge_snapshot(
                self._valid_payload(now, coordinate_frame=bad_frame)
            )
            snap_bad = backend.read_snapshot(now=now + 0.05)
            self.assertEqual(
                snap_bad.status, STATUS_STANDBY_BRIDGE_INVALID, msg=repr(bad_frame)
            )
            self.assertIn("invalid_coordinate_frame", snap_bad.error or "")
            for stype in ("accel", "gyro", "mag", "baro"):
                self.assertEqual(
                    snap_bad.sensors[stype].status, STATUS_STANDBY_BRIDGE_INVALID
                )
                self.assertIsNone(snap_bad.sensors[stype].values)

    def test_poll_bridge_portrait_cardinal_headings(self) -> None:
        base_ts = 1700002000.0
        cardinals = (
            ("North", (0.0, 25.0, -40.0), 0.0),
            ("East", (-25.0, 0.0, -40.0), 90.0),
            ("South", (0.0, -25.0, -40.0), 180.0),
            ("West", (25.0, 0.0, -40.0), 270.0),
        )
        for label, android_mag, expected_hdg in cardinals:
            self._write_bridge_snapshot(
                self._valid_payload(
                    base_ts,
                    accel=(0.0, 0.0, 9.81),
                    gyro=(0.0, 0.0, 0.0),
                    mag=android_mag,
                )
            )
            daemon = self._make_bridge_daemon()
            self.assertEqual(daemon._poll_bridge(now=base_ts + 0.05), 4)
            snap = daemon.build_state_snapshot("RUNNING")
            self.assertAlmostEqual(
                snap["orientation"]["heading_deg"],
                expected_hdg,
                places=1,
                msg=f"{label}: expected {expected_hdg}",
            )
            self.assertAlmostEqual(snap["orientation"]["pitch_deg"], 0.0, places=1)
            self.assertAlmostEqual(snap["orientation"]["roll_deg"], 0.0, places=1)

    def test_poll_bridge_portrait_static_pitch_and_roll_tilts(self) -> None:
        base_ts = 1700003000.0

        # 30 deg nose-down Android accel (0, -4.9033, 8.4928) -> pitch ~ +30.0, roll ~ 0.0
        self._write_bridge_snapshot(
            self._valid_payload(base_ts, accel=(0.0, -4.9033, 8.4928))
        )
        daemon_pitch = self._make_bridge_daemon()
        daemon_pitch._poll_bridge(now=base_ts + 0.05)
        ori_pitch = daemon_pitch.build_state_snapshot("RUNNING")["orientation"]
        self.assertAlmostEqual(ori_pitch["pitch_deg"], 30.0, delta=0.1)
        self.assertAlmostEqual(ori_pitch["roll_deg"], 0.0, delta=0.1)

        # 30 deg right-side roll Android accel (-4.9033, 0, 8.4928) -> roll ~ +30.0, pitch ~ 0.0
        self._write_bridge_snapshot(
            self._valid_payload(base_ts, accel=(-4.9033, 0.0, 8.4928))
        )
        daemon_roll = self._make_bridge_daemon()
        daemon_roll._poll_bridge(now=base_ts + 0.05)
        ori_roll = daemon_roll.build_state_snapshot("RUNNING")["orientation"]
        self.assertAlmostEqual(ori_roll["roll_deg"], 30.0, delta=0.1)
        self.assertAlmostEqual(ori_roll["pitch_deg"], 0.0, delta=0.1)

    def test_poll_bridge_portrait_gyro_axis_integration_without_cross_leakage(self) -> None:
        t0 = 1700004000.0
        dt = 0.2

        # 1. Pure pitch-down Android gyro (-0.5, 0, 0) rad/s -> +pitch, 0 roll
        self._write_bridge_snapshot(
            self._valid_payload(t0, accel=(0.0, 0.0, 9.81), gyro=(-0.5, 0.0, 0.0))
        )
        daemon_pitch = self._make_bridge_daemon()
        daemon_pitch.fusion.alpha = 1.0  # pure gyro integration after initial accel lock
        daemon_pitch._poll_bridge(now=t0 + 0.01)

        self._write_bridge_snapshot(
            self._valid_payload(t0 + dt, accel=(0.0, 0.0, 9.81), gyro=(-0.5, 0.0, 0.0))
        )
        daemon_pitch._poll_bridge(now=t0 + dt + 0.01)
        ori_p = daemon_pitch.build_state_snapshot("RUNNING")["orientation"]
        expected_deg = math.degrees(0.5 * dt)
        self.assertAlmostEqual(ori_p["pitch_deg"], expected_deg, delta=0.05)
        self.assertAlmostEqual(ori_p["roll_deg"], 0.0, delta=0.05)

        # 2. Pure roll-right Android gyro (0, 0.5, 0) rad/s -> +roll, 0 pitch
        self._write_bridge_snapshot(
            self._valid_payload(t0, accel=(0.0, 0.0, 9.81), gyro=(0.0, 0.5, 0.0))
        )
        daemon_roll = self._make_bridge_daemon()
        daemon_roll.fusion.alpha = 1.0
        daemon_roll._poll_bridge(now=t0 + 0.01)

        self._write_bridge_snapshot(
            self._valid_payload(t0 + dt, accel=(0.0, 0.0, 9.81), gyro=(0.0, 0.5, 0.0))
        )
        daemon_roll._poll_bridge(now=t0 + dt + 0.01)
        ori_r = daemon_roll.build_state_snapshot("RUNNING")["orientation"]
        self.assertAlmostEqual(ori_r["roll_deg"], expected_deg, delta=0.05)
        self.assertAlmostEqual(ori_r["pitch_deg"], 0.0, delta=0.05)

    def test_poll_bridge_all_four_mounting_orientations_and_env_cli_config(self) -> None:
        base_ts = 1700005000.0
        # For each orientation, feed the Android vector corresponding to North (heading=0 deg)
        # and verify baro remains untouched and android_bridge records active frame metadata.
        north_android_mag = {
            "portrait": (0.0, 25.0, -40.0),
            "landscape": (25.0, 0.0, -40.0),
            "portrait_inverted": (0.0, -25.0, -40.0),
            "landscape_inverted": (-25.0, 0.0, -40.0),
        }
        for orientation in VALID_MOUNT_ORIENTATIONS:
            self._write_bridge_snapshot(
                self._valid_payload(
                    base_ts,
                    accel=(0.0, 0.0, 9.81),
                    mag=north_android_mag[orientation],
                    baro_hpa=1012.75,
                )
            )
            daemon = self._make_bridge_daemon(mount_orientation=orientation)
            daemon._poll_bridge(now=base_ts + 0.05)
            snap = daemon.build_state_snapshot("RUNNING")
            self.assertAlmostEqual(
                snap["orientation"]["heading_deg"], 0.0, places=1, msg=orientation
            )
            self.assertAlmostEqual(
                snap["barometer"]["pressure_hpa"], 1012.75, places=2, msg=orientation
            )
            self.assertEqual(
                snap["android_bridge"]["coordinate_frame"],
                COORDINATE_FRAME_ANDROID_SENSOR_MANAGER,
            )
            self.assertEqual(snap["android_bridge"]["mount_orientation"], orientation)

        # Environment variable configuration
        self.assertEqual(
            get_mount_orientation({ENV_MOUNT_ORIENTATION: "landscape_inverted"}),
            "landscape_inverted",
        )
        self.assertEqual(get_mount_orientation({}), DEFAULT_MOUNT_ORIENTATION)
        with self.assertRaises(ValueError):
            get_mount_orientation({ENV_MOUNT_ORIENTATION: "invalid_mount"})

        with mock.patch.dict(os.environ, {ENV_MOUNT_ORIENTATION: "landscape"}):
            daemon_env = self._make_bridge_daemon(mount_orientation=None)
            self.assertEqual(daemon_env.mount_orientation, "landscape")

        # CLI --mount-orientation argument parsing
        parsed = build_arg_parser().parse_args(["--mount-orientation", "portrait_inverted"])
        self.assertEqual(parsed.mount_orientation, "portrait_inverted")

        # End-to-end main() with --mount-orientation landscape
        self._write_bridge_snapshot(
            self._valid_payload(
                time.time(),
                accel=(0.0, 0.0, 9.81),
                mag=(25.0, 0.0, -40.0),
            )
        )
        cli_state = os.path.join(self.lab_dir, "cli_state.json")
        cli_jsonl = os.path.join(self.lab_dir, "cli_fusion.jsonl")
        cli_lock = os.path.join(self.lab_dir, "cli.lock")
        rc = fusion_daemon_main(
            [
                "--sys-root",
                self.sys_root,
                "--proc-root",
                self.proc_root,
                "--dev-root",
                self.dev_root,
                "--bridge-dir",
                self.bridge_dir,
                "--backend",
                "bridge",
                "--mount-orientation",
                "landscape",
                "--state-file",
                cli_state,
                "--jsonl-file",
                cli_jsonl,
                "--lock-file",
                cli_lock,
                "--poll-interval",
                "0.01",
                "--emit-interval",
                "0.02",
                "--duration",
                "0.05",
            ]
        )
        self.assertEqual(rc, 0)
        with open(cli_state, "r", encoding="utf-8") as handle:
            st = json.load(handle)
        self.assertEqual(st["android_bridge"]["mount_orientation"], "landscape")
        self.assertAlmostEqual(st["orientation"]["heading_deg"], 0.0, places=1)

    def test_poll_bridge_body_flu_passthrough_and_invalid_frame_standby(self) -> None:
        base_ts = 1700006000.0
        # Pre-remapped body_flu vectors: North mag = (25, 0, -40), 30 deg nose-down = (-4.9033, 0, 8.4928)
        self._write_bridge_snapshot(
            self._valid_payload(
                base_ts,
                accel=(-4.9033, 0.0, 8.4928),
                gyro=(0.0, 0.0, 0.0),
                mag=(25.0, 0.0, -40.0),
                coordinate_frame=COORDINATE_FRAME_BODY_FLU,
            )
        )
        # Even with portrait_inverted configured, body_flu must NOT be double-rotated
        daemon = self._make_bridge_daemon(mount_orientation="portrait_inverted")
        self.assertEqual(daemon._poll_bridge(now=base_ts + 0.05), 4)
        snap = daemon.build_state_snapshot("RUNNING")
        self.assertEqual(
            snap["android_bridge"]["coordinate_frame"], COORDINATE_FRAME_BODY_FLU
        )
        self.assertEqual(
            snap["android_bridge"]["mount_orientation"], "portrait_inverted"
        )
        self.assertAlmostEqual(snap["orientation"]["pitch_deg"], 30.0, delta=0.1)
        self.assertAlmostEqual(snap["orientation"]["roll_deg"], 0.0, delta=0.1)
        self.assertAlmostEqual(snap["orientation"]["heading_deg"], 0.0, delta=0.5)

        # Invalid coordinate_frame transitions bridge handles to STANDBY_BRIDGE_INVALID
        self._write_bridge_snapshot(
            self._valid_payload(base_ts + 1.0, coordinate_frame="unknown_frame")
        )
        self.assertEqual(daemon._poll_bridge(now=base_ts + 1.05), 0)
        snap_inv = daemon.build_state_snapshot("RUNNING")
        self.assertEqual(
            snap_inv["android_bridge"]["status"], STATUS_STANDBY_BRIDGE_INVALID
        )
        for stype in ("accel", "gyro", "mag", "baro"):
            self.assertEqual(
                snap_inv["sensors"][stype]["status"], STATUS_STANDBY_BRIDGE_INVALID
            )

    def test_bridge_top_level_status_allowlist(self) -> None:
        now = 1700007000.0
        backend = SensorBridgeBackend(bridge_dir=self.bridge_dir, stale_sec=5.0)

        # Allowed LIVE variants: omitted, None, explicit "LIVE", mixed-case/padded " live "
        for allowed_status in (..., None, "LIVE", " live "):
            payload = self._valid_payload(now - 0.1)
            if allowed_status is ...:
                payload.pop("status", None)
            else:
                payload["status"] = allowed_status
            self._write_bridge_snapshot(payload)
            snap = backend.read_snapshot(now=now)
            self.assertEqual(
                snap.status,
                STATUS_LIVE,
                f"expected LIVE for top-level status={allowed_status!r}",
            )
            self.assertIsNone(snap.error)
            for stype in ("accel", "gyro", "mag", "baro"):
                self.assertEqual(snap.sensors[stype].status, STATUS_LIVE)

        # STANDBY* variants propagate cleanly
        payload_standby = self._valid_payload(now - 0.1)
        payload_standby["status"] = " standby_paused "
        payload_standby["error"] = "helper_paused"
        self._write_bridge_snapshot(payload_standby)
        snap_standby = backend.read_snapshot(now=now)
        self.assertEqual(snap_standby.status, "STANDBY_PAUSED")
        self.assertEqual(snap_standby.error, "helper_paused")
        for stype in ("accel", "gyro", "mag", "baro"):
            self.assertEqual(snap_standby.sensors[stype].status, "STANDBY_PAUSED")
            self.assertIsNone(snap_standby.sensors[stype].values)

        # Unknown string statuses fail closed to STANDBY_BRIDGE_INVALID
        for bad_str in ("ERROR", "FAILED", "STOPPED", "INITIALIZING", "MOCK", "unreliable"):
            payload = self._valid_payload(now - 0.1)
            payload["status"] = bad_str
            self._write_bridge_snapshot(payload)
            snap = backend.read_snapshot(now=now)
            self.assertEqual(
                snap.status,
                STATUS_STANDBY_BRIDGE_INVALID,
                f"expected STANDBY_BRIDGE_INVALID for top-level status={bad_str!r}",
            )
            self.assertEqual(snap.error, f"unexpected_status:{bad_str.strip().upper()}")
            for stype in ("accel", "gyro", "mag", "baro"):
                self.assertEqual(snap.sensors[stype].status, STATUS_STANDBY_BRIDGE_INVALID)
                self.assertIsNone(snap.sensors[stype].values)

        # Blank strings and non-string statuses fail closed with invalid_status
        for invalid_val in ("", "   ", True, False, 0, 42, ["LIVE"], {"status": "LIVE"}):
            payload = self._valid_payload(now - 0.1)
            payload["status"] = invalid_val
            self._write_bridge_snapshot(payload)
            snap = backend.read_snapshot(now=now)
            self.assertEqual(
                snap.status,
                STATUS_STANDBY_BRIDGE_INVALID,
                f"expected STANDBY_BRIDGE_INVALID for top-level status={invalid_val!r}",
            )
            self.assertEqual(snap.error, "invalid_status")
            for stype in ("accel", "gyro", "mag", "baro"):
                self.assertEqual(snap.sensors[stype].status, STATUS_STANDBY_BRIDGE_INVALID)
                self.assertIsNone(snap.sensors[stype].values)

    def test_bridge_per_sensor_status_allowlist(self) -> None:
        now = 1700007500.0
        backend = SensorBridgeBackend(bridge_dir=self.bridge_dir, stale_sec=5.0)

        # Allowed per-sensor LIVE variants: omitted, None, "LIVE", " live "
        payload_ok = self._valid_payload(now - 0.1)
        payload_ok["accel"].pop("status", None)
        payload_ok["gyro"]["status"] = None
        payload_ok["mag"]["status"] = "LIVE"
        payload_ok["baro"]["status"] = " live "
        self._write_bridge_snapshot(payload_ok)
        snap_ok = backend.read_snapshot(now=now)
        self.assertEqual(snap_ok.status, STATUS_LIVE)
        for stype in ("accel", "gyro", "mag", "baro"):
            self.assertEqual(snap_ok.sensors[stype].status, STATUS_LIVE)
            self.assertIsNotNone(snap_ok.sensors[stype].values)

        # Single sensor with STANDBY* propagates while siblings remain LIVE
        payload_stby = self._valid_payload(now - 0.1)
        payload_stby["mag"]["status"] = "STANDBY_NO_HARDWARE"
        self._write_bridge_snapshot(payload_stby)
        snap_stby = backend.read_snapshot(now=now)
        self.assertEqual(snap_stby.status, STATUS_LIVE)
        self.assertEqual(snap_stby.sensors["mag"].status, "STANDBY_NO_HARDWARE")
        self.assertIsNone(snap_stby.sensors["mag"].values)
        for sibling in ("accel", "gyro", "baro"):
            self.assertEqual(snap_stby.sensors[sibling].status, STATUS_LIVE)

        # Single sensor with unknown string status becomes STANDBY_BRIDGE_INVALID while siblings remain LIVE
        for bad_str in ("ERROR", "FAILED", "STOPPED", "INITIALIZING", "MOCK"):
            payload = self._valid_payload(now - 0.1)
            payload["mag"]["status"] = bad_str
            self._write_bridge_snapshot(payload)
            snap = backend.read_snapshot(now=now)
            self.assertEqual(snap.status, STATUS_LIVE)
            self.assertEqual(
                snap.sensors["mag"].status,
                STATUS_STANDBY_BRIDGE_INVALID,
                f"expected STANDBY_BRIDGE_INVALID for mag status={bad_str!r}",
            )
            self.assertEqual(snap.sensors["mag"].error, f"unexpected_status:{bad_str}")
            self.assertIsNone(snap.sensors["mag"].values)
            for sibling in ("accel", "gyro", "baro"):
                self.assertEqual(snap.sensors[sibling].status, STATUS_LIVE)
                self.assertIsNotNone(snap.sensors[sibling].values)

        # Blank and non-string per-sensor statuses fail closed with invalid_status
        for invalid_val in ("", "   ", True, False, 0, 99, [], {}):
            payload = self._valid_payload(now - 0.1)
            payload["baro"]["status"] = invalid_val
            self._write_bridge_snapshot(payload)
            snap = backend.read_snapshot(now=now)
            self.assertEqual(snap.status, STATUS_LIVE)
            self.assertEqual(
                snap.sensors["baro"].status,
                STATUS_STANDBY_BRIDGE_INVALID,
                f"expected STANDBY_BRIDGE_INVALID for baro status={invalid_val!r}",
            )
            self.assertEqual(snap.sensors["baro"].error, "invalid_status")
            self.assertIsNone(snap.sensors["baro"].values)
            for sibling in ("accel", "gyro", "mag"):
                self.assertEqual(snap.sensors[sibling].status, STATUS_LIVE)

        # When all sensors report unknown/invalid status, overall snapshot is STANDBY_BRIDGE_INVALID
        payload_all_bad = self._valid_payload(now - 0.1)
        payload_all_bad["accel"]["status"] = "ERROR"
        payload_all_bad["gyro"]["status"] = "MOCK"
        payload_all_bad["mag"]["status"] = ""
        payload_all_bad["baro"]["status"] = 123
        self._write_bridge_snapshot(payload_all_bad)
        snap_all_bad = backend.read_snapshot(now=now)
        self.assertEqual(snap_all_bad.status, STATUS_STANDBY_BRIDGE_INVALID)
        for stype in ("accel", "gyro", "mag", "baro"):
            self.assertEqual(snap_all_bad.sensors[stype].status, STATUS_STANDBY_BRIDGE_INVALID)
            self.assertIsNone(snap_all_bad.sensors[stype].values)


class TestIioFloatValidationAndDaemonTeardown(unittest.TestCase):
    """Regression tests for non-finite IIO floats, --scale validation, and daemon teardown."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="test_sensor_probe_iio_nan_")
        self.sys_root = os.path.join(self.tmpdir, "sys")
        self.proc_root = os.path.join(self.tmpdir, "proc")
        self.dev_root = os.path.join(self.tmpdir, "dev")
        self.bridge_dir = os.path.join(self.tmpdir, "bridge")
        os.makedirs(os.path.join(self.sys_root, "class", "sensors"), exist_ok=True)
        os.makedirs(self.proc_root, exist_ok=True)
        os.makedirs(self.dev_root, exist_ok=True)
        _write_file(
            os.path.join(self.proc_root, "mounts"),
            f"proc /proc proc rw 0 0\nsysfs {self.sys_root} sysfs rw 0 0\n",
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_read_float_and_iio_discovery_reject_non_finite(self) -> None:
        val_path = os.path.join(self.tmpdir, "val")
        for bad in ("nan\n", "NaN\n", "inf\n", "-inf\n", "+Infinity\n", "not-a-float\n", ""):
            _write_file(val_path, bad)
            self.assertIsNone(_read_float(val_path), f"expected None for {bad!r}")

        _write_file(val_path, "3.25 extra\n")
        self.assertAlmostEqual(_read_float(val_path), 3.25)

        # Non-finite scale and offset in sysfs IIO discovery fall back safely
        accel_dir = os.path.join(self.sys_root, "bus", "iio", "devices", "iio:device0")
        _write_file(os.path.join(accel_dir, "name"), "bmi160_accel\n")
        _write_file(os.path.join(accel_dir, "in_accel_x_raw"), "0\n")
        _write_file(os.path.join(accel_dir, "in_accel_y_raw"), "0\n")
        _write_file(os.path.join(accel_dir, "in_accel_z_raw"), "9.81\n")
        _write_file(os.path.join(accel_dir, "in_accel_scale"), "inf\n")
        _write_file(os.path.join(accel_dir, "in_accel_offset"), "nan\n")

        baro_dir = os.path.join(self.sys_root, "bus", "iio", "devices", "iio:device1")
        _write_file(os.path.join(baro_dir, "name"), "bmp280\n")
        _write_file(os.path.join(baro_dir, "in_pressure_raw"), "101.3\n")
        _write_file(os.path.join(baro_dir, "in_pressure_scale"), "nan\n")
        _write_file(os.path.join(baro_dir, "in_pressure_offset"), "-inf\n")

        inv = probe_hardware(
            sys_root=self.sys_root,
            proc_root=self.proc_root,
            dev_root=self.dev_root,
            bridge_dir=self.bridge_dir,
        )
        self.assertEqual(inv.sensors["accel"].scale, 1.0)
        self.assertEqual(inv.sensors["accel"].scale_source, "iio_default")
        self.assertEqual(inv.sensors["accel"].offset, 0.0)
        self.assertEqual(inv.sensors["baro"].scale, 10.0)
        self.assertEqual(inv.sensors["baro"].scale_source, "iio_default")
        self.assertEqual(inv.sensors["baro"].offset, 0.0)

    def test_read_iio_sample_rejects_non_finite_and_overflow(self) -> None:
        accel_dir = os.path.join(self.sys_root, "bus", "iio", "devices", "iio:device0")
        _write_file(os.path.join(accel_dir, "name"), "bmi160_accel\n")
        _write_file(os.path.join(accel_dir, "in_accel_x_raw"), "1.0\n")
        _write_file(os.path.join(accel_dir, "in_accel_y_raw"), "2.0\n")
        _write_file(os.path.join(accel_dir, "in_accel_z_raw"), "3.0\n")
        _write_file(os.path.join(accel_dir, "in_accel_scale"), "10.0\n")

        baro_in_dir = os.path.join(self.sys_root, "bus", "iio", "devices", "iio:device1")
        _write_file(os.path.join(baro_in_dir, "name"), "bmp280\n")
        _write_file(os.path.join(baro_in_dir, "in_pressure_input"), "101.3\n")

        inv = probe_hardware(
            sys_root=self.sys_root,
            proc_root=self.proc_root,
            dev_root=self.dev_root,
            bridge_dir=self.bridge_dir,
        )
        accel_desc = inv.sensors["accel"]
        baro_desc = inv.sensors["baro"]

        for bad in ("nan\n", "inf\n", "-inf\n"):
            _write_file(os.path.join(accel_dir, "in_accel_z_raw"), bad)
            with self.assertRaises(OSError):
                read_iio_sample(accel_desc)

            _write_file(os.path.join(baro_in_dir, "in_pressure_input"), bad)
            with self.assertRaises(OSError):
                read_iio_sample(baro_desc)

        # Overflow during scaling (finite raw * finite scale -> inf) must raise OSError
        _write_file(os.path.join(accel_dir, "in_accel_z_raw"), "1e308\n")
        with self.assertRaises(OSError):
            read_iio_sample(accel_desc)

        _write_file(os.path.join(baro_in_dir, "in_pressure_input"), "1e308\n")
        with self.assertRaises(OSError):
            read_iio_sample(baro_desc)

        # Scalar raw_path overflow check
        os.unlink(os.path.join(baro_in_dir, "in_pressure_input"))
        _write_file(os.path.join(baro_in_dir, "in_pressure_raw"), "1e308\n")
        _write_file(os.path.join(baro_in_dir, "in_pressure_scale"), "1.0\n")
        inv_raw = probe_hardware(
            sys_root=self.sys_root,
            proc_root=self.proc_root,
            dev_root=self.dev_root,
            bridge_dir=self.bridge_dir,
        )
        with self.assertRaises(OSError):
            read_iio_sample(inv_raw.sensors["baro"])

    def test_scale_overrides_reject_non_finite(self) -> None:
        for bad in ("accel=nan", "accel=inf", "accel=-inf", "gyro=NaN", "baro=abc"):
            with self.assertRaises(argparse.ArgumentTypeError):
                _parse_scale_overrides([bad])

        parsed = _parse_scale_overrides(["accel=0.00980665", "baro=10.0"])
        self.assertAlmostEqual(parsed["accel"], 0.00980665)
        self.assertAlmostEqual(parsed["baro"], 10.0)

        for bad_val in (float("nan"), float("inf"), float("-inf"), True, "nan", "abc"):
            with self.assertRaises(ValueError):
                LabFusionDaemon(
                    sys_root=self.sys_root,
                    proc_root=self.proc_root,
                    dev_root=self.dev_root,
                    bridge_dir=self.bridge_dir,
                    state_file=os.path.join(self.tmpdir, "state.json"),
                    jsonl_file=os.path.join(self.tmpdir, "fusion.jsonl"),
                    lock_file=os.path.join(self.tmpdir, "probe.lock"),
                    scale_overrides={"accel": bad_val},  # type: ignore[dict-item]
                )

    def test_daemon_run_handles_iio_nan_gracefully_and_keeps_sibling_live(self) -> None:
        accel_dir = os.path.join(self.sys_root, "bus", "iio", "devices", "iio:device0")
        _write_file(os.path.join(accel_dir, "name"), "bmi160_accel\n")
        _write_file(os.path.join(accel_dir, "in_accel_x_raw"), "0\n")
        _write_file(os.path.join(accel_dir, "in_accel_y_raw"), "0\n")
        _write_file(os.path.join(accel_dir, "in_accel_z_raw"), "nan\n")
        _write_file(os.path.join(accel_dir, "in_accel_scale"), "0.00980665\n")

        baro_dir = os.path.join(self.sys_root, "bus", "iio", "devices", "iio:device1")
        _write_file(os.path.join(baro_dir, "name"), "bmp280\n")
        _write_file(os.path.join(baro_dir, "in_pressure_input"), "101.325\n")

        state_file = os.path.join(self.tmpdir, "sensor_state.json")
        jsonl_file = os.path.join(self.tmpdir, "sensor_fusion.jsonl")
        lock_file = os.path.join(self.tmpdir, "sensor_probe.lock")

        daemon = LabFusionDaemon(
            sys_root=self.sys_root,
            proc_root=self.proc_root,
            dev_root=self.dev_root,
            bridge_dir=self.bridge_dir,
            state_file=state_file,
            jsonl_file=jsonl_file,
            lock_file=lock_file,
            poll_interval_s=0.01,
            emit_interval_s=0.02,
            rescan_interval_s=0.5,
            backend_mode="sysfs",
        )
        rc = daemon.run(duration_s=0.08, install_signals=False)
        self.assertEqual(rc, 0)
        self.assertFalse(is_lock_held(lock_file))

        with open(state_file, "r", encoding="utf-8") as handle:
            state = json.load(handle)
        self.assertEqual(state["daemon_status"], STATUS_STOPPED)
        self.assertEqual(state["sensors"]["accel"]["status"], STATUS_STANDBY_READ_ERROR)
        self.assertEqual(state["sensors"]["baro"]["status"], STATUS_LIVE)
        self.assertAlmostEqual(
            state["sensors"]["baro"]["last_sample"]["pressure_hpa"], 1013.25, places=2
        )

        records = load_jsonl(jsonl_file)
        record_types = [r.get("type") for r in records]
        self.assertIn("init", record_types)
        self.assertIn("shutdown", record_types)

    def test_daemon_teardown_releases_lock_and_logs_shutdown_on_state_value_error(
        self,
    ) -> None:
        state_file = os.path.join(self.tmpdir, "sensor_state.json")
        jsonl_file = os.path.join(self.tmpdir, "sensor_fusion.jsonl")
        lock_file = os.path.join(self.tmpdir, "sensor_probe.lock")

        daemon = LabFusionDaemon(
            sys_root=self.sys_root,
            proc_root=self.proc_root,
            dev_root=self.dev_root,
            bridge_dir=self.bridge_dir,
            state_file=state_file,
            jsonl_file=jsonl_file,
            lock_file=lock_file,
            poll_interval_s=0.01,
            emit_interval_s=0.02,
            rescan_interval_s=0.5,
            backend_mode="sysfs",
        )

        real_atomic_write = atomic_write_json

        def failing_on_stopped(path: str, payload: dict) -> None:
            if payload.get("daemon_status") == STATUS_STOPPED:
                raise ValueError("Out of range float values are not JSON compliant")
            real_atomic_write(path, payload)

        orig_sigint = signal.getsignal(signal.SIGINT)
        orig_sigterm = signal.getsignal(signal.SIGTERM)
        with mock.patch(
            "deck.lab.sensor_probe.fusion_daemon.atomic_write_json",
            side_effect=failing_on_stopped,
        ):
            rc = daemon.run(duration_s=0.05, install_signals=True)

        self.assertEqual(rc, 0)
        self.assertFalse(is_lock_held(lock_file))
        self.assertIs(signal.getsignal(signal.SIGINT), orig_sigint)
        self.assertIs(signal.getsignal(signal.SIGTERM), orig_sigterm)

        records = load_jsonl(jsonl_file)
        self.assertIn("shutdown", [r.get("type") for r in records])


class TestSharedNumericValidation(unittest.TestCase):
    """Unit tests for deck/lab/validation.py stdlib-only helpers."""

    def test_parse_finite_float_strict_and_allow_str(self) -> None:
        self.assertEqual(parse_finite_float(0), 0.0)
        self.assertAlmostEqual(parse_finite_float(-3.25), -3.25)
        for bad in (None, True, False, float("nan"), float("inf"), float("-inf"), "1.5", "nan", object()):
            self.assertIsNone(parse_finite_float(bad), f"expected None for {bad!r}")

        self.assertAlmostEqual(parse_finite_float("1.5", allow_str=True), 1.5)
        for bad in (None, True, False, float("nan"), float("inf"), float("-inf"), "nan", "inf", "abc"):
            self.assertIsNone(
                parse_finite_float(bad, allow_str=True),
                f"expected None (allow_str=True) for {bad!r}",
            )

    def test_parse_non_negative_float_strict_and_allow_str(self) -> None:
        self.assertEqual(parse_non_negative_float(0), 0.0)
        self.assertEqual(parse_non_negative_float(-0.0), 0.0)
        self.assertFalse(math.copysign(1.0, parse_non_negative_float(-0.0)) < 0.0)
        self.assertAlmostEqual(parse_non_negative_float(3.25), 3.25)
        for bad in (None, True, False, -0.001, -3.25, float("nan"), float("inf"), float("-inf"), "1.5", "nan", object()):
            self.assertIsNone(parse_non_negative_float(bad), f"expected None for {bad!r}")

        self.assertEqual(parse_non_negative_float("0", allow_str=True), 0.0)
        self.assertAlmostEqual(parse_non_negative_float("1.5", allow_str=True), 1.5)
        for bad in (None, True, False, -1.0, "-0.1", float("nan"), float("inf"), float("-inf"), "nan", "inf", "abc"):
            self.assertIsNone(
                parse_non_negative_float(bad, allow_str=True),
                f"expected None (allow_str=True) for {bad!r}",
            )

    def test_require_float_helpers(self) -> None:
        self.assertAlmostEqual(require_finite_float(-12.5, "decl"), -12.5)
        self.assertAlmostEqual(require_finite_float("2.5", "decl"), 2.5)
        for bad in (float("nan"), float("inf"), float("-inf"), True, False, None, "nan", "inf", "abc"):
            with self.assertRaises(ValueError):
                require_finite_float(bad, "param")

        self.assertAlmostEqual(require_positive_float(0.01, "dt"), 0.01)
        for bad in (0.0, -0.0, -1.0, float("nan"), float("inf"), float("-inf"), True, False):
            with self.assertRaises(ValueError):
                require_positive_float(bad, "dt")

        self.assertEqual(require_non_negative_float(0.0, "skew"), 0.0)
        self.assertAlmostEqual(require_non_negative_float(1.25, "skew"), 1.25)
        for bad in (-0.01, float("nan"), float("inf"), float("-inf"), True, False):
            with self.assertRaises(ValueError):
                require_non_negative_float(bad, "skew")

    def test_require_bounded_float_and_require_int(self) -> None:
        self.assertEqual(
            require_bounded_float(-5.0, "alpha", min_value=0.0, max_value=1.0, clamp=True),
            0.0,
        )
        self.assertEqual(
            require_bounded_float(5.0, "alpha", min_value=0.0, max_value=1.0, clamp=True),
            1.0,
        )
        with self.assertRaises(ValueError):
            require_bounded_float(1.5, "alpha", min_value=0.0, max_value=1.0, clamp=False)
        for bad in (float("nan"), float("inf"), float("-inf"), True, False):
            with self.assertRaises(ValueError):
                require_bounded_float(bad, "alpha", min_value=0.0, max_value=1.0, clamp=True)

        self.assertEqual(require_int(100, "max_bytes", min_value=256, max_value=1024, clamp=True), 256)
        self.assertEqual(require_int(4096, "max_bytes", min_value=256, max_value=1024, clamp=True), 1024)
        self.assertEqual(require_int("512", "max_bytes", min_value=256, max_value=1024), 512)
        for bad in (True, False, 1.5, float("nan"), float("inf"), float("-inf"), None, "abc"):
            with self.assertRaises(ValueError):
                require_int(bad, "max_bytes", min_value=256, max_value=1024, clamp=True)

    def test_argparse_converters(self) -> None:
        self.assertAlmostEqual(argparse_finite_float("-10.5"), -10.5)
        self.assertAlmostEqual(argparse_positive_float("0.5"), 0.5)
        self.assertEqual(argparse_non_negative_float("0"), 0.0)
        bounded = argparse_bounded_float(min_value=0.0, max_value=1.0, name="alpha")
        self.assertAlmostEqual(bounded("0.75"), 0.75)

        for bad in ("nan", "NaN", "inf", "-inf", "+Infinity", "abc"):
            with self.assertRaises(argparse.ArgumentTypeError):
                argparse_finite_float(bad)
            with self.assertRaises(argparse.ArgumentTypeError):
                argparse_positive_float(bad)
            with self.assertRaises(argparse.ArgumentTypeError):
                argparse_non_negative_float(bad)
            with self.assertRaises(argparse.ArgumentTypeError):
                bounded(bad)

        for non_pos in ("0", "-0.1"):
            with self.assertRaises(argparse.ArgumentTypeError):
                argparse_positive_float(non_pos)
        with self.assertRaises(argparse.ArgumentTypeError):
            argparse_non_negative_float("-0.01")
        with self.assertRaises(argparse.ArgumentTypeError):
            bounded("1.5")


class TestSensorProbeNumericBoundaryValidation(unittest.TestCase):
    """Regression tests for non-finite, bool, and shutdown-fallback boundaries."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_sensor_boundary_")
        self.sys_root = os.path.join(self.tmpdir, "sys")
        self.proc_root = os.path.join(self.tmpdir, "proc")
        self.dev_root = os.path.join(self.tmpdir, "dev")
        self.bridge_dir = os.path.join(self.tmpdir, "bridge")
        os.makedirs(os.path.join(self.sys_root, "class", "sensors"), exist_ok=True)
        os.makedirs(self.proc_root, exist_ok=True)
        os.makedirs(self.dev_root, exist_ok=True)
        os.makedirs(self.bridge_dir, exist_ok=True)
        _write_file(
            os.path.join(self.proc_root, "mounts"),
            f"proc /proc proc rw 0 0\nsysfs {self.sys_root} sysfs rw 0 0\n",
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _valid_bridge_payload(self, ts: float) -> dict:
        return {
            "ts": ts,
            "status": STATUS_LIVE,
            "source": "android_sensor_manager",
            "coordinate_frame": COORDINATE_FRAME_BODY_FLU,
            "accel": {"x": 0.0, "y": 0.0, "z": 9.81, "ts": ts, "unit": "m/s^2"},
            "gyro": {"x": 0.0, "y": 0.0, "z": 0.0, "ts": ts, "unit": "rad/s"},
            "mag": {"x": 25.0, "y": 0.0, "z": -40.0, "ts": ts, "unit": "uT"},
            "baro": {"pressure_hpa": 1013.25, "ts": ts, "unit": "hPa"},
        }

    def test_complementary_filter_rejects_non_finite_bool_and_non_positive_max_dt(self) -> None:
        bad_values = (float("nan"), float("inf"), float("-inf"), True, False)
        for bad in bad_values:
            with self.assertRaises(ValueError):
                Complementary9DOFFilter(alpha=bad)  # type: ignore[arg-type]
            with self.assertRaises(ValueError):
                Complementary9DOFFilter(mag_alpha=bad)  # type: ignore[arg-type]
            with self.assertRaises(ValueError):
                Complementary9DOFFilter(max_dt=bad)  # type: ignore[arg-type]
            with self.assertRaises(ValueError):
                Complementary9DOFFilter(declination_deg=bad)  # type: ignore[arg-type]

        for non_pos in (0.0, -0.0, -0.5):
            with self.assertRaises(ValueError):
                Complementary9DOFFilter(max_dt=non_pos)

        # Valid finite out-of-range weights preserve [0.0, 1.0] clamping
        flt = Complementary9DOFFilter(alpha=2.5, mag_alpha=-0.25, max_dt=0.5, declination_deg=-12.5)
        self.assertEqual(flt.alpha, 1.0)
        self.assertEqual(flt.mag_alpha, 0.0)
        self.assertEqual(flt.max_dt, 0.5)
        self.assertAlmostEqual(flt.declination_deg, -12.5)

        # Gyro stall gating still rejects large dt jumps and heading stays finite
        flt.update_accel(0.0, 0.0, 9.81)
        flt.update_mag(25.0, 0.0, -40.0)
        flt.update_gyro(0.0, 0.0, 0.0, 100.0)
        flt.update_gyro(1.0, 0.0, 0.0, 110.0)  # dt = 10.0 > max_dt (0.5) -> gated
        snap = flt.snapshot()
        self.assertAlmostEqual(snap.roll_deg, 0.0, places=3)
        self.assertIsNotNone(snap.heading_deg)
        self.assertTrue(math.isfinite(snap.heading_deg))

    def test_sensor_bridge_backend_rejects_non_finite_and_bool_and_fails_closed(self) -> None:
        bad_values = (float("nan"), float("inf"), float("-inf"), True, False)
        for bad in bad_values:
            with self.assertRaises(ValueError):
                SensorBridgeBackend(bridge_dir=self.bridge_dir, stale_sec=bad)  # type: ignore[arg-type]
            with self.assertRaises(ValueError):
                SensorBridgeBackend(bridge_dir=self.bridge_dir, future_skew_sec=bad)  # type: ignore[arg-type]
            with self.assertRaises(ValueError):
                SensorBridgeBackend(bridge_dir=self.bridge_dir, max_file_bytes=bad)  # type: ignore[arg-type]

        with self.assertRaises(ValueError):
            SensorBridgeBackend(bridge_dir=self.bridge_dir, max_file_bytes=1024.5)  # type: ignore[arg-type]

        # Valid finite clamping floors preserved
        clamped = SensorBridgeBackend(
            bridge_dir=self.bridge_dir,
            stale_sec=0.01,
            future_skew_sec=-5.0,
            max_file_bytes=64,
        )
        self.assertEqual(clamped.stale_sec, 0.1)
        self.assertEqual(clamped.future_skew_sec, 0.0)
        self.assertEqual(clamped.max_file_bytes, 256)

        # Write a 10,000 s stale snapshot and verify read_snapshot rejects non-finite/bool now
        now = 1700010000.0
        bridge_path = os.path.join(self.bridge_dir, "sensor_bridge.json")
        atomic_write_json(bridge_path, self._valid_bridge_payload(now - 10000.0))

        backend = SensorBridgeBackend(bridge_dir=self.bridge_dir, stale_sec=5.0)
        for bad_now in bad_values:
            with self.assertRaises(ValueError):
                backend.read_snapshot(now=bad_now)  # type: ignore[arg-type]

        snap = backend.read_snapshot(now=now)
        self.assertEqual(snap.status, STATUS_STANDBY_BRIDGE_STALE)
        for stype in ("accel", "gyro", "mag", "baro"):
            self.assertEqual(snap.sensors[stype].status, STATUS_STANDBY_BRIDGE_STALE)

    def test_daemon_init_and_run_reject_invalid_params_before_lock(self) -> None:
        state_file = os.path.join(self.tmpdir, "sensor_state.json")
        jsonl_file = os.path.join(self.tmpdir, "sensor_fusion.jsonl")
        lock_file = os.path.join(self.tmpdir, "sensor_probe.lock")
        base_kwargs = {
            "sys_root": self.sys_root,
            "proc_root": self.proc_root,
            "dev_root": self.dev_root,
            "bridge_dir": self.bridge_dir,
            "state_file": state_file,
            "jsonl_file": jsonl_file,
            "lock_file": lock_file,
            "backend_mode": "sysfs",
        }

        bad_values = (float("nan"), float("inf"), float("-inf"), True, False)
        for param in (
            "bridge_stale_sec",
            "poll_interval_s",
            "emit_interval_s",
            "rescan_interval_s",
            "alpha",
            "mag_alpha",
            "declination_deg",
        ):
            for bad in bad_values:
                kwargs = dict(base_kwargs)
                kwargs[param] = bad
                with self.assertRaises(ValueError, msg=f"{param}={bad!r} should raise ValueError"):
                    LabFusionDaemon(**kwargs)

        # Valid finite floors preserved
        daemon = LabFusionDaemon(
            **base_kwargs,
            bridge_stale_sec=0.01,
            poll_interval_s=0.0001,
            emit_interval_s=0.001,
            rescan_interval_s=0.05,
            alpha=2.0,
            mag_alpha=-1.0,
            declination_deg=-7.5,
        )
        self.assertEqual(daemon.bridge_stale_sec, 0.1)
        self.assertEqual(daemon.poll_interval_s, 0.005)
        self.assertEqual(daemon.emit_interval_s, 0.02)
        self.assertEqual(daemon.rescan_interval_s, 0.5)
        self.assertEqual(daemon.fusion.alpha, 1.0)
        self.assertEqual(daemon.fusion.mag_alpha, 0.0)
        self.assertAlmostEqual(daemon.fusion.declination_deg, -7.5)

        # Invalid duration_s raises ValueError BEFORE acquiring SingleInstanceLock
        with mock.patch.object(SingleInstanceLock, "acquire") as mock_acquire:
            for bad_dur in (float("nan"), float("inf"), float("-inf"), True, False, 0.0, -1.0):
                with self.assertRaises(ValueError):
                    daemon.run(duration_s=bad_dur, install_signals=False)  # type: ignore[arg-type]
            mock_acquire.assert_not_called()

    def test_daemon_shutdown_fallback_writes_stopped_when_snapshot_fails(self) -> None:
        state_file = os.path.join(self.tmpdir, "sensor_state.json")
        jsonl_file = os.path.join(self.tmpdir, "sensor_fusion.jsonl")
        lock_file = os.path.join(self.tmpdir, "sensor_probe.lock")

        daemon = LabFusionDaemon(
            sys_root=self.sys_root,
            proc_root=self.proc_root,
            dev_root=self.dev_root,
            bridge_dir=self.bridge_dir,
            state_file=state_file,
            jsonl_file=jsonl_file,
            lock_file=lock_file,
            poll_interval_s=0.01,
            emit_interval_s=0.02,
            rescan_interval_s=0.5,
            backend_mode="sysfs",
        )

        # Case 1: build_state_snapshot(STATUS_STOPPED) raises ValueError
        real_build = daemon.build_state_snapshot

        def fail_on_stopped(status: str = "RUNNING") -> dict:
            if status == STATUS_STOPPED:
                raise ValueError("simulated snapshot failure")
            return real_build(status)

        with mock.patch.object(daemon, "build_state_snapshot", side_effect=fail_on_stopped):
            rc = daemon.run(duration_s=0.05, install_signals=False)

        self.assertEqual(rc, 0)
        self.assertFalse(is_lock_held(lock_file))
        with open(state_file, "r", encoding="utf-8") as handle:
            state = json.load(handle)
        self.assertEqual(state["daemon_status"], STATUS_STOPPED)
        self.assertIsInstance(state["disabled_on_exit"], list)
        self.assertIn("simulated snapshot failure", state.get("shutdown_error", ""))

        # Case 2: build_state_snapshot(STATUS_STOPPED) returns a non-JSON-compliant NaN
        def nan_on_stopped(status: str = "RUNNING") -> dict:
            snap = real_build(status)
            if status == STATUS_STOPPED:
                snap["orientation"]["heading_deg"] = float("nan")
            return snap

        with mock.patch.object(daemon, "build_state_snapshot", side_effect=nan_on_stopped):
            rc2 = daemon.run(duration_s=0.05, install_signals=False)

        self.assertEqual(rc2, 0)
        self.assertFalse(is_lock_held(lock_file))
        with open(state_file, "r", encoding="utf-8") as handle:
            state2 = json.load(handle)
        self.assertEqual(state2["daemon_status"], STATUS_STOPPED)
        self.assertIsInstance(state2["disabled_on_exit"], list)
        self.assertIn("ValueError", state2.get("shutdown_error", ""))

    def test_cli_parsers_reject_non_finite_and_invalid_domain_with_exit_2(self) -> None:
        daemon_flags = (
            "--bridge-stale-sec",
            "--poll-interval",
            "--emit-interval",
            "--rescan-interval",
            "--duration",
            "--alpha",
            "--mag-alpha",
            "--declination-deg",
        )
        for flag in daemon_flags:
            for bad in ("nan", "inf", "-inf"):
                buf = io.StringIO()
                with contextlib.redirect_stderr(buf):
                    with mock.patch(
                        "deck.lab.sensor_probe.fusion_daemon.LabFusionDaemon"
                    ) as mock_daemon:
                        with self.assertRaises(SystemExit) as cm:
                            fusion_daemon_main([flag, bad])
                        self.assertEqual(cm.exception.code, 2, f"{flag}={bad}")
                        mock_daemon.assert_not_called()

        for non_pos in ("0", "-1"):
            buf = io.StringIO()
            with contextlib.redirect_stderr(buf):
                with self.assertRaises(SystemExit) as cm:
                    fusion_daemon_main(["--duration", non_pos])
                self.assertEqual(cm.exception.code, 2)

        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            with self.assertRaises(SystemExit) as cm:
                fusion_daemon_main(["--scale", "accel=nan"])
            self.assertEqual(cm.exception.code, 2)

        # probe.py CLI and run_probe API
        for bad in ("nan", "inf", "-inf"):
            buf = io.StringIO()
            with contextlib.redirect_stderr(buf):
                with mock.patch("deck.lab.sensor_probe.probe.run_probe") as mock_run:
                    with self.assertRaises(SystemExit) as cm:
                        probe_main(["--bridge-stale-sec", bad])
                    self.assertEqual(cm.exception.code, 2)
                    mock_run.assert_not_called()

        for bad_val in (float("nan"), float("inf"), float("-inf"), True, False):
            with self.assertRaises(ValueError):
                run_probe(
                    sys_root=self.sys_root,
                    proc_root=self.proc_root,
                    dev_root=self.dev_root,
                    bridge_dir=self.bridge_dir,
                    bridge_stale_sec=bad_val,  # type: ignore[arg-type]
                    backend_mode="sysfs",
                )
            with self.assertRaises(ValueError):
                probe_hardware(
                    sys_root=self.sys_root,
                    proc_root=self.proc_root,
                    dev_root=self.dev_root,
                    bridge_dir=self.bridge_dir,
                    bridge_stale_sec=bad_val,  # type: ignore[arg-type]
                    backend_mode="sysfs",
                )

        # Verify parser accepts valid finite negative declination
        parsed = build_arg_parser().parse_args(["--declination-deg", "-11.25", "--duration", "2.5"])
        self.assertAlmostEqual(parsed.declination_deg, -11.25)
        self.assertAlmostEqual(parsed.duration, 2.5)
        probe_parsed = build_probe_arg_parser().parse_args(["--bridge-stale-sec", "3.5"])
        self.assertAlmostEqual(probe_parsed.bridge_stale_sec, 3.5)

    def test_direct_chroot_style_script_execution_with_validation_imports(self) -> None:
        env = os.environ.copy()
        env.pop("PYTHONPATH", None)

        probe_script = os.path.join(REPO_ROOT, "deck", "lab", "sensor_probe", "probe.py")
        daemon_script = os.path.join(REPO_ROOT, "deck", "lab", "sensor_probe", "fusion_daemon.py")
        verify_script = os.path.join(REPO_ROOT, "deck", "lab", "sensor_probe", "verify.py")

        res_probe = subprocess.run(
            [sys.executable, probe_script, "--bridge-stale-sec", "nan"],
            cwd=self.tmpdir,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(res_probe.returncode, 2, res_probe.stderr)
        self.assertIn("--bridge-stale-sec", res_probe.stderr)

        res_daemon = subprocess.run(
            [sys.executable, daemon_script, "--poll-interval", "inf"],
            cwd=self.tmpdir,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(res_daemon.returncode, 2, res_daemon.stderr)
        self.assertIn("--poll-interval", res_daemon.stderr)

        res_verify = subprocess.run(
            [sys.executable, verify_script, "--help"],
            cwd=self.tmpdir,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(res_verify.returncode, 0, res_verify.stderr)

        res_verify_bad = subprocess.run(
            [sys.executable, verify_script, "--min-baro-delta", "nan"],
            cwd=self.tmpdir,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(res_verify_bad.returncode, 2, res_verify_bad.stderr)
        self.assertIn("--min-baro-delta", res_verify_bad.stderr)

        res_verify_bad_samples = subprocess.run(
            [sys.executable, verify_script, "--min-gravity-samples", "0"],
            cwd=self.tmpdir,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(
            res_verify_bad_samples.returncode, 2, res_verify_bad_samples.stderr
        )
        self.assertIn("--min-gravity-samples", res_verify_bad_samples.stderr)


LINEAGEOS_18_1_DUMPSYS_SENSORSERVICE_FIXTURE = """\
Captured at: 12:34:56.900
Sensor Device:
Total 10 h/w sensors, 10 running 0 disabled clients:
Sensor List:
0x00000001) BMI160 Accelerometer      | Bosch            | ver: 1 | type: android.sensor.accelerometer(1) | perm: n/a | flags: 0x00000000
\tcontinuous | minRate=5.00Hz | maxRate=400.00Hz | FIFO (max,reserved) = (1024, 0) events | non-wakeUp |
\tmaxRange=78.453201 | resolution=0.002396 | power=0.180000mA
0x00000002) BMI160 Accelerometer Wakeup | Bosch          | ver: 1 | type: android.sensor.accelerometer(1) | perm: n/a | flags: 0x00000001
\tcontinuous | minDelay=2500us | maxDelay=200000us | maxRange=78.453201 | resolution=0.002396 | wakeUp |
0x00000003) BMI160 Gyroscope          | Bosch            | ver: 1 | type: android.sensor.gyroscope(4) | perm: n/a | flags: 0x00000000
\tcontinuous | minDelay=2500us | maxDelay=200000us | maxRange=34.906586 | resolution=0.001065 | non-wakeUp |
0x00000004) AK09911 Magnetometer      | AKM              | ver: 1 | type: android.sensor.magnetic_field(2) | perm: n/a | flags: 0x00000000
\tcontinuous | minRate=1.00Hz | maxRate=100.00Hz | maxRange=4912.000000 | resolution=0.150000 | non-wakeUp |
0x00000005) BMP280 Pressure           | Bosch            | ver: 1 | type: android.sensor.pressure(6) | perm: n/a | flags: 0x00000000
\tcontinuous | minDelay=20000us | maxDelay=1000000us | maxRange=1100.000000 | resolution=0.001600 | non-wakeUp |
0x00000006) BMI160 Accelerometer Uncalibrated | Bosch    | ver: 1 | type: android.sensor.accelerometer_uncalibrated(35) | perm: n/a | flags: 0x00000000
\tcontinuous | minRate=5.00Hz | maxRate=400.00Hz | non-wakeUp |
0x00000007) STK3X1X Proximity         | Sensortek        | ver: 1 | type: android.sensor.proximity(8) | perm: n/a | flags: 0x00000001
\ton-change | minDelay=0us | maxRange=5.000000 | resolution=1.000000 | wakeUp |
0x00000008) Gravity                   | QTI              | ver: 2 | type: android.sensor.gravity(9) | perm: n/a | flags: 0x00000000
\tcontinuous | minRate=5.00Hz | maxRate=200.00Hz | non-wakeUp |
Fusion States:
9-axis fusion disabled (0 clients), gyro-rate= 200.00Hz, q=< 0, 0, 0, 0 > (0), b=< 0, 0, 0 >
Active sensors:
BMI160 Accelerometer (handle=0x00000001, connections=1)
BMI160 Gyroscope (handle=0x00000003, connections=1)
Recent Sensor events:
BMI160 Accelerometer: last 2 events
\t 1 (ts=12345.678901234, wall=12:34:56.789) 0.12, -0.05, 9.81,
\t 2 (ts=12345.698901234, wall=12:34:56.809) 0.11, -0.04, 9.82,
BMI160 Gyroscope: last 1 events
\t 1 (ts=12345.678901234, wall=12:34:56.789) 0.001, -0.002, 0.000,
BMP280 Pressure: last 1 events
\t 1 (ts=12345.650000000, wall=12:34:56.760) 1013.25,
Active connections:
"""


class TestDumpsysSensorserviceFallback(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_lab_dumpsys_")
        self.sys_root = os.path.join(self.tmpdir, "sys")
        self.proc_root = os.path.join(self.tmpdir, "proc")
        self.dev_root = os.path.join(self.tmpdir, "dev")
        self.bridge_dir = os.path.join(self.tmpdir, "sensor_bridge")
        os.makedirs(self.sys_root, exist_ok=True)
        os.makedirs(self.proc_root, exist_ok=True)
        os.makedirs(os.path.join(self.dev_root, "input"), exist_ok=True)
        _write_file(
            os.path.join(self.proc_root, "mounts"),
            "proc /proc proc rw 0 0\ndevtmpfs /dev devtmpfs rw 0 0\n",
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _create_mounted_empty_sysfs(self) -> None:
        os.makedirs(os.path.join(self.sys_root, "class", "sensors"), exist_ok=True)
        _write_file(
            os.path.join(self.proc_root, "mounts"),
            f"proc /proc proc rw 0 0\nsysfs {self.sys_root} sysfs rw 0 0\n",
        )

    def test_parse_lineageos_18_1_dumpsys_sensorservice_fixture(self) -> None:
        snap = parse_dumpsys_sensorservice(LINEAGEOS_18_1_DUMPSYS_SENSORSERVICE_FIXTURE)
        self.assertTrue(snap.available)
        self.assertEqual(snap.returncode, 0)
        self.assertIsNone(snap.error)
        self.assertEqual(len(snap.sensors), 8)
        self.assertEqual(
            snap.active_sensor_names,
            ["BMI160 Accelerometer", "BMI160 Gyroscope"],
        )

        by_handle = {s.handle: s for s in snap.sensors}
        accel = by_handle["0x00000001"]
        self.assertEqual(accel.name, "BMI160 Accelerometer")
        self.assertEqual(accel.vendor, "Bosch")
        self.assertEqual(accel.version, 1)
        self.assertEqual(accel.type_name, "android.sensor.accelerometer")
        self.assertEqual(accel.type_id, 1)
        self.assertEqual(accel.sensor_type, "accel")
        self.assertAlmostEqual(accel.max_range, 78.453201, places=5)
        self.assertAlmostEqual(accel.resolution, 0.002396, places=6)
        self.assertEqual(accel.min_delay_us, 2500)  # derived from maxRate=400.00Hz
        self.assertAlmostEqual(accel.min_rate_hz, 5.0, places=2)
        self.assertAlmostEqual(accel.max_rate_hz, 400.0, places=2)
        self.assertEqual(accel.reporting_mode, "continuous")
        self.assertFalse(accel.wake_up)
        self.assertTrue(accel.active)
        self.assertEqual(len(accel.recent_events), 2)
        self.assertEqual(accel.recent_events[0].values, [0.12, -0.05, 9.81])
        self.assertEqual(accel.recent_events[0].unit, "m/s^2")
        self.assertEqual(accel.recent_events[0].wall_time, "12:34:56.789")
        self.assertAlmostEqual(accel.recent_events[0].ts_s, 12345.678901234, places=5)

        gyro = by_handle["0x00000003"]
        self.assertEqual(gyro.sensor_type, "gyro")
        self.assertEqual(gyro.min_delay_us, 2500)
        self.assertAlmostEqual(gyro.max_rate_hz, 400.0, places=2)
        self.assertTrue(gyro.active)
        self.assertEqual(len(gyro.recent_events), 1)
        self.assertEqual(gyro.recent_events[0].values, [0.001, -0.002, 0.0])

        mag = by_handle["0x00000004"]
        self.assertEqual(mag.sensor_type, "mag")
        self.assertEqual(mag.vendor, "AKM")
        self.assertFalse(mag.active)
        self.assertEqual(mag.min_delay_us, 10000)

        baro = by_handle["0x00000005"]
        self.assertEqual(baro.sensor_type, "baro")
        self.assertAlmostEqual(baro.max_range, 1100.0, places=3)
        self.assertAlmostEqual(baro.resolution, 0.0016, places=6)
        self.assertEqual(len(baro.recent_events), 1)
        self.assertEqual(baro.recent_events[0].values, [1013.25])
        self.assertEqual(baro.recent_events[0].unit, "hPa")

        # Non-primary / virtual / proximity sensors must not classify into primary hardware slots
        self.assertIsNone(by_handle["0x00000006"].sensor_type)  # uncalibrated
        self.assertIsNone(by_handle["0x00000007"].sensor_type)  # proximity
        self.assertIsNone(by_handle["0x00000008"].sensor_type)  # gravity
        self.assertIsNone(
            classify_android_sensor_type("android.sensor.linear_acceleration", 10, "Linear Accel")
        )

    def test_run_dumpsys_missing_binary_and_timeout_and_nonzero_exit(self) -> None:
        with mock.patch(
            "deck.lab.sensor_probe.discovery.subprocess.run",
            side_effect=FileNotFoundError("dumpsys not found"),
        ):
            missing = run_dumpsys_sensorservice(timeout_s=1.5)
        self.assertFalse(missing.available)
        self.assertIsNone(missing.returncode)
        self.assertEqual(missing.error, "dumpsys_not_found")
        self.assertEqual(missing.sensors, [])

        with mock.patch(
            "deck.lab.sensor_probe.discovery.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd=["dumpsys", "sensorservice"], timeout=1.5),
        ):
            timed_out = run_dumpsys_sensorservice(timeout_s=1.5)
        self.assertFalse(timed_out.available)
        self.assertIsNone(timed_out.returncode)
        self.assertEqual(timed_out.error, "dumpsys_timeout")
        self.assertEqual(timed_out.sensors, [])

        nonzero = run_dumpsys_sensorservice(
            timeout_s=1.0,
            runner=lambda _cmd, _timeout: (1, "", "Can't find service: sensorservice\n"),
        )
        self.assertFalse(nonzero.available)
        self.assertEqual(nonzero.returncode, 1)
        self.assertIn("Can't find service", nonzero.error or "")

        # Non-finite / bool timeout rejected
        for bad in (float("nan"), float("inf"), float("-inf"), True, False):
            with self.assertRaises(ValueError):
                run_dumpsys_sensorservice(timeout_s=bad)  # type: ignore[arg-type]

    def test_probe_falls_back_to_dumpsys_when_sysfs_unmounted_or_iio_absent(self) -> None:
        captured_timeouts = []

        def fake_runner(cmd: list[str], timeout_s: float) -> tuple[int, str, str]:
            captured_timeouts.append((cmd, timeout_s))
            return (0, LINEAGEOS_18_1_DUMPSYS_SENSORSERVICE_FIXTURE, "")

        # 1. Unmounted /sys (TB-X704V default chroot) -> dumpsys fallback populates roster
        report = run_probe(
            sys_root=self.sys_root,
            proc_root=self.proc_root,
            dev_root=self.dev_root,
            bridge_dir=self.bridge_dir,
            dumpsys_timeout_s=2.0,
            dumpsys_runner=fake_runner,
        )
        self.assertEqual(len(captured_timeouts), 1)
        self.assertEqual(captured_timeouts[0][1], 2.0)
        self.assertFalse(report["sysfs"]["mounted"])
        self.assertIsNotNone(report["dumpsys_sensorservice"])
        self.assertTrue(report["dumpsys_sensorservice"]["available"])
        self.assertEqual(report["dumpsys_sensorservice"]["sensor_count"], 8)

        # Prefers non-wakeUp BMI160 Accelerometer over Wakeup variant
        self.assertEqual(
            report["sensors"]["accel"]["device_name"], "BMI160 Accelerometer"
        )
        self.assertEqual(
            report["sensors"]["accel"]["dumpsys_sensor"]["handle"], "0x00000001"
        )
        self.assertAlmostEqual(
            report["sensors"]["accel"]["scale"], 0.002396, places=6
        )
        self.assertEqual(
            report["sensors"]["accel"]["scale_source"], "dumpsys_resolution"
        )
        for stype in ("accel", "gyro", "mag", "baro"):
            self.assertEqual(
                report["sensors"][stype]["status"],
                STATUS_STANDBY_SENSOR_BRIDGE_REQUIRED,
            )
            self.assertEqual(
                report["sensors"][stype]["source_kind"],
                "dumpsys_sensorservice",
            )

        # Verify table rendering at wide and narrow terminal widths
        wide_table = format_inventory_table(report, width=110)
        narrow_table = format_inventory_table(report, width=48)
        self.assertIn("STANDBY_SENSOR_BRIDGE_REQUIRED", wide_table)
        self.assertIn("BMI160 Accelerometer", wide_table)
        self.assertIn("OK (8 sensors, 2 active)", wide_table)
        self.assertIn("STANDBY_SENSOR_BRIDGE_REQUIRED", narrow_table)

        # 2. Mounted /sys with no IIO/evdev nodes -> still falls back to dumpsys
        self._create_mounted_empty_sysfs()
        report_mounted = run_probe(
            sys_root=self.sys_root,
            proc_root=self.proc_root,
            dev_root=self.dev_root,
            bridge_dir=self.bridge_dir,
            dumpsys_runner=fake_runner,
        )
        self.assertTrue(report_mounted["sysfs"]["mounted"])
        for stype in ("accel", "gyro", "mag", "baro"):
            self.assertEqual(
                report_mounted["sensors"][stype]["status"],
                STATUS_STANDBY_SENSOR_BRIDGE_REQUIRED,
            )

        # 3. enable_dumpsys_fallback=False (--no-dumpsys) skips dumpsys completely
        calls_before = len(captured_timeouts)
        report_no_dumpsys = run_probe(
            sys_root=self.sys_root,
            proc_root=self.proc_root,
            dev_root=self.dev_root,
            bridge_dir=self.bridge_dir,
            enable_dumpsys_fallback=False,
            dumpsys_runner=fake_runner,
        )
        self.assertEqual(len(captured_timeouts), calls_before)
        self.assertIsNone(report_no_dumpsys["dumpsys_sensorservice"])
        for stype in ("accel", "gyro", "mag", "baro"):
            self.assertEqual(
                report_no_dumpsys["sensors"][stype]["status"],
                STATUS_STANDBY_NO_HARDWARE,
            )

    def test_probe_preserves_standby_when_dumpsys_missing_or_times_out(self) -> None:
        # Unmounted /sys + missing dumpsys -> STANDBY_SYSFS_UNAVAILABLE
        def raise_missing(_cmd: list[str], _timeout: float) -> tuple[int, str, str]:
            raise FileNotFoundError("no dumpsys")

        report_missing = run_probe(
            sys_root=self.sys_root,
            proc_root=self.proc_root,
            dev_root=self.dev_root,
            bridge_dir=self.bridge_dir,
            dumpsys_runner=raise_missing,
        )
        self.assertFalse(report_missing["dumpsys_sensorservice"]["available"])
        self.assertEqual(report_missing["dumpsys_sensorservice"]["error"], "dumpsys_not_found")
        for stype in ("accel", "gyro", "mag", "baro"):
            self.assertEqual(
                report_missing["sensors"][stype]["status"],
                STATUS_STANDBY_SYSFS_UNAVAILABLE,
            )

        # Mounted empty /sys + timeout -> STANDBY_NO_HARDWARE
        self._create_mounted_empty_sysfs()

        def raise_timeout(cmd: list[str], timeout: float) -> tuple[int, str, str]:
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout)

        report_timeout = run_probe(
            sys_root=self.sys_root,
            proc_root=self.proc_root,
            dev_root=self.dev_root,
            bridge_dir=self.bridge_dir,
            dumpsys_runner=raise_timeout,
        )
        self.assertFalse(report_timeout["dumpsys_sensorservice"]["available"])
        self.assertEqual(report_timeout["dumpsys_sensorservice"]["error"], "dumpsys_timeout")
        for stype in ("accel", "gyro", "mag", "baro"):
            self.assertEqual(
                report_timeout["sensors"][stype]["status"],
                STATUS_STANDBY_NO_HARDWARE,
            )

    def test_fusion_daemon_emits_standby_sensor_bridge_required_and_upgrades_to_bridge(self) -> None:
        runner_calls = 0

        def fake_runner(_cmd: list[str], _timeout: float) -> tuple[int, str, str]:
            nonlocal runner_calls
            runner_calls += 1
            return (0, LINEAGEOS_18_1_DUMPSYS_SENSORSERVICE_FIXTURE, "")

        daemon = LabFusionDaemon(
            sys_root=self.sys_root,
            proc_root=self.proc_root,
            dev_root=self.dev_root,
            bridge_dir=self.bridge_dir,
            state_file=os.path.join(self.tmpdir, "sensor_state.json"),
            jsonl_file=os.path.join(self.tmpdir, "sensor_fusion.jsonl"),
            lock_file=os.path.join(self.tmpdir, "sensor_probe.lock"),
            dumpsys_timeout_s=1.5,
            dumpsys_runner=fake_runner,
        )

        daemon.rescan()
        self.assertEqual(runner_calls, 1)
        # poll_once must NOT poll dumpsys or fabricate any samples
        self.assertEqual(daemon.poll_once(), 0)
        self.assertEqual(runner_calls, 1)

        snap = daemon.build_state_snapshot("RUNNING")
        rec = daemon.build_jsonl_record()
        self.assertTrue(snap["dumpsys_sensorservice"]["available"])
        self.assertEqual(snap["dumpsys_sensorservice"]["sensor_count"], 8)
        for stype in ("accel", "gyro", "mag", "baro"):
            self.assertEqual(
                snap["sensors"][stype]["status"],
                STATUS_STANDBY_SENSOR_BRIDGE_REQUIRED,
            )
            self.assertEqual(
                snap["sensors"][stype]["source_kind"], "dumpsys_sensorservice"
            )
            self.assertIsNone(snap["sensors"][stype]["last_sample"])
            self.assertEqual(rec["status"][stype], STATUS_STANDBY_SENSOR_BRIDGE_REQUIRED)
        self.assertIsNone(snap["orientation"]["pitch_deg"])
        self.assertIsNone(snap["orientation"]["roll_deg"])
        self.assertIsNone(snap["orientation"]["heading_deg"])
        self.assertIsNone(snap["barometer"]["pressure_hpa"])

        # Once Android SensorManager bridge appears, rescan + poll_once promotes to LIVE
        now_ts = time.time()
        os.makedirs(self.bridge_dir, exist_ok=True)
        _write_file(
            os.path.join(self.bridge_dir, "sensor_bridge.json"),
            json.dumps(
                {
                    "schema_version": 1,
                    "ts": now_ts,
                    "source": "android_sensor_manager",
                    "status": "LIVE",
                    "stale_after_s": 5.0,
                    "accel": {"x": 0.0, "y": 0.0, "z": 9.81, "unit": "m/s^2", "ts": now_ts},
                    "gyro": {"x": 0.0, "y": 0.0, "z": 0.0, "unit": "rad/s", "ts": now_ts},
                    "mag": {"x": 25.0, "y": 0.0, "z": -40.0, "unit": "uT", "ts": now_ts},
                    "baro": {"pressure_hpa": 1013.25, "unit": "hPa", "ts": now_ts},
                }
            ),
        )
        daemon.rescan()
        # Bridge is active -> dumpsys fallback is not even invoked on rescan
        self.assertEqual(runner_calls, 1)
        self.assertGreater(daemon.poll_once(now=now_ts + 0.05), 0)
        snap_live = daemon.build_state_snapshot("RUNNING")
        for stype in ("accel", "gyro", "mag", "baro"):
            self.assertEqual(snap_live["sensors"][stype]["status"], STATUS_LIVE)
            self.assertEqual(snap_live["sensors"][stype]["source_kind"], "android_bridge")

    def test_probe_cli_dumpsys_flags_and_validation(self) -> None:
        parsed = build_probe_arg_parser().parse_args(
            ["--dumpsys-timeout", "2.5", "--no-dumpsys"]
        )
        self.assertAlmostEqual(parsed.dumpsys_timeout, 2.5)
        self.assertTrue(parsed.no_dumpsys)

        for bad in ("nan", "inf", "-inf", "0", "-1"):
            buf = io.StringIO()
            with contextlib.redirect_stderr(buf):
                with mock.patch("deck.lab.sensor_probe.probe.run_probe") as mock_run:
                    with self.assertRaises(SystemExit) as cm:
                        probe_main(["--dumpsys-timeout", bad])
                    self.assertEqual(cm.exception.code, 2, f"--dumpsys-timeout={bad}")
                    mock_run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
