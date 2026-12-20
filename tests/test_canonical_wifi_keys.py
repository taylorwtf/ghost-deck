#!/usr/bin/env python3
"""Unit and regression tests for canonical lowercase Wi-Fi key migration and API normalization."""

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

import deck_server  # noqa: E402
import rf_collector  # noqa: E402
import rf_keys  # noqa: E402


class TestRfKeysHelper(unittest.TestCase):
    def test_normalize_bssid(self):
        self.assertEqual(rf_keys.normalize_bssid("  AA:BB:CC:DD:EE:FF \n"), "aa:bb:cc:dd:ee:ff")
        self.assertEqual(rf_keys.normalize_bssid("aa:bb:cc:dd:ee:ff"), "aa:bb:cc:dd:ee:ff")
        self.assertEqual(rf_keys.normalize_bssid(None), "")
        self.assertEqual(rf_keys.normalize_bssid(123), "")

    def test_normalize_contact_key_preserves_non_wifi_prefixes(self):
        self.assertEqual(rf_keys.normalize_contact_key("w:AA:BB:CC:DD:EE:FF"), "w:aa:bb:cc:dd:ee:ff")
        self.assertEqual(rf_keys.normalize_contact_key(" w: Aa:Bb:Cc:Dd:Ee:Ff "), "w:aa:bb:cc:dd:ee:ff")
        self.assertEqual(rf_keys.normalize_contact_key("L:123:5180"), "L:123:5180")
        self.assertEqual(rf_keys.normalize_contact_key("L:PCI:42"), "L:PCI:42")
        self.assertEqual(rf_keys.normalize_contact_key("W:AA:BB"), "W:AA:BB")
        self.assertIsNone(rf_keys.normalize_contact_key(None))

    def test_normalize_cipher_evt_key(self):
        self.assertEqual(rf_keys.normalize_cipher_evt_key("AA:BB:CC:DD:EE:FF|OPEN"), "aa:bb:cc:dd:ee:ff|OPEN")
        self.assertEqual(rf_keys.normalize_cipher_evt_key("Aa:Bb:Cc:Dd:Ee:Ff|WPA-PSK"), "aa:bb:cc:dd:ee:ff|WPA-PSK")
        self.assertEqual(rf_keys.normalize_cipher_evt_key("no-pipe"), "no-pipe")


