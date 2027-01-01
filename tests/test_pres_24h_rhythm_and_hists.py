#!/usr/bin/env python3
"""Regression tests for 24h hourly buckets in insights_bundle and on-demand 24h /api/hists fetching."""

import http.server
import json
import os
import re
import shutil
import socketserver
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from playwright.sync_api import sync_playwright

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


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


class _RecordingConn:
    def __init__(self, conn, queries):
        self._conn = conn
        self._queries = queries

    def execute(self, sql, params=()):
        self._queries.append((sql, params))
        return self._conn.execute(sql, params)

    def close(self):
        return self._conn.close()


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=DECK_DIR, **kwargs)

    def log_message(self, format, *args):
        pass


class _ReusableTCPServer(socketserver.TCPServer):
    allow_reuse_address = True


class TestInsightsHoursBackend(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_hours_")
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

    def test_insights_bundle_emits_24h_hours_aligned_and_single_scan(self):
        _init_db(self.db_path)
        # Anchor mid-hour so boundary-hour behavior is deterministic
        now = time.time()
        cur_h = int(now // 3600)
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last) "
            "VALUES ('aa:bb:cc:dd:ee:01', 'OFFICE_AP', 6, 2437, -58, 'WPA2', 'Test', ?, ?)",
            (now - 86400, now - 10),
        )
        # Place samples across distinct hour offsets:
        # 23h ago (idx 0): 2 samples
        # 12h ago (idx 11): 3 samples
        # 2h ago (idx 21): 4 samples
        # current hour (idx 23): 5 samples
        key = "w:aa:bb:cc:dd:ee:01"
        offsets = [(23, 2), (12, 3), (2, 4), (0, 5)]
        for off, count in offsets:
            base_ts = (cur_h - off) * 3600 + 60.0
            if base_ts < now - 86400:
                base_ts = now - 86300.0
            if base_ts > now - 10:
                base_ts = now - 10.0 - count
            for i in range(count):
                conn.execute(
                    "INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)",
                    (key, base_ts + i, -62.0 - i),
                )

        # Also add a second contact with a sample in cur_h - 24 (excluded)
        # and a sample right on the (cur_h - 23) * 3600 boundary (included in hours[0])
        key2 = "w:aa:bb:cc:dd:ee:02"
        conn.execute(
            "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last) "
            "VALUES ('aa:bb:cc:dd:ee:02', 'BOUNDARY_AP', 36, 5180, -68, 'WPA2', 'Test', ?, ?)",
            (now - 86400, now - 30),
        )
        t24_boundary = (cur_h - 23) * 3600
        conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", (key2, t24_boundary - 1.0, -76.0))
        conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", (key2, float(t24_boundary), -75.0))
        for i in range(5):
            conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", (key2, now - 300 + i * 30, -68.0))

        conn.commit()
        conn.close()

        queries = []
        orig_s2_db = self._orig_s2_db
        deck_server.s2_db = lambda: _RecordingConn(orig_s2_db(), queries)

        bundle = deck_server.insights_bundle()
        contacts = bundle["contacts"]
        self.assertIn(key, contacts)
        self.assertIn(key2, contacts)

        # Single bounded 24h SQLite aggregation query on rssi_hist (no raw row-dump scan)
        agg_queries = [
            sql for sql, _ in queries
            if "FROM rssi_hist r" in sql and "WHERE r.ts >=" in sql and "GROUP BY" in sql.upper()
        ]
        self.assertEqual(len(agg_queries), 1, f"Expected 1 bounded rssi_hist aggregation query, got: {queries}")
        raw_scans = [sql for sql, _ in queries if "SELECT key,ts,v FROM rssi_hist" in sql]
        self.assertEqual(raw_scans, [], f"Unexpected raw Python row scan: {raw_scans}")

        c1 = contacts[key]
        hours1 = c1["hours"]
        self.assertIsInstance(hours1, list)
        self.assertEqual(len(hours1), 24)
        self.assertTrue(all(isinstance(x, int) and x >= 0 for x in hours1))
        self.assertEqual(sum(hours1), c1["n"])
        self.assertEqual(hours1[0], 2)
        self.assertEqual(hours1[11], 3)
        self.assertEqual(hours1[21], 4)
        self.assertEqual(hours1[23], 5)
        self.assertEqual(hours1[1], 0)

        c2 = contacts[key2]
        hours2 = c2["hours"]
        self.assertEqual(len(hours2), 24)
        self.assertTrue(all(isinstance(x, int) and x >= 0 for x in hours2))
        self.assertEqual(sum(hours2), c2["n"])
        self.assertEqual(c2["n"], 6)
        self.assertEqual(hours2[0], 1)

    def test_insights_bundle_mid_hour_excludes_25th_clock_hour_and_caps_dwell_h(self):
        _init_db(self.db_path)
        # Fixed mid-hour timestamp (HH:30:00) so rolling 86400s would span 25 clock hours
        cur_h = 472000
        fixed_now = cur_h * 3600 + 1800.0
        key = "w:aa:bb:cc:dd:ee:25"
        key_skew = "w:aa:bb:cc:dd:ee:26"

        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last) "
            "VALUES ('aa:bb:cc:dd:ee:25', 'CONTINUOUS_AP', 6, 2437, -55, 'WPA2', 'Test', ?, ?)",
            (fixed_now - 86400, fixed_now - 10),
        )
        conn.execute(
            "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last) "
            "VALUES ('aa:bb:cc:dd:ee:26', 'SKEW_AP', 11, 2462, -60, 'WPA2', 'Test', ?, ?)",
            (fixed_now - 86400, fixed_now - 10),
        )

        # Insert 3 samples in cur_h - 24 (still >= fixed_now - 86400, but outside the 24 clock hours)
        for i in range(3):
            ts_24 = (cur_h - 24) * 3600 + 2000.0 + i * 10.0
            conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", (key, ts_24, -70.0))

        # Insert 2 samples in cur_h - 23 (hours[0]) and 1 sample in each of cur_h - 22 .. cur_h
        for i in range(2):
            ts_23 = (cur_h - 23) * 3600 + 60.0 + i * 10.0
            conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", (key, ts_23, -65.0))
        for off in range(22, -1, -1):
            ts = (cur_h - off) * 3600 + 60.0
            conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", (key, ts, -60.0))

        # Future clock-skew contact: 1 sample in each of the 24 clock hours + 1 future sample in cur_h + 2
        for off in range(23, -1, -1):
            ts = (cur_h - off) * 3600 + 120.0
            conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", (key_skew, ts, -62.0))
        conn.execute(
            "INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)",
            (key_skew, (cur_h + 2) * 3600 + 120.0, -59.0),
        )

        conn.commit()
        conn.close()

        with mock.patch.object(deck_server.time, "time", return_value=fixed_now):
            bundle = deck_server.insights_bundle()

        c = bundle["contacts"][key]
        self.assertEqual(len(c["hours"]), 24)
        self.assertEqual(c["hours"][0], 2)
        self.assertTrue(all(h == 1 for h in c["hours"][1:]))
        self.assertEqual(sum(c["hours"]), c["n"])
        self.assertEqual(c["n"], 25)
        self.assertEqual(c["dwell_h"], 24)

        cs = bundle["contacts"][key_skew]
        self.assertEqual(len(cs["hours"]), 24)
        self.assertEqual(cs["hours"][23], 2)
        self.assertEqual(sum(cs["hours"]), cs["n"])
        self.assertEqual(cs["n"], 25)
        self.assertEqual(cs["dwell_h"], 24)


