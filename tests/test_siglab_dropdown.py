#!/usr/bin/env python3
"""Unit tests for Signal Lab dropdown persistence, DOM escaping, and timer deduplication."""

import json
import os
import re
import subprocess
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX_HTML = os.path.join(REPO_ROOT, "deck", "index.html")


def _read_index_html():
    with open(INDEX_HTML, "r", encoding="utf-8") as fh:
        return fh.read()


def _extract_siglab_and_esc(html):
    esc_m = re.search(r"function esc\(s\)\{[^\n]+\}", html)
    siglab_m = re.search(r"function drawSigLab\(refill\)\{[\s\S]*?\n\}", html)
    if not esc_m:
        raise AssertionError("Failed to extract single-line function esc(s) from deck/index.html")
    if not siglab_m:
        raise AssertionError("Failed to extract function drawSigLab(refill) from deck/index.html")
    return esc_m.group(0), siglab_m.group(0)


DOM_HARNESS_JS = r"""
function makeSelect() {
  var children = [];
  var selIdx = -1;
  var rebuilds = 0;
  var removeCount = 0;
  var appendCount = 0;
  var sel = {
    tagName: "SELECT",
    onchange: null,
    get options() { return children; },
    get firstChild() { return children.length ? children[0] : null; },
    get selectedIndex() { return selIdx; },
    set selectedIndex(idx) {
      if (idx >= -1 && idx < children.length) {
        selIdx = idx;
      }
    },
    get value() {
      if (selIdx >= 0 && selIdx < children.length) {
        return children[selIdx].value;
      }
      return "";
    },
    set value(v) {
      var sv = String(v);
      for (var i = 0; i < children.length; i++) {
        if (children[i].value === sv) {
          selIdx = i;
          return;
        }
      }
      selIdx = -1;
    },
    removeChild: function(node) {
      var idx = children.indexOf(node);
      if (idx >= 0) {
        children.splice(idx, 1);
        removeCount++;
        if (!children.length) selIdx = -1;
        else if (selIdx >= children.length) selIdx = children.length - 1;
      }
      return node;
    },
    appendChild: function(node) {
      children.push(node);
      appendCount++;
      if (children.length === 1 && selIdx === -1) {
        selIdx = 0;
      }
      return node;
    },
    get innerHTML() {
      throw new Error("Reading sel.innerHTML is forbidden in drawSigLab");
    },
    set innerHTML(_v) {
      rebuilds++;
      throw new Error("Writing sel.innerHTML is forbidden in drawSigLab");
    },
    _stats: function() {
      return {
        removeCount: removeCount,
        appendCount: appendCount,
        innerHtmlWrites: rebuilds,
        optionValues: children.map(function(c) { return c.value; }),
        optionTexts: children.map(function(c) { return c.textContent; }),
        selectedIndex: selIdx,
        value: sel.value
      };
    }
  };
  return sel;
}

function makeCanvas() {
  var ops = [];
  var ctx = {
    fillStyle: "",
    strokeStyle: "",
    lineWidth: 1,
    font: "",
    clearRect: function() { ops.push("clearRect"); },
    fillRect: function() { ops.push("fillRect"); },
    beginPath: function() { ops.push("beginPath"); },
    moveTo: function() { ops.push("moveTo"); },
    lineTo: function() { ops.push("lineTo"); },
    stroke: function() { ops.push("stroke"); },
    fillText: function(txt) { ops.push("fillText:" + txt); }
  };
  return {
    width: 800,
    height: 260,
    getContext: function() { return ctx; },
    _ops: ops
  };
}

var createdTags = [];
var document = {
  createElement: function(tag) {
    createdTags.push(tag);
    return {
      tagName: String(tag).toUpperCase(),
      value: "",
      textContent: ""
    };
  }
};
"""


