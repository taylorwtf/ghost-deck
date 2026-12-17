#!/usr/bin/env python3
"""Tests for explicit LIVE allowlist and graceful STANDBY across the Ghost Deck stack."""

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
LTE_DIR = os.path.join(DECK_DIR, "lte")
for p in (DECK_DIR, LTE_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import deck_server  # noqa: E402
import rf_watchdog  # noqa: E402
import lte_watch  # noqa: E402
import sensor_daemon  # noqa: E402


class TestDeckServerStandby(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_standby_test_")
        self.sent_dir = os.path.join(self.tmpdir, "edge-core")
        self.usb_ring = os.path.join(self.tmpdir, "usb_ring")
        self.ring_dir = os.path.join(self.tmpdir, "ring")
        os.makedirs(self.sent_dir, exist_ok=True)
        os.makedirs(self.usb_ring, exist_ok=True)
        os.makedirs(self.ring_dir, exist_ok=True)

        self.missing_db = os.path.join(self.tmpdir, "does_not_exist_rf.db")
        self.token_file = os.path.join(self.tmpdir, "deck_token")
        self.token = "standby-test-token-0123456789abcdef"
        with open(self.token_file, "w", encoding="utf-8") as fh:
            fh.write(self.token + "\n")
        os.chmod(self.token_file, 0o600)

        self._orig = {
            "RFDB": deck_server.RFDB,
            "SENT": deck_server.SENT,
            "USB_RING": deck_server.USB_RING,
            "RING_DIR": deck_server.RING_DIR,
            "AUTH_TOKEN": deck_server.AUTH_TOKEN,
            "DECK_TOKEN_FILE": deck_server.DECK_TOKEN_FILE,
        }
        deck_server.RFDB = self.missing_db
        deck_server.SENT = self.sent_dir
        deck_server.USB_RING = self.usb_ring
        deck_server.RING_DIR = self.ring_dir
        deck_server.DECK_TOKEN_FILE = self.token_file
        deck_server.AUTH_TOKEN = self.token

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        for k, v in self._orig.items():
            setattr(deck_server, k, v)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get_json(self, path):
        req = urllib.request.Request(
            self.base_url + path,
            headers={"Authorization": f"Bearer {self.token}"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_zero_byte_usb_ring_sets_standby_idle(self):
        with open(os.path.join(self.sent_dir, "deck_state.json"), "w") as fh:
            json.dump({"ts": time.strftime("%FT%T%z"), "lte": "UNAVAILABLE", "lte_cells": []}, fh)
        zero_file = os.path.join(self.usb_ring, "empty.dlf")
        open(zero_file, "wb").close()

        bundle = deck_server.s2_bundle()
        self.assertEqual(bundle["state"]["lte"], "STANDBY_IDLE")
        self.assertEqual(bundle["state"]["lte_diag_bytes"], 0)

    def test_nonzero_fresh_usb_ring_sets_diag_live_via_usb(self):
        with open(os.path.join(self.sent_dir, "deck_state.json"), "w") as fh:
            json.dump({"ts": time.strftime("%FT%T%z"), "lte": "UNAVAILABLE", "lte_cells": []}, fh)
        data_file = os.path.join(self.usb_ring, "live.dlf")
        with open(data_file, "wb") as fh:
            fh.write(b"DIAG_PAYLOAD_BYTES")

        bundle = deck_server.s2_bundle()
        self.assertEqual(bundle["state"]["lte"], "DIAG_LIVE_VIA_USB")
        self.assertEqual(bundle["state"]["lte_diag_bytes"], len(b"DIAG_PAYLOAD_BYTES"))

    def test_stale_decoded_cells_not_merged(self):
        with open(os.path.join(self.sent_dir, "deck_state.json"), "w") as fh:
            json.dump({"ts": time.strftime("%FT%T%z"), "lte": "STANDBY_IDLE", "lte_cells": []}, fh)
        dec_path = os.path.join(self.sent_dir, "decoded_cells.json")
        with open(dec_path, "w") as fh:
            json.dump([{"pci": 101, "earfcn": 2100}], fh)
        stale_mtime = time.time() - 950
        os.utime(dec_path, (stale_mtime, stale_mtime))

        bundle = deck_server.s2_bundle()
        self.assertEqual(bundle["state"]["lte_cells"], [])

    def test_fresh_decoded_cells_filters_expired_cell_timestamps(self):
        now = time.time()
        with open(os.path.join(self.sent_dir, "deck_state.json"), "w") as fh:
            json.dump({"ts": time.strftime("%FT%T%z"), "lte": "DIAG_SIB_LIVE", "lte_cells": []}, fh)
        dec_path = os.path.join(self.sent_dir, "decoded_cells.json")
        with open(dec_path, "w") as fh:
            json.dump([
                {"pci": 101, "earfcn": 2100, "t": now - 1000},
                {"pci": 202, "earfcn": 2200, "t": now - 60},
            ], fh)

        bundle = deck_server.s2_bundle()
        self.assertEqual(len(bundle["state"]["lte_cells"]), 1)
        self.assertEqual(bundle["state"]["lte_cells"][0]["pci"], 202)

    def test_missing_rfdb_endpoints_return_200_standby(self):
        endpoints = [
            ("/api/insights", ("status", "now", "contacts", "arrivals", "approaching", "receding")),
            ("/api/field", ("status", "t0", "t1", "mins", "keys", "evts", "watch")),
            ("/api/contact?key=w:aa", ("status", "key", "hist", "facts", "note", "watch", "active_days_7d")),
            ("/api/hists", ("status",)),
            ("/api/meta", ("status", "watch", "occ", "presence_1h", "hist_rows")),
        ]
        for path, expected_keys in endpoints:
            with self.subTest(path=path):
                status, payload = self._get_json(path)
                self.assertEqual(status, 200)
                self.assertEqual(payload.get("status"), "STANDBY")
                for key in expected_keys:
                    self.assertIn(key, payload)


class TestRfWatchdogLinkState(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_watchdog_test_")
        self.state_path = os.path.join(self.tmpdir, "deck_state.json")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_missing_state_file_is_standby(self):
        self.assertEqual(rf_watchdog.compute_link_state(self.state_path), "STANDBY")

    def test_stale_state_file_is_standby_even_with_live_sensor(self):
        with open(self.state_path, "w") as fh:
            json.dump({"wifi": "LIVE"}, fh)
        old = time.time() - 1000
        os.utime(self.state_path, (old, old))
        self.assertEqual(rf_watchdog.compute_link_state(self.state_path), "STANDBY")

    def test_non_allowlisted_states_return_standby(self):
        with open(self.state_path, "w") as fh:
            json.dump({
                "ts": time.strftime("%FT%T%z"),
                "wifi": "UNAVAILABLE",
                "lte": "DIAG_SILENT",
                "ble": "",
                "gnss": None,
                "rtl_sdr": "PRESENT_NO_KERNEL_DRIVER",
            }, fh)
        self.assertEqual(rf_watchdog.compute_link_state(self.state_path), "STANDBY")

    def test_allowlisted_live_tokens_return_live(self):
        for token in ("LIVE", "OK", "DIAG_SIB_LIVE", "DIAG_LIVE_VIA_USB", "WS LIVE", "MOUNTED", "CAPTURE_ARMED"):
            with self.subTest(token=token):
                with open(self.state_path, "w") as fh:
                    json.dump({
                        "ts": time.strftime("%FT%T%z"),
                        "wifi": "STANDBY",
                        "lte": token,
                        "ble": "STANDBY_STACK_LOCKED",
                        "gnss": "STANDBY_NO_CLIENT_PATH",
                        "rtl_sdr": "STANDBY_NOT_PRESENT",
                    }, fh)
                self.assertEqual(rf_watchdog.compute_link_state(self.state_path), "LIVE")

    def test_watchdog_main_pushes_standby_for_standby_sensors(self):
        db_path = os.path.join(self.tmpdir, "rf.db")
        conn = sqlite3.connect(db_path)
        conn.execute("CREATE TABLE wifi (bssid TEXT, ssid TEXT, mhz INT, rssi INT, cipher TEXT, last REAL)")
        conn.execute("CREATE TABLE watch (key TEXT, ts REAL)")
        conn.execute("CREATE TABLE events (ts REAL, src TEXT, kind TEXT, data TEXT)")
        conn.commit()
        conn.close()

        with open(self.state_path, "w") as fh:
            json.dump({
                "ts": time.strftime("%FT%T%z"),
                "wifi": "STANDBY",
                "lte": "DIAG_UNAVAILABLE",
                "ble": "STANDBY_STACK_LOCKED",
                "gnss": "STANDBY_NO_CLIENT_PATH",
                "rtl_sdr": "PRESENT_NO_KERNEL_DRIVER",
            }, fh)

        pushed = []

        class _StopLoop(Exception):
            pass

        with mock.patch.object(rf_watchdog, "DB", db_path), \
             mock.patch.object(rf_watchdog, "STATE", self.state_path), \
             mock.patch.object(rf_watchdog, "BASE", os.path.join(self.tmpdir, "wd.json")), \
             mock.patch.object(rf_watchdog, "OUT", os.path.join(self.tmpdir, "wd_out.json")), \
             mock.patch.object(rf_watchdog, "_hb", 0), \
             mock.patch.object(rf_watchdog, "ha_push", side_effect=lambda e, s, a: pushed.append((e, s, a))), \
             mock.patch.object(rf_watchdog.time, "sleep", side_effect=_StopLoop):
            with self.assertRaises(_StopLoop):
                rf_watchdog.main()

        link_pushes = [p for p in pushed if p[0] == "sensor.rfdeck_link"]
        self.assertEqual(len(link_pushes), 1)
        self.assertEqual(link_pushes[0][1], "STANDBY")


class TestHardwareDaemonsStandby(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_daemon_test_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_lte_watch_enters_standby_loop_without_exit_1(self):
        state_file = os.path.join(self.tmpdir, "lte_state.json")
        ring_dir = os.path.join(self.tmpdir, "ring")
        missing_diag = os.path.join(self.tmpdir, "no_such_diag")
        sleep_calls = []

        class _StopLoop(Exception):
            pass

        def _fake_sleep(secs):
            sleep_calls.append(secs)
            if len(sleep_calls) >= 2:
                raise _StopLoop()

        with mock.patch.object(lte_watch, "DIAG", missing_diag), \
             mock.patch.object(lte_watch, "RING", ring_dir), \
             mock.patch.object(lte_watch, "STATE", state_file), \
             mock.patch.object(lte_watch, "SIDE", os.path.join(self.tmpdir, "no_side.json")), \
             mock.patch.object(lte_watch.time, "sleep", side_effect=_fake_sleep):
            with self.assertRaises(_StopLoop):
                lte_watch.main()

        self.assertGreaterEqual(lte_watch.RETRY_S, 30)
        self.assertEqual(sleep_calls, [lte_watch.RETRY_S, lte_watch.RETRY_S])
        with open(state_file) as fh:
            st = json.load(fh)
        self.assertEqual(st["status"], "STANDBY_DIAG_UNAVAILABLE")
        self.assertFalse(st["diag_open"])

    def test_sensor_daemon_enters_standby_loop_without_exit_1(self):
        lock_file = os.path.join(self.tmpdir, "sensor.lock")
        out_file = os.path.join(self.tmpdir, "sensors.jsonl")
        devices_file = os.path.join(self.tmpdir, "devices")
        with open(devices_file, "w") as fh:
            fh.write('N: Name="Power Button"\nH: Handlers=kbd event0\n')

        sleep_calls = []

        class _StopLoop(Exception):
            pass

        def _fake_sleep(secs):
            sleep_calls.append(secs)
            if len(sleep_calls) >= 2:
                raise _StopLoop()

        with mock.patch.object(sensor_daemon, "LOCK", lock_file), \
             mock.patch.object(sensor_daemon, "OUT", out_file), \
             mock.patch.object(sensor_daemon, "INPUT_DEVICES", devices_file), \
             mock.patch.object(sensor_daemon.time, "sleep", side_effect=_fake_sleep):
            with self.assertRaises(_StopLoop):
                sensor_daemon.main()

        self.assertGreaterEqual(sensor_daemon.RETRY_S, 30)
        self.assertEqual(sleep_calls, [sensor_daemon.RETRY_S, sensor_daemon.RETRY_S])
        with open(out_file) as fh:
            lines = [json.loads(line) for line in fh if line.strip()]
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["type"], "init")
        self.assertEqual(lines[0]["status"], "STANDBY")


if __name__ == "__main__":
    unittest.main()
