#!/usr/bin/env python3
"""Regression tests for chronological RSSI history in /api/contact and drawDW."""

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
from http.server import ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


def _init_test_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS notes (key TEXT PRIMARY KEY, txt TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz TEXT, rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS rssi_hist (key TEXT, ts REAL, v REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS cells (ts REAL, sim TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS gnss (ts REAL, lat REAL, lon REAL, alt REAL, sats INT, cn0 REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS events (ts REAL, src TEXT, kind TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS phy (ts REAL, rssi REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS mib (ts REAL, json TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS sib1 (ts REAL, pci INT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS ring_manifest (path TEXT, size INT, sha TEXT, ts REAL)")
    conn.commit()
    conn.close()


def _extract_draw_dw_source():
    with open(INDEX_HTML, "r", encoding="utf-8") as fh:
        html = fh.read()
    m = re.search(r"function drawDW\(\)\{.*?\nfunction closeDrawer\(\)", html, re.S)
    if not m:
        raise AssertionError("Could not locate function drawDW() in deck/index.html")
    return m.group(0).rsplit("\nfunction closeDrawer()", 1)[0]


class TestContactApiHistoryOrder(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_contact_hist_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_test_db(self.db_path)

        self.token = "test-contact-hist-token-0123456789abcdef"
        self._orig_rfdb = deck_server.RFDB
        self._orig_token = deck_server.AUTH_TOKEN
        deck_server.RFDB = self.db_path
        deck_server.AUTH_TOKEN = self.token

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
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get_json(self, path):
        req = urllib.request.Request(
            self.base_url + path,
            headers={"Authorization": f"Bearer {self.token}"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            return json.loads(resp.read().decode("utf-8"))

    def test_contact_api_returns_ascending_chronological_history(self):
        key = "w:aa:bb:cc:dd:ee:01"
        now = int(time.time())
        samples = [
            (now - 600, -90),
            (now - 400, -76),
            (now - 200, -63),
            (now - 10, -50),
        ]
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("aa:bb:cc:dd:ee:01", "APPROACH-AP", 6, "2437", -50, "WPA2", "Test", now - 600, now - 10),
        )
        # Insert out of order to ensure ORDER BY ts DESC LIMIT 720 + reverse() drives ordering
        for ts, v in [samples[2], samples[0], samples[3], samples[1]]:
            conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", (key, float(ts), float(v)))
        conn.commit()
        conn.close()

        data = self._get_json(f"/api/contact?key={key}")
        hist = data["hist"]
        self.assertEqual(hist, [[ts, float(v)] for ts, v in samples])
        self.assertLess(hist[0][0], hist[-1][0])
        self.assertEqual(hist[0][1], -90.0)
        self.assertEqual(hist[-1][1], -50.0)

    def test_contact_api_more_than_720_samples_returns_newest_720_ascending(self):
        key = "w:11:22:33:44:55:66"
        total = 800
        base_ts = int(time.time()) - total * 5
        conn = sqlite3.connect(self.db_path)
        rows = [(key, float(base_ts + i * 5), float(-95 + (i % 50))) for i in range(total)]
        conn.executemany("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", rows)
        conn.commit()
        conn.close()

        data = self._get_json(f"/api/contact?key={key}")
        hist = data["hist"]
        self.assertEqual(len(hist), 720)

        expected = [[round(ts), v] for _, ts, v in rows[-720:]]
        self.assertEqual(hist, expected)
        # Strictly ascending timestamps, starting at index 80 (not index 0)
        timestamps = [pt[0] for pt in hist]
        self.assertEqual(timestamps, sorted(timestamps))
        self.assertEqual(timestamps[0], base_ts + 80 * 5)
        self.assertEqual(timestamps[-1], base_ts + (total - 1) * 5)

    def test_contact_api_empty_and_single_sample(self):
        empty_data = self._get_json("/api/contact?key=w:00:00:00:00:00:00")
        self.assertEqual(empty_data["hist"], [])

        key = "w:00:00:00:00:00:01"
        ts = int(time.time()) - 15
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", (key, float(ts), -62.0))
        conn.commit()
        conn.close()

        single_data = self._get_json(f"/api/contact?key={key}")
        self.assertEqual(single_data["hist"], [[ts, -62.0]])


class TestDrawDWOrderingAndES5(unittest.TestCase):
    def test_draw_dw_uses_es5_copy_and_sort(self):
        src = _extract_draw_dw_source()
        self.assertIn(".slice().sort(function(a,b){return a[0]-b[0];})", src)
        self.assertNotIn("=>", src)
        self.assertNotRegex(src, r"\b(let|const)\b")
        self.assertNotIn("...", src)

    def test_draw_dw_sorts_unsorted_points_and_labels_latest_sample(self):
        src = _extract_draw_dw_source()
        harness = r"""
const drawDWSource = %s;
let DW = null;
const ops = [];
const mockCtx = {
  fillStyle: "",
  strokeStyle: "",
  font: "",
  fillRect: function(){},
  strokeRect: function(){},
  beginPath: function(){ ops.push(["beginPath"]); },
  moveTo: function(x, y){ ops.push(["moveTo", x, y]); },
  lineTo: function(x, y){ ops.push(["lineTo", x, y]); },
  stroke: function(){ ops.push(["stroke"]); },
  fillText: function(txt, x, y){ ops.push(["fillText", txt, x, y, this.fillStyle]); }
};
const mockCanvas = { getContext: function(){ return mockCtx; } };
function $(id){ return id === "dwC" ? mockCanvas : null; }
const NOW_S = 1700001000;
function ago(ts){ return Math.max(0, Math.round(NOW_S - ts)) + "s"; }

eval(drawDWSource);

// 1. Descending / unsorted approaching emitter (-90 oldest -> -50 newest)
const original = [
  [NOW_S - 10, -50],
  [NOW_S - 600, -90],
  [NOW_S - 300, -70]
];
const snapshot = JSON.parse(JSON.stringify(original));
DW = { hist: original };
ops.length = 0;
drawDW();
const plotOps = ops.slice();
const mutated = JSON.stringify(DW.hist) !== JSON.stringify(snapshot);

// 2. Empty history
DW = { hist: [] };
ops.length = 0;
drawDW();
const emptyOps = ops.slice();

// 3. Single-sample history
DW = { hist: [[NOW_S - 5, -65]] };
ops.length = 0;
drawDW();
const singleOps = ops.slice();

console.log(JSON.stringify({ plotOps, mutated, emptyOps, singleOps }));
""" % json.dumps(src)

        proc = subprocess.run(
            ["node", "-e", harness],
            capture_output=True,
            text=True,
            check=True,
        )
        res = json.loads(proc.stdout)

        # DW.hist must not be mutated in-place
        self.assertFalse(res["mutated"], "drawDW must sort a copy without mutating DW.hist")

        # Line path must go from oldest (-90 dBm -> lower on canvas = larger y) to newest (-50 dBm -> higher on canvas = smaller y)
        path_pts = [op for op in res["plotOps"] if op[0] in ("moveTo", "lineTo")]
        self.assertEqual(len(path_pts), 3)
        self.assertEqual(path_pts[0][0], "moveTo")
        self.assertAlmostEqual(path_pts[0][1], 20.0)
        self.assertAlmostEqual(path_pts[-1][1], 840.0)
        # py(oldest -90) > py(mid -70) > py(newest -50) => upward slope on canvas
        self.assertGreater(path_pts[0][2], path_pts[1][2])
        self.assertGreater(path_pts[1][2], path_pts[2][2])

        # Cyan top-right label must display the latest sample (-50 dBm 10s ago), not -90 dBm 600s ago
        cyan_labels = [op for op in res["plotOps"] if op[0] == "fillText" and op[4] == "#00FFCC"]
        self.assertEqual(len(cyan_labels), 1)
        self.assertEqual(cyan_labels[0][1], "-50 dBm 10s ago")

        # Empty and single-sample histories must render the collecting placeholder
        for label, case_ops in (("empty", res["emptyOps"]), ("single", res["singleOps"])):
            texts = [op[1] for op in case_ops if op[0] == "fillText"]
            self.assertIn("NO HISTORY YET - COLLECTING", texts, f"{label} history should show placeholder")


if __name__ == "__main__":
    unittest.main()
