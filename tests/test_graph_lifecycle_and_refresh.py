"""Playwright and static regression tests for GRAPH lifecycle null guards,
targeted dirty refresh, fm/fetchINS wiring, Signal Lab selection preservation,
and honest STANDBY empty-state rendering.
"""

import http.server
import json
import os
import re
import shutil
import socketserver
import subprocess
import threading
import time
import unittest

from playwright.sync_api import sync_playwright

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=DECK_DIR, **kwargs)

    def log_message(self, format, *args):
        pass


class _ReusableTCPServer(socketserver.TCPServer):
    allow_reuse_address = True


def _read_index_html():
    with open(INDEX_HTML, "r", encoding="utf-8") as fh:
        return fh.read()


def _extract_block(html, start_marker, end_marker):
    start = html.find(start_marker)
    if start < 0:
        raise AssertionError(f"Missing start marker: {start_marker!r}")
    end = html.find(end_marker, start)
    if end < 0:
        raise AssertionError(f"Missing end marker: {end_marker!r}")
    return html[start:end]


def _sample_hists():
    base = 1766000000
    # 20 samples across 10 buckets (300s each); 2 co-present movers in buckets 0..3
    # and 1 anchor spanning more buckets so NB >= 10 and bcnt < 0.5*NB for movers.
    mover_a = [[base + i * 120, -56 - (i % 4)] for i in range(10)]
    mover_b = [[base + i * 120, -61 - (i % 3)] for i in range(10)]
    anchor = [[base + i * 240, -70 - (i % 5)] for i in range(20)]
    return {
        "w:aa:bb:cc:dd:ee:01": mover_a,
        "w:aa:bb:cc:dd:ee:02": mover_b,
        "w:aa:bb:cc:dd:ee:03": anchor,
    }


def _sample_stage2():
    now = time.time()
    return {
        "state": {
            "lte": "DIAG_LIVE_VIA_USB",
            "wifi": "SCANNING",
            "ble": "STANDBY",
            "gnss": "STANDBY",
            "rtl_sdr": "STANDBY",
            "lte_diag_bytes": 512000,
            "wifi_networks": 3,
            "lte_cells": [],
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        },
        "watchdog": {"alerts": [], "rules_active": ["NEW_BSSID"]},
        "wifi": [
            {
                "bssid": "aa:bb:cc:dd:ee:01",
                "ssid": "ALPHA_NET",
                "mhz": 2437,
                "chan": 6,
                "rssi": -56,
                "cipher": "WPA2",
                "first": now - 1200,
                "last": now - 2,
            },
            {
                "bssid": "aa:bb:cc:dd:ee:02",
                "ssid": "BRAVO_NET",
                "mhz": 5180,
                "chan": 36,
                "rssi": -61,
                "cipher": "WPA2",
                "first": now - 1200,
                "last": now - 4,
            },
            {
                "bssid": "aa:bb:cc:dd:ee:03",
                "ssid": "ANCHOR_AP",
                "mhz": 2462,
                "chan": 11,
                "rssi": -70,
                "cipher": "WPA2",
                "first": now - 3600,
                "last": now - 5,
            },
        ],
        "phy": {"last_rssi": -68, "vals": [-70, -69, -68]},
        "ring": [],
        "ha_ts": now - 10,
        "cells_n": 0,
        "gnss_n": 0,
    }


def _sample_insights(label_prefix="LAB"):
    return {
        "contacts": {
            "w:aa:bb:cc:dd:ee:01": {
                "slope": 0.9,
                "dwell_h": 1.1,
                "close": -56,
                "close_ago": 5,
                "last_ago": 5,
                "label": f"{label_prefix}_ALPHA",
                "n": 10,
                "labeled": True,
            },
            "w:aa:bb:cc:dd:ee:02": {
                "slope": -0.6,
                "dwell_h": 0.9,
                "close": -61,
                "close_ago": 8,
                "last_ago": 8,
                "label": f"{label_prefix}_BRAVO",
                "n": 10,
                "labeled": True,
            },
            "w:aa:bb:cc:dd:ee:03": {
                "slope": 0.1,
                "dwell_h": 2.4,
                "close": -70,
                "close_ago": 10,
                "last_ago": 10,
                "label": f"{label_prefix}_ANCHOR",
                "n": 20,
                "labeled": True,
            },
        },
        "arrivals": [],
        "approaching": [],
        "receding": [],
    }


