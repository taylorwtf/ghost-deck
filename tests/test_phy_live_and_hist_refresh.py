#!/usr/bin/env python3
"""Tests for live PHY stream preference, periodic /api/hist refresh, hist_bundle() downsampling, and ES5 syntax."""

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

from playwright.sync_api import sync_playwright

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=DECK_DIR, **kwargs)

    def log_message(self, format, *args):
        pass


class _ReusableTCPServer(socketserver.TCPServer):
    allow_reuse_address = True


class _QuerySpyConn:
    """Wraps a sqlite3 connection and records every executed SQL statement."""

    def __init__(self, inner):
        self._inner = inner
        self.queries = []

    def execute(self, sql, *args, **kwargs):
        self.queries.append(sql)
        return self._inner.execute(sql, *args, **kwargs)

    def close(self):
        return self._inner.close()


def _create_hist_db(db_path, n_phy, now_ts, include_events=True):
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE phy (ts REAL, rssi INT)")
    conn.execute("CREATE TABLE cells (ts REAL, sim TEXT, data TEXT)")
    conn.execute("CREATE TABLE events (ts REAL, src TEXT, kind TEXT, data TEXT)")

    span_s = 86000.0  # ~23.89h within the 86400s window
    t_start = now_ts - span_s
    inserted_phy = []
    if n_phy == 1:
        ts = now_ts - 10.0
        rssi = -65
        conn.execute("INSERT INTO phy VALUES (?, ?)", (ts, rssi))
        inserted_phy.append((ts, rssi))
    elif n_phy > 1:
        for i in range(n_phy):
            ts = t_start + (i * span_s) / (n_phy - 1)
            rssi = -100 + (i % 50)
            conn.execute("INSERT INTO phy VALUES (?, ?)", (ts, rssi))
            inserted_phy.append((ts, rssi))

    conn.execute(
        "INSERT INTO cells VALUES (?, ?, ?)",
        (now_ts - 3600, "ABSENT", json.dumps([{"pci": 101, "earfcn": 600}])),
    )
    if include_events:
        conn.execute(
            "INSERT INTO events VALUES (?, ?, ?, ?)",
            (now_ts - 60, "lte", "NEW_CELL", "pci=101"),
        )
    conn.commit()
    conn.close()
    return inserted_phy


