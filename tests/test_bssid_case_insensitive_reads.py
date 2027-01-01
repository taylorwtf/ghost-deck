#!/usr/bin/env python3
"""Regression tests for case-insensitive Wi-Fi BSSID reads without DB migration."""

import datetime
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
import rf_watchdog  # noqa: E402


def _init_db(db_path):
    with mock.patch.object(rf_collector, "DB", db_path):
        conn = rf_collector.db_init()
    conn.close()


class TestDbInitNoMigration(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="bssid_no_mig_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_db_init_preserves_preexisting_uppercase_rows(self):
        _init_db(self.db_path)
        now = time.time()
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "INSERT INTO wifi(bssid,ssid,chan,mhz,rssi,cipher,vendor,first,last) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                ("AA:BB:CC:DD:EE:FF", "LegacyNet", 6, 2437, -55, "WPA2", "Vendor", now - 600, now - 60),
            )
            conn.execute(
                "INSERT INTO rssi_hist(key,ts,v) VALUES(?,?,?)",
                ("w:AA:BB:CC:DD:EE:FF", now - 60, -55.0),
            )
            conn.execute("INSERT INTO watch(key,ts) VALUES(?,?)", ("w:AA:BB:CC:DD:EE:FF", now - 500))
            conn.execute("INSERT INTO notes(key,txt) VALUES(?,?)", ("w:AA:BB:CC:DD:EE:FF", "Keep Case"))
            conn.commit()
        finally:
            conn.close()

        # Re-running db_init must not rewrite any legacy uppercase rows.
        _init_db(self.db_path)

        conn = sqlite3.connect(self.db_path)
        try:
            self.assertEqual(
                conn.execute("SELECT bssid FROM wifi").fetchall(),
                [("AA:BB:CC:DD:EE:FF",)],
            )
            self.assertEqual(
                conn.execute("SELECT key FROM rssi_hist").fetchall(),
                [("w:AA:BB:CC:DD:EE:FF",)],
            )
            self.assertEqual(
                conn.execute("SELECT key FROM watch").fetchall(),
                [("w:AA:BB:CC:DD:EE:FF",)],
            )
            self.assertEqual(
                conn.execute("SELECT key, txt FROM notes").fetchall(),
                [("w:AA:BB:CC:DD:EE:FF", "Keep Case")],
            )
        finally:
            conn.close()


