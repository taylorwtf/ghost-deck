#!/usr/bin/env python3
"""Isolated unit tests for deck/rf_watchdog.py modular rules, HA health touch, and error logging."""

import ast
import contextlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import rf_watchdog  # noqa: E402


class FakeClock:
    def __init__(self, start=1700000000.0):
        self.t = float(start)

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += float(seconds)


class FakeResponse:
    def __init__(self, body=b'{"ok":true}'):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def _init_watchdog_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS events (ts REAL, src TEXT, kind TEXT, data TEXT)")
    conn.commit()
    conn.close()


class TestRfWatchdog(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="rf_watchdog_test_")
        self.tmpdir = self._tmp.name
        self.clock = FakeClock()
        self.ha_calls = []

        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_watchdog_db(self.db_path)

        self.state_path = os.path.join(self.tmpdir, "deck_state.json")
        self.lte_state_path = os.path.join(self.tmpdir, "lte_state.json")
        self.base_path = os.path.join(self.tmpdir, "watchdog.json")
        self.out_path = os.path.join(self.tmpdir, "watchdog_state.json")
        self.mib_path = os.path.join(self.tmpdir, "mib_obs.json")
        self.paging_path = os.path.join(self.tmpdir, "paging_obs.json")
        self.reset_path = os.path.join(self.tmpdir, "wd_reset")
        self.ha_token_path = os.path.join(self.tmpdir, "ha_token")
        self.ha_ok_path = os.path.join(self.tmpdir, "ha_ok")

        self._write_json(self.state_path, {})
        self._write_json(self.lte_state_path, {"cells": []})
        self._write_json(self.mib_path, {})
        self._write_json(self.paging_path, {"recs": 0})
        with open(self.ha_token_path, "w", encoding="utf-8") as fh:
            fh.write("test-ha-token\n")

        self.cfg = rf_watchdog.WatchdogConfig(
            db_path=self.db_path,
            state_path=self.state_path,
            lte_state_path=self.lte_state_path,
            base_path=self.base_path,
            out_path=self.out_path,
            mib_path=self.mib_path,
            paging_path=self.paging_path,
            reset_path=self.reset_path,
            ha_token_path=self.ha_token_path,
            ha_ok_path=self.ha_ok_path,
            ha_url="http://127.0.0.1:8123/api/states/",
            cycle_seconds=10,
            clock=self.clock,
            ha_pusher=self._record_ha_push,
        )
        self.state = rf_watchdog.WatchdogState()

    def tearDown(self):
        self._tmp.cleanup()

    def _record_ha_push(self, entity, state, attrs):
        self.ha_calls.append((entity, state, attrs))
        return True

    def _write_json(self, path, data):
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)

    def _insert_wifi(self, bssid, ssid, mhz=2412, rssi=-55, cipher="WPA2", last=None):
        conn = sqlite3.connect(self.db_path)
        ts = self.clock() if last is None else last
        conn.execute(
            "INSERT OR REPLACE INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (bssid, ssid, 1, mhz, rssi, cipher, "TEST", ts, ts),
        )
        conn.commit()
        conn.close()

    def _fetch_events(self):
        conn = sqlite3.connect(self.db_path)
        rows = conn.execute("SELECT ts, src, kind, data FROM events").fetchall()
        conn.close()
        return rows

    def test_open_cipher_emits_alert_and_respects_cooldown(self):
        self._insert_wifi("AA:BB:CC:DD:EE:01", "CoffeeShopFree", cipher="OPEN")
        self._insert_wifi("AA:BB:CC:DD:EE:02", "<hidden>", cipher="OPEN")
        self._insert_wifi("AA:BB:CC:DD:EE:03", "LegacyNet", cipher="WPA-PSK")

        out1 = rf_watchdog.run_cycle(self.cfg, self.state)
        open_alerts_1 = [a for a in out1["alerts"] if a.get("rule") == "OPEN_CIPHER"]
        self.assertEqual(len(open_alerts_1), 1)
        self.assertIn("CoffeeShopFree", open_alerts_1[0]["data"])
        self.assertIn("AA:BB:CC:DD:EE:01", open_alerts_1[0]["data"])

        # Verify daily SQLite CIPHER_<cipher> events were recorded for named OPEN and WPA-PSK only
        cipher_events = [e for e in self._fetch_events() if e[2].startswith("CIPHER_")]
        kinds = sorted(e[2] for e in cipher_events)
        self.assertEqual(kinds, ["CIPHER_OPEN", "CIPHER_WPA-PSK"])

        # Within 900s cooldown: no duplicate OPEN_CIPHER alert
        self.clock.advance(120)
        out2 = rf_watchdog.run_cycle(self.cfg, self.state)
        open_alerts_2 = [a for a in out2["alerts"] if a.get("rule") == "OPEN_CIPHER"]
        self.assertEqual(len(open_alerts_2), 1)

        # Verify watchdog_state.json on disk contains OPEN_CIPHER alert and expected schema
        with open(self.out_path, encoding="utf-8") as fh:
            disk_state = json.load(fh)
        self.assertEqual(
            set(disk_state.keys()),
            {"ts", "watch", "rules_active", "alerts", "baseline_bssids"},
        )
        self.assertIn("OPEN_CIPHER", disk_state["rules_active"])
        self.assertEqual(
            len([a for a in disk_state["alerts"] if a.get("rule") == "OPEN_CIPHER"]), 1
        )

        # After cooldown expires: OPEN_CIPHER fires again
        self.clock.advance(800)
        out3 = rf_watchdog.run_cycle(self.cfg, self.state)
        open_alerts_3 = [a for a in out3["alerts"] if a.get("rule") == "OPEN_CIPHER"]
        self.assertEqual(len(open_alerts_3), 2)

    def test_paging_spike_ema_baseline_and_cooldown(self):
        # Cycle 1: seed EMA baseline at 10.0
        self._write_json(self.paging_path, {"recs": 10})
        rf_watchdog.run_cycle(self.cfg, self.state)
        self.assertAlmostEqual(self.state.base["paging_ema"], 10.0, places=5)
        self.assertEqual(
            [a for a in self.state.alerts if a.get("rule") == "PAGING_SPIKE"], []
        )

        # Cycle 2: normal reading 20 -> EMA = 0.8 * 10 + 0.2 * 20 = 12.0
        self.clock.advance(10)
        self._write_json(self.paging_path, {"recs": 20})
        rf_watchdog.run_cycle(self.cfg, self.state)
        self.assertAlmostEqual(self.state.base["paging_ema"], 12.0, places=5)

        # Cycle 3: spike reading 100 (> 5 * 12 = 60) -> fires PAGING_SPIKE, preserves EMA at 12.0
        self.clock.advance(10)
        self._write_json(self.paging_path, {"recs": 100})
        rf_watchdog.run_cycle(self.cfg, self.state)
        spikes = [a for a in self.state.alerts if a.get("rule") == "PAGING_SPIKE"]
        self.assertEqual(len(spikes), 1)
        self.assertAlmostEqual(self.state.base["paging_ema"], 12.0, places=5)

        # Cycle 4: repeated spike within cooldown -> suppressed, EMA still preserved
        self.clock.advance(60)
        self._write_json(self.paging_path, {"recs": 120})
        rf_watchdog.run_cycle(self.cfg, self.state)
        spikes = [a for a in self.state.alerts if a.get("rule") == "PAGING_SPIKE"]
        self.assertEqual(len(spikes), 1)
        self.assertAlmostEqual(self.state.base["paging_ema"], 12.0, places=5)

        # Cycle 5: after cooldown expires -> fires again
        self.clock.advance(900)
        self._write_json(self.paging_path, {"recs": 120})
        rf_watchdog.run_cycle(self.cfg, self.state)
        spikes = [a for a in self.state.alerts if a.get("rule") == "PAGING_SPIKE"]
        self.assertEqual(len(spikes), 2)

    def test_paging_spike_legacy_paging_recs_fallback(self):
        # Legacy base only has paging_recs and no paging_ema
        self.state.base["paging_recs"] = 10
        self._write_json(self.paging_path, {"recs": 80})

        rf_watchdog.run_cycle(self.cfg, self.state)
        spikes = [a for a in self.state.alerts if a.get("rule") == "PAGING_SPIKE"]
        self.assertEqual(len(spikes), 1)
        self.assertAlmostEqual(self.state.base["paging_ema"], 10.0, places=5)

    def test_ha_push_touches_ha_ok_on_success_and_skips_on_failure(self):
        captured = []

        def ok_urlopen(req, timeout=5):
            captured.append((req.full_url, req.get_header("Authorization"), timeout))
            return FakeResponse()

        self.assertFalse(os.path.exists(self.ha_ok_path))
        ok = rf_watchdog.ha_push(
            "sensor.rfdeck_link",
            "LIVE",
            {"deck": "tb-x704v"},
            cfg=self.cfg,
            urlopen=ok_urlopen,
        )
        self.assertTrue(ok)
        self.assertTrue(os.path.isfile(self.ha_ok_path))
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0][0], "http://127.0.0.1:8123/api/states/sensor.rfdeck_link")
        self.assertEqual(captured[0][1], "Bearer test-ha-token")

        # Set an older mtime on ha_ok_path, then simulate failure -> mtime must stay unchanged
        old_mtime = 1600000000.0
        os.utime(self.ha_ok_path, (old_mtime, old_mtime))

        def fail_urlopen(req, timeout=5):
            raise OSError("connection refused")

        stderr_buf = io.StringIO()
        with contextlib.redirect_stderr(stderr_buf):
            ok_fail = rf_watchdog.ha_push(
                "sensor.rfdeck_alert",
                "OPEN_CIPHER",
                {"sev": "INFO"},
                cfg=self.cfg,
                urlopen=fail_urlopen,
            )
        self.assertFalse(ok_fail)
        self.assertEqual(os.path.getmtime(self.ha_ok_path), old_mtime)
        err_out = stderr_buf.getvalue()
        self.assertIn("component=ha_push", err_out)
        self.assertIn("err_type=OSError", err_out)
        self.assertIn("connection refused", err_out)

    def test_ha_push_failure_does_not_create_ha_ok(self):
        def fail_urlopen(req, timeout=5):
            raise RuntimeError("ha unreachable")

        stderr_buf = io.StringIO()
        with contextlib.redirect_stderr(stderr_buf):
            ok = rf_watchdog.ha_push(
                "sensor.rfdeck_link",
                "LIVE",
                {},
                cfg=self.cfg,
                urlopen=fail_urlopen,
            )
        self.assertFalse(ok)
        self.assertFalse(os.path.exists(self.ha_ok_path))
        self.assertIn("component=ha_push", stderr_buf.getvalue())

    def test_push_ha_updates_deduplicates_alerts_and_sends_heartbeat(self):
        self.state.alerts.append({"ts": "t1", "sev": "INFO", "rule": "OPEN_CIPHER", "data": "x"})
        rf_watchdog.push_ha_updates(self.cfg, self.state, self.clock())
        # Cycle 1: 1 alert push + 1 heartbeat push (heartbeat_count == 1 -> % 6 == 1)
        self.assertEqual(len(self.ha_calls), 2)
        self.assertEqual(self.ha_calls[0][0], "sensor.rfdeck_alert")
        self.assertEqual(self.ha_calls[1][0], "sensor.rfdeck_link")

        # Cycles 2..6: no new alerts, no heartbeats
        for _ in range(5):
            self.clock.advance(10)
            rf_watchdog.push_ha_updates(self.cfg, self.state, self.clock())
        self.assertEqual(len(self.ha_calls), 2)

        # Cycle 7: heartbeat_count == 7 (% 6 == 1) -> heartbeat sent
        self.clock.advance(10)
        rf_watchdog.push_ha_updates(self.cfg, self.state, self.clock())
        self.assertEqual(len(self.ha_calls), 3)
        self.assertEqual(self.ha_calls[2][0], "sensor.rfdeck_link")

    def test_corrupt_json_and_missing_files_log_structured_stderr(self):
        # Corrupt state_path and paging_path; remove lte_state_path and mib_path
        with open(self.state_path, "w", encoding="utf-8") as fh:
            fh.write("{not valid json")
        with open(self.paging_path, "w", encoding="utf-8") as fh:
            fh.write("[broken")
        os.unlink(self.lte_state_path)
        os.unlink(self.mib_path)

        stderr_buf = io.StringIO()
        with contextlib.redirect_stderr(stderr_buf):
            out = rf_watchdog.run_cycle(self.cfg, self.state)

        self.assertEqual(out["watch"], "LIVE")
        self.assertIn("LTE:ARMED_NO_SIM", out["rules_active"])
        err_out = stderr_buf.getvalue()
        self.assertIn("component=read_state", err_out)
        self.assertIn("err_type=JSONDecodeError", err_out)
        self.assertIn("component=read_lte_state", err_out)
        self.assertIn("err_type=FileNotFoundError", err_out)
        self.assertIn("component=check_mib", err_out)
        self.assertIn("component=check_paging_spike", err_out)

    def test_reset_file_clears_baseline_and_emits_baseline_alert(self):
        self._insert_wifi("11:22:33:44:55:66", "CorpWiFi", cipher="WPA2")
        rf_watchdog.run_cycle(self.cfg, self.state)
        self.assertIn("11:22:33:44:55:66", self.state.base["bssids"])

        with open(self.reset_path, "w", encoding="utf-8") as fh:
            fh.write("1")

        self.clock.advance(10)
        out = rf_watchdog.run_cycle(self.cfg, self.state)
        self.assertFalse(os.path.exists(self.reset_path))
        rules = [a.get("rule") for a in out["alerts"]]
        self.assertIn("BASELINE", rules)
        self.assertIn("NEW_BSSID", rules)

    def test_evil_twin_lte_cells_and_mib_reconfig(self):
        self._insert_wifi("AA:00:00:00:00:01", "OfficeNet", mhz=2412, cipher="WPA2")
        self._write_json(self.lte_state_path, {"cells": [{"pci": 101, "tac": 202, "earfcn": 5230}]})
        self._write_json(self.mib_path, {"last": {"dl_bw": 50, "phich": "1/6", "part_earfcn": 5230}})

        out1 = rf_watchdog.run_cycle(self.cfg, self.state)
        rules1 = [a.get("rule") for a in out1["alerts"]]
        self.assertIn("NEW_BSSID", rules1)
        self.assertIn("NEW_CELL", rules1)
        self.assertIn("MIB_BASELINE", rules1)
        self.assertIn("LTE:CELLWATCH_ACTIVE", out1["rules_active"])

        # Introduce evil twin on adjacent channel and changed MIB fingerprint
        self.clock.advance(10)
        self._insert_wifi("AA:00:00:00:00:02", "OfficeNet", mhz=2417, cipher="WPA2")
        self._write_json(self.mib_path, {"last": {"dl_bw": 25, "phich": "1/2", "part_earfcn": 5230}})

        out2 = rf_watchdog.run_cycle(self.cfg, self.state)
        rules2 = [a.get("rule") for a in out2["alerts"]]
        self.assertIn("EVIL_TWIN", rules2)
        self.assertIn("CELL_RECONFIG", rules2)

    def test_watchlist_reappearance_emits_alert_and_logs_db_errors(self):
        bssid = "DE:AD:BE:EF:00:01"
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO watch (key, ts) VALUES (?, ?)", ("w:" + bssid, self.clock()))
        conn.commit()
        conn.close()

        # First seen
        self._insert_wifi(bssid, "TargetAP", last=self.clock())
        rf_watchdog.run_cycle(self.cfg, self.state)
        self.assertEqual(
            [a for a in self.state.alerts if a.get("rule") == "WATCHLIST_SEEN"], []
        )

        # Reappears after >30m offline
        self.clock.advance(2000)
        self._insert_wifi(bssid, "TargetAP", last=self.clock())
        out = rf_watchdog.run_cycle(self.cfg, self.state)
        wl_alerts = [a for a in out["alerts"] if a.get("rule") == "WATCHLIST_SEEN"]
        self.assertEqual(len(wl_alerts), 1)
        self.assertIn("w:" + bssid, wl_alerts[0]["msg"])

        # Drop watch table to verify structured stderr logging without crashing
        conn = sqlite3.connect(self.db_path)
        conn.execute("DROP TABLE watch")
        conn.commit()
        conn.close()

        stderr_buf = io.StringIO()
        with contextlib.redirect_stderr(stderr_buf):
            rf_watchdog.run_cycle(self.cfg, self.state)
        self.assertIn("component=check_watchlist", stderr_buf.getvalue())
        self.assertIn("err_type=OperationalError", stderr_buf.getvalue())

    def test_load_base_handles_missing_and_corrupt_files(self):
        stderr_buf = io.StringIO()
        with contextlib.redirect_stderr(stderr_buf):
            base_missing = rf_watchdog.load_base(self.cfg)
        self.assertEqual(base_missing, {"bssids": {}, "ssid_bss": {}})
        self.assertIn("component=load_base", stderr_buf.getvalue())

        with open(self.base_path, "w", encoding="utf-8") as fh:
            fh.write("{corrupt")
        stderr_buf2 = io.StringIO()
        with contextlib.redirect_stderr(stderr_buf2):
            base_corrupt = rf_watchdog.load_base(self.cfg)
        self.assertEqual(base_corrupt, {"bssids": {}, "ssid_bss": {}})
        self.assertIn("err_type=JSONDecodeError", stderr_buf2.getvalue())

    def test_ast_has_zero_silent_except_pass_blocks(self):
        src_path = os.path.join(DECK_DIR, "rf_watchdog.py")
        with open(src_path, encoding="utf-8") as fh:
            tree = ast.parse(fh.read(), filename=src_path)
        silent_handlers = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler):
                if len(node.body) == 1 and isinstance(node.body[0], ast.Pass):
                    silent_handlers.append(node.lineno)
        self.assertEqual(
            silent_handlers,
            [],
            f"Found silent except pass handlers at lines: {silent_handlers}",
        )


if __name__ == "__main__":
    unittest.main()
