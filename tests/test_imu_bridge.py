import collections
import fcntl
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
IMU_BRIDGE_PATH = os.path.join(REPO_ROOT, "deck", "lab", "imu_bridge.py")


def _load_imu_bridge():
    spec = importlib.util.spec_from_file_location("imu_bridge", IMU_BRIDGE_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


STATIONARY_DUMP = """\
Captured at: 12:00:00.000
Sensor List:
0x00000001) BMI160 Accelerometer | Bosch | ver: 1 | type: android.sensor.accelerometer(1)
0x00000002) BMI160 Gyroscope | Bosch | ver: 1 | type: android.sensor.gyroscope(4)
Active sensors:
BMI160 Accelerometer (handle=0x00000001, connections=1)
Recent Sensor events:
BMI160 Accelerometer: last 5 events
\t 1 (ts=100.010, wall=12:00:00.010) 0.02, -0.01, 9.81,
\t 2 (ts=100.020, wall=12:00:00.020) 0.03, -0.02, 9.80,
\t 3 (ts=100.030, wall=12:00:00.030) 0.01, -0.01, 9.81,
\t 4 (ts=100.040, wall=12:00:00.040) 0.02,  0.00, 9.82,
\t 5 (ts=100.050, wall=12:00:00.050) 0.02, -0.01, 9.81,
BMI160 Gyroscope: last 3 events
\t 1 (ts=100.010, wall=12:00:00.010) 0.001, -0.002, 0.000,
\t 2 (ts=100.020, wall=12:00:00.020) 0.002, -0.001, 0.001,
\t 3 (ts=100.030, wall=12:00:00.030) 0.000, -0.001, 0.002,
Previous Registrations:
"""

MOVING_DUMP = """\
Recent Sensor events:
QTI Accelerometer Non-wakeup: last 4 events
\t 1 (ts=200.010, wall=12:01:00.010) 0.20, 0.10, 9.80,
\t 2 (ts=200.020, wall=12:01:00.020) 2.50, -1.80, 11.40,
\t 3 (ts=200.030, wall=12:01:00.030) -1.90, 2.20, 8.10,
\t 4 (ts=200.040, wall=12:01:00.040) 3.10, -2.40, 12.20,
QTI Gyroscope Non-wakeup: last 3 events
\t 1 (ts=200.010, wall=12:01:00.010) 0.45, -0.32, 0.18,
\t 2 (ts=200.020, wall=12:01:00.020) 0.55, -0.40, 0.25,
\t 3 (ts=200.030, wall=12:01:00.030) 0.60, -0.38, 0.22,
"""

EMPTY_DUMP = """\
Captured at: 12:02:00.000
Sensor List:
0x00000001) BMI160 Accelerometer | Bosch | ver: 1
Recent Sensor events:
Previous Registrations:
"""


class TestImuBridge(unittest.TestCase):
    def setUp(self):
        self.mod = _load_imu_bridge()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.jsonl = os.path.join(self.tmpdir.name, "sensors.jsonl")
        self.state = os.path.join(self.tmpdir.name, "imu_state.json")
        self.lock = os.path.join(self.tmpdir.name, "imu_bridge.lock")

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_parse_and_compute_stationary(self):
        samples = self.mod.parse_sensorservice(STATIONARY_DUMP)
        self.assertEqual(len(samples["accel"]), 5)
        self.assertEqual(len(samples["gyro"]), 3)

        metrics = self.mod.compute_metrics(samples, accel_window=collections.deque(maxlen=10))
        self.assertEqual(metrics["status"], "LIVE")
        self.assertAlmostEqual(metrics["accel_norm"], 9.81, places=1)
        self.assertLess(metrics["accel_var"], 0.01)
        self.assertLess(metrics["gyro_mag"], 0.01)
        self.assertIs(metrics["stationary"], True)

    def test_parse_and_compute_moving(self):
        samples = self.mod.parse_sensorservice(MOVING_DUMP)
        self.assertEqual(len(samples["accel"]), 4)
        self.assertEqual(len(samples["gyro"]), 3)

        metrics = self.mod.compute_metrics(samples, accel_window=collections.deque(maxlen=10))
        self.assertEqual(metrics["status"], "LIVE")
        self.assertGreater(metrics["accel_var"], 0.5)
        self.assertGreater(metrics["gyro_mag"], 0.5)
        self.assertIs(metrics["stationary"], False)

    def test_zero_mock_standby_when_no_slpi_feed(self):
        samples = self.mod.parse_sensorservice(EMPTY_DUMP)
        self.assertEqual(samples["accel"], [])
        self.assertEqual(samples["gyro"], [])

        metrics = self.mod.compute_metrics(samples)
        self.assertEqual(metrics["status"], "STANDBY_NO_SLPI_FEED")
        self.assertIsNone(metrics["accel_norm"])
        self.assertIsNone(metrics["accel_var"])
        self.assertIsNone(metrics["gyro_mag"])
        self.assertIsNone(metrics["stationary"])

    def test_permission_denial_rejected_as_unusable(self):
        self.assertFalse(self.mod._is_usable_dump("Permission Denial: can't dump sensorservice"))
        self.assertFalse(self.mod._is_usable_dump("Can't find service: sensorservice"))
        self.assertFalse(self.mod._is_usable_dump(""))

    def test_cli_once_with_mock_dumpsys_writes_jsonl_and_atomic_state(self):
        mock_dump = os.path.join(self.tmpdir.name, "mock_sensorservice.sh")
        with open(mock_dump, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\ncat <<'EOF'\n" + STATIONARY_DUMP + "EOF\n")
        os.chmod(mock_dump, 0o700)

        env = os.environ.copy()
        env.update({
            "IMU_OUT_JSONL": self.jsonl,
            "IMU_STATE_FILE": self.state,
            "IMU_LOCK_FILE": self.lock,
            "IMU_DUMPSYS_CMD": mock_dump,
        })
        proc = subprocess.run(
            [sys.executable, IMU_BRIDGE_PATH, "--once"],
            env=env, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(os.path.isfile(self.jsonl))
        self.assertTrue(os.path.isfile(self.state))
        self.assertFalse(os.path.exists(self.state + ".tmp"))

        with open(self.jsonl, "r", encoding="utf-8") as fh:
            lines = [json.loads(ln) for ln in fh if ln.strip()]
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["status"], "LIVE")
        self.assertIs(lines[0]["stationary"], True)

        with open(self.state, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        self.assertEqual(st["status"], "LIVE")
        self.assertEqual(st["samples"]["accel"], 5)

    def test_cli_once_without_dumpsys_emits_standby_and_exits_zero(self):
        env = os.environ.copy()
        env.update({
            "IMU_OUT_JSONL": self.jsonl,
            "IMU_STATE_FILE": self.state,
            "IMU_LOCK_FILE": self.lock,
            "IMU_DUMPSYS_CMD": "/nonexistent/dumpsys_binary",
        })
        proc = subprocess.run(
            [sys.executable, IMU_BRIDGE_PATH, "--once"],
            env=env, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        with open(self.state, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        self.assertEqual(st["status"], "STANDBY_NO_SLPI_FEED")
        self.assertIsNone(st["stationary"])
        self.assertIsNone(st["accel_norm"])

    def test_single_instance_flock(self):
        with open(self.lock, "w", encoding="utf-8") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            env = os.environ.copy()
            env.update({
                "IMU_OUT_JSONL": self.jsonl,
                "IMU_STATE_FILE": self.state,
                "IMU_LOCK_FILE": self.lock,
                "IMU_DUMPSYS_CMD": "/bin/true",
            })
            proc = subprocess.run(
                [sys.executable, IMU_BRIDGE_PATH, "--once"],
                env=env, capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(proc.returncode, 0)
            self.assertFalse(os.path.exists(self.state))


if __name__ == "__main__":
    unittest.main()
