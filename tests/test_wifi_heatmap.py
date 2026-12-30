#!/usr/bin/env python3
"""Regression tests for Wi-Fi heatmap SQL join normalization and 5 GHz canvas rendering."""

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
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402

DUAL_BAND_36_CHANNELS = [
    1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11,
    36, 40, 44, 48, 52, 56, 60, 64,
    100, 104, 108, 112, 116, 120, 124, 128, 132, 136, 140, 144,
    149, 153, 157, 161, 165,
]


def _init_wifi_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS wifi(
            bssid TEXT, ssid TEXT, chan INTEGER, mhz INTEGER, rssi INTEGER,
            cipher TEXT, vendor TEXT, first REAL, last REAL,
            node_id TEXT NOT NULL DEFAULT 'local',
            PRIMARY KEY(node_id, bssid)
        );
        CREATE TABLE IF NOT EXISTS rssi_hist(
            key TEXT, ts REAL, v REAL,
            node_id TEXT NOT NULL DEFAULT 'local'
        );
        CREATE INDEX IF NOT EXISTS idx_rssi_hist_ts ON rssi_hist(ts);
        CREATE INDEX IF NOT EXISTS idx_rssi_hist_key_ts ON rssi_hist(key, ts);
        CREATE INDEX IF NOT EXISTS idx_wifi_last ON wifi(last);
        """
    )
    conn.commit()
    return conn


def _extract_draw_heat():
    index_path = os.path.join(DECK_DIR, "index.html")
    with open(index_path, "r", encoding="utf-8") as fh:
        html = fh.read()
    m = re.search(
        r"var _HEAT_DATA=null;\s*function paintHeat\(d\).*?function _heatErr\(status\).*?function drawHeat\(\).*?\.catch\(function\(\)\{if\(!failed\)_heatErr\(0\);\}\);\s*\}",
        html,
        re.DOTALL,
    )
    if not m:
        raise AssertionError("Expected paintHeat() and drawHeat() in deck/index.html")
    return m.group(0)


def _run_draw_heat_in_node(payloads):
    """Run extracted drawHeat() sequentially over a list of /api/heat payloads in Node.js."""
    fn_src = _extract_draw_heat()
    harness = r"""
var fs = require("fs");
var vm = require("vm");
var input = JSON.parse(fs.readFileSync(0, "utf8"));

function makeCanvas() {
  var ops = [];
  var ctx = {
    fillStyle: "",
    strokeStyle: "",
    lineWidth: 1,
    font: "",
    textAlign: "left",
    clearRect: function(x, y, w, h) {
      ops.push({ op: "clearRect", x: x, y: y, w: w, h: h });
    },
    fillRect: function(x, y, w, h) {
      ops.push({ op: "fillRect", x: x, y: y, w: w, h: h, fillStyle: this.fillStyle });
    },
    fillText: function(text, x, y) {
      ops.push({
        op: "fillText",
        text: String(text),
        x: x,
        y: y,
        fillStyle: this.fillStyle,
        textAlign: this.textAlign,
        font: this.font
      });
    },
    beginPath: function() {
      ops.push({ op: "beginPath" });
    },
    moveTo: function(x, y) {
      ops.push({ op: "moveTo", x: x, y: y });
    },
    lineTo: function(x, y) {
      ops.push({ op: "lineTo", x: x, y: y });
    },
    stroke: function() {
      ops.push({ op: "stroke", strokeStyle: this.strokeStyle, lineWidth: this.lineWidth });
    }
  };
  var cv = {
    width: 1818,
    height: 240,
    getContext: function() { return ctx; },
    _ops: ops,
    _resetOps: function() { ops.length = 0; }
  };
  return cv;
}

var cv = makeCanvas();
var heatMeta = { textContent: "" };
var currentPayload = null;