class TestCanonicalWifiKeyMigrationAndServerAPIs(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="canon_wifi_keys_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.token_file = os.path.join(self.tmpdir, "deck_token")
        self.token = "test-canon-wifi-token-0123456789abcdef"
        with open(self.token_file, "w", encoding="utf-8") as fh:
            fh.write(self.token + "\n")
        os.chmod(self.token_file, 0o600)

        self._orig_collector_db = rf_collector.DB
        self._orig_server_rfdb = deck_server.RFDB
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_token_file = deck_server.DECK_TOKEN_FILE

        rf_collector.DB = self.db_path
        deck_server.RFDB = self.db_path
        deck_server.DECK_TOKEN_FILE = self.token_file
        deck_server.AUTH_TOKEN = self.token

        with deck_server._FIRST_SEEN_LOCK:
            deck_server._FIRST_SEEN_CACHE.clear()
            deck_server._FIRST_SEEN_DB_ID = None

        self.httpd = None
        self.thread = None

    def tearDown(self):
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
        rf_collector.DB = self._orig_collector_db
        deck_server.RFDB = self._orig_server_rfdb
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.DECK_TOKEN_FILE = self._orig_token_file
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

    def _create_base_schema(self):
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
            """
        )
        conn.commit()
        return conn

    def test_db_init_merges_mixed_case_rows_preserves_metadata_and_is_idempotent(self):
        conn = self._create_base_schema()
        try:
            # wifi: uppercase has earlier first (100), lowercase has later last (500) + latest metadata
            conn.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                ("AA:BB:CC:DD:EE:01", "OldSSID", 1, 2412, -70, "WPA2", "OldVend", 100.0, 200.0),
            )
            conn.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                ("aa:bb:cc:dd:ee:01", "NewSSID", 6, 2437, -55, "WPA3", "NewVend", 300.0, 500.0),
            )
            # wifi: uppercase has later last (600) than lowercase (400), lowercase has earlier first (50)
            conn.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                ("aa:bb:cc:dd:ee:02", "OlderLower", 36, 5180, -68, "WPA2", "V1", 50.0, 400.0),
            )
            conn.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                ("AA:BB:CC:DD:EE:02", "NewerUpper", 44, 5220, -49, "WPA3", "V2", 250.0, 600.0),
            )
            # watch: duplicate upper + lower -> keep latest ts; preserve L: key verbatim
            conn.execute("INSERT INTO watch VALUES(?,?)", ("w:AA:BB:CC:DD:EE:01", 900.0))
            conn.execute("INSERT INTO watch VALUES(?,?)", ("w:aa:bb:cc:dd:ee:01", 700.0))
            conn.execute("INSERT INTO watch VALUES(?,?)", ("L:123:5180", 800.0))
            # notes: duplicate upper + lower -> keep highest rowid (most recent text); preserve L: key
            conn.execute("INSERT INTO notes VALUES(?,?)", ("w:aa:bb:cc:dd:ee:01", "earlier note"))
            conn.execute("INSERT INTO notes VALUES(?,?)", ("w:AA:BB:CC:DD:EE:01", "most recent note"))
            conn.execute("INSERT INTO notes VALUES(?,?)", ("L:123:5180", "lte tower note"))
            # rssi_hist: mixed-case w: rows + L: row
            conn.execute("INSERT INTO rssi_hist VALUES(?,?,?)", ("w:AA:BB:CC:DD:EE:01", 1000.0, -62.0))
            conn.execute("INSERT INTO rssi_hist VALUES(?,?,?)", ("w:Aa:Bb:Cc:Dd:Ee:01", 1060.0, -58.0))
            conn.execute("INSERT INTO rssi_hist VALUES(?,?,?)", ("w:aa:bb:cc:dd:ee:01", 1120.0, -54.0))
            conn.execute("INSERT INTO rssi_hist VALUES(?,?,?)", ("L:123:5180", 1100.0, -85.0))
            conn.commit()
        finally:
            conn.close()

        # Hold a read-only WAL connection open during migration (simulating deck_server.s2_db()).
        ro_conn = deck_server.s2_db()
        try:
            self.assertEqual(ro_conn.execute("SELECT COUNT(*) FROM wifi").fetchone()[0], 4)

            c1 = rf_collector.db_init()
            try:
                wifi_rows = c1.execute(
                    "SELECT bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last FROM wifi ORDER BY bssid"
                ).fetchall()
                self.assertEqual(
                    wifi_rows,
                    [
                        ("aa:bb:cc:dd:ee:01", "NewSSID", 6, 2437, -55, "WPA3", "NewVend", 100.0, 500.0),
                        ("aa:bb:cc:dd:ee:02", "NewerUpper", 44, 5220, -49, "WPA3", "V2", 50.0, 600.0),
                    ],
                )
                watch_rows = c1.execute("SELECT key, ts FROM watch ORDER BY key").fetchall()
                self.assertEqual(
                    watch_rows,
                    [("L:123:5180", 800.0), ("w:aa:bb:cc:dd:ee:01", 900.0)],
                )
                notes_rows = c1.execute("SELECT key, txt FROM notes ORDER BY key").fetchall()
                self.assertEqual(
                    notes_rows,
                    [("L:123:5180", "lte tower note"), ("w:aa:bb:cc:dd:ee:01", "most recent note")],
                )
                hist_rows = c1.execute("SELECT key, ts, v FROM rssi_hist ORDER BY ts").fetchall()
                self.assertEqual(
                    hist_rows,
                    [
                        ("w:aa:bb:cc:dd:ee:01", 1000.0, -62.0),
                        ("w:aa:bb:cc:dd:ee:01", 1060.0, -58.0),
                        ("L:123:5180", 1100.0, -85.0),
                        ("w:aa:bb:cc:dd:ee:01", 1120.0, -54.0),
                    ],
                )
            finally:
                c1.close()

            # Read-only WAL connection continues to work cleanly after migration.
            self.assertEqual(ro_conn.execute("SELECT COUNT(*) FROM wifi").fetchone()[0], 2)
        finally:
            ro_conn.close()

        # Second db_init() call must perform zero writes and leave row counts unchanged.
        c2 = rf_collector.db_init()
        try:
            self.assertEqual(c2.total_changes, 0)
            self.assertEqual(c2.execute("SELECT COUNT(*) FROM wifi").fetchone()[0], 2)
            self.assertEqual(c2.execute("SELECT COUNT(*) FROM watch").fetchone()[0], 2)
            self.assertEqual(c2.execute("SELECT COUNT(*) FROM notes").fetchone()[0], 2)
            self.assertEqual(c2.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0], 4)
        finally:
            c2.close()

    def test_rssi_hist_migration_batches_across_multiple_transactions(self):
        conn = self._create_base_schema()
        try:
            for i in range(12):
                conn.execute("INSERT INTO rssi_hist VALUES(?,?,?)", ("w:AA:BB:CC:DD:EE:FF", 1000.0 + i, -60.0))
            conn.execute("INSERT INTO rssi_hist VALUES(?,?,?)", ("L:99:1000", 1050.0, -90.0))
            conn.commit()
        finally:
            conn.close()

        conn = sqlite3.connect(self.db_path, timeout=15)
        try:
            rf_collector._migrate_lowercase_wifi_keys(conn, hist_batch_size=5)
            keys = conn.execute("SELECT key, COUNT(*) FROM rssi_hist GROUP BY key ORDER BY key").fetchall()
            self.assertEqual(keys, [("L:99:1000", 1), ("w:aa:bb:cc:dd:ee:ff", 12)])
        finally:
            conn.close()

    def test_do_action_and_all_server_endpoints_normalize_wifi_keys_and_preserve_lte_keys(self):
        now = 1_750_000_000.0
        conn = self._create_base_schema()
        try:
            # Seed unmigrated mixed-case rows to verify defensive server reads even before migration.
            conn.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                ("AA:BB:CC:DD:EE:FF", "MixedAP", 36, 5180, -60, "WPA2", "LabVend", now - 7200, now - 600),
            )
            conn.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                ("aa:bb:cc:dd:ee:ff", "MixedAP", 36, 5180, -50, "WPA2", "LabVend", now - 300, now - 10),
            )
            # 5 samples in the last hour across mixed cases so insights_bundle & field_bundle include it.
            for k, ts_off, rssi in [
                ("w:AA:BB:CC:DD:EE:FF", 720, -66.0),
                ("w:AA:BB:CC:DD:EE:FF", 600, -64.0),
                ("w:Aa:Bb:Cc:Dd:Ee:Ff", 480, -60.0),
                ("w:aa:bb:cc:dd:ee:ff", 360, -56.0),
                ("w:AA:BB:CC:DD:EE:FF", 120, -50.0),
            ]:
                conn.execute("INSERT INTO rssi_hist VALUES(?,?,?)", (k, now - ts_off, rssi))
            # LTE contact with uppercase L: prefix must remain uppercase.
            for ts_off, rssi in [(720, -89.0), (600, -88.0), (480, -87.0), (360, -86.0), (120, -85.0)]:
                conn.execute("INSERT INTO rssi_hist VALUES(?,?,?)", ("L:123:5180", now - ts_off, rssi))
            conn.commit()
        finally:
            conn.close()

        self._start_server()

        # do_action with uppercase w: key stores canonical lowercase; L: key stays uppercase.
        self.assertEqual(
            deck_server.do_action({"action": "watch_add", "key": "w:AA:BB:CC:DD:EE:FF"}, auth_token=self.token),
            {"ok": True},
        )
        self.assertEqual(
            deck_server.do_action({"action": "watch_add", "key": "L:123:5180"}, auth_token=self.token),
            {"ok": True},
        )
        self.assertEqual(
            deck_server.do_action(
                {"action": "note_set", "key": "w:AA:BB:CC:DD:EE:FF", "txt": "Watched AP"},
                auth_token=self.token,
            ),
            {"ok": True},
        )
        self.assertEqual(
            deck_server.do_action(
                {"action": "note_set", "key": "L:123:5180", "txt": "Macro Cell"},
                auth_token=self.token,
            ),
            {"ok": True},
        )

        with sqlite3.connect(self.db_path) as check:
            self.assertEqual(
                check.execute("SELECT key FROM watch ORDER BY key").fetchall(),
                [("L:123:5180",), ("w:aa:bb:cc:dd:ee:ff",)],
            )
            self.assertEqual(
                check.execute("SELECT key, txt FROM notes ORDER BY key").fetchall(),
                [("L:123:5180", "Macro Cell"), ("w:aa:bb:cc:dd:ee:ff", "Watched AP")],
            )

        with mock.patch("time.time", return_value=now):
            # contact_api with uppercase query returns canonical lowercase key, merged facts, all 4 hist samples, note, watch.
            contact = self._get_json("/api/contact?key=" + urllib.parse.quote("w:AA:BB:CC:DD:EE:FF"))
            self.assertEqual(contact["key"], "w:aa:bb:cc:dd:ee:ff")
            self.assertEqual(contact["facts"]["bssid"], "aa:bb:cc:dd:ee:ff")
            self.assertEqual(contact["facts"]["first"], now - 7200)
            self.assertEqual(contact["facts"]["last"], now - 10)
            self.assertEqual(contact["facts"]["rssi"], -50)
            self.assertEqual(len(contact["hist"]), 5)
            self.assertEqual(contact["note"], "Watched AP")
            self.assertTrue(contact["watch"])

            # contact_api with L: key preserves uppercase L: prefix.
            lte_contact = self._get_json("/api/contact?key=" + urllib.parse.quote("L:123:5180"))
            self.assertEqual(lte_contact["key"], "L:123:5180")
            self.assertEqual(lte_contact["note"], "Macro Cell")
            self.assertTrue(lte_contact["watch"])
            self.assertEqual(len(lte_contact["hist"]), 5)

            # meta_api returns canonical watch list, deduplicated occupancy (1 AP on 5G, not 2), and presence_1h (2 contacts).
            meta = self._get_json("/api/meta")
            self.assertEqual(sorted(meta["watch"]), ["L:123:5180", "w:aa:bb:cc:dd:ee:ff"])
            self.assertEqual(meta["occ"], {"5G": 1})
            self.assertEqual(meta["presence_1h"], 2)

            # field_bundle returns canonical lowercase w: keys and deduplicated watch list.
            fb = deck_server.field_bundle()
            self.assertEqual(sorted(fb["watch"]), ["L:123:5180", "w:aa:bb:cc:dd:ee:ff"])
            self.assertEqual([item["k"] for item in fb["keys"]], ["w:aa:bb:cc:dd:ee:ff"])

            # insights_bundle unifies mixed-case rssi_hist under canonical lowercase w: key and preserves L:.
            ib = deck_server.insights_bundle()
            self.assertEqual(sorted(ib["contacts"].keys()), ["L:123:5180", "w:aa:bb:cc:dd:ee:ff"])
            self.assertEqual(ib["contacts"]["w:aa:bb:cc:dd:ee:ff"]["n"], 5)
            self.assertEqual(ib["contacts"]["w:aa:bb:cc:dd:ee:ff"]["note"], "Watched AP")

            # hists_api returns unified lowercase w: key with all 5 samples sorted chronologically, plus L:.
            hists = self._get_json("/api/hists?mins=40")
            self.assertEqual(sorted(hists.keys()), ["L:123:5180", "w:aa:bb:cc:dd:ee:ff"])
            self.assertEqual(len(hists["w:aa:bb:cc:dd:ee:ff"]), 5)
            self.assertEqual(
                [pt[0] for pt in hists["w:aa:bb:cc:dd:ee:ff"]],
                sorted(pt[0] for pt in hists["w:aa:bb:cc:dd:ee:ff"]),
            )

        # watch_del with uppercase w: key deletes the canonical lowercase row.
        self.assertEqual(
            deck_server.do_action({"action": "watch_del", "key": "w:AA:BB:CC:DD:EE:FF"}, auth_token=self.token),
            {"ok": True},
        )
        with sqlite3.connect(self.db_path) as check:
            self.assertEqual(check.execute("SELECT key FROM watch").fetchall(), [("L:123:5180",)])


if __name__ == "__main__":
    unittest.main()
