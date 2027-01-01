#!/usr/bin/env python3
"""Regression tests for read-time and write-boundary Wi-Fi BSSID case normalization in deck_server.py."""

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


class TestWifiBssidCaseNormalizationServer(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_bssid_case_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        orig_collector_db = rf_collector.DB
        rf_collector.DB = self.db_path
        try:
            conn = rf_collector.db_init()
            conn.close()
        finally:
            rf_collector.DB = orig_collector_db

        self.token = "test-bssid-case-token-0123456789abcdef"
        self._orig_rfdb = deck_server.RFDB
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_s2_db = deck_server.s2_db

        deck_server.RFDB = self.db_path
        deck_server.AUTH_TOKEN = self.token
        deck_server.invalidate_field_cache()
        deck_server.invalidate_graph_snapshot_cache()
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
        deck_server.s2_db = self._orig_s2_db
        deck_server.invalidate_field_cache()
        deck_server.invalidate_graph_snapshot_cache()
        with deck_server._HIST_ROWS_CACHE_LOCK:
            deck_server._HIST_ROWS_CACHE.clear()
        with deck_server._FIRST_SEEN_LOCK:
            deck_server._FIRST_SEEN_CACHE.clear()
            deck_server._FIRST_SEEN_DB_ID = None
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get_json(self, path):
        req = urllib.request.Request(
            self.base_url + path,
            headers={"Authorization": f"Bearer {self.token}"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            self.assertEqual(resp.status, 200)
            return json.loads(resp.read().decode("utf-8"))

    def test_do_action_normalizes_wifi_writes_and_deletes_legacy_uppercase_rows(self):
        upper_key = "w:AA:BB:CC:DD:EE:01"
        lower_key = "w:aa:bb:cc:dd:ee:01"
        non_wifi_key = "b:AA:BB:CC:DD:EE:02"

        # Seed legacy uppercase watch & notes rows plus a non-Wi-Fi key.
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO watch(key, ts) VALUES (?, ?)", (upper_key, 100.0))
        conn.execute("INSERT INTO watch(key, ts) VALUES (?, ?)", (non_wifi_key, 100.0))
        conn.execute("INSERT INTO notes(key, txt) VALUES (?, ?)", (upper_key, "Legacy Note"))
        conn.execute("INSERT INTO notes(key, txt) VALUES (?, ?)", (non_wifi_key, "BLE Note"))
        conn.commit()
        conn.close()

        # watch_del with lowercase key removes pre-existing uppercase watch row, leaving non-Wi-Fi untouched.
        res = deck_server.do_action({"action": "watch_del", "key": lower_key}, auth_token=self.token)
        self.assertEqual(res, {"ok": True})
        with sqlite3.connect(self.db_path) as check:
            self.assertEqual(
                [r[0] for r in check.execute("SELECT key FROM watch ORDER BY key")],
                [non_wifi_key],
            )

        # watch_add with uppercase w: key writes lowercase.
        res = deck_server.do_action({"action": "watch_add", "key": upper_key}, auth_token=self.token)
        self.assertEqual(res, {"ok": True})
        with sqlite3.connect(self.db_path) as check:
            self.assertEqual(
                [r[0] for r in check.execute("SELECT key FROM watch ORDER BY key")],
                [non_wifi_key, lower_key],
            )

        # note_set with uppercase w: key replaces legacy uppercase row with lowercase row.
        res = deck_server.do_action(
            {"action": "note_set", "key": upper_key, "txt": "Updated Note"},
            auth_token=self.token,
        )
        self.assertEqual(res, {"ok": True})
        with sqlite3.connect(self.db_path) as check:
            self.assertEqual(
                check.execute("SELECT key, txt FROM notes ORDER BY key").fetchall(),
                [(non_wifi_key, "BLE Note"), (lower_key, "Updated Note")],
            )

        # Re-insert legacy uppercase note and delete via lowercase empty txt.
        with sqlite3.connect(self.db_path) as seed:
            seed.execute("DELETE FROM notes WHERE key=?", (lower_key,))
            seed.execute("INSERT INTO notes(key, txt) VALUES (?, ?)", (upper_key, "Old Upper"))
            seed.commit()
        res = deck_server.do_action(
            {"action": "note_set", "key": lower_key, "txt": ""},
            auth_token=self.token,
        )
        self.assertEqual(res, {"ok": True})
        with sqlite3.connect(self.db_path) as check:
            self.assertEqual(
                check.execute("SELECT key, txt FROM notes ORDER BY key").fetchall(),
                [(non_wifi_key, "BLE Note")],
            )

    def test_contact_api_merges_mixed_case_wifi_hist_notes_watch_and_active_days(self):
        now = time.time()
        upper_b = "AA:BB:CC:DD:EE:10"
        lower_b = "aa:bb:cc:dd:ee:10"

        conn = sqlite3.connect(self.db_path)
        try:
            conn.executemany(
                "INSERT INTO wifi(bssid,ssid,chan,mhz,rssi,cipher,vendor,first,last) VALUES (?,?,?,?,?,?,?,?,?)",
                [
                    (upper_b, "OLD-AP", 1, 2412, -82, "WPA2", "OldV", now - 200000, now - 86400),
                    (lower_b, "NEW-AP", 36, 5180, -49, "WPA3", "NewV", now - 3600, now - 15),
                ],
            )
            conn.executemany(
                "INSERT INTO rssi_hist(key,ts,v) VALUES (?,?,?)",
                [
                    ("w:" + upper_b, now - 2 * 86400, -78.0),
                    ("w:" + upper_b, now - 300, -68.0),
                    ("w:" + lower_b, now - 120, -54.0),
                    ("w:" + lower_b, now - 30, -49.0),
                ],
            )
            conn.execute("INSERT INTO watch(key, ts) VALUES (?, ?)", ("w:" + upper_b, now - 5000))
            conn.execute("INSERT INTO notes(key, txt) VALUES (?, ?)", ("w:" + upper_b, "Legacy Note"))
            conn.commit()
        finally:
            conn.close()

        for query_key in ("w:" + upper_b, "w:" + lower_b):
            body = self._get_json(f"/api/contact?key={urllib.parse.quote(query_key)}")
            self.assertEqual(body["key"], "w:" + lower_b)
            self.assertEqual(body["facts"]["bssid"], lower_b)
            self.assertEqual(body["facts"]["ssid"], "NEW-AP")
            self.assertEqual(body["facts"]["mhz"], 5180)
            self.assertEqual(body["facts"]["rssi"], -49)
            self.assertAlmostEqual(body["facts"]["first"], now - 200000, places=2)
            self.assertAlmostEqual(body["facts"]["last"], now - 15, places=2)
            self.assertTrue(body["watch"])
            self.assertEqual(body["note"], "Legacy Note")
            self.assertEqual(body["active_days_7d"], 2)
            self.assertEqual(
                body["hist"],
                [
                    [round(now - 2 * 86400), -78.0],
                    [round(now - 300), -68.0],
                    [round(now - 120), -54.0],
                    [round(now - 30), -49.0],
                ],
            )

    def test_field_bundle_meta_insights_and_hists_merge_mixed_case_records(self):
        cur_h = int(time.time() // 3600)
        now = cur_h * 3600 + 1800.0
        upper_b = "AA:BB:CC:DD:EE:20"
        lower_b = "aa:bb:cc:dd:ee:20"
        upper_k = "w:" + upper_b
        lower_k = "w:" + lower_b

        conn = sqlite3.connect(self.db_path)
        try:
            # Same physical AP moved from legacy uppercase 2.4G row to newer lowercase 5G row.
            conn.executemany(
                "INSERT INTO wifi(bssid,ssid,chan,mhz,rssi,cipher,vendor,first,last) VALUES (?,?,?,?,?,?,?,?,?)",
                [
                    (upper_b, "LegacySSID", 1, 2412, -75, "WPA2", "V", now - 90000, now - 4000),
                    (lower_b, "FreshSSID", 36, 5180, -52, "WPA3", "V", now - 1000, now - 10),
                ],
            )
            conn.executemany(
                "INSERT INTO watch(key, ts) VALUES (?, ?)",
                [(upper_k, now - 5000), (lower_k, now - 100)],
            )
            conn.execute("INSERT INTO notes(key, txt) VALUES (?, ?)", (upper_k, "Merged Note"))
            # 1 older uppercase sample (>24h ago, suppresses false arrival) +
            # 3 uppercase samples + 3 lowercase samples in last 20m (= 6 total >= INSIGHTS_MIN_SAMPLES).
            conn.executemany(
                "INSERT INTO rssi_hist(key,ts,v) VALUES (?,?,?)",
                [
                    (upper_k, now - 48 * 3600, -76.0),
                    (upper_k, now - 900, -70.0),
                    (upper_k, now - 720, -68.0),
                    (upper_k, now - 540, -66.0),
                    (lower_k, now - 360, -60.0),
                    (lower_k, now - 180, -56.0),
                    (lower_k, now - 60, -52.0),
                ],
            )
            conn.commit()
        finally:
            conn.close()

        # 1) field_bundle merges keys and deduplicates watch to lowercase.
        with mock.patch("time.time", return_value=now):
            fb = deck_server.field_bundle()
        self.assertEqual(fb["watch"], [lower_k])
        self.assertEqual(len(fb["keys"]), 1)
        self.assertEqual(fb["keys"][0]["k"], lower_k)
        self.assertEqual(fb["keys"][0]["label"], "FreshSSID")
        self.assertEqual(fb["keys"][0]["mhz"], 5180.0)

        # 2) meta_api deduplicates watch, occ (freshest band only), and presence_1h.
        with mock.patch.object(deck_server.time, "time", return_value=now):
            deck_server.invalidate_graph_snapshot_cache(("meta",))
            meta = self._get_json("/api/meta")
        self.assertEqual(meta["watch"], [lower_k])
        self.assertEqual(meta["occ"], {"5G": 1})
        self.assertEqual(meta["presence_1h"], 1)

        # 3) insights_bundle folds 3 uppercase + 3 lowercase samples into one lowercase entry
        #    and recognizes the older >24h uppercase sample so it is not flagged as a new arrival.
        with mock.patch.object(deck_server.time, "time", return_value=now):
            ins = deck_server.insights_bundle()
        self.assertEqual(list(ins["contacts"].keys()), [lower_k])
        self.assertEqual(ins["contacts"][lower_k]["n"], 6)
        self.assertEqual(ins["contacts"][lower_k]["last_rssi"], -52.0)
        self.assertEqual(ins["contacts"][lower_k]["note"], "Merged Note")
        self.assertEqual(ins["arrivals"], [])

        # 4) hists_api (full-res mins=40 and bucketed mins=1440) merges into one sorted lowercase key in 1 query.
        traced = []

        def tracked_s2_db():
            c = self._orig_s2_db()
            c.set_trace_callback(traced.append)
            return c

        deck_server.s2_db = tracked_s2_db
        with mock.patch.object(deck_server.time, "time", return_value=now):
            for path, expected_len in (("/api/hists?mins=40", 6), ("/api/hists?mins=1440", None)):
                deck_server.invalidate_graph_snapshot_cache(("hists",))
                traced.clear()
                hists = self._get_json(path)
                self.assertEqual(len(traced), 1, f"Expected 1 query for {path}, got {traced}")
                self.assertEqual(list(hists.keys()), [lower_k])
                pts = hists[lower_k]
                tss = [p[0] for p in pts]
                self.assertEqual(tss, sorted(tss))
                self.assertEqual(len(tss), len(set(tss)))
                if expected_len is not None:
                    self.assertEqual(len(pts), expected_len)


if __name__ == "__main__":
    unittest.main()