var sandbox = {
  _LAST_FETCH: {},
  Date: Date,
  Math: Math,
  $: function(id) {
    if (id === "heatC") return cv;
    if (id === "heatMeta") return heatMeta;
    return null;
  },
  fetch: function(url) {
    return Promise.resolve({
      ok: true,
      status: 200,
      json: function() { return Promise.resolve(currentPayload); }
    });
  }
};

vm.runInNewContext(input.fnSrc, sandbox);

(function runAll() {
  var results = [];
  var chain = Promise.resolve();
  input.payloads.forEach(function(pl) {
    chain = chain.then(function() {
      cv._resetOps();
      currentPayload = pl;
      sandbox.drawHeat();
      return new Promise(function(resolve) { setImmediate(resolve); });
    }).then(function() {
      results.push({
        width: cv.width,
        height: cv.height,
        meta: heatMeta.textContent,
        ops: cv._ops.slice()
      });
    });
  });
  chain.then(function() {
    process.stdout.write(JSON.stringify(results));
  }).catch(function(err) {
    process.stderr.write(String(err && err.stack || err));
    process.exit(1);
  });
})();
"""
    proc = subprocess.run(
        ["node", "-e", harness],
        input=json.dumps({"fnSrc": fn_src, "payloads": payloads}),
        text=True,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"Node harness failed (rc={proc.returncode}): {proc.stderr}")
    return json.loads(proc.stdout)


class TestWifiHeatmapBackend(unittest.TestCase):
    """Backend SQL join, prefix filtering, case deduplication, and index usage tests."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="wifi_heatmap_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.conn = _init_wifi_db(self.db_path)
        self._orig_rfdb = deck_server.RFDB
        deck_server.RFDB = self.db_path

    def tearDown(self):
        try:
            self.conn.close()
        except Exception:
            pass
        deck_server.RFDB = self._orig_rfdb
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_mixed_case_bssid_join_and_bucket_deduplication(self):
        now = time.time()
        ts_in_bucket = now - 450  # center of a 300s bucket (150s from either boundary)
        # Uppercase BSSID in wifi table, lowercase and mixed-case keys in rssi_hist
        self.conn.execute(
            "INSERT INTO wifi(bssid, ssid, chan, mhz, rssi, first, last) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("AA:BB:CC:DD:EE:01", "Corp5G", 149, 5745, -55, now - 3600, now),
        )
        # Lowercase BSSID in wifi table, uppercase key in rssi_hist
        self.conn.execute(
            "INSERT INTO wifi(bssid, ssid, chan, mhz, rssi, first, last) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("11:22:33:44:55:aa", "Lab24", 6, 2437, -62, now - 3600, now),
        )
        # Two mixed-case records for the same BSSID in the same 5-minute bucket -> must count as 1
        self.conn.execute(
            "INSERT INTO rssi_hist(key, ts, v) VALUES (?, ?, ?)",
            ("w:aa:bb:cc:dd:ee:01", ts_in_bucket, -55),
        )
        self.conn.execute(
            "INSERT INTO rssi_hist(key, ts, v) VALUES (?, ?, ?)",
            ("w:Aa:Bb:Cc:Dd:Ee:01", ts_in_bucket + 10, -54),
        )
        # Distinct BSSID on channel 6 with uppercase key
        self.conn.execute(
            "INSERT INTO rssi_hist(key, ts, v) VALUES (?, ?, ?)",
            ("w:11:22:33:44:55:AA", ts_in_bucket, -62),
        )
        self.conn.commit()

        res = deck_server.heat(hours=6, bucket=300)
        self.assertEqual(res["chans"], [6, 149])
        self.assertEqual(max(res["grid"][149]), 1)
        self.assertEqual(sum(res["grid"][149]), 1)
        self.assertEqual(max(res["grid"][6]), 1)
        self.assertEqual(sum(res["grid"][6]), 1)

    def test_non_wifi_prefix_keys_are_excluded(self):
        now = time.time()
        ts_recent = now - 300
        self.conn.execute(
            "INSERT INTO wifi(bssid, ssid, chan, mhz, rssi, first, last) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("DE:AD:BE:EF:00:01", "TargetAP", 11, 2462, -60, now - 3600, now),
        )
        # Non-Wi-Fi BLE ('b:') and other ('c:') keys sharing the same suffix must be ignored
        self.conn.execute(
            "INSERT INTO rssi_hist(key, ts, v) VALUES (?, ?, ?)",
            ("b:DE:AD:BE:EF:00:01", ts_recent, -70),
        )
        self.conn.execute(
            "INSERT INTO rssi_hist(key, ts, v) VALUES (?, ?, ?)",
            ("b:de:ad:be:ef:00:01", ts_recent + 5, -71),
        )
        self.conn.execute(
            "INSERT INTO rssi_hist(key, ts, v) VALUES (?, ?, ?)",
            ("c:DE:AD:BE:EF:00:01", ts_recent + 10, -72),
        )
        self.conn.commit()

        res = deck_server.heat(hours=6, bucket=300)
        self.assertEqual(res["chans"], [])
        self.assertEqual(res["grid"], {})

    def test_query_plan_uses_idx_rssi_hist_ts(self):
        t0 = time.time() - 21600
        for has_node, nid in ((True, None), (True, "scout"), (False, None)):
            sql, params = deck_server._heat_query_spec(t0, 300, 72, has_node=has_node, node_id=nid)
            plan_rows = self.conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
            plan_text = " ".join(str(row[-1]) for row in plan_rows)
            self.assertIn(
                "idx_rssi_hist_ts",
                plan_text,
                f"Expected idx_rssi_hist_ts in query plan for has_node={has_node}, node_id={nid}: {plan_text}",
            )

    def test_multi_node_channel_disagreement_emits_zero_phantom_buckets(self):
        now = time.time()
        ts_bkt_a = now - 450
        ts_bkt_b = now - 1050
        # Node A (tb-x704v) sees BSSID on ch 6; Node B (scout) recorded same BSSID on ch 165
        self.conn.execute(
            "INSERT INTO wifi(bssid, ssid, chan, mhz, rssi, first, last, node_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("AA:BB:CC:DD:EE:10", "SharedAP", 6, 2437, -55, now - 3600, now, "tb-x704v"),
        )
        self.conn.execute(
            "INSERT INTO wifi(bssid, ssid, chan, mhz, rssi, first, last, node_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("aa:bb:cc:dd:ee:10", "SharedAP", 165, 5825, -60, now - 7200, now - 3600, "scout"),
        )
        # Another BSSID seen by BOTH nodes on ch 36 in the same bucket -> must count as 1, not 2
        self.conn.execute(
            "INSERT INTO wifi(bssid, ssid, chan, mhz, rssi, first, last, node_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("AA:BB:CC:DD:EE:20", "Common5G", 36, 5180, -58, now - 3600, now, "tb-x704v"),
        )
        self.conn.execute(
            "INSERT INTO wifi(bssid, ssid, chan, mhz, rssi, first, last, node_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("AA:BB:CC:DD:EE:20", "Common5G", 36, 5180, -61, now - 3600, now, "scout"),
        )
        # Only tb-x704v has recent rssi_hist for SharedAP -> ch 165 must have ZERO phantom buckets
        self.conn.execute(
            "INSERT INTO rssi_hist(key, ts, v, node_id) VALUES (?, ?, ?, ?)",
            ("w:aa:bb:cc:dd:ee:10", ts_bkt_a, -55, "tb-x704v"),
        )
        self.conn.execute(
            "INSERT INTO rssi_hist(key, ts, v, node_id) VALUES (?, ?, ?, ?)",
            ("w:AA:BB:CC:DD:EE:10", ts_bkt_a + 15, -56, "tb-x704v"),
        )
        # Both nodes observe Common5G on ch 36 in the same bucket
        self.conn.execute(
            "INSERT INTO rssi_hist(key, ts, v, node_id) VALUES (?, ?, ?, ?)",
            ("w:aa:bb:cc:dd:ee:20", ts_bkt_b, -58, "tb-x704v"),
        )
        self.conn.execute(
            "INSERT INTO rssi_hist(key, ts, v, node_id) VALUES (?, ?, ?, ?)",
            ("w:AA:BB:CC:DD:EE:20", ts_bkt_b + 5, -61, "scout"),
        )
        self.conn.commit()

        res_all = deck_server.heat(hours=6, bucket=300)
        self.assertEqual(res_all["chans"], [6, 36])
        self.assertNotIn(165, res_all["grid"])
        self.assertEqual(sum(res_all["grid"][6]), 1)
        self.assertEqual(max(res_all["grid"][36]), 1)
        self.assertEqual(sum(res_all["grid"][36]), 1)

        # Filtering by node_id isolates each node's observations
        res_local = deck_server.heat(hours=6, bucket=300, node_id="tb-x704v")
        self.assertEqual(res_local["chans"], [6, 36])
        self.assertEqual(sum(res_local["grid"][6]), 1)
        self.assertEqual(sum(res_local["grid"][36]), 1)

        res_scout = deck_server.heat(hours=6, bucket=300, node_id="scout")
        self.assertEqual(res_scout["chans"], [36])
        self.assertEqual(sum(res_scout["grid"][36]), 1)

    def test_null_chan_excluded_and_future_ts_clamped(self):
        now = time.time()
        self.conn.execute(
            "INSERT INTO wifi(bssid, ssid, chan, mhz, rssi, first, last, node_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("AA:BB:CC:DD:EE:30", "NullChanAP", None, None, -70, now - 600, now, "local"),
        )
        self.conn.execute(
            "INSERT INTO wifi(bssid, ssid, chan, mhz, rssi, first, last, node_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("AA:BB:CC:DD:EE:31", "FutureAP", 11, 2462, -55, now - 600, now, "local"),
        )
        self.conn.execute(
            "INSERT INTO rssi_hist(key, ts, v, node_id) VALUES (?, ?, ?, ?)",
            ("w:aa:bb:cc:dd:ee:30", now - 100, -70, "local"),
        )
        # Timestamp slightly ahead of now must clamp into the final bucket (nb - 1)
        self.conn.execute(
            "INSERT INTO rssi_hist(key, ts, v, node_id) VALUES (?, ?, ?, ?)",
            ("w:aa:bb:cc:dd:ee:31", now + 600, -55, "local"),
        )
        self.conn.commit()

        res = deck_server.heat(hours=6, bucket=300)
        self.assertEqual(res["chans"], [11])
        self.assertEqual(res["grid"][11][-1], 1)
        self.assertEqual(sum(res["grid"][11]), 1)

    def test_legacy_schema_without_node_id_fallback(self):
        legacy_db = os.path.join(self.tmpdir, "legacy_rf.db")
        lconn = sqlite3.connect(legacy_db)
        try:
            lconn.executescript(
                """
                CREATE TABLE wifi(
                    bssid TEXT PRIMARY KEY, ssid TEXT, chan INTEGER, mhz INTEGER, rssi INTEGER,
                    cipher TEXT, vendor TEXT, first REAL, last REAL
                );
                CREATE TABLE rssi_hist(key TEXT, ts REAL, v REAL);
                CREATE INDEX idx_rssi_hist_ts ON rssi_hist(ts);
                """
            )
            now = time.time()
            # Two mixed-case rows for the same BSSID: newer row (ch 44) must win over older (ch 1)
            lconn.execute(
                "INSERT INTO wifi(bssid, ssid, chan, mhz, rssi, first, last) VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("aa:bb:cc:dd:ee:99", "LegacyAP", 1, 2412, -65, now - 7200, now - 1000),
            )
            lconn.execute(
                "INSERT INTO wifi(bssid, ssid, chan, mhz, rssi, first, last) VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("AA:BB:CC:DD:EE:99", "LegacyAP", 44, 5220, -55, now - 7200, now - 10),
            )
            lconn.execute(
                "INSERT INTO rssi_hist(key, ts, v) VALUES (?, ?, ?)",
                ("w:Aa:Bb:Cc:Dd:Ee:99", now - 450, -55),
            )
            lconn.commit()
        finally:
            lconn.close()

        deck_server.RFDB = legacy_db
        with mock.patch.object(deck_server, "get_local_node_id", return_value="tb-x704v"):
            res_all = deck_server.heat(hours=6, bucket=300)
            self.assertEqual(res_all["chans"], [44])
            self.assertEqual(sum(res_all["grid"][44]), 1)

            res_local = deck_server.heat(hours=6, bucket=300, node_id="tb-x704v")
            self.assertEqual(res_local["chans"], [44])
            self.assertEqual(sum(res_local["grid"][44]), 1)

            res_other = deck_server.heat(hours=6, bucket=300, node_id="scout")
            self.assertEqual(res_other["chans"], [])
            self.assertEqual(res_other["grid"], {})

    def test_dual_band_36_channels_returned_sorted(self):
        now = time.time()
        ts_recent = now - 600
        for idx, ch in enumerate(DUAL_BAND_36_CHANNELS):
            bssid = f"AA:BB:CC:00:{idx:02X}:01"
            self.conn.execute(
                "INSERT INTO wifi(bssid, ssid, chan, mhz, rssi, first, last) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (bssid, f"AP-{ch}", ch, 2412 if ch <= 14 else 5000 + ch * 5, -60, now - 3600, now),
            )
            self.conn.execute(
                "INSERT INTO rssi_hist(key, ts, v) VALUES (?, ?, ?)",
                ("w:" + bssid.lower(), ts_recent, -60),
            )
        self.conn.commit()

        res = deck_server.heat(hours=6, bucket=300)
        self.assertEqual(set(res.keys()), {"ts", "t0", "bucket", "chans", "grid"})
        self.assertEqual(res["chans"], DUAL_BAND_36_CHANNELS)
        self.assertEqual(len(res["grid"]), 36)
        for ch in DUAL_BAND_36_CHANNELS:
            self.assertEqual(len(res["grid"][ch]), 72)
            self.assertEqual(sum(res["grid"][ch]), 1)


