"""Regression tests for LTE sparkline scaling, stroke colors, and Time Machine sanitization in updateSparkNode."""

import json
import os
import re
import shutil
import subprocess
import unittest

from tests.test_terrain_and_boot_perf import _extract_function_body

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX_HTML = os.path.join(REPO_ROOT, "deck", "index.html")


def _extract_function_full(html, signature):
    body = _extract_function_body(html, signature)
    return signature + body


def _strip_js_strings_and_comments(src):
    pattern = re.compile(
        r"//[^\n]*|/\*[\s\S]*?\*/|'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\""
    )
    return pattern.sub(" ", src)


def _run_node_vm(spark_fn_src, js_body):
    node_bin = shutil.which("node")
    if not node_bin:
        raise RuntimeError("node is required for JS VM verification")
    harness = r"""
var vm = require("vm");

function makeEl() {
  var attrs = {};
  return {
    style: { display: "" },
    attrs: attrs,
    setAttribute: function(k, v) { attrs[k] = String(v); },
    getAttribute: function(k) { return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; }
  };
}

function makeRow() {
  var spSvg = makeEl();
  var spLine = makeEl();
  var spPath = makeEl();
  spPath.style.display = "none";
  return {
    spSvg: spSvg,
    spLine: spLine,
    spPath: spPath,
    spVis: true,
    spFlat: true,
    spRev: -1,
    spKey: null,
    spLen: -1,
    spLastTs: -1,
    spLastRaw: null,
    spD: null,
    spCol: null
  };
}

function parseCoords(d) {
  if (!d) return [];
  return d.split(" ").map(function(cmd) {
    var parts = cmd.slice(1).split(",");
    return [parseFloat(parts[0]), parseFloat(parts[1])];
  });
}

var ctx = {
  TM: { on: false, t: 0 },
  TM_HISTS: null,
  HISTS: {},
  HISTS_REV: 1,
  makeRow: makeRow,
  parseCoords: parseCoords
};
vm.createContext(ctx);
vm.runInContext(SPARK_SRC, ctx);
var result = vm.runInContext("(function(){\n" + TEST_BODY + "\n})()", ctx);
process.stdout.write(JSON.stringify(result));
"""
    script = (
        "var SPARK_SRC = "
        + json.dumps(spark_fn_src)
        + ";\nvar TEST_BODY = "
        + json.dumps(js_body)
        + ";\n"
        + harness
    )
    proc = subprocess.run(
        [node_bin, "-e", script],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


class TestHudSparklineScalingAndTM(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()
        cls.spark_src = _extract_function_full(
            cls.html, "function updateSparkNode(row,skey)"
        )

    def test_strict_chrome56_es5_syntax(self):
        stripped = _strip_js_strings_and_comments(self.spark_src)
        forbidden = [
            (r"\bconst\b", "const"),
            (r"\blet\b", "let"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
            (r"\bNumber\.isFinite\b", "Number.isFinite"),
            (r"\.startsWith\b", "String.prototype.startsWith"),
            (r"\.\.\.", "spread/rest operator"),
        ]
        for pat, label in forbidden:
            self.assertIsNone(
                re.search(pat, stripped),
                f"ES5 violation ({label}) found in updateSparkNode",
            )

        acorn_bin = shutil.which("acorn")
        if acorn_bin:
            proc = subprocess.run(
                [acorn_bin, "--ecma5", "--silent"],
                input=self.spark_src,
                capture_output=True,
                text=True,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"acorn --ecma5 failed on updateSparkNode: {proc.stderr}",
            )

    def test_lte_weak_rsrp_scaling_and_dynamic_expansion(self):
        res = _run_node_vm(
            self.spark_src,
            """
            HISTS["c:101"] = [[1000, -125], [1060, -115], [1120, -106]];
            var r1 = makeRow();
            updateSparkNode(r1, "c:101");

            // Below -130 dBm and above -70 dBm should expand bounds in 10 dBm steps (-140..-60)
            HISTS["c:102"] = [[1000, -135], [1060, -100], [1120, -62]];
            var r2 = makeRow();
            updateSparkNode(r2, "c:102");

            return {
              r1Flat: r1.spFlat,
              r1D: r1.spD,
              r1Coords: parseCoords(r1.spD),
              r1Col: r1.spCol,
              r2Flat: r2.spFlat,
              r2D: r2.spD,
              r2Coords: parseCoords(r2.spD),
              r2Col: r2.spCol
            };
            """,
        )
        self.assertFalse(res["r1Flat"])
        ys1 = [pt[1] for pt in res["r1Coords"]]
        # Default LTE bounds [-130, -70]: -125 -> 13.0, -115 -> 11.0, -106 -> 9.2
        self.assertEqual(ys1, [13.0, 11.0, 9.2])
        self.assertTrue(all(y < 14.0 for y in ys1))
        self.assertEqual(res["r1Col"], "#8b97ad")

        self.assertFalse(res["r2Flat"])
        ys2 = [pt[1] for pt in res["r2Coords"]]
        # Expanded LTE bounds [-140, -60] (span 80): -135 -> 13.3, -100 -> 8.0, -62 -> 2.3
        self.assertEqual(ys2, [13.3, 8.0, 2.3])
        self.assertEqual(res["r2Col"], "#2dccd3")

    def test_lte_and_wifi_stroke_color_thresholds(self):
        res = _run_node_vm(
            self.spark_src,
            """
            function colorFor(skey, lastVal) {
              HISTS[skey] = [[1000, -100], [1060, lastVal]];
              HISTS_REV++;
              var r = makeRow();
              updateSparkNode(r, skey);
              return r.spCol;
            }
            return {
              lteStrong: colorFor("c:1", -89),
              lteAt90: colorFor("c:2", -90),
              lteMid: colorFor("c:3", -104),
              lteAt105: colorFor("c:4", -105),
              lteWeak: colorFor("c:5", -118),
              wifiStrong: colorFor("w:aa", -61),
              wifiAt62: colorFor("w:bb", -62),
              wifiMid: colorFor("w:cc", -79),
              wifiAt80: colorFor("w:dd", -80),
              wifiWeak: colorFor("w:ee", -92)
            };
            """,
        )
        self.assertEqual(res["lteStrong"], "#2dccd3")
        self.assertEqual(res["lteAt90"], "#009ca6")
        self.assertEqual(res["lteMid"], "#009ca6")
        self.assertEqual(res["lteAt105"], "#8b97ad")
        self.assertEqual(res["lteWeak"], "#8b97ad")

        self.assertEqual(res["wifiStrong"], "#2dccd3")
        self.assertEqual(res["wifiAt62"], "#009ca6")
        self.assertEqual(res["wifiMid"], "#009ca6")
        self.assertEqual(res["wifiAt80"], "#8b97ad")
        self.assertEqual(res["wifiWeak"], "#8b97ad")

    def test_wifi_bounds_preserved_and_recycled_row_recomputes(self):
        res = _run_node_vm(
            self.spark_src,
            """
            // Identical series for Wi-Fi and LTE on the same recycled row DOM node
            var sharedPts = [[1000, -95], [1060, -85]];
            HISTS["w:aa:bb"] = sharedPts.slice();
            HISTS["c:200"] = sharedPts.slice();

            var row = makeRow();
            updateSparkNode(row, "w:aa:bb");
            var wifiSnap = {
              d: row.spD,
              coords: parseCoords(row.spD),
              col: row.spCol,
              key: row.spKey
            };

            // Recycle same row with identical rev, length, lastTs, lastRaw but new skey
            updateSparkNode(row, "c:200");
            var lteSnap = {
              d: row.spD,
              coords: parseCoords(row.spD),
              col: row.spCol,
              key: row.spKey
            };
            return { wifi: wifiSnap, lte: lteSnap };
            """,
        )
        # Wi-Fi bounds [-105, -35] (span 70): -95 -> 12.3, -85 -> 10.6; -85 <= -80 -> #8b97ad
        self.assertEqual(res["wifi"]["coords"], [[1.0, 12.3], [59.0, 10.6]])
        self.assertEqual(res["wifi"]["col"], "#8b97ad")
        self.assertEqual(res["wifi"]["key"], "w:aa:bb")

        # LTE bounds [-130, -70] (span 60): -95 -> 7.0, -85 -> 5.0; -85 > -90 -> #2dccd3
        self.assertEqual(res["lte"]["coords"], [[1.0, 7.0], [59.0, 5.0]])
        self.assertEqual(res["lte"]["col"], "#2dccd3")
        self.assertEqual(res["lte"]["key"], "c:200")

    def test_tm_null_midpoints_unsorted_inputs_and_subsecond_cache(self):
        res = _run_node_vm(
            self.spark_src,
            """
            // 1. Null and non-finite midpoints must not truncate valid past samples under TM.on
            TM.on = true;
            TM.t = 1300;
            TM_HISTS = {
              "c:300": [
                [1000, -120],
                null,
                [1100, NaN],
                [1150, -110],
                [Infinity, -95],
                [1250, -88],
                [1400, -75]
              ]
            };
            var rNull = makeRow();
            updateSparkNode(rNull, "c:300");

            // 2. Unsorted replay array: must exclude future (> TM.t) and sort past ascending
            TM.t = 1200;
            TM_HISTS["c:301"] = [
              [1300, -70],
              [1150, -85],
              [1000, -120],
              [1250, -72],
              [1100, -100]
            ];
            var rUnsorted = makeRow();
            updateSparkNode(rUnsorted, "c:301");

            // 3. Sub-second TM.t precision invalidates cache without flooring
            TM_HISTS["w:sub"] = [
              [1000.0, -90],
              [1000.2, -85],
              [1000.5, -55]
            ];
            var rSub = makeRow();
            TM.t = 1000.3;
            updateSparkNode(rSub, "w:sub");
            var subBefore = {
              len: rSub.spLen,
              lastTs: rSub.spLastTs,
              lastRaw: rSub.spLastRaw,
              col: rSub.spCol,
              rev: rSub.spRev
            };
            TM.t = 1000.7;
            updateSparkNode(rSub, "w:sub");
            var subAfter = {
              len: rSub.spLen,
              lastTs: rSub.spLastTs,
              lastRaw: rSub.spLastRaw,
              col: rSub.spCol,
              rev: rSub.spRev
            };

            return {
              rNull: {
                flat: rNull.spFlat,
                len: rNull.spLen,
                lastTs: rNull.spLastTs,
                lastRaw: rNull.spLastRaw,
                col: rNull.spCol,
                coords: parseCoords(rNull.spD)
              },
              rUnsorted: {
                flat: rUnsorted.spFlat,
                len: rUnsorted.spLen,
                lastTs: rUnsorted.spLastTs,
                lastRaw: rUnsorted.spLastRaw,
                col: rUnsorted.spCol,
                coords: parseCoords(rUnsorted.spD)
              },
              subBefore: subBefore,
              subAfter: subAfter
            };
            """,
        )
        # Null midpoint test: 3 valid points <= 1300: (1000,-120), (1150,-110), (1250,-88)
        self.assertFalse(res["rNull"]["flat"])
        self.assertEqual(res["rNull"]["len"], 3)
        self.assertEqual(res["rNull"]["lastTs"], 1250)
        self.assertEqual(res["rNull"]["lastRaw"], -88)
        self.assertEqual(res["rNull"]["col"], "#2dccd3")
        self.assertEqual(len(res["rNull"]["coords"]), 3)

        # Unsorted test: 3 valid points <= 1200 sorted: (1000,-120), (1100,-100), (1150,-85)
        self.assertFalse(res["rUnsorted"]["flat"])
        self.assertEqual(res["rUnsorted"]["len"], 3)
        self.assertEqual(res["rUnsorted"]["lastTs"], 1150)
        self.assertEqual(res["rUnsorted"]["lastRaw"], -85)
        self.assertEqual(res["rUnsorted"]["col"], "#2dccd3")
        # X coordinates must be strictly ascending
        xs = [pt[0] for pt in res["rUnsorted"]["coords"]]
        self.assertEqual(xs, sorted(xs))
        self.assertEqual(xs[0], 1.0)
        self.assertEqual(xs[-1], 59.0)

        # Sub-second TM.t cache invalidation
        self.assertEqual(res["subBefore"]["len"], 2)
        self.assertEqual(res["subBefore"]["lastTs"], 1000.2)
        self.assertEqual(res["subBefore"]["lastRaw"], -85)
        self.assertEqual(res["subBefore"]["col"], "#8b97ad")
        self.assertEqual(res["subAfter"]["len"], 3)
        self.assertEqual(res["subAfter"]["lastTs"], 1000.5)
        self.assertEqual(res["subAfter"]["lastRaw"], -55)
        self.assertEqual(res["subAfter"]["col"], "#2dccd3")
        self.assertNotEqual(res["subBefore"]["rev"], res["subAfter"]["rev"])

    def test_edge_cases_flat_fallback_and_visibility(self):
        res = _run_node_vm(
            self.spark_src,
            """
            // Prime a row with a valid sparkline first so transitions to spFlat=true are exercised
            function primedRow() {
              TM.on = false;
              TM.t = 0;
              TM_HISTS = null;
              HISTS["c:ok"] = [[1000, -110], [1060, -95]];
              HISTS_REV++;
              var r = makeRow();
              updateSparkNode(r, "c:ok");
              return r;
            }

            // 1. Non-finite TM.t while TM.on = true
            var rNan = primedRow();
            TM.on = true; TM.t = NaN;
            updateSparkNode(rNan, "c:ok");

            var rInf = primedRow();
            TM.on = true; TM.t = Infinity;
            updateSparkNode(rInf, "c:ok");

            var rNullT = primedRow();
            TM.on = true; TM.t = null;
            updateSparkNode(rNullT, "c:ok");

            // 2. Empty / null pts
            var rEmpty = primedRow();
            HISTS["c:empty"] = [];
            updateSparkNode(rEmpty, "c:empty");

            var rNullPts = primedRow();
            HISTS["c:null"] = null;
            updateSparkNode(rNullPts, "c:null");

            // 3. Fewer than 2 valid points
            var rOne = primedRow();
            HISTS["c:one"] = [[1000, -100], [1060, null], null];
            updateSparkNode(rOne, "c:one");

            // 4. Zero tSpan
            var rZeroSpan = primedRow();
            HISTS["c:zero"] = [[1000, -110], [1000, -90]];
            updateSparkNode(rZeroSpan, "c:zero");

            // 5. Missing skey hides SVG
            var rHide = primedRow();
            updateSparkNode(rHide, "");

            function snap(r) {
              return {
                vis: r.spVis,
                svgDisp: r.spSvg.style.display,
                flat: r.spFlat,
                lineDisp: r.spLine.style.display,
                pathDisp: r.spPath.style.display
              };
            }
            return {
              nan: snap(rNan),
              inf: snap(rInf),
              nullT: snap(rNullT),
              empty: snap(rEmpty),
              nullPts: snap(rNullPts),
              one: snap(rOne),
              zeroSpan: snap(rZeroSpan),
              hide: snap(rHide)
            };
            """,
        )
        for key in ("nan", "inf", "nullT", "empty", "nullPts", "one", "zeroSpan"):
            self.assertTrue(res[key]["flat"], f"Expected {key} to show flat fallback")
            self.assertEqual(res[key]["lineDisp"], "", f"Expected line visible for {key}")
            self.assertEqual(res[key]["pathDisp"], "none", f"Expected path hidden for {key}")

        self.assertFalse(res["hide"]["vis"])
        self.assertEqual(res["hide"]["svgDisp"], "none")


if __name__ == "__main__":
    unittest.main()
