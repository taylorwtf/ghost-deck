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

    def test_stepped_bar_heights_peak_caps_and_min_height_floor(self):
        now = 1700000000
        t0 = now - 6 * 3600
        # 4 channels -> rowH=24, barH=20 -> steps 1,2,3,4 produce heights 5,10,15,20
        grid = {
            "1": [1] + [0] * 71,  # 1/8 = 0.125 -> step 1 -> 5px
            "6": [2] + [0] * 71,  # 2/8 = 0.25  -> step 2 -> 10px
            "11": [4] + [0] * 71,  # 4/8 = 0.50  -> step 3 -> 15px
            "36": [8] + [0] * 71,  # 8/8 = 1.00  -> step 4 -> 20px + white peak cap
        }
        payload = {
            "ts": now,
            "t0": t0,
            "bucket": 300,
            "chans": [1, 6, 11, 36],
            "grid": grid,
        }
        [res] = _run_draw_heat_in_node([payload])

        bar_ops = [
            op for op in res["ops"]
            if op["op"] == "fillRect" and op["fillStyle"].startswith("rgb(")
        ]
        self.assertEqual(len(bar_ops), 4)
        heights = [op["h"] for op in bar_ops]
        self.assertEqual(heights, [5, 10, 15, 20])
        # Verify each bar is anchored to the bottom baseline of its row (y + 2 + barH)
        for idx, bar in enumerate(bar_ops):
            expected_bottom = 4 + idx * 24 + 2 + 20
            self.assertEqual(bar["y"] + bar["h"], expected_bottom)

        # Verify 1px white peak cap appears ONLY on the peak cell (CH 36, bucket 0)
        cap_ops = [
            op for op in res["ops"]
            if op["op"] == "fillRect" and op["fillStyle"] == "#ffffff"
        ]
        self.assertEqual(len(cap_ops), 1)
        self.assertEqual(cap_ops[0]["h"], 1)
        self.assertEqual(cap_ops[0]["y"], bar_ops[3]["y"])
        self.assertEqual(cap_ops[0]["x"], bar_ops[3]["x"])
        self.assertEqual(cap_ops[0]["w"], bar_ops[3]["w"])

        # Verify minimum 2px bar height floor on 86-channel capped dataset (rowH=8, barH=4)
        chans_90 = list(range(1, 91))
        grid_90 = {}
        for idx, ch in enumerate(chans_90):
            buckets = [0] * 72
            buckets[0] = 8 if idx == 0 else 1  # step 4 vs step 1
            grid_90[str(ch)] = buckets
        [res_cap] = _run_draw_heat_in_node([{
            "ts": now,
            "t0": t0,
            "bucket": 300,
            "chans": chans_90,
            "grid": grid_90,
        }])
        cap_bars = [
            op for op in res_cap["ops"]
            if op["op"] == "fillRect" and op["fillStyle"].startswith("rgb(")
        ]
        self.assertEqual(len(cap_bars), 86)
        self.assertTrue(all(op["h"] >= 2 for op in cap_bars))
        self.assertEqual(cap_bars[0]["h"], 4)  # peak bar full 4px
        self.assertEqual(cap_bars[1]["h"], 2)  # low step floored at 2px

    def test_cell_inspection_pointer_touch_keyboard_legend_and_refresh(self):
        index_path = os.path.join(DECK_DIR, "index.html")
        with open(index_path, "r", encoding="utf-8") as fh:
            html = fh.read()
        fn_src = _extract_draw_heat()
        a11y_start = html.index("function densityStep(cnt,maxVal){")
        a11y_end = html.index("function renderPresLegend(){", a11y_start)
        a11y_snippet = html[a11y_start:a11y_end]

        harness = r"""
var fs = require("fs");
var vm = require("vm");
var input = JSON.parse(fs.readFileSync(0, "utf8"));

var listeners = {};
var ops = [];
var paintCount = 0;
var fakeNow = 100000;

var ctx = {
  fillStyle: "",
  strokeStyle: "",
  lineWidth: 1,
  font: "",
  textAlign: "left",
  clearRect: function(x, y, w, h) {
    paintCount++;
    ops.push({ op: "clearRect", x: x, y: y, w: w, h: h });
  },
  fillRect: function(x, y, w, h) {
    ops.push({ op: "fillRect", x: x, y: y, w: w, h: h, fillStyle: this.fillStyle });
  },
  strokeRect: function(x, y, w, h) {
    ops.push({ op: "strokeRect", x: x, y: y, w: w, h: h, strokeStyle: this.strokeStyle });
  },
  fillText: function(text, x, y) {
    ops.push({ op: "fillText", text: String(text), x: x, y: y, fillStyle: this.fillStyle });
  },
  beginPath: function() { ops.push({ op: "beginPath" }); },
  moveTo: function(x, y) { ops.push({ op: "moveTo", x: x, y: y }); },
  lineTo: function(x, y) { ops.push({ op: "lineTo", x: x, y: y }); },
  stroke: function() { ops.push({ op: "stroke", strokeStyle: this.strokeStyle }); }
};

var cv = {
  width: 1000,
  height: 240,
  style: { cursor: "default" },
  getContext: function() { return ctx; },
  getBoundingClientRect: function() { return { left: 0, top: 0, width: 1000, height: cv.height }; },
  addEventListener: function(type, fn, opt) {
    listeners[type] = { fn: fn, opt: opt || null };
  }
};

var heatMeta = { textContent: "" };
var heatCLegend = { innerHTML: "" };
var heatCReadout = { textContent: "" };

function FakeDate(ms) {
  return new Date(ms);
}
FakeDate.now = function() { return fakeNow; };

var sandbox = {
  _LAST_FETCH: {},
  Date: FakeDate,
  Math: Math,
  $: function(id) {
    if (id === "heatC") return cv;
    if (id === "heatMeta") return heatMeta;
    if (id === "heatCLegend") return heatCLegend;
    if (id === "heatCReadout") return heatCReadout;
    return null;
  },
  fetch: function() { return Promise.resolve({ ok: true, status: 200, json: function() { return Promise.resolve(null); } }); }
};

vm.runInNewContext(
  "var A11Y = (function(){\n" + input.a11ySrc + "\nreturn { densityStep: densityStep, renderHeatCLegend: renderHeatCLegend }; })();\n" + input.fnSrc,
  sandbox
);

var t0 = 1700000000;
var payload = {
  t0: t0,
  ts: t0 + 3600,
  bucket: 300,
  chans: [1, 6, 36],
  grid: {
    "1": [2, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0],
    "6": [0, 8, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0],
    "36": [1, 0, 4, 0, 0, 0, 0, 0, 0, 0, 0, 0]
  }
};

sandbox._HEAT_DATA = payload;
sandbox.paintHeat(payload);

var out = {
  initialReadout: heatCReadout.textContent,
  legendHtml: heatCLegend.innerHTML,
  touchStartPassive: !!(listeners.touchstart && listeners.touchstart.opt && listeners.touchstart.opt.passive),
  touchCancelPassive: !!(listeners.touchcancel && listeners.touchcancel.opt && listeners.touchcancel.opt.passive)
};

// Keyboard ArrowDown -> selects CH 1, bucket 0 (2 contacts)
var prevented = 0;
listeners.keydown.fn({ key: "ArrowDown", keyCode: 40, preventDefault: function() { prevented++; } });
out.afterDownReadout = heatCReadout.textContent;
out.afterDownPrevented = prevented;
out.hasRowHighlight = ops.some(function(o) { return o.op === "fillRect" && o.fillStyle === "rgba(45,204,211,0.14)"; });
out.hasCrosshair = ops.some(function(o) { return o.op === "stroke" && o.strokeStyle === "rgba(255,255,255,0.45)"; });
out.hasCellOutline = ops.some(function(o) { return o.op === "strokeRect" && o.strokeStyle === "rgba(45,204,211,0.85)"; });

// ArrowRight -> CH 1, bucket 1 (empty bucket -> 0 CONTACTS)
listeners.keydown.fn({ key: "ArrowRight", keyCode: 39, preventDefault: function() {} });
out.afterRightEmptyReadout = heatCReadout.textContent;

// ArrowDown -> CH 6, bucket 1 (8 contacts -> PEAK)
listeners.keydown.fn({ key: "ArrowDown", keyCode: 40, preventDefault: function() {} });
out.afterDownPeakReadout = heatCReadout.textContent;

// Escape -> clears selection
var stopped = 0;
listeners.keydown.fn({ key: "Escape", keyCode: 27, preventDefault: function() {}, stopPropagation: function() { stopped++; } });
out.afterEscReadout = heatCReadout.textContent;
out.escStopped = stopped;

// Mousemove onto CH 36 (row 2), bucket 2 (4 contacts)
var m = sandbox._HEAT_META;
var mx = m.plotX + 2.5 * m.colW;
var my = 4 + 2.5 * m.rowH;
var paintsBefore = paintCount;
listeners.mousemove.fn({ clientX: mx, clientY: my });
out.afterMouseMoveReadout = heatCReadout.textContent;
out.paintsOnCellChange = paintCount - paintsBefore;

// Same cell mousemove should NOT repaint
paintsBefore = paintCount;
listeners.mousemove.fn({ clientX: mx + 1, clientY: my });
out.paintsOnSameCell = paintCount - paintsBefore;

// Mouseleave clears hover
listeners.mouseleave.fn();
out.afterMouseLeaveReadout = heatCReadout.textContent;

// Touch drag (>=10px) is ignored
var tapX = m.plotX + 1.5 * m.colW;
var tapY = 4 + 1.5 * m.rowH;
listeners.touchstart.fn({ touches: [{ clientX: tapX, clientY: tapY }] });
listeners.touchend.fn({ changedTouches: [{ clientX: tapX + 15, clientY: tapY }] });
out.afterTouchDragReadout = heatCReadout.textContent;

// Short tap selects CH 6, bucket 1 (PEAK) and suppresses mousemove for 500ms
listeners.touchstart.fn({ touches: [{ clientX: tapX, clientY: tapY }] });
listeners.touchend.fn({ changedTouches: [{ clientX: tapX + 2, clientY: tapY + 2 }] });
out.afterTouchTapReadout = heatCReadout.textContent;

fakeNow += 200; // within 500ms suppression window
listeners.mousemove.fn({ clientX: mx, clientY: my });
out.duringSuppressionReadout = heatCReadout.textContent;

fakeNow += 400; // past 500ms suppression window
listeners.mousemove.fn({ clientX: mx, clientY: my });
out.afterSuppressionReadout = heatCReadout.textContent;

// Dataset shrink clamps _HEAT_HOVER (was ci=2, b=2 -> shrink to 1 chan -> ci=0)
var shrunkPayload = {
  t0: t0,
  ts: t0 + 3600,
  bucket: 300,
  chans: [1],
  grid: { "1": [2, 0, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0] }
};
sandbox._HEAT_DATA = shrunkPayload;
sandbox.paintHeat(shrunkPayload);
out.afterShrinkHover = sandbox._HEAT_HOVER;
out.afterShrinkReadout = heatCReadout.textContent;

// Empty dataset clears _HEAT_HOVER and shows STANDBY
var emptyPayload = { t0: t0, ts: t0 + 3600, bucket: 300, chans: [], grid: {} };
sandbox._HEAT_DATA = emptyPayload;
sandbox.paintHeat(emptyPayload);
out.afterEmptyHover = sandbox._HEAT_HOVER;
out.afterEmptyReadout = heatCReadout.textContent;
out.afterEmptyLegend = heatCLegend.innerHTML;

process.stdout.write(JSON.stringify(out));
"""
        proc = subprocess.run(
            ["node", "-e", harness],
            input=json.dumps({"fnSrc": fn_src, "a11ySrc": a11y_snippet}),
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"Node interaction harness failed: {proc.stderr}")
        res = json.loads(proc.stdout)

        self.assertIn("HOVER CELL", res["initialReadout"])
        self.assertIn("DENSITY SCALE (0..8 CONTACTS)", res["legendHtml"])
        self.assertIn("fk-sw-empty", res["legendHtml"])
        self.assertIn("fk-sw-t4", res["legendHtml"])
        self.assertIn("white cap", res["legendHtml"])
        self.assertTrue(res["touchStartPassive"])
        self.assertTrue(res["touchCancelPassive"])

        self.assertIn("CH 1", res["afterDownReadout"])
        self.assertIn("2 CONTACTS", res["afterDownReadout"])
        self.assertEqual(res["afterDownPrevented"], 1)
        self.assertTrue(res["hasRowHighlight"])
        self.assertTrue(res["hasCrosshair"])
        self.assertTrue(res["hasCellOutline"])

        self.assertIn("CH 1", res["afterRightEmptyReadout"])
        self.assertIn("0 CONTACTS", res["afterRightEmptyReadout"])

        self.assertIn("CH 6", res["afterDownPeakReadout"])
        self.assertIn("8 CONTACTS (PEAK)", res["afterDownPeakReadout"])

        self.assertIn("HOVER CELL", res["afterEscReadout"])
        self.assertEqual(res["escStopped"], 1)

        self.assertIn("CH 36", res["afterMouseMoveReadout"])
        self.assertIn("4 CONTACTS", res["afterMouseMoveReadout"])
        self.assertEqual(res["paintsOnCellChange"], 1)
        self.assertEqual(res["paintsOnSameCell"], 0)
        self.assertIn("HOVER CELL", res["afterMouseLeaveReadout"])

        self.assertIn("HOVER CELL", res["afterTouchDragReadout"])
        self.assertIn("CH 6", res["afterTouchTapReadout"])
        self.assertIn("8 CONTACTS (PEAK)", res["afterTouchTapReadout"])
        self.assertEqual(res["duringSuppressionReadout"], res["afterTouchTapReadout"])
        self.assertIn("CH 36", res["afterSuppressionReadout"])

        self.assertEqual(res["afterShrinkHover"], {"ci": 0, "b": 2})
        self.assertIn("CH 1", res["afterShrinkReadout"])
        self.assertIn("1 CONTACT", res["afterShrinkReadout"])

        self.assertIsNone(res["afterEmptyHover"])
        self.assertIn("STANDBY", res["afterEmptyReadout"])
        self.assertIn("STANDBY", res["afterEmptyLegend"])

    def test_draw_heat_is_strictly_chrome_56_es5(self):
        fn_src = _extract_draw_heat()
        index_path = os.path.join(DECK_DIR, "index.html")
        with open(index_path, "r", encoding="utf-8") as fh:
            html = fh.read()
        leg_m = re.search(r"function renderHeatCLegend\(peak\)\{.*?\n \}", html, re.DOTALL)
        self.assertIsNotNone(leg_m, "renderHeatCLegend not found in deck/index.html")
        combined = fn_src + "\n" + leg_m.group(0)

        self.assertIsNone(re.search(r"\b(let|const)\b", combined), "ES6 let/const found in drawHeat/renderHeatCLegend")
        self.assertNotIn("=>", combined, "ES6 arrow function found in drawHeat/renderHeatCLegend")
        self.assertNotIn("`", combined, "ES6 template literal found in drawHeat/renderHeatCLegend")
        self.assertNotIn("...", combined, "ES6 spread/rest found in drawHeat/renderHeatCLegend")
        self.assertNotIn("?.", combined, "Optional chaining found in drawHeat/renderHeatCLegend")
        self.assertNotIn("??", combined, "Nullish coalescing found in drawHeat/renderHeatCLegend")
        self.assertNotIn("Number.isFinite", combined, "Number.isFinite found in drawHeat/renderHeatCLegend")

        # Confirm valid JS syntax via Node
        proc = subprocess.run(
            ["node", "--check"],
            input=combined,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"node --check failed: {proc.stderr}")

        acorn_bin = shutil.which("acorn") or "/opt/npm-tools/node_modules/.bin/acorn"
        if os.path.exists(acorn_bin):
            aproc = subprocess.run(
                [acorn_bin, "--ecma5", "--silent"],
                input=combined,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(aproc.returncode, 0, f"acorn --ecma5 failed: {aproc.stderr}")


if __name__ == "__main__":
    unittest.main()
