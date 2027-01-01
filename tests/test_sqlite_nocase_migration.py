#!/usr/bin/env python3
"""Tests for SQLite COLLATE NOCASE schema rebuild, migration, and Wi-Fi key normalization."""

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
from collections import namedtuple
from http.server import ThreadingHTTPServer
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import rf_collector  # noqa: E402
import rf_watchdog  # noqa: E402

_DiskUsage = namedtuple("usage", ["total", "used", "free"])


def _seed_pre_9591643_db(db_path, now):
    """Create a pre-9591643 binary-collated rf.db with mixed-case Wi-Fi and LTE rows."""
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(
        """
        CREATE TABLE wifi(
            bssid TEXT PRIMARY KEY,
            ssid TEXT,
            chan INTEGER,
            mhz INTEGER,
            rssi INTEGER,
            cipher TEXT,
            vendor TEXT,
            first REAL,
            last REAL
        );
        CREATE TABLE events(ts REAL, src TEXT, kind TEXT, data TEXT);
        CREATE TABLE cells(ts REAL, sim TEXT, data TEXT);
        CREATE TABLE rssi_hist(key TEXT, ts REAL, v REAL);
        CREATE TABLE watch(key TEXT, ts REAL);
        CREATE TABLE notes(key TEXT, txt TEXT);
        CREATE TABLE gnss(ts REAL, lat REAL, lon REAL, alt REAL, sats INTEGER, cn0 REAL);
        CREATE INDEX idx_rssi_hist_ts ON rssi_hist(ts);
        CREATE INDEX idx_rssi_hist_key_ts ON rssi_hist(key, ts);
        """
    )
    # Two uppercase APs + duplicate lowercase row for AP1 simulating post-9591643 split.
    conn.executemany(
        "INSERT INTO wifi(bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        [
            ("AA:BB:CC:DD:EE:01", "HomeNet", 6, 2437, -62, "WPA2", "VendorA", now - 7200, now - 3600),
            ("aa:bb:cc:dd:ee:01", "HomeNet", 6, 2437, -54, "WPA2", "VendorA", now - 120, now - 10),
            ("AA:BB:CC:DD:EE:02", "OfficeAP", 36, 5180, -68, "WPA3", "VendorB", now - 5400, now - 20),
        ],
    )
    # Signal history with uppercase w:, lowercase w:, and LTE L: / c: keys.
    hist_rows = [
        ("w:AA:BB:CC:DD:EE:01", now - 3600, -62.0),
        ("w:AA:BB:CC:DD:EE:01", now - 900, -60.0),
        ("w:AA:BB:CC:DD:EE:01", now - 600, -58.0),
        ("w:aa:bb:cc:dd:ee:01", now - 300, -56.0),
        ("w:aa:bb:cc:dd:ee:01", now - 120, -55.0),
        ("w:aa:bb:cc:dd:ee:01", now - 10, -54.0),
        ("w:AA:BB:CC:DD:EE:02", now - 600, -69.0),
        ("w:AA:BB:CC:DD:EE:02", now - 300, -68.0),
        ("w:AA:BB:CC:DD:EE:02", now - 180, -67.0),
        ("w:AA:BB:CC:DD:EE:02", now - 90, -66.0),
        ("w:AA:BB:CC:DD:EE:02", now - 20, -68.0),
        ("L:248:66786", now - 500, -95.0),
        ("L:248:66786", now - 400, -94.0),
        ("L:248:66786", now - 300, -93.0),
        ("L:248:66786", now - 200, -92.0),
        ("L:248:66786", now - 100, -91.0),
        ("c:248", now - 150, -92.0),
    ]
    conn.executemany("INSERT INTO rssi_hist(key, ts, v) VALUES(?,?,?)", hist_rows)
    # Watchlist with uppercase Wi-Fi key, duplicate lowercase Wi-Fi key, and LTE L: key.
    conn.executemany(
        "INSERT INTO watch(key, ts) VALUES(?,?)",
        [
            ("w:AA:BB:CC:DD:EE:01", now - 7000),
            ("w:aa:bb:cc:dd:ee:01", now - 5000),
            ("w:AA:BB:CC:DD:EE:02", now - 6000),
            ("L:248:66786", now - 4000),
        ],
    )
    # Notes with uppercase Wi-Fi key and LTE L: key.
    conn.executemany(
        "INSERT INTO notes(key, txt) VALUES(?,?)",
        [
            ("w:AA:BB:CC:DD:EE:01", "Primary Router"),
            ("w:AA:BB:CC:DD:EE:02", "Office 5G"),
            ("L:248:66786", "Local Macro"),
        ],
    )
    conn.commit()
    conn.close()
    return len(hist_rows)


