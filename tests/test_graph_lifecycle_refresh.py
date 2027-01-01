#!/usr/bin/env python3
"""Regression tests for GRAPH cold-start null guards, dirty refresh, fm/fetchINS wiring, and ES5 compliance."""

import functools
import json
import os
import re
import shutil
import subprocess
import threading
import unittest
from http.server import ThreadingHTTPServer

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

from tests.test_responsive_boot_and_field import (
    DECK_DIR,
    _QuietHandler,
    _install_api_stubs,
)

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX_HTML = os.path.join(REPO_ROOT, "deck", "index.html")


def _read_index_html():
    with open(INDEX_HTML, "r", encoding="utf-8") as fh:
        return fh.read()


def _pts(buckets, repeats=2):
    out = []
    for b in buckets:
        base = b * 300
        for r in range(repeats):
            out.append([base + r * 10, -58 - r])
    return out


class TestGraphLifecycleWiringUnit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = _read_index_html()

    def test_fetch_ins_scheduling_and_callbacks_include_graph(self):
        # refreshStaleEndpoints("graph") must check staleness and invoke fetchINS()
        self.assertRegex(
            self.html,
            r'else if\(v==="graph"\)\{[^}]*if\(_isStale\("ins",60000\)\)fetchINS\(\);[^}]*\}',
        )
        # 2200ms startup timer must include graph
        self.assertIn(
            'setTimeout(function(){if(!document.hidden&&(VIEW==="hud"||VIEW==="pres"||VIEW==="graph"))fetchINS();},2200);',
            self.html,
        )
        # 60s interval must include graph
        self.assertIn(
            'setInterval(function(){if(!document.hidden&&(VIEW==="hud"||VIEW==="pres"||VIEW==="graph"))fetchINS();},60000);',
            self.html,
        )
        # fetchINS callback must refresh drawGraph and drawSigLab(true) on graph view
        m_ins = re.search(r"function fetchINS\(\)\{[\s\S]*?\}\n", self.html)
        self.assertIsNotNone(m_ins)
        ins_js = m_ins.group(0)
        self.assertIn('if(VIEW==="graph"){if(typeof drawGraph==="function")drawGraph();if(typeof drawSigLab==="function")drawSigLab(true);}', ins_js)

        # fm() /api/meta callback must call drawGraph when VIEW === "graph"
        m_fm = re.search(r"function fm\(\)\{[\s\S]*?if\(v===\"fx\"\)fetchPresenceHeat\(\);\}", self.html)
        self.assertIsNotNone(m_fm)
        fm_js = m_fm.group(0)
        self.assertIn('if(VIEW==="graph"&&typeof drawGraph==="function")drawGraph();', fm_js)

    def test_cold_start_norm_contacts_and_meta_revkey_rebuild_in_node(self):
        band_of = re.search(r"function bandOf\(e\)\{[\s\S]*?return \"\?\";\}", self.html).group(0)
        band_freq = re.search(r"function bandFreq\(band,e\)\{[\s\S]*?return \{dl:[^\n]+\};\}", self.html).group(0)
        norm_c = re.search(r"function normContacts\(\)\{[\s\S]*?return out;\}", self.html).group(0)
        load_g = re.search(r"function loadGraph\(\)\{[\s\S]*?drawGraph\(\);\}", self.html).group(0)
        draw_g = re.search(r"function drawGraph\(\)\{[\s\S]*?\n(?=\(function\(\)\{)", self.html).group(0)

        hists = {
            "w:aa:00:00:00:00:01": _pts([1, 2], repeats=4),
            "w:aa:00:00:00:00:02": _pts([2, 3], repeats=4),
            "w:ff:00:00:00:00:00": _pts(list(range(1, 21)), repeats=1),
        }
        script = (
            "var NOW = 1770000000000;\n"
            "var M = null;\n"
            "var HISTS = {};\n"
            "var HISTS_REV = 0;\n"
            "var WATCH = {};\n"
            "var INS = null;\n"
            "var GN = null;\n"
            "var DIRTY = { graph: true };\n"
            "var texts = [];\n"
            "var drawCount = 0;\n"
            "var ctx = {\n"
            "  font: '', fillStyle: '', strokeStyle: '', lineWidth: 1, textAlign: 'left',\n"
            "  fillRect: function(){}, strokeRect: function(){}, beginPath: function(){},\n"
            "  moveTo: function(){}, lineTo: function(){}, arc: function(){}, fill: function(){}, stroke: function(){},\n"
            "  measureText: function(s){ return { width: String(s).length * 7 }; },\n"
            "  fillText: function(s){ texts.push(String(s)); }\n"
            "};\n"
            "function $(id){ return { width: 1200, height: 700, getContext: function(){ return ctx; } }; }\n"
            + "\n".join([band_of, band_freq, norm_c, load_g, draw_g])
            + "\nvar _origDraw = drawGraph; drawGraph = function(){ drawCount++; return _origDraw.apply(this, arguments); };\n"
            "function hasPair(gn, a, b) {\n"
            "  for (var i = 0; i < gn.edges.length; i++) {\n"
            "    var ka = gn.nodes[gn.edges[i][0]].k, kb = gn.nodes[gn.edges[i][1]].k;\n"
            "    if ((ka === a && kb === b) || (ka === b && kb === a)) return gn.edges[i][2];\n"
            "  }\n"
            "  return 0;\n"
            "}\n"
            # 1. Cold start with M === null and HISTS === {}
            "var coldCons = normContacts();\n"
            "loadGraph(true);\n"
            "var coldTexts = texts.slice();\n"
            "var coldNodes = GN.nodes.length;\n"
            # 2. HISTS arrives while M is still null (no SSID metadata yet -> no sameSS edge between 01 & 02)
            "texts = [];\n"
            "HISTS = " + json.dumps(hists) + ";\n"
            "HISTS_REV++;\n"
            "loadGraph();\n"
            "var beforeMPairW = hasPair(GN, 'w:aa:00:00:00:00:01', 'w:aa:00:00:00:00:02');\n"
            "var beforeMNodes = GN.nodes.length;\n"
            # 3. M arrives with shared SSID CorpMesh -> revKey must change and rebuild sameSS edge (weight 10)
            "M = { state: {}, wifi: [\n"
            "  { bssid: 'aa:00:00:00:00:01', ssid: 'CorpMesh', mhz: 2437, chan: 6, rssi: -55, first: 1, last: 2 },\n"
            "  { bssid: 'aa:00:00:00:00:02', ssid: 'CorpMesh', mhz: 5180, chan: 36, rssi: -58, first: 1, last: 2 },\n"
            "  { bssid: 'ff:00:00:00:00:00', ssid: 'Anchor', mhz: 2462, chan: 11, rssi: -50, first: 1, last: 2 }\n"
            "] };\n"
            "loadGraph();\n"
            "var afterMPairW = hasPair(GN, 'w:aa:00:00:00:00:01', 'w:aa:00:00:00:00:02');\n"
            "var cAfterM = drawCount;\n"
            # 4. Calling loadGraph() again with identical HISTS and M must skip rebuild
            "loadGraph();\n"
            "var cSkipped = drawCount;\n"
            "console.log(JSON.stringify({\n"
            "  coldCons: coldCons,\n"
            "  coldNodes: coldNodes,\n"
            "  coldTexts: coldTexts,\n"
            "  beforeMNodes: beforeMNodes,\n"
            "  beforeMPairW: beforeMPairW,\n"
            "  afterMPairW: afterMPairW,\n"
            "  cAfterM: cAfterM,\n"
            "  cSkipped: cSkipped\n"
            "}));\n"
        )
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
        res = json.loads(proc.stdout)
        self.assertEqual(res["coldCons"], [])
        self.assertEqual(res["coldNodes"], 0)
        self.assertIn("NO RF HISTORY YET", res["coldTexts"])
        self.assertTrue(any("STANDBY" in t for t in res["coldTexts"]), res["coldTexts"])
        self.assertEqual(res["beforeMNodes"], 3)
        self.assertEqual(res["beforeMPairW"], 0)
        self.assertEqual(res["afterMPairW"], 10)
        self.assertEqual(res["cSkipped"], res["cAfterM"])

    def test_modified_functions_are_strictly_es5(self):
        blocks = []
        for pat in [
            r"function normContacts\(\)\{[\s\S]*?return out;\}",
            r"function refreshStaleEndpoints\(v\)\{[\s\S]*?\n\}",
            r"function fetchINS\(\)\{[\s\S]*?\}\n",
            r"function fm\(\)\{[\s\S]*?if\(v===\"fx\"\)fetchPresenceHeat\(\);\}",
            r"function loadGraph\(\)\{[\s\S]*?drawGraph\(\);\}",
            r"function drawGraph\(\)\{[\s\S]*?\n(?=\(function\(\)\{)",
        ]:
            m = re.search(pat, self.html)
            self.assertIsNotNone(m, f"Failed to locate block for {pat}")
            blocks.append(m.group(0))
        combined = "\n".join(blocks)
        for pat, label in [
            (r"\bconst\b", "const"),
            (r"\blet\b", "let"),
            (r"\bclass\b", "class"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
        ]:
            self.assertIsNone(re.search(pat, combined), f"ES5 violation ({label})")

        acorn = shutil.which("acorn")
        if acorn:
            proc = subprocess.run(
                [acorn, "--ecma5", "--silent"],
                input=combined,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, f"acorn --ecma5 failed:\n{proc.stderr}")
        else:
            proc = subprocess.run(
                ["node", "-e", "new Function(" + json.dumps(combined) + "); console.log('OK');"],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(proc.stdout.strip(), "OK")


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestGraphLifecycleBrowserE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        handler = functools.partial(_QuietHandler, directory=DECK_DIR)
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.port = cls.httpd.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}/index.html"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

        cls.pw = sync_playwright().start()
        launch_kwargs = {
            "headless": True,
            "args": ["--no-sandbox", "--disable-dev-shm-usage"],
        }
        if os.path.exists("/usr/bin/google-chrome"):
            launch_kwargs["executable_path"] = "/usr/bin/google-chrome"
        cls.browser = cls.pw.chromium.launch(**launch_kwargs)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def test_cold_start_hunt_and_live_fm_watch_and_insights_refresh(self):
        ctx = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = ctx.new_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))

        state = {
            "hists": {},
            "watch": [],
            "ins_contacts": {},
            "ins_calls": 0,
        }

        hists_populated = {
            "w:aa:00:00:00:00:01": _pts([1, 2, 3, 4, 5, 6], repeats=3),
            "w:aa:00:00:00:00:02": _pts([1, 2, 3, 4, 5, 6], repeats=3),
            "w:ff:00:00:00:00:00": _pts(list(range(1, 21)), repeats=1),
        }

        def handle_api(route):
            url = route.request.url
            if "/api/hists" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(state["hists"]),
                )
            elif "/api/meta" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"watch": state["watch"], "occ": {}, "presence_1h": 0}),
                )
            elif "/api/insights" in url:
                state["ins_calls"] += 1
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({
                        "contacts": state["ins_contacts"],
                        "arrivals": [],
                        "approaching": [],
                        "receding": [],
                    }),
                )
            else:
                route.fulfill(status=200, content_type="application/json", body="{}")

        # Block /ws and stub API endpoints so M stays null on cold start
        page.route("**/api/**", handle_api)
        page.add_init_script(
            "window.WebSocket = function(){ this.readyState = 3; this.close = function(){}; };"
        )

        try:
            page.goto(f"{self.base_url}?boot=0", wait_until="domcontentloaded")
            page.wait_for_selector("#main", timeout=10000)

            # 1. Cold start: M === null, switch to GRAPH and HUNT scene with zero exceptions
            cold = page.evaluate(
                """() => {
                    window._graphTexts = [];
                    window._graphStrokes = [];
                    var gc = document.getElementById('graphC');
                    var gctx = gc.getContext('2d');
                    var origFillText = gctx.fillText.bind(gctx);
                    gctx.fillText = function(t) {
                        window._graphTexts.push(String(t));
                        return origFillText.apply(this, arguments);
                    };
                    var origStroke = gctx.stroke.bind(gctx);
                    gctx.stroke = function() {
                        window._graphStrokes.push(gctx.strokeStyle);
                        return origStroke.apply(this, arguments);
                    };
                    M = null;
                    HISTS = {};
                    HISTS_REV = 0;
                    _LAST_FETCH.ins = 0;
                    setView('graph');
                    var afterGraph = {
                        view: VIEW,
                        nodes: GN ? GN.nodes.length : -1,
                        texts: window._graphTexts.slice()
                    };
                    window._graphTexts = [];
                    applyScene('hunt');
                    return {
                        afterGraph: afterGraph,
                        afterHunt: {
                            scene: SCENE,
                            view: VIEW,
                            nodes: GN ? GN.nodes.length : -1,
                            texts: window._graphTexts.slice()
                        }
                    };
                }"""
            )
            page.wait_for_timeout(200)
            self.assertEqual(page_errors, [])
            self.assertEqual(cold["afterGraph"]["view"], "graph")
            self.assertEqual(cold["afterGraph"]["nodes"], 0)
            self.assertTrue(any("STANDBY" in t for t in cold["afterGraph"]["texts"]), cold["afterGraph"]["texts"])
            self.assertEqual(cold["afterHunt"]["scene"], "hunt")
            self.assertEqual(cold["afterHunt"]["view"], "graph")
            self.assertEqual(cold["afterHunt"]["nodes"], 0)
            # Opening GRAPH when stale triggered fetchINS()
            self.assertGreaterEqual(state["ins_calls"], 1)

            # 2. Populate /api/hists and run fm() while VIEW === "graph" -> GN populates without tab switch
            state["hists"] = hists_populated
            page.evaluate("() => { window._graphTexts = []; window._graphStrokes = []; fm('graph'); }")
            page.wait_for_timeout(300)
            after_hists = page.evaluate(
                """() => ({
                    nodes: GN ? GN.nodes.length : 0,
                    edges: GN ? GN.edges.length : 0,
                    sigOpts: Array.prototype.map.call(document.getElementById('sigSel').options, function(o){ return { v: o.value, t: o.textContent }; })
                })"""
            )
            self.assertEqual(after_hists["nodes"], 3)
            self.assertGreaterEqual(after_hists["edges"], 1)

            # Select 2nd contact in #sigSel before watch & insights arrive
            page.evaluate(
                """() => {
                    var sel = document.getElementById('sigSel');
                    sel.value = 'w:aa:00:00:00:00:02';
                    sel.onchange();
                }"""
            )

            # 3. Toggle WATCH via /api/meta in fm() -> #graphC immediately paints #e21b79 highlight ring
            state["watch"] = ["w:aa:00:00:00:00:01"]
            page.evaluate("() => { window._graphStrokes = []; fm('graph'); }")
            page.wait_for_timeout(300)
            watch_res = page.evaluate(
                """() => ({
                    watched: !!WATCH['w:aa:00:00:00:00:01'],
                    strokes: window._graphStrokes.slice()
                })"""
            )
            self.assertTrue(watch_res["watched"])
            self.assertIn("#e21b79", watch_res["strokes"])

            # 4. /api/insights arrives via fetchINS() -> #graphC labels & #sigSel option labels update while preserving selected key
            state["ins_contacts"] = {
                "w:aa:00:00:00:00:01": {"label": "ALPHA-NODE"},
                "w:aa:00:00:00:00:02": {"label": "BRAVO-NODE"},
                "w:ff:00:00:00:00:00": {"label": "ANCHOR-NODE"},
            }
            page.evaluate("() => { window._graphTexts = []; fetchINS(); }")
            page.wait_for_timeout(300)
            ins_res = page.evaluate(
                """() => {
                    var sel = document.getElementById('sigSel');
                    return {
                        selectedValue: sel.value,
                        sigMeta: document.getElementById('sigMeta').textContent,
                        optTexts: Array.prototype.map.call(sel.options, function(o){ return o.textContent; }),
                        graphTexts: window._graphTexts.slice()
                    };
                }"""
            )
            self.assertEqual(ins_res["selectedValue"], "w:aa:00:00:00:00:02")
            self.assertIn("BRAVO-NODE", ins_res["sigMeta"])
            self.assertIn("ALPHA-NODE", ins_res["optTexts"])
            self.assertIn("BRAVO-NODE", ins_res["optTexts"])
            self.assertIn("ALPHA-NODE", ins_res["graphTexts"])
            self.assertIn("BRAVO-NODE", ins_res["graphTexts"])
            self.assertEqual(page_errors, [])
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
