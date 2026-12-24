#!/usr/bin/env python3
"""Unit and integration tests for server-side OLS slope gating, last_rssi, bounded arrivals, and ES5 HUD trend guards."""

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import rf_collector  # noqa: E402


def _init_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE IF NOT EXISTS notes (key TEXT PRIMARY KEY, txt TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS rssi_hist (key TEXT, ts REAL, v REAL)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_rssi_hist_ts ON rssi_hist(ts)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_rssi_hist_key_ts ON rssi_hist(key, ts)")
    conn.commit()
    conn.close()


def _insert_wifi(conn, bssid, ssid, now):
    conn.execute(
        "INSERT OR REPLACE INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last) "
        "VALUES (?, ?, 6, 2437, -70, 'WPA2', 'TestVendor', ?, ?)",
        (bssid, ssid, now - 3600, now),
    )


def _strip_js_strings_and_comments(src):
    pattern = re.compile(
        r"//[^\n]*|/\*[\s\S]*?\*/|'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\""
    )
    return pattern.sub(" ", src)


class _RecordingConn:
    def __init__(self, conn, queries):
        self._conn = conn
        self._queries = queries

    def execute(self, sql, params=()):
        self._queries.append((sql, params))
        return self._conn.execute(sql, params)

    def close(self):
        return self._conn.close()


class TestInsightsSlopeGatingBackend(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_slope_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self._orig_rfdb = deck_server.RFDB
        self._orig_s2_db = deck_server.s2_db
        deck_server.RFDB = self.db_path
        with deck_server._FIRST_SEEN_LOCK:
            deck_server._FIRST_SEEN_CACHE.clear()
            deck_server._FIRST_SEEN_DB_ID = None

    def tearDown(self):
        deck_server.RFDB = self._orig_rfdb
        deck_server.s2_db = self._orig_s2_db
        with deck_server._FIRST_SEEN_LOCK:
            deck_server._FIRST_SEEN_CACHE.clear()
            deck_server._FIRST_SEEN_DB_ID = None
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_burst_outliers_do_not_starve_genuine_approaching_and_last_rssi_exposed(self):
        _init_db(self.db_path)
        now = time.time()
        conn = sqlite3.connect(self.db_path)

        # Four 10-second burst contacts: 5 samples over 10s, +2 dB total => raw +720 dB/h
        for b_idx in range(4):
            bssid = f"aa:00:00:00:00:0{b_idx}"
            key = "w:" + bssid
            _insert_wifi(conn, bssid, f"Burst-{b_idx}", now)
            for s_idx in range(5):
                ts = now - 10.0 + s_idx * 2.5
                v = -82.0 + s_idx * 0.5
                conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", (key, ts, v))

        # Two genuine 55-minute approaching contacts (+6.0 dB/h), ending at -80 dBm,
        # with an earlier 24h peak of -45.0 dBm 4 hours ago
        for r_idx in range(2):
            bssid = f"bb:00:00:00:00:0{r_idx}"
            key = "w:" + bssid
            _insert_wifi(conn, bssid, f"RealApproach-{r_idx}", now)
            # 24h peak 4 hours ago
            conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", (key, now - 4 * 3600, -45.0))
            # 12 samples over 55 minutes (every 300s): slope = +6.0 dB/h, ending at -80.0 dBm
            for s_idx in range(12):
                dt_from_end = (11 - s_idx) * 300.0  # 3300s .. 0s
                ts = now - dt_from_end
                v = -80.0 - 6.0 * (dt_from_end / 3600.0)
                conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", (key, ts, v))

        conn.commit()
        conn.close()

        bundle = deck_server.insights_bundle()
        contacts = bundle["contacts"]

        # Both genuine approaching contacts at the top, zero burst contacts
        self.assertEqual(set(bundle["approaching"]), {"w:bb:00:00:00:00:00", "w:bb:00:00:00:00:01"})
        self.assertEqual(len(bundle["approaching"]), 2)

        for b_idx in range(4):
            bc = contacts[f"w:aa:00:00:00:00:0{b_idx}"]
            self.assertEqual(bc["slope"], 0.0)

        c0 = contacts["w:bb:00:00:00:00:00"]
        self.assertEqual(c0["label"], "RealApproach-0")
        self.assertAlmostEqual(c0["slope"], 6.0, places=1)
        self.assertEqual(c0["last_rssi"], -80.0)
        self.assertEqual(c0["close"], -45.0)
        self.assertGreater(c0["close_ago"], 3 * 3600)

    def test_span_and_slope_ceiling_boundaries(self):
        _init_db(self.db_path)
        now = time.time()
        conn = sqlite3.connect(self.db_path)

        # 1) 5 samples over 299s (< 300s min span) -> suppressed to 0.0
        for i in range(5):
            ts = now - 299.0 + i * (299.0 / 4.0)
            v = -80.0 + 10.0 * ((ts - (now - 299.0)) / 3600.0)
            conn.execute("INSERT INTO rssi_hist VALUES (?, ?, ?)", ("w:span299", ts, v))

        # 2) 5 samples over 300s (== 300s min span) with +12 dB/h -> kept
        for i in range(5):
            ts = now - 300.0 + i * 75.0
            v = -80.0 + 12.0 * ((ts - (now - 300.0)) / 3600.0)
            conn.execute("INSERT INTO rssi_hist VALUES (?, ?, ?)", ("w:span300", ts, v))

        # 3) 5 samples over 600s with +20.0 dB/h -> kept
        for i in range(5):
            ts = now - 600.0 + i * 150.0
            v = -80.0 + 20.0 * ((ts - (now - 600.0)) / 3600.0)
            conn.execute("INSERT INTO rssi_hist VALUES (?, ?, ?)", ("w:slope20", ts, v))

        # 4) 5 samples over 600s with +20.5 dB/h -> suppressed to 0.0
        for i in range(5):
            ts = now - 600.0 + i * 150.0
            v = -80.0 + 20.5 * ((ts - (now - 600.0)) / 3600.0)
            conn.execute("INSERT INTO rssi_hist VALUES (?, ?, ?)", ("w:slope205", ts, v))

        # 5) 5 samples over 600s with -20.5 dB/h -> suppressed to 0.0
        for i in range(5):
            ts = now - 600.0 + i * 150.0
            v = -60.0 - 20.5 * ((ts - (now - 600.0)) / 3600.0)
            conn.execute("INSERT INTO rssi_hist VALUES (?, ?, ?)", ("w:neg205", ts, v))

        # 6) 5 samples over 600s with -8.0 dB/h -> kept in receding
        for i in range(5):
            ts = now - 600.0 + i * 150.0
            v = -60.0 - 8.0 * ((ts - (now - 600.0)) / 3600.0)
            conn.execute("INSERT INTO rssi_hist VALUES (?, ?, ?)", ("w:neg8", ts, v))

        conn.commit()
        conn.close()

        bundle = deck_server.insights_bundle()
        cs = bundle["contacts"]
        self.assertEqual(cs["w:span299"]["slope"], 0.0)
        self.assertAlmostEqual(cs["w:span300"]["slope"], 12.0, places=1)
        self.assertAlmostEqual(cs["w:slope20"]["slope"], 20.0, places=1)
        self.assertEqual(cs["w:slope205"]["slope"], 0.0)
        self.assertEqual(cs["w:neg205"]["slope"], 0.0)
        self.assertAlmostEqual(cs["w:neg8"]["slope"], -8.0, places=1)

        self.assertIn("w:span300", bundle["approaching"])
        self.assertIn("w:slope20", bundle["approaching"])
        self.assertNotIn("w:span299", bundle["approaching"])
        self.assertNotIn("w:slope205", bundle["approaching"])
        self.assertIn("w:neg8", bundle["receding"])
        self.assertNotIn("w:neg205", bundle["receding"])

    def test_bounded_arrival_check_avoids_full_table_group_by_scan(self):
        _init_db(self.db_path)
        now = time.time()
        conn = sqlite3.connect(self.db_path)

        # Steady contact first seen 2 hours ago (not a 900s candidate)
        for i in range(6):
            conn.execute("INSERT INTO rssi_hist VALUES (?, ?, ?)", ("w:steady", now - 7200 + i * 600, -70.0))

        # Returning contact: seen 3 days ago, silent >24h, reappeared 3 minutes ago
        conn.execute("INSERT INTO rssi_hist VALUES (?, ?, ?)", ("w:returning", now - 3 * 86400, -68.0))
        for i in range(5):
            conn.execute("INSERT INTO rssi_hist VALUES (?, ?, ?)", ("w:returning", now - 180 + i * 30, -65.0))

        # Genuine new arrival: first seen 3 minutes ago, no older rows
        for i in range(5):
            conn.execute("INSERT INTO rssi_hist VALUES (?, ?, ?)", ("w:new_arrival", now - 180 + i * 30, -62.0))

        conn.commit()
        conn.close()

        queries_poll1 = []
        orig_s2_db = self._orig_s2_db
        deck_server.s2_db = lambda: _RecordingConn(orig_s2_db(), queries_poll1)

        bundle1 = deck_server.insights_bundle()
        self.assertEqual(bundle1["arrivals"], ["w:new_arrival"])
        for sql, _ in queries_poll1:
            self.assertNotIn("GROUP BY", sql.upper())
            self.assertNotIn("MIN(TS)", sql.upper())

        point_checks_1 = [p[0] for sql, p in queries_poll1 if "SELECT 1 FROM rssi_hist" in sql]
        self.assertEqual(set(point_checks_1), {"w:returning", "w:new_arrival"})
        self.assertNotIn("w:steady", point_checks_1)

        # Second poll: first-seen cache handles both candidates with zero extra queries
        queries_poll2 = []
        deck_server.s2_db = lambda: _RecordingConn(orig_s2_db(), queries_poll2)
        bundle2 = deck_server.insights_bundle()
        self.assertEqual(bundle2["arrivals"], ["w:new_arrival"])
        point_checks_2 = [p[0] for sql, p in queries_poll2 if "SELECT 1 FROM rssi_hist" in sql]
        self.assertEqual(point_checks_2, [])

    def test_rf_collector_creates_composite_key_ts_index(self):
        orig_db = rf_collector.DB
        try:
            rf_collector.DB = os.path.join(self.tmpdir, "collector.db")
            conn = rf_collector.db_init()
            indexes = {
                row[1] for row in conn.execute("PRAGMA index_list(rssi_hist)").fetchall()
            }
            self.assertIn("idx_rssi_hist_key_ts", indexes)
            plan = " ".join(
                str(r)
                for r in conn.execute(
                    "EXPLAIN QUERY PLAN SELECT 1 FROM rssi_hist WHERE key=? AND ts<? LIMIT 1",
                    ("w:test", time.time()),
                ).fetchall()
            )
            self.assertIn("idx_rssi_hist_key_ts", plan)
            conn.close()
        finally:
            rf_collector.DB = orig_db

    def test_mixed_case_wifi_rssi_hist_merges_and_resolves_ssid_notes_and_arrivals(self):
        _init_db(self.db_path)
        now = time.time()
        conn = sqlite3.connect(self.db_path)

        # Uppercase wifi rows for SplitCaseAP, ReturningAP, and LabMeshAP.
        _insert_wifi(conn, "AA:BB:CC:DD:EE:01", "SplitCaseAP", now)
        _insert_wifi(conn, "AA:BB:CC:DD:EE:02", "ReturningAP", now)
        _insert_wifi(conn, "AA:BB:CC:DD:EE:03", "LabMeshAP", now)

        # Uppercase note key for SplitCaseAP.
        conn.execute("INSERT INTO notes (key, txt) VALUES (?, ?)", ("w:AA:BB:CC:DD:EE:01", "Roof Relay"))

        # SplitCaseAP: 3 uppercase + 3 lowercase samples (each < INSIGHTS_MIN_SAMPLES=5, combined = 6).
        for i in range(3):
            conn.execute(
                "INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)",
                ("w:AA:BB:CC:DD:EE:01", now - 600 + i * 60, -70.0 + i),
            )
            conn.execute(
                "INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)",
                ("w:aa:bb:cc:dd:ee:01", now - 400 + i * 60, -67.0 + i),
            )

        # LabMeshAP: 5 lowercase samples, uppercase wifi row, no note -> resolves SSID instead of raw key prefix.
        for i in range(5):
            conn.execute(
                "INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)",
                ("w:aa:bb:cc:dd:ee:03", now - 500 + i * 60, -65.0),
            )

        # ReturningAP: seen 3 days ago under uppercase key, reappeared 2 minutes ago under lowercase key.
        conn.execute(
            "INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)",
            ("w:AA:BB:CC:DD:EE:02", now - 3 * 86400, -72.0),
        )
        for i in range(5):
            conn.execute(
                "INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)",
                ("w:aa:bb:cc:dd:ee:02", now - 120 + i * 20, -64.0),
            )

        # Non-Wi-Fi LTE key must remain case-preserved.
        for i in range(5):
            conn.execute(
                "INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)",
                ("L:42:5110", now - 500 + i * 60, -90.0),
            )

        conn.commit()
        conn.close()

        bundle = deck_server.insights_bundle()
        contacts = bundle["contacts"]

        # SplitCaseAP merged into canonical lowercase key and retained.
        self.assertIn("w:aa:bb:cc:dd:ee:01", contacts)
        self.assertNotIn("w:AA:BB:CC:DD:EE:01", contacts)
        split_c = contacts["w:aa:bb:cc:dd:ee:01"]
        self.assertEqual(split_c["n"], 6)
        self.assertEqual(split_c["note"], "Roof Relay")
        self.assertTrue(split_c["labeled"])
        self.assertEqual(split_c["label"], "Roof Relay")

        # LabMeshAP resolves SSID from uppercase wifi.bssid.
        self.assertIn("w:aa:bb:cc:dd:ee:03", contacts)
        self.assertEqual(contacts["w:aa:bb:cc:dd:ee:03"]["label"], "LabMeshAP")

        # ReturningAP is NOT flagged as a new arrival because uppercase historical row matched.
        self.assertIn("w:aa:bb:cc:dd:ee:02", contacts)
        self.assertNotIn("w:aa:bb:cc:dd:ee:02", bundle["arrivals"])

        # Non-Wi-Fi key preserved untouched.
        self.assertIn("L:42:5110", contacts)
        self.assertNotIn("l:42:5110", contacts)

    def test_field_bundle_and_contact_api_normalize_mixed_case_wifi_keys(self):
        import threading
        import urllib.parse
        import urllib.request
        from http.server import ThreadingHTTPServer

        _init_db(self.db_path)
        now = time.time()
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL)")
        conn.execute("CREATE TABLE IF NOT EXISTS cells (ts REAL, sim TEXT, data TEXT)")
        conn.execute("CREATE TABLE IF NOT EXISTS events (ts REAL, src TEXT, kind TEXT, data TEXT)")
        _insert_wifi(conn, "AA:BB:CC:DD:EE:44", "FieldAP", now)
        conn.execute("INSERT INTO notes (key, txt) VALUES (?, ?)", ("w:AA:BB:CC:DD:EE:44", "Field Note"))
        conn.execute("INSERT INTO watch (key, ts) VALUES (?, ?)", ("w:AA:BB:CC:DD:EE:44", now - 30))
        # 4 samples across 4 distinct minutes with mixed case keys.
        conn.executemany(
            "INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)",
            [
                ("w:AA:BB:CC:DD:EE:44", now - 240, -72.0),
                ("w:aa:bb:cc:dd:ee:44", now - 180, -68.0),
                ("W:AA:BB:CC:DD:EE:44", now - 120, -64.0),
                ("w:aa:bb:cc:dd:ee:44", now - 60, -60.0),
            ],
        )
        conn.commit()
        conn.close()

        fb = deck_server.field_bundle()
        keys_by_k = {row["k"]: row for row in fb["keys"]}
        self.assertIn("w:aa:bb:cc:dd:ee:44", keys_by_k)
        self.assertEqual(keys_by_k["w:aa:bb:cc:dd:ee:44"]["label"], "FieldAP")
        self.assertIn("w:aa:bb:cc:dd:ee:44", fb["watch"])

        orig_tok = deck_server.AUTH_TOKEN
        tok = "test-contact-case-token-0123456789"
        deck_server.AUTH_TOKEN = tok
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            qkey = urllib.parse.quote("w:AA:BB:CC:DD:EE:44")
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/contact?key={qkey}",
                headers={"Authorization": f"Bearer {tok}"},
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                data = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(data["key"], "w:aa:bb:cc:dd:ee:44")
            self.assertEqual(data["facts"]["bssid"], "aa:bb:cc:dd:ee:44")
            self.assertEqual(data["facts"]["ssid"], "FieldAP")
            self.assertEqual(len(data["hist"]), 4)
            self.assertEqual(data["note"], "Field Note")
            self.assertTrue(data["watch"])
        finally:
            httpd.shutdown()
            httpd.server_close()
            deck_server.AUTH_TOKEN = orig_tok


class TestInsightsSlopeGatingFrontend(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()
        esc_m = re.search(r"function esc\(s\)\{[^\n]+\}", cls.html)
        tb_m = re.search(
            r"var TREND_SLOPE_MIN=[\s\S]*?function trMark\(k\)\{[^\n]*\n[^\n]*\n[^\n]*\}",
            cls.html,
        )
        if not (esc_m and tb_m):
            raise AssertionError("Failed to extract esc/trendBadge/narr/trMark from deck/index.html")
        cls.js_code = esc_m.group(0) + "\n" + tb_m.group(0)

    def _run_node(self, script):
        proc = subprocess.run(
            ["node", "-e", script],
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(proc.stdout)

    def test_narr_handles_stale_burst_prefix_and_formats_last_rssi_with_peak_fallback(self):
        script = (
            "var _narrEl = { innerHTML: '' };\n"
            "function $(id) { return id === 'narr' ? _narrEl : { innerHTML: '' }; }\n"
            "function fetchINS() {}\n"
            + self.js_code
            + """
var INS = {
  arrivals: [],
  approaching: ['b0','b1','b2','b3','r0','r1'],
  receding: ['rb0','rb1','rb2','rr0','rr1'],
  contacts: {
    b0: { label: 'Burst-0', slope: 720, close: -70, last_rssi: -70, last_ago: 2 },
    b1: { label: 'Burst-1', slope: 720, close: -70, last_rssi: -70, last_ago: 2 },
    b2: { label: 'Burst-2', slope: 720, close: -70, last_rssi: -70, last_ago: 2 },
    b3: { label: 'Burst-3', slope: 720, close: -70, last_rssi: -70, last_ago: 2 },
    r0: { label: 'RealApproach-0', slope: 6, close: -45.0, last_rssi: -80, last_ago: 5 },
    r1: { label: 'RealApproach-1', slope: 6, close: -48.0, last_rssi: -78, last_ago: 5 },
    rb0: { label: 'RecBurst-0', slope: -500, close: -60, last_rssi: -80, last_ago: 5 },
    rb1: { label: 'RecBurst-1', slope: -400, close: -60, last_rssi: -80, last_ago: 5 },
    rb2: { label: 'RecBurst-2', slope: -300, close: -60, last_rssi: -80, last_ago: 5 },
    rr0: { label: 'RealRecede-0', slope: -5.5, close: -50, last_rssi: -85, last_ago: 5 },
    rr1: { label: 'RealRecede-1', slope: -4.2, close: -52, last_rssi: -88, last_ago: 5 }
  }
};
narr();
var htmlWithLastRssi = _narrEl.innerHTML;

// Legacy cached payload without last_rssi
delete INS.contacts.r0.last_rssi;
delete INS.contacts.r1.last_rssi;
narr();
var htmlLegacyCache = _narrEl.innerHTML;

// Sparse/corrupt cache without arrays
INS = { contacts: {} };
narr();
var htmlSparseCache = _narrEl.innerHTML;

console.log(JSON.stringify({
  htmlWithLastRssi: htmlWithLastRssi,
  htmlLegacyCache: htmlLegacyCache,
  htmlSparseCache: htmlSparseCache
}));
"""
        )
        res = self._run_node(script)
        h1 = res["htmlWithLastRssi"]
        self.assertIn("RealApproach-0", h1)
        self.assertIn("RealApproach-1", h1)
        self.assertIn("now -80 dBm", h1)
        self.assertNotIn("now -45", h1)
        self.assertNotIn("Burst-0", h1)
        self.assertIn("RealRecede-0", h1)
        self.assertIn("RealRecede-1", h1)
        self.assertNotIn("RecBurst-0", h1)

        h2 = res["htmlLegacyCache"]
        self.assertIn("peak -45 dBm", h2)
        self.assertNotIn("now -45 dBm", h2)

        self.assertIn("AIRSPACE FLAT", res["htmlSparseCache"])

    def test_trend_badge_and_tr_mark_hide_extreme_slopes(self):
        script = (
            "function $(id) { return { innerHTML: '' }; }\n"
            "function fetchINS() {}\n"
            + self.js_code
            + """
var INS = {
  contacts: {
    burstUp: { slope: 720 },
    burstDn: { slope: -720 },
    overUp: { slope: 20.1 },
    overDn: { slope: -20.1 },
    edgeUp: { slope: 20 },
    edgeDn: { slope: -20 },
    validUp: { slope: 6 },
    validDn: { slope: -4.5 },
    steady: { slope: 0.3 },
    nanVal: { slope: NaN }
  }
};
console.log(JSON.stringify({
  burstUp: trMark('burstUp'),
  burstDn: trMark('burstDn'),
  overUp: trMark('overUp'),
  overDn: trMark('overDn'),
  edgeUp: trMark('edgeUp'),
  edgeDn: trMark('edgeDn'),
  validUp: trMark('validUp'),
  validDn: trMark('validDn'),
  steady: trMark('steady'),
  nanVal: trMark('nanVal'),
  tbBurst: trendBadge(720),
  tbValid: trendBadge(6)
}));
"""
        )
        res = self._run_node(script)
        self.assertEqual(res["burstUp"], "")
        self.assertEqual(res["burstDn"], "")
        self.assertEqual(res["overUp"], "")
        self.assertEqual(res["overDn"], "")
        self.assertEqual(res["steady"], "")
        self.assertEqual(res["nanVal"], "")
        self.assertIn("&#9650;20", res["edgeUp"])
        self.assertIn("&#9660;-20", res["edgeDn"])
        self.assertIn("&#9650;6", res["validUp"])
        self.assertIn("&#9660;-4.5", res["validDn"])
        self.assertIsNone(res["tbBurst"])
        self.assertEqual(res["tbValid"]["txt"], "\u25b26")

    def test_strict_es5_syntax_in_modified_index_html_scripts(self):
        scripts = re.findall(r"<script[^>]*>([\s\S]*?)</script>", self.html)
        self.assertTrue(scripts)
        full_js = "\n".join(scripts)
        # Syntax-check full script via Node
        proc = subprocess.run(
            ["node", "--check", "-"],
            input=full_js,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, f"JS syntax error: {proc.stderr}")

        cleaned = _strip_js_strings_and_comments(self.js_code)
        forbidden = [
            (r"\blet\b", "ES6 let"),
            (r"\bconst\b", "ES6 const"),
            (r"=>", "ES6 arrow function"),
            (r"`", "ES6 template literal"),
            (r"\bclass\b", "ES6 class"),
            (r"\basync\b", "ES8 async"),
            (r"\bawait\b", "ES8 await"),
            (r"\?\?", "ES2020 nullish coalescing"),
            (r"\?\.", "ES2020 optional chaining"),
        ]
        for pat, label in forbidden:
            self.assertIsNone(re.search(pat, cleaned), f"Found forbidden {label} in modified ES5 code")


if __name__ == "__main__":
    unittest.main()