class TestSqliteNocaseMigrationAndNormalization(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="nocase_migration_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.state_path = os.path.join(self.tmpdir, "deck_state.json")
        self.lte_state_path = os.path.join(self.tmpdir, "lte_state.json")
        self.base_path = os.path.join(self.tmpdir, "watchdog.json")
        self.out_path = os.path.join(self.tmpdir, "watchdog_state.json")
        self.alerts_jsonl = os.path.join(self.tmpdir, "alerts.jsonl")
        self.wd_reset = os.path.join(self.tmpdir, "wd_reset")
        self.mib_obs = os.path.join(self.tmpdir, "mib_obs.json")
        self.paging_obs = os.path.join(self.tmpdir, "paging_obs.json")
        self.token_file = os.path.join(self.tmpdir, "deck_token")
        self.token = "test-nocase-token-0123456789abcdef"
        with open(self.token_file, "w", encoding="utf-8") as fh:
            fh.write(self.token + "\n")
        os.chmod(self.token_file, 0o600)

        self._orig = {
            "collector_db": rf_collector.DB,
            "collector_hist_t": dict(rf_collector.HIST_T),
            "server_rfdb": deck_server.RFDB,
            "server_token": deck_server.AUTH_TOKEN,
            "server_token_file": deck_server.DECK_TOKEN_FILE,
            "wd_db": rf_watchdog.DB,
            "wd_state": rf_watchdog.STATE,
            "wd_lte_state": rf_watchdog.LTE_STATE,
            "wd_base": rf_watchdog.BASE,
            "wd_out": rf_watchdog.OUT,
            "wd_alerts": rf_watchdog.ALERTS_JSONL,
            "wd_reset": rf_watchdog.WD_RESET,
            "wd_mib": rf_watchdog.MIB_OBS,
            "wd_paging": rf_watchdog.PAGING_OBS,
            "wd_ha_url": rf_watchdog.HA_URL,
            "wd_alert_t": dict(rf_watchdog.ALERT_T),
        }

        rf_collector.DB = self.db_path
        rf_collector.HIST_T.clear()
        deck_server.RFDB = self.db_path
        deck_server.DECK_TOKEN_FILE = self.token_file
        deck_server.AUTH_TOKEN = self.token
        rf_watchdog.DB = self.db_path
        rf_watchdog.STATE = self.state_path
        rf_watchdog.LTE_STATE = self.lte_state_path
        rf_watchdog.BASE = self.base_path
        rf_watchdog.OUT = self.out_path
        rf_watchdog.ALERTS_JSONL = self.alerts_jsonl
        rf_watchdog.WD_RESET = self.wd_reset
        rf_watchdog.MIB_OBS = self.mib_obs
        rf_watchdog.PAGING_OBS = self.paging_obs
        rf_watchdog.HA_URL = ""
        rf_watchdog.ALERT_T.clear()

        self.httpd = None
        self.thread = None

    def tearDown(self):
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
        rf_watchdog.stop_ha_worker(drain=False)
        rf_collector.DB = self._orig["collector_db"]
        rf_collector.HIST_T.clear()
        rf_collector.HIST_T.update(self._orig["collector_hist_t"])
        deck_server.RFDB = self._orig["server_rfdb"]
        deck_server.AUTH_TOKEN = self._orig["server_token"]
        deck_server.DECK_TOKEN_FILE = self._orig["server_token_file"]
        rf_watchdog.DB = self._orig["wd_db"]
        rf_watchdog.STATE = self._orig["wd_state"]
        rf_watchdog.LTE_STATE = self._orig["wd_lte_state"]
        rf_watchdog.BASE = self._orig["wd_base"]
        rf_watchdog.OUT = self._orig["wd_out"]
        rf_watchdog.ALERTS_JSONL = self._orig["wd_alerts"]
        rf_watchdog.WD_RESET = self._orig["wd_reset"]
        rf_watchdog.MIB_OBS = self._orig["wd_mib"]
        rf_watchdog.PAGING_OBS = self._orig["wd_paging"]
        rf_watchdog.HA_URL = self._orig["wd_ha_url"]
        rf_watchdog.ALERT_T.clear()
        rf_watchdog.ALERT_T.update(self._orig["wd_alert_t"])
        deck_server.invalidate_s2_cache()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _start_server(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def _get_json(self, path):
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            return json.loads(resp.read().decode("utf-8"))

    def test_pre_9591643_migration_rebuilds_with_nocase_merges_rows_and_preserves_samples_and_lte_case(self):
        now = time.time()
        total_hist = _seed_pre_9591643_db(self.db_path, now)

        conn = rf_collector.db_init()
        try:
            # 1. All target tables declare COLLATE NOCASE.
            for tbl in ("wifi", "rssi_hist", "watch", "notes", "rssi_hist_keys"):
                ddl = conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
                    (tbl,),
                ).fetchone()[0]
                self.assertIn("COLLATE NOCASE", ddl.upper(), f"{tbl} missing COLLATE NOCASE: {ddl}")

            idx_sql = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_rssi_hist_key_ts'"
            ).fetchone()[0]
            self.assertIn("COLLATE NOCASE", idx_sql.upper())

            # 2. Duplicate wifi rows merged into lowercase, preserving earliest first and latest last/rssi.
            wifi_rows = conn.execute(
                "SELECT bssid, ssid, rssi, first, last FROM wifi ORDER BY bssid"
            ).fetchall()
            self.assertEqual(len(wifi_rows), 2)
            self.assertEqual(wifi_rows[0][0], "aa:bb:cc:dd:ee:01")
            self.assertEqual(wifi_rows[0][2], -54)
            self.assertAlmostEqual(wifi_rows[0][3], now - 7200, places=3)
            self.assertAlmostEqual(wifi_rows[0][4], now - 10, places=3)
            self.assertEqual(wifi_rows[1][0], "aa:bb:cc:dd:ee:02")

            # 3. All rssi_hist samples preserved; w: keys lowercased; L: and c: keys preserve case.
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0], total_hist)
            hist_keys = {r[0] for r in conn.execute("SELECT DISTINCT key FROM rssi_hist").fetchall()}
            self.assertEqual(
                hist_keys,
                {"w:aa:bb:cc:dd:ee:01", "w:aa:bb:cc:dd:ee:02", "L:248:66786", "c:248"},
            )
            rk_keys = {r[0] for r in conn.execute("SELECT key FROM rssi_hist_keys").fetchall()}
            self.assertEqual(rk_keys, hist_keys)

            # 4. Watch and notes merged into lowercase w: keys while preserving L: keys.
            watch_rows = conn.execute("SELECT key, ts FROM watch ORDER BY key COLLATE BINARY").fetchall()
            self.assertEqual(
                [r[0] for r in watch_rows],
                ["L:248:66786", "w:aa:bb:cc:dd:ee:01", "w:aa:bb:cc:dd:ee:02"],
            )
            watch_by_k = dict(watch_rows)
            self.assertAlmostEqual(watch_by_k["w:aa:bb:cc:dd:ee:01"], now - 5000, places=3)

            notes_rows = conn.execute("SELECT key, txt FROM notes ORDER BY key COLLATE BINARY").fetchall()
            self.assertEqual(
                notes_rows,
                [
                    ("L:248:66786", "Local Macro"),
                    ("w:aa:bb:cc:dd:ee:01", "Primary Router"),
                    ("w:aa:bb:cc:dd:ee:02", "Office 5G"),
                ],
            )
        finally:
            conn.close()

    def test_nocase_uniqueness_rejects_case_variant_duplicates_in_wifi_watch_notes(self):
        conn = rf_collector.db_init()
        try:
            conn.execute(
                "INSERT INTO wifi(bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last, node_id) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                ("AA:BB:CC:DD:EE:FF", "TestAP", 6, 2437, -50, "WPA2", "V", 100.0, 200.0, "tb-x704v"),
            )
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO wifi(bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last, node_id) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    ("aa:bb:cc:dd:ee:ff", "TestAP", 6, 2437, -50, "WPA2", "V", 100.0, 200.0, "tb-x704v"),
                )

            conn.execute("INSERT INTO watch(key, ts) VALUES(?,?)", ("w:AA:BB:CC:DD:EE:FF", 100.0))
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO watch(key, ts) VALUES(?,?)", ("w:aa:bb:cc:dd:ee:ff", 200.0))

            conn.execute("INSERT INTO notes(key, txt) VALUES(?,?)", ("w:AA:BB:CC:DD:EE:FF", "first"))
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO notes(key, txt) VALUES(?,?)", ("w:aa:bb:cc:dd:ee:ff", "second"))
        finally:
            conn.close()

    def test_normal_restart_skips_nocase_write_lock_and_disk_guardrail_protects_rssi_hist(self):
        now = time.time()
        total_hist = _seed_pre_9591643_db(self.db_path, now)

        # Low free disk space -> skips rssi_hist rebuild safely, still migrates wifi/watch/notes.
        with mock.patch("rf_collector.shutil.disk_usage", return_value=_DiskUsage(10**9, 10**9 - 1024, 1024)):
            conn = rf_collector.db_init()
            try:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0], total_hist)
                self.assertTrue(rf_collector._table_col_has_nocase(conn, "wifi", "bssid"))
                self.assertTrue(rf_collector._table_col_has_nocase(conn, "watch", "key"))
                self.assertTrue(rf_collector._table_col_has_nocase(conn, "notes", "key"))
                self.assertFalse(rf_collector._table_col_has_nocase(conn, "rssi_hist", "key"))
            finally:
                conn.close()

        # Once space is available, rssi_hist migrates cleanly.
        conn = rf_collector.db_init()
        try:
            self.assertTrue(rf_collector._table_col_has_nocase(conn, "rssi_hist", "key"))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0], total_hist)
            # Subsequent check returns False immediately (no write lock needed on normal restart).
            self.assertFalse(rf_collector._migrate_nocase_collation(conn, db_path=self.db_path))
        finally:
            conn.close()

    def test_watchdog_run_cycle_triggers_watchlist_seen_and_zero_false_evil_twin(self):
        now = time.time()
        _seed_pre_9591643_db(self.db_path, now)
        conn = rf_collector.db_init()
        conn.close()

        # Legacy watchdog.json with uppercase BSSIDs, watch_state, and cipher_evt.
        legacy_base = {
            "bssids": {
                "AA:BB:CC:DD:EE:01": {"ssid": "HomeNet", "first": now - 7200},
                "AA:BB:CC:DD:EE:02": {"ssid": "OfficeAP", "first": now - 5400},
            },
            "ssid_bss": {
                "HomeNet": {"AA:BB:CC:DD:EE:01": 2437},
                "OfficeAP": {"AA:BB:CC:DD:EE:02": 5180},
            },
            "watch_state": {
                "w:AA:BB:CC:DD:EE:01": {"last": now - 3600},
                "w:AA:BB:CC:DD:EE:02": {"last": now - 50},
            },
            "cipher_evt": {
                "AA:BB:CC:DD:EE:01|OPEN": int(now // 86400),
            },
        }
        with open(self.base_path, "w", encoding="utf-8") as fh:
            json.dump(legacy_base, fh)
        with open(self.state_path, "w", encoding="utf-8") as fh:
            json.dump({}, fh)

        base, dirty = rf_watchdog.load_base(self.base_path)
        self.assertTrue(dirty)
        self.assertIn("aa:bb:cc:dd:ee:01", base["bssids"])
        self.assertNotIn("AA:BB:CC:DD:EE:01", base["bssids"])
        self.assertIn("w:aa:bb:cc:dd:ee:01", base["watch_state"])
        self.assertIn("aa:bb:cc:dd:ee:01|OPEN", base["cipher_evt"])

        next_base, next_alerts, _ = rf_watchdog.run_cycle(base, [], dirty=dirty)
        rules = [a["rule"] for a in next_alerts]
        self.assertIn("WATCHLIST_SEEN", rules)
        self.assertNotIn("EVIL_TWIN", rules)
        self.assertNotIn("NEW_BSSID", rules)
        ws_alerts = [a for a in next_alerts if a["rule"] == "WATCHLIST_SEEN"]
        self.assertEqual(len(ws_alerts), 1)
        self.assertEqual(ws_alerts[0]["key"], "WATCH:w:aa:bb:cc:dd:ee:01")
        self.assertIn("aa:bb:cc:dd:ee:01", next_base["ssid_bss"]["HomeNet"])

    def test_server_endpoints_unify_contacts_labels_and_hists_across_key_cases(self):
        now = time.time()
        _seed_pre_9591643_db(self.db_path, now)
        conn = rf_collector.db_init()
        conn.close()
        deck_server.invalidate_s2_cache()

        # 1. atlas() returns unified lowercase contacts with notes and full hist counts.
        atlas_rows = deck_server.atlas(24)
        self.assertEqual(len(atlas_rows), 2)
        by_bssid = {r["bssid"]: r for r in atlas_rows}
        self.assertIn("aa:bb:cc:dd:ee:01", by_bssid)
        self.assertEqual(by_bssid["aa:bb:cc:dd:ee:01"]["label"], "Primary Router")
        self.assertEqual(by_bssid["aa:bb:cc:dd:ee:01"]["hist_n"], 6)
        self.assertIn("aa:bb:cc:dd:ee:02", by_bssid)
        self.assertEqual(by_bssid["aa:bb:cc:dd:ee:02"]["label"], "Office 5G")
        self.assertEqual(by_bssid["aa:bb:cc:dd:ee:02"]["hist_n"], 5)

        # 2. heat() counts unified Wi-Fi contacts per channel.
        heat_data = deck_server.heat(hours=2, bucket=300)
        self.assertIn(6, heat_data["chans"])
        self.assertIn(36, heat_data["chans"])
        self.assertEqual(max(heat_data["grid"][6]), 1)
        self.assertEqual(max(heat_data["grid"][36]), 1)

        # 3. insights_bundle() returns unified lowercase Wi-Fi keys and preserves L: keys.
        ins = deck_server.insights_bundle()
        contacts = ins["contacts"]
        self.assertIn("w:aa:bb:cc:dd:ee:01", contacts)
        self.assertNotIn("w:AA:BB:CC:DD:EE:01", contacts)
        self.assertEqual(contacts["w:aa:bb:cc:dd:ee:01"]["n"], 6)
        self.assertEqual(contacts["w:aa:bb:cc:dd:ee:01"]["label"], "Primary Router")
        self.assertIn("w:aa:bb:cc:dd:ee:02", contacts)
        self.assertEqual(contacts["w:aa:bb:cc:dd:ee:02"]["n"], 5)
        self.assertIn("L:248:66786", contacts)

        # 4. HTTP contact_api() and hists_api() unify regardless of input key case.
        self._start_server()
        c_upper = self._get_json(f"/api/contact?key={urllib.parse.quote('w:AA:BB:CC:DD:EE:01')}")
        c_lower = self._get_json(f"/api/contact?key={urllib.parse.quote('w:aa:bb:cc:dd:ee:01')}")
        self.assertEqual(c_upper["key"], "w:aa:bb:cc:dd:ee:01")
        self.assertEqual(c_upper["note"], "Primary Router")
        self.assertTrue(c_upper["watch"])
        self.assertEqual(len(c_upper["hist"]), 6)
        self.assertEqual(c_upper["facts"]["bssid"], "aa:bb:cc:dd:ee:01")
        self.assertEqual(c_upper, c_lower)

        hists = self._get_json("/api/hists?mins=120")
        self.assertIn("w:aa:bb:cc:dd:ee:01", hists)
        self.assertNotIn("w:AA:BB:CC:DD:EE:01", hists)
        self.assertIn("w:aa:bb:cc:dd:ee:02", hists)
        self.assertIn("L:248:66786", hists)


if __name__ == "__main__":
    unittest.main()
