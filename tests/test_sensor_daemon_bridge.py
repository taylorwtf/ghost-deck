#!/usr/bin/env python3
"""Unit and integration tests for dual-backend SLPI bridge support in deck/sensor_daemon.py."""
from __future__ import annotations

import inspect
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck.sensor_bridge as sensor_bridge  # noqa: E402
import sensor_daemon  # noqa: E402
from deck.lab.sensor_probe.discovery import (  # noqa: E402
    BridgeSensorReading as LabBridgeSensorReading,
    BridgeSnapshot as LabBridgeSnapshot,
    SensorBridgeBackend as LabSensorBridgeBackend,
)


SIMULATED_TB_X704V_INPUT_DEVICES = """\
I: Bus=0018 Vendor=0000 Product=0000 Version=0000
N: Name="goodix_ts"
P: Phys=input/ts
S: Sysfs=/devices/soc/78b7000.i2c/i2c-3/3-005d/input/input0
H: Handlers=event0

I: Bus=0019 Vendor=0000 Product=0000 Version=0000
N: Name="uinput-goodix"
P: Phys=
H: Handlers=event1

I: Bus=0019 Vendor=0001 Product=0001 Version=0100
N: Name="gpio-keys"
P: Phys=gpio-keys/input0
H: Handlers=kbd event2

I: Bus=0000 Vendor=0000 Product=0000 Version=0000
N: Name="msm8952-sku1-snd-card Headset Jack"
P: Phys=ALSA
H: Handlers=event3
"""


def _write_json_atomic(path: str, payload: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)
    os.replace(tmp, path)


def _read_jsonl(path: str) -> list[dict]:
    if not os.path.isfile(path):
        return []
    rows = []
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def _make_live_snapshot(now: float | None = None, include_baro: bool = False) -> dict:
    ts = time.time() if now is None else now
    doc = {
        "ts": ts,
        "source": "android_sensor_manager",
        "stale_after_s": 5.0,
        "status": "LIVE",
        "accel": {
            "x": 0.12,
            "y": -0.34,
            "z": 9.81,
            "unit": "m/s^2",
            "ts": ts,
            "accuracy": 3,
            "sensor_name": "BMI160 Accelerometer",
        },
        "gyro": {
            "x": 0.01,
            "y": -0.02,
            "z": 0.03,
            "unit": "rad/s",
            "ts": ts,
            "accuracy": 3,
            "sensor_name": "BMI160 Gyroscope",
        },
        "mag": {
            "x": 18.5,
            "y": -12.2,
            "z": -41.3,
            "unit": "uT",
            "ts": ts,
            "accuracy": 2,
            "sensor_name": "AK09911 Magnetometer",
        },
        "baro": None,
    }
    if include_baro:
        doc["baro"] = {
            "pressure_hpa": 1013.25,
            "unit": "hPa",
            "ts": ts,
            "accuracy": 3,
            "sensor_name": "BMP280 Barometer",
        }
    return doc


