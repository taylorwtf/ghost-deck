#!/usr/bin/env python3
"""Regression tests for legacy BSSID lowercase migration and boundary normalization."""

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

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import rf_collector  # noqa: E402
import rf_watchdog  # noqa: E402


class TestBssidLowercaseMigration(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="bssid_lower_")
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
        self.token = "test-bssid-lower-token-0123456789abcdef"
        with open(self.token_file, "w", encoding="utf-8") as fh:
            fh.write(self.token + "\n")
        os.chmod(self.token_file, 0o600)

        self._orig = {
            "collector_db": rf_collector.DB,
            "server_rfdb": deck_server.RFDB,
            "server_token": deck_server.AUTH_TOKEN,
            "server_token_file": deck_server.DECK_TOKEN_FILE,
            "wd_db": rf_watchdog.DB,
            "wd_state": rf_watchdog.STATE,
            "wd_lte": rf_watchdog.LTE_STATE,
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
        deck_server.RFDB = self.db_path
        deck_server.DECK_TOKEN_FILE = self.token_file
        deck_server.AUTH_TOKEN = self.token
        deck_server.invalidate_field_cache()
        deck_server.invalidate_graph_snapshot_cache()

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
        rf_watchdog.stop_ha_worker(timeout=2.0, drain=False)
        rf_collector.DB = self._orig["collector_db"]
        deck_server.RFDB = self._orig["server_rfdb"]
        deck_server.AUTH_TOKEN = self._orig["server_token"]
        deck_server.DECK_TOKEN_FILE = self._orig["server_token_file"]
        deck_server.invalidate_field_cache()
        deck_server.invalidate_graph_snapshot_cache()

        rf_watchdog.DB = self._orig["wd_db"]
        rf_watchdog.STATE = self._orig["wd_state"]
        rf_watchdog.LTE_STATE = self._orig["wd_lte"]
        rf_watchdog.BASE = self._orig["wd_base"]
        rf_watchdog.OUT = self._orig["wd_out"]
        rf_watchdog.ALERTS_JSONL = self._orig["wd_alerts"]
        rf_watchdog.WD_RESET = self._orig["wd_reset"]
        rf_watchdog.MIB_OBS = self._orig["wd_mib"]
        rf_watchdog.PAGING_OBS = self._orig["wd_paging"]
        rf_watchdog.HA_URL = self._orig["wd_ha_url"]
        rf_watchdog.ALERT_T.clear()
        rf_watchdog.ALERT_T.update(self._orig["wd_alert_t"])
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

    def _seed_legacy_uppercase_db(self):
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
            """
        )
        conn.commit()
        return conn

    def test_db_init_migrates_legacy_uppercase_duplicates_and_is_idempotent(self):
        now_ts = time.time()
        legacy = self._seed_legacy_uppercase_db()
        try:
            # wifi: uppercase older row + lowercase newer row + pure uppercase row
            legacy.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                ("AA:BB:CC:DD:EE:FF", "OldSSID", 1, 2412, -78, "WPA2", "OldVend", now_ts - 7200, now_ts - 600),
            )
            legacy.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                ("aa:bb:cc:dd:ee:ff", "CorpNet-5G", 36, 5180, -52, "WPA3", "NewVend", now_ts - 3600, now_ts - 30),
            )
            legacy.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                ("11:22:33:AA:BB:CC", "MixedCaseSSID", 6, 2437, -65, "OPEN", "VendB", now_ts - 1800, now_ts - 120),
            )

            # watch: uppercase + mixed-case + lowercase + LTE key
            legacy.execute("INSERT INTO watch VALUES(?, ?)", ("w:AA:BB:CC:DD:EE:FF", now_ts - 500))
            legacy.execute("INSERT INTO watch VALUES(?, ?)", ("w:Aa:Bb:Cc:Dd:Ee:Ff", now_ts - 100))
            legacy.execute("INSERT INTO watch VALUES(?, ?)", ("w:aa:bb:cc:dd:ee:ff", now_ts - 300))
            legacy.execute("INSERT INTO watch VALUES(?, ?)", ("L:123:66786", now_ts - 50))

            # notes: non-empty older uppercase + empty newer lowercase -> keep non-empty note verbatim
            legacy.execute("INSERT INTO notes VALUES(?, ?)", ("w:AA:BB:CC:DD:EE:FF", "Front Lobby AP"))
            legacy.execute("INSERT INTO notes VALUES(?, ?)", ("w:aa:bb:cc:dd:ee:ff", "   "))
            # notes: two non-empty colliding rows -> keep most recent (highest rowid)
            legacy.execute("INSERT INTO notes VALUES(?, ?)", ("w:11:22:33:AA:BB:CC", "First Note"))
            legacy.execute("INSERT INTO notes VALUES(?, ?)", ("w:11:22:33:aa:bb:cc", "Updated Mixed Note"))
            # notes: LTE key preserved verbatim
            legacy.execute("INSERT INTO notes VALUES(?, ?)", ("L:123:66786", "Tower Alpha"))

            # rssi_hist: uppercase, mixed-case, lowercase w: keys + LTE L: and c: keys
            legacy.execute("INSERT INTO rssi_hist VALUES(?, ?, ?)", ("w:AA:BB:CC:DD:EE:FF", now_ts - 600, -70.0))
            legacy.execute("INSERT INTO rssi_hist VALUES(?, ?, ?)", ("w:Aa:Bb:Cc:Dd:Ee:Ff", now_ts - 300, -64.0))
            legacy.execute("INSERT INTO rssi_hist VALUES(?, ?, ?)", ("w:aa:bb:cc:dd:ee:ff", now_ts - 60, -52.0))
            legacy.execute("INSERT INTO rssi_hist VALUES(?, ?, ?)", ("w:11:22:33:AA:BB:CC", now_ts - 120, -65.0))
            legacy.execute("INSERT INTO rssi_hist VALUES(?, ?, ?)", ("L:123:66786", now_ts - 90, -95.0))
            legacy.execute("INSERT INTO rssi_hist VALUES(?, ?, ?)", ("c:123", now_ts - 80, -96.0))
            legacy.commit()
        finally:
            legacy.close()

        conn = rf_collector.db_init()
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 1)

            wifi_rows = conn.execute(
                "SELECT bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last FROM wifi ORDER BY bssid"
            ).fetchall()
            self.assertEqual(len(wifi_rows), 2)
            self.assertEqual(wifi_rows[0][0], "11:22:33:aa:bb:cc")
            self.assertEqual(wifi_rows[0][1], "MixedCaseSSID")
            self.assertEqual(wifi_rows[1][0], "aa:bb:cc:dd:ee:ff")
            # Metadata from most recent row, earliest first, latest last
            self.assertEqual(wifi_rows[1][1], "CorpNet-5G")
            self.assertEqual(wifi_rows[1][2], 36)
            self.assertEqual(wifi_rows[1][3], 5180)
            self.assertEqual(wifi_rows[1][4], -52)
            self.assertEqual(wifi_rows[1][5], "WPA3")
            self.assertEqual(wifi_rows[1][6], "NewVend")
            self.assertAlmostEqual(wifi_rows[1][7], now_ts - 7200, places=3)
            self.assertAlmostEqual(wifi_rows[1][8], now_ts - 30, places=3)

            watch_rows = conn.execute("SELECT key, ts FROM watch ORDER BY key").fetchall()
            self.assertEqual(
                [(k, round(ts, 2)) for k, ts in watch_rows],
                [("L:123:66786", round(now_ts - 50, 2)), ("w:aa:bb:cc:dd:ee:ff", round(now_ts - 100, 2))],
            )

            notes_rows = conn.execute("SELECT key, txt FROM notes ORDER BY key").fetchall()
            self.assertEqual(
                notes_rows,
                [
                    ("L:123:66786", "Tower Alpha"),
                    ("w:11:22:33:aa:bb:cc", "Updated Mixed Note"),
                    ("w:aa:bb:cc:dd:ee:ff", "Front Lobby AP"),
                ],
            )

            hist_keys = sorted(set(r[0] for r in conn.execute("SELECT key FROM rssi_hist").fetchall()))
            self.assertEqual(
                hist_keys,
                ["L:123:66786", "c:123", "w:11:22:33:aa:bb:cc", "w:aa:bb:cc:dd:ee:ff"],
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM rssi_hist WHERE key='w:aa:bb:cc:dd:ee:ff'").fetchone()[0],
                3,
            )

            hk_keys = sorted(r[0] for r in conn.execute("SELECT key FROM rssi_hist_keys").fetchall())
            self.assertEqual(
                hk_keys,
                ["L:123:66786", "c:123", "w:11:22:33:aa:bb:cc", "w:aa:bb:cc:dd:ee:ff"],
            )
            hk_last = conn.execute(
                "SELECT last_ts FROM rssi_hist_keys WHERE key='w:aa:bb:cc:dd:ee:ff'"
            ).fetchone()[0]
            self.assertAlmostEqual(hk_last, now_ts - 60, places=3)
        finally:
            conn.close()

        # Second db_init() performs no writes (PRAGMA data_version unchanged on another connection)
        observer = sqlite3.connect(self.db_path)
        try:
            ver_before = observer.execute("PRAGMA data_version").fetchone()[0]
            again = rf_collector.db_init()
            try:
                self.assertEqual(again.execute("SELECT COUNT(*) FROM wifi").fetchone()[0], 2)
                self.assertEqual(again.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0], 6)
                self.assertEqual(again.execute("SELECT COUNT(*) FROM watch").fetchone()[0], 2)
                self.assertEqual(again.execute("SELECT COUNT(*) FROM notes").fetchone()[0], 3)
            finally:
                again.close()
            ver_after = observer.execute("PRAGMA data_version").fetchone()[0]
            self.assertEqual(ver_before, ver_after)
        finally:
            observer.close()

    def test_migration_rolls_back_cleanly_on_error(self):
        legacy = self._seed_legacy_uppercase_db()
        try:
            legacy.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                ("AA:BB:CC:DD:EE:FF", "TestNet", 6, 2437, -60, "WPA2", "V", 100.0, 200.0),
            )
            legacy.execute("INSERT INTO rssi_hist VALUES(?, ?, ?)", ("w:AA:BB:CC:DD:EE:FF", 200.0, -60.0))
            # Trigger that forces a failure during rssi_hist UPDATE
            legacy.execute(
                "CREATE TRIGGER fail_hist_update BEFORE UPDATE ON rssi_hist "
                "BEGIN SELECT RAISE(ABORT, 'simulated failure'); END"
            )
            legacy.commit()
        finally:
            legacy.close()

        with self.assertRaises(sqlite3.IntegrityError):
            rf_collector.db_init()

        with sqlite3.connect(self.db_path) as check:
            self.assertEqual(check.execute("PRAGMA user_version").fetchone()[0], 0)
            self.assertEqual(
                check.execute("SELECT bssid FROM wifi").fetchall(),
                [("AA:BB:CC:DD:EE:FF",)],
            )
            self.assertEqual(
                check.execute("SELECT key FROM rssi_hist").fetchall(),
                [("w:AA:BB:CC:DD:EE:FF",)],
            )

    def test_watchdog_normalizes_legacy_baseline_and_rolling_restart_db(self):
        now_ts = time.time()
        legacy_base = {
            "bssids": {
                "AA:BB:CC:DD:EE:FF": {"ssid": "CorpNet", "first": now_ts - 7200},
                "aa:bb:cc:dd:ee:ff": {"ssid": "CorpNet", "first": now_ts - 3600},
            },
            "ssid_bss": {
                "CorpNet": {"AA:BB:CC:DD:EE:FF": 2437},
                "LegacyListNet": [["11:22:33:AA:BB:CC", 5180]],
            },
            "watch_state": {
                "w:AA:BB:CC:DD:EE:FF": {"last": now_ts - 3600},
                "L:123:66786": {"last": now_ts - 3600},
            },
            "cipher_evt": {
                "AA:BB:CC:DD:EE:FF|OPEN": int(now_ts // 86400),
            },
        }
        with open(self.base_path, "w", encoding="utf-8") as fh:
            json.dump(legacy_base, fh)

        base, dirty = rf_watchdog.load_base(self.base_path)
        self.assertTrue(dirty)
        self.assertEqual(list(base["bssids"].keys()), ["aa:bb:cc:dd:ee:ff"])
        self.assertAlmostEqual(base["bssids"]["aa:bb:cc:dd:ee:ff"]["first"], now_ts - 7200, places=2)
        self.assertEqual(base["ssid_bss"]["CorpNet"], {"aa:bb:cc:dd:ee:ff": 2437})
        self.assertEqual(base["ssid_bss"]["LegacyListNet"], {"11:22:33:aa:bb:cc": 5180})
        self.assertEqual(set(base["watch_state"].keys()), {"w:aa:bb:cc:dd:ee:ff", "L:123:66786"})
        self.assertEqual(base["cipher_evt"], {f"aa:bb:cc:dd:ee:ff|OPEN": int(now_ts // 86400)})

        # Idempotent: calling normalize_base again reports dirty=False
        _, dirty_again = rf_watchdog.normalize_base(base)
        self.assertFalse(dirty_again)

        # Simulate rolling restart: DB still has uppercase watch + lowercase wifi (unmigrated)
        conn = self._seed_legacy_uppercase_db()
        try:
            conn.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                ("aa:bb:cc:dd:ee:ff", "CorpNet", 6, 2437, -55, "OPEN", "V", now_ts - 7200, now_ts - 10),
            )
            conn.execute("INSERT INTO watch VALUES(?, ?)", ("w:AA:BB:CC:DD:EE:FF", now_ts - 4000))
            conn.commit()
        finally:
            conn.close()

        next_base, next_alerts, _ = rf_watchdog.run_cycle(base, [], dirty=dirty)
        rules = [a["rule"] for a in next_alerts]
        self.assertNotIn("NEW_BSSID", rules)
        self.assertNotIn("EVIL_TWIN", rules)
        self.assertIn("WATCHLIST_SEEN", rules)
        wl_alert = [a for a in next_alerts if a["rule"] == "WATCHLIST_SEEN"][0]
        self.assertEqual(wl_alert["key"], "WATCH:w:aa:bb:cc:dd:ee:ff")
        self.assertEqual(list(next_base["bssids"].keys()), ["aa:bb:cc:dd:ee:ff"])

        # Persisted watchdog.json has canonical lowercase keys
        with open(self.base_path, encoding="utf-8") as fh:
            saved = json.load(fh)
        self.assertIn("aa:bb:cc:dd:ee:ff", saved["bssids"])
        self.assertNotIn("AA:BB:CC:DD:EE:FF", saved["bssids"])
        self.assertIn("w:aa:bb:cc:dd:ee:ff", saved["watch_state"])
        self.assertNotIn("w:AA:BB:CC:DD:EE:FF", saved["watch_state"])

        # No duplicate CIPHER_OPEN event since cipher_evt was normalized for today
        with sqlite3.connect(self.db_path) as check:
            cipher_evts = check.execute("SELECT COUNT(*) FROM events WHERE kind='CIPHER_OPEN'").fetchone()[0]
            self.assertEqual(cipher_evts, 0)

    def test_end_to_end_api_consistency_and_joined_counts(self):
        now_ts = time.time()
        legacy = self._seed_legacy_uppercase_db()
        try:
            legacy.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                ("AA:BB:CC:DD:EE:FF", "OfficeWiFi", 6, 2437, -58, "WPA2", "Acme", now_ts - 3600, now_ts - 20),
            )
            for i in range(6):
                legacy.execute(
                    "INSERT INTO rssi_hist VALUES(?, ?, ?)",
                    ("w:AA:BB:CC:DD:EE:FF", now_ts - 600 + i * 90, -65.0 + i),
                )
            legacy.commit()
        finally:
            legacy.close()

        conn = rf_collector.db_init()
        conn.close()
        self._start_server()

        # Add watch and note with UPPERCASE w: key via do_action()
        self.assertEqual(
            deck_server.do_action(
                {"action": "watch_add", "key": "w:AA:BB:CC:DD:EE:FF"},
                auth_token=self.token,
            ),
            {"ok": True},
        )
        self.assertEqual(
            deck_server.do_action(
                {"action": "note_set", "key": "w:AA:BB:CC:DD:EE:FF", "txt": "Lobby Router"},
                auth_token=self.token,
            ),
            {"ok": True},
        )

        with sqlite3.connect(self.db_path) as check:
            self.assertEqual(check.execute("SELECT key FROM watch").fetchall(), [("w:aa:bb:cc:dd:ee:ff",)])
            self.assertEqual(
                check.execute("SELECT key, txt FROM notes").fetchall(),
                [("w:aa:bb:cc:dd:ee:ff", "Lobby Router")],
            )

        # Watchdog triggers WATCHLIST_SEEN when contact reappears after >30m gap
        base = {
            "bssids": {"aa:bb:cc:dd:ee:ff": {"ssid": "OfficeWiFi", "first": now_ts - 3600}},
            "ssid_bss": {"OfficeWiFi": {"aa:bb:cc:dd:ee:ff": 2437}},
            "watch_state": {"w:aa:bb:cc:dd:ee:ff": {"last": now_ts - 3600}},
        }
        _, alerts, _ = rf_watchdog.run_cycle(base, [])
        self.assertTrue(any(a["rule"] == "WATCHLIST_SEEN" and a["key"] == "WATCH:w:aa:bb:cc:dd:ee:ff" for a in alerts))

        # contact_api() returns identical payload for uppercase and lowercase w: queries
        c_upper = self._get_json(f"/api/contact?key={urllib.parse.quote('w:AA:BB:CC:DD:EE:FF')}")
        c_lower = self._get_json(f"/api/contact?key={urllib.parse.quote('w:aa:bb:cc:dd:ee:ff')}")
        self.assertEqual(c_upper, c_lower)
        self.assertEqual(c_lower["key"], "w:aa:bb:cc:dd:ee:ff")
        self.assertEqual(c_lower["facts"]["bssid"], "aa:bb:cc:dd:ee:ff")
        self.assertEqual(len(c_lower["hist"]), 6)
        self.assertEqual(c_lower["note"], "Lobby Router")
        self.assertTrue(c_lower["watch"])
        self.assertGreaterEqual(c_lower["active_days_7d"], 1)

        # heat(), atlas(), insights_bundle(), field_bundle(), hists_api(), meta_api()
        h = deck_server.heat(hours=6, bucket=300)
        self.assertIn(6, h["chans"])
        self.assertGreater(sum(h["grid"][6]), 0)

        a = deck_server.atlas(n=24)
        self.assertEqual(len(a), 1)
        self.assertEqual(a[0]["bssid"], "aa:bb:cc:dd:ee:ff")
        self.assertEqual(a[0]["hist_n"], 6)
        self.assertEqual(a[0]["label"], "Lobby Router")

        ins = deck_server.insights_bundle()
        self.assertIn("w:aa:bb:cc:dd:ee:ff", ins["contacts"])
        self.assertEqual(ins["contacts"]["w:aa:bb:cc:dd:ee:ff"]["n"], 6)
        self.assertEqual(ins["contacts"]["w:aa:bb:cc:dd:ee:ff"]["note"], "Lobby Router")

        fb = deck_server.field_bundle()
        self.assertIn("w:aa:bb:cc:dd:ee:ff", fb["watch"])
        self.assertTrue(any(k["k"] == "w:aa:bb:cc:dd:ee:ff" for k in fb["keys"]))

        hists = self._get_json("/api/hists?mins=40")
        self.assertIn("w:aa:bb:cc:dd:ee:ff", hists)
        self.assertEqual(len(hists["w:aa:bb:cc:dd:ee:ff"]), 6)

        meta = self._get_json("/api/meta")
        self.assertIn("w:aa:bb:cc:dd:ee:ff", meta["watch"])
        self.assertGreaterEqual(meta["presence_1h"], 1)
        self.assertEqual(meta["occ"].get("2.4G"), 1)


if __name__ == "__main__":
    unittest.main()
