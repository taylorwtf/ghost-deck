#!/usr/bin/env python3
"""Regression tests for BSSID lowercase startup migration and read/write normalization."""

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
from http.server import ThreadingHTTPServer
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import bssid_norm  # noqa: E402
import deck_server  # noqa: E402
import rf_collector  # noqa: E402
import rf_watchdog  # noqa: E402


class TestBssidNormHelpers(unittest.TestCase):
    def test_norm_bssid_and_contact_key_preserve_non_wifi(self):
        self.assertEqual(bssid_norm.norm_bssid("  AA:BB:CC:DD:EE:FF \n"), "aa:bb:cc:dd:ee:ff")
        self.assertIsNone(bssid_norm.norm_bssid(None))

        self.assertEqual(bssid_norm.norm_contact_key("w:AA:BB:CC:DD:EE:FF"), "w:aa:bb:cc:dd:ee:ff")
        self.assertEqual(bssid_norm.norm_contact_key(" W: AA:BB:CC:DD:EE:FF "), "w:aa:bb:cc:dd:ee:ff")
        # Non-Wi-Fi keys must remain untouched.
        self.assertEqual(bssid_norm.norm_contact_key("L:123:1950"), "L:123:1950")
        self.assertEqual(bssid_norm.norm_contact_key("BLE:AA:BB:CC:DD:EE:FF"), "BLE:AA:BB:CC:DD:EE:FF")
        self.assertIsNone(bssid_norm.norm_contact_key(None))

    def test_norm_wifi_event_data_preserves_ssid_and_non_wifi(self):
        self.assertEqual(
            bssid_norm.norm_wifi_event_data("wifi", "NEW_BSSID", " AA:BB:CC:DD:EE:FF "),
            "aa:bb:cc:dd:ee:ff",
        )
        self.assertEqual(
            bssid_norm.norm_wifi_event_data("wifi", "new_bss", "AA:BB:CC:DD:EE:FF CorpWiFi-5G"),
            "aa:bb:cc:dd:ee:ff CorpWiFi-5G",
        )
        self.assertEqual(
            bssid_norm.norm_wifi_event_data("watch", "WATCHLIST_SEEN", "w:AA:BB:CC:DD:EE:FF"),
            "w:aa:bb:cc:dd:ee:ff",
        )
        self.assertEqual(
            bssid_norm.norm_wifi_event_data("watch", "WATCHLIST_SEEN", "L:123:1950"),
            "L:123:1950",
        )
        self.assertEqual(
            bssid_norm.norm_wifi_event_data(
                "watchdog",
                "EVIL_TWIN",
                "CafeNet: AA:BB:CC:DD:EE:01@2412 vs AA:BB:CC:DD:EE:02@2437",
            ),
            "CafeNet: aa:bb:cc:dd:ee:01@2412 vs aa:bb:cc:dd:ee:02@2437",
        )
        self.assertEqual(
            bssid_norm.norm_wifi_event_data("watchdog", "CIPHER_OPEN", "GuestAP AA:BB:CC:DD:EE:01"),
            "GuestAP aa:bb:cc:dd:ee:01",
        )
        self.assertEqual(
            bssid_norm.norm_wifi_event_data("watchdog", "NEW_CELL", "123:456"),
            "123:456",
        )