class TestSigLabDropdown(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = _read_index_html()
        cls.esc_js, cls.siglab_js = _extract_siglab_and_esc(cls.html)

    def _run_node(self, script):
        proc = subprocess.run(
            ["node", "-e", script],
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(proc.stdout)

    def test_selection_persists_across_onchange_and_background_refreshes(self):
        script = (
            DOM_HARNESS_JS
            + "\n"
            + self.esc_js
            + "\n"
            + self.siglab_js
            + r"""
var sel = makeSelect();
var cv = makeCanvas();
var meta = { textContent: "" };
var els = { sigSel: sel, sigC: cv, sigMeta: meta };
function $(id) { return els[id] || null; }

var window = {
  HISTS: {
    "w:aa:bb:cc:dd:ee:01": [[1700000000, -60], [1700000060, -58]],
    "w:aa:bb:cc:dd:ee:02": [[1700000000, -72], [1700000060, -70]],
    "w:aa:bb:cc:dd:ee:03": [[1700000000, -80], [1700000060, -78]]
  },
  INS: {
    contacts: {
      "w:aa:bb:cc:dd:ee:01": { label: "AlphaAP" },
      "w:aa:bb:cc:dd:ee:02": { label: "BravoAP" },
      "w:aa:bb:cc:dd:ee:03": { label: "CharlieAP" }
    }
  }
};

// Initial load (setView('graph') -> drawSigLab(true))
drawSigLab(true);
var afterInit = { stats: sel._stats(), meta: meta.textContent };

// Operator selects 2nd contact and browser fires onchange
sel.value = "w:aa:bb:cc:dd:ee:02";
sel.onchange();
var afterChange = { stats: sel._stats(), meta: meta.textContent };

// Repeated background 30s refreshes with same keys (and updated RSSI samples)
window.HISTS["w:aa:bb:cc:dd:ee:02"].push([1700000120, -66]);
drawSigLab(false);
drawSigLab(false);
var afterBgRefresh = { stats: sel._stats(), meta: meta.textContent };

// Explicit refill (e.g., switching tabs back to GRAPH) keeps selected key
drawSigLab(true);
var afterRefill = { stats: sel._stats(), meta: meta.textContent };

// New contact arrives while selected contact still exists
window.HISTS["w:aa:bb:cc:dd:ee:04"] = [[1700000000, -55], [1700000060, -54]];
window.INS.contacts["w:aa:bb:cc:dd:ee:04"] = { label: "DeltaAP" };
drawSigLab(false);
var afterAdd = { stats: sel._stats(), meta: meta.textContent };

console.log(JSON.stringify({
  afterInit: afterInit,
  afterChange: afterChange,
  afterBgRefresh: afterBgRefresh,
  afterRefill: afterRefill,
  afterAdd: afterAdd
}));
"""
        )
        res = self._run_node(script)

        # Initial load selects index 1 (AlphaAP) and creates placeholder + 3 options
        self.assertEqual(res["afterInit"]["stats"]["selectedIndex"], 1)
        self.assertEqual(res["afterInit"]["stats"]["value"], "w:aa:bb:cc:dd:ee:01")
        self.assertEqual(res["afterInit"]["stats"]["appendCount"], 4)
        self.assertIn("AlphaAP", res["afterInit"]["meta"])

        # onchange keeps BravoAP selected WITHOUT rebuilding options
        self.assertEqual(res["afterChange"]["stats"]["selectedIndex"], 2)
        self.assertEqual(res["afterChange"]["stats"]["value"], "w:aa:bb:cc:dd:ee:02")
        self.assertEqual(res["afterChange"]["stats"]["appendCount"], 4)
        self.assertEqual(res["afterChange"]["stats"]["removeCount"], 0)
        self.assertIn("BravoAP", res["afterChange"]["meta"])

        # Background refreshes keep BravoAP selected WITHOUT rebuilding options
        self.assertEqual(res["afterBgRefresh"]["stats"]["selectedIndex"], 2)
        self.assertEqual(res["afterBgRefresh"]["stats"]["value"], "w:aa:bb:cc:dd:ee:02")
        self.assertEqual(res["afterBgRefresh"]["stats"]["appendCount"], 4)
        self.assertEqual(res["afterBgRefresh"]["stats"]["removeCount"], 0)
        self.assertIn("3 samples", res["afterBgRefresh"]["meta"])

        # Explicit refill rebuilds options via DOM APIs and restores BravoAP
        self.assertEqual(res["afterRefill"]["stats"]["selectedIndex"], 2)
        self.assertEqual(res["afterRefill"]["stats"]["value"], "w:aa:bb:cc:dd:ee:02")
        self.assertEqual(res["afterRefill"]["stats"]["appendCount"], 8)
        self.assertEqual(res["afterRefill"]["stats"]["removeCount"], 4)

        # Adding a 4th contact rebuilds options and still preserves BravoAP
        self.assertEqual(res["afterAdd"]["stats"]["selectedIndex"], 2)
        self.assertEqual(res["afterAdd"]["stats"]["value"], "w:aa:bb:cc:dd:ee:02")
        self.assertEqual(len(res["afterAdd"]["stats"]["optionValues"]), 5)
        self.assertEqual(res["afterAdd"]["stats"]["optionTexts"][4], "DeltaAP")

    def test_key_removal_same_count_replacement_and_empty_hists(self):
        script = (
            DOM_HARNESS_JS
            + "\n"
            + self.esc_js
            + "\n"
            + self.siglab_js
            + r"""
var sel = makeSelect();
var cv = makeCanvas();
var meta = { textContent: "" };
var els = { sigSel: sel, sigC: cv, sigMeta: meta };
function $(id) { return els[id] || null; }

var window = {
  HISTS: {},
  INS: { contacts: {} }
};

// 1. Empty HISTS keeps placeholder selected and shows default prompt
drawSigLab(true);
var whenEmpty = { stats: sel._stats(), meta: meta.textContent };

// 2. Populate two contacts and select the second one
window.HISTS = {
  "w:11:11:11:11:11:01": [[1700000000, -65], [1700000060, -63]],
  "w:22:22:22:22:22:02": [[1700000000, -75], [1700000060, -73]]
};
window.INS.contacts = {
  "w:11:11:11:11:11:01": { label: "First" },
  "w:22:22:22:22:22:02": { label: "Second" }
};
drawSigLab(false);
sel.value = "w:22:22:22:22:22:02";
sel.onchange();
var selectedSecond = { stats: sel._stats(), meta: meta.textContent };

// 3. Replace selected contact with a different key keeping total count == 2
window.HISTS = {
  "w:11:11:11:11:11:01": [[1700000000, -65], [1700000060, -63]],
  "w:33:33:33:33:33:03": [[1700000000, -55], [1700000060, -52]]
};
window.INS.contacts["w:33:33:33:33:33:03"] = { label: "Third" };
drawSigLab(false);
var afterSameCountReplace = { stats: sel._stats(), meta: meta.textContent };

// 4. Replace non-selected contact while keeping total count == 2 and selected contact intact
window.HISTS = {
  "w:11:11:11:11:11:01": [[1700000000, -65], [1700000060, -63]],
  "w:44:44:44:44:44:04": [[1700000000, -50], [1700000060, -49]]
};
window.INS.contacts["w:44:44:44:44:44:04"] = { label: "Fourth" };
drawSigLab(false);
var afterNonSelectedSameCountReplace = { stats: sel._stats(), meta: meta.textContent };

// 5. All contacts disappear -> back to placeholder
window.HISTS = {};
drawSigLab(false);
var afterCleared = { stats: sel._stats(), meta: meta.textContent };

console.log(JSON.stringify({
  whenEmpty: whenEmpty,
  selectedSecond: selectedSecond,
  afterSameCountReplace: afterSameCountReplace,
  afterNonSelectedSameCountReplace: afterNonSelectedSameCountReplace,
  afterCleared: afterCleared
}));
"""
        )
        res = self._run_node(script)

        self.assertEqual(res["whenEmpty"]["stats"]["selectedIndex"], 0)
        self.assertEqual(res["whenEmpty"]["stats"]["value"], "")
        self.assertEqual(res["whenEmpty"]["stats"]["optionValues"], [""])
        self.assertEqual(res["whenEmpty"]["meta"], "pick a contact · full RSSI history")

        self.assertEqual(res["selectedSecond"]["stats"]["value"], "w:22:22:22:22:22:02")

        # Selected key removed and replaced at same count -> stale detected, falls back to index 1
        self.assertEqual(res["afterSameCountReplace"]["stats"]["selectedIndex"], 1)
        self.assertEqual(res["afterSameCountReplace"]["stats"]["value"], "w:11:11:11:11:11:01")
        self.assertEqual(
            res["afterSameCountReplace"]["stats"]["optionValues"],
            ["", "w:11:11:11:11:11:01", "w:33:33:33:33:33:03"],
        )

        # Non-selected key replaced at same count -> stale detected, options updated, First stays selected
        self.assertEqual(res["afterNonSelectedSameCountReplace"]["stats"]["selectedIndex"], 1)
        self.assertEqual(res["afterNonSelectedSameCountReplace"]["stats"]["value"], "w:11:11:11:11:11:01")
        self.assertEqual(
            res["afterNonSelectedSameCountReplace"]["stats"]["optionValues"],
            ["", "w:11:11:11:11:11:01", "w:44:44:44:44:44:04"],
        )

        # All contacts cleared -> placeholder selected and default meta restored
        self.assertEqual(res["afterCleared"]["stats"]["selectedIndex"], 0)
        self.assertEqual(res["afterCleared"]["stats"]["value"], "")
        self.assertEqual(res["afterCleared"]["meta"], "pick a contact · full RSSI history")

    def test_quote_and_markup_safety_and_esc_helper(self):
        script = (
            DOM_HARNESS_JS
            + "\n"
            + self.esc_js
            + "\n"
            + self.siglab_js
            + r"""
var sel = makeSelect();
var cv = makeCanvas();
var meta = { textContent: "" };
var els = { sigSel: sel, sigC: cv, sigMeta: meta };
function $(id) { return els[id] || null; }

var nastyKey = 'w:aa"><img src=x onerror=alert(1)>';
var nastyLabel = 'Bob\'s "Lab" <script>&</script>';
var window = {
  HISTS: {},
  INS: { contacts: {} }
};
window.HISTS[nastyKey] = [[1700000000, -61], [1700000060, -59]];
window.INS.contacts[nastyKey] = { label: nastyLabel };

drawSigLab(true);
// Selecting the nasty key via onchange should not rebuild or break
sel.onchange();

console.log(JSON.stringify({
  stats: sel._stats(),
  createdTags: createdTags,
  meta: meta.textContent,
  escAll: esc('& < > " \''),
  escNull: esc(null),
  escUndef: esc(undefined),
  escPayload: esc('"><img src=x onerror=\'alert(1)\'>')
}));
"""
        )
        res = self._run_node(script)

        self.assertEqual(res["stats"]["innerHtmlWrites"], 0)
        self.assertEqual(res["createdTags"], ["option", "option"])
        self.assertEqual(res["stats"]["optionValues"], ["", 'w:aa"><img src=x onerror=alert(1)>'])
        self.assertEqual(res["stats"]["optionTexts"], ["-- select contact --", 'Bob\'s "Lab" <script>&</script>'])
        self.assertEqual(res["stats"]["value"], 'w:aa"><img src=x onerror=alert(1)>')

        self.assertEqual(res["escAll"], "&amp; &lt; &gt; &quot; &#39;")
        self.assertEqual(res["escNull"], "-")
        self.assertEqual(res["escUndef"], "-")
        self.assertEqual(res["escPayload"], "&quot;&gt;&lt;img src=x onerror=&#39;alert(1)&#39;&gt;")

    def test_es5_syntax_and_single_line_esc(self):
        # Single-line esc() contract required by test_pres_ledger.py and test_insights_slope_gating.py
        self.assertNotIn("\n", self.esc_js)
        self.assertRegex(self.esc_js, r"^function esc\(s\)\{[^\n]+\}$")

        # Verify no ES6+ constructs in esc() or drawSigLab()
        combined = self.esc_js + "\n" + self.siglab_js
        self.assertNotRegex(combined, r"\b(const|let|class)\b")
        self.assertNotIn("=>", combined)
        self.assertNotIn("`", combined)
        self.assertNotIn("innerHTML", self.siglab_js)

        # Parse in Node to verify syntactic validity
        proc = subprocess.run(
            ["node", "-e", "new Function(" + json.dumps(combined) + "); console.log('OK');"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(proc.stdout.strip(), "OK")

    def test_duplicate_siglab_timer_removed(self):
        # No standalone setInterval should call drawSigLab directly
        standalone_timers = re.findall(r"setInterval\([^\n]*drawSigLab\([^\n]*\)", self.html)
        self.assertEqual(standalone_timers, [])

        # fm() still fetches /api/hists (1440m on graph/fx) and invokes drawSigLab(false) on graph view
        self.assertRegex(
            self.html,
            r'function fm\(\)\{[\s\S]*?/api/hists[\s\S]*?fetch\(hUrl\)[\s\S]*?if\(VIEW==="graph"\)\{[^}]*drawSigLab\(false\);\}',
        )
        # 30s fm() timer still covers graph view
        self.assertRegex(
            self.html,
            r'setInterval\(function\(\)\{if\(!document\.hidden&&\(VIEW==="hud"\|\|VIEW==="fx"\|\|VIEW==="graph"\)\)fm\(\);\},30000\)',
        )


def _extract_tschart_and_reftime(html):
    ref_m = re.search(r"function refTimeS\(\)\{[^\n]+\}", html)
    ts_m = re.search(r"var TSChart=\(function\(\)\{[\s\S]*?\n\}\)\(\);", html)
    if not ref_m:
        raise AssertionError("Failed to extract function refTimeS() from deck/index.html")
    if not ts_m:
        raise AssertionError("Failed to extract var TSChart from deck/index.html")
    return ref_m.group(0), ts_m.group(0)


def _extract_tm_handlers(html):
    tm_m = re.search(
        r"var TM_HISTS=null;[\s\S]*?function tmClose\(restoreFocus\)\{[\s\S]*?\n\}",
        html,
    )
    if not tm_m:
        raise AssertionError("Failed to extract Time Machine handlers from deck/index.html")
    return tm_m.group(0)


DETAILED_CANVAS_JS = r"""
function makeDetailedCanvas(w, h) {
  var ops = [];
  var ctx = {
    fillStyle: "",
    strokeStyle: "",
    lineWidth: 1,
    font: "",
    textAlign: "left",
    measureText: function(txt) { return { width: String(txt).length * 6 }; },
    clearRect: function(x, y, cw, ch) { ops.push({ op: "clearRect", x: x, y: y, w: cw, h: ch }); },
    fillRect: function(x, y, cw, ch) { ops.push({ op: "fillRect", x: x, y: y, w: cw, h: ch, fillStyle: ctx.fillStyle }); },
    beginPath: function() { ops.push({ op: "beginPath" }); },
    moveTo: function(x, y) { ops.push({ op: "moveTo", x: x, y: y }); },
    lineTo: function(x, y) { ops.push({ op: "lineTo", x: x, y: y }); },
    stroke: function() { ops.push({ op: "stroke", strokeStyle: ctx.strokeStyle }); },
    fillText: function(txt, x, y) { ops.push({ op: "fillText", text: String(txt), x: x, y: y, align: ctx.textAlign }); }
  };
  return {
    width: w || 800,
    height: h || 260,
    getContext: function() { return ctx; },
    _ops: ops
  };
}
"""


class TestSigLabHardening(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = _read_index_html()
        cls.esc_js, cls.siglab_js = _extract_siglab_and_esc(cls.html)
        cls.reftime_js, cls.tschart_js = _extract_tschart_and_reftime(cls.html)
        cls.tm_js = _extract_tm_handlers(cls.html)

    def _run_node(self, script):
        proc = subprocess.run(
            ["node", "-e", script],
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(proc.stdout)

    def test_null_and_nonfinite_rssi_filtered_without_zero_dbm_spike(self):
        for use_tschart in (True, False):
            with self.subTest(use_tschart=use_tschart):
                prefix = (
                    DOM_HARNESS_JS
                    + "\n"
                    + DETAILED_CANVAS_JS
                    + "\n"
                    + (self.reftime_js + "\n" + self.tschart_js + "\n" if use_tschart else "")
                    + self.esc_js
                    + "\n"
                    + self.siglab_js
                )
                script = prefix + r"""
var NOW = 1700001000 * 1000;
var sel = makeSelect();
var cv = makeDetailedCanvas(800, 260);
var meta = { textContent: "" };
var els = { sigSel: sel, sigC: cv, sigMeta: meta };
function $(id) { return els[id] || null; }

var window = {
  HISTS: {
    "w:aa:bb:cc:dd:ee:01": [
      [1700000000, -72],
      [1700000060, null],
      [1700000120, -68],
      [1700000180, NaN],
      [1700000240, Infinity],
      [1700000300, -64]
    ],
    "w:aa:bb:cc:dd:ee:02": [
      [1700000000, null],
      [1700000060, -70],
      [1700000120, undefined]
    ]
  },
  INS: { contacts: { "w:aa:bb:cc:dd:ee:01": { label: "NullTestAP" } } }
};

drawSigLab(true);
var res1 = {
  meta: meta.textContent,
  texts: cv._ops.filter(function(o) { return o.op === "fillText"; }).map(function(o) { return o.text; }),
  pathPts: cv._ops.filter(function(o) { return o.op === "moveTo" || o.op === "lineTo"; })
};

cv._ops.length = 0;
sel.value = "w:aa:bb:cc:dd:ee:02";
drawSigLab(false);
var res2 = {
  meta: meta.textContent,
  strokes: cv._ops.filter(function(o) { return o.op === "stroke"; }).length
};

console.log(JSON.stringify({ res1: res1, res2: res2 }));
"""
                out = self._run_node(script)
                r1 = out["res1"]
                self.assertEqual(r1["meta"], "NullTestAP · 3 samples · -72..-64dBm")
                self.assertNotIn("null", r1["meta"])
                self.assertIn("max -64dBm", r1["texts"])
                self.assertIn("min -72dBm", r1["texts"])
                # Exactly 3 valid points plotted, all finite y values
                self.assertEqual(len(r1["pathPts"]), 3)
                for pt in r1["pathPts"]:
                    self.assertTrue(isinstance(pt["x"], (int, float)))
                    self.assertTrue(isinstance(pt["y"], (int, float)))

                r2 = out["res2"]
                self.assertEqual(r2["meta"], "w:aa:bb:cc:dd:ee:02 · no series")
                self.assertEqual(r2["strokes"], 0)

    def test_six_hour_outage_lifts_pen_and_short_window_stays_continuous(self):
        for use_tschart in (True, False):
            with self.subTest(use_tschart=use_tschart):
                prefix = (
                    DOM_HARNESS_JS
                    + "\n"
                    + DETAILED_CANVAS_JS
                    + "\n"
                    + (self.reftime_js + "\n" + self.tschart_js + "\n" if use_tschart else "")
                    + self.esc_js
                    + "\n"
                    + self.siglab_js
                )
                script = prefix + r"""
var NOW = 1700030000 * 1000;
var sel = makeSelect();
var cv = makeDetailedCanvas(800, 260);
var meta = { textContent: "" };
var els = { sigSel: sel, sigC: cv, sigMeta: meta };
function $(id) { return els[id] || null; }

var window = {
  HISTS: {
    "w:gap:outage": [
      [1700000000, -70],
      [1700000600, -68],
      // 6-hour (21600s) outage > 1800s gapSec
      [1700022200, -62],
      [1700022800, -60]
    ],
    "w:short:win": [
      [1700000000, -70],
      [1700000900, -68],
      [1700001800, -66]
    ]
  },
  INS: { contacts: {} }
};

drawSigLab(true);
var gapMoves = cv._ops.filter(function(o) { return o.op === "moveTo"; });
var gapLines = cv._ops.filter(function(o) { return o.op === "lineTo"; });

cv._ops.length = 0;
sel.value = "w:short:win";
drawSigLab(false);
var shortMoves = cv._ops.filter(function(o) { return o.op === "moveTo"; });
var shortLines = cv._ops.filter(function(o) { return o.op === "lineTo"; });

console.log(JSON.stringify({
  gapMoves: gapMoves.length,
  gapLines: gapLines.length,
  shortMoves: shortMoves.length,
  shortLines: shortLines.length
}));
"""
                out = self._run_node(script)
                self.assertEqual(out["gapMoves"], 2)
                self.assertEqual(out["gapLines"], 2)
                self.assertEqual(out["shortMoves"], 1)
                self.assertEqual(out["shortLines"], 2)

    def test_unsorted_nan_timestamps_and_zero_span_handled_safely(self):
        for use_tschart in (True, False):
            with self.subTest(use_tschart=use_tschart):
                prefix = (
                    DOM_HARNESS_JS
                    + "\n"
                    + DETAILED_CANVAS_JS
                    + "\n"
                    + (self.reftime_js + "\n" + self.tschart_js + "\n" if use_tschart else "")
                    + self.esc_js
                    + "\n"
                    + self.siglab_js
                )
                script = prefix + r"""
var NOW = 1700001000 * 1000;
var sel = makeSelect();
var cv = makeDetailedCanvas(800, 260);
var meta = { textContent: "" };
var els = { sigSel: sel, sigC: cv, sigMeta: meta };
function $(id) { return els[id] || null; }

var window = {
  HISTS: {
    "w:unsorted": [
      [1700000300, -60],
      [NaN, -50],
      [1700000000, -80],
      [Infinity, -40],
      [1700000150, -70]
    ],
    "w:allnan": [
      [NaN, -60],
      [NaN, -65]
    ],
    "w:zerospan": [
      [1700000500, -70],
      [1700000500, -65]
    ]
  },
  INS: { contacts: {} }
};

drawSigLab(true);
var unsortedPts = cv._ops.filter(function(o) { return o.op === "moveTo" || o.op === "lineTo"; });
var unsortedMeta = meta.textContent;

cv._ops.length = 0;
sel.value = "w:allnan";
drawSigLab(false);
var allNanMeta = meta.textContent;

cv._ops.length = 0;
sel.value = "w:zerospan";
drawSigLab(false);
var zeroSpanMeta = meta.textContent;
var zeroSpanOps = cv._ops.filter(function(o) { return o.op === "moveTo" || o.op === "lineTo" || o.op === "fillRect"; });

console.log(JSON.stringify({
  unsortedPts: unsortedPts,
  unsortedMeta: unsortedMeta,
  allNanMeta: allNanMeta,
  zeroSpanMeta: zeroSpanMeta,
  zeroSpanOps: zeroSpanOps
}));
"""
                out = self._run_node(script)
                self.assertEqual(out["unsortedMeta"], "w:unsorted · 3 samples · -80..-60dBm")
                xs = [p["x"] for p in out["unsortedPts"]]
                self.assertEqual(len(xs), 3)
                self.assertTrue(xs[0] < xs[1] < xs[2])
                for x in xs:
                    self.assertGreaterEqual(x, 30)
                    self.assertLessEqual(x, 770)

                self.assertEqual(out["allNanMeta"], "w:allnan · no series")
                self.assertEqual(out["zeroSpanMeta"], "w:zerospan · 2 samples · -70..-65dBm")
                for op in out["zeroSpanOps"]:
                    self.assertIsNotNone(op["x"])
                    self.assertIsNotNone(op["y"])

    def test_time_machine_hists_cutoff_and_nonfinite_guard(self):
        script = (
            DOM_HARNESS_JS
            + "\n"
            + DETAILED_CANVAS_JS
            + "\n"
            + self.reftime_js
            + "\n"
            + self.tschart_js
            + "\n"
            + self.esc_js
            + "\n"
            + self.siglab_js
            + r"""
var NOW = 1700010000 * 1000;
var sel = makeSelect();
var cv = makeDetailedCanvas(800, 260);
var meta = { textContent: "" };
var els = { sigSel: sel, sigC: cv, sigMeta: meta };
function $(id) { return els[id] || null; }

var HISTS = {
  "w:ap:live": [
    [1700009000, -50],
    [1700009900, -48]
  ]
};
var TM_HISTS = {
  "w:ap:live": [
    [1700000000, -82],
    [1700000300, -78],
    [1700000600, -74],
    [1700005000, -40]
  ]
};
var TM = { on: true, t: 1700000600 };
var window = { INS: { contacts: { "w:ap:live": { label: "ReplayAP" } } } };

// 1. Replay active -> reads TM_HISTS and excludes ts > TM.t (the -40 sample at 1700005000)
drawSigLab(true);
var replayMeta = meta.textContent;
var replayTicks = cv._ops.filter(function(o) { return o.op === "fillText"; }).map(function(o) { return o.text; });

// 2. Replay active with non-finite TM.t -> zero valid points (no live leak)
TM.t = NaN;
cv._ops.length = 0;
drawSigLab(false);
var badTmMeta = meta.textContent;
var badTmStrokes = cv._ops.filter(function(o) { return o.op === "stroke"; }).length;

// 3. Replay off -> falls back to live HISTS
TM.on = false;
TM.t = 0;
cv._ops.length = 0;
drawSigLab(false);
var liveMeta = meta.textContent;

console.log(JSON.stringify({
  replayMeta: replayMeta,
  replayTicks: replayTicks,
  badTmMeta: badTmMeta,
  badTmStrokes: badTmStrokes,
  liveMeta: liveMeta
}));
"""
        )
        out = self._run_node(script)
        self.assertEqual(out["replayMeta"], "ReplayAP · 3 samples · -82..-74dBm")
        self.assertIn("NOW", out["replayTicks"])
        self.assertEqual(out["badTmMeta"], "w:ap:live · no series")
        self.assertEqual(out["badTmStrokes"], 0)
        self.assertEqual(out["liveMeta"], "ReplayAP · 2 samples · -50..-48dBm")

    def test_time_machine_handlers_redraw_siglab_on_graph_view_only(self):
        script = (
            r"""
var els = {
  tmrail: { style: { display: "none" } },
  tmBtn: { className: "", setAttribute: function() {}, focus: function() {} },
  tmpb: { textContent: "", setAttribute: function() {} },
  tmv: { textContent: "" },
  tmsl: { value: 0, setAttribute: function() {}, oninput: null },
  tmlv: { onclick: null },
  tmClose: { onclick: null }
};
function $(id) { return els[id] || null; }
var VIEW = "graph";
var M = {};
var HISTS_REV = 0;
var renderCalls = 0;
var sigLabCalls = [];
function render() { renderCalls++; }
function drawSigLab(refill) { sigLabCalls.push({ view: VIEW, refill: refill, tmOn: TM.on, hasTmHists: !!TM_HISTS }); }
var pendingFetch = [];
function fetch(url) {
  return {
    then: function(onOk) {
      var p = { onOk: onOk, next: null };
      pendingFetch.push({ url: url, p: p });
      return {
        then: function(onJson) {
          p.next = onJson;
          return { catch: function() {} };
        }
      };
    }
  };
}
function resolveNextFetch(payload) {
  var item = pendingFetch.shift();
  var res = item.p.onOk({ ok: true, json: function() { return payload; } });
  item.p.next(res);
}
"""
            + "\n"
            + self.tm_js
            + r"""
// 1. tmSet(30) on graph view -> sync redraw + async redraw after /api/hists?mins=1440 loads
tmSet(30);
var afterTmSetSync = sigLabCalls.slice();
resolveNextFetch({ "w:1": [[1700000000, -70], [1700000060, -68]] });
var afterTmSetAsync = sigLabCalls.slice();

// 2. tmLive() on graph view -> redraws with TM.on=false
sigLabCalls.length = 0;
tmLive();
var afterTmLive = sigLabCalls.slice();

// 3. tmClose(false) when TM.on was false -> does NOT redraw
sigLabCalls.length = 0;
tmClose(false);
var afterTmCloseWhenOff = sigLabCalls.slice();

// 4. tmClose(false) when TM.on was true -> redraws
tmSet(45);
sigLabCalls.length = 0;
tmClose(false);
var afterTmCloseWhenOn = sigLabCalls.slice();

// 5. Non-graph view -> tmSet / tmLive / tmClose do NOT call drawSigLab
VIEW = "hud";
sigLabCalls.length = 0;
tmSet(20);
resolveNextFetch({ "w:1": [[1700000000, -70], [1700000060, -68]] });
tmLive();
tmSet(15);
tmClose(false);
var onHudCalls = sigLabCalls.slice();

console.log(JSON.stringify({
  afterTmSetSync: afterTmSetSync,
  afterTmSetAsync: afterTmSetAsync,
  afterTmLive: afterTmLive,
  afterTmCloseWhenOff: afterTmCloseWhenOff,
  afterTmCloseWhenOn: afterTmCloseWhenOn,
  onHudCalls: onHudCalls
}));
"""
        )
        out = self._run_node(script)
        self.assertEqual(len(out["afterTmSetSync"]), 1)
        self.assertEqual(out["afterTmSetSync"][0]["refill"], False)
        self.assertEqual(out["afterTmSetSync"][0]["tmOn"], True)

        self.assertEqual(len(out["afterTmSetAsync"]), 2)
        self.assertEqual(out["afterTmSetAsync"][1]["refill"], False)
        self.assertEqual(out["afterTmSetAsync"][1]["hasTmHists"], True)

        self.assertEqual(len(out["afterTmLive"]), 1)
        self.assertEqual(out["afterTmLive"][0]["refill"], False)
        self.assertEqual(out["afterTmLive"][0]["tmOn"], False)

        self.assertEqual(out["afterTmCloseWhenOff"], [])

        self.assertEqual(len(out["afterTmCloseWhenOn"]), 1)
        self.assertEqual(out["afterTmCloseWhenOn"][0]["refill"], False)
        self.assertEqual(out["afterTmCloseWhenOn"][0]["tmOn"], False)

        self.assertEqual(out["onHudCalls"], [])

        # Confirm render() does not invoke drawSigLab
        render_m = re.search(r"function render\(\)\{[\s\S]*?\n\}", self.html)
        self.assertIsNotNone(render_m)
        self.assertNotIn("drawSigLab", render_m.group(0))

    def test_chrome56_es5_syntax_for_siglab_tschart_and_tm_handlers(self):
        combined = "\n".join([self.reftime_js, self.tschart_js, self.tm_js, self.siglab_js])
        self.assertNotRegex(combined, r"\b(const|let|class)\b")
        self.assertNotIn("=>", combined)
        self.assertNotIn("`", combined)
        self.assertNotIn("innerHTML", self.siglab_js)
        proc = subprocess.run(
            ["node", "-e", "new Function(" + json.dumps(combined) + "); console.log('OK');"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(proc.stdout.strip(), "OK")


if __name__ == "__main__":
    unittest.main()