class TestPres24hRhythmAndOnDemandHistsFrontend(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = _ReusableTCPServer(("127.0.0.1", 0), _QuietHandler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )

    @classmethod
    def tearDownClass(cls):
        try:
            cls.browser.close()
        finally:
            cls.pw.stop()
            cls.httpd.shutdown()
            cls.httpd.server_close()

    def test_strict_es5_syntax_in_deck_index_html(self):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html = fh.read()
        scripts = re.findall(r"<script[^>]*>([\s\S]*?)</script>", html)
        self.assertTrue(scripts)
        full_js = "\n".join(scripts)
        proc = subprocess.run(
            ["node", "--check", "-"],
            input=full_js,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, f"JS syntax error: {proc.stderr}")

        m_fm = re.search(r"function fm\(\)\{[\s\S]*?\nsetTimeout\(function\(\)\{if\(!document\.hidden", html)
        m_fx = re.search(r"function fetchFxData\(\)\{[\s\S]*?\n\}", html)
        m_fx2 = re.search(r"function drawFx2\(\)\{[\s\S]*?\nvar _WF_META=", html)
        m_pres = re.search(r"function loadPres\(\)\{[\s\S]*?\n// ================= W4", html)
        m_ref = re.search(r"function refreshStaleEndpoints\(v\)\{[\s\S]*?\n\}", html)
        self.assertIsNotNone(m_fm)
        self.assertIsNotNone(m_fx)
        self.assertIsNotNone(m_fx2)
        self.assertIsNotNone(m_pres)
        self.assertIsNotNone(m_ref)

        combined = "\n".join([m_fm.group(0), m_fx.group(0), m_fx2.group(0), m_pres.group(0), m_ref.group(0)])
        stripped = re.sub(
            r"//[^\n]*|/\*[\s\S]*?\*/|'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"",
            " ",
            combined,
        )
        for pat, label in [
            (r"\blet\b", "let"),
            (r"\bconst\b", "const"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\bclass\b", "class"),
            (r"\basync\b", "async"),
            (r"\bawait\b", "await"),
            (r"\?\?", "nullish coalescing"),
            (r"\?\.", "optional chaining"),
        ]:
            self.assertIsNone(re.search(pat, stripped), f"Found non-ES5 {label} in modified JS")

    def test_pres_renders_24h_from_insights_and_fx_graph_fetch_1440_while_hud_stays_40m(self):
        now = time.time()
        hists_urls = []
        fx_heat_urls = []

        # 24h hours array with detections across many hours (well beyond 40m)
        hours_ap1 = [0] * 24
        hours_ap1[0] = 4   # -23h
        hours_ap1[5] = 7   # -18h
        hours_ap1[12] = 12 # -11h
        hours_ap1[18] = 6  # -5h
        hours_ap1[22] = 3  # -1h
        hours_ap1[23] = 8  # current hour

        hours_ap2 = [0] * 24
        hours_ap2[2] = 2   # -21h
        hours_ap2[14] = 9  # -9h
        hours_ap2[23] = 5  # current hour

        # 40-minute hists (only recent samples)
        hists_40 = {
            "w:aa:bb:cc:dd:ee:01": [[round(now - 600), -56], [round(now - 300), -54], [round(now - 30), -52]],
            "w:aa:bb:cc:dd:ee:02": [[round(now - 900), -68], [round(now - 300), -66], [round(now - 60), -65]],
        }
        # 60-minute hists (1-minute resolution for Forensics #wf)
        hists_60 = {
            "w:aa:bb:cc:dd:ee:01": [
                [round(now - m * 60 - 5), -54 - (m % 12)]
                for m in range(59, -1, -1)
            ],
            "w:aa:bb:cc:dd:ee:02": [
                [round(now - m * 60 - 5), -66 - (m % 8)]
                for m in range(59, -1, -1)
            ],
        }
        # 7-day hourly counts for Forensics #heat (one bucket per local calendar day TODAY..-6D)
        now_lt = time.localtime(now)
        fx_heat_hours = []
        for dd in range(7):
            hr_ts = int(time.mktime((now_lt.tm_year, now_lt.tm_mon, now_lt.tm_mday - dd, 10, 0, 0, 0, 0, -1)))
            fx_heat_hours.append([hr_ts, dd + 2])
        fx_heat_payload = {"days": 7, "hours": fx_heat_hours}
        # 24-hour hists (rich samples spanning 24h for graph co-occurrence)
        hists_1440 = {
            "w:aa:bb:cc:dd:ee:01": [
                [round(now - h * 3600 - m * 300), -58 - (h % 5)]
                for h in range(0, 20, 2)
                for m in range(3)
            ],
            "w:aa:bb:cc:dd:ee:02": [
                [round(now - h * 3600 - m * 300), -66 - (h % 4)]
                for h in range(0, 20, 2)
                for m in range(3)
            ],
        }

        insights_payload = {
            "now": now,
            "contacts": {
                "w:aa:bb:cc:dd:ee:01": {
                    "n": sum(hours_ap1),
                    "last_ago": 12,
                    "last_rssi": -52,
                    "slope": 1.2,
                    "dwell_h": 6,
                    "hours": hours_ap1,
                    "close": -50,
                    "close_ago": 120,
                    "note": "",
                    "labeled": False,
                    "label": "CORP_AP_01",
                },
                "w:aa:bb:cc:dd:ee:02": {
                    "n": sum(hours_ap2),
                    "last_ago": 45,
                    "last_rssi": -65,
                    "slope": -0.5,
                    "dwell_h": 3,
                    "hours": hours_ap2,
                    "close": -62,
                    "close_ago": 600,
                    "note": "",
                    "labeled": False,
                    "label": "GUEST_5G",
                },
            },
            "arrivals": [],
            "approaching": ["w:aa:bb:cc:dd:ee:01"],
            "receding": ["w:aa:bb:cc:dd:ee:02"],
        }

        stage2_payload = {
            "state": {
                "lte": "DIAG_LIVE_VIA_USB",
                "wifi": "SCANNING",
                "ble": "STANDBY",
                "gnss": "STANDBY",
                "rtl_sdr": "STANDBY",
                "lte_diag_bytes": 512000,
                "wifi_networks": 2,
                "lte_cells": [],
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
            },
            "watchdog": {"alerts": [], "rules_active": []},
            "phy": {"last_rssi": -72, "vals": [-74, -73, -72]},
            "ring": [],
            "ha_ts": now - 10,
            "cells_n": 0,
            "gnss_n": 0,
            "wifi": [
                {"bssid": "aa:bb:cc:dd:ee:01", "ssid": "CORP_AP_01", "mhz": 2437, "chan": 6, "rssi": -52, "cipher": "WPA2", "first": now - 72000, "last": now - 12},
                {"bssid": "aa:bb:cc:dd:ee:02", "ssid": "GUEST_5G", "mhz": 5180, "chan": 36, "rssi": -65, "cipher": "WPA2", "first": now - 72000, "last": now - 45},
            ],
        }

        context = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))

        page.add_init_script(
            """
            window.WebSocket = function() {
                this.readyState = 1;
                this.close = function() {};
                this.send = function() {};
            };
            """
        )

        def handle_api(route):
            url = route.request.url
            if "/api/hists" in url:
                hists_urls.append(url)
                if "mins=1440" in url:
                    body = hists_1440
                elif "mins=60" in url:
                    body = hists_60
                else:
                    body = hists_40
            elif "/api/fx_heat" in url:
                fx_heat_urls.append(url)
                body = fx_heat_payload
            elif "/api/insights" in url:
                body = insights_payload
            elif "/api/stage2" in url:
                body = stage2_payload
            elif "/api/meta" in url:
                body = {"watch": [], "occ": {"2.4G": 1, "SUB5": 0, "5G": 1}, "presence_1h": 2}
            elif "/api/estate" in url:
                body = {"battery_pct": 90, "usb_online": "1", "daemons_up": 4, "daemons_total": 4, "rfdb_bytes": 1024, "alerts_n": 0}
            elif "/api/exports" in url:
                body = {"exports": [], "total": 0, "returned": 0}
            else:
                body = {}
            route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

        page.route("**/api/**", handle_api)
        page.goto(f"http://127.0.0.1:{self.port}/index.html", wait_until="domcontentloaded")
        page.evaluate("var b=document.getElementById('bootz'); if(b) b.style.display='none';")

        try:
            # 1) On HUD, fm() fetches /api/hists (40m default, NOT mins=1440)
            page.evaluate("() => { poll(); }")
            page.wait_for_function("() => M && M.wifi && M.wifi.length === 2 && HISTS_MINS === 40")
            self.assertTrue(len(hists_urls) >= 1)
            self.assertTrue(all("mins=1440" not in u for u in hists_urls), f"HUD fetched 1440: {hists_urls}")

            # 2) Clear HISTS to verify pres tab renders 24h cells purely from INS.contacts[k].hours even before fm() runs
            page.evaluate(
                """
                () => {
                    HISTS = {};
                    HISTS_MINS = 0;
                    INS = null;
                    setView('pres');
                }
                """
            )
            page.wait_for_function("() => document.querySelectorAll('#presGrid .prow').length === 2")
            pres_state = page.evaluate(
                """
                () => {
                    var rows = document.querySelectorAll('#presGrid .prow');
                    var out = [];
                    for (var i = 0; i < rows.length; i++) {
                        var cells = rows[i].querySelectorAll('.ph i');
                        var hits = [];
                        for (var j = 0; j < cells.length; j++) {
                            if (cells[j].className.indexOf('ph-hit') >= 0) {
                                hits.push({ idx: j, text: cells[j].textContent, title: cells[j].getAttribute('title') });
                            }
                        }
                        out.push({ key: rows[i].getAttribute('data-k'), totalCells: cells.length, hits: hits });
                    }
                    return out;
                }
                """
            )
            self.assertEqual(len(pres_state), 2)
            ap1 = [r for r in pres_state if r["key"] == "w:aa:bb:cc:dd:ee:01"][0]
            self.assertEqual(ap1["totalCells"], 24)
            hit_indices = [h["idx"] for h in ap1["hits"]]
            self.assertEqual(hit_indices, [0, 5, 12, 18, 22, 23])

            # 3) Legacy stale deck_swr_ins_v1 payload without `hours` falls back to HISTS[k2]
            legacy_hits = page.evaluate(
                """
                () => {
                    var nowSec = Date.now() / 1000;
                    INS = {
                        contacts: {
                            "w:legacy": { label: "LEGACY_AP", last_ago: 10, dwell_h: 2, slope: 0, close: -60 }
                        }
                    };
                    HISTS = {
                        "w:legacy": [[nowSec - 7200, -61], [nowSec - 30, -60]]
                    };
                    loadPres();
                    return document.querySelectorAll('#presGrid .prow .ph-hit').length;
                }
                """
            )
            self.assertEqual(legacy_hits, 2)

            # 4) Switch from HUD (40m) to FX -> fetches /api/hists?mins=60 and /api/fx_heat?days=7
            #    without overwriting HISTS or HISTS_MINS, populating 60 waterfall columns and 7 heatmap rows
            page.evaluate(
                """
                () => {
                    HISTS_MINS = 40;
                    _LAST_FETCH.fm = Date.now();
                    FX_WF_HISTS = null;
                    FX_HEAT = null;
                    PRES_HEAT = null;
                    window._fxDraws = 0;
                    var origFx = drawFx2;
                    drawFx2 = function() { window._fxDraws++; return origFx.apply(this, arguments); };
                    setView('fx');
                }
                """
            )
            page.wait_for_function("() => FX_WF_HISTS && FX_HEAT && Array.isArray(FX_HEAT.hours) && FX_HEAT.hours.length === 7")
            self.assertTrue(any("mins=60" in u for u in hists_urls), f"Expected mins=60 fetch: {hists_urls}")
            self.assertFalse(any("mins=1440" in u for u in hists_urls), f"FX should not fetch mins=1440: {hists_urls}")
            self.assertTrue(any("days=7" in u for u in fx_heat_urls), f"Expected /api/fx_heat?days=7 fetch: {fx_heat_urls}")
            fx_res = page.evaluate(
                """
                () => {
                    var row0 = (_WF_META && _WF_META.rows && _WF_META.rows.length) ? _WF_META.rows[0] : null;
                    var buckKeys = row0 ? Object.keys(row0.buck) : [];
                    var heatCanvas = document.getElementById('heat');
                    var heatFallback = heatCanvas ? heatCanvas.textContent : '';
                    return {
                        fxDraws: window._fxDraws,
                        histsMins: HISTS_MINS,
                        wfCols: buckKeys.length,
                        heatFallback: heatFallback
                    };
                }
                """
            )
            self.assertGreaterEqual(fx_res["fxDraws"], 2)
            self.assertEqual(fx_res["histsMins"], 40)
            self.assertEqual(fx_res["wfCols"], 60)
            self.assertIn("7 active hour buckets", fx_res["heatFallback"])
            self.assertIn("35 detections", fx_res["heatFallback"])

            # 4b) Verify local calendar-day placement: at 20:00 local time, a sample at 02:00 local
            #     (18 hours earlier, same local calendar day) lands on TODAY (dd=0), not -1D,
            #     and samples on -1D..-6D land on their exact local calendar-day rows.
            local_day_res = page.evaluate(
                """
                () => {
                    var origNow = NOW;
                    var origFxHeat = FX_HEAT;
                    var refDt = new Date(2026, 5, 15, 20, 30, 0);
                    NOW = refDt.getTime();
                    var sameDayEarly = Math.floor(new Date(2026, 5, 15, 2, 0, 0).getTime() / 1000);
                    var prevDayLate = Math.floor(new Date(2026, 5, 14, 23, 0, 0).getTime() / 1000);
                    var sixDaysAgo = Math.floor(new Date(2026, 5, 9, 5, 0, 0).getTime() / 1000);
                    var sevenDaysAgo = Math.floor(new Date(2026, 5, 8, 23, 0, 0).getTime() / 1000);
                    FX_HEAT = {
                        days: 7,
                        hours: [
                            [sameDayEarly, 11],
                            [prevDayLate, 7],
                            [sixDaysAgo, 3],
                            [sevenDaysAgo, 99]
                        ]
                    };
                    var heatCanvas = document.getElementById('heat');
                    var ctx = heatCanvas.getContext('2d');
                    var origFillText = ctx.fillText;
                    var drawn = [];
                    ctx.fillText = function(txt, x, y) {
                        drawn.push({ txt: String(txt), x: x, y: y });
                        return origFillText.apply(this, arguments);
                    };
                    try {
                        drawFx2();
                    } finally {
                        ctx.fillText = origFillText;
                        NOW = origNow;
                        FX_HEAT = origFxHeat;
                    }
                    var rowY = {};
                    var cellMap = {};
                    for (var i = 0; i < drawn.length; i++) {
                        var d = drawn[i];
                        if (d.txt === 'TODAY' || /^-[1-6]D$/.test(d.txt)) rowY[d.txt] = d.y;
                    }
                    for (var j = 0; j < drawn.length; j++) {
                        var c = drawn[j];
                        if (/^(11|7|3|99)$/.test(c.txt) && c.y > 18) {
                            var bestRow = null, bestDist = 1e9;
                            for (var rk in rowY) {
                                var dist = Math.abs(c.y - rowY[rk]);
                                if (dist < bestDist) { bestDist = dist; bestRow = rk; }
                            }
                            cellMap[c.txt] = bestRow;
                        }
                    }
                    return { cellMap: cellMap, fallback: heatCanvas.textContent };
                }
                """
            )
            self.assertEqual(local_day_res["cellMap"].get("11"), "TODAY")
            self.assertEqual(local_day_res["cellMap"].get("7"), "-1D")
            self.assertEqual(local_day_res["cellMap"].get("3"), "-6D")
            self.assertNotIn("99", local_day_res["cellMap"])
            self.assertIn("21 detections across 3 active hour buckets", local_day_res["fallback"])

            # 5) Switch to GRAPH when HISTS_MINS < 1440 -> triggers /api/hists?mins=1440 and calls loadGraph() + drawSigLab()
            before_1440_cnt = sum(1 for u in hists_urls if "mins=1440" in u)
            page.evaluate(
                """
                () => {
                    HISTS_MINS = 40;
                    _LAST_FETCH.fm = Date.now();
                    window._graphLoads = 0;
                    window._sigDraws = 0;
                    var origG = loadGraph;
                    loadGraph = function() { window._graphLoads++; return origG.apply(this, arguments); };
                    var origS = drawSigLab;
                    drawSigLab = function() { window._sigDraws++; return origS.apply(this, arguments); };
                    setView('graph');
                }
                """
            )
            page.wait_for_function("() => HISTS_MINS === 1440 && window._graphLoads >= 2 && window._sigDraws >= 2")
            after_1440_cnt = sum(1 for u in hists_urls if "mins=1440" in u)
            self.assertEqual(after_1440_cnt, before_1440_cnt + 1)

            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_pres_now_sorts_by_descending_rssi_with_tie_breakers_and_non_finite_guard(self):
        now = time.time()
        # 25 active contacts from -35.0 dBm (NEAR-00) down to -95.0 dBm (FAR-24) in 2.5 dB steps,
        # inserted in ascending-dBm (weakest-first) order to ensure sort actually reorders them.
        contacts_25 = {}
        expected_top20_keys = []
        for idx in range(25):
            rssi = -35.0 - idx * 2.5
            prefix = "NEAR" if idx < 5 else "FAR"
            key = f"w:aa:bb:cc:dd:00:{idx:02x}"
            if idx < 20:
                expected_top20_keys.append(key)
        for idx in reversed(range(25)):
            rssi = -35.0 - idx * 2.5
            prefix = "NEAR" if idx < 5 else "FAR"
            key = f"w:aa:bb:cc:dd:00:{idx:02x}"
            contacts_25[key] = {
                "n": 10,
                "last_ago": 15 + idx,
                "last_rssi": rssi,
                "slope": 0.0,
                "dwell_h": 1,
                "hours": [0] * 23 + [10],
                "close": rssi,
                "close_ago": 15 + idx,
                "note": "",
                "labeled": False,
                "label": f"{prefix}-{idx:02d}",
            }

        context = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))

        page.add_init_script(
            """
            window.WebSocket = function() {
                this.readyState = 1;
                this.close = function() {};
                this.send = function() {};
            };
            """
        )

        def handle_api(route):
            url = route.request.url
            if "/api/insights" in url:
                body = {"now": now, "contacts": contacts_25, "arrivals": [], "approaching": [], "receding": []}
            elif "/api/hists" in url:
                body = {}
            elif "/api/stage2" in url:
                body = {
                    "state": {
                        "lte": "STANDBY",
                        "wifi": "SCANNING",
                        "ble": "STANDBY",
                        "gnss": "STANDBY",
                        "rtl_sdr": "STANDBY",
                        "wifi_networks": 25,
                        "lte_cells": [],
                        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
                    },
                    "watchdog": {"alerts": [], "rules_active": []},
                    "phy": {"last_rssi": -65, "vals": [-65]},
                    "ring": [],
                    "ha_ts": now - 5,
                    "cells_n": 0,
                    "gnss_n": 0,
                    "wifi": [],
                }
            else:
                body = {}
            route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

        page.route("**/api/**", handle_api)
        page.goto(f"http://127.0.0.1:{self.port}/index.html", wait_until="domcontentloaded")
        page.evaluate("var b=document.getElementById('bootz'); if(b) b.style.display='none';")

        try:
            # 1) 25 active contacts: top 20 strongest (-35 dBm to -82.5 dBm) are shown in descending order,
            #    while NEAR-00..NEAR-04 stay at the front and FAR-20..FAR-24 are evicted past the 20-chip cap.
            page.evaluate(
                """
                (contacts) => {
                    INS = { now: Date.now() / 1000, contacts: contacts, arrivals: [], approaching: [], receding: [] };
                    setView('pres');
                    loadPres();
                }
                """,
                contacts_25,
            )
            page.wait_for_function("() => document.querySelectorAll('#presNow .chip').length === 20")
            res_25 = page.evaluate(
                """
                () => {
                    var chips = document.querySelectorAll('#presNow .chip');
                    var keys = [], texts = [];
                    for (var i = 0; i < chips.length; i++) {
                        keys.push(chips[i].getAttribute('data-k'));
                        texts.push(chips[i].textContent);
                    }
                    return {
                        keys: keys,
                        texts: texts,
                        countText: document.getElementById('presCount').textContent
                    };
                }
                """
            )
            self.assertEqual(len(res_25["keys"]), 20)
            self.assertEqual(res_25["keys"], expected_top20_keys)
            self.assertEqual(res_25["texts"][0], "NEAR-00 -35 dBm")
            self.assertEqual(res_25["texts"][4], "NEAR-04 -45 dBm")
            self.assertEqual(res_25["texts"][19], "FAR-19 -82.5 dBm")
            self.assertTrue(res_25["countText"].startswith("25 here now"))
            for evicted_idx in range(20, 25):
                self.assertNotIn(f"w:aa:bb:cc:dd:00:{evicted_idx:02x}", res_25["keys"])

            # 2) Equal-RSSI tie-breaking (ascending last_ago, then ascending contact key) and
            #    non-finite / malformed close fallback (always sorted last).
            tie_and_bad_res = page.evaluate(
                """
                () => {
                    var mk = function(label, closeVal, lastAgo) {
                        return {
                            n: 3, last_ago: lastAgo, last_rssi: -60, slope: 0, dwell_h: 1,
                            hours: [0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,3],
                            close: closeVal, close_ago: lastAgo, note: "", labeled: false, label: label
                        };
                    };
                    INS = {
                        now: Date.now() / 1000,
                        contacts: {
                            "w:bad_nan": mk("BAD_NAN", NaN, 5),
                            "w:bad_undef": mk("BAD_UNDEF", undefined, 4),
                            "w:bad_null": mk("BAD_NULL", null, 3),
                            "w:bad_empty": mk("BAD_EMPTY", "", 2),
                            "w:bad_str": mk("BAD_STR", "not-a-num", 1),
                            "w:bad_inf": mk("BAD_INF", Infinity, 6),
                            "w:bad_ninf": mk("BAD_NINF", -Infinity, 7),
                            "w:tie_c": mk("TIE_C", -55, 20),
                            "w:tie_a": mk("TIE_A", -55, 20),
                            "w:tie_b": mk("TIE_B", -55, 20),
                            "w:tie_fresh": mk("TIE_FRESH", -55, 5),
                            "w:tie_stale": mk("TIE_STALE", -55, 60),
                            "w:strong": mk("STRONG", -40, 90),
                            "w:weak": mk("WEAK", -85, 1)
                        },
                        arrivals: [], approaching: [], receding: []
                    };
                    loadPres();
                    var firstRun = [];
                    var chips = document.querySelectorAll('#presNow .chip');
                    for (var i = 0; i < chips.length; i++) firstRun.push(chips[i].getAttribute('data-k'));
                    loadPres();
                    var secondRun = [];
                    chips = document.querySelectorAll('#presNow .chip');
                    for (var j = 0; j < chips.length; j++) secondRun.push(chips[j].getAttribute('data-k'));
                    return { firstRun: firstRun, secondRun: secondRun };
                }
                """
            )
            expected_tie_order = [
                "w:strong",
                "w:tie_fresh",
                "w:tie_a",
                "w:tie_b",
                "w:tie_c",
                "w:tie_stale",
                "w:weak",
                "w:bad_str",
                "w:bad_empty",
                "w:bad_null",
                "w:bad_undef",
                "w:bad_nan",
                "w:bad_inf",
                "w:bad_ninf",
            ]
            self.assertEqual(tie_and_bad_res["firstRun"], expected_tie_order)
            self.assertEqual(tie_and_bad_res["secondRun"], expected_tie_order)

            self.assertEqual(page_errors, [])
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main()