class TestGraphLifecycleAndRefresh(unittest.TestCase):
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
        cls.browser.close()
        cls.pw.stop()
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def _new_context_and_page(self, route_handler):
        context = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.add_init_script(
            """
            localStorage.clear();
            // Stub WebSocket so cold-start M remains null until tests explicitly inject it.
            window.WebSocket = function() {
              this.readyState = 0;
              this.close = function() {};
              this.send = function() {};
            };
            """
        )
        page.route("**/api/**", route_handler)
        return context, page, page_errors

    def test_es5_syntax_and_fetchins_graph_scheduling_wiring(self):
        html = _read_index_html()

        # Verify modified functions use strict ES5 syntax (no let/const/arrow/template/class).
        blocks = [
            _extract_block(html, "function normContacts(){", "\nvar TM_HISTS=null;"),
            _extract_block(html, "function renderActiveView(){", "\nfunction renderHud(){"),
            _extract_block(html, "function refreshStaleEndpoints(v){", "\nfunction setView(v){"),
            _extract_block(html, "function fetchINS(){", "\nvar TREND_SLOPE_MIN="),
            _extract_block(html, "function fm(){", "\nfunction fetchEST(){"),
            _extract_block(html, "function drawSigLab(refill){", "\nsetInterval(function(){if(!document.hidden&&VIEW===\"pres\")"),
            _extract_block(html, "// ================= W4 RELATIONSHIP GRAPH =================", "\n// ================= W5 SCENES ================="),
        ]
        for blk in blocks:
            self.assertNotRegex(blk, r"\b(let|const|class)\b", f"Non-ES5 keyword in:\n{blk}")
            self.assertNotIn("=>", blk, f"Arrow function in:\n{blk}")
            self.assertNotIn("`", blk, f"Template literal in:\n{blk}")

        # Verify fetchINS scheduling includes "graph" in all 3 required locations.
        refresh_blk = blocks[2]
        self.assertRegex(
            refresh_blk,
            r'else if\(v==="graph"\)\{[^}]*fetchINS\(\);',
            "refreshStaleEndpoints('graph') must schedule fetchINS()",
        )
        fm_and_timer = blocks[4]
        self.assertIn('VIEW==="hud"||VIEW==="pres"||VIEW==="graph"))fetchINS()', fm_and_timer)
        self.assertIn(
            'setInterval(function(){if(!document.hidden&&(VIEW==="hud"||VIEW==="pres"||VIEW==="graph"))fetchINS();},60000);',
            html,
        )

        # Verify full inline script parses cleanly with Node.
        node = shutil.which("node")
        if node:
            scripts = re.findall(r"<script(?:\s[^>]*)?>([\s\S]*?)</script>", html)
            self.assertTrue(scripts, "Expected inline <script> blocks in deck/index.html")
            for idx, sc in enumerate(scripts):
                if not sc.strip():
                    continue
                proc = subprocess.run(
                    [node, "-e", 'const fs=require("fs"); new Function(fs.readFileSync(0,"utf8"));'],
                    input=sc,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(
                    proc.returncode,
                    0,
                    f"Script block {idx} failed to parse:\n{proc.stderr}",
                )

    def test_cold_start_graph_and_hunt_scene_zero_errors_and_standby(self):
        hists_mode = {"mode": "pending"}
        pending_hists = []

        def handle_api(route):
            url = route.request.url
            if "/api/hists" in url:
                if hists_mode["mode"] == "pending":
                    pending_hists.append(route)
                    return
                route.fulfill(status=200, content_type="application/json", body=json.dumps({}))
                return
            if "/api/meta" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"watch": [], "occ": {}, "presence_1h": 0}),
                )
                return
            if "/api/insights" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"contacts": {}, "arrivals": [], "approaching": [], "receding": []}),
                )
                return
            route.fulfill(status=200, content_type="application/json", body="{}")

        context, page, page_errors = self._new_context_and_page(handle_api)
        try:
            page.goto(f"http://127.0.0.1:{self.port}/index.html", wait_until="domcontentloaded")
            # Install fillText spy on #graphC before entering GRAPH.
            res = page.evaluate(
                """
                () => {
                  var c = document.getElementById("graphC");
                  var ctx = c.getContext("2d");
                  window.__graphTexts = [];
                  var origFillText = ctx.fillText.bind(ctx);
                  ctx.fillText = function(txt, x, y) {
                    window.__graphTexts.push(String(txt));
                    return origFillText(txt, x, y);
                  };
                  // Verify M is still null on cold start.
                  var mBefore = M;
                  var normBefore = normContacts();
                  palList("");
                  setView("graph");
                  var afterGraphTexts = window.__graphTexts.slice();
                  var gnAfterGraph = { nodes: GN ? GN.nodes.length : -1, edges: GN ? GN.edges.length : -1 };
                  window.__graphTexts = [];
                  applyScene("hunt");
                  var afterHuntTexts = window.__graphTexts.slice();
                  return {
                    mBefore: mBefore,
                    normBefore: normBefore,
                    afterGraphTexts: afterGraphTexts,
                    afterHuntTexts: afterHuntTexts,
                    gnAfterGraph: gnAfterGraph,
                    view: VIEW
                  };
                }
                """
            )
            self.assertEqual(page_errors, [], f"Unexpected cold-start page errors: {page_errors}")
            self.assertIsNone(res["mBefore"])
            self.assertEqual(res["normBefore"], [])
            self.assertEqual(res["view"], "graph")
            self.assertEqual(res["gnAfterGraph"], {"nodes": 0, "edges": 0})
            self.assertTrue(
                any("STANDBY" in t and "AWAITING" in t for t in res["afterGraphTexts"]),
                f"Expected awaiting STANDBY message on #graphC, got: {res['afterGraphTexts']}",
            )
            self.assertTrue(
                any("STANDBY" in t for t in res["afterHuntTexts"]),
                f"Expected STANDBY message on HUNT scene, got: {res['afterHuntTexts']}",
            )

            # Now fulfill /api/hists with empty {} and verify message distinguishes insufficient data.
            hists_mode["mode"] = "empty"
            page.evaluate("() => { window.__graphTexts = []; }")
            for r in pending_hists:
                r.fulfill(status=200, content_type="application/json", body="{}")
            pending_hists.clear()
            page.evaluate("() => fm()")
            page.wait_for_function("() => HISTS_LOADED === true")

            after_empty = page.evaluate(
                """
                () => ({
                  texts: window.__graphTexts.slice(),
                  nodes: GN ? GN.nodes.length : -1,
                  edges: GN ? GN.edges.length : -1,
                  histsLoaded: HISTS_LOADED
                })
                """
            )
            self.assertEqual(page_errors, [])
            self.assertTrue(after_empty["histsLoaded"])
            self.assertEqual(after_empty["nodes"], 0)
            self.assertEqual(after_empty["edges"], 0)
            self.assertTrue(
                any("STANDBY" in t and "INSUFFICIENT" in t for t in after_empty["texts"]),
                f"Expected insufficient-data STANDBY message, got: {after_empty['texts']}",
            )
        finally:
            context.close()

    def test_fm_hists_populates_graph_and_dirty_refresh_and_watch_ring(self):
        state = {
            "hists": _sample_hists(),
            "watch": [],
            "insights": _sample_insights("INIT"),
            "meta_calls": 0,
            "hists_calls": 0,
            "ins_calls": 0,
            "watch_posts": [],
        }

        def handle_api(route):
            url = route.request.url
            if "/api/hists" in url:
                state["hists_calls"] += 1
                route.fulfill(status=200, content_type="application/json", body=json.dumps(state["hists"]))
                return
            if "/api/meta" in url:
                state["meta_calls"] += 1
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"watch": state["watch"], "occ": {}, "presence_1h": 3}),
                )
                return
            if "/api/insights" in url:
                state["ins_calls"] += 1
                route.fulfill(status=200, content_type="application/json", body=json.dumps(state["insights"]))
                return
            if "/api/contact" in url:
                from urllib.parse import parse_qs, urlparse
                key = parse_qs(urlparse(url).query).get("key", [""])[0]
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({
                        "key": key,
                        "facts": {"ssid": "ALPHA_NET", "bssid": key[2:] if key.startswith("w:") else key},
                        "note": "",
                        "watch": key in state["watch"],
                        "hist": state["hists"].get(key, []),
                        "active_days_7d": 1,
                    }),
                )
                return
            if "/api/action" in url:
                body = json.loads(route.request.post_data or "{}")
                state["watch_posts"].append(body)
                k = body.get("key")
                if body.get("action") == "watch_add":
                    if k not in state["watch"]:
                        state["watch"].append(k)
                elif body.get("action") == "watch_del":
                    state["watch"] = [x for x in state["watch"] if x != k]
                route.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True}))
                return
            route.fulfill(status=200, content_type="application/json", body="{}")

        context, page, page_errors = self._new_context_and_page(handle_api)
        try:
            page.goto(f"http://127.0.0.1:{self.port}/index.html", wait_until="domcontentloaded")
            # Switch to GRAPH before M arrives; reset _LAST_FETCH so refreshStaleEndpoints triggers fm & fetchINS.
            page.evaluate(
                """
                () => {
                  var c = document.getElementById("graphC");
                  var ctx = c.getContext("2d");
                  window.__graphStrokes = [];
                  window.__graphTexts = [];
                  var origStroke = ctx.stroke.bind(ctx);
                  var origFillText = ctx.fillText.bind(ctx);
                  ctx.stroke = function() {
                    window.__graphStrokes.push(ctx.strokeStyle);
                    return origStroke();
                  };
                  ctx.fillText = function(txt, x, y) {
                    window.__graphTexts.push(String(txt));
                    return origFillText(txt, x, y);
                  };
                  _LAST_FETCH.fm = 0;
                  _LAST_FETCH.ins = 0;
                  setView("graph");
                }
                """
            )
            # Wait for fm() /api/hists and fetchINS() to complete while staying on GRAPH.
            page.wait_for_function("() => GN && GN.nodes.length === 3 && INS && INS.contacts && Object.keys(INS.contacts).length === 3")

            snap1 = page.evaluate(
                """
                () => {
                  window.__gnBeforeM = GN;
                  return {
                    view: VIEW,
                    nodes: GN.nodes.length,
                    edges: GN.edges.length,
                    dirtyGraph: DIRTY.graph,
                    sigOptions: document.getElementById("sigSel").options.length,
                    texts: window.__graphTexts.slice()
                  };
                }
                """
            )
            self.assertEqual(page_errors, [])
            self.assertEqual(snap1["view"], "graph")
            self.assertEqual(snap1["nodes"], 3)
            self.assertGreaterEqual(snap1["edges"], 1)
            self.assertFalse(snap1["dirtyGraph"])
            self.assertEqual(snap1["sigOptions"], 4)  # placeholder + 3 contacts
            self.assertGreaterEqual(state["ins_calls"], 1)

            # Now M arrives after cold start -> renderActiveView() must rebuild GN because metaSig changed.
            stage2 = _sample_stage2()
            rebuild_check = page.evaluate(
                """
                (payload) => {
                  M = payload;
                  render();
                  var rebuiltOnM = (GN !== window.__gnBeforeM);
                  var gnAfterM = GN;
                  // Second render with unchanged contacts and unchanged HISTS_REV must NOT rebuild GN.
                  render();
                  var sameOnUnchanged = (GN === gnAfterM);
                  return {
                    rebuiltOnM: rebuiltOnM,
                    sameOnUnchanged: sameOnUnchanged,
                    dirtyGraph: DIRTY.graph
                  };
                }
                """,
                stage2,
            )
            self.assertTrue(rebuild_check["rebuiltOnM"], "Expected GN rebuild when M arrives after cold start")
            self.assertTrue(rebuild_check["sameOnUnchanged"], "Expected GN reuse when HISTS_REV and contacts are unchanged")
            self.assertFalse(rebuild_check["dirtyGraph"])

            # Dismiss boot overlay if present, then click node 0 on #graphC to test graphHit -> drawer.
            page.evaluate(
                """
                () => {
                  var bz = document.getElementById("bootz");
                  if (bz) bz.style.display = "none";
                  var gc = document.getElementById("graphC");
                  if (gc) gc.scrollIntoView({ block: "center" });
                }
                """
            )
            node_pos = page.evaluate(
                """
                () => {
                  var gc = document.getElementById("graphC");
                  var r = gc.getBoundingClientRect();
                  var n = GN.nodes[0];
                  return {
                    key: n.k,
                    cx: r.left + (n.x / gc.width) * r.width,
                    cy: r.top + (n.y / gc.height) * r.height
                  };
                }
                """
            )
            page.mouse.click(node_pos["cx"], node_pos["cy"])
            page.wait_for_function('() => document.getElementById("drawer").style.display === "block"')

            page.evaluate("() => { window.__graphStrokes = []; }")
            page.click("#dwS")
            page.wait_for_function("(k) => Boolean(WATCH && WATCH[k])", arg=node_pos["key"])
            # Wait briefly for drawGraph() inside fm() /api/meta callback.
            page.wait_for_function('() => window.__graphStrokes.indexOf("#e21b79") !== -1')

            strokes = page.evaluate("() => window.__graphStrokes.slice()")
            self.assertIn("#e21b79", strokes, "Expected #e21b79 highlight ring painted on #graphC after WATCH toggle")

            # Close drawer, select 2nd contact in #sigSel, verify 30s drawSigLab(false) preserves selection,
            # and verify fetchINS() updates labels while preserving selected contact key.
            page.click("#dwX")
            selected_key = "w:aa:bb:cc:dd:ee:02"
            page.select_option("#sigSel", selected_key)

            sig_after_30s = page.evaluate(
                """
                () => {
                  var sel = document.getElementById("sigSel");
                  var beforeOpts = sel.options.length;
                  drawSigLab(false);
                  return {
                    val: sel.value,
                    beforeOpts: beforeOpts,
                    afterOpts: sel.options.length
                  };
                }
                """
            )
            self.assertEqual(sig_after_30s["val"], selected_key, "30s drawSigLab(false) must preserve #sigSel selection")

            # Update insights labels and trigger fetchINS().
            state["insights"] = _sample_insights("RENAMED")
            page.evaluate("() => { window.__graphTexts = []; fetchINS(); }")
            page.wait_for_function(
                """
                () => INS && INS.contacts && INS.contacts["w:aa:bb:cc:dd:ee:02"] &&
                      INS.contacts["w:aa:bb:cc:dd:ee:02"].label === "RENAMED_BRAVO"
                """
            )
            after_ins = page.evaluate(
                """
                () => {
                  var sel = document.getElementById("sigSel");
                  var opts = [];
                  for (var i = 0; i < sel.options.length; i++) {
                    opts.push({ value: sel.options[i].value, text: sel.options[i].textContent });
                  }
                  return {
                    selected: sel.value,
                    options: opts,
                    graphTexts: window.__graphTexts.slice()
                  };
                }
                """
            )
            self.assertEqual(page_errors, [])
            self.assertEqual(
                after_ins["selected"],
                selected_key,
                "fetchINS() must preserve currently selected #sigSel contact key",
            )
            opt_map = {o["value"]: o["text"] for o in after_ins["options"]}
            self.assertEqual(opt_map.get(selected_key), "RENAMED_BRAVO")
            self.assertTrue(
                any("RENAMED_BRAVO" in t for t in after_ins["graphTexts"]),
                f"Expected #graphC to repaint updated INS label, got: {after_ins['graphTexts']}",
            )
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main()