class TestBssidCaseMigrationAndNormalization(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="bssid_case_mig_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.state_path = os.path.join(self.tmpdir, "deck_state.json")
        self.base_path = os.path.join(self.tmpdir, "watchdog.json")
        self.out_path = os.path.join(self.tmpdir, "watchdog_state.json")
        self.wd_reset_path = os.path.join(self.tmpdir, "wd_reset")
        self.lte_state_path = os.path.join(self.tmpdir, "lte_state.json")
        self.mib_obs_path = os.path.join(self.tmpdir, "mib_obs.json")
        self.paging_obs_path = os.path.join(self.tmpdir, "paging_obs.json")
        self.wifiscan_path = os.path.join(self.tmpdir, "wifi_scan.json")
        self.token_file = os.path.join(self.tmpdir, "deck_token")
        self.token = "test-bssid-case-token-0123456789abcdef"

        with open(self.token_file, "w", encoding="utf-8") as fh:
            fh.write(self.token + "\n")
        os.chmod(self.token_file, 0o600)
        with open(self.state_path, "w", encoding="utf-8") as fh:
            json.dump({}, fh)

        self._orig_collector = {
            "DB": rf_collector.DB,
            "WIFISCAN_PATHS": rf_collector.WIFISCAN_PATHS,
            "WIFISCAN_LAST": dict(rf_collector.WIFISCAN_LAST),
            "HIST_T": dict(rf_collector.HIST_T),
        }
        self._orig_watchdog = {
            "DB": rf_watchdog.DB,
            "STATE": rf_watchdog.STATE,
            "BASE": rf_watchdog.BASE,
            "OUT": rf_watchdog.OUT,
            "WD_RESET": rf_watchdog.WD_RESET,
            "LTE_STATE": rf_watchdog.LTE_STATE,
            "MIB_OBS": rf_watchdog.MIB_OBS,
            "PAGING_OBS": rf_watchdog.PAGING_OBS,
            "ha_push": rf_watchdog.ha_push,
            "_hb": rf_watchdog._hb,
        }
        self._orig_alert_t = dict(rf_watchdog.ALERT_T)
        self._orig_server = {
            "RFDB": deck_server.RFDB,
            "AUTH_TOKEN": deck_server.AUTH_TOKEN,
            "DECK_TOKEN_FILE": deck_server.DECK_TOKEN_FILE,
        }

        rf_collector.DB = self.db_path
        rf_collector.WIFISCAN_PATHS = (self.wifiscan_path,)
        rf_collector.WIFISCAN_LAST.clear()
        rf_collector.HIST_T.clear()

        rf_watchdog.DB = self.db_path
        rf_watchdog.STATE = self.state_path
        rf_watchdog.BASE = self.base_path
        rf_watchdog.OUT = self.out_path
        rf_watchdog.WD_RESET = self.wd_reset_path
        rf_watchdog.LTE_STATE = self.lte_state_path
        rf_watchdog.MIB_OBS = self.mib_obs_path
        rf_watchdog.PAGING_OBS = self.paging_obs_path
        rf_watchdog.ha_push = lambda *a, **kw: None
        rf_watchdog._hb = 0
        rf_watchdog.ALERT_T.clear()

        deck_server.RFDB = self.db_path
        deck_server.DECK_TOKEN_FILE = self.token_file
        deck_server.AUTH_TOKEN = self.token

        self.httpd = None
        self.thread = None

    def tearDown(self):
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
        rf_collector.DB = self._orig_collector["DB"]
        rf_collector.WIFISCAN_PATHS = self._orig_collector["WIFISCAN_PATHS"]
        rf_collector.WIFISCAN_LAST.clear()
        rf_collector.WIFISCAN_LAST.update(self._orig_collector["WIFISCAN_LAST"])
        rf_collector.HIST_T.clear()
        rf_collector.HIST_T.update(self._orig_collector["HIST_T"])

        for k, v in self._orig_watchdog.items():
            setattr(rf_watchdog, k, v)
        rf_watchdog.ALERT_T.clear()
        rf_watchdog.ALERT_T.update(self._orig_alert_t)

        for k, v in self._orig_server.items():
            setattr(deck_server, k, v)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _create_empty_schema(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(
            """
            CREATE TABLE wifi(bssid TEXT,ssid TEXT,chan INTEGER,mhz INTEGER,rssi INTEGER,
              cipher TEXT,vendor TEXT,first REAL,last REAL,PRIMARY KEY(bssid));
            CREATE TABLE events(ts REAL,src TEXT,kind TEXT,data TEXT);
            CREATE TABLE cells(ts REAL,sim TEXT,data TEXT);
            CREATE TABLE rssi_hist(key TEXT,ts REAL,v REAL);
            CREATE TABLE watch(key TEXT,ts REAL,PRIMARY KEY(key));
            CREATE TABLE notes(key TEXT,txt TEXT,PRIMARY KEY(key));
            CREATE TABLE gnss(ts REAL,lat REAL,lon REAL,alt REAL,sats INTEGER,cn0 REAL);
            CREATE INDEX idx_rssi_hist_ts ON rssi_hist(ts);
            CREATE INDEX idx_rssi_hist_key_ts ON rssi_hist(key, ts);
            CREATE INDEX idx_events_ts ON events(ts);
            CREATE INDEX idx_cells_ts ON cells(ts);
            """
        )
        conn.commit()
        return conn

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

    def test_db_init_migrates_and_merges_case_variants_and_is_idempotent(self):
        now_ts = time.time()
        conn = self._create_empty_schema()
        try:
            # AP1: uppercase older + lowercase newer collision
            conn.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                ("AA:BB:CC:DD:EE:01", "OldSSID", 1, 2412, -70, "WPA2", "OldVend", now_ts - 5000, now_ts - 2000),
            )
            conn.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                ("aa:bb:cc:dd:ee:01", "NewSSID", 6, 2437, -55, "WPA3", "NewVend", now_ts - 1000, now_ts - 10),
            )
            # AP2: only mixed-case with whitespace
            conn.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                (" 11:22:33:AA:bb:CC ", "MixedNet", 11, 2462, -62, "WPA2", "Vend2", now_ts - 3000, now_ts - 100),
            )

            # rssi_hist: uppercase, lowercase, mixed-case, and LTE key
            conn.executemany(
                "INSERT INTO rssi_hist VALUES(?,?,?)",
                [
                    ("w:AA:BB:CC:DD:EE:01", now_ts - 300, -68),
                    ("w:aa:bb:cc:dd:ee:01", now_ts - 120, -56),
                    ("W:11:22:33:AA:bb:CC", now_ts - 200, -62),
                    ("L:123:1950", now_ts - 100, -85),
                ],
            )

            # watch: collision (newest ts wins) + LTE key preserved
            conn.executemany(
                "INSERT INTO watch VALUES(?,?)",
                [
                    ("w:AA:BB:CC:DD:EE:01", now_ts - 4000),
                    ("w:aa:bb:cc:dd:ee:01", now_ts - 100),
                    ("w:11:22:33:AA:bb:CC", now_ts - 500),
                    ("L:123:1950", now_ts - 300),
                ],
            )

            # notes:
            # AP1: older non-empty vs newer empty -> keep non-empty!
            # AP2: older non-empty vs newer non-empty -> keep newer non-empty!
            # LTE key preserved unchanged.
            conn.executemany(
                "INSERT INTO notes VALUES(?,?)",
                [
                    ("w:AA:BB:CC:DD:EE:01", "Main Router"),
                    ("w:aa:bb:cc:dd:ee:01", "   "),
                    ("w:11:22:33:AA:bb:CC", "Old Label"),
                    ("w:11:22:33:aa:bb:cc", "Latest Label"),
                    ("L:123:1950", "Cell Tower A"),
                ],
            )

            # events: Wi-Fi events normalized, SSID case preserved, LTE untouched
            conn.executemany(
                "INSERT INTO events VALUES(?,?,?,?)",
                [
                    (now_ts - 4000, "wifi", "new_bss", "AA:BB:CC:DD:EE:01 MyHomeWiFi"),
                    (now_ts - 3900, "wifi", "NEW_BSSID", "AA:BB:CC:DD:EE:01"),
                    (now_ts - 3800, "watch", "WATCHLIST_SEEN", "w:AA:BB:CC:DD:EE:01"),
                    (now_ts - 3700, "watchdog", "EVIL_TWIN", "MyHomeWiFi: AA:BB:CC:DD:EE:01@2412 vs 11:22:33:AA:BB:CC@2437"),
                    (now_ts - 3600, "watchdog", "CIPHER_OPEN", "GuestAP AA:BB:CC:DD:EE:01"),
                    (now_ts - 3500, "watchdog", "NEW_CELL", "123:456"),
                    (now_ts - 3400, "watch", "WATCHLIST_SEEN", "L:123:1950"),
                ],
            )
            conn.commit()
        finally:
            conn.close()

        # Run startup migration
        migrated = rf_collector.db_init()
        try:
            wifi_rows = migrated.execute(
                "SELECT bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last FROM wifi ORDER BY bssid"
            ).fetchall()
            self.assertEqual(len(wifi_rows), 2)
            ap2, ap1 = wifi_rows[0], wifi_rows[1]
            self.assertEqual(ap1[0], "aa:bb:cc:dd:ee:01")
            self.assertEqual(ap1[1], "NewSSID")
            self.assertEqual(ap1[2], 6)
            self.assertEqual(ap1[3], 2437)
            self.assertEqual(ap1[4], -55)
            self.assertEqual(ap1[5], "WPA3")
            self.assertEqual(ap1[6], "NewVend")
            self.assertAlmostEqual(ap1[7], now_ts - 5000, places=3)  # earliest first
            self.assertAlmostEqual(ap1[8], now_ts - 10, places=3)  # latest last
            self.assertEqual(ap2[0], "11:22:33:aa:bb:cc")

            hist_rows = migrated.execute(
                "SELECT key, v FROM rssi_hist ORDER BY key, ts"
            ).fetchall()
            self.assertEqual(
                hist_rows,
                [
                    ("L:123:1950", -85),
                    ("w:11:22:33:aa:bb:cc", -62),
                    ("w:aa:bb:cc:dd:ee:01", -68),
                    ("w:aa:bb:cc:dd:ee:01", -56),
                ],
            )

            watch_rows = migrated.execute("SELECT key, ts FROM watch ORDER BY key").fetchall()
            self.assertEqual(
                [(k, round(ts, 1)) for k, ts in watch_rows],
                [
                    ("L:123:1950", round(now_ts - 300, 1)),
                    ("w:11:22:33:aa:bb:cc", round(now_ts - 500, 1)),
                    ("w:aa:bb:cc:dd:ee:01", round(now_ts - 100, 1)),
                ],
            )

            notes_rows = migrated.execute("SELECT key, txt FROM notes ORDER BY key").fetchall()
            self.assertEqual(
                notes_rows,
                [
                    ("L:123:1950", "Cell Tower A"),
                    ("w:11:22:33:aa:bb:cc", "Latest Label"),
                    ("w:aa:bb:cc:dd:ee:01", "Main Router"),
                ],
            )

            evt_rows = migrated.execute("SELECT kind, data FROM events ORDER BY ts").fetchall()
            self.assertEqual(
                evt_rows,
                [
                    ("new_bss", "aa:bb:cc:dd:ee:01 MyHomeWiFi"),
                    ("NEW_BSSID", "aa:bb:cc:dd:ee:01"),
                    ("WATCHLIST_SEEN", "w:aa:bb:cc:dd:ee:01"),
                    ("EVIL_TWIN", "MyHomeWiFi: aa:bb:cc:dd:ee:01@2412 vs 11:22:33:aa:bb:cc@2437"),
                    ("CIPHER_OPEN", "GuestAP aa:bb:cc:dd:ee:01"),
                    ("NEW_CELL", "123:456"),
                    ("WATCHLIST_SEEN", "L:123:1950"),
                ],
            )
        finally:
            migrated.close()

        # Re-running db_init() on an already-migrated DB must perform zero writes.
        traced_sql = []
        orig_connect = sqlite3.connect

        def tracing_connect(*args, **kwargs):
            c = orig_connect(*args, **kwargs)
            c.set_trace_callback(traced_sql.append)
            return c

        with mock.patch("rf_collector.sqlite3.connect", side_effect=tracing_connect):
            again = rf_collector.db_init()
            try:
                self.assertEqual(again.total_changes, 0)
            finally:
                again.close()

        write_stmts = [
            s for s in traced_sql
            if s.lstrip().upper().startswith(("BEGIN IMMEDIATE", "INSERT", "UPDATE", "DELETE"))
        ]
        self.assertEqual(write_stmts, [])

    def test_migration_rolls_back_cleanly_on_error(self):
        now_ts = time.time()
        conn = self._create_empty_schema()
        try:
            conn.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                ("AA:BB:CC:DD:EE:01", "Home", 1, 2412, -55, "WPA2", "V", now_ts - 100, now_ts - 10),
            )
            conn.execute("INSERT INTO rssi_hist VALUES(?,?,?)", ("w:AA:BB:CC:DD:EE:01", now_ts - 10, -55))
            conn.commit()
        finally:
            conn.close()

        # Force an error mid-transaction when updating rssi_hist.
        real_conn = sqlite3.connect(self.db_path)
        try:
            class FailingConn:
                def __init__(self, inner):
                    self._inner = inner

                def execute(self, sql, params=()):
                    if sql.lstrip().upper().startswith("UPDATE RSSI_HIST"):
                        raise sqlite3.OperationalError("simulated disk error")
                    return self._inner.execute(sql, params)

                def executemany(self, sql, seq):
                    return self._inner.executemany(sql, seq)

                def commit(self):
                    return self._inner.commit()

                def rollback(self):
                    return self._inner.rollback()

            with self.assertRaises(sqlite3.OperationalError):
                rf_collector._migrate_bssid_case(FailingConn(real_conn))

            # wifi table must be rolled back to its original uppercase row.
            self.assertEqual(
                real_conn.execute("SELECT bssid FROM wifi").fetchall(),
                [("AA:BB:CC:DD:EE:01",)],
            )
        finally:
            real_conn.close()

    def test_wifiscan_poll_and_wifi_poll_update_in_place_without_new_bss(self):
        now_ts = time.time()
        conn = self._create_empty_schema()
        try:
            conn.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                ("AA:BB:CC:DD:EE:01", "HomeWiFi", 1, 2412, -65, "WPA2", "V", now_ts - 3600, now_ts - 300),
            )
            conn.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                ("AA:BB:CC:DD:EE:02", "OfficeWiFi", 6, 2437, -70, "WPA2", "V", now_ts - 3600, now_ts - 300),
            )
            conn.commit()
        finally:
            conn.close()

        db = rf_collector.db_init()
        try:
            # 1. wifiscan_poll with uppercase BSSID updates AP1 in place, zero new_bss events.
            with open(self.wifiscan_path, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "ts": now_ts,
                        "rows": [["HomeWiFi", "AA:BB:CC:DD:EE:01", -52, 1, 2412, "[WPA2-PSK]"]],
                    },
                    fh,
                )
            st = {}
            self.assertTrue(rf_collector.wifiscan_poll(db, {}, st))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wifi").fetchone()[0], 2)
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM events WHERE kind='new_bss'").fetchone()[0],
                0,
            )
            row1 = db.execute(
                "SELECT bssid, rssi, first FROM wifi WHERE bssid='aa:bb:cc:dd:ee:01'"
            ).fetchone()
            self.assertEqual(row1[1], -52)
            self.assertAlmostEqual(row1[2], now_ts - 3600, places=3)

            # 2. wifi_poll (wpa SCAN_RESULTS path) with uppercase BSSID updates AP2 in place, zero new_bss events.
            os.unlink(self.wifiscan_path)
            scan_out = "bssid / frequency / signal level / flags / ssid\nAA:BB:CC:DD:EE:02\t2437\t-58\t[WPA2-PSK]\tOfficeWiFi\n"
            with mock.patch("rf_collector.wpa", return_value=scan_out):
                rf_collector.wifi_poll(db, {}, st)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wifi").fetchone()[0], 2)
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM events WHERE kind='new_bss'").fetchone()[0],
                0,
            )
            row2 = db.execute(
                "SELECT bssid, rssi, first FROM wifi WHERE bssid='aa:bb:cc:dd:ee:02'"
            ).fetchone()
            self.assertEqual(row2[1], -58)
            self.assertAlmostEqual(row2[2], now_ts - 3600, places=3)
        finally:
            db.close()

    def test_watchdog_normalizes_legacy_base_and_emits_watchlist_without_false_evil_twin(self):
        t0 = 1_700_000_000.0
        day = int(t0 // 86400)
        # Seed migrated lowercase DB with returning watched AP + another known AP on same SSID? No, same AP!
        conn = self._create_empty_schema()
        try:
            conn.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                ("aa:bb:cc:dd:ee:01", "HomeWiFi", 1, 2412, -52, "OPEN", "V", t0 - 7200, t0 - 15),
            )
            conn.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                ("aa:bb:cc:dd:ee:02", "OfficeWiFi", 6, 2437, -60, "WPA2", "V", t0 - 7200, t0 - 20),
            )
            conn.execute("INSERT INTO watch VALUES(?,?)", ("w:aa:bb:cc:dd:ee:01", t0 - 7200))
            conn.commit()
        finally:
            conn.close()

        # Legacy watchdog.json with uppercase keys across bssids, ssid_bss (dict + list), watch_state, cipher_evt.
        legacy_base = {
            "bssids": {
                "AA:BB:CC:DD:EE:01": {"ssid": "HomeWiFi", "first": t0 - 7200},
                "AA:BB:CC:DD:EE:02": {"ssid": "OfficeWiFi", "first": t0 - 7200},
            },
            "ssid_bss": {
                "HomeWiFi": {"AA:BB:CC:DD:EE:01": 2412},
                "OfficeWiFi": [["AA:BB:CC:DD:EE:02", 2437]],
            },
            "watch_state": {
                "w:AA:BB:CC:DD:EE:01": {"last": t0 - 2500},
            },
            "cipher_evt": {
                "AA:BB:CC:DD:EE:01|OPEN": day,
            },
        }
        with open(self.base_path, "w", encoding="utf-8") as fh:
            json.dump(legacy_base, fh)

        base, dirty = rf_watchdog.load_base(self.base_path)
        self.assertTrue(dirty)
        self.assertIn("aa:bb:cc:dd:ee:01", base["bssids"])
        self.assertNotIn("AA:BB:CC:DD:EE:01", base["bssids"])
        self.assertEqual(base["ssid_bss"]["HomeWiFi"], {"aa:bb:cc:dd:ee:01": 2412})
        self.assertEqual(base["ssid_bss"]["OfficeWiFi"], {"aa:bb:cc:dd:ee:02": 2437})
        self.assertEqual(base["watch_state"], {"w:aa:bb:cc:dd:ee:01": {"last": t0 - 2500}})
        self.assertEqual(base["cipher_evt"], {"aa:bb:cc:dd:ee:01|OPEN": day})

        with mock.patch("rf_watchdog.time.time", return_value=t0):
            base, alerts, wrote = rf_watchdog.run_cycle(base, [], dirty=dirty)
        self.assertTrue(wrote)

        # Must emit WATCHLIST_SEEN and zero NEW_BSSID / EVIL_TWIN / CIPHER_OPEN.
        rules = [a.get("rule") for a in alerts]
        self.assertEqual(rules, ["WATCHLIST_SEEN"])
        self.assertEqual(alerts[0]["key"], "WATCH:w:aa:bb:cc:dd:ee:01")

        # Reloading persisted watchdog.json must report dirty=False.
        _, dirty_after = rf_watchdog.load_base(self.base_path)
        self.assertFalse(dirty_after)

        # Even if DB has unmigrated duplicate case rows for the same AP, run_cycle must emit 0 EVIL_TWIN.
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                ("AA:BB:CC:DD:EE:01", "HomeWiFi", 1, 2412, -50, "OPEN", "V", t0 - 7200, t0 - 5),
            )
            conn.commit()
        finally:
            conn.close()
        with mock.patch("rf_watchdog.time.time", return_value=t0 + 5):
            _, alerts2, _ = rf_watchdog.run_cycle(base, [], dirty=False)
        self.assertEqual([a for a in alerts2 if a.get("rule") == "EVIL_TWIN"], [])
        self.assertEqual([a for a in alerts2 if a.get("rule") == "NEW_BSSID"], [])

    def test_deck_server_do_action_and_all_read_endpoints_normalize_wifi_keys(self):
        now_ts = time.time()
        conn = self._create_empty_schema()
        try:
            # Seed unmigrated mixed-case rows to verify server endpoints normalize even pre-migration.
            conn.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                ("AA:BB:CC:DD:EE:01", "HomeNet", 1, 2412, -65, "WPA2", "Vend", now_ts - 7200, now_ts - 600),
            )
            conn.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                ("aa:bb:cc:dd:ee:01", "HomeNet", 1, 2412, -52, "WPA2", "Vend", now_ts - 500, now_ts - 30),
            )
            # 6 samples split across uppercase & lowercase keys over 20 minutes
            for i in range(3):
                conn.execute(
                    "INSERT INTO rssi_hist VALUES(?,?,?)",
                    ("w:AA:BB:CC:DD:EE:01", now_ts - 1200 + i * 180, -64 + i),
                )
            for i in range(3):
                conn.execute(
                    "INSERT INTO rssi_hist VALUES(?,?,?)",
                    ("w:aa:bb:cc:dd:ee:01", now_ts - 600 + i * 180, -56 + i),
                )
            conn.execute("INSERT INTO rssi_hist VALUES(?,?,?)", ("L:123:1950", now_ts - 60, -85))
            conn.execute("INSERT INTO events VALUES(?,?,?,?)", (now_ts - 7200, "wifi", "NEW_BSSID", "AA:BB:CC:DD:EE:01"))
            conn.execute("INSERT INTO events VALUES(?,?,?,?)", (now_ts - 500, "wifi", "NEW_BSSID", "aa:bb:cc:dd:ee:01"))
            conn.commit()
        finally:
            conn.close()

        # do_action with uppercase w: key writes canonical lowercase key; L: key stays uppercase.
        self.assertEqual(
            deck_server.do_action({"action": "watch_add", "key": "w:AA:BB:CC:DD:EE:01"}, auth_token=self.token),
            {"ok": True},
        )
        self.assertEqual(
            deck_server.do_action({"action": "watch_add", "key": "L:123:1950"}, auth_token=self.token),
            {"ok": True},
        )
        self.assertEqual(
            deck_server.do_action(
                {"action": "note_set", "key": "w:AA:BB:CC:DD:EE:01", "txt": "Home AP"},
                auth_token=self.token,
            ),
            {"ok": True},
        )
        self.assertEqual(
            deck_server.do_action(
                {"action": "note_set", "key": "L:123:1950", "txt": "Tower 1"},
                auth_token=self.token,
            ),
            {"ok": True},
        )

        with sqlite3.connect(self.db_path) as check:
            self.assertEqual(
                check.execute("SELECT key FROM watch ORDER BY key").fetchall(),
                [("L:123:1950",), ("w:aa:bb:cc:dd:ee:01",)],
            )
            self.assertEqual(
                check.execute("SELECT key, txt FROM notes ORDER BY key").fetchall(),
                [("L:123:1950", "Tower 1"), ("w:aa:bb:cc:dd:ee:01", "Home AP")],
            )

        # atlas() returns single unified contact with summed hist_n=6, sight_n=2, label="Home AP".
        atlas_rows = deck_server.atlas()
        self.assertEqual(len(atlas_rows), 1)
        self.assertEqual(atlas_rows[0]["bssid"], "aa:bb:cc:dd:ee:01")
        self.assertEqual(atlas_rows[0]["hist_n"], 6)
        self.assertEqual(atlas_rows[0]["sight_n"], 2)
        self.assertEqual(atlas_rows[0]["label"], "Home AP")
        self.assertAlmostEqual(atlas_rows[0]["first"], now_ts - 7200, places=2)
        self.assertAlmostEqual(atlas_rows[0]["last"], now_ts - 30, places=2)

        # heat() deduplicates uppercase/lowercase keys in the same channel bucket.
        heat_data = deck_server.heat(hours=1, bucket=3600)
        self.assertEqual(heat_data["chans"], [1])
        self.assertEqual(heat_data["grid"][1], [1])

        # insights_bundle() merges all 6 samples and attaches the note under lowercase key.
        ins = deck_server.insights_bundle()
        self.assertIn("w:aa:bb:cc:dd:ee:01", ins["contacts"])
        self.assertNotIn("w:AA:BB:CC:DD:EE:01", ins["contacts"])
        self.assertEqual(ins["contacts"]["w:aa:bb:cc:dd:ee:01"]["n"], 6)
        self.assertEqual(ins["contacts"]["w:aa:bb:cc:dd:ee:01"]["note"], "Home AP")
        self.assertEqual(ins["contacts"]["w:aa:bb:cc:dd:ee:01"]["label"], "Home AP")

        # field_bundle() returns unified key and normalized watch list.
        fb = deck_server.field_bundle()
        self.assertEqual(sorted(fb["watch"]), ["L:123:1950", "w:aa:bb:cc:dd:ee:01"])
        wifi_keys = [k["k"] for k in fb["keys"] if k["kind"] == "wifi"]
        self.assertEqual(wifi_keys, ["w:aa:bb:cc:dd:ee:01"])

        # HTTP endpoints: contact_api (upper vs lower query), hists_api, meta_api.
        self._start_server()
        c_upper = self._get_json(f"/api/contact?key={urllib.parse.quote('w:AA:BB:CC:DD:EE:01')}")
        c_lower = self._get_json(f"/api/contact?key={urllib.parse.quote('w:aa:bb:cc:dd:ee:01')}")
        self.assertEqual(c_upper, c_lower)
        self.assertEqual(c_upper["key"], "w:aa:bb:cc:dd:ee:01")
        self.assertEqual(len(c_upper["hist"]), 6)
        self.assertEqual(c_upper["note"], "Home AP")
        self.assertTrue(c_upper["watch"])
        self.assertEqual(c_upper["facts"]["bssid"], "aa:bb:cc:dd:ee:01")
        self.assertEqual(c_upper["facts"]["rssi"], -52)

        hists = self._get_json("/api/hists?mins=60")
        self.assertIn("w:aa:bb:cc:dd:ee:01", hists)
        self.assertNotIn("w:AA:BB:CC:DD:EE:01", hists)
        self.assertEqual(len(hists["w:aa:bb:cc:dd:ee:01"]), 6)
        self.assertIn("L:123:1950", hists)

        meta = self._get_json("/api/meta")
        self.assertEqual(sorted(meta["watch"]), ["L:123:1950", "w:aa:bb:cc:dd:ee:01"])
        self.assertEqual(meta["occ"], {"2.4G": 1})
        self.assertEqual(meta["presence_1h"], 2)  # 1 Wi-Fi + 1 LTE

        # watch_del with uppercase key removes the canonical lowercase watch entry.
        self.assertEqual(
            deck_server.do_action({"action": "watch_del", "key": "w:AA:BB:CC:DD:EE:01"}, auth_token=self.token),
            {"ok": True},
        )
        c_after = self._get_json(f"/api/contact?key={urllib.parse.quote('w:aa:bb:cc:dd:ee:01')}")
        self.assertFalse(c_after["watch"])


if __name__ == "__main__":
    unittest.main()
