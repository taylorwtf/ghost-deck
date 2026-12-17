import importlib
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import rf_watchdog


def _init_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE wifi (bssid TEXT, ssid TEXT, mhz INTEGER, rssi INTEGER, cipher TEXT, last REAL)"
    )
    conn.execute("CREATE TABLE watch (key TEXT)")
    conn.execute(
        "CREATE TABLE events (ts REAL, src TEXT, kind TEXT, data TEXT)"
    )
    conn.commit()
    return conn


class _MockHAHandler(BaseHTTPRequestHandler):
    requests = []

    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length) if length else b""
        _MockHAHandler.requests.append(
            {
                "path": self.path,
                "auth": self.headers.get("Authorization"),
                "content_type": self.headers.get("Content-Type"),
                "body": json.loads(body.decode("utf-8")) if body else None,
            }
        )
        resp = b'{"ok": true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(resp)))
        self.end_headers()
        self.wfile.write(resp)


class TestRfWatchdog(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)

        self.db_path = os.path.join(self.tmpdir.name, "rf.db")
        self.state_path = os.path.join(self.tmpdir.name, "deck_state.json")
        self.base_path = os.path.join(self.tmpdir.name, "watchdog.json")
        self.out_path = os.path.join(self.tmpdir.name, "watchdog_state.json")
        self.wd_reset_path = os.path.join(self.tmpdir.name, "wd_reset")
        self.lte_state_path = os.path.join(self.tmpdir.name, "lte_state.json")
        self.mib_obs_path = os.path.join(self.tmpdir.name, "mib_obs.json")
        self.paging_obs_path = os.path.join(self.tmpdir.name, "paging_obs.json")
        self.ha_token_path = os.path.join(self.tmpdir.name, "ha_token")

        self.conn = _init_db(self.db_path)
        self.addCleanup(self.conn.close)

        self._orig_alert_t = dict(rf_watchdog.ALERT_T)
        self._orig_hb = rf_watchdog._hb
        rf_watchdog.ALERT_T.clear()
        rf_watchdog._hb = 0
        self.addCleanup(self._restore_globals)

        patches = [
            mock.patch.object(rf_watchdog, "DB", self.db_path),
            mock.patch.object(rf_watchdog, "STATE", self.state_path),
            mock.patch.object(rf_watchdog, "BASE", self.base_path),
            mock.patch.object(rf_watchdog, "OUT", self.out_path),
            mock.patch.object(rf_watchdog, "WD_RESET", self.wd_reset_path),
            mock.patch.object(rf_watchdog, "LTE_STATE", self.lte_state_path),
            mock.patch.object(rf_watchdog, "MIB_OBS", self.mib_obs_path),
            mock.patch.object(rf_watchdog, "PAGING_OBS", self.paging_obs_path),
            mock.patch.object(rf_watchdog, "HA_TOKEN_FILE", self.ha_token_path),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _restore_globals(self):
        rf_watchdog.ALERT_T.clear()
        rf_watchdog.ALERT_T.update(self._orig_alert_t)
        rf_watchdog._hb = self._orig_hb

    def test_first_cycle_watchlist_seen_uses_current_ts(self):
        bssid = "aa:bb:cc:dd:ee:01"
        watch_key = f"w:{bssid}"
        now_ts = 1_700_000_000.0
        prev_seen = now_ts - 3600.0  # 60 minutes earlier (> 1800s gap)
        reappeared = now_ts - 30.0   # 30 seconds ago (< 300s freshness)

        self.conn.execute("INSERT INTO watch VALUES (?)", (watch_key,))
        self.conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?)",
            (bssid, "CorpNet", 2437, -55, "WPA2", reappeared),
        )
        self.conn.commit()

        base = {
            "bssids": {bssid: {"ssid": "CorpNet", "first": prev_seen}},
            "ssid_bss": {"CorpNet": {bssid: 2437}},
            "watch_state": {watch_key: {"last": prev_seen}},
        }
        alerts = []

        with mock.patch.object(rf_watchdog.time, "time", return_value=now_ts):
            base, alerts = rf_watchdog.run_cycle(base, alerts)

        watch_alerts = [a for a in alerts if a.get("rule") == "WATCHLIST_SEEN"]
        self.assertEqual(len(watch_alerts), 1)
        self.assertEqual(watch_alerts[0]["sev"], "HIGH")
        self.assertIn(watch_key, watch_alerts[0]["msg"])

        events = self.conn.execute(
            "SELECT ts, src, kind, data FROM events WHERE kind='WATCHLIST_SEEN'"
        ).fetchall()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0], (now_ts, "watch", "WATCHLIST_SEEN", watch_key))
        self.assertEqual(base["watch_state"][watch_key]["last"], reappeared)

    def test_ssid_bss_deduplication_across_cycles(self):
        bssid = "11:22:33:44:55:66"
        self.conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?)",
            (bssid, "HomeWiFi", 2412, -50, "WPA2", 1_700_000_000.0),
        )
        self.conn.commit()

        base = {"bssids": {}, "ssid_bss": {}}
        alerts = []
        for i in range(5):
            with mock.patch.object(
                rf_watchdog.time, "time", return_value=1_700_000_000.0 + i * 10
            ):
                base, alerts = rf_watchdog.run_cycle(base, alerts)

        self.assertIsInstance(base["ssid_bss"]["HomeWiFi"], dict)
        self.assertEqual(base["ssid_bss"]["HomeWiFi"], {bssid: 2412})

        with open(self.base_path) as f:
            persisted = json.load(f)
        self.assertEqual(persisted["ssid_bss"], {"HomeWiFi": {bssid: 2412}})

    def test_legacy_ssid_bss_list_migration_on_load(self):
        legacy = {
            "bssids": {
                "aa:00:00:00:00:01": {"ssid": "Cafe", "first": 100},
                "aa:00:00:00:00:02": {"ssid": "Cafe", "first": 110},
            },
            "ssid_bss": {
                "Cafe": [
                    ["aa:00:00:00:00:01", 2412],
                    ["aa:00:00:00:00:01", 2412],
                    ["aa:00:00:00:00:02", 2437],
                    ["aa:00:00:00:00:01", 2462],
                ],
                "AlreadyDict": {"bb:00:00:00:00:01": 5180},
            },
        }
        with open(self.base_path, "w") as f:
            json.dump(legacy, f)

        loaded = rf_watchdog.load_base()
        self.assertEqual(
            loaded["ssid_bss"]["Cafe"],
            {"aa:00:00:00:00:01": 2462, "aa:00:00:00:00:02": 2437},
        )
        self.assertEqual(
            loaded["ssid_bss"]["AlreadyDict"], {"bb:00:00:00:00:01": 5180}
        )

    def test_evil_twin_detection_and_hidden_ssid_ignored(self):
        self.conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?)",
            ("aa:11:22:33:44:01", "CorpNet", 2437, -48, "WPA2", 1_700_000_000.0),
        )
        self.conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?)",
            ("aa:11:22:33:44:02", "CorpNet", 2442, -45, "WPA2", 1_700_000_001.0),
        )
        # Same SSID far away in frequency (>25 MHz) should not trigger against 2437/2442
        self.conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?)",
            ("aa:11:22:33:44:03", "CorpNet", 5180, -60, "WPA2", 1_700_000_002.0),
        )
        # Hidden SSIDs with two BSSIDs on same channel must be ignored
        self.conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?)",
            ("bb:11:22:33:44:01", "<hidden>", 2437, -50, "WPA2", 1_700_000_000.0),
        )
        self.conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?)",
            ("bb:11:22:33:44:02", "<hidden>", 2437, -50, "WPA2", 1_700_000_000.0),
        )
        self.conn.commit()

        base = {"bssids": {}, "ssid_bss": {}}
        alerts = []
        with mock.patch.object(rf_watchdog.time, "time", return_value=1_700_000_010.0):
            base, alerts = rf_watchdog.run_cycle(base, alerts)

        et_alerts = [a for a in alerts if a.get("rule") == "EVIL_TWIN"]
        self.assertEqual(len(et_alerts), 1)
        self.assertEqual(et_alerts[0]["sev"], "HIGH")
        self.assertEqual(et_alerts[0]["key"], "EVIL_TWIN:CorpNet:aa:11:22:33:44:02")
        self.assertNotIn("<hidden>", base["ssid_bss"])
        self.assertEqual(
            base["ssid_bss"]["CorpNet"],
            {
                "aa:11:22:33:44:01": 2437,
                "aa:11:22:33:44:02": 2442,
                "aa:11:22:33:44:03": 5180,
            },
        )

    def test_ha_push_behavior_and_error_handling(self):
        with open(os.path.join(DECK_DIR, "rf_watchdog.py")) as f:
            src = f.read()
        self.assertNotIn("172.20.10.8", src)
        self.assertEqual(rf_watchdog.HA_URL, "http://192.168.137.1:8123")

        _MockHAHandler.requests.clear()
        server = HTTPServer(("127.0.0.1", 0), _MockHAHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        with open(self.ha_token_path, "w") as f:
            f.write("test-secret-token\n")

        with mock.patch.object(rf_watchdog, "HA_URL", f"http://127.0.0.1:{port}/"):
            rf_watchdog.ha_push("sensor.rfdeck_alert", "EVIL_TWIN", {"sev": "HIGH"})

        self.assertEqual(len(_MockHAHandler.requests), 1)
        req = _MockHAHandler.requests[0]
        self.assertEqual(req["path"], "/api/states/sensor.rfdeck_alert")
        self.assertEqual(req["auth"], "Bearer test-secret-token")
        self.assertEqual(req["content_type"], "application/json")
        self.assertEqual(
            req["body"], {"state": "EVIL_TWIN", "attributes": {"sev": "HIGH"}}
        )

        # Missing token must fail silently
        os.unlink(self.ha_token_path)
        rf_watchdog.ha_push("sensor.rfdeck_alert", "EVIL_TWIN", {"sev": "HIGH"})
        self.assertEqual(len(_MockHAHandler.requests), 1)

        # Unreachable HA URL must fail silently
        with open(self.ha_token_path, "w") as f:
            f.write("test-secret-token\n")
        with mock.patch.object(rf_watchdog, "HA_URL", "http://127.0.0.1:1"):
            rf_watchdog.ha_push("sensor.rfdeck_alert", "EVIL_TWIN", {"sev": "HIGH"})

    def test_atomic_writes_fsync_and_replace_and_output_schema(self):
        self.conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?)",
            ("cc:dd:ee:ff:00:01", "TestAP", 2412, -60, "WPA2", 1_700_000_000.0),
        )
        self.conn.commit()

        fsync_calls = []
        replace_calls = []
        real_fsync = os.fsync
        real_replace = os.replace

        def spy_fsync(fd):
            fsync_calls.append(fd)
            return real_fsync(fd)

        def spy_replace(src, dst):
            replace_calls.append((src, dst))
            return real_replace(src, dst)

        with (
            mock.patch.object(rf_watchdog.os, "fsync", side_effect=spy_fsync),
            mock.patch.object(rf_watchdog.os, "replace", side_effect=spy_replace),
            mock.patch.object(rf_watchdog.time, "time", return_value=1_700_000_005.0),
        ):
            rf_watchdog.run_cycle({"bssids": {}, "ssid_bss": {}}, [])

        self.assertEqual(len(fsync_calls), 2)
        self.assertEqual(
            replace_calls,
            [
                (self.out_path + ".tmp", self.out_path),
                (self.base_path + ".tmp", self.base_path),
            ],
        )
        self.assertFalse(os.path.exists(self.out_path + ".tmp"))
        self.assertFalse(os.path.exists(self.base_path + ".tmp"))

        with open(self.out_path) as f:
            out_data = json.load(f)
        self.assertEqual(out_data["watch"], "LIVE")
        self.assertEqual(out_data["baseline_bssids"], 1)
        self.assertIn("NEW_BSSID", out_data["rules_active"])
        self.assertIn("EVIL_TWIN", out_data["rules_active"])
        self.assertIn("OPEN_CIPHER", out_data["rules_active"])
        self.assertIn("LTE:ARMED_NO_SIM", out_data["rules_active"])
        self.assertIsInstance(out_data["alerts"], list)

    def test_wd_reset_clears_baseline(self):
        with open(self.wd_reset_path, "w") as f:
            f.write("reset")

        base = {
            "bssids": {"aa:bb:cc:dd:ee:ff": {"ssid": "OldAP", "first": 1}},
            "ssid_bss": {"OldAP": {"aa:bb:cc:dd:ee:ff": 2412}},
        }
        alerts = [{"ts": "old", "sev": "INFO", "rule": "NEW_BSSID", "data": "x"}]

        with mock.patch.object(rf_watchdog.time, "time", return_value=1_700_000_000.0):
            base, alerts = rf_watchdog.run_cycle(base, alerts)

        self.assertFalse(os.path.exists(self.wd_reset_path))
        self.assertEqual(base["bssids"], {})
        self.assertEqual(base["ssid_bss"], {})
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["rule"], "BASELINE")


class TestRfWatchdogConfig(unittest.TestCase):
    def test_ha_url_default_and_env_override(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HA_URL", None)
            importlib.reload(rf_watchdog)
            self.assertEqual(rf_watchdog.HA_URL, "http://192.168.137.1:8123")

        with mock.patch.dict(
            os.environ, {"HA_URL": "http://192.168.137.99:8123/"}, clear=False
        ):
            importlib.reload(rf_watchdog)
            self.assertEqual(rf_watchdog.HA_URL, "http://192.168.137.99:8123")

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HA_URL", None)
            importlib.reload(rf_watchdog)


if __name__ == "__main__":
    unittest.main()