class TestWifiHeatmapHttpApi(unittest.TestCase):
    """HTTP route tests for /api/heat ?node_id= filtering and validation."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="wifi_heatmap_http_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.conn = _init_wifi_db(self.db_path)
        now = time.time()
        self.conn.execute(
            "INSERT INTO wifi(bssid, ssid, chan, mhz, rssi, first, last, node_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("AA:BB:CC:DD:EE:01", "NodeA", 6, 2437, -55, now - 3600, now, "tb-x704v"),
        )
        self.conn.execute(
            "INSERT INTO wifi(bssid, ssid, chan, mhz, rssi, first, last, node_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("AA:BB:CC:DD:EE:01", "NodeB", 165, 5825, -60, now - 3600, now, "scout"),
        )
        self.conn.execute(
            "INSERT INTO rssi_hist(key, ts, v, node_id) VALUES (?, ?, ?, ?)",
            ("w:aa:bb:cc:dd:ee:01", now - 450, -55, "tb-x704v"),
        )
        self.conn.execute(
            "INSERT INTO rssi_hist(key, ts, v, node_id) VALUES (?, ?, ?, ?)",
            ("w:aa:bb:cc:dd:ee:01", now - 450, -60, "scout"),
        )
        self.conn.commit()

        self._orig_rfdb = deck_server.RFDB
        self._orig_token = deck_server.AUTH_TOKEN
        self.token = "test-heat-token"
        deck_server.RFDB = self.db_path
        deck_server.AUTH_TOKEN = self.token

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        try:
            self.conn.close()
        except Exception:
            pass
        deck_server.RFDB = self._orig_rfdb
        deck_server.AUTH_TOKEN = self._orig_token
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get(self, path):
        url = f"http://127.0.0.1:{self.port}{path}"
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {self.token}"})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_api_heat_node_id_filtering_and_validation(self):
        status, body_all = self._get("/api/heat")
        self.assertEqual(status, 200)
        self.assertEqual(body_all["chans"], [6, 165])

        status, body_empty_param = self._get("/api/heat?node_id=")
        self.assertEqual(status, 200)
        self.assertEqual(body_empty_param["chans"], [6, 165])

        status, body_local = self._get("/api/heat?node_id=tb-x704v")
        self.assertEqual(status, 200)
        self.assertEqual(body_local["chans"], [6])
        self.assertNotIn("165", body_local["grid"])

        status, body_scout = self._get("/api/heat?node_id=scout")
        self.assertEqual(status, 200)
        self.assertEqual(body_scout["chans"], [165])
        self.assertNotIn("6", body_scout["grid"])

        status, body_bad = self._get("/api/heat?node_id=../etc")
        self.assertEqual(status, 400)
        self.assertEqual(body_bad, {"ok": False, "err": "invalid_node_id"})


class TestWifiHeatmapCanvasRendering(unittest.TestCase):
    """Node.js canvas regression tests for drawHeat() in deck/index.html."""

    def test_36_channel_dual_band_renders_all_rows_and_time_axis(self):
        now = 1700000000
        t0 = now - 6 * 3600
        grid = {}
        for idx, ch in enumerate(DUAL_BAND_36_CHANNELS):
            buckets = [0] * 72
            buckets[idx % 72] = 5 if ch == 165 else 2
            grid[str(ch)] = buckets

        payload = {
            "ts": now,
            "t0": t0,
            "bucket": 300,
            "chans": DUAL_BAND_36_CHANNELS,
            "grid": grid,
        }
        [res] = _run_draw_heat_in_node([payload])

        self.assertGreater(res["height"], 240)
        self.assertLessEqual(res["height"], 720)

        text_ops = [op for op in res["ops"] if op["op"] == "fillText"]
        ch_labels = [op["text"] for op in text_ops if op["text"].startswith("CH ")]
        self.assertEqual(ch_labels, [f"CH {ch}" for ch in DUAL_BAND_36_CHANNELS])

        # Verify upper 5 GHz channels (140..165) are drawn above plotBottom
        plot_bottom = res["height"] - 26
        bar_ops = [
            op for op in res["ops"]
            if op["op"] == "fillRect" and op["fillStyle"].startswith("rgb(")
        ]
        self.assertEqual(len(bar_ops), 36)
        for bar in bar_ops:
            self.assertLessEqual(bar["y"] + bar["h"], plot_bottom)

        # Verify horizontal time-axis ticks (-6H, -3H, NOW) drawn below plotBottom
        tick_ops = {op["text"]: op for op in text_ops if not op["text"].startswith("CH ")}
        self.assertEqual(set(tick_ops.keys()), {"-6H", "-3H", "NOW"})
        for lbl, op in tick_ops.items():
            self.assertGreater(op["y"], plot_bottom, f"Tick {lbl} should sit below plotBottom")

        self.assertEqual(res["meta"], "6H · 36 CH · 72 BUCKETS · PEAK 5 CONTACTS/BUCKET")

    def test_capped_dataset_computes_peak_from_visible_rows_only(self):
        now = 1700000000
        t0 = now - 6 * 3600
        chans = list(range(1, 96))  # 95 channels -> exceeds 720px cap (86 rows at 8px)
        grid = {}
        for idx, ch in enumerate(chans):
            buckets = [0] * 72
            # Visible rows (0..85) have peak 3; dropped rows (86..94) have huge peak 50
            buckets[10] = 3 if idx < 86 else 50
            grid[str(ch)] = buckets

        payload = {
            "ts": now,
            "t0": t0,
            "bucket": 300,
            "chans": chans,
            "grid": grid,
        }
        [res] = _run_draw_heat_in_node([payload])

        self.assertEqual(res["height"], 720)
        text_ops = [op for op in res["ops"] if op["op"] == "fillText"]
        ch_labels = [op["text"] for op in text_ops if op["text"].startswith("CH ")]
        self.assertEqual(len(ch_labels), 86)

        # Peak must be 3 (not 50), so visible count-3 bars render at full hot peak color rgb(226,27,121)
        self.assertEqual(res["meta"], "6H · 86/95 CH · 72 BUCKETS · PEAK 3 CONTACTS/BUCKET")
        bar_ops = [
            op for op in res["ops"]
            if op["op"] == "fillRect" and op["fillStyle"].startswith("rgb(")
        ]
        self.assertEqual(len(bar_ops), 86)
        self.assertTrue(all(op["fillStyle"] == "rgb(226,27,121)" for op in bar_ops))

    def test_empty_state_resets_height_and_shows_no_channel_data(self):
        now = 1700000000
        t0 = now - 6 * 3600
        grid = {str(ch): [1] + [0] * 71 for ch in DUAL_BAND_36_CHANNELS}
        full_payload = {
            "ts": now,
            "t0": t0,
            "bucket": 300,
            "chans": DUAL_BAND_36_CHANNELS,
            "grid": grid,
        }
        empty_payload = {
            "ts": now,
            "t0": t0,
            "bucket": 300,
            "chans": [],
            "grid": {},
        }
        res_full, res_empty = _run_draw_heat_in_node([full_payload, empty_payload])

        self.assertGreater(res_full["height"], 240)
        self.assertEqual(res_empty["height"], 240)
        self.assertEqual(res_empty["meta"], "NO CHANNEL DATA")
        text_ops = [op for op in res_empty["ops"] if op["op"] == "fillText"]
        self.assertEqual(text_ops, [])

    def test_draw_heat_is_strictly_chrome_56_es5(self):
        fn_src = _extract_draw_heat()
        self.assertIsNone(re.search(r"\b(let|const)\b", fn_src), "ES6 let/const found in drawHeat")
        self.assertNotIn("=>", fn_src, "ES6 arrow function found in drawHeat")
        self.assertNotIn("`", fn_src, "ES6 template literal found in drawHeat")
        self.assertNotIn("...", fn_src, "ES6 spread/rest found in drawHeat")
        self.assertNotIn("?.", fn_src, "Optional chaining found in drawHeat")
        self.assertNotIn("??", fn_src, "Nullish coalescing found in drawHeat")
        self.assertNotIn("Number.isFinite", fn_src, "Number.isFinite found in drawHeat")

        # Confirm valid JS syntax via Node
        proc = subprocess.run(
            ["node", "--check"],
            input=fn_src,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"node --check failed: {proc.stderr}")

    def test_replay_midpoint_out_of_window_and_live_restore(self):
        fn_src = _extract_draw_heat()
        now = 1700000000
        t0 = now - 6 * 3600
        # Buckets 0..35 have peak 2; buckets 36..71 have peak 40
        ch6 = [2 if b < 36 else 40 for b in range(72)]
        ch36 = [1 if b < 36 else 25 for b in range(72)]
        payload = {
            "ts": now,
            "t0": t0,
            "bucket": 300,
            "chans": [6, 36],
            "grid": {"6": ch6, "36": ch36},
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
  return { width: 1818, height: 240, getContext: function() { return ctx; }, _ops: ops, _reset: function() { ops.length = 0; } };
}

var cv = makeCanvas();
var heatMeta = { textContent: "" };
var sandbox = {
  _LAST_FETCH: {},
  TM: { on: false, t: 0 },
  Date: Date,
  Math: Math,
  $: function(id) {
    if (id === "heatC") return cv;
    if (id === "heatMeta") return heatMeta;
    return null;
  },
  fetch: function() { return Promise.resolve({ ok: true, status: 200, json: function() { return Promise.resolve(input.payload); } }); }
};
vm.runInNewContext(input.fnSrc, sandbox);

function snap() {
  var ops = cv._ops.slice();
  var cells = ops.filter(function(o) { return o.op === "fillRect" && o.fillStyle.indexOf("rgb(") === 0; });
  var masks = ops.filter(function(o) { return o.op === "fillRect" && o.fillStyle === "rgba(30,39,58,0.38)"; });
  var cursors = ops.filter(function(o) { return o.op === "stroke" && o.strokeStyle === "#2dccd3" && o.lineWidth === 2; });
  var texts = ops.filter(function(o) { return o.op === "fillText"; }).map(function(o) { return o.text; });
  return {
    meta: heatMeta.textContent,
    cellCount: cells.length,
    maxCellX: cells.length ? Math.max.apply(null, cells.map(function(c) { return c.x + c.w; })) : 0,
    hotPeakCells: cells.filter(function(c) { return c.fillStyle === "rgb(226,27,121)"; }).length,
    maskCount: masks.length,
    maskRect: masks.length ? masks[0] : null,
    cursorCount: cursors.length,
    texts: texts
  };
}

// 1. Replay at exact midpoint (t0 + 36 * 300)
sandbox.TM.on = true;
sandbox.TM.t = input.payload.t0 + 36 * 300;
cv._reset();
sandbox.paintHeat(input.payload);
var mid = snap();

// 2. Replay before 6h window (t0 - 3600)
sandbox.TM.on = true;
sandbox.TM.t = input.payload.t0 - 3600;
cv._reset();
sandbox.paintHeat(input.payload);
var before = snap();

// 3. Return to live mode
sandbox.TM.on = false;
sandbox.TM.t = 0;
cv._reset();
sandbox.paintHeat(input.payload);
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

        # Midpoint replay: 36 past buckets * 2 channels = 72 cells, zero future cells
        mid = res["mid"]
        self.assertEqual(mid["cellCount"], 72)
        self.assertEqual(mid["hotPeakCells"], 36)  # ch6 past peak=2 gets full hot rgb(226,27,121)
        self.assertEqual(mid["maskCount"], 1)
        self.assertEqual(mid["cursorCount"], 1)
        self.assertLessEqual(mid["maxCellX"], mid["maskRect"]["x"] + 0.5)
        self.assertNotIn("NOW", mid["texts"])
        self.assertIn("END", mid["texts"])
        self.assertIn("REPLAY -180m", mid["meta"])
        self.assertIn("36/72 BUCKETS", mid["meta"])
        self.assertIn("PEAK 2 CONTACTS/BUCKET", mid["meta"])

        # Before 6h window: zero cells, full-plot future mask, out-of-window meta
        before = res["before"]
        self.assertEqual(before["cellCount"], 0)
        self.assertEqual(before["maskCount"], 1)
        self.assertEqual(before["cursorCount"], 0)
        self.assertNotIn("NOW", before["texts"])
        self.assertIn("BEFORE 6H HEATMAP WINDOW", before["meta"])
        self.assertIn("0/72 BUCKETS", before["meta"])

        # Live restoration: all 144 cells, peak 40, NOW tick restored
        live = res["live"]
        self.assertEqual(live["cellCount"], 144)
        self.assertEqual(live["maskCount"], 0)
        self.assertEqual(live["cursorCount"], 0)
        self.assertIn("NOW", live["texts"])
        self.assertEqual(live["meta"], "6H · 2 CH · 72 BUCKETS · PEAK 40 CONTACTS/BUCKET")


if __name__ == "__main__":
    unittest.main()
