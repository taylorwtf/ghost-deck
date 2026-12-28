#!/usr/bin/env python3
"""Regression tests for Wi-Fi heatmap, fingerprint atlas, and LTE truth chart fetchers."""

import json
import os
import re
import shutil
import subprocess
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX_HTML = os.path.join(REPO_ROOT, "deck", "index.html")


def _read_index_html():
    with open(INDEX_HTML, "r", encoding="utf-8") as fh:
        return fh.read()


def _extract_blocks(html):
    esc_m = re.search(r"function esc\(s\)\{[^\n]+\}", html)
    if not esc_m:
        raise AssertionError("Failed to extract esc() from deck/index.html")

    dwell_m = re.search(r"function fmtDwell\(s\)\{[^\n]+\}", html)
    if not dwell_m:
        raise AssertionError("Failed to extract fmtDwell() from deck/index.html")

    heat_opts_start = html.index("function heatCanvasOpts(d){")
    heat_opts_end = html.index("function canvasLogicalSize(", heat_opts_start)
    heat_opts_js = html[heat_opts_start:heat_opts_end]

    sync_start = html.index("function syncViewCanvases(v,forceRedraw){")
    sync_end = html.index("var _CV_RESIZE_T=0;", sync_start)
    sync_js = html[sync_start:sync_end]

    heat_start = html.index("var _HEAT_DATA=null;")
    heat_end = html.index('setInterval(function(){if(!document.hidden&&VIEW==="wifi")drawHeat();}', heat_start)
    heat_js = html[heat_start:heat_end]

    fp_start = html.index("function _fpErr(status){")
    fp_end = html.index('setInterval(function(){if(!document.hidden&&VIEW==="wifi")drawFP();}', fp_start)
    fp_js = html[fp_start:fp_end]

    lte_start = html.index("var _LTE_TRUTH_DATA=null;")
    lte_end = html.index('setInterval(function(){if(!document.hidden&&VIEW==="lte")drawLTETruth();}', lte_start)
    lte_js = html[lte_start:lte_end]

    return {
        "esc": esc_m.group(0),
        "dwell": dwell_m.group(0),
        "heat_opts": heat_opts_js,
        "sync": sync_js,
        "heat": heat_js,
        "fp": fp_js,
        "lte": lte_js,
    }


def _run_node(script_body):
    proc = subprocess.run(
        ["node", "-"],
        input=script_body,
        capture_output=True,
        text=True,
        timeout=15,
    )
    if proc.returncode != 0:
        raise AssertionError(
            "Node test script failed (rc=%d):\nSTDOUT:\n%s\nSTDERR:\n%s"
            % (proc.returncode, proc.stdout, proc.stderr)
        )
    return json.loads(proc.stdout.strip())