class TestRfWatchdogCaseInsensitive(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_watchdog_case_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.state_path = os.path.join(self.tmpdir, "deck_state.json")
        self.base_path = os.path.join(self.tmpdir, "watchdog.json")
        self.out_path = os.path.join(self.tmpdir, "watchdog_state.json")
        self.wd_reset_path = os.path.join(self.tmpdir, "wd_reset")
        self.lte_state_path = os.path.join(self.tmpdir, "lte_state.json")
        self.mib_obs_path = os.path.join(self.tmpdir, "mib_obs.json")
        self.paging_obs_path = os.path.join(self.tmpdir, "paging_obs.json")

        _init_db(self.db_path)
        with open(self.state_path, "w", encoding="utf-8") as fh:
            json.dump({}, fh)

        self._orig_attrs = {
            "DB": rf_watchdog.DB,
            "STATE": rf_watchdog.STATE,
            "BASE": rf_watchdog.BASE,
            "OUT": rf_watchdog.OUT,
            "ALERTS_JSONL": rf_watchdog.ALERTS_JSONL,
            "WD_RESET": rf_watchdog.WD_RESET,
            "LTE_STATE": rf_watchdog.LTE_STATE,
            "MIB_OBS": rf_watchdog.MIB_OBS,
            "PAGING_OBS": rf_watchdog.PAGING_OBS,
            "ha_push": rf_watchdog.ha_push,
            "_hb": rf_watchdog._hb,
        }
        self._orig_alert_t = dict(rf_watchdog.ALERT_T)

        rf_watchdog.DB = self.db_path
        rf_watchdog.STATE = self.state_path
        rf_watchdog.BASE = self.base_path
        rf_watchdog.OUT = self.out_path
        rf_watchdog.ALERTS_JSONL = os.path.join(self.tmpdir, "alerts.jsonl")
        rf_watchdog.WD_RESET = self.wd_reset_path
        rf_watchdog.LTE_STATE = self.lte_state_path
        rf_watchdog.MIB_OBS = self.mib_obs_path
        rf_watchdog.PAGING_OBS = self.paging_obs_path
        rf_watchdog.ha_push = lambda *args, **kwargs: None
        rf_watchdog._hb = 0
        rf_watchdog.ALERT_T.clear()

    def tearDown(self):
        for k, v in self._orig_attrs.items():
            setattr(rf_watchdog, k, v)
        rf_watchdog.ALERT_T.clear()
        rf_watchdog.ALERT_T.update(self._orig_alert_t)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_normalize_base_lowercases_and_merges_all_wifi_maps(self):
        raw = {
            "bssids": {
                "AA:BB:CC:DD:EE:01": {"ssid": "LegacySSID", "first": 100.0},
                "aa:bb:cc:dd:ee:01": {"ssid": "FreshSSID", "first": 200.0},
                "11:22:33:44:55:AA": {"ssid": "MixedCaseSSID", "first": 150.0},
            },
            "ssid_bss": {
                "CorpWiFi": {
                    "AA:BB:CC:DD:EE:01": 2412,
                    "aa:bb:cc:dd:ee:01": 2437,
                    "11:22:33:44:55:AA": 5180,
                },
                "LegacyListNet": [
                    ["AA:BB:CC:DD:EE:02", 2412],
                    ["aa:bb:cc:dd:ee:02", 2462],
                ],
            },
            "watch_state": {
                "w:AA:BB:CC:DD:EE:01": {"last": 1000.0},
                "w:aa:bb:cc:dd:ee:01": {"last": 900.0},
                "L:42:5230": {"last": 1200.0},
                "c:42": {"last": 1250.0},
            },
            "cipher_evt": {
                "AA:BB:CC:DD:EE:01|OPEN": 20005,
                "aa:bb:cc:dd:ee:01|OPEN": 20002,
                "11:22:33:44:55:AA|WPA-PSK": 20004,
            },
        }
        norm, dirty = rf_watchdog.normalize_base(raw)
        self.assertTrue(dirty)
        self.assertEqual(
            norm["bssids"],
            {
                "aa:bb:cc:dd:ee:01": {"ssid": "FreshSSID", "first": 100.0},
                "11:22:33:44:55:aa": {"ssid": "MixedCaseSSID", "first": 150.0},
            },
        )
        # SSID keys must retain their original casing.
        self.assertIn("CorpWiFi", norm["ssid_bss"])
        self.assertEqual(
            norm["ssid_bss"]["CorpWiFi"],
            {"aa:bb:cc:dd:ee:01": 2437, "11:22:33:44:55:aa": 5180},
        )
        self.assertEqual(
            norm["ssid_bss"]["LegacyListNet"],
            {"aa:bb:cc:dd:ee:02": 2462},
        )
        self.assertEqual(
            norm["watch_state"],
            {
                "w:aa:bb:cc:dd:ee:01": {"last": 1000.0},
                "L:42:5230": {"last": 1200.0},
                "c:42": {"last": 1250.0},
            },
        )
        self.assertEqual(
            norm["cipher_evt"],
            {
                "aa:bb:cc:dd:ee:01|OPEN": 20005,
                "11:22:33:44:55:aa|WPA-PSK": 20004,
            },
        )

        # Second pass on already-normalized base must report dirty=False.
        _, dirty_again = rf_watchdog.normalize_base(norm)
        self.assertFalse(dirty_again)

    def test_run_cycle_matches_uppercase_watch_and_avoids_false_new_bssid_evil_twin_cipher(self):
        now = time.time()
        day = int(now // 86400)
        bssid_up = "AA:BB:CC:DD:EE:FF"
        bssid_lo = bssid_up.lower()

        conn = sqlite3.connect(self.db_path)
        try:
            # Both legacy uppercase row (older) and new lowercase row (fresh) exist in wifi.
            conn.executemany(
                "INSERT INTO wifi(bssid,ssid,chan,mhz,rssi,cipher,vendor,first,last) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                [
                    (bssid_up, "HomeNet", 6, 2437, -70, "OPEN", "Vendor", now - 7200, now - 3600),
                    (bssid_lo, "HomeNet", 6, 2437, -48, "OPEN", "Vendor", now - 60, now - 5),
                ],
            )
            # Legacy uppercase watch row.
            conn.execute("INSERT INTO watch(key,ts) VALUES(?,?)", ("w:" + bssid_up, now - 7200))
            conn.commit()
        finally:
            conn.close()

        # Legacy watchdog baseline with uppercase entries from >30m ago.
        legacy_base = {
            "bssids": {bssid_up: {"ssid": "HomeNet", "first": now - 7200}},
            "ssid_bss": {"HomeNet": {bssid_up: 2437}},
            "watch_state": {"w:" + bssid_up: {"last": now - 3600}},
            "cipher_evt": {bssid_up + "|OPEN": day},
        }

        next_base, alerts, wrote = rf_watchdog.run_cycle(legacy_base, [], dirty=False)
        self.assertTrue(wrote)
        rules = [a["rule"] for a in alerts]
        self.assertIn("WATCHLIST_SEEN", rules)
        self.assertNotIn("NEW_BSSID", rules)
        self.assertNotIn("EVIL_TWIN", rules)

        # Verify events table has WATCHLIST_SEEN and no NEW_BSSID / EVIL_TWIN / duplicate CIPHER_OPEN.
        conn = sqlite3.connect(self.db_path)
        try:
            evts = conn.execute("SELECT kind, data FROM events").fetchall()
        finally:
            conn.close()
        kinds = [k for k, _ in evts]
        self.assertEqual(kinds, ["WATCHLIST_SEEN"])
        self.assertEqual(evts[0][1], "w:" + bssid_lo)
        self.assertIn(bssid_lo, next_base["bssids"])
        self.assertNotIn(bssid_up, next_base["bssids"])
        self.assertEqual(next_base["watch_state"]["w:" + bssid_lo]["last"], now - 5)


class TestDeckServerCaseInsensitiveReads(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="deck_server_case_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_db(self.db_path)

        self.token = "test-bssid-case-token-0123456789abcdef"
        self._orig_rfdb = deck_server.RFDB
        self._orig_token = deck_server.AUTH_TOKEN
        deck_server.RFDB = self.db_path
        deck_server.AUTH_TOKEN = self.token
        deck_server.invalidate_graph_snapshot_cache()
        deck_server.invalidate_field_cache()
        with deck_server._HIST_ROWS_CACHE_LOCK:
            deck_server._HIST_ROWS_CACHE.clear()
        with deck_server._FIRST_SEEN_LOCK:
            deck_server._FIRST_SEEN_CACHE.clear()
            deck_server._FIRST_SEEN_DB_ID = None

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        deck_server.RFDB = self._orig_rfdb
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.invalidate_graph_snapshot_cache()
        deck_server.invalidate_field_cache()
        with deck_server._HIST_ROWS_CACHE_LOCK:
            deck_server._HIST_ROWS_CACHE.clear()
        with deck_server._FIRST_SEEN_LOCK:
            deck_server._FIRST_SEEN_CACHE.clear()
            deck_server._FIRST_SEEN_DB_ID = None
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get_json(self, path):
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            self.assertEqual(resp.status, 200)
            return json.loads(resp.read().decode("utf-8"))

    def test_do_action_normalizes_and_deletes_legacy_uppercase_watch_and_notes(self):
        bssid_up = "AA:BB:CC:DD:EE:FF"
        bssid_lo = bssid_up.lower()
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("INSERT INTO watch(key,ts) VALUES(?,?)", ("w:" + bssid_up, 100.0))
            conn.execute("INSERT INTO watch(key,ts) VALUES(?,?)", ("L:42:5230", 100.0))
            conn.execute("INSERT INTO notes(key,txt) VALUES(?,?)", ("w:" + bssid_up, "Old Note"))
            conn.execute("INSERT INTO notes(key,txt) VALUES(?,?)", ("L:42:5230", "LTE Note"))
            conn.commit()
        finally:
            conn.close()

        # watch_del with lowercase deletes legacy uppercase row, leaves L: untouched.
        self.assertEqual(
            deck_server.do_action({"action": "watch_del", "key": "w:" + bssid_lo}, auth_token=self.token),
            {"ok": True},
        )
        with sqlite3.connect(self.db_path) as check:
            self.assertEqual(check.execute("SELECT key FROM watch ORDER BY key").fetchall(), [("L:42:5230",)])

        # watch_add with uppercase stores lowercase and replaces any existing uppercase row.
        with sqlite3.connect(self.db_path) as seed:
            seed.execute("INSERT INTO watch(key,ts) VALUES(?,?)", ("w:" + bssid_up, 100.0))
            seed.commit()
        self.assertEqual(
            deck_server.do_action({"action": "watch_add", "key": "w:" + bssid_up}, auth_token=self.token),
            {"ok": True},
        )
        with sqlite3.connect(self.db_path) as check:
            self.assertEqual(
                check.execute("SELECT key FROM watch ORDER BY key").fetchall(),
                [("L:42:5230",), ("w:" + bssid_lo,)],
            )

        # note_set with lowercase replaces legacy uppercase note and preserves note text casing.
        self.assertEqual(
            deck_server.do_action(
                {"action": "note_set", "key": "w:" + bssid_lo, "txt": "Office AP"},
                auth_token=self.token,
            ),
            {"ok": True},
        )
        with sqlite3.connect(self.db_path) as check:
            self.assertEqual(
                check.execute("SELECT key, txt FROM notes ORDER BY key").fetchall(),
                [("L:42:5230", "LTE Note"), ("w:" + bssid_lo, "Office AP")],
            )

        # Empty note_set with lowercase deletes legacy uppercase note.
        with sqlite3.connect(self.db_path) as seed:
            seed.execute("DELETE FROM notes WHERE key=?", ("w:" + bssid_lo,))
            seed.execute("INSERT INTO notes(key,txt) VALUES(?,?)", ("w:" + bssid_up, "Legacy Again"))
            seed.commit()
        self.assertEqual(
            deck_server.do_action(
                {"action": "note_set", "key": "w:" + bssid_lo, "txt": ""},
                auth_token=self.token,
            ),
            {"ok": True},
        )
        with sqlite3.connect(self.db_path) as check:
            self.assertEqual(
                check.execute("SELECT key, txt FROM notes ORDER BY key").fetchall(),
                [("L:42:5230", "LTE Note")],
            )

    def test_contact_api_merges_mixed_case_wifi_hist_notes_watch_and_active_days(self):
        now = time.time()
        bssid_up = "AA:BB:CC:DD:EE:FF"
        bssid_lo = bssid_up.lower()
        today_ts = now - 60
        yesterday_ts = now - 86400 - 60
        two_days_ago_ts = now - 2 * 86400 - 60

        conn = sqlite3.connect(self.db_path)
        try:
            conn.executemany(
                "INSERT INTO wifi(bssid,ssid,chan,mhz,rssi,cipher,vendor,first,last) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                [
                    (bssid_up, "OldSSID", 1, 2412, -75, "WPA2", "Vendor", two_days_ago_ts, yesterday_ts),
                    (bssid_lo, "NewSSID", 6, 2437, -48, "WPA3", "Vendor", today_ts - 300, today_ts),
                ],
            )
            conn.executemany(
                "INSERT INTO rssi_hist(key,ts,v) VALUES(?,?,?)",
                [
                    ("w:" + bssid_up, two_days_ago_ts, -78.0),
                    ("w:" + bssid_up, yesterday_ts, -72.0),
                    ("w:" + bssid_lo, today_ts - 120, -52.0),
                    ("w:" + bssid_up, today_ts - 60, -50.0),
                    ("w:" + bssid_lo, today_ts, -48.0),
                ],
            )
            conn.execute("INSERT INTO notes(key,txt) VALUES(?,?)", ("w:" + bssid_up, "Front Desk"))
            conn.execute("INSERT INTO watch(key,ts) VALUES(?,?)", ("w:" + bssid_up, yesterday_ts))
            conn.commit()
        finally:
            conn.close()

        for query_key in ("w:" + bssid_up, "w:" + bssid_lo):
            deck_server.invalidate_graph_snapshot_cache()
            data = self._get_json(f"/api/contact?key={urllib.parse.quote(query_key)}")
            self.assertEqual(data["key"], "w:" + bssid_lo)
            self.assertEqual(data["note"], "Front Desk")
            self.assertTrue(data["watch"])
            self.assertIsNotNone(data["facts"])
            self.assertEqual(data["facts"]["bssid"], bssid_lo)
            self.assertEqual(data["facts"]["ssid"], "NewSSID")
            self.assertEqual(data["facts"]["first"], two_days_ago_ts)
            self.assertEqual(data["facts"]["last"], today_ts)
            self.assertEqual(len(data["hist"]), 5)
            timestamps = [pt[0] for pt in data["hist"]]
            self.assertEqual(timestamps, sorted(timestamps))
            self.assertEqual([pt[1] for pt in data["hist"]], [-78.0, -72.0, -52.0, -50.0, -48.0])
            self.assertEqual(data["active_days_7d"], 3)

    def test_heat_atlas_insights_field_hists_and_meta_merge_mixed_case_bssids(self):
        now = time.time()
        bssid_up = "AA:BB:CC:DD:EE:11"
        bssid_lo = bssid_up.lower()
        key_up = "w:" + bssid_up
        key_lo = "w:" + bssid_lo
        lte_key = "L:123:5230"

        conn = sqlite3.connect(self.db_path)
        try:
            conn.executemany(
                "INSERT INTO wifi(bssid,ssid,chan,mhz,rssi,cipher,vendor,first,last) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                [
                    (bssid_up, "MergedAP", 6, 2437, -68, "WPA2", "Vendor", now - 30 * 3600, now - 600),
                    (bssid_lo, "MergedAP", 6, 2437, -48, "WPA2", "Vendor", now - 300, now - 10),
                ],
            )
            # Older >24h uppercase point (must prevent false arrival in insights_bundle)
            # plus recent mixed-case points in the last 10 minutes.
            hist_rows = [
                (key_up, now - 26 * 3600, -70.0),
                (key_up, now - 480, -64.0),
                (key_lo, now - 360, -60.0),
                (key_up, now - 240, -56.0),
                (key_lo, now - 120, -52.0),
                (key_up, now - 60, -48.0),
                (lte_key, now - 180, -90.0),
            ]
            conn.executemany("INSERT INTO rssi_hist(key,ts,v) VALUES(?,?,?)", hist_rows)
            conn.execute("INSERT INTO notes(key,txt) VALUES(?,?)", (key_up, "Lab AP"))
            conn.execute("INSERT INTO watch(key,ts) VALUES(?,?)", (key_up, now - 1000))
            conn.execute("INSERT INTO watch(key,ts) VALUES(?,?)", (key_lo, now - 500))
            conn.execute(
                "INSERT INTO events(ts,src,kind,data) VALUES(?,?,?,?)",
                (now - 300, "wifi", "NEW_BSSID", bssid_up),
            )
            conn.execute(
                "INSERT INTO events(ts,src,kind,data) VALUES(?,?,?,?)",
                (now - 100, "wifi", "NEW_BSSID", bssid_lo),
            )
            conn.commit()
        finally:
            conn.close()

        # 1. heat(): single channel 6 with max count 1 per bucket (not 2).
        h = deck_server.heat(hours=1, bucket=300)
        self.assertEqual(h["chans"], [6])
        self.assertEqual(max(h["grid"][6]), 1)

        # 2. atlas(): single lowercased BSSID entry with merged hist_n, label, sight_n, first/last.
        a_rows = deck_server.atlas(n=24)
        self.assertEqual(len(a_rows), 1)
        self.assertEqual(a_rows[0]["bssid"], bssid_lo)
        self.assertEqual(a_rows[0]["label"], "Lab AP")
        self.assertEqual(a_rows[0]["hist_n"], 6)
        self.assertEqual(a_rows[0]["sight_n"], 2)
        self.assertAlmostEqual(a_rows[0]["first"], now - 30 * 3600, places=2)
        self.assertAlmostEqual(a_rows[0]["last"], now - 10, places=2)

        # 3. insights_bundle(): single lowercase w: entry, 5 recent samples, note/label, no false arrival.
        ins = deck_server.insights_bundle()
        self.assertIn(key_lo, ins["contacts"])
        self.assertNotIn(key_up, ins["contacts"])
        c_ins = ins["contacts"][key_lo]
        self.assertEqual(c_ins["n"], 5)
        self.assertEqual(c_ins["note"], "Lab AP")
        self.assertEqual(c_ins["label"], "Lab AP")
        self.assertNotIn(key_lo, ins["arrivals"])

        # 4. field_bundle(): single lowercase w: key and single normalized watch entry.
        fb = deck_server.field_bundle()
        fb_keys = [k["k"] for k in fb["keys"]]
        self.assertEqual(fb_keys, [key_lo])
        self.assertEqual(fb["watch"], [key_lo])

        # 5. hists_api(): merges uppercase + lowercase into single lowercase key (40m full-res & 360m bucketed).
        hists_40 = self._get_json("/api/hists?mins=40")
        self.assertIn(key_lo, hists_40)
        self.assertNotIn(key_up, hists_40)
        self.assertIn(lte_key, hists_40)
        self.assertEqual(len(hists_40[key_lo]), 5)
        ts_40 = [pt[0] for pt in hists_40[key_lo]]
        self.assertEqual(ts_40, sorted(ts_40))

        hists_360 = self._get_json("/api/hists?mins=360")
        self.assertIn(key_lo, hists_360)
        self.assertNotIn(key_up, hists_360)
        ts_360 = [pt[0] for pt in hists_360[key_lo]]
        self.assertEqual(ts_360, sorted(ts_360))
        self.assertEqual(len(ts_360), len(set(ts_360)))

        # 6. meta_api(): deduplicated watch, occ=1 for 2.4G, presence_1h=2 (1 wifi + 1 lte).
        meta = self._get_json("/api/meta")
        self.assertEqual(meta["watch"], [key_lo])
        self.assertEqual(meta["occ"].get("2.4G"), 1)
        self.assertEqual(meta["presence_1h"], 2)


if __name__ == "__main__":
    unittest.main()
