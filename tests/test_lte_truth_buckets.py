#!/usr/bin/env python3
"""Regression tests for LTE Truth (pci, earfcn) grouping and 10-minute bucket runs."""

import http.server
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover - optional in minimal Python-only environments
    sync_playwright = None


def _init_lte_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS wifi(
            bssid TEXT, ssid TEXT, chan INTEGER, mhz INTEGER, rssi INTEGER,
            cipher TEXT, vendor TEXT, first REAL, last REAL, PRIMARY KEY(bssid)
        );
        CREATE TABLE IF NOT EXISTS cells(ts REAL, sim TEXT, data TEXT);
        CREATE TABLE IF NOT EXISTS mib(ts REAL, json TEXT);
        CREATE TABLE IF NOT EXISTS phy(ts REAL, rssi INTEGER);
        CREATE TABLE IF NOT EXISTS events(ts REAL, src TEXT, kind TEXT, data TEXT);
        CREATE TABLE IF NOT EXISTS rssi_hist(key TEXT, ts REAL, v REAL);
        CREATE TABLE IF NOT EXISTS watch(key TEXT, ts REAL);
        CREATE TABLE IF NOT EXISTS notes(key TEXT, txt TEXT);
        CREATE TABLE IF NOT EXISTS gnss(ts REAL, lat REAL, lon REAL, alt REAL, sats INTEGER, cn0 REAL);
        """
    )
    conn.commit()
    return conn


class TestLteTruthBucketProjection(unittest.TestCase):
    """Unit and HTTP contract tests for deck_server.lte_truth()."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="lte_truth_buckets_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.conn = _init_lte_db(self.db_path)
        self._orig_rfdb = deck_server.RFDB
        deck_server.RFDB = self.db_path

    def tearDown(self):
        try:
            self.conn.close()
        except Exception:
            pass
        deck_server.RFDB = self._orig_rfdb
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_compress_bucket_runs_helper(self):
        self.assertEqual(deck_server._compress_bucket_runs(set()), [])
        self.assertEqual(deck_server._compress_bucket_runs({6, 138}), [[6, 6], [138, 138]])
        self.assertEqual(
            deck_server._compress_bucket_runs({3, 1, 2, 7, 8, 10}),
            [[1, 3], [7, 8], [10, 10]],
        )
        self.assertEqual(
            deck_server._compress_bucket_runs(set(range(6, 139))),
            [[6, 138]],
        )

    def test_composite_pci_earfcn_grouping_and_missing_earfcn_isolation(self):
        now = time.time()
        # 5 hits on (PCI 101, EARFCN 900)
        for i in range(5):
            self.conn.execute(
                "INSERT INTO cells(ts, sim, data) VALUES (?, ?, ?)",
                (now - 3600 + i * 600, "READY", json.dumps([{"pci": 101, "earfcn": 900}])),
            )
        # 3 hits on (PCI 101, EARFCN 5110)
        for i in range(3):
            self.conn.execute(
                "INSERT INTO cells(ts, sim, data) VALUES (?, ?, ?)",
                (now - 7200 + i * 600, "READY", json.dumps([{"pci": 101, "earfcn": 5110}])),
            )
        # 2 hits on (PCI 101, missing EARFCN) after the known EARFCNs
        for i in range(2):
            self.conn.execute(
                "INSERT INTO cells(ts, sim, data) VALUES (?, ?, ?)",
                (now - 1200 + i * 600, "READY", json.dumps([{"pci": 101}])),
            )
        self.conn.commit()

        res = deck_server.lte_truth(24)
        self.assertEqual(res["hours"], 24)
        self.assertEqual(res["bucket_s"], 600)
        self.assertEqual(res["bucket_count"], 144)
        self.assertIn("window_start", res)
        self.assertIn("window_end", res)
        self.assertAlmostEqual(res["window_end"] - res["window_start"], 86400, delta=1.0)
        self.assertEqual(res["total_cells"], 3)
        self.assertEqual(len(res["cells"]), 3)

        by_key = {(c["pci"], c["earfcn"]): c for c in res["cells"]}
        self.assertIn((101, 900), by_key)
        self.assertIn((101, 5110), by_key)
        self.assertIn((101, None), by_key)
        self.assertEqual(by_key[(101, 900)]["n"], 5)
        self.assertEqual(by_key[(101, 5110)]["n"], 3)
        self.assertEqual(by_key[(101, None)]["n"], 2)
        # Verify ordering by hit count descending
        self.assertEqual([c["n"] for c in res["cells"]], [5, 3, 2])

    def test_intermittent_vs_continuous_bucket_runs_and_bounded_payload(self):
        now = time.time()
        # Intermittent cell: 2 hits at T-23h and T-1h (22-hour gap)
        t_start = now - 23 * 3600 + 300  # center of bucket 6
        t_end = now - 1 * 3600 + 300     # center of bucket 138
        self.conn.execute(
            "INSERT INTO cells(ts, sim, data) VALUES (?, ?, ?)",
            (t_start, "READY", json.dumps([{"pci": 202, "earfcn": 1950}])),
        )
        self.conn.execute(
            "INSERT INTO cells(ts, sim, data) VALUES (?, ?, ?)",
            (t_end, "READY", json.dumps([{"pci": 202, "earfcn": 1950}])),
        )

        # Continuous cell: observed every 10 minutes across 22 hours (133 hits)
        for i in range(133):
            self.conn.execute(
                "INSERT INTO cells(ts, sim, data) VALUES (?, ?, ?)",
                (t_start + i * 600, "READY", json.dumps([{"pci": 303, "earfcn": 5180}])),
            )

        # High-density burst: 200 hits inside a single 10-minute bucket -> 1 active bucket
        burst_base = now - 6 * 3600 + 100
        for i in range(200):
            self.conn.execute(
                "INSERT INTO cells(ts, sim, data) VALUES (?, ?, ?)",
                (burst_base + i, "READY", json.dumps([{"pci": 404, "earfcn": 600}])),
            )
        self.conn.commit()

        res = deck_server.lte_truth(24)
        by_key = {(c["pci"], c["earfcn"]): c for c in res["cells"]}

        inter = by_key[(202, 1950)]
        self.assertEqual(inter["n"], 2)
        self.assertEqual(inter["active_buckets"], 2)
        self.assertEqual(len(inter["bucket_runs"]), 2)
        self.assertEqual(inter["bucket_runs"][0][0], inter["bucket_runs"][0][1])
        self.assertEqual(inter["bucket_runs"][1][0], inter["bucket_runs"][1][1])
        self.assertGreaterEqual(inter["bucket_runs"][1][0] - inter["bucket_runs"][0][1], 130)

        cont = by_key[(303, 5180)]
        self.assertEqual(cont["n"], 133)
        self.assertEqual(cont["active_buckets"], 133)
        self.assertEqual(len(cont["bucket_runs"]), 1)
        self.assertEqual(cont["bucket_runs"][0][1] - cont["bucket_runs"][0][0] + 1, 133)

        burst = by_key[(404, 600)]
        self.assertEqual(burst["n"], 200)
        self.assertEqual(burst["active_buckets"], 1)
        self.assertEqual(len(burst["bucket_runs"]), 1)
        self.assertLessEqual(len(burst["bucket_runs"]), 144)

    def test_top_10_cap_ordered_by_observation_count(self):
        now = time.time()
        # Insert 12 distinct (pci, earfcn) carriers with hit counts 1..12
        for idx in range(1, 13):
            for h in range(idx):
                self.conn.execute(
                    "INSERT INTO cells(ts, sim, data) VALUES (?, ?, ?)",
                    (now - 3600 + h * 10, "READY", json.dumps([{"pci": 100 + idx, "earfcn": 900 + idx}])),
                )
        self.conn.commit()

        res = deck_server.lte_truth(24)
        self.assertEqual(res["total_cells"], 12)
        self.assertEqual(len(res["cells"]), 10)
        self.assertEqual([c["n"] for c in res["cells"]], list(range(12, 2, -1)))

    def test_draw_lte_truth_is_strictly_es5(self):
        index_path = os.path.join(DECK_DIR, "index.html")
        with open(index_path, "r", encoding="utf-8") as fh:
            html = fh.read()
        m = re.search(
            r"function _lteTruthErr\(status\)\{.*?function drawLTETruth\(\).*?\.catch\(function\(\)\{if\(!failed\)_lteTruthErr\(0\);\}\);\s*\}",
            html,
            re.DOTALL,
        )
        self.assertIsNotNone(m, "Expected drawLTETruth() in deck/index.html")
        fn_src = m.group(0)
        self.assertIsNone(re.search(r"\b(let|const)\b", fn_src), "ES6 let/const found in drawLTETruth")
        self.assertNotIn("=>", fn_src, "ES6 arrow function found in drawLTETruth")
        self.assertNotIn("`", fn_src, "ES6 template literal found in drawLTETruth")

    def test_paint_lte_truth_replay_clipping_and_live_restore(self):
        index_path = os.path.join(DECK_DIR, "index.html")
        with open(index_path, "r", encoding="utf-8") as fh:
            html = fh.read()
        m = re.search(
            r"var _LTE_TRUTH_DATA=null;\s*function paintLTETruth\(d\).*?function _lteTruthErr\(status\)",
            html,
            re.DOTALL,
        )
        self.assertIsNotNone(m, "Expected paintLTETruth() in deck/index.html")
        fn_src = m.group(0)[: m.group(0).rfind("function _lteTruthErr")]

        now = 1700000000
        win_start = now - 86400
        payload = {
            "hours": 24,
            "bucket_s": 600,
            "bucket_count": 144,
            "window_start": win_start,
            "window_end": now,
            "sim": "READY",
            "mib": {"dl_bw": "20MHz", "phich": "normal"},
            "mib_ts": now - 60,
            "total_cells": 3,
            "cells": [
                {
                    "pci": 303,
                    "earfcn": 5180,
                    "n": 999,
                    "active_buckets": 111,
                    "bucket_runs": [[10, 120]],
                    "first": win_start + 10 * 600,
                    "last": win_start + 120 * 600,
                },
                {
                    "pci": 404,
                    "earfcn": 600,
                    "n": 888,
                    "active_buckets": 21,
                    "bucket_runs": [[80, 100]],
                    "first": win_start + 80 * 600,
                    "last": win_start + 100 * 600,
                },
                {
                    "pci": 505,
                    "earfcn": 1950,
                    "n": 777,
                    "active_buckets": 2,
                    "first": win_start + 20 * 600,
                    "last": win_start + 110 * 600,
                },
            ],
        }
        harness = r"""
var fs = require("fs");
var vm = require("vm");
var input = JSON.parse(fs.readFileSync(0, "utf8"));

function makeCanvas() {
  var ops = [];
  var ctx = {
    fillStyle: "", strokeStyle: "", lineWidth: 1, font: "", textAlign: "left",
    clearRect: function(x, y, w, h) { ops.push({ op: "clearRect", x: x, y: y, w: w, h: h }); },
    fillRect: function(x, y, w, h) { ops.push({ op: "fillRect", x: x, y: y, w: w, h: h, fillStyle: this.fillStyle }); },
    fillText: function(text, x, y) { ops.push({ op: "fillText", text: String(text), x: x, y: y, fillStyle: this.fillStyle, textAlign: this.textAlign }); },
    beginPath: function() { ops.push({ op: "beginPath" }); },
    moveTo: function(x, y) { ops.push({ op: "moveTo", x: x, y: y }); },
    lineTo: function(x, y) { ops.push({ op: "lineTo", x: x, y: y }); },
    stroke: function() { ops.push({ op: "stroke", strokeStyle: this.strokeStyle, lineWidth: this.lineWidth }); }
  };
  return { width: 1782, height: 190, getContext: function() { return ctx; }, _ops: ops, _reset: function() { ops.length = 0; } };
}

var cv = makeCanvas();
var meta = { textContent: "" };
var kv = { innerHTML: "" };
var sandbox = {
  TM: { on: false, t: 0 },
  Date: Date,
  Math: Math,
  esc: function(s) { return String(s == null ? "" : s); },
  $: function(id) {
    if (id === "lteC") return cv;
    if (id === "lteTruthMeta") return meta;
    if (id === "lteTruthKv") return kv;
    return null;
  }
};
vm.runInNewContext(input.fnSrc, sandbox);

function snap() {
  var ops = cv._ops.slice();
  var bars = ops.filter(function(o) { return o.op === "fillRect" && (o.fillStyle === "#2dccd3" || o.fillStyle === "#009CA6"); });
  var masks = ops.filter(function(o) { return o.op === "fillRect" && o.fillStyle === "rgba(30,39,58,0.38)"; });
  var cursors = ops.filter(function(o) { return o.op === "stroke" && o.strokeStyle === "#2dccd3" && o.lineWidth === 2; });
  var texts = ops.filter(function(o) { return o.op === "fillText"; }).map(function(o) { return o.text; });
  return {
    meta: meta.textContent,
    kv: kv.innerHTML,
    barCount: bars.length,
    maxBarRight: bars.length ? Math.max.apply(null, bars.map(function(b) { return b.x + b.w; })) : 0,
    maskCount: masks.length,
    maskX: masks.length ? masks[0].x : null,
    cursorCount: cursors.length,
    texts: texts
  };
}

// 1. Midpoint replay (window_start + 72 * 600)
sandbox.TM.on = true;
sandbox.TM.t = input.payload.window_start + 72 * 600;
cv._reset();
sandbox.paintLTETruth(input.payload);
var mid = snap();

// 2. Out-of-window replay (window_start - 3600)
sandbox.TM.on = true;
sandbox.TM.t = input.payload.window_start - 3600;
cv._reset();
sandbox.paintLTETruth(input.payload);
var before = snap();

// 3. Live restoration
sandbox.TM.on = false;
sandbox.TM.t = 0;
cv._reset();
sandbox.paintLTETruth(input.payload);
var live = snap();

process.stdout.write(JSON.stringify({ mid: mid, before: before, live: live }));
"""
        proc = subprocess.run(
            ["node", "-e", harness],
            input=json.dumps({"fnSrc": fn_src, "payload": payload}),
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"Node harness failed: {proc.stderr}")
        res = json.loads(proc.stdout)

        mid = res["mid"]
        # Carrier 0 clipped run [10, 71] (1 bar), Carrier 1 omitted (0 bars), Carrier 2 only first (1 bar) -> 2 bars total
        self.assertEqual(mid["barCount"], 2)
        self.assertEqual(mid["maskCount"], 1)
        self.assertEqual(mid["cursorCount"], 1)
        self.assertLessEqual(mid["maxBarRight"], mid["maskX"] + 0.5)
        self.assertNotIn("NOW", mid["texts"])
        self.assertIn("END", mid["texts"])
        self.assertIn("REPLAY -720m", mid["meta"])
        self.assertIn("72/144×10M", mid["meta"])
        self.assertIn("SIM live-only", mid["meta"])
        self.assertNotIn("READY", mid["meta"])
        self.assertIn("SIM: <b>live-only</b> · MIB: <b>live-only</b> · MIB_TS <b>live-only</b>", mid["kv"])
        self.assertIn("HITS <b>live-only</b>", mid["kv"])
        self.assertIn("LAST <b>live-only</b>", mid["kv"])
        self.assertIn("BUCKETS <b>62/72 (86%)</b>", mid["kv"])
        self.assertIn("BUCKETS <b>0/72 (0%)</b>", mid["kv"])
        self.assertIn("BUCKETS <b>1/72 (1%)</b>", mid["kv"])
        # Zero leakage of live totals or MIB values
        self.assertNotIn("999", mid["kv"])
        self.assertNotIn("888", mid["kv"])
        self.assertNotIn("777", mid["kv"])
        self.assertNotIn("20MHz", mid["kv"])

        before = res["before"]
        self.assertEqual(before["barCount"], 0)
        self.assertEqual(before["maskCount"], 1)
        self.assertEqual(before["cursorCount"], 0)
        self.assertIn("BEFORE 24H WINDOW", before["meta"])
        self.assertIn("BUCKETS <b>0/0 (0%)</b>", before["kv"])

        live = res["live"]
        # Carrier 0 (1 bar) + Carrier 1 (1 bar) + Carrier 2 (first + last = 2 bars) = 4 bars
        self.assertEqual(live["barCount"], 4)
        self.assertEqual(live["maskCount"], 0)
        self.assertEqual(live["cursorCount"], 0)
        self.assertIn("NOW", live["texts"])
        self.assertIn("SIM READY", live["meta"])
        self.assertIn("HITS <b>999</b>", live["kv"])
        self.assertIn("20MHz", live["kv"])


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestLteTruthCanvasRendering(unittest.TestCase):
    """End-to-end Playwright verification of #lteC discrete bucket rendering."""

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="lte_truth_canvas_")
        cls.db_path = os.path.join(cls.tmpdir, "rf.db")
        cls.conn = _init_lte_db(cls.db_path)

        now = time.time()
        t_start = now - 23 * 3600 + 300
        t_end = now - 1 * 3600 + 300

        # Continuous cell (133 hits): row 0
        for i in range(133):
            cls.conn.execute(
                "INSERT INTO cells(ts, sim, data) VALUES (?, ?, ?)",
                (t_start + i * 600, "READY", json.dumps([{"pci": 303, "earfcn": 5180}])),
            )
        # Multi-band PCI 101 on EARFCN 900 (5 hits): row 1
        for i in range(5):
            cls.conn.execute(
                "INSERT INTO cells(ts, sim, data) VALUES (?, ?, ?)",
                (now - 5 * 3600 + i * 600, "READY", json.dumps([{"pci": 101, "earfcn": 900}])),
            )
        # Multi-band PCI 101 on EARFCN 5110 (3 hits): row 2
        for i in range(3):
            cls.conn.execute(
                "INSERT INTO cells(ts, sim, data) VALUES (?, ?, ?)",
                (now - 10 * 3600 + i * 600, "READY", json.dumps([{"pci": 101, "earfcn": 5110}])),
            )
        # Intermittent cell (2 hits at T-23h and T-1h): row 3
        cls.conn.execute(
            "INSERT INTO cells(ts, sim, data) VALUES (?, ?, ?)",
            (t_start, "READY", json.dumps([{"pci": 202, "earfcn": 1950}])),
        )
        cls.conn.execute(
            "INSERT INTO cells(ts, sim, data) VALUES (?, ?, ?)",
            (t_end, "READY", json.dumps([{"pci": 202, "earfcn": 1950}])),
        )
        # Missing EARFCN cell (1 hit): row 4
        cls.conn.execute(
            "INSERT INTO cells(ts, sim, data) VALUES (?, ?, ?)",
            (now - 2 * 3600 + 300, "READY", json.dumps([{"pci": 101}])),
        )
        cls.conn.execute(
            "INSERT INTO mib(ts, json) VALUES (?, ?)",
            (now - 60, json.dumps({"dl_bw": "20MHz", "phich": "normal"})),
        )
        cls.conn.commit()

        cls._orig_rfdb = deck_server.RFDB
        cls._orig_token = deck_server.AUTH_TOKEN
        cls.token = "lte-truth-canvas-test-token-0123456789"
        deck_server.RFDB = cls.db_path
        deck_server.AUTH_TOKEN = cls.token

        cls.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        cls.port = cls.httpd.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

        cls.pw = sync_playwright().start()
        launch_kwargs = {"headless": True, "args": ["--no-sandbox"]}
        if os.path.exists("/usr/bin/google-chrome"):
            launch_kwargs["executable_path"] = "/usr/bin/google-chrome"
        cls.browser = cls.pw.chromium.launch(**launch_kwargs)

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "browser", None) is not None:
            cls.browser.close()
        if getattr(cls, "pw", None) is not None:
            cls.pw.stop()
        if getattr(cls, "httpd", None) is not None:
            cls.httpd.shutdown()
            cls.httpd.server_close()
        try:
            cls.conn.close()
        except Exception:
            pass
        deck_server.RFDB = cls._orig_rfdb
        deck_server.AUTH_TOKEN = cls._orig_token
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def test_canvas_paints_discrete_buckets_and_leaves_22h_gap_blank(self):
        context = self.browser.new_context(viewport={"width": 1024, "height": 600})
        page = context.new_page()
        page_errors = []
        console_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.on(
            "console",
            lambda msg: console_errors.append(msg.text)
            if msg.type == "error" and "404 (Not Found)" not in msg.text
            else None,
        )

        try:
            page.goto(f"{self.base_url}/?deck_token={self.token}", wait_until="domcontentloaded", timeout=15000)
            page.wait_for_selector("#main", timeout=10000)
            page.evaluate(
                """() => {
                    var boot = document.getElementById('coldBoot');
                    if (boot) boot.style.display = 'none';
                    if (typeof setView === 'function') setView('lte');
                    if (typeof drawLTETruth === 'function') drawLTETruth();
                }"""
            )
            page.wait_for_function(
                "() => { var m = document.getElementById('lteTruthMeta'); return m && m.textContent.indexOf('5 CARRIERS') >= 0; }",
                timeout=10000,
            )

            # Inspect header and ledger text
            meta_txt = page.locator("#lteTruthMeta").inner_text()
            kv_txt = page.locator("#lteTruthKv").inner_text()
            self.assertIn("5 CARRIERS", meta_txt)
            self.assertIn("144×10M", meta_txt)
            self.assertIn("PCI 101 EARFCN 900 HITS 5", kv_txt)
            self.assertIn("PCI 101 EARFCN 5110 HITS 3", kv_txt)
            self.assertIn("PCI 101 EARFCN ? HITS 1", kv_txt)
            self.assertIn("BUCKETS 133/144 (92%)", kv_txt)
            self.assertIn("BUCKETS 2/144 (1%)", kv_txt)

            # Inspect #lteC canvas pixels for row 0 (continuous) and row 3 (intermittent 2-hit)
            pixel_report = page.evaluate(
                """() => {
                    var cv = document.getElementById('lteC');
                    var g = cv.getContext('2d');
                    var W = cv.width, H = cv.height;
                    var nb = 144, labW = 110, plotBottom = H - 26;
                    var rowH = Math.max(8, Math.min(28, Math.floor((plotBottom - 4) / 5)));
                    var colW = Math.max(2, Math.floor((W - labW - 10) / nb));
                    var plotX = labW + 4;
                    function isPainted(rowIdx, bucketIdx) {
                        var x = plotX + bucketIdx * colW + Math.floor(colW / 2);
                        var y = 4 + rowIdx * rowH + Math.floor(rowH / 2);
                        var px = g.getImageData(x, y, 1, 1).data;
                        // Background is #05080f (5, 8, 15); active teal has G > 100 and B > 100
                        return px[1] > 100 && px[2] > 100;
                    }
                    var row0Painted = 0, row3Painted = 0, row3GapPainted = 0;
                    for (var b = 0; b < nb; b++) {
                        if (isPainted(0, b)) row0Painted++;
                        if (isPainted(3, b)) {
                            row3Painted++;
                            if (b >= 10 && b <= 130) row3GapPainted++;
                        }
                    }
                    return {
                        row0Painted: row0Painted,
                        row3Painted: row3Painted,
                        row3GapPainted: row3GapPainted,
                        scrollWidth: document.documentElement.scrollWidth,
                        clientWidth: document.documentElement.clientWidth
                    };
                }"""
            )
            self.assertEqual(pixel_report["row0Painted"], 133)
            self.assertEqual(pixel_report["row3Painted"], 2)
            self.assertEqual(pixel_report["row3GapPainted"], 0)
            self.assertLessEqual(pixel_report["scrollWidth"], pixel_report["clientWidth"])
            self.assertEqual(page_errors, [])
            self.assertEqual(console_errors, [])
        finally:
            context.close()

    def test_tm_scrub_live_close_repaints_lte_canvas_without_extra_fetches(self):
        context = self.browser.new_context(viewport={"width": 1024, "height": 600})
        page = context.new_page()
        page_errors = []
        lte_truth_requests = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.on(
            "request",
            lambda req: lte_truth_requests.append(req.url) if "/api/lte_truth" in req.url else None,
        )

        try:
            page.goto(f"{self.base_url}/?deck_token={self.token}", wait_until="domcontentloaded", timeout=15000)
            page.wait_for_selector("#main", timeout=10000)
            page.evaluate(
                """() => {
                    var boot = document.getElementById('coldBoot');
                    if (boot) boot.style.display = 'none';
                    if (typeof setView === 'function') setView('lte');
                    if (typeof drawLTETruth === 'function') drawLTETruth();
                }"""
            )
            page.wait_for_function(
                "() => { var m = document.getElementById('lteTruthMeta'); return m && m.textContent.indexOf('5 CARRIERS') >= 0; }",
                timeout=10000,
            )
            reqs_before_scrub = len(lte_truth_requests)

            # Scrub Time Machine to -720m (midpoint of 24h window)
            replay_report = page.evaluate(
                """() => {
                    tmSet(720);
                    var cv = document.getElementById('lteC');
                    var g = cv.getContext('2d');
                    var W = cv.width, H = cv.height;
                    var nb = 144, labW = 110, plotBottom = H - 26;
                    var rowH = Math.max(8, Math.min(28, Math.floor((plotBottom - 4) / 5)));
                    var colW = Math.max(2, Math.floor((W - labW - 10) / nb));
                    var plotX = labW + 4;
                    var futureActive = 0, pastActive = 0;
                    for (var b = 0; b < nb; b++) {
                        var x = plotX + b * colW + Math.floor(colW / 2);
                        var y = 4 + Math.floor(rowH / 2);
                        var px = g.getImageData(x, y, 1, 1).data;
                        var active = px[1] > 100 && px[2] > 100;
                        if (b >= 74 && active) futureActive++;
                        if (b < 70 && active) pastActive++;
                    }
                    return {
                        meta: document.getElementById('lteTruthMeta').textContent,
                        kv: document.getElementById('lteTruthKv').innerText,
                        futureActive: futureActive,
                        pastActive: pastActive
                    };
                }"""
            )
            self.assertIn("REPLAY", replay_report["meta"])
            self.assertIn("SIM live-only", replay_report["meta"])
            self.assertIn("HITS live-only", replay_report["kv"])
            self.assertIn("LAST live-only", replay_report["kv"])
            self.assertGreater(replay_report["pastActive"], 50)
            self.assertEqual(replay_report["futureActive"], 0)

            # Return to live via tmLive() and via tmClose(false)
            live_report = page.evaluate(
                """() => {
                    tmLive();
                    var afterLiveMeta = document.getElementById('lteTruthMeta').textContent;
                    tmSet(720);
                    tmClose(false);
                    var afterCloseMeta = document.getElementById('lteTruthMeta').textContent;
                    var afterCloseKv = document.getElementById('lteTruthKv').innerText;
                    return {
                        afterLiveMeta: afterLiveMeta,
                        afterCloseMeta: afterCloseMeta,
                        afterCloseKv: afterCloseKv
                    };
                }"""
            )
            self.assertNotIn("REPLAY", live_report["afterLiveMeta"])
            self.assertNotIn("REPLAY", live_report["afterCloseMeta"])
            self.assertIn("BUCKETS 133/144 (92%)", live_report["afterCloseKv"])
            self.assertEqual(len(lte_truth_requests), reqs_before_scrub)
            self.assertEqual(page_errors, [])
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main()
