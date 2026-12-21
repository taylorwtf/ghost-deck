#!/usr/bin/env python3
"""Regression tests for Wi-Fi BSSID key case normalization across APIs, migration, and FIELD."""

import functools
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
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import rf_collector  # noqa: E402


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass


def _create_legacy_schema(db_path):
    conn = sqlite3.connect(db_path)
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


class TestFieldBssidCaseNormalization(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="bssid_case_norm_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.token_file = os.path.join(self.tmpdir, "deck_token")
        self.token = "test-bssid-norm-token-0123456789abcdef"
        with open(self.token_file, "w", encoding="utf-8") as fh:
            fh.write(self.token + "\n")
        os.chmod(self.token_file, 0o600)

        self._orig_collector_db = rf_collector.DB
        self._orig_server_rfdb = deck_server.RFDB
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_token_file = deck_server.DECK_TOKEN_FILE
        self._orig_evt = deck_server.evt

        rf_collector.DB = self.db_path
        deck_server.RFDB = self.db_path
        deck_server.DECK_TOKEN_FILE = self.token_file
        deck_server.AUTH_TOKEN = self.token
        deck_server.evt = lambda *args, **kwargs: None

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
        deck_server.evt = self._orig_evt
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

    def test_unmigrated_legacy_uppercase_db_reads_via_apis(self):
        now = time.time()
        conn = _create_legacy_schema(self.db_path)
        try:
            conn.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                ("AA:BB:CC:DD:EE:01", "LegacyAP", 6, 2437, -55, "WPA2", "Acme", now - 3600, now - 30),
            )
            for i in range(5):
                conn.execute(
                    "INSERT INTO rssi_hist VALUES(?,?,?)",
                    ("w:AA:BB:CC:DD:EE:01", now - 600 + i * 120, -60 + i),
                )
                conn.execute(
                    "INSERT INTO rssi_hist VALUES(?,?,?)",
                    ("L:101:2100", now - 600 + i * 120, -45),
                )
            conn.execute(
                "INSERT INTO cells VALUES(?,?,?)",
                (now - 60, "READY", json.dumps([{"pci": 101, "earfcn": 2100}])),
            )
            conn.execute("INSERT INTO watch VALUES(?,?)", ("w:AA:BB:CC:DD:EE:01", now - 100))
            conn.execute("INSERT INTO watch VALUES(?,?)", ("L:101:2100", now - 50))
            conn.execute("INSERT INTO notes VALUES(?,?)", ("w:AA:BB:CC:DD:EE:01", "Watched AP"))
            conn.execute("INSERT INTO notes VALUES(?,?)", ("L:101:2100", "LTE Sector"))
            conn.commit()
        finally:
            conn.close()

        # Without running db_init() migration, read-only deck_server APIs must still normalize and match.
        fb = deck_server.field_bundle()
        field_keys = {item["k"] for item in fb["keys"]}
        self.assertIn("w:aa:bb:cc:dd:ee:01", field_keys)
        self.assertEqual(fb["watch"], ["L:101:2100", "w:aa:bb:cc:dd:ee:01"])

        self._start_server()
        meta = self._get_json("/api/meta")
        self.assertEqual(meta["watch"], ["L:101:2100", "w:aa:bb:cc:dd:ee:01"])

        for query_key in ("w:aa:bb:cc:dd:ee:01", "w:AA:BB:CC:DD:EE:01"):
            contact = self._get_json(f"/api/contact?key={urllib.parse.quote(query_key)}")
            self.assertEqual(contact["key"], "w:aa:bb:cc:dd:ee:01")
            self.assertIsNotNone(contact["facts"])
            self.assertEqual(contact["facts"]["bssid"], "aa:bb:cc:dd:ee:01")
            self.assertEqual(contact["facts"]["ssid"], "LegacyAP")
            self.assertEqual(len(contact["hist"]), 5)
            self.assertEqual(contact["note"], "Watched AP")
            self.assertTrue(contact["watch"])
            self.assertGreaterEqual(contact["active_days_7d"], 1)

        lte_contact = self._get_json(f"/api/contact?key={urllib.parse.quote('L:101:2100')}")
        self.assertEqual(lte_contact["key"], "L:101:2100")
        self.assertIsNone(lte_contact["facts"])
        self.assertEqual(len(lte_contact["hist"]), 5)
        self.assertEqual(lte_contact["note"], "LTE Sector")
        self.assertTrue(lte_contact["watch"])

    def test_unmigrated_mixed_case_duplicates_merged_in_contact_api_and_watch_lists(self):
        now = time.time()
        conn = _create_legacy_schema(self.db_path)
        try:
            conn.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                ("AA:BB:CC:DD:EE:02", "OldName", 1, 2412, -70, "WPA2", "OrigVendor", now - 7200, now - 600),
            )
            conn.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                ("aa:bb:cc:dd:ee:02", "NewName", 6, 2437, -50, "", "", now - 300, now - 10),
            )
            conn.execute("INSERT INTO rssi_hist VALUES(?,?,?)", ("w:AA:BB:CC:DD:EE:02", now - 500, -70))
            conn.execute("INSERT INTO rssi_hist VALUES(?,?,?)", ("w:AA:BB:CC:DD:EE:02", now - 400, -68))
            conn.execute("INSERT INTO rssi_hist VALUES(?,?,?)", ("w:aa:bb:cc:dd:ee:02", now - 200, -52))
            conn.execute("INSERT INTO rssi_hist VALUES(?,?,?)", ("w:aa:bb:cc:dd:ee:02", now - 100, -50))
            conn.execute("INSERT INTO watch VALUES(?,?)", ("w:AA:BB:CC:DD:EE:02", now - 400))
            conn.execute("INSERT INTO watch VALUES(?,?)", ("w:aa:bb:cc:dd:ee:02", now - 100))
            conn.execute("INSERT INTO notes VALUES(?,?)", ("w:AA:BB:CC:DD:EE:02", "Old note"))
            conn.execute("INSERT INTO notes VALUES(?,?)", ("w:aa:bb:cc:dd:ee:02", "New note"))
            conn.commit()
        finally:
            conn.close()

        fb = deck_server.field_bundle()
        self.assertEqual(fb["watch"], ["w:aa:bb:cc:dd:ee:02"])

        self._start_server()
        meta = self._get_json("/api/meta")
        self.assertEqual(meta["watch"], ["w:aa:bb:cc:dd:ee:02"])

        contact = self._get_json("/api/contact?key=w%3Aaa%3Abb%3Acc%3Add%3Aee%3A02")
        self.assertEqual(contact["facts"]["bssid"], "aa:bb:cc:dd:ee:02")
        self.assertEqual(contact["facts"]["ssid"], "NewName")
        self.assertEqual(contact["facts"]["vendor"], "OrigVendor")
        self.assertEqual(contact["facts"]["cipher"], "WPA2")
        self.assertAlmostEqual(contact["facts"]["first"], now - 7200, places=2)
        self.assertAlmostEqual(contact["facts"]["last"], now - 10, places=2)
        self.assertEqual(len(contact["hist"]), 4)
        self.assertEqual(contact["note"], "New note")
        self.assertTrue(contact["watch"])

    def test_do_action_normalizes_wifi_keys_and_deletes_legacy_variants(self):
        conn = _create_legacy_schema(self.db_path)
        try:
            conn.execute("INSERT INTO watch VALUES(?,?)", ("w:AA:BB:CC:DD:EE:03", 100.0))
            conn.execute("INSERT INTO watch VALUES(?,?)", ("L:101:2100", 150.0))
            conn.execute("INSERT INTO notes VALUES(?,?)", ("w:AA:BB:CC:DD:EE:03", "Legacy note"))
            conn.execute("INSERT INTO notes VALUES(?,?)", ("L:101:2100", "LTE note"))
            conn.commit()
        finally:
            conn.close()

        # Auth check must remain intact.
        self.assertEqual(
            deck_server.do_action({"action": "watch_add", "key": "w:AA:BB:CC:DD:EE:03"}, auth_token="bad"),
            {"ok": False, "err": "unauthorized"},
        )

        # watch_add with uppercase key replaces legacy uppercase row with single lowercase row.
        self.assertEqual(
            deck_server.do_action({"action": "watch_add", "key": "w: AA:BB:CC:DD:EE:03 "}, auth_token=self.token),
            {"ok": True},
        )
        with sqlite3.connect(self.db_path) as check:
            self.assertEqual(
                [r[0] for r in check.execute("SELECT key FROM watch ORDER BY key").fetchall()],
                ["L:101:2100", "w:aa:bb:cc:dd:ee:03"],
            )

        # Re-insert an uppercase variant directly to simulate mixed DB, then watch_del with lowercase clears both.
        with sqlite3.connect(self.db_path) as check:
            check.execute("INSERT INTO watch VALUES(?,?)", ("w:AA:BB:CC:DD:EE:03", 200.0))
            check.commit()
        self.assertEqual(
            deck_server.do_action({"action": "watch_del", "key": "w:aa:bb:cc:dd:ee:03"}, auth_token=self.token),
            {"ok": True},
        )
        with sqlite3.connect(self.db_path) as check:
            self.assertEqual(
                [r[0] for r in check.execute("SELECT key FROM watch ORDER BY key").fetchall()],
                ["L:101:2100"],
            )

        # note_set replaces legacy uppercase row with single lowercase row.
        self.assertEqual(
            deck_server.do_action(
                {"action": "note_set", "key": "w:AA:BB:CC:DD:EE:03", "txt": "Updated note"},
                auth_token=self.token,
            ),
            {"ok": True},
        )
        with sqlite3.connect(self.db_path) as check:
            self.assertEqual(
                check.execute("SELECT key, txt FROM notes ORDER BY key").fetchall(),
                [("L:101:2100", "LTE note"), ("w:aa:bb:cc:dd:ee:03", "Updated note")],
            )

        # Empty note_set removes all case variants while preserving L: keys.
        with sqlite3.connect(self.db_path) as check:
            check.execute("INSERT INTO notes VALUES(?,?)", ("w:AA:BB:CC:DD:EE:03", "Dup upper"))
            check.commit()
        self.assertEqual(
            deck_server.do_action(
                {"action": "note_set", "key": "w:aa:bb:cc:dd:ee:03", "txt": ""},
                auth_token=self.token,
            ),
            {"ok": True},
        )
        with sqlite3.connect(self.db_path) as check:
            self.assertEqual(
                check.execute("SELECT key, txt FROM notes ORDER BY key").fetchall(),
                [("L:101:2100", "LTE note")],
            )

    def test_db_init_migration_lowercases_merges_duplicates_and_is_idempotent(self):
        conn = _create_legacy_schema(self.db_path)
        try:
            # wifi: uppercase-only, duplicate case pair, and already-lowercase
            conn.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                ("AA:BB:CC:DD:EE:11", "UpperOnly", 1, 2412, -62, "WPA2", "Vend1", 100.0, 200.0),
            )
            conn.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                ("AA:BB:CC:DD:EE:22", "OldSSID", 1, 2412, -70, "WPA2", "Vend2", 100.0, 200.0),
            )
            conn.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                ("aa:bb:cc:dd:ee:22", "NewSSID", 6, 2437, -50, "", "", 150.0, 300.0),
            )
            conn.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                ("aa:bb:cc:dd:ee:33", "AlreadyLower", 11, 2462, -55, "WPA3", "Vend3", 50.0, 400.0),
            )

            # rssi_hist: uppercase w:, lowercase w:, and non-Wi-Fi L:
            conn.execute("INSERT INTO rssi_hist VALUES(?,?,?)", ("w:AA:BB:CC:DD:EE:11", 1000.0, -60))
            conn.execute("INSERT INTO rssi_hist VALUES(?,?,?)", ("w:aa:bb:cc:dd:ee:33", 1001.0, -55))
            conn.execute("INSERT INTO rssi_hist VALUES(?,?,?)", ("L:101:2100", 1002.0, -45))

            # watch: uppercase-only, duplicate case pair (upper has newer ts), and L:
            conn.execute("INSERT INTO watch VALUES(?,?)", ("w:AA:BB:CC:DD:EE:11", 250.0))
            conn.execute("INSERT INTO watch VALUES(?,?)", ("w:AA:BB:CC:DD:EE:22", 500.0))
            conn.execute("INSERT INTO watch VALUES(?,?)", ("w:aa:bb:cc:dd:ee:22", 400.0))
            conn.execute("INSERT INTO watch VALUES(?,?)", ("L:101:2100", 600.0))

            # notes: uppercase-only, duplicate pairs (both orders), and L:
            conn.execute("INSERT INTO notes VALUES(?,?)", ("w:AA:BB:CC:DD:EE:11", "Upper note"))
            conn.execute("INSERT INTO notes VALUES(?,?)", ("w:AA:BB:CC:DD:EE:22", "Older upper"))
            conn.execute("INSERT INTO notes VALUES(?,?)", ("w:aa:bb:cc:dd:ee:22", "Newer lower"))
            conn.execute("INSERT INTO notes VALUES(?,?)", ("w:aa:bb:cc:dd:ee:44", "Older lower"))
            conn.execute("INSERT INTO notes VALUES(?,?)", ("w:AA:BB:CC:DD:EE:44", "Newer upper"))
            conn.execute("INSERT INTO notes VALUES(?,?)", ("L:101:2100", "Keep LTE"))
            conn.commit()
        finally:
            conn.close()

        # Hold a read-only WAL connection open during migration.
        ro_conn = deck_server.s2_db()
        try:
            migrated = rf_collector.db_init()
            try:
                wifi_rows = migrated.execute(
                    "SELECT bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last FROM wifi ORDER BY bssid"
                ).fetchall()
                self.assertEqual(
                    wifi_rows,
                    [
                        ("aa:bb:cc:dd:ee:11", "UpperOnly", 1, 2412, -62, "WPA2", "Vend1", 100.0, 200.0),
                        ("aa:bb:cc:dd:ee:22", "NewSSID", 6, 2437, -50, "WPA2", "Vend2", 100.0, 300.0),
                        ("aa:bb:cc:dd:ee:33", "AlreadyLower", 11, 2462, -55, "WPA3", "Vend3", 50.0, 400.0),
                    ],
                )

                rssi_rows = migrated.execute("SELECT key, ts, v FROM rssi_hist ORDER BY ts").fetchall()
                self.assertEqual(
                    rssi_rows,
                    [
                        ("w:aa:bb:cc:dd:ee:11", 1000.0, -60.0),
                        ("w:aa:bb:cc:dd:ee:33", 1001.0, -55.0),
                        ("L:101:2100", 1002.0, -45.0),
                    ],
                )

                watch_rows = migrated.execute("SELECT key, ts FROM watch ORDER BY key").fetchall()
                self.assertEqual(
                    watch_rows,
                    [
                        ("L:101:2100", 600.0),
                        ("w:aa:bb:cc:dd:ee:11", 250.0),
                        ("w:aa:bb:cc:dd:ee:22", 500.0),
                    ],
                )

                notes_rows = migrated.execute("SELECT key, txt FROM notes ORDER BY key").fetchall()
                self.assertEqual(
                    notes_rows,
                    [
                        ("L:101:2100", "Keep LTE"),
                        ("w:aa:bb:cc:dd:ee:11", "Upper note"),
                        ("w:aa:bb:cc:dd:ee:22", "Newer lower"),
                        ("w:aa:bb:cc:dd:ee:44", "Newer upper"),
                    ],
                )
            finally:
                migrated.close()

            # Read-only WAL connection continues to work cleanly after migration.
            self.assertEqual(
                ro_conn.execute("SELECT ssid FROM wifi WHERE bssid='aa:bb:cc:dd:ee:22'").fetchone(),
                ("NewSSID",),
            )
        finally:
            ro_conn.close()

        # Repeated db_init() is idempotent.
        again = rf_collector.db_init()
        try:
            self.assertEqual(
                again.execute("SELECT key, ts FROM watch ORDER BY key").fetchall(),
                [
                    ("L:101:2100", 600.0),
                    ("w:aa:bb:cc:dd:ee:11", 250.0),
                    ("w:aa:bb:cc:dd:ee:22", 500.0),
                ],
            )
        finally:
            again.close()

    def test_index_html_has_es5_field_watch_helpers(self):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html = fh.read()
        self.assertIn("function normWifiKey(k)", html)
        self.assertIn("function fieldIsWatched(k)", html)
        self.assertIn("fieldIsWatched(vke.k)", html)
        self.assertIn("normWifiKey(F.keys[q].k)===wk", html)
        self.assertIn("openDrawer(best.k)", html)


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestFieldWatchCaseInsensitiveBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        handler = functools.partial(_QuietHandler, directory=DECK_DIR)
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.port = cls.httpd.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}/index.html"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def test_field_watch_matches_uppercase_watch_against_lowercase_key(self):
        now_s = int(time.time())
        mins = 1440
        row_chars = [" "] * mins
        for idx in range(mins - 90, mins):
            row_chars[idx] = chr(143 - 52)
        field_payload = {
            "t0": now_s - mins * 60,
            "t1": now_s,
            "mins": mins,
            "keys": [
                {
                    "k": "w:aa:bb:cc:dd:ee:01",
                    "kind": "wifi",
                    "mhz": 2437,
                    "label": "LEGACY-WATCH-AP",
                    "row": "".join(row_chars),
                }
            ],
            "evts": [],
            # Stale payload with uppercase watch key vs lowercase emitter key
            "watch": ["w:AA:BB:CC:DD:EE:01", "L:101:2100"],
        }

        ctx = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))

        def handle_route(route):
            url = route.request.url
            if "/api/field_prov" in url:
                body = json.dumps({"fix_n": 1, "nofix_n": 0, "wifi_n": 1, "lte_n": 0, "evt_n": 0, "ring_n": 0})
            elif "/api/field" in url:
                body = json.dumps(field_payload)
            elif "/api/contact" in url:
                body = json.dumps(
                    {
                        "key": "w:aa:bb:cc:dd:ee:01",
                        "facts": {
                            "bssid": "aa:bb:cc:dd:ee:01",
                            "ssid": "LEGACY-WATCH-AP",
                            "mhz": 2437,
                            "chan": 6,
                            "rssi": -52,
                        },
                        "hist": [[now_s - 120, -54], [now_s - 60, -52]],
                        "note": "Legacy watched AP",
                        "watch": True,
                        "active_days_7d": 2,
                    }
                )
            else:
                body = json.dumps({})
            route.fulfill(status=200, content_type="application/json", body=body)

        page.route("**/api/**", handle_route)
        try:
            page.goto(self.base_url, wait_until="domcontentloaded")
            page.wait_for_timeout(300)
            result = page.evaluate(
                """() => {
                F = {
                    t0: 0, t1: 86400, mins: 1440,
                    keys: [{k: "w:aa:bb:cc:dd:ee:01", kind: "wifi", mhz: 2437, label: "LEGACY-WATCH-AP", row: "   AAA"}],
                    evts: [],
                    watch: ["w:AA:BB:CC:DD:EE:01", "L:101:2100"]
                };
                return {
                    normUpper: normWifiKey("w:AA:BB:CC:DD:EE:01"),
                    normSpaced: normWifiKey("w: AA:BB:CC:DD:EE:01 "),
                    normLte: normWifiKey("L:101:2100"),
                    watchedLower: fieldIsWatched("w:aa:bb:cc:dd:ee:01"),
                    watchedUpper: fieldIsWatched("w:AA:BB:CC:DD:EE:01"),
                    watchedLte: fieldIsWatched("L:101:2100"),
                    watchedOther: fieldIsWatched("w:11:22:33:44:55:66")
                };
            }"""
            )
            self.assertEqual(result["normUpper"], "w:aa:bb:cc:dd:ee:01")
            self.assertEqual(result["normSpaced"], "w:aa:bb:cc:dd:ee:01")
            self.assertEqual(result["normLte"], "L:101:2100")
            self.assertTrue(result["watchedLower"])
            self.assertTrue(result["watchedUpper"])
            self.assertTrue(result["watchedLte"])
            self.assertFalse(result["watchedOther"])
            self.assertEqual(errors, [])
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