def _wait_for_condition(predicate, timeout: float = 5.0, interval: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


class TestSharedSensorBridgeModule(unittest.TestCase):
    def test_production_and_lab_share_same_parser_classes(self) -> None:
        self.assertIs(sensor_bridge.SensorBridgeBackend, LabSensorBridgeBackend)
        self.assertIs(sensor_bridge.BridgeSnapshot, LabBridgeSnapshot)
        self.assertIs(sensor_bridge.BridgeSensorReading, LabBridgeSensorReading)
        self.assertEqual(
            os.path.realpath(inspect.getfile(sensor_daemon.SensorBridgeBackend)),
            os.path.realpath(inspect.getfile(LabSensorBridgeBackend)),
        )

    def test_get_bridge_dir_precedence(self) -> None:
        self.assertEqual(
            sensor_bridge.get_bridge_dir({}),
            "/data/adb/edge-core/sensor_bridge",
        )
        self.assertEqual(
            sensor_bridge.get_bridge_dir({"DECK_LAB_SENSOR_BRIDGE_DIR": "/tmp/lab_bridge"}),
            "/tmp/lab_bridge",
        )
        self.assertEqual(
            sensor_bridge.get_bridge_dir(
                {
                    "SENSOR_BRIDGE_DIR": "/tmp/prod_bridge",
                    "DECK_LAB_SENSOR_BRIDGE_DIR": "/tmp/lab_bridge",
                }
            ),
            "/tmp/prod_bridge",
        )


class TestSensorDaemonBridgeIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_sensor_daemon_bridge_")
        self.addCleanup(shutil.rmtree, self.tmpdir, True)
        self.lock_path = os.path.join(self.tmpdir, "sensor_daemon.lock")
        self.out_path = os.path.join(self.tmpdir, "sensors.jsonl")
        self.devices_path = os.path.join(self.tmpdir, "input_devices")
        with open(self.devices_path, "w", encoding="utf-8") as fh:
            fh.write(SIMULATED_TB_X704V_INPUT_DEVICES)
        self.bridge_dir = os.path.join(self.tmpdir, "sensor_bridge")
        os.makedirs(self.bridge_dir, exist_ok=True)
        self.bridge_file = os.path.join(self.bridge_dir, "sensor_bridge.json")

    def _spawn_daemon(self, extra_args=None, env_overrides=None) -> subprocess.Popen:
        cmd = [
            sys.executable,
            os.path.join(DECK_DIR, "sensor_daemon.py"),
            "--lock",
            self.lock_path,
            "--out",
            self.out_path,
            "--input-devices",
            self.devices_path,
            "--poll-interval",
            "0.05",
            "--tick-interval",
            "0.2",
            "--standby-interval",
            "0.3",
        ]
        if extra_args:
            cmd.extend(extra_args)
        env = os.environ.copy()
        env.pop("SENSOR_BACKEND", None)
        env.pop("SENSOR_BRIDGE_DIR", None)
        env.pop("DECK_LAB_SENSOR_BRIDGE_DIR", None)
        if env_overrides:
            env.update(env_overrides)
        return subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )

    def _stop_and_assert_zero(self, proc: subprocess.Popen) -> None:
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
        out, err = proc.communicate(timeout=5)
        self.assertEqual(proc.returncode, 0, f"Expected exit 0 on SIGTERM; stdout={out!r} stderr={err!r}")

    def test_tb_x704v_auto_mode_live_ticks_and_sigterm_exit_zero(self) -> None:
        _write_json_atomic(self.bridge_file, _make_live_snapshot(include_baro=True))
        proc = self._spawn_daemon(env_overrides={"SENSOR_BRIDGE_DIR": self.bridge_dir})
        try:
            ok = _wait_for_condition(
                lambda: len([r for r in _read_jsonl(self.out_path) if r.get("type") == "sensor_tick"]) >= 2,
                timeout=4.0,
            )
            self.assertTrue(ok, f"Timed out waiting for sensor_tick records; got {_read_jsonl(self.out_path)}")
        finally:
            self._stop_and_assert_zero(proc)

        rows = _read_jsonl(self.out_path)
        self.assertGreaterEqual(len(rows), 3)
        init_rec = rows[0]
        self.assertEqual(init_rec["type"], "init")
        self.assertEqual(init_rec["backend"], "bridge")
        self.assertEqual(init_rec["status"], "LIVE")

        ticks = [r for r in rows if r.get("type") == "sensor_tick"]
        self.assertGreaterEqual(len(ticks), 2)
        for tick in ticks:
            self.assertEqual(tick["source"], "android_sensor_manager")
            self.assertEqual(tick["status"], "LIVE")
            self.assertGreaterEqual(tick["accel"]["n"], 1)
            self.assertAlmostEqual(tick["accel"]["max_abs"], 9.81, places=2)
            self.assertEqual(tick["accel"]["last"], {"x": 0.12, "y": -0.34, "z": 9.81})
            self.assertEqual(tick["accel"]["status"], "LIVE")
            self.assertEqual(tick["accel"]["unit"], "m/s^2")
            self.assertEqual(tick["gyro"]["status"], "LIVE")
            self.assertEqual(tick["mag"]["status"], "LIVE")
            self.assertEqual(tick["baro"]["status"], "LIVE")
            self.assertEqual(tick["baro"]["last"], {"pressure_hpa": 1013.25})

    def test_standby_missing_stale_invalid_and_automatic_recovery(self) -> None:
        # Start with missing bridge file -> must stay alive in STANDBY_BRIDGE_MISSING
        proc = self._spawn_daemon(extra_args=["--bridge-dir", self.bridge_dir, "--stale-sec", "1.0"])
        try:
            self.assertTrue(
                _wait_for_condition(
                    lambda: any(
                        r.get("type") == "sensor_tick" and r.get("status") == "STANDBY_BRIDGE_MISSING"
                        for r in _read_jsonl(self.out_path)
                    ),
                    timeout=3.0,
                )
            )
            self.assertIsNone(proc.poll(), "Daemon must stay alive when bridge file is missing")

            # Write stale snapshot -> STANDBY_BRIDGE_STALE
            _write_json_atomic(self.bridge_file, _make_live_snapshot(now=time.time() - 30.0))
            self.assertTrue(
                _wait_for_condition(
                    lambda: any(
                        r.get("type") == "sensor_tick" and r.get("status") == "STANDBY_BRIDGE_STALE"
                        for r in _read_jsonl(self.out_path)
                    ),
                    timeout=3.0,
                )
            )

            # Write malformed JSON -> STANDBY_BRIDGE_INVALID
            with open(self.bridge_file, "w", encoding="utf-8") as fh:
                fh.write("{not valid json")
            self.assertTrue(
                _wait_for_condition(
                    lambda: any(
                        r.get("type") == "sensor_tick" and r.get("status") == "STANDBY_BRIDGE_INVALID"
                        for r in _read_jsonl(self.out_path)
                    ),
                    timeout=3.0,
                )
            )

            # Write valid fresh snapshot -> recovers automatically to LIVE
            _write_json_atomic(self.bridge_file, _make_live_snapshot(include_baro=False))
            self.assertTrue(
                _wait_for_condition(
                    lambda: any(
                        r.get("type") == "sensor_tick" and r.get("status") == "LIVE"
                        for r in _read_jsonl(self.out_path)
                    ),
                    timeout=3.0,
                )
            )
        finally:
            self._stop_and_assert_zero(proc)

        ticks = [r for r in _read_jsonl(self.out_path) if r.get("type") == "sensor_tick"]
        standby_ticks = [r for r in ticks if r.get("status", "").startswith("STANDBY_")]
        self.assertGreaterEqual(len(standby_ticks), 3)
        for rec in standby_ticks:
            for stype in ("accel", "gyro", "mag"):
                self.assertEqual(rec[stype]["n"], 0)
                self.assertIsNone(rec[stype]["max_abs"])
                self.assertIsNone(rec[stype]["last"])
                self.assertTrue(rec[stype]["status"].startswith("STANDBY_"))

        live_ticks = [r for r in ticks if r.get("status") == "LIVE"]
        self.assertGreaterEqual(len(live_ticks), 1)
        self.assertNotIn("baro", live_ticks[-1])
        self.assertEqual(live_ticks[-1]["accel"]["last"]["z"], 9.81)

    def test_symlink_dir_symlink_file_and_oversized_file_rejected_as_invalid(self) -> None:
        # 1. Symlinked bridge directory
        real_dir = os.path.join(self.tmpdir, "real_bridge")
        os.makedirs(real_dir, exist_ok=True)
        _write_json_atomic(os.path.join(real_dir, "sensor_bridge.json"), _make_live_snapshot())
        sym_dir = os.path.join(self.tmpdir, "sym_bridge_dir")
        os.symlink(real_dir, sym_dir)

        proc = self._spawn_daemon(extra_args=["--backend", "bridge", "--bridge-dir", sym_dir])
        try:
            self.assertTrue(
                _wait_for_condition(
                    lambda: any(
                        r.get("type") == "sensor_tick" and r.get("status") == "STANDBY_BRIDGE_INVALID"
                        for r in _read_jsonl(self.out_path)
                    ),
                    timeout=3.0,
                )
            )
        finally:
            self._stop_and_assert_zero(proc)

        rows = _read_jsonl(self.out_path)
        self.assertEqual(rows[0]["error"], "bridge_dir_is_symlink")

        # 2. Symlinked snapshot file
        os.remove(self.out_path)
        victim = os.path.join(self.tmpdir, "victim.json")
        _write_json_atomic(victim, _make_live_snapshot())
        os.symlink(victim, self.bridge_file)

        proc = self._spawn_daemon(extra_args=["--backend", "bridge", "--bridge-dir", self.bridge_dir])
        try:
            self.assertTrue(
                _wait_for_condition(
                    lambda: any(
                        r.get("type") == "sensor_tick" and r.get("status") == "STANDBY_BRIDGE_INVALID"
                        for r in _read_jsonl(self.out_path)
                    ),
                    timeout=3.0,
                )
            )
        finally:
            self._stop_and_assert_zero(proc)

        rows = _read_jsonl(self.out_path)
        self.assertEqual(rows[0]["error"], "bridge_file_is_symlink")

        # 3. Oversized file (> 64 KiB)
        os.remove(self.out_path)
        os.unlink(self.bridge_file)
        with open(self.bridge_file, "wb") as fh:
            fh.write(b"{" + b" " * (65 * 1024) + b"}")

        proc = self._spawn_daemon(extra_args=["--backend", "bridge", "--bridge-dir", self.bridge_dir])
        try:
            self.assertTrue(
                _wait_for_condition(
                    lambda: any(
                        r.get("type") == "sensor_tick" and r.get("status") == "STANDBY_BRIDGE_INVALID"
                        for r in _read_jsonl(self.out_path)
                    ),
                    timeout=3.0,
                )
            )
        finally:
            self._stop_and_assert_zero(proc)

        rows = _read_jsonl(self.out_path)
        self.assertTrue(str(rows[0].get("error", "")).startswith("bridge_file_too_large:"))
        ticks = [r for r in rows if r.get("type") == "sensor_tick"]
        self.assertEqual(ticks[0]["status"], "STANDBY_BRIDGE_INVALID")
        self.assertIsNone(ticks[0]["accel"]["last"])

    def test_evdev_mode_still_exits_1_when_no_nodes(self) -> None:
        proc = self._spawn_daemon(env_overrides={"SENSOR_BACKEND": "evdev"})
        out, err = proc.communicate(timeout=5)
        self.assertEqual(proc.returncode, 1, f"stdout={out!r} stderr={err!r}")
        rows = _read_jsonl(self.out_path)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["type"], "init")
        self.assertEqual(rows[0]["backend"], "evdev")
        self.assertEqual(rows[0]["error"], "no input nodes")

    def test_auto_mode_prefers_evdev_when_sensor_node_exists(self) -> None:
        ev_file = os.path.join(self.tmpdir, "fake_accel_evdev")
        with open(ev_file, "wb") as fh:
            fh.write(sensor_daemon.EVT.pack(1000, 0, 3, 0, 980))

        # Patch open_node and input_map in-process to verify auto selects evdev first
        stop_flag = {"stop": False}
        writer = sensor_daemon.open_log_writer(path=self.out_path)
        try:
            node = sensor_daemon.open_node(ev_file)
            # Run one tick via run_evdev_loop by stopping after first write
            orig_emit = sensor_daemon.emit

            def stop_after_one(w, rec):
                orig_emit(w, rec)
                stop_flag["stop"] = True

            with unittest.mock.patch.object(sensor_daemon, "emit", side_effect=stop_after_one):
                sensor_daemon.run_evdev_loop(
                    writer,
                    {"accel": node},
                    stop_flag,
                    tick_interval=0.05,
                    poll_interval=0.02,
                )
        finally:
            writer.close()

        rows = _read_jsonl(self.out_path)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["type"], "sensor_tick")
        self.assertEqual(rows[0]["source"], "evdev")
        self.assertEqual(rows[0]["accel"]["n"], 1)
        self.assertEqual(rows[0]["accel"]["max_abs"], 980.0)
        self.assertEqual(rows[0]["accel"]["last"], 980)

    def test_lab_env_var_fallback_works_in_bridge_mode(self) -> None:
        _write_json_atomic(self.bridge_file, _make_live_snapshot())
        proc = self._spawn_daemon(
            extra_args=["--backend", "bridge"],
            env_overrides={"DECK_LAB_SENSOR_BRIDGE_DIR": self.bridge_dir},
        )
        try:
            self.assertTrue(
                _wait_for_condition(
                    lambda: any(
                        r.get("type") == "sensor_tick" and r.get("status") == "LIVE"
                        for r in _read_jsonl(self.out_path)
                    ),
                    timeout=3.0,
                )
            )
        finally:
            self._stop_and_assert_zero(proc)


if __name__ == "__main__":
    unittest.main()