HARNESS_PREFIX = r"""
var _elements = {};
function makeEl(id) {
  var _inner = "";
  var _text = "";
  var el = {
    id: id,
    get innerHTML() { return _inner; },
    set innerHTML(v) {
      _inner = String(v);
      _text = _inner.replace(/<[^>]*>/g, "");
    },
    get textContent() { return _text; },
    set textContent(v) {
      _text = String(v);
      _inner = _text;
    }
  };
  _elements[id] = el;
  return el;
}
function makeCanvas(id, w, h) {
  var ops = [];
  var ctx = {
    fillStyle: "",
    strokeStyle: "",
    lineWidth: 1,
    font: "",
    textAlign: "left",
    setTransform: function() {},
    clearRect: function(x, y, rw, rh) {
      ops.push({ op: "clearRect", x: x, y: y, w: rw, h: rh });
    },
    fillRect: function(x, y, rw, rh) {
      ops.push({ op: "fillRect", x: x, y: y, w: rw, h: rh, fillStyle: this.fillStyle });
    },
    fillText: function(text, x, y) {
      ops.push({ op: "fillText", text: String(text), x: x, y: y });
    },
    beginPath: function() { ops.push({ op: "beginPath" }); },
    moveTo: function(x, y) { ops.push({ op: "moveTo", x: x, y: y }); },
    lineTo: function(x, y) { ops.push({ op: "lineTo", x: x, y: y }); },
    stroke: function() { ops.push({ op: "stroke" }); }
  };
  var cv = {
    id: id,
    width: w,
    height: h,
    _logW: w,
    _logH: h,
    _dpr: 1,
    getContext: function() { return ctx; },
    _ops: ops,
    _resetOps: function() { ops.length = 0; }
  };
  _elements[id] = cv;
  return cv;
}
function $(id) { return _elements[id] || null; }
function syncCanvasSize(cv, opts) {
  if (!cv) return null;
  var w = (opts && opts.defaultW) || cv.width || 1818;
  var h = (opts && opts.defaultH) || cv.height || 240;
  cv.width = w;
  cv.height = h;
  cv._logW = w;
  cv._logH = h;
  cv._dpr = 1;
  return { W: w, H: h, dpr: 1, changed: false };
}
function canvasLogicalSize(cv, defW, defH) {
  return { W: (cv && cv._logW) || defW, H: (cv && cv._logH) || defH, dpr: 1 };
}

var _LAST_FETCH = {};
function _isStale(k, ms) { return !_LAST_FETCH[k] || (Date.now() - _LAST_FETCH[k] >= ms); }
var VIEW = "wifi";
var M = null;
var fetchCalls = [];
var fetchQueue = [];

function queueResponse(spec) { fetchQueue.push(spec); }

function fetch(url) {
  fetchCalls.push(url);
  var spec = fetchQueue.shift();
  if (!spec) {
    return Promise.reject(new Error("unexpected fetch: " + url));
  }
  if (spec.networkError) {
    return Promise.reject(new Error(spec.networkError));
  }
  return Promise.resolve({
    ok: !!spec.ok,
    status: spec.status !== undefined ? spec.status : (spec.ok ? 200 : 500),
    json: function() {
      if (spec.badJson) {
        return Promise.reject(new SyntaxError("Unexpected token < in JSON"));
      }
      return Promise.resolve(spec.body);
    }
  });
}

var _origSetTimeout = setTimeout;
function flushMicrotasks() {
  return new Promise(function(resolve) {
    _origSetTimeout(resolve, 0);
  });
}
"""


