import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
LAB_BLE_POLL = os.path.join(DECK_DIR, "lab", "ble_poll.sh")
DEPLOY_BLE_POLL = os.path.join(DECK_DIR, "ble_poll.sh")
RF_COLLECTOR_PATH = os.path.join(DECK_DIR, "rf_collector.py")
DECK_SUPERVISOR_PATH = os.path.join(DECK_DIR, "deck_supervisor.py")
DECK_SERVER_PATH = os.path.join(DECK_DIR, "deck_server.py")


def _load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


BT_ACTIVE_DUMP = """\
Bluetooth Status
  enabled: true
  state: ON
  address: 11:22:33:44:55:66
  name: TB-X704V

BluetoothLeScanner:
  ScanResult{device=AA:BB:CC:DD:EE:01, name=LabBeaconA, rssi=-62}
  ScanResult{device=AA:BB:CC:DD:EE:02, name=null, rssi=-78}
  CachedBluetoothDevice: addr=AA:BB:CC:DD:EE:01 rssi=-60
"""

BT_LOCKED_DUMP = """\
Bluetooth Status
  enabled: false
  state: OFF
  address: 11:22:33:44:55:66
"""


class TestBlePollAndCollector(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.ble_state = os.path.join(self.tmpdir.name, "ble_state.json")
        self.imu_state = os.path.join(self.tmpdir.name, "imu_state.json")
        self.ble_lock = os.path.join(self.tmpdir.name, "ble_poll.lock")
        self.db_path = os.path.join(self.tmpdir.name, "rf.db")

    def tearDown(self):
        self.tmpdir.cleanup()

    def _make_mock_cmd(self, name, body):
        p = os.path.join(self.tmpdir.name, name)
        with open(p, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\ncat <<'EOF'\n" + body + "EOF\n")
        os.chmod(p, 0o700)
        return p

    def test_lab_and_deployed_ble_poll_are_regular_identical_files(self):
        self.assertTrue(os.path.isfile(LAB_BLE_POLL))
        self.assertFalse(os.path.islink(LAB_BLE_POLL))
        self.assertTrue(os.path.isfile(DEPLOY_BLE_POLL))
        self.assertFalse(os.path.islink(DEPLOY_BLE_POLL))
        with open(LAB_BLE_POLL, "rb") as f1, open(DEPLOY_BLE_POLL, "rb") as f2:
            self.assertEqual(f1.read(), f2.read())

    def test_ble_poll_live_and_standby_recovery(self):
        # 1. Bluetooth locked/disabled -> STANDBY_STACK_LOCKED
        locked_cmd = self._make_mock_cmd("bt_locked.sh", BT_LOCKED_DUMP)
        env = os.environ.copy()
        env.update({
            "BLE_STATE_FILE": self.ble_state,
            "BLE_LOCK_FILE": self.ble_lock,
            "BLE_DUMPSYS_CMD": locked_cmd,
            "BLE_CMD_STATUS": "/bin/false",
            "BLE_PYTHON_BIN": sys.executable,
        })
        proc = subprocess.run(
            ["/bin/sh", DEPLOY_BLE_POLL, "--once"],
            env=env, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        with open(self.ble_state, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        self.assertEqual(st["status"], "STANDBY_STACK_LOCKED")
        self.assertEqual(st["devices"], [])
        self.assertFalse(st["adapter_enabled"])

        # 2. Bluetooth active -> LIVE with real beacons, local adapter MAC excluded
        active_cmd = self._make_mock_cmd("bt_active.sh", BT_ACTIVE_DUMP)
        env["BLE_DUMPSYS_CMD"] = active_cmd
        proc = subprocess.run(
            ["/bin/sh", DEPLOY_BLE_POLL, "--once"],
            env=env, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(os.path.exists(self.ble_state + ".tmp"))
        with open(self.ble_state, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        self.assertEqual(st["status"], "LIVE")
        self.assertTrue(st["adapter_enabled"])
        macs = {d["mac"]: d for d in st["devices"]}
        self.assertNotIn("11:22:33:44:55:66", macs)
        self.assertIn("AA:BB:CC:DD:EE:01", macs)
        self.assertIn("AA:BB:CC:DD:EE:02", macs)
        self.assertEqual(macs["AA:BB:CC:DD:EE:01"]["rssi"], -60)
        self.assertEqual(macs["AA:BB:CC:DD:EE:01"]["name"], "LabBeaconA")
        self.assertEqual(macs["AA:BB:CC:DD:EE:02"]["rssi"], -78)
        self.assertEqual(macs["AA:BB:CC:DD:EE:02"]["name"], "")

    def test_rf_collector_ble_and_imu_ingestion_and_freshness(self):
        rf = _load_module("rf_collector_test", RF_COLLECTOR_PATH)
        rf.DB = self.db_path
        rf.BLE_STATE = self.ble_state
        rf.IMU_STATE = self.imu_state
        rf.HIST_T.clear()

        db = rf.db_init()
        try:
            now = 1700000000.0
            oui = {"AABBCC": "TestVendor"}

            # Missing files -> honest STANDBY
            st = {}
            rf.ble_poll(db, oui, st, now=now)
            rf.imu_poll(st, now=now)
            self.assertEqual(st["ble"], "STANDBY_STACK_LOCKED")
            self.assertEqual(st["ble_devices"], 0)
            self.assertEqual(st["imu"], "STANDBY_NO_SLPI_FEED")
            self.assertIsNone(st["imu_stationary"])

            # Fresh LIVE BLE + IMU state files -> LIVE + persisted in rf.db ble table
            with open(self.ble_state, "w", encoding="utf-8") as fh:
                json.dump({
                    "ts": now - 5,
                    "status": "LIVE",
                    "src": "dumpsys_bluetooth_manager",
                    "devices": [
                        {"mac": "AA:BB:CC:DD:EE:01", "rssi": -64, "name": "Beacon1", "ts": now - 5},
                    ],
                }, fh)
            with open(self.imu_state, "w", encoding="utf-8") as fh:
                json.dump({
                    "ts": now - 1,
                    "status": "LIVE",
                    "accel_norm": 9.81,
                    "accel_var": 0.0002,
                    "gyro_mag": 0.003,
                    "stationary": True,
                }, fh)

            st = {}
            rf.ble_poll(db, oui, st, now=now)
            rf.imu_poll(st, now=now)
            self.assertEqual(st["ble"], "LIVE")
            self.assertEqual(st["ble_devices"], 1)
            self.assertEqual(st["imu"], "LIVE")
            self.assertIs(st["imu_stationary"], True)
            self.assertAlmostEqual(st["imu_accel_norm"], 9.81)

            rows = db.execute("SELECT mac, name, rssi, vendor FROM ble").fetchall()
            self.assertEqual(rows, [("AA:BB:CC:DD:EE:01", "Beacon1", -64, "TestVendor")])

            evts = db.execute("SELECT src, kind, data FROM events WHERE src='ble'").fetchall()
            self.assertEqual(len(evts), 1)
            self.assertEqual(evts[0][1], "new_ble")

            # Stale files -> clean transition back to STANDBY_*
            st_stale = {}
            rf.ble_poll(db, oui, st_stale, now=now + 120)
            rf.imu_poll(st_stale, now=now + 120)
            self.assertEqual(st_stale["ble"], "STANDBY_STACK_LOCKED")
            self.assertEqual(st_stale["ble_devices"], 0)
            self.assertEqual(st_stale["imu"], "STANDBY_NO_SLPI_FEED")
            self.assertIsNone(st_stale["imu_stationary"])
        finally:
            db.close()

    def test_supervisor_and_server_register_imu_and_ble_poll(self):
        sup = _load_module("deck_supervisor_test", DECK_SUPERVISOR_PATH)
        self.assertIn("/root/deck/lab/imu_bridge.py", sup.DAEMONS)

        srv = _load_module("deck_server_test", DECK_SERVER_PATH)
        # Launch a short-lived ble_poll.sh background process and verify estate() sees it (> 0)
        locked_cmd = self._make_mock_cmd("bt_locked2.sh", BT_LOCKED_DUMP)
        env = os.environ.copy()
        env.update({
            "BLE_STATE_FILE": self.ble_state,
            "BLE_LOCK_FILE": self.ble_lock,
            "BLE_DUMPSYS_CMD": locked_cmd,
            "BLE_CMD_STATUS": "/bin/false",
            "BLE_POLL_INTERVAL_S": "5",
            "BLE_PYTHON_BIN": sys.executable,
        })
        proc = subprocess.Popen(["/bin/sh", DEPLOY_BLE_POLL], env=env)
        try:
            time.sleep(0.3)
            est = srv.estate()
            self.assertGreater(est["daemons"]["ble_poll"], 0)
            self.assertIn("imu_bridge", est["daemons"])
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


if __name__ == "__main__":
    unittest.main()
