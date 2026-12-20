#!/usr/bin/env python3
"""Unit and integration tests for host USB ADB monitor probe, dead-man timer, and daemon lease."""

import json
import os
import shutil
import signal
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
PROBE_DIR = os.path.join(DECK_DIR, "lab", "wifi_monitor_probe")
for _p in (DECK_DIR, PROBE_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import adb_monitor_probe  # noqa: E402
import monitor_lease  # noqa: E402
import rf_collector  # noqa: E402
import rf_watchdog  # noqa: E402


def _build_radiotap_frame(
    channel_mhz=2437,
    rssi_dbm=-52,
    frame_type=0,
    frame_subtype=8,
    extended_present=False,
):
    """Construct a valid little-endian radiotap v0 + 802.11 frame."""
    # Bits: 3 = CHANNEL (4B, align 2), 5 = DBM_ANTSIGNAL (1B, align 1)
    present = (1 << 3) | (1 << 5)
    if extended_present:
        present |= 0x80000000
    body = b""
    if extended_present:
        body += struct.pack("<I", 0)
    # Offset after header (8 or 12) is already 2-byte aligned for CHANNEL.
    body += struct.pack("<HH", channel_mhz, 0x00A0)
    body += struct.pack("<b", rssi_dbm)
    rt_len = 8 + len(body)
    rt_hdr = struct.pack("<BBHI", 0, 0, rt_len, present) + body
    fc = ((frame_type & 0x3) << 2) | ((frame_subtype & 0xF) << 4)
    dot11 = struct.pack("<HH", fc, 0) + (b"\xff" * 18)
    return rt_hdr + dot11


class TestMonitorLease(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="monitor_lease_test_")
        self.lease_path = os.path.join(self.tmpdir, "monitor_lease.json")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_valid_unexpired_lease_is_active(self):
        now = 1700000000.0
        payload = monitor_lease.build_lease_payload(
            duration_s=30, deadman_s=40, serial="HA0XYZ12", now=now
        )
        with open(self.lease_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)

        lease = monitor_lease.read_active_monitor_lease(self.lease_path, now=now + 5)
        self.assertIsNotNone(lease)
        self.assertEqual(lease["serial"], "HA0XYZ12")
        self.assertAlmostEqual(lease["remaining_s"], 35.0, places=2)
        self.assertTrue(monitor_lease.is_monitor_lease_active(self.lease_path, now=now + 5))

    def test_expired_lease_fails_open(self):
        now = 1700000000.0
        payload = monitor_lease.build_lease_payload(duration_s=30, deadman_s=40, now=now)
        with open(self.lease_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)

        self.assertIsNone(monitor_lease.read_active_monitor_lease(self.lease_path, now=now + 40.0))
        self.assertIsNone(monitor_lease.read_active_monitor_lease(self.lease_path, now=now + 41.0))
        self.assertFalse(monitor_lease.is_monitor_lease_active(self.lease_path, now=now + 41.0))

    def test_missing_malformed_and_excessive_ttl_fail_open(self):
        now = 1700000000.0
        self.assertFalse(monitor_lease.is_monitor_lease_active(self.lease_path, now=now))

        bad_payloads = [
            "",
            "{not valid json",
            json.dumps(["a", "list"]),
            json.dumps({"mode": "con_mode=4"}),  # missing expires_at
            json.dumps({"expires_at": True}),  # bool
            json.dumps({"expires_at": "1700000030"}),  # string
            json.dumps({"expires_at": now + 99999}),  # exceeds MAX_LEASE_TTL_S
            json.dumps({"created_at": now + 50, "expires_at": now + 30}),  # inverted
        ]
        for raw in bad_payloads:
            with open(self.lease_path, "w", encoding="utf-8") as fh:
                fh.write(raw)
            self.assertIsNone(
                monitor_lease.read_active_monitor_lease(self.lease_path, now=now),
                msg=f"Expected fail-open for payload: {raw!r}",
            )

    def test_symlink_lease_fails_open(self):
        real_path = os.path.join(self.tmpdir, "real_lease.json")
        now = 1700000000.0
        with open(real_path, "w", encoding="utf-8") as fh:
            json.dump(monitor_lease.build_lease_payload(duration_s=30, now=now), fh)
        os.symlink(real_path, self.lease_path)
        self.assertFalse(monitor_lease.is_monitor_lease_active(self.lease_path, now=now + 1))

    def test_build_lease_payload_bounds(self):
        with self.assertRaises(ValueError):
            monitor_lease.build_lease_payload(duration_s=0)
        with self.assertRaises(ValueError):
            monitor_lease.build_lease_payload(duration_s=121)
        with self.assertRaises(ValueError):
            monitor_lease.build_lease_payload(duration_s=30, deadman_s=20)
        with self.assertRaises(ValueError):
            monitor_lease.build_lease_payload(duration_s=30, deadman_s=500)


class TestRfCollectorMonitorLease(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_collector_lease_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.out_path = os.path.join(self.tmpdir, "deck_state.json")
        self.lease_path = os.path.join(self.tmpdir, "monitor_lease.json")
        self._orig = {
            "DB": rf_collector.DB,
            "OUT": rf_collector.OUT,
            "MONITOR_LEASE": rf_collector.MONITOR_LEASE,
            "LTE_STATE": rf_collector.LTE_STATE,
            "SIDE": rf_collector.SIDE,
            "OUI": rf_collector.OUI,
            "SOCK": rf_collector.SOCK,
            "SCAN_S": rf_collector.SCAN_S,
        }
        rf_collector.DB = self.db_path
        rf_collector.OUT = self.out_path
        rf_collector.MONITOR_LEASE = self.lease_path
        rf_collector.LTE_STATE = os.path.join(self.tmpdir, "lte_state.json")
        rf_collector.SIDE = os.path.join(self.tmpdir, "rf_state.json")
        rf_collector.OUI = os.path.join(self.tmpdir, "oui.txt")
        rf_collector.SOCK = os.path.join(self.tmpdir, "wlan0.sock")
        rf_collector.SCAN_S = 1

    def tearDown(self):
        for k, v in self._orig.items():
            setattr(rf_collector, k, v)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_wifi_poll_pauses_and_skips_wpa_and_dumpsys_during_lease(self):
        with open(self.lease_path, "w", encoding="utf-8") as fh:
            json.dump(monitor_lease.build_lease_payload(duration_s=30, deadman_s=40), fh)

        db = rf_collector.db_init()
        try:
            st = {}
            with mock.patch("rf_collector.wpa") as mock_wpa, \
                 mock.patch("rf_collector.dumpsys_bss") as mock_dumpsys, \
                 mock.patch("rf_collector.wifiscan_poll") as mock_wifiscan:
                rf_collector.wifi_poll(db, {}, st)

            self.assertEqual(st["wifi"], "PAUSED_MONITOR_MODE")
            self.assertIn("wifi_monitor_lease_until", st)
            mock_wpa.assert_not_called()
            mock_dumpsys.assert_not_called()
            mock_wifiscan.assert_not_called()
        finally:
            db.close()

    def test_main_writes_paused_monitor_mode_and_issues_zero_scans(self):
        with open(self.lease_path, "w", encoding="utf-8") as fh:
            json.dump(monitor_lease.build_lease_payload(duration_s=30, deadman_s=40), fh)

        def stop_after_one_cycle(_sec):
            raise KeyboardInterrupt()

        with mock.patch("rf_collector.wpa") as mock_wpa, \
             mock.patch("rf_collector.dumpsys_bss") as mock_dumpsys, \
             mock.patch("rf_collector.ensure_socks_mount") as mock_mount, \
             mock.patch("rf_collector.time.sleep", side_effect=stop_after_one_cycle):
            with self.assertRaises(KeyboardInterrupt):
                rf_collector.main()

        mock_wpa.assert_not_called()
        mock_dumpsys.assert_not_called()
        mock_mount.assert_not_called()
        with open(self.out_path, "r", encoding="utf-8") as fh:
            state = json.load(fh)
        self.assertEqual(state["wifi"], "PAUSED_MONITOR_MODE")

    def test_expired_lease_fails_open_to_normal_wifi_poll(self):
        past = time.time() - 100.0
        with open(self.lease_path, "w", encoding="utf-8") as fh:
            json.dump(monitor_lease.build_lease_payload(duration_s=10, deadman_s=15, now=past), fh)

        db = rf_collector.db_init()
        try:
            st = {}
            with mock.patch("rf_collector.wifiscan_poll", return_value=False), \
                 mock.patch("rf_collector.wpa", return_value="bssid / frequency / signal level / flags / ssid\n") as mock_wpa:
                rf_collector.wifi_poll(db, {}, st)
            mock_wpa.assert_called_once_with("SCAN_RESULTS")
            self.assertEqual(st["wifi"], "LIVE")
        finally:
            db.close()


class TestRfWatchdogMonitorLease(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_watchdog_lease_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.state_path = os.path.join(self.tmpdir, "deck_state.json")
        self.base_path = os.path.join(self.tmpdir, "watchdog.json")
        self.out_path = os.path.join(self.tmpdir, "watchdog_state.json")
        self.lease_path = os.path.join(self.tmpdir, "monitor_lease.json")
        self.token_path = os.path.join(self.tmpdir, "ha_token")

        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS wifi "
            "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)"
        )
        conn.execute("CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL)")
        conn.execute("CREATE TABLE IF NOT EXISTS events (ts REAL, src TEXT, kind TEXT, data TEXT)")
        conn.commit()
        conn.close()

        with open(self.state_path, "w", encoding="utf-8") as fh:
            json.dump({"wifi": "PAUSED_MONITOR_MODE"}, fh)
        with open(self.token_path, "w", encoding="utf-8") as fh:
            fh.write("test-ha-token\n")

        self._orig = {
            "DB": rf_watchdog.DB,
            "STATE": rf_watchdog.STATE,
            "BASE": rf_watchdog.BASE,
            "OUT": rf_watchdog.OUT,
            "WD_RESET": rf_watchdog.WD_RESET,
            "LTE_STATE": rf_watchdog.LTE_STATE,
            "MIB_OBS": rf_watchdog.MIB_OBS,
            "PAGING_OBS": rf_watchdog.PAGING_OBS,
            "MONITOR_LEASE": rf_watchdog.MONITOR_LEASE,
            "HA_URL": rf_watchdog.HA_URL,
            "HA_TOKEN_FILE": rf_watchdog.HA_TOKEN_FILE,
            "_hb": rf_watchdog._hb,
        }
        rf_watchdog.stop_ha_worker(timeout=2.0, drain=False)
        rf_watchdog.DB = self.db_path
        rf_watchdog.STATE = self.state_path
        rf_watchdog.BASE = self.base_path
        rf_watchdog.OUT = self.out_path
        rf_watchdog.WD_RESET = os.path.join(self.tmpdir, "wd_reset")
        rf_watchdog.LTE_STATE = os.path.join(self.tmpdir, "lte_state.json")
        rf_watchdog.MIB_OBS = os.path.join(self.tmpdir, "mib_obs.json")
        rf_watchdog.PAGING_OBS = os.path.join(self.tmpdir, "paging_obs.json")
        rf_watchdog.MONITOR_LEASE = self.lease_path
        rf_watchdog.HA_URL = "http://192.168.137.1:8123"
        rf_watchdog.HA_TOKEN_FILE = self.token_path
        rf_watchdog._hb = 0

    def tearDown(self):
        rf_watchdog.stop_ha_worker(timeout=2.0, drain=False)
        for k, v in self._orig.items():
            setattr(rf_watchdog, k, v)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_watchdog_defers_ha_http_and_keeps_consec_fails_zero_during_lease(self):
        with open(self.lease_path, "w", encoding="utf-8") as fh:
            json.dump(monitor_lease.build_lease_payload(duration_s=30, deadman_s=40), fh)

        now_ts = time.time()
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
            ("aa:bb:cc:dd:ee:01", "LeaseTestAP", 1, 2412, -55, "WPA2", "Vendor", now_ts, now_ts),
        )
        conn.commit()
        conn.close()

        with mock.patch("rf_watchdog.urllib.request.urlopen") as mock_urlopen:
            base, alerts, _ = rf_watchdog.run_cycle({"bssids": {}, "ssid_bss": {}}, [], dirty=False)
            # Direct ha_push and _ha_deliver during lease must also be no-ops.
            self.assertFalse(rf_watchdog.ha_push("sensor.rfdeck_link", "LIVE", {}))
            rf_watchdog._ha_deliver("sensor.rfdeck_link", "LIVE", {})
            rf_watchdog.stop_ha_worker(timeout=2.0, drain=True)

        mock_urlopen.assert_not_called()
        self.assertEqual(rf_watchdog._ha_consec_fails, 0)
        self.assertEqual(rf_watchdog._ha_cooldown_until, 0.0)
        self.assertEqual(len(alerts), 1)
        self.assertNotIn("_pushed", alerts[0])

        with open(self.out_path, "r", encoding="utf-8") as fh:
            wd_state = json.load(fh)
        self.assertEqual(wd_state.get("ha_delivery"), "DEFERRED_MONITOR_MODE")

        # Once lease is removed, the deferred alert is pushed cleanly on the next cycle.
        os.unlink(self.lease_path)
        pushed_urls = []

        def fake_urlopen(req, timeout=None):
            pushed_urls.append(req.full_url)
            resp = mock.MagicMock()
            resp.__enter__.return_value = resp
            resp.read.return_value = b"{}"
            return resp

        with mock.patch("rf_watchdog.urllib.request.urlopen", side_effect=fake_urlopen):
            base, alerts, _ = rf_watchdog.run_cycle(base, alerts, dirty=False)
            rf_watchdog.stop_ha_worker(timeout=2.0, drain=True)

        self.assertTrue(any("192.168.137.1:8123/api/states/sensor.rfdeck_alert" in u for u in pushed_urls))
        self.assertIn("_pushed", alerts[0])
        self.assertEqual(rf_watchdog._ha_consec_fails, 0)


class TestAdbTransportEnforcement(unittest.TestCase):
    def test_refuses_ssh_environment(self):
        for var in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"):
            with self.assertRaises(adb_monitor_probe.TransportError) as ctx:
                adb_monitor_probe.check_ssh_environment({var: "192.168.137.1 54321 192.168.137.2 22"})
            self.assertIn(var, str(ctx.exception))

        # Clean env passes
        adb_monitor_probe.check_ssh_environment({})

    def test_parse_and_select_usb_only_device(self):
        sample = (
            "List of devices attached\n"
            "192.168.137.50:5555    device product:tb_x704v model:Lenovo_TB_X704V transport_id:2\n"
            "adb-HA0XYZ12-ab12._adb-tls-connect._tcp device product:tb_x704v transport_id:3\n"
            "HA0XYZ12               device usb:1-2.4 product:tb_x704v model:Lenovo_TB_X704V device:tb_x704v transport_id:1\n"
        )
        devices = adb_monitor_probe.parse_adb_devices_long(sample)
        self.assertEqual(len(devices), 3)
        self.assertFalse(devices[0]["is_usb"])
        self.assertFalse(devices[1]["is_usb"])
        self.assertTrue(devices[2]["is_usb"])

        selected = adb_monitor_probe.select_usb_adb_device(devices)
        self.assertEqual(selected["serial"], "HA0XYZ12")
        self.assertEqual(selected["usb"], "1-2.4")

    def test_refuses_wifi_only_and_missing_and_offline_devices(self):
        wifi_only = adb_monitor_probe.parse_adb_devices_long(
            "List of devices attached\n"
            "192.168.137.50:5555 device product:tb_x704v transport_id:2\n"
        )
        with self.assertRaises(adb_monitor_probe.TransportError):
            adb_monitor_probe.select_usb_adb_device(wifi_only)

        with self.assertRaises(adb_monitor_probe.TransportError):
            adb_monitor_probe.select_usb_adb_device(wifi_only, requested_serial="192.168.137.50:5555")

        offline_usb = adb_monitor_probe.parse_adb_devices_long(
            "List of devices attached\n"
            "HA0XYZ12 offline usb:1-2 transport_id:1\n"
        )
        with self.assertRaises(adb_monitor_probe.TransportError):
            adb_monitor_probe.select_usb_adb_device(offline_usb)

        with self.assertRaises(adb_monitor_probe.TransportError):
            adb_monitor_probe.select_usb_adb_device([])

    def test_refuses_ssh_before_touching_sysfs_or_lease(self):
        with mock.patch("adb_monitor_probe.subprocess.run") as mock_run:
            with self.assertRaises(adb_monitor_probe.TransportError):
                adb_monitor_probe.run_probe(env={"SSH_CONNECTION": "10.0.0.1 1234 10.0.0.2 22"})
        mock_run.assert_not_called()

    def test_validate_window_bounds(self):
        self.assertEqual(adb_monitor_probe.validate_window(30, 10), (30.0, 40.0))
        with self.assertRaises(ValueError):
            adb_monitor_probe.validate_window(0, 10)
        with self.assertRaises(ValueError):
            adb_monitor_probe.validate_window(121, 10)
        with self.assertRaises(ValueError):
            adb_monitor_probe.validate_window(120, 61)


class TestDeadmanTimerRecovery(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="deadman_probe_test_")
        self.con_mode_path = os.path.join(self.tmpdir, "con_mode")
        self.lease_path = os.path.join(self.tmpdir, "monitor_lease.json")
        self.fake_adb = os.path.join(self.tmpdir, "adb")

        with open(self.con_mode_path, "w", encoding="utf-8") as fh:
            fh.write("0\n")

        # Fake adb executable that simulates a verified USB device and executes `shell` locally.
        shim = (
            "#!/bin/sh\n"
            "if [ \"$1\" = \"-s\" ]; then shift 2; fi\n"
            "if [ \"$1\" = \"devices\" ]; then\n"
            "  printf 'List of devices attached\\nHA0TESTUSB device usb:1-4 model:Lenovo_TB_X704V transport_id:1\\n'\n"
            "  exit 0\n"
            "fi\n"
            "if [ \"$1\" = \"shell\" ]; then\n"
            "  shift\n"
            "  exec /bin/sh -c \"$*\"\n"
            "fi\n"
            "exit 1\n"
        )
        with open(self.fake_adb, "w", encoding="utf-8") as fh:
            fh.write(shim)
        os.chmod(self.fake_adb, os.stat(self.fake_adb).st_mode | stat.S_IXUSR)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_sigkill_mid_window_still_triggers_deadman_restore(self):
        # Launch the real host probe CLI with a 1.5s capture and 1.0s grace (dead-man = 2.5s),
        # using a remote-python stub that sleeps so we can SIGKILL the host mid-window.
        sleep_py = os.path.join(self.tmpdir, "slow_py")
        with open(sleep_py, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\nsleep 15\n")
        os.chmod(sleep_py, os.stat(sleep_py).st_mode | stat.S_IXUSR)

        clean_env = {k: v for k, v in os.environ.items() if k not in adb_monitor_probe.SSH_ENV_VARS}
        proc = subprocess.Popen(
            [
                sys.executable,
                os.path.join(PROBE_DIR, "adb_monitor_probe.py"),
                "--adb-bin", self.fake_adb,
                "--duration", "1.5",
                "--deadman-grace", "1.0",
                "--con-mode-path", self.con_mode_path,
                "--lease-path", self.lease_path,
                "--no-su",
                "--no-wifi-restore",
                "--remote-python", sleep_py,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=clean_env,
        )

        try:
            # Wait until con_mode=4 is written and lease file exists.
            switched = False
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                try:
                    val = open(self.con_mode_path, "r", encoding="utf-8").read().strip()
                except OSError:
                    val = ""
                if val == "4" and os.path.exists(self.lease_path):
                    switched = True
                    break
                time.sleep(0.05)
            self.assertTrue(switched, "Probe did not reach con_mode=4 + lease state in time")

            # Abruptly kill host probe (simulating host crash / USB cable disconnect).
            proc.send_signal(signal.SIGKILL)
            proc.wait(timeout=3.0)

            # Detached on-device dead-man timer must restore con_mode=0 and delete lease within deadline.
            restored = False
            restore_deadline = time.monotonic() + 6.0
            while time.monotonic() < restore_deadline:
                val = open(self.con_mode_path, "r", encoding="utf-8").read().strip()
                if val == "0" and not os.path.exists(self.lease_path):
                    restored = True
                    break
                time.sleep(0.1)
            self.assertTrue(
                restored,
                f"Dead-man timer did not restore state: con_mode={open(self.con_mode_path).read().strip()!r}, "
                f"lease_exists={os.path.exists(self.lease_path)}",
            )
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2.0)


class TestRadiotapAndDiagnostics(unittest.TestCase):
    def test_parse_valid_radiotap_beacon_and_extended_data(self):
        beacon = _build_radiotap_frame(channel_mhz=2437, rssi_dbm=-52, frame_type=0, frame_subtype=8)
        parsed = adb_monitor_probe.parse_radiotap_frame(beacon)
        self.assertTrue(parsed["valid"])
        self.assertEqual(parsed["channel_mhz"], 2437)
        self.assertEqual(parsed["rssi_dbm"], -52)
        self.assertEqual(parsed["frame_type_name"], "mgmt")
        self.assertEqual(parsed["frame_subtype"], 8)

        ext_data = _build_radiotap_frame(
            channel_mhz=5180, rssi_dbm=-67, frame_type=2, frame_subtype=0, extended_present=True
        )
        parsed2 = adb_monitor_probe.parse_radiotap_frame(ext_data)
        self.assertTrue(parsed2["valid"])
        self.assertEqual(parsed2["channel_mhz"], 5180)
        self.assertEqual(parsed2["rssi_dbm"], -67)
        self.assertEqual(parsed2["frame_type_name"], "data")

    def test_parse_invalid_radiotap_frames(self):
        self.assertFalse(adb_monitor_probe.parse_radiotap_frame(b"\x00\x00")["valid"])
        # Version != 0
        bad_ver = struct.pack("<BBHI", 1, 0, 8, 0) + b"\x80\x00"
        self.assertFalse(adb_monitor_probe.parse_radiotap_frame(bad_ver)["valid"])
        # Length larger than buffer
        bad_len = struct.pack("<BBHI", 0, 0, 64, 0) + b"\x80\x00"
        self.assertFalse(adb_monitor_probe.parse_radiotap_frame(bad_len)["valid"])

    def test_dmesg_diagnostics_and_fallback_patch_classification(self):
        dmesg = (
            "[  102.111] wlan: [1234:E :HDD] hdd_set_conparam: invalid con_mode 4\n"
            "[  102.112] wlan: [1234:E :HDD] hdd_open_adapter: failed to open monitor adapter (-95)\n"
            "[  102.113] wcnss_wlan: firmware does not support monitor mode\n"
        )
        diag = adb_monitor_probe.analyze_dmesg_diagnostics(dmesg)
        self.assertTrue(diag["firmware_rejected"])
        self.assertGreaterEqual(len(diag["rejection_signatures"]), 2)

        report = adb_monitor_probe.classify_probe_result(
            device={"serial": "HA0XYZ12", "usb": "1-2", "model": "Lenovo_TB_X704V"},
            duration_s=30.0,
            deadman_s=40.0,
            lease_path=adb_monitor_probe.DEFAULT_LEASE_PATH,
            iface="wlan0",
            con_mode_before="0",
            con_mode_during="0",
            con_mode_after="0",
            con_mode_write_ok=False,
            con_mode_write_error="EINVAL",
            arphrd_type=1,
            capture_result={"frames_total": 0, "radiotap_valid": 0},
            dmesg_diag=diag,
            deadman_armed=True,
            deadman_pid=4321,
            deadman_cancelled=True,
        )
        self.assertEqual(report["status"], "FIRMWARE_REJECTED_CON_MODE_4")
        self.assertTrue(report["fallback_patch"]["required"])
        self.assertEqual(report["fallback_patch"]["path"], adb_monitor_probe.FALLBACK_PATCH_RELPATH)
        self.assertTrue(report["con_mode"]["restored"])

        patch_abs = os.path.join(REPO_ROOT, report["fallback_patch"]["path"])
        self.assertTrue(os.path.isfile(patch_abs))
        patch_text = open(patch_abs, "r", encoding="utf-8").read()
        self.assertIn("wlan_hdd_main.c", patch_text)
        self.assertIn("ARPHRD_IEEE80211_RADIOTAP", patch_text)
        self.assertIn("FEATURE_WLAN_MONITOR_MODE", patch_text)


if __name__ == "__main__":
    unittest.main()