class TestChartFetchGuards(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = _read_index_html()
        cls.blocks = _extract_blocks(cls.html)

    def test_es5_compliance_and_static_guards(self):
        combined = "\n".join(
            [
                self.blocks["heat"],
                self.blocks["fp"],
                self.blocks["lte"],
            ]
        )
        es6_patterns = [
            (r"\blet\s+", "let declaration"),
            (r"\bconst\s+", "const declaration"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\.\.\.", "spread/rest or ellipsis"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
            (r"\basync\b", "async keyword"),
            (r"\bawait\b", "await keyword"),
            (r"\bNumber\.isFinite\b", "Number.isFinite"),
            (r"\.finally\s*\(", "Promise.finally"),
            (r"\bAbortController\b", "AbortController"),
        ]
        for pattern, label in es6_patterns:
            self.assertIsNone(
                re.search(pattern, combined),
                "Non-Chrome-56-ES5 construct (%s) found in chart fetcher blocks" % label,
            )

        self.assertIn("!r.ok", self.blocks["heat"])
        self.assertIn("Array.isArray(d.chans)", self.blocks["heat"])
        self.assertIn("_LAST_FETCH.heat=0;", self.blocks["heat"])

        self.assertIn("!r.ok", self.blocks["fp"])
        self.assertIn("Array.isArray(rows)", self.blocks["fp"])
        self.assertIn("_LAST_FETCH.fp=0;", self.blocks["fp"])

        self.assertIn("!r.ok", self.blocks["lte"])
        self.assertIn("Array.isArray(d.cells)", self.blocks["lte"])
        self.assertIn("_LAST_FETCH.lteTruth=0;", self.blocks["lte"])

        proc = subprocess.run(
            ["node", "--check"],
            input=combined,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, "node --check failed: %s" % proc.stderr)

        acorn_bin = shutil.which("acorn") or "/opt/npm-tools/node_modules/.bin/acorn"
        if os.path.exists(acorn_bin):
            acorn_proc = subprocess.run(
                [acorn_bin, "--ecma5", "--silent"],
                input=combined,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(
                acorn_proc.returncode,
                0,
                "acorn --ecma5 failed: %s" % acorn_proc.stderr,
            )

    def test_draw_heat_guards_and_resize_redraw(self):
        script = (
            HARNESS_PREFIX
            + "\n"
            + self.blocks["heat_opts"]
            + "\n"
            + self.blocks["sync"]
            + "\n"
            + self.blocks["heat"]
            + r"""
var cv = makeCanvas("heatC", 1818, 240);
var hm = makeEl("heatMeta");
hm.textContent = "6H · 5-MIN BUCKETS";
var now = 1766000000;
var validPayload = {
  ts: now,
  t0: now - 21600,
  bucket: 300,
  chans: [1, 6, 36],
  grid: { "1": [2, 0, 1], "6": [4, 3, 0], "36": [1, 1, 2] }
};

(function() {
  var results = {};

  // 1. First-load HTTP 401 -> _HEAT_DATA stays null, canvas untouched, resize does not paint
  queueResponse({ ok: false, status: 401, body: { ok: false, err: "unauthorized" } });
  drawHeat();
  flushMicrotasks().then(function() {
    syncViewCanvases("wifi", true);
    results.first401 = {
      data: _HEAT_DATA,
      meta: hm.textContent,
      ops: cv._ops.length,
      lastFetch: _LAST_FETCH.heat,
      stale: _isStale("heat", 60000)
    };

    // 2. First-load HTTP 503
    queueResponse({ ok: false, status: 503, body: { ok: false, err: "server_busy" } });
    drawHeat();
    return flushMicrotasks();
  }).then(function() {
    results.first503 = {
      data: _HEAT_DATA,
      meta: hm.textContent,
      ops: cv._ops.length,
      lastFetch: _LAST_FETCH.heat
    };

    // 3. First-load invalid JSON on HTTP 200
    queueResponse({ ok: true, status: 200, badJson: true });
    drawHeat();
    return flushMicrotasks();
  }).then(function() {
    results.firstBadJson = {
      data: _HEAT_DATA,
      meta: hm.textContent,
      ops: cv._ops.length,
      lastFetch: _LAST_FETCH.heat
    };

    // 4. First-load malformed shape (missing chans array)
    queueResponse({ ok: true, status: 200, body: { ok: false, err: "db_error" } });
    drawHeat();
    return flushMicrotasks();
  }).then(function() {
    results.firstBadShape = {
      data: _HEAT_DATA,
      meta: hm.textContent,
      ops: cv._ops.length,
      lastFetch: _LAST_FETCH.heat
    };

    // 5. Valid HTTP 200 payload
    queueResponse({ ok: true, status: 200, body: validPayload });
    drawHeat();
    return flushMicrotasks();
  }).then(function() {
    results.afterValid = {
      chansLen: _HEAT_DATA ? _HEAT_DATA.chans.length : -1,
      meta: hm.textContent,
      ops: cv._ops.length,
      lastFetchPositive: _LAST_FETCH.heat > 0
    };

    // 6. Subsequent HTTP 500 preserves _HEAT_DATA and canvas; resize repaints last-good chart
    cv._resetOps();
    queueResponse({ ok: false, status: 500, body: { error: "internal server error" } });
    drawHeat();
    return flushMicrotasks();
  }).then(function() {
    var opsDuring500 = cv._ops.length;
    var metaAfter500 = hm.textContent;
    var lastFetchAfter500 = _LAST_FETCH.heat;
    syncViewCanvases("wifi", true);
    results.after500Preserve = {
      chansLen: _HEAT_DATA ? _HEAT_DATA.chans.length : -1,
      opsDuring500: opsDuring500,
      metaAfter500: metaAfter500,
      lastFetchAfter500: lastFetchAfter500,
      resizeOps: cv._ops.length,
      resizeMeta: hm.textContent
    };

    // 7. Subsequent network error preserves _HEAT_DATA and canvas
    cv._resetOps();
    queueResponse({ networkError: "offline" });
    drawHeat();
    return flushMicrotasks();
  }).then(function() {
    results.afterNetPreserve = {
      chansLen: _HEAT_DATA ? _HEAT_DATA.chans.length : -1,
      ops: cv._ops.length,
      meta: hm.textContent,
      lastFetch: _LAST_FETCH.heat
    };

    // 8. Valid HTTP 200 with empty chans: [] renders legitimate NO CHANNEL DATA
    cv._resetOps();
    queueResponse({ ok: true, status: 200, body: { ts: now, t0: now - 21600, bucket: 300, chans: [], grid: {} } });
    drawHeat();
    return flushMicrotasks();
  }).then(function() {
    results.afterValidEmpty = {
      chansLen: _HEAT_DATA ? _HEAT_DATA.chans.length : -1,
      ops: cv._ops.length,
      meta: hm.textContent,
      lastFetchPositive: _LAST_FETCH.heat > 0
    };

    process.stdout.write(JSON.stringify(results));
  });
})();
"""
        )
        res = _run_node(script)

        self.assertIsNone(res["first401"]["data"])
        self.assertEqual(res["first401"]["meta"], "HEATMAP ERROR (HTTP 401)")
        self.assertEqual(res["first401"]["ops"], 0)
        self.assertEqual(res["first401"]["lastFetch"], 0)
        self.assertTrue(res["first401"]["stale"])

        self.assertIsNone(res["first503"]["data"])
        self.assertEqual(res["first503"]["meta"], "HEATMAP ERROR (HTTP 503)")
        self.assertEqual(res["first503"]["ops"], 0)
        self.assertEqual(res["first503"]["lastFetch"], 0)

        self.assertIsNone(res["firstBadJson"]["data"])
        self.assertEqual(res["firstBadJson"]["meta"], "HEATMAP TEMPORARILY UNAVAILABLE")
        self.assertEqual(res["firstBadJson"]["ops"], 0)
        self.assertEqual(res["firstBadJson"]["lastFetch"], 0)

        self.assertIsNone(res["firstBadShape"]["data"])
        self.assertEqual(res["firstBadShape"]["meta"], "HEATMAP TEMPORARILY UNAVAILABLE")
        self.assertEqual(res["firstBadShape"]["ops"], 0)
        self.assertEqual(res["firstBadShape"]["lastFetch"], 0)

        self.assertEqual(res["afterValid"]["chansLen"], 3)
        self.assertIn("3 CH", res["afterValid"]["meta"])
        self.assertGreater(res["afterValid"]["ops"], 0)
        self.assertTrue(res["afterValid"]["lastFetchPositive"])

        self.assertEqual(res["after500Preserve"]["chansLen"], 3)
        self.assertEqual(res["after500Preserve"]["opsDuring500"], 0)
        self.assertEqual(res["after500Preserve"]["metaAfter500"], "HEATMAP ERROR (HTTP 500)")
        self.assertEqual(res["after500Preserve"]["lastFetchAfter500"], 0)
        self.assertGreater(res["after500Preserve"]["resizeOps"], 0)
        self.assertIn("3 CH", res["after500Preserve"]["resizeMeta"])

        self.assertEqual(res["afterNetPreserve"]["chansLen"], 3)
        self.assertEqual(res["afterNetPreserve"]["ops"], 0)
        self.assertEqual(res["afterNetPreserve"]["meta"], "HEATMAP TEMPORARILY UNAVAILABLE")
        self.assertEqual(res["afterNetPreserve"]["lastFetch"], 0)

        self.assertEqual(res["afterValidEmpty"]["chansLen"], 0)
        self.assertEqual(res["afterValidEmpty"]["meta"], "NO CHANNEL DATA")
        self.assertGreater(res["afterValidEmpty"]["ops"], 0)
        self.assertTrue(res["afterValidEmpty"]["lastFetchPositive"])

    def test_draw_lte_truth_guards_and_resize_redraw(self):
        script = (
            HARNESS_PREFIX
            + "\n"
            + self.blocks["esc"]
            + "\n"
            + self.blocks["sync"]
            + "\n"
            + self.blocks["lte"]
            + r"""
VIEW = "lte";
var cv = makeCanvas("lteC", 1782, 190);
makeCanvas("phyBig", 820, 230);
var meta = makeEl("lteTruthMeta");
meta.textContent = "24H CELL TIMELINE · SIM HONESTY";
var kv = makeEl("lteTruthKv");
var now = 1766000000;
var validPayload = {
  hours: 24,
  bucket_count: 144,
  window_start: now - 86400,
  window_end: now,
  sim: "READY",
  mib: { dl_bw: "20MHz", phich: "normal" },
  mib_ts: now - 60,
  total_cells: 1,
  cells: [
    { pci: 303, earfcn: 5180, n: 42, active_buckets: 12, bucket_runs: [[10, 21]], first: now - 7200, last: now - 30 }
  ]
};

(function() {
  var results = {};

  // 1. First-load HTTP 401 -> _LTE_TRUTH_DATA stays null, no SIM: ABSENT, resize does not paint
  queueResponse({ ok: false, status: 401, body: { ok: false, err: "unauthorized" } });
  drawLTETruth();
  flushMicrotasks().then(function() {
    syncViewCanvases("lte", true);
    results.first401 = {
      data: _LTE_TRUTH_DATA,
      meta: meta.textContent,
      kv: kv.innerHTML,
      ops: cv._ops.length,
      lastFetch: _LAST_FETCH.lteTruth,
      stale: _isStale("lteTruth", 60000)
    };

    // 2. First-load HTTP 503
    queueResponse({ ok: false, status: 503, body: { ok: false, err: "server_busy" } });
    drawLTETruth();
    return flushMicrotasks();
  }).then(function() {
    results.first503 = {
      data: _LTE_TRUTH_DATA,
      meta: meta.textContent,
      kv: kv.innerHTML,
      ops: cv._ops.length,
      lastFetch: _LAST_FETCH.lteTruth
    };

    // 3. First-load partial DB-exception object on HTTP 200 (missing cells array)
    queueResponse({ ok: true, status: 200, body: { hours: 24, bucket_count: 144 } });
    drawLTETruth();
    return flushMicrotasks();
  }).then(function() {
    results.firstDbPartial = {
      data: _LTE_TRUTH_DATA,
      meta: meta.textContent,
      kv: kv.innerHTML,
      ops: cv._ops.length,
      lastFetch: _LAST_FETCH.lteTruth
    };

    // 4. First-load invalid JSON
    queueResponse({ ok: true, status: 200, badJson: true });
    drawLTETruth();
    return flushMicrotasks();
  }).then(function() {
    results.firstBadJson = {
      data: _LTE_TRUTH_DATA,
      meta: meta.textContent,
      kv: kv.innerHTML,
      ops: cv._ops.length,
      lastFetch: _LAST_FETCH.lteTruth
    };

    // 5. Valid HTTP 200 payload
    queueResponse({ ok: true, status: 200, body: validPayload });
    drawLTETruth();
    return flushMicrotasks();
  }).then(function() {
    results.afterValid = {
      cellsLen: _LTE_TRUTH_DATA ? _LTE_TRUTH_DATA.cells.length : -1,
      meta: meta.textContent,
      kv: kv.innerHTML,
      ops: cv._ops.length,
      lastFetchPositive: _LAST_FETCH.lteTruth > 0
    };

    // 6. Subsequent HTTP 500 preserves _LTE_TRUTH_DATA, canvas, and #lteTruthKv; resize repaints last-good chart
    cv._resetOps();
    queueResponse({ ok: false, status: 500, body: { error: "internal server error" } });
    drawLTETruth();
    return flushMicrotasks();
  }).then(function() {
    var opsDuring500 = cv._ops.length;
    var metaAfter500 = meta.textContent;
    var kvAfter500 = kv.innerHTML;
    var lastFetchAfter500 = _LAST_FETCH.lteTruth;
    syncViewCanvases("lte", true);
    results.after500Preserve = {
      cellsLen: _LTE_TRUTH_DATA ? _LTE_TRUTH_DATA.cells.length : -1,
      opsDuring500: opsDuring500,
      metaAfter500: metaAfter500,
      kvAfter500: kvAfter500,
      lastFetchAfter500: lastFetchAfter500,
      resizeOps: cv._ops.length,
      resizeMeta: meta.textContent
    };

    // 7. Subsequent network error preserves last-good state
    cv._resetOps();
    queueResponse({ networkError: "offline" });
    drawLTETruth();
    return flushMicrotasks();
  }).then(function() {
    results.afterNetPreserve = {
      cellsLen: _LTE_TRUTH_DATA ? _LTE_TRUTH_DATA.cells.length : -1,
      ops: cv._ops.length,
      meta: meta.textContent,
      kv: kv.innerHTML,
      lastFetch: _LAST_FETCH.lteTruth
    };

    // 8. Valid HTTP 200 with empty cells: [] renders legitimate NO CELL DATA 24H
    cv._resetOps();
    queueResponse({ ok: true, status: 200, body: { hours: 24, bucket_count: 144, sim: "ABSENT", cells: [] } });
    drawLTETruth();
    return flushMicrotasks();
  }).then(function() {
    results.afterValidEmpty = {
      cellsLen: _LTE_TRUTH_DATA ? _LTE_TRUTH_DATA.cells.length : -1,
      ops: cv._ops.length,
      meta: meta.textContent,
      kv: kv.innerHTML,
      lastFetchPositive: _LAST_FETCH.lteTruth > 0
    };

    process.stdout.write(JSON.stringify(results));
  });
})();
"""
        )
        res = _run_node(script)

        self.assertIsNone(res["first401"]["data"])
        self.assertEqual(res["first401"]["meta"], "LTE TRUTH ERROR (HTTP 401)")
        self.assertEqual(res["first401"]["kv"], "")
        self.assertEqual(res["first401"]["ops"], 0)
        self.assertEqual(res["first401"]["lastFetch"], 0)
        self.assertTrue(res["first401"]["stale"])

        self.assertIsNone(res["first503"]["data"])
        self.assertEqual(res["first503"]["meta"], "LTE TRUTH ERROR (HTTP 503)")
        self.assertEqual(res["first503"]["kv"], "")
        self.assertEqual(res["first503"]["ops"], 0)

        self.assertIsNone(res["firstDbPartial"]["data"])
        self.assertEqual(res["firstDbPartial"]["meta"], "LTE TRUTH TEMPORARILY UNAVAILABLE")
        self.assertEqual(res["firstDbPartial"]["kv"], "")
        self.assertNotIn("ABSENT", res["firstDbPartial"]["kv"])
        self.assertEqual(res["firstDbPartial"]["ops"], 0)

        self.assertIsNone(res["firstBadJson"]["data"])
        self.assertEqual(res["firstBadJson"]["meta"], "LTE TRUTH TEMPORARILY UNAVAILABLE")
        self.assertEqual(res["firstBadJson"]["kv"], "")
        self.assertEqual(res["firstBadJson"]["ops"], 0)

        self.assertEqual(res["afterValid"]["cellsLen"], 1)
        self.assertIn("SIM READY", res["afterValid"]["meta"])
        self.assertIn("SIM: <b>READY</b>", res["afterValid"]["kv"])
        self.assertIn("PCI <b>303</b>", res["afterValid"]["kv"])
        self.assertGreater(res["afterValid"]["ops"], 0)
        self.assertTrue(res["afterValid"]["lastFetchPositive"])

        self.assertEqual(res["after500Preserve"]["cellsLen"], 1)
        self.assertEqual(res["after500Preserve"]["opsDuring500"], 0)
        self.assertEqual(res["after500Preserve"]["metaAfter500"], "LTE TRUTH ERROR (HTTP 500)")
        self.assertIn("SIM: <b>READY</b>", res["after500Preserve"]["kvAfter500"])
        self.assertNotIn("ABSENT", res["after500Preserve"]["kvAfter500"])
        self.assertEqual(res["after500Preserve"]["lastFetchAfter500"], 0)
        self.assertGreater(res["after500Preserve"]["resizeOps"], 0)
        self.assertIn("SIM READY", res["after500Preserve"]["resizeMeta"])

        self.assertEqual(res["afterNetPreserve"]["cellsLen"], 1)
        self.assertEqual(res["afterNetPreserve"]["ops"], 0)
        self.assertEqual(res["afterNetPreserve"]["meta"], "LTE TRUTH TEMPORARILY UNAVAILABLE")
        self.assertIn("SIM: <b>READY</b>", res["afterNetPreserve"]["kv"])
        self.assertEqual(res["afterNetPreserve"]["lastFetch"], 0)

        self.assertEqual(res["afterValidEmpty"]["cellsLen"], 0)
        self.assertEqual(res["afterValidEmpty"]["meta"], "NO CELL DATA 24H")
        self.assertIn("SIM: <b>ABSENT</b>", res["afterValidEmpty"]["kv"])
        self.assertGreater(res["afterValidEmpty"]["ops"], 0)
        self.assertTrue(res["afterValidEmpty"]["lastFetchPositive"])

    def test_draw_fp_guards_and_empty_state(self):
        script = (
            HARNESS_PREFIX
            + "\n"
            + self.blocks["esc"]
            + "\n"
            + self.blocks["dwell"]
            + "\n"
            + self.blocks["fp"]
            + r"""
var grid = makeEl("fpGrid");
var fm = makeEl("fpMeta");
fm.textContent = "recent bss ledger";
var sampleRows = [
  {
    bssid: "aa:bb:cc:dd:ee:01",
    oui: "AA:BB:CC",
    ssid: "StudioNet",
    chan: 36,
    rssi: -52,
    dwell_s: 600,
    hist_n: 12,
    sight_n: 2,
    label: "Lab AP"
  },
  {
    bssid: "aa:bb:cc:dd:ee:02",
    oui: "AA:BB:CC",
    ssid: "",
    chan: 6,
    rssi: -68,
    dwell_s: 300,
    hist_n: 4,
    sight_n: 1,
    label: ""
  }
];

(function() {
  var results = {};

  // 1. First-load HTTP 401 when empty -> quiet fallback + HTTP 401 in meta
  queueResponse({ ok: false, status: 401, body: { ok: false, err: "unauthorized" } });
  drawFP();
  flushMicrotasks().then(function() {
    results.first401 = {
      html: grid.innerHTML,
      meta: fm.textContent,
      lastFetch: _LAST_FETCH.fp,
      stale: _isStale("fp", 60000)
    };

    // 2. First-load HTTP 503
    queueResponse({ ok: false, status: 503, body: { ok: false, err: "server_busy" } });
    drawFP();
    return flushMicrotasks();
  }).then(function() {
    results.first503 = {
      html: grid.innerHTML,
      meta: fm.textContent,
      lastFetch: _LAST_FETCH.fp
    };

    // 3. Invalid JSON on HTTP 200
    queueResponse({ ok: true, status: 200, badJson: true });
    drawFP();
    return flushMicrotasks();
  }).then(function() {
    results.firstBadJson = {
      html: grid.innerHTML,
      meta: fm.textContent,
      lastFetch: _LAST_FETCH.fp
    };

    // 4. Malformed shape (non-array object) on HTTP 200
    queueResponse({ ok: true, status: 200, body: { ok: false, err: "unauthorized" } });
    drawFP();
    return flushMicrotasks();
  }).then(function() {
    results.firstBadShape = {
      html: grid.innerHTML,
      meta: fm.textContent,
      lastFetch: _LAST_FETCH.fp
    };

    // 5. Valid HTTP 200 rows
    queueResponse({ ok: true, status: 200, body: sampleRows });
    drawFP();
    return flushMicrotasks();
  }).then(function() {
    results.afterValid = {
      html: grid.innerHTML,
      meta: fm.textContent,
      lastFetchPositive: _LAST_FETCH.fp > 0
    };

    // 6. Subsequent HTTP 500 preserves existing cards and updates #fpMeta
    queueResponse({ ok: false, status: 500, body: { error: "internal server error" } });
    drawFP();
    return flushMicrotasks();
  }).then(function() {
    results.after500Preserve = {
      html: grid.innerHTML,
      meta: fm.textContent,
      lastFetch: _LAST_FETCH.fp
    };

    // 7. Subsequent network error preserves existing cards and updates #fpMeta
    queueResponse({ networkError: "offline" });
    drawFP();
    return flushMicrotasks();
  }).then(function() {
    results.afterNetPreserve = {
      html: grid.innerHTML,
      meta: fm.textContent,
      lastFetch: _LAST_FETCH.fp
    };

    // 8. Valid HTTP 200 empty [] clears stale cards cleanly and updates #fpMeta
    queueResponse({ ok: true, status: 200, body: [] });
    drawFP();
    return flushMicrotasks();
  }).then(function() {
    results.afterValidEmpty = {
      html: grid.innerHTML,
      meta: fm.textContent,
      lastFetchPositive: _LAST_FETCH.fp > 0
    };

    process.stdout.write(JSON.stringify(results));
  });
})();
"""
        )
        res = _run_node(script)

        self.assertIn("FINGERPRINTS TEMPORARILY UNAVAILABLE", res["first401"]["html"])
        self.assertNotIn("NO FINGERPRINTS RECORDED", res["first401"]["html"])
        self.assertEqual(res["first401"]["meta"], "FINGERPRINTS ERROR (HTTP 401)")
        self.assertEqual(res["first401"]["lastFetch"], 0)
        self.assertTrue(res["first401"]["stale"])

        self.assertIn("FINGERPRINTS TEMPORARILY UNAVAILABLE", res["first503"]["html"])
        self.assertEqual(res["first503"]["meta"], "FINGERPRINTS ERROR (HTTP 503)")
        self.assertEqual(res["first503"]["lastFetch"], 0)

        self.assertEqual(res["firstBadJson"]["meta"], "FINGERPRINTS TEMPORARILY UNAVAILABLE")
        self.assertEqual(res["firstBadJson"]["lastFetch"], 0)

        self.assertEqual(res["firstBadShape"]["meta"], "FINGERPRINTS TEMPORARILY UNAVAILABLE")
        self.assertEqual(res["firstBadShape"]["lastFetch"], 0)

        self.assertIn("Lab AP", res["afterValid"]["html"])
        self.assertIn("(hidden ssid)", res["afterValid"]["html"])
        self.assertEqual(res["afterValid"]["meta"], "2 fingerprints · recent bss ledger")
        self.assertTrue(res["afterValid"]["lastFetchPositive"])

        self.assertIn("Lab AP", res["after500Preserve"]["html"])
        self.assertEqual(res["after500Preserve"]["meta"], "FINGERPRINTS ERROR (HTTP 500)")
        self.assertEqual(res["after500Preserve"]["lastFetch"], 0)

        self.assertIn("Lab AP", res["afterNetPreserve"]["html"])
        self.assertEqual(res["afterNetPreserve"]["meta"], "FINGERPRINTS TEMPORARILY UNAVAILABLE")
        self.assertEqual(res["afterNetPreserve"]["lastFetch"], 0)

        self.assertNotIn("Lab AP", res["afterValidEmpty"]["html"])
        self.assertIn("NO FINGERPRINTS RECORDED", res["afterValidEmpty"]["html"])
        self.assertEqual(res["afterValidEmpty"]["meta"], "0 fingerprints · recent bss ledger")
        self.assertTrue(res["afterValidEmpty"]["lastFetchPositive"])


if __name__ == "__main__":
    unittest.main()