class TestHistBundleDownsamplingAndEvents(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_hist_test_")
        self._orig_rfdb = deck_server.RFDB
        self._orig_s2_db = deck_server.s2_db

    def tearDown(self):
        deck_server.RFDB = self._orig_rfdb
        deck_server.s2_db = self._orig_s2_db
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_hist_bundle_endpoint_preserving_downsampling_across_sizes(self):
        now_ts = time.time()
        for n in (0, 1, 240, 400, 600, 1000, 1500):
            with self.subTest(n=n):
                db_path = os.path.join(self.tmpdir, f"rf_{n}.db")
                inserted = _create_hist_db(db_path, n, now_ts)
                deck_server.RFDB = db_path
                out = deck_server.hist_bundle()

                self.assertIn("phy", out)
                self.assertIn("cellcounts", out)
                self.assertIn("events", out)
                self.assertEqual(out["events"], [])

                phy = out["phy"]
                self.assertLessEqual(len(phy), 400)
                if n <= 400:
                    self.assertEqual(len(phy), n)
                else:
                    self.assertEqual(len(phy), 400)

                if n >= 1:
                    self.assertEqual(phy[0], [int(inserted[0][0]), inserted[0][1]])
                    self.assertEqual(phy[-1], [int(inserted[-1][0]), inserted[-1][1]])
                    expected_span = int(inserted[-1][0]) - int(inserted[0][0])
                    actual_span = phy[-1][0] - phy[0][0]
                    self.assertEqual(actual_span, expected_span)
                    # Monotonically non-decreasing timestamps
                    for a, b in zip(phy, phy[1:]):
                        self.assertLessEqual(a[0], b[0])

    def test_hist_bundle_does_not_query_events_table(self):
        now_ts = time.time()
        db_path = os.path.join(self.tmpdir, "rf_spy.db")
        _create_hist_db(db_path, 600, now_ts, include_events=True)
        deck_server.RFDB = db_path

        spy_conns = []
        orig_s2_db = self._orig_s2_db

        def tracked_s2_db():
            spy = _QuerySpyConn(orig_s2_db())
            spy_conns.append(spy)
            return spy

        deck_server.s2_db = tracked_s2_db
        out = deck_server.hist_bundle()

        self.assertEqual(len(spy_conns), 1)
        executed = [q.lower() for q in spy_conns[0].queries]
        self.assertTrue(any("from phy" in q for q in executed))
        self.assertTrue(any("from cells" in q for q in executed))
        self.assertFalse(
            any("events" in q for q in executed),
            f"hist_bundle() must not query events table, saw: {executed}",
        )
        self.assertEqual(out["events"], [])
        self.assertEqual(len(out["phy"]), 400)
        self.assertGreaterEqual(len(out["cellcounts"]), 1)
        # Valid JSON round-trip with expected top-level keys
        parsed = json.loads(json.dumps(out))
        self.assertEqual(set(parsed.keys()), {"phy", "cellcounts", "events"})

    def test_hist_bundle_filters_null_non_numeric_and_non_finite_phy_rows(self):
        now_ts = time.time()
        for label, valid_count in (("small", 5), ("downsampled", 450)):
            with self.subTest(case=label):
                db_path = os.path.join(self.tmpdir, f"rf_invalid_{label}.db")
                conn = sqlite3.connect(db_path)
                conn.execute("CREATE TABLE phy (ts REAL, rssi REAL)")
                conn.execute("CREATE TABLE cells (ts REAL, sim TEXT, data TEXT)")
                t0 = now_ts - 3600.0
                for i in range(valid_count):
                    conn.execute("INSERT INTO phy VALUES (?, ?)", (t0 + i * 5.0, -90 + (i % 15)))
                # Inject invalid NULL, non-numeric, and non-finite rows
                conn.execute("INSERT INTO phy VALUES (?, ?)", (t0 + 1.0, None))
                conn.execute("INSERT INTO phy VALUES (?, ?)", (None, -70))
                conn.execute("INSERT INTO phy VALUES (?, ?)", (t0 + 2.0, "bad"))
                conn.execute("INSERT INTO phy VALUES (?, ?)", ("bad_ts", -71))
                conn.execute("INSERT INTO phy VALUES (?, ?)", (t0 + 3.0, float("inf")))
                conn.execute("INSERT INTO phy VALUES (?, ?)", (t0 + 4.0, -float("inf")))
                conn.execute("INSERT INTO phy VALUES (?, ?)", (float("inf"), -72))
                conn.commit()
                conn.close()

                deck_server.RFDB = db_path
                out = deck_server.hist_bundle()
                phy = out["phy"]
                self.assertEqual(len(phy), min(valid_count, 400))
                for ts, rssi in phy:
                    self.assertIsInstance(ts, int)
                    self.assertIsInstance(rssi, (int, float))
                    self.assertNotIsInstance(rssi, bool)
                    self.assertTrue(-100 <= rssi <= -70)
                # Strict JSON serialization (no NaN/Infinity) must succeed
                json.dumps(out, allow_nan=False)

    def test_hist_bundle_uneven_density_sparse_hours_and_fade_preservation(self):
        now_ts = time.time()
        db_path = os.path.join(self.tmpdir, "rf_uneven.db")
        conn = sqlite3.connect(db_path)
        conn.execute("CREATE TABLE phy (ts REAL, rssi INT)")
        conn.execute("CREATE TABLE cells (ts REAL, sim TEXT, data TEXT)")

        # 23 sparse hours: 12 samples/hour (every 300s) = 276 rows
        t_start = now_ts - 86000.0
        burst_start = now_ts - 3600.0
        sparse_rows = []
        for hr in range(23):
            hr_base = t_start + hr * 3600.0
            for j in range(12):
                ts = hr_base + j * 300.0
                if ts >= burst_start:
                    continue
                rssi = -72
                # Inject a -105 dBm fade in sparse hour 5
                if hr == 5 and j == 6:
                    rssi = -105
                sparse_rows.append((ts, rssi))

        # 1 burst hour: 7,200 rows (240 rows per 120s cycle, 0.5s apart)
        burst_rows = []
        fade_burst_idx = 3600  # midpoint of burst hour
        for k in range(7200):
            ts = burst_start + k * (3590.0 / 7199.0)
            rssi = -108 if k == fade_burst_idx else -64
            burst_rows.append((ts, rssi))

        all_rows = sparse_rows + burst_rows
        conn.executemany("INSERT INTO phy VALUES (?, ?)", all_rows)
        conn.commit()
        conn.close()

        deck_server.RFDB = db_path

        # Spy on cursor row yields to prove Python memory stays bounded to <= 400 rows
        max_rows_from_any_query = [0]
        orig_s2_db = self._orig_s2_db

        class _CountingCursor:
            def __init__(self, inner):
                self._inner = inner
                self._seen = 0

            def _bump(self, count):
                self._seen += count
                if self._seen > max_rows_from_any_query[0]:
                    max_rows_from_any_query[0] = self._seen

            def fetchone(self):
                row = self._inner.fetchone()
                if row is not None:
                    self._bump(1)
                return row

            def fetchall(self):
                rows = self._inner.fetchall()
                self._bump(len(rows))
                return rows

            def __iter__(self):
                for row in self._inner:
                    self._bump(1)
                    yield row

        class _CountingConn:
            def __init__(self, inner):
                self._inner = inner

            def execute(self, sql, *args, **kwargs):
                return _CountingCursor(self._inner.execute(sql, *args, **kwargs))

            def close(self):
                return self._inner.close()

        deck_server.s2_db = lambda: _CountingConn(orig_s2_db())
        out = deck_server.hist_bundle()
        phy = out["phy"]

        # Bounded output and bounded SQLite-to-Python fetch; empty buckets are not padded
        self.assertLessEqual(len(phy), 400)
        self.assertLess(len(phy), 400, "Sparse hours should not be padded to 400 points")
        self.assertLessEqual(
            max_rows_from_any_query[0],
            400,
            f"Expected bounded SQLite fetch <= 400 rows, saw {max_rows_from_any_query[0]}",
        )

        # Exact endpoints preserved & monotonically non-decreasing integer timestamps
        self.assertEqual(phy[0], [int(all_rows[0][0]), all_rows[0][1]])
        self.assertEqual(phy[-1], [int(all_rows[-1][0]), all_rows[-1][1]])
        for pt in phy:
            self.assertIsInstance(pt[0], int)
        for a, b in zip(phy, phy[1:]):
            self.assertLessEqual(a[0], b[0])

        # Every sparse hour (0..22) must retain samples (zero empty sparse hours)
        sparse_pts = [p for p in phy if p[0] < int(burst_start)]
        burst_pts = [p for p in phy if p[0] >= int(burst_start)]
        self.assertGreater(len(sparse_pts), 200)
        self.assertLessEqual(len(burst_pts), 25, f"Burst hour starved sparse hours: {len(burst_pts)} pts")
        for hr in range(23):
            hr_lo = int(t_start + hr * 3600.0)
            hr_hi = int(min(burst_start, t_start + (hr + 1) * 3600.0))
            in_hr = [p for p in phy if hr_lo <= p[0] < hr_hi]
            self.assertGreaterEqual(len(in_hr), 1, f"Sparse hour {hr} was emptied by decimation")

        # 40-minute HUD slice in the sparse region retains >= 2 points
        slice_lo = int(t_start + 10 * 3600.0)
        slice_hi = slice_lo + 2400
        hud_slice = [p for p in phy if slice_lo <= p[0] <= slice_hi]
        self.assertGreaterEqual(len(hud_slice), 2, f"40-min sparse HUD slice starved: {hud_slice}")

        # Both the sparse -105 dBm fade and the in-burst -108 dBm fade are preserved verbatim
        rssis = [p[1] for p in phy]
        self.assertIn(-105, rssis, "Sparse -105 dBm fade was dropped")
        self.assertIn(-108, rssis, "Burst -108 dBm fade was dropped or averaged")

    def test_hist_bundle_zero_span_timestamps_over_400_rows(self):
        now_ts = time.time()
        db_path = os.path.join(self.tmpdir, "rf_zero_span.db")
        conn = sqlite3.connect(db_path)
        conn.execute("CREATE TABLE phy (ts REAL, rssi INT)")
        conn.execute("CREATE TABLE cells (ts REAL, sim TEXT, data TEXT)")

        fixed_ts = now_ts - 120.0
        rows = [(fixed_ts, -50 - (i % 60)) for i in range(600)]
        rows[0] = (fixed_ts, -42)
        rows[-1] = (fixed_ts, -111)
        conn.executemany("INSERT INTO phy VALUES (?, ?)", rows)
        conn.commit()
        conn.close()

        deck_server.RFDB = db_path
        out = deck_server.hist_bundle()
        phy = out["phy"]

        self.assertEqual(len(phy), 400)
        self.assertEqual(phy[0], [int(fixed_ts), -42])
        self.assertEqual(phy[-1], [int(fixed_ts), -111])
        for a, b in zip(phy, phy[1:]):
            self.assertLessEqual(a[0], b[0])

    def test_hist_bundle_node_id_filtering_with_and_without_column(self):
        now_ts = time.time()
        # 1) Multi-node schema with phy.node_id column and >400 rows per node
        db_multi = os.path.join(self.tmpdir, "rf_multi_node.db")
        conn = sqlite3.connect(db_multi)
        conn.execute("CREATE TABLE phy (ts REAL, rssi INT, node_id TEXT)")
        conn.execute("CREATE TABLE cells (ts REAL, sim TEXT, data TEXT, node_id TEXT)")

        t0 = now_ts - 86000.0
        rows_a = [(t0 + i * 100.0, -70 if i != 250 else -106, "node-a") for i in range(600)]
        rows_a[0] = (t0, -55, "node-a")
        rows_a[-1] = (t0 + 599 * 100.0, -61, "node-a")
        rows_b = [(t0 + 50.0 + i * 100.0, -82, "node-b") for i in range(500)]
        rows_b[0] = (t0 + 50.0, -80, "node-b")
        rows_b[-1] = (t0 + 50.0 + 499 * 100.0, -89, "node-b")
        conn.executemany("INSERT INTO phy VALUES (?, ?, ?)", rows_a + rows_b)
        conn.commit()
        conn.close()

        deck_server.RFDB = db_multi
        out_a = deck_server.hist_bundle(node_id="node-a")
        self.assertEqual(out_a["node_id"], "node-a")
        self.assertEqual(len(out_a["phy"]), 400)
        self.assertEqual(out_a["phy"][0], [int(rows_a[0][0]), -55])
        self.assertEqual(out_a["phy"][-1], [int(rows_a[-1][0]), -61])
        self.assertIn(-106, [p[1] for p in out_a["phy"]])
        self.assertNotIn(-82, [p[1] for p in out_a["phy"]])

        out_b = deck_server.hist_bundle(node_id="node-b")
        self.assertEqual(out_b["node_id"], "node-b")
        self.assertEqual(len(out_b["phy"]), 400)
        self.assertEqual(out_b["phy"][0], [int(rows_b[0][0]), -80])
        self.assertEqual(out_b["phy"][-1], [int(rows_b[-1][0]), -89])
        self.assertNotIn(-106, [p[1] for p in out_b["phy"]])

        # 2) Legacy schema without phy.node_id column
        db_legacy = os.path.join(self.tmpdir, "rf_legacy_node.db")
        inserted = _create_hist_db(db_legacy, 600, now_ts)
        deck_server.RFDB = db_legacy
        local_nid = deck_server.get_local_node_id()

        out_local = deck_server.hist_bundle(node_id=local_nid)
        self.assertEqual(out_local["node_id"], local_nid)
        self.assertEqual(len(out_local["phy"]), 400)
        self.assertEqual(out_local["phy"][0], [int(inserted[0][0]), inserted[0][1]])
        self.assertEqual(out_local["phy"][-1], [int(inserted[-1][0]), inserted[-1][1]])

        out_other = deck_server.hist_bundle(node_id="foreign-node-xyz")
        self.assertEqual(out_other["node_id"], "foreign-node-xyz")
        self.assertEqual(out_other["phy"], [])


def _sample_stage2(phy_vals):
    now = time.time()
    return {
        "state": {
            "lte": "DIAG_LIVE_VIA_USB",
            "wifi": "SCANNING",
            "ble": "STANDBY",
            "gnss": "STANDBY",
            "rtl_sdr": "STANDBY",
            "lte_diag_bytes": 512000,
            "wifi_networks": 1,
            "lte_cells": [
                {
                    "pci": 101,
                    "earfcn": 600,
                    "rsrp": -78,
                    "t": now - 2,
                    "src": "diag",
                    "mib": {"dl_bw": "10MHz", "phich": "1/6"},
                }
            ],
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        },
        "watchdog": {"alerts": [], "rules_active": ["NEW_BSSID"]},
        "wifi": [
            {
                "bssid": "aa:bb:cc:dd:ee:01",
                "ssid": "TEST_AP",
                "mhz": 2437,
                "chan": 6,
                "rssi": -55,
                "cipher": "WPA2",
                "first": now - 600,
                "last": now - 2,
            }
        ],
        "phy": {"last_rssi": phy_vals[-1] if phy_vals else None, "vals": phy_vals},
        "ring": [{"name": "ring_0.dlf", "size": 1048576}],
        "ha_ts": now - 5,
        "cells_n": 1,
        "gnss_n": 0,
    }


def _make_hist_payload(n_phy=300, phy_rssi=-112, cellcounts=None):
    now = int(time.time())
    phy = [[now - (n_phy - i) * 60, phy_rssi] for i in range(n_phy)]
    if cellcounts is None:
        hour_bucket = (now // 3600) * 3600
        cellcounts = [[hour_bucket - 3600, 2]]
    return {"phy": phy, "cellcounts": cellcounts, "events": []}


class TestFrontendLivePhyAndHistRefresh(unittest.TestCase):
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

    def _new_page(self, hist_fn=None, stage2_fn=None, extra_init_script=""):
        context = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))

        page.add_init_script(
            """
            window._mockWsInstances = [];
            window.WebSocket = function(url) {
                this.url = url;
                this.readyState = 1;
                this.close = function() {};
                this.send = function() {};
                window._mockWsInstances.push(this);
            };
            """
            + extra_init_script
        )

        hist_calls = []

        def handle_api(route):
            url = route.request.url
            if "/api/hist" in url and "/api/hists" not in url:
                hist_calls.append(time.time())
                body = hist_fn(len(hist_calls)) if hist_fn else _make_hist_payload()
            elif "/api/hists" in url:
                body = {}
            elif "/api/stage2" in url:
                body = stage2_fn() if stage2_fn else _sample_stage2([-60, -58, -56, -55])
            elif "/api/wifi" in url:
                body = []
            elif "/api/insights" in url:
                body = {"contacts": {}, "arrivals": [], "approaching": [], "receding": []}
            elif "/api/meta" in url:
                body = {"watch": [], "occ": {}, "presence_1h": 0}
            elif "/api/estate" in url:
                body = {"battery_pct": 85, "usb_online": "1", "daemons_up": 4, "daemons_total": 4}
            elif "/api/lte_truth" in url:
                body = {"hours": 24, "cells": [], "sim": "ABSENT"}
            else:
                body = {}
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(body),
            )

        page.route("**/api/**", handle_api)
        page.goto(f"http://127.0.0.1:{self.port}/index.html", wait_until="domcontentloaded")
        page.evaluate("var b=document.getElementById('bootz'); if(b) b.style.display='none';")
        return context, page, page_errors, hist_calls

    def _canvas_cyan_centroid_y(self, page, canvas_id):
        """Returns average Y coordinate of cyan PHY trace pixels on the given canvas."""
        return page.evaluate(
            """(cid) => {
                var c = document.getElementById(cid);
                var ctx = c.getContext('2d');
                var img = ctx.getImageData(0, 0, c.width, c.height).data;
                var sumY = 0, count = 0;
                // Exclude top header text area (y < 24)
                for (var y = 24; y < c.height - 4; y++) {
                    for (var x = 8; x < c.width - 44; x++) {
                        var idx = (y * c.width + x) * 4;
                        var r = img[idx], g = img[idx+1], b = img[idx+2];
                        // Cyan trace (#2dccd3 on #spk, #0a8a8e on #phyBig)
                        if (g > 100 && b > 100 && r < 80) {
                            sumY += y;
                            count++;
                        }
                    }
                }
                return {count: count, avgY: count ? (sumY / count) : null, height: c.height, normY: count ? ((sumY / count) / c.height) : null};
            }""",
            canvas_id,
        )

    def test_spark_and_phybig_prefer_live_over_hist_and_fallback_when_insufficient(self):
        # HIST.phy has 400 samples at a very low RSSI (-115 dBm -> near bottom of canvas).
        # Live M.phy.vals has 20 samples at a high RSSI (-48 dBm -> near top of canvas).
        context, page, page_errors, _ = self._new_page(
            hist_fn=lambda _: _make_hist_payload(n_phy=400, phy_rssi=-115)
        )
        try:
            # Push initial WS frame with live high-RSSI samples + set HIST with 400 low-RSSI samples
            live_high = _sample_stage2([-48] * 20)
            hist_low = _make_hist_payload(n_phy=400, phy_rssi=-115)

            page.evaluate(
                """([payload, histData]) => {
                    HIST = histData;
                    window._mockWsInstances[0].onmessage({data: JSON.stringify(payload)});
                }""",
                [live_high, hist_low],
            )
            spk_high = self._canvas_cyan_centroid_y(page, "spk")
            self.assertGreater(spk_high["count"], 50)
            # -48 dBm is near top (yTop=28..yBot=118 -> ~37px)
            self.assertLess(spk_high["avgY"], 55, f"Expected live high RSSI near top of #spk, got {spk_high}")

            # Now push a new live WS frame with mid-low RSSI (-95 dBm) while HIST.phy still has 400 rows
            live_mid = _sample_stage2([-95] * 20)
            page.evaluate(
                """(payload) => {
                    window._mockWsInstances[0].onmessage({data: JSON.stringify(payload)});
                }""",
                live_mid,
            )
            spk_mid = self._canvas_cyan_centroid_y(page, "spk")
            self.assertGreater(spk_mid["avgY"], spk_high["avgY"] + 25,
                               f"#spk must redraw immediately on new live WS frame: high={spk_high}, mid={spk_mid}")

            # Switch to LTE view and verify #phyBig prefers live high RSSI over 400-row HIST.phy
            page.evaluate("setView('lte');")
            page.evaluate(
                """(payload) => {
                    window._mockWsInstances[0].onmessage({data: JSON.stringify(payload)});
                }""",
                live_high,
            )
            lte_high = self._canvas_cyan_centroid_y(page, "phyBig")
            self.assertGreater(lte_high["count"], 50)
            # -48 dBm on #phyBig is in upper half (~31% of logical height)
            self.assertLess(lte_high["normY"], 0.42, f"Expected live high RSSI on #phyBig, got {lte_high}")

            # Now simulate cold boot / modem standby with < 2 live samples -> both charts fall back to HIST.phy (-115 dBm)
            live_insufficient = _sample_stage2([-48])
            page.evaluate(
                """(payload) => {
                    window._mockWsInstances[0].onmessage({data: JSON.stringify(payload)});
                }""",
                live_insufficient,
            )
            lte_fallback = self._canvas_cyan_centroid_y(page, "phyBig")
            self.assertGreater(lte_fallback["count"], 50)
            # -115 dBm on #phyBig is near bottom (~75% of logical height)
            self.assertGreater(lte_fallback["normY"], 0.72,
                               f"Expected fallback to HIST.phy (-115 dBm) on #phyBig, got {lte_fallback}")

            page.evaluate("setView('hud');")
            spk_fallback = self._canvas_cyan_centroid_y(page, "spk")
            self.assertGreater(spk_fallback["count"], 50)
            # -115 dBm on #spk is near bottom (~83% of logical height)
            self.assertGreater(spk_fallback["normY"], 0.75,
                               f"Expected fallback to HIST.phy (-115 dBm) on #spk, got {spk_fallback}")

            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_fetch_hist_lifecycle_boot_tab_switch_visibility_and_interval(self):
        # Capture setInterval callbacks so we can deterministically fire the 60s hist interval
        interval_hook = """
            window._capturedIntervals = [];
            var _origSetInterval = window.setInterval;
            window.setInterval = function(fn, ms) {
                window._capturedIntervals.push({fn: fn, ms: ms});
                return _origSetInterval.apply(this, arguments);
            };
        """
        now_h = (int(time.time()) // 3600) * 3600

        def hist_fn(call_num):
            return _make_hist_payload(
                n_phy=240,
                phy_rssi=-80,
                cellcounts=[[now_h - 3600, call_num]],
            )

        context, page, page_errors, hist_calls = self._new_page(
            hist_fn=hist_fn,
            extra_init_script=interval_hook,
        )
        try:
            # 1) Initial boot fetch fires at ~1600ms
            page.wait_for_timeout(2000)
            self.assertEqual(len(hist_calls), 1, "fetchHist() should run once on initial boot")
            self.assertTrue(page.evaluate("typeof fetchHist === 'function'"))
            self.assertTrue(page.evaluate("_LAST_FETCH.hist > 0"))

            # 2) Switching to LTE while fresh (< 60s) should NOT refetch
            page.evaluate("setView('lte');")
            page.wait_for_timeout(150)
            self.assertEqual(len(hist_calls), 1, "Fresh hist should not refetch on tab switch")

            # 3) Switching to LTE when stale (>= 60s) SHOULD refetch
            page.evaluate("_LAST_FETCH.hist = Date.now() - 61000; setView('lte');")
            page.wait_for_timeout(150)
            self.assertEqual(len(hist_calls), 2, "Stale hist should refetch on switch to lte")

            # 4) Switching to HUD when stale (>= 60s) SHOULD refetch
            page.evaluate("_LAST_FETCH.hist = Date.now() - 61000; setView('hud');")
            page.wait_for_timeout(150)
            self.assertEqual(len(hist_calls), 3, "Stale hist should refetch on switch to hud")

            # 5) Visibility restore when stale SHOULD refetch
            page.evaluate(
                """() => {
                    _LAST_FETCH.hist = Date.now() - 61000;
                    Object.defineProperty(document, 'hidden', {configurable: true, get: function() { return false; }});
                    document.dispatchEvent(new Event('visibilitychange'));
                }"""
            )
            page.wait_for_timeout(150)
            self.assertEqual(len(hist_calls), 4, "Stale hist should refetch on visibility restore")

            # 6) 60s setInterval runs when visible on hud or lte, and skips when hidden or on wifi
            page.evaluate(
                """() => {
                    window._fire60sIntervals = function() {
                        for (var i = 0; i < window._capturedIntervals.length; i++) {
                            var it = window._capturedIntervals[i];
                            if (it.ms === 60000 && String(it.fn).indexOf('fetchHist') >= 0) {
                                it.fn();
                            }
                        }
                    };
                }"""
            )
            # Visible on hud -> should fetch
            page.evaluate("setView('hud'); window._fire60sIntervals();")
            page.wait_for_timeout(150)
            self.assertEqual(len(hist_calls), 5, "60s interval should call fetchHist() on visible hud")

            # Visible on lte -> should fetch
            page.evaluate("setView('lte'); window._fire60sIntervals();")
            page.wait_for_timeout(150)
            self.assertEqual(len(hist_calls), 6, "60s interval should call fetchHist() on visible lte")

            # Visible on wifi -> should NOT fetch
            page.evaluate("setView('wifi'); window._fire60sIntervals();")
            page.wait_for_timeout(150)
            self.assertEqual(len(hist_calls), 6, "60s interval must not call fetchHist() on wifi tab")

            # Hidden on hud -> should NOT fetch
            page.evaluate(
                """() => {
                    setView('hud');
                    Object.defineProperty(document, 'hidden', {configurable: true, get: function() { return true; }});
                    window._fire60sIntervals();
                }"""
            )
            page.wait_for_timeout(150)
            self.assertEqual(len(hist_calls), 6, "60s interval must pause when document.hidden is true")

            # Confirm HIST.cellcounts reflects the latest refresh (call_num=6)
            latest_count = page.evaluate("HIST && HIST.cellcounts && HIST.cellcounts[0] && HIST.cellcounts[0][1]")
            self.assertEqual(latest_count, 6)
            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_index_html_scripts_are_strict_es5(self):
        acorn_bin = shutil.which("acorn") or "/opt/npm-tools/node_modules/.bin/acorn"
        self.assertTrue(os.path.exists(acorn_bin), f"acorn binary not found at {acorn_bin}")

        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html = fh.read()

        scripts = re.findall(r"<script(?:\s[^>]*)?>(.*?)</script>", html, flags=re.DOTALL | re.IGNORECASE)
        self.assertGreater(len(scripts), 0, "Expected at least one <script> block in deck/index.html")

        for idx, block in enumerate(scripts):
            if not block.strip():
                continue
            proc = subprocess.run(
                [acorn_bin, "--ecma5", "--silent"],
                input=block.encode("utf-8"),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"Script block #{idx} in deck/index.html failed ES5 parse: {proc.stderr.decode('utf-8', errors='replace')}",
            )


if __name__ == "__main__":
    unittest.main()
