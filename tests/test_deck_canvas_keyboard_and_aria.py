"""Regression tests for deck canvas keyboard cursor navigation and ARIA metadata."""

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

from tests.test_hud_scope_callout_stacking import _extract_function_body, _run_node
from tests.test_responsive_boot_and_field import (
    DECK_DIR,
    INDEX_HTML,
    _QuietHandler,
    _install_api_stubs,
)


def _read_index_html():
    with open(INDEX_HTML, "r", encoding="utf-8") as fh:
        return fh.read()


class TestDeckCanvasKeyboardAndAriaStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = _read_index_html()
        cls.funcs = {}
        for sig in (
            "function setCanvasFallback(el,txt)",
            "function announceCanvasStatus(msg)",
            "function deckIsOverlayOpen()",
            "function fieldIsWatched(ke)",
            "function fieldVisibleEmitters()",
            "function fieldEvtId(ep,idx)",
            "function fieldVisibleEvents()",
            "function fieldActiveTarget()",
            "function fieldLoop(ts)",
            "function graphOrderedNodes()",
            "function loadGraph()",
            "function drawGraph()",
        ):
            cls.funcs[sig] = _extract_function_body(cls.html, sig)

        f_start = cls.html.index('(function(){\n var fc=$("field");')
        f_end = cls.html.index("/* WTF OS 1.0 Next-Gen", f_start)
        cls.field_kb_block = cls.html[f_start:f_end]

        g_start = cls.html.index('(function(){\n var gc=$("graphC");')
        g_end = cls.html.index("// ================= W5 SCENES", g_start)
        cls.graph_kb_block = cls.html[g_start:g_end]

    def test_strict_chrome56_es5_compliance(self):
        forbidden = [
            (r"\blet\s+", "ES6 let"),
            (r"\bconst\s+", "ES6 const"),
            (r"=>", "ES6 arrow function"),
            (r"`", "ES6 template literal"),
            (r"\bclass\s+", "ES6 class"),
            (r"\basync\s+", "ES2017 async"),
            (r"\bawait\s+", "ES2017 await"),
            (r"\?\.", "ES2020 optional chaining"),
            (r"\?\?", "ES2020 nullish coalescing"),
            (r"\.\.\.", "ES6 spread/rest"),
        ]
        sources = list(self.funcs.items()) + [
            ("#field keyboard block", self.field_kb_block),
            ("#graphC keyboard block", self.graph_kb_block),
        ]
        for name, src in sources:
            for pat, desc in forbidden:
                self.assertIsNone(
                    re.search(pat, src),
                    f"Found non-ES5 syntax ({desc}) in {name}",
                )

        combined_src = (
            "\n".join(sig + body for sig, body in self.funcs.items())
            + "\n"
            + self.field_kb_block
            + "\n"
            + self.graph_kb_block
        )
        res = _run_node(
            "new Function("
            + json.dumps(combined_src)
            + "); console.log(JSON.stringify({ok: true}));"
        )
        self.assertTrue(res["ok"])

        acorn_bin = shutil.which("acorn") or "/opt/npm-tools/node_modules/.bin/acorn"
        if os.path.exists(acorn_bin):
            proc = subprocess.run(
                [acorn_bin, "--ecma5", "--silent"],
                input=combined_src,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"acorn --ecma5 failed:\n{proc.stderr}",
            )

    def test_focus_css_chrome56_rules(self):
        self.assertIn("#field:focus", self.html)
        self.assertIn("#graphC:focus", self.html)
        self.assertIn("#heatC:focus", self.html)
        self.assertNotIn("#field:focus-visible", self.html)
        self.assertNotIn("#graphC:focus-visible", self.html)
        self.assertNotIn("#heatC:focus-visible", self.html)

    def test_all_14_canvases_have_valid_aria_metadata(self):
        canvases = re.findall(
            r"<canvas\b([^>]*)>(.*?)</canvas>", self.html, flags=re.DOTALL
        )
        self.assertEqual(len(canvases), 14, f"Expected 14 canvases, found {len(canvases)}")

        decorative_ids = {"bootCanvas", "opCanvas"}
        interactive_ids = {"hudScopeC", "field", "graphC", "wf", "heatC"}
        telemetry_ids = {"tlc", "spk", "phyBig", "lteC", "heat", "sigC", "dwC"}

        seen_ids = set()
        for attrs, inner in canvases:
            m_id = re.search(r'\bid="([^"]+)"', attrs)
            self.assertIsNotNone(m_id, f"Canvas missing id: {attrs}")
            cid = m_id.group(1)
            seen_ids.add(cid)

            if cid in decorative_ids:
                self.assertIn('aria-hidden="true"', attrs, f"{cid} must be aria-hidden")
            elif cid in interactive_ids:
                self.assertIn('tabindex="0"', attrs, f"{cid} missing tabindex=0")
                self.assertIn('role="application"', attrs, f"{cid} missing role=application")
                m_lbl = re.search(r'\baria-label="([^"]+)"', attrs)
                self.assertIsNotNone(m_lbl, f"{cid} missing aria-label")
                self.assertTrue(m_lbl.group(1).strip(), f"{cid} has empty aria-label")
                self.assertTrue(inner.strip(), f"{cid} missing fallback text")
            elif cid in telemetry_ids:
                self.assertIn('role="img"', attrs, f"{cid} missing role=img")
                m_lbl = re.search(r'\baria-label="([^"]+)"', attrs)
                self.assertIsNotNone(m_lbl, f"{cid} missing aria-label")
                self.assertTrue(m_lbl.group(1).strip(), f"{cid} has empty aria-label")
                self.assertTrue(inner.strip(), f"{cid} missing fallback text")
            else:
                self.fail(f"Unexpected canvas id: {cid}")

        self.assertEqual(seen_ids, decorative_ids | interactive_ids | telemetry_ids)
        self.assertRegex(
            self.html,
            r'<div\s+id="canvasLive"[^>]*aria-live="polite"[^>]*>',
        )


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestDeckCanvasKeyboardAndAriaBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        handler = functools.partial(_QuietHandler, directory=DECK_DIR)
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.port = cls.httpd.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}/index.html"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(
            args=["--no-sandbox", "--disable-dev-shm-usage"]
        )

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def _open_page(self, viewport=None, device_scale_factor=1):
        ctx = self.browser.new_context(
            viewport=viewport or {"width": 1280, "height": 800},
            device_scale_factor=device_scale_factor,
        )
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.on(
            "console",
            lambda msg: errors.append(msg.text)
            if msg.type == "error" and "/ws" not in msg.text
            else None,
        )
        _install_api_stubs(page)
        page.goto(f"{self.base_url}?boot=0", wait_until="domcontentloaded")
        page.wait_for_timeout(350)
        return ctx, page, errors

    def _tab_until_focused(self, page, target_id, max_tabs=80):
        for _ in range(max_tabs):
            page.keyboard.press("Tab")
            active = page.evaluate(
                "() => document.activeElement ? document.activeElement.id : null"
            )
            if active == target_id:
                return True
        return False

    def test_tab_traversal_and_focus_outline_for_field_and_graph(self):
        ctx, page, errors = self._open_page()
        try:
            page.evaluate('() => { window.setView("field"); document.body.focus(); }')
            page.wait_for_timeout(150)
            self.assertTrue(
                self._tab_until_focused(page, "field"),
                "Tab traversal did not reach #field on #v-field",
            )
            field_style = page.evaluate(
                """() => {
                    var el = document.getElementById("field");
                    var cs = window.getComputedStyle(el);
                    return {
                        outlineStyle: cs.outlineStyle,
                        outlineWidth: cs.outlineWidth,
                        outlineColor: cs.outlineColor,
                        outlineOffset: cs.outlineOffset
                    };
                }"""
            )
            self.assertEqual(field_style["outlineStyle"], "solid")
            self.assertEqual(field_style["outlineWidth"], "2px")
            self.assertEqual(field_style["outlineColor"], "rgb(45, 204, 211)")
            self.assertEqual(field_style["outlineOffset"], "-2px")

            page.evaluate('() => { window.setView("graph"); document.body.focus(); }')
            page.wait_for_timeout(150)
            self.assertTrue(
                self._tab_until_focused(page, "graphC"),
                "Tab traversal did not reach #graphC on #v-graph",
            )
            graph_style = page.evaluate(
                """() => {
                    var el = document.getElementById("graphC");
                    var cs = window.getComputedStyle(el);
                    return {
                        outlineStyle: cs.outlineStyle,
                        outlineWidth: cs.outlineWidth,
                        outlineColor: cs.outlineColor,
                        outlineOffset: cs.outlineOffset
                    };
                }"""
            )
            self.assertEqual(graph_style["outlineStyle"], "solid")
            self.assertEqual(graph_style["outlineWidth"], "2px")
            self.assertEqual(graph_style["outlineColor"], "rgb(45, 204, 211)")
            self.assertEqual(graph_style["outlineOffset"], "-2px")
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
        finally:
            ctx.close()

    def test_field_keyboard_emitter_and_event_navigation(self):
        ctx, page, errors = self._open_page()
        try:
            setup = page.evaluate(
                """() => {
                    var nowSec = Math.floor(Date.now() / 1000);
                    window.FNEXT = Date.now();
                    window.FL = { wifi: 1, lte: 1, evt: 1, watch: 1 };
                    window.TM.on = false;
                    window.TM.play = false;
                    window.WATCH = { "w:aa:00:00:00:00:02": 1 };
                    var rowFull = new Array(121).join("M");
                    var rowEarlyOnly = new Array(61).join("M") + new Array(61).join(" ");
                    var rowLateOnly = new Array(101).join(" ") + new Array(21).join("M");
                    window.F = {
                        mins: 120,
                        t1: nowSec,
                        watch: ["w:aa:00:00:00:00:02"],
                        keys: [
                            { k: "w:aa:00:00:00:00:03", ck: "w:aa:00:00:00:00:03", label: "HIGH-5G", mhz: 5745, kind: "wifi", row: rowLateOnly },
                            { k: "L:210:1950", ck: "c:210", label: "LTE-CELL-210", mhz: 880, kind: "lte", row: rowEarlyOnly },
                            { k: "w:aa:00:00:00:00:02", ck: "w:aa:00:00:00:00:02", label: "CORP-EDGE-24", mhz: 2437, kind: "wifi", row: rowFull }
                        ],
                        evts: [
                            { t: nowSec - 180, mhz: 2437, rule: "EVIL_TWIN", k: "w:aa:00:00:00:00:02", detail: "BSSID spoof", layer: "wifi" },
                            { t: nowSec - 600, mhz: 880, rule: "CELL_RECONFIG", k: "", detail: "TAC shift", layer: "lte" }
                        ]
                    };
                    window.setView("field");
                    window.syncFieldSize();
                    window.buildField();
                    window.fieldLoop();
                    var fimgBefore = Array.prototype.slice.call(
                        window.FIMG.getContext("2d").getImageData(0, 0, 16, 16).data
                    );
                    document.getElementById("field").focus();
                    return {
                        origOrder: window.F.keys.map(function(x) { return x.k; }),
                        fimgBefore: fimgBefore,
                        fallback: document.getElementById("field").textContent
                    };
                }"""
            )
            self.assertIn("3 visible emitters", setup["fallback"])
            self.assertIn("2 events", setup["fallback"])

            # ArrowRight cycles visible emitters in ascending mhz order: 880 -> 2437 -> 5745 -> 880
            expected_order = [
                ("L:210:1950", "LTE-CELL-210", "880 MHz"),
                ("w:aa:00:00:00:00:02", "CORP-EDGE-24", "2437 MHz"),
                ("w:aa:00:00:00:00:03", "HIGH-5G", "5745 MHz"),
                ("L:210:1950", "LTE-CELL-210", "880 MHz"),
            ]
            for exp_k, exp_lbl, exp_mhz in expected_order:
                page.keyboard.press("ArrowRight")
                st = page.evaluate(
                    """() => ({
                        sel: window.F_KB_SEL,
                        live: document.getElementById("canvasLive").textContent,
                        keysOrder: window.F.keys.map(function(x) { return x.k; })
                    })"""
                )
                self.assertEqual(st["sel"]["mode"], "emitter")
                self.assertEqual(st["sel"]["id"], exp_k)
                self.assertIn(exp_lbl, st["live"])
                self.assertIn(exp_mhz, st["live"])
                self.assertEqual(st["keysOrder"], setup["origOrder"])

            # ArrowLeft wraps backward to 5745, then steps to 2437 (watched)
            page.keyboard.press("ArrowLeft")
            self.assertEqual(page.evaluate("() => window.F_KB_SEL.id"), "w:aa:00:00:00:00:03")
            page.keyboard.press("ArrowLeft")
            st_watched = page.evaluate(
                """() => {
                    var fimgAfter = Array.prototype.slice.call(
                        window.FIMG.getContext("2d").getImageData(0, 0, 16, 16).data
                    );
                    return {
                        id: window.F_KB_SEL.id,
                        live: document.getElementById("canvasLive").textContent,
                        fimgAfter: fimgAfter
                    };
                }"""
            )
            self.assertEqual(st_watched["id"], "w:aa:00:00:00:00:02")
            self.assertIn("watched", st_watched["live"])
            self.assertEqual(st_watched["fimgAfter"], setup["fimgBefore"])

            # Enter opens #drawer for CORP-EDGE-24 and Escape closes #drawer + restores focus to #field
            page.keyboard.press("Enter")
            page.wait_for_timeout(150)
            dw = page.evaluate(
                """() => ({
                    display: window.getComputedStyle(document.getElementById("drawer")).display,
                    drawk: window.DRAWK,
                    activeId: document.activeElement ? document.activeElement.id : null
                })"""
            )
            self.assertNotEqual(dw["display"], "none")
            self.assertEqual(dw["drawk"], "w:aa:00:00:00:00:02")
            self.assertEqual(dw["activeId"], "drawer")

            page.keyboard.press("Escape")
            after_esc = page.evaluate(
                """() => ({
                    drawerDisplay: window.getComputedStyle(document.getElementById("drawer")).display,
                    activeId: document.activeElement ? document.activeElement.id : null
                })"""
            )
            self.assertEqual(after_esc["drawerDisplay"], "none")
            self.assertEqual(after_esc["activeId"], "field")

            # Honor FL.wifi, FL.lte, and TM.on filters
            filtered = page.evaluate(
                """() => {
                    window.FL.wifi = 0;
                    var lteOnly = window.fieldVisibleEmitters().map(function(e) { return e.k; });
                    window.FL.wifi = 1;
                    window.FL.lte = 0;
                    var wifiOnly = window.fieldVisibleEmitters().map(function(e) { return e.k; });
                    window.FL.lte = 1;
                    // TM cutoff at 70 minutes ago -> only rowFull and rowEarlyOnly have samples <= tmMaxMi (50)
                    window.TM.on = true;
                    window.TM.t = window.F.t1 - 70 * 60;
                    var tmFiltered = window.fieldVisibleEmitters().map(function(e) { return e.k; });
                    window.TM.on = false;
                    return { lteOnly: lteOnly, wifiOnly: wifiOnly, tmFiltered: tmFiltered };
                }"""
            )
            self.assertEqual(filtered["lteOnly"], ["L:210:1950"])
            self.assertEqual(filtered["wifiOnly"], ["w:aa:00:00:00:00:02", "w:aa:00:00:00:00:03"])
            self.assertEqual(filtered["tmFiltered"], ["L:210:1950", "w:aa:00:00:00:00:02"])

            # ArrowDown / ArrowUp steps visible F_EVT_PTS when FL.evt is enabled
            page.keyboard.press("ArrowDown")
            ev1 = page.evaluate(
                """() => ({
                    sel: window.F_KB_SEL,
                    live: document.getElementById("canvasLive").textContent
                })"""
            )
            self.assertEqual(ev1["sel"]["mode"], "event")
            self.assertIn("EVIL_TWIN", ev1["live"])

            # Second event has empty k -> Enter shows event toast without opening drawer
            page.keyboard.press("ArrowDown")
            ev2 = page.evaluate(
                """() => ({
                    sel: window.F_KB_SEL,
                    live: document.getElementById("canvasLive").textContent
                })"""
            )
            self.assertEqual(ev2["sel"]["mode"], "event")
            self.assertIn("CELL_RECONFIG", ev2["live"])

            page.keyboard.press("Enter")
            toast_txt = page.evaluate('() => document.getElementById("toast").textContent')
            self.assertIn("CELL_RECONFIG", toast_txt)
            self.assertEqual(
                page.evaluate('() => window.getComputedStyle(document.getElementById("drawer")).display'),
                "none",
            )

            # ArrowUp returns to EVIL_TWIN (with k) -> Enter opens #drawer
            page.keyboard.press("ArrowUp")
            page.keyboard.press("Enter")
            page.wait_for_timeout(150)
            self.assertEqual(page.evaluate("() => window.DRAWK"), "w:aa:00:00:00:00:02")
            page.keyboard.press("Escape")

            # Escape with no overlay open clears selection and stops propagation
            page.evaluate(
                """() => {
                    window._testDocEsc = 0;
                    window._testDocEscFn = function(ev) { if (ev.key === "Escape") window._testDocEsc++; };
                    document.addEventListener("keydown", window._testDocEscFn);
                    document.getElementById("field").focus();
                }"""
            )
            page.keyboard.press("ArrowRight")
            self.assertIsNotNone(page.evaluate("() => window.F_KB_SEL"))
            page.keyboard.press("Escape")
            esc_res = page.evaluate(
                """() => {
                    document.removeEventListener("keydown", window._testDocEscFn);
                    return { sel: window.F_KB_SEL, docEsc: window._testDocEsc };
                }"""
            )
            self.assertIsNone(esc_res["sel"])
            self.assertEqual(esc_res["docEsc"], 0)

            # Blur clears selection
            page.keyboard.press("ArrowRight")
            self.assertIsNotNone(page.evaluate("() => window.F_KB_SEL"))
            page.evaluate('() => document.getElementById("field").blur()')
            self.assertIsNone(page.evaluate("() => window.F_KB_SEL"))

            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
        finally:
            ctx.close()

    def test_graph_keyboard_navigation_focus_ring_and_drawer_restore(self):
        ctx, page, errors = self._open_page()
        try:
            setup = page.evaluate(
                """() => {
                    var nowSec = Math.floor(Date.now() / 1000);
                    window.HISTS_MINS = 1440;
                    if (window._LAST_FETCH) window._LAST_FETCH.fm = Date.now();
                    window.WATCH = { "w:bb:00:00:00:00:02": 1 };
                    window.INS = {
                        contacts: {
                            "w:bb:00:00:00:00:01": { label: "ALPHA-AP" },
                            "w:bb:00:00:00:00:02": { label: "BRAVO-WATCH" },
                            "w:bb:00:00:00:00:03": { label: "CHARLIE-AP" }
                        }
                    };
                    var pts = [];
                    for (var i = 0; i < 8; i++) pts.push([nowSec - i * 300, -55]);
                    window.HISTS = {
                        "w:bb:00:00:00:00:01": pts,
                        "w:bb:00:00:00:00:02": pts,
                        "w:bb:00:00:00:00:03": pts
                    };
                    window.setView("graph");
                    window.loadGraph();
                    var origOrder = window.GN.nodes.map(function(n) { return n.k; });
                    var xOrder = window.graphOrderedNodes().map(function(n) { return n.k; });
                    document.getElementById("graphC").focus();
                    return {
                        origOrder: origOrder,
                        xOrder: xOrder,
                        fallback: document.getElementById("graphC").textContent
                    };
                }"""
            )
            self.assertEqual(len(setup["xOrder"]), 3)
            self.assertIn("3 contact nodes", setup["fallback"])

            # ArrowRight steps GN.nodes in ascending x order without mutating GN.nodes
            for exp_k in setup["xOrder"] + [setup["xOrder"][0]]:
                page.keyboard.press("ArrowRight")
                st = page.evaluate(
                    """() => ({
                        kbKey: window.GRAPH_KB_KEY,
                        live: document.getElementById("canvasLive").textContent,
                        gnOrder: window.GN.nodes.map(function(n) { return n.k; })
                    })"""
                )
                self.assertEqual(st["kbKey"], exp_k)
                self.assertIn("Relationship Graph node:", st["live"])
                self.assertEqual(st["gnOrder"], setup["origOrder"])

            # Verify cyan focus ring is drawn in drawGraph when GRAPH_KB_KEY is active
            ring_count = page.evaluate(
                """() => {
                    var gc = document.getElementById("graphC");
                    var gctx = gc.getContext("2d");
                    var origArc = gctx.arc, origStroke = gctx.stroke, origBegin = gctx.beginPath;
                    var path = [], cyanRings = 0;
                    gctx.beginPath = function() { path = []; return origBegin.apply(this, arguments); };
                    gctx.arc = function(x, y, r) { path.push(["arc", r]); return origArc.apply(this, arguments); };
                    gctx.stroke = function() {
                        if (path.length === 1 && path[0][0] === "arc" && String(this.strokeStyle).toLowerCase() === "#2dccd3" && this.lineWidth >= 2) {
                            cyanRings++;
                        }
                        return origStroke.apply(this, arguments);
                    };
                    try { window.drawGraph(); } finally {
                        gctx.arc = origArc; gctx.stroke = origStroke; gctx.beginPath = origBegin;
                    }
                    return cyanRings;
                }"""
            )
            self.assertEqual(ring_count, 1)

            # ArrowLeft wraps backward to last node
            page.keyboard.press("ArrowLeft")
            self.assertEqual(page.evaluate("() => window.GRAPH_KB_KEY"), setup["xOrder"][-1])

            # Enter opens #drawer for active node; Escape closes #drawer and restores focus to #graphC
            page.keyboard.press("Enter")
            page.wait_for_timeout(150)
            dw = page.evaluate(
                """() => ({
                    display: window.getComputedStyle(document.getElementById("drawer")).display,
                    drawk: window.DRAWK,
                    activeId: document.activeElement ? document.activeElement.id : null
                })"""
            )
            self.assertNotEqual(dw["display"], "none")
            self.assertEqual(dw["drawk"], setup["xOrder"][-1])
            self.assertEqual(dw["activeId"], "drawer")

            page.keyboard.press("Escape")
            after_esc = page.evaluate(
                """() => ({
                    drawerDisplay: window.getComputedStyle(document.getElementById("drawer")).display,
                    activeId: document.activeElement ? document.activeElement.id : null
                })"""
            )
            self.assertEqual(after_esc["drawerDisplay"], "none")
            self.assertEqual(after_esc["activeId"], "graphC")

            # Escape with no overlay clears selection and stops propagation
            page.evaluate(
                """() => {
                    window._testGraphEsc = 0;
                    window._testGraphEscFn = function(ev) { if (ev.key === "Escape") window._testGraphEsc++; };
                    document.addEventListener("keydown", window._testGraphEscFn);
                    document.getElementById("graphC").focus();
                }"""
            )
            page.keyboard.press("ArrowRight")
            self.assertIsNotNone(page.evaluate("() => window.GRAPH_KB_KEY"))
            page.keyboard.press("Escape")
            esc_res = page.evaluate(
                """() => {
                    document.removeEventListener("keydown", window._testGraphEscFn);
                    return { kbKey: window.GRAPH_KB_KEY, docEsc: window._testGraphEsc };
                }"""
            )
            self.assertIsNone(esc_res["kbKey"])
            self.assertEqual(esc_res["docEsc"], 0)

            # Blur clears selection
            page.keyboard.press("ArrowRight")
            self.assertIsNotNone(page.evaluate("() => window.GRAPH_KB_KEY"))
            page.evaluate('() => document.getElementById("graphC").blur()')
            self.assertIsNone(page.evaluate("() => window.GRAPH_KB_KEY"))

            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
        finally:
            ctx.close()

    def test_graph_focus_ring_overlay_order_and_expanded_bounds(self):
        ctx, page, errors = self._open_page()
        try:
            res = page.evaluate(
                """() => {
                    window.setView("graph");
                    var gc = document.getElementById("graphC");
                    if (typeof window.syncCanvasSize === "function") window.syncCanvasSize(gc);
                    var gsz = (typeof window.canvasLogicalSize === "function")
                        ? window.canvasLogicalSize(gc, 1816, 940)
                        : { W: gc.width || 1816, H: gc.height || 940, dpr: 1 };
                    var W = gsz.W, H = gsz.H;

                    window.WATCH = { "w:aa:00:00:00:00:02": 1 };
                    window.INS = {
                        contacts: {
                            "w:aa:00:00:00:00:01": { label: "SEL-ALPHA" },
                            "w:aa:00:00:00:00:02": { label: "NEIGHBOR-B" },
                            "w:aa:00:00:00:00:03": { label: "CLOSE-C" }
                        }
                    };
                    // Node 0 is selected; node 1 is a higher-index watched neighbor overlapping the halo;
                    // node 2 is positioned just to the right so its primary label would clip the selected pill/halo if unexpanded.
                    var selX = Math.round(W * 0.45), selY = Math.round(H * 0.5);
                    window.GN = {
                        nodes: [
                            { k: "w:aa:00:00:00:00:01", x: selX, y: selY, deg: 2, ring: 0 },
                            { k: "w:aa:00:00:00:00:02", x: selX + 12, y: selY + 4, deg: 2, ring: 0 },
                            { k: "w:aa:00:00:00:00:03", x: selX + 26, y: selY - 2, deg: 1, ring: 0 }
                        ],
                        edges: [[0, 1, 4], [0, 2, 2]],
                        buck: {},
                        bcnt: { "w:aa:00:00:00:00:01": 10, "w:aa:00:00:00:00:02": 8, "w:aa:00:00:00:00:03": 6 },
                        NB: 20,
                        sparse: false,
                        rawCount: 3,
                        layoutW: W,
                        layoutH: H
                    };
                    window.GRAPH_KB_KEY = "w:aa:00:00:00:00:01";

                    var gctx = gc.getContext("2d");
                    var origBegin = gctx.beginPath, origArc = gctx.arc, origFill = gctx.fill;
                    var origStroke = gctx.stroke, origStrokeRect = gctx.strokeRect, origFillText = gctx.fillText;
                    var seq = 0, path = [], nodeFills = [], watchStrokes = [], focusRings = [];
                    var pillRects = [], labelDraws = [];

                    gctx.beginPath = function() { path = []; return origBegin.apply(this, arguments); };
                    gctx.arc = function(ax, ay, ar) { path.push({ x: ax, y: ay, r: ar }); return origArc.apply(this, arguments); };
                    gctx.fill = function() {
                        if (path.length === 1 && path[0].r >= 6) {
                            nodeFills.push({ seq: ++seq, x: path[0].x, y: path[0].y, r: path[0].r });
                        }
                        return origFill.apply(this, arguments);
                    };
                    gctx.stroke = function() {
                        if (path.length === 1) {
                            var ss = String(this.strokeStyle).toLowerCase();
                            if (ss === "#e21b79") {
                                watchStrokes.push({ seq: ++seq, x: path[0].x, y: path[0].y, r: path[0].r, lw: this.lineWidth });
                            } else if (ss === "#2dccd3" || ss.indexOf("45, 204, 211") !== -1 || ss.indexOf("45,204,211") !== -1) {
                                if (path[0].r >= 10) {
                                    focusRings.push({ seq: ++seq, x: path[0].x, y: path[0].y, r: path[0].r, lw: this.lineWidth });
                                }
                            }
                        }
                        return origStroke.apply(this, arguments);
                    };
                    gctx.strokeRect = function(rx, ry, rw, rh) {
                        var ss = String(this.strokeStyle).toLowerCase();
                        if (ss === "#2dccd3" && this.lineWidth >= 1.5) {
                            pillRects.push({ x: rx, y: ry, w: rw, h: rh, lw: this.lineWidth });
                        }
                        return origStrokeRect.apply(this, arguments);
                    };
                    gctx.fillText = function(txt, tx, ty) {
                        if (txt === "SEL-ALPHA" || txt === "NEIGHBOR-B" || txt === "CLOSE-C") {
                            var tw = this.measureText(txt).width || txt.length * 8.5;
                            var th = (W < 480) ? 13 : 16;
                            labelDraws.push({ txt: txt, x: tx, y: ty - th + 3, w: tw, h: th });
                        }
                        return origFillText.apply(this, arguments);
                    };

                    var lineWidthAfter = null;
                    try {
                        window.drawGraph();
                        lineWidthAfter = gctx.lineWidth;
                    } finally {
                        gctx.beginPath = origBegin;
                        gctx.arc = origArc;
                        gctx.fill = origFill;
                        gctx.stroke = origStroke;
                        gctx.strokeRect = origStrokeRect;
                        gctx.fillText = origFillText;
                    }

                    // Also test edge-clamped selected pill near canvas edges
                    var edgePills = [];
                    var edgePositions = [
                        { x: 14, y: 14 },
                        { x: W - 14, y: H - 14 }
                    ];
                    for (var ep = 0; ep < edgePositions.length; ep++) {
                        window.GN.nodes = [
                            { k: "w:aa:00:00:00:00:01", x: edgePositions[ep].x, y: edgePositions[ep].y, deg: 2, ring: 0 }
                        ];
                        window.GN.edges = [];
                        var cap = [];
                        gctx.strokeRect = function(rx, ry, rw, rh) {
                            if (String(this.strokeStyle).toLowerCase() === "#2dccd3" && this.lineWidth >= 1.5) {
                                cap.push({ x: rx, y: ry, w: rw, h: rh, lw: this.lineWidth });
                            }
                            return origStrokeRect.apply(this, arguments);
                        };
                        try { window.drawGraph(); } finally { gctx.strokeRect = origStrokeRect; }
                        edgePills.push(cap[0] || null);
                    }

                    return {
                        W: W,
                        H: H,
                        selX: selX,
                        selY: selY,
                        selR: 8,
                        nodeFills: nodeFills,
                        watchStrokes: watchStrokes,
                        focusRings: focusRings,
                        pillRects: pillRects,
                        labelDraws: labelDraws,
                        lineWidthAfter: lineWidthAfter,
                        edgePills: edgePills
                    };
                }"""
            )

            # 1. Focus rings paint on overlay pass after all base node fills and watched rings
            self.assertEqual(len(res["nodeFills"]), 3)
            self.assertEqual(len(res["watchStrokes"]), 1)
            self.assertEqual(len(res["focusRings"]), 2)
            last_base_seq = max(
                [nf["seq"] for nf in res["nodeFills"]]
                + [ws["seq"] for ws in res["watchStrokes"]]
            )
            for ring in res["focusRings"]:
                self.assertGreater(
                    ring["seq"],
                    last_base_seq,
                    f"Focus ring {ring} painted before last base node/watch ring ({last_base_seq})",
                )
            self.assertEqual([r["r"] for r in res["focusRings"]], [res["selR"] + 8, res["selR"] + 13])
            self.assertEqual([r["lw"] for r in res["focusRings"]], [2.5, 1.5])
            self.assertEqual(res["lineWidthAfter"], 1)

            # 2. Expanded halo (r + 14) and selected pill bounds do not collide with labels
            self.assertEqual(len(res["pillRects"]), 1)
            pill = res["pillRects"][0]
            halo_r = res["selR"] + 14
            halo_box = (
                res["selX"] - halo_r,
                res["selY"] - halo_r,
                res["selX"] + halo_r,
                res["selY"] + halo_r,
            )
            pill_visual = (
                pill["x"] - pill["lw"] / 2.0,
                pill["y"] - pill["lw"] / 2.0,
                pill["x"] + pill["w"] + pill["lw"] / 2.0,
                pill["y"] + pill["h"] + pill["lw"] / 2.0,
            )

            def overlaps(a, b):
                return not (a[2] <= b[0] or a[0] >= b[2] or a[3] <= b[1] or a[1] >= b[3])

            self.assertFalse(
                overlaps(pill_visual, halo_box),
                f"Selected pill {pill_visual} overlaps selected halo {halo_box}",
            )
            neighbor_labels = [ld for ld in res["labelDraws"] if ld["txt"] != "SEL-ALPHA"]
            self.assertGreaterEqual(len(neighbor_labels), 1)
            for nl in neighbor_labels:
                nbox = (nl["x"], nl["y"], nl["x"] + nl["w"], nl["y"] + nl["h"])
                self.assertFalse(
                    overlaps(nbox, halo_box),
                    f"Neighbor label {nl['txt']} {nbox} overlaps selected halo {halo_box}",
                )
                self.assertFalse(
                    overlaps(nbox, pill_visual),
                    f"Neighbor label {nl['txt']} {nbox} overlaps selected pill {pill_visual}",
                )

            # 3. Edge-clamped selected pills stay inside canvas bounds [0, W] x [0, H]
            for ep in res["edgePills"]:
                self.assertIsNotNone(ep)
                self.assertGreaterEqual(ep["x"] - ep["lw"] / 2.0, 0)
                self.assertGreaterEqual(ep["y"] - ep["lw"] / 2.0, 0)
                self.assertLessEqual(ep["x"] + ep["w"] + ep["lw"] / 2.0, res["W"])
                self.assertLessEqual(ep["y"] + ep["h"] + ep["lw"] / 2.0, res["H"])

            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
        finally:
            ctx.close()

    def test_graph_load_prunes_stale_kb_key_and_preserves_existing(self):
        ctx, page, errors = self._open_page()
        try:
            res = page.evaluate(
                """() => {
                    var nowSec = Math.floor(Date.now() / 1000);
                    window.HISTS_MINS = 1440;
                    if (window._LAST_FETCH) window._LAST_FETCH.fm = Date.now();
                    var pts = [];
                    for (var i = 0; i < 8; i++) pts.push([nowSec - i * 300, -55]);
                    window.HISTS = {
                        "w:cc:00:00:00:00:01": pts,
                        "w:cc:00:00:00:00:02": pts,
                        "w:cc:00:00:00:00:03": pts
                    };
                    window.setView("graph");
                    window.loadGraph();

                    // Select contact 1 and reload while it still exists (e.g. resize / live refresh)
                    window.GRAPH_KB_KEY = "w:cc:00:00:00:00:01";
                    window.loadGraph();
                    var preservedKey = window.GRAPH_KB_KEY;

                    // Remove contact 1 and reload -> GRAPH_KB_KEY must be pruned to null and no focus ring drawn
                    delete window.HISTS["w:cc:00:00:00:00:01"];
                    var gc = document.getElementById("graphC");
                    var gctx = gc.getContext("2d");
                    var origArc = gctx.arc, origStroke = gctx.stroke, origBegin = gctx.beginPath;
                    var path = [], ringsAfterPrune = 0;
                    gctx.beginPath = function() { path = []; return origBegin.apply(this, arguments); };
                    gctx.arc = function(ax, ay, ar) { path.push(ar); return origArc.apply(this, arguments); };
                    gctx.stroke = function() {
                        if (path.length === 1 && String(this.strokeStyle).toLowerCase() === "#2dccd3" && this.lineWidth >= 2) {
                            ringsAfterPrune++;
                        }
                        return origStroke.apply(this, arguments);
                    };
                    try { window.loadGraph(); } finally {
                        gctx.arc = origArc; gctx.stroke = origStroke; gctx.beginPath = origBegin;
                    }
                    var afterRemoveKey = window.GRAPH_KB_KEY;

                    // Empty HISTS -> prune GRAPH_KB_KEY to null
                    window.GRAPH_KB_KEY = "w:cc:00:00:00:00:02";
                    window.HISTS = {};
                    window.loadGraph();
                    var afterEmptyKey = window.GRAPH_KB_KEY;

                    // Sparse HISTS without selected contact -> prune GRAPH_KB_KEY to null
                    window.GRAPH_KB_KEY = "w:cc:00:00:00:00:02";
                    window.HISTS = { "w:cc:00:00:00:00:99": [[nowSec, -60]] };
                    window.loadGraph();
                    var afterSparseKey = window.GRAPH_KB_KEY;
                    var wasSparse = !!(window.GN && window.GN.sparse);

                    return {
                        preservedKey: preservedKey,
                        afterRemoveKey: afterRemoveKey,
                        ringsAfterPrune: ringsAfterPrune,
                        afterEmptyKey: afterEmptyKey,
                        afterSparseKey: afterSparseKey,
                        wasSparse: wasSparse
                    };
                }"""
            )
            self.assertEqual(res["preservedKey"], "w:cc:00:00:00:00:01")
            self.assertIsNone(res["afterRemoveKey"])
            self.assertEqual(res["ringsAfterPrune"], 0)
            self.assertIsNone(res["afterEmptyKey"])
            self.assertIsNone(res["afterSparseKey"])
            self.assertTrue(res["wasSparse"])
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
        finally:
            ctx.close()

    def test_telemetry_canvases_live_measured_and_standby_fallback_text(self):
        ctx, page, errors = self._open_page()
        try:
            res = page.evaluate(
                """() => {
                    var nowSec = Math.floor(Date.now() / 1000);
                    // Idle / standby checks
                    window.M = { ts: nowSec, state: {}, watchdog: { alerts: [] }, wifi: [], cells: [], phy: { vals: [] } };
                    window.HISTS = {};
                    window.HIST = { phy: [] };
                    window.DW = { key: "w:empty", facts: { ssid: "IDLE" }, hist: [] };
                    window.render();
                    window.spark();
                    window.timeline([], []);
                    window.renderLte();
                    window.paintHeat({ chans: [], grid: {}, ts: nowSec, t0: nowSec - 21600, bucket: 300 });
                    window.paintLTETruth({ cells: [], sim: "ABSENT" });
                    window.drawFx2();
                    window.drawSigLab(true);
                    window.drawDW();
                    var standby = {
                        hudScopeC: document.getElementById("hudScopeC").textContent,
                        tlc: document.getElementById("tlc").textContent,
                        spk: document.getElementById("spk").textContent,
                        heatC: document.getElementById("heatC").textContent,
                        phyBig: document.getElementById("phyBig").textContent,
                        lteC: document.getElementById("lteC").textContent,
                        wf: document.getElementById("wf").textContent,
                        heat: document.getElementById("heat").textContent,
                        sigC: document.getElementById("sigC").textContent,
                        dwC: document.getElementById("dwC").textContent
                    };

                    // Live measured payload checks
                    window.M = {
                        ts: nowSec,
                        state: {},
                        watchdog: { alerts: [{ ts: new Date(nowSec * 1000).toISOString(), rule: "NEW_BSSID", sev: "INFO" }] },
                        wifi: [{ bssid: "aa:bb:cc:dd:ee:11", ssid: "LIVE-AP", mhz: 2437, chan: 6, rssi: -48, first: nowSec - 60, last: nowSec }],
                        cells: [],
                        phy: { vals: [-72, -70, -68] }
                    };
                    window.HISTS = { "w:aa:bb:cc:dd:ee:11": [[nowSec - 120, -52], [nowSec - 60, -48], [nowSec, -46]] };
                    window.DW = { key: "w:aa:bb:cc:dd:ee:11", facts: { ssid: "LIVE-AP" }, hist: [[nowSec - 120, -52], [nowSec, -46]] };
                    window.render();
                    window.spark();
                    window.timeline(window.normContacts(), window.M.watchdog.alerts);
                    window.renderLte();
                    window.paintHeat({ chans: [1, 6], grid: { "1": [2, 3], "6": [5, 1] }, ts: nowSec, t0: nowSec - 21600, bucket: 300 });
                    window.paintLTETruth({ cells: [{ pci: 120, earfcn: 1950, first: nowSec - 300, last: nowSec }], sim: "ABSENT", hours: 24, bucket_count: 144 });
                    window.drawFx2();
                    window.drawSigLab(true);
                    window.drawDW();
                    var live = {
                        hudScopeC: document.getElementById("hudScopeC").textContent,
                        tlc: document.getElementById("tlc").textContent,
                        spk: document.getElementById("spk").textContent,
                        heatC: document.getElementById("heatC").textContent,
                        phyBig: document.getElementById("phyBig").textContent,
                        lteC: document.getElementById("lteC").textContent,
                        wf: document.getElementById("wf").textContent,
                        heat: document.getElementById("heat").textContent,
                        sigC: document.getElementById("sigC").textContent,
                        dwC: document.getElementById("dwC").textContent
                    };
                    return { standby: standby, live: live };
                }"""
            )
            for cid, txt in res["standby"].items():
                self.assertIn("STANDBY", txt, f"{cid} should contain STANDBY when idle, got {txt!r}")

            self.assertIn("1 active carriers", res["live"]["hudScopeC"])
            self.assertIn("1 alerts", res["live"]["tlc"])
            self.assertIn("-68 dBm", res["live"]["spk"])
            self.assertIn("2 CH", res["live"]["heatC"])
            self.assertIn("-72 to -68 dBm", res["live"]["phyBig"])
            self.assertIn("1 CARRIER", res["live"]["lteC"])
            self.assertIn("1 Wi-Fi BSS rows", res["live"]["wf"])
            self.assertIn("3 detections", res["live"]["heat"])
            self.assertIn("3 samples", res["live"]["sigC"])
            self.assertIn("LIVE-AP", res["live"]["dwC"])
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
        finally:
            ctx.close()

    def test_field_parked_cursor_skips_emitter_scans_on_throttled_and_pulse_frames(self):
        ctx, page, errors = self._open_page()
        try:
            res = page.evaluate(
                """() => {
                    var nowSec = Math.floor(Date.now() / 1000);
                    window.FNEXT = Date.now();
                    window.FL = { wifi: 1, lte: 1, evt: 1, watch: 1 };
                    window.TM.on = false;
                    window.TM.play = false;
                    var row = new Array(401).join(" ") + new Array(1041).join("M");
                    var keys = [];
                    for (var i = 0; i < 120; i++) {
                        var hex = i.toString(16);
                        if (hex.length < 2) hex = "0" + hex;
                        var k = "w:aa:bb:cc:dd:00:" + hex;
                        keys.push({
                            k: k,
                            ck: k,
                            label: "EMITTER-" + i,
                            mhz: 2412 + (i % 60) * 5,
                            kind: (i % 3 === 0) ? "lte" : "wifi",
                            row: row
                        });
                    }
                    window.WATCH = {};
                    window.WATCH[keys[0].k] = 1;
                    window.F = {
                        mins: 1440,
                        t1: nowSec,
                        watch: [keys[0].k],
                        keys: keys,
                        evts: [
                            { t: nowSec - 120, mhz: 2412, rule: "EVIL_TWIN", k: keys[0].k, detail: "pulse", layer: "wifi" }
                        ]
                    };
                    window.setView("field");
                    window.syncFieldSize();
                    window.buildField();
                    window.stopFieldLoop();

                    // Park cursor on first emitter and perform initial dirty render at ts=1000
                    window.F_KB_SEL = { mode: "emitter", id: keys[0].k };
                    window.F_DIRTY = true;
                    window.fieldLoop(1000);
                    var cachedAfterInitial = !!(window.F_KB_TGT && window.F_KB_TGT.id === keys[0].k);

                    // Instrument fieldVisibleEmitters to count scans
                    var origVisible = window.fieldVisibleEmitters;
                    var idleCalls = 0;
                    var pulseCalls = 0;
                    var changeCalls = 0;
                    var phase = "idle";
                    window.fieldVisibleEmitters = function() {
                        if (phase === "idle") idleCalls++;
                        else if (phase === "pulse") pulseCalls++;
                        else if (phase === "change") changeCalls++;
                        return origVisible.apply(this, arguments);
                    };

                    try {
                        // Throttled idle frames (< 83ms after ts=1000)
                        for (var f = 1; f <= 4; f++) {
                            window.fieldLoop(1000 + f * 16);
                        }
                        // Pulse-only frame (>= 83ms after ts=1000, stateChanged=false)
                        phase = "pulse";
                        window.fieldLoop(1100);
                        // More throttled idle frames (< 83ms after ts=1100)
                        phase = "idle";
                        for (var g = 1; g <= 4; g++) {
                            window.fieldLoop(1100 + g * 16);
                        }
                        // Genuine state change (Time Machine scrub) must refresh cached target
                        phase = "change";
                        window.TM.on = true;
                        window.TM.t = nowSec - 600;
                        window.fieldLoop(1200);
                        var cachedAfterTm = !!(window.F_KB_TGT && window.F_KB_TGT.id === keys[0].k);
                        // Throttled frame after TM scrub should not scan again
                        phase = "idle";
                        window.fieldLoop(1216);
                    } finally {
                        window.fieldVisibleEmitters = origVisible;
                    }

                    window.buildField();
                    var clearedAfterBuild = (window.F_KB_TGT === null);
                    window.F_DIRTY = true;
                    window.fieldLoop(1300);
                    var restoredAfterLoop = !!(window.F_KB_TGT && window.F_KB_TGT.id === keys[0].k);
                    window.stopFieldLoop();
                    var clearedAfterStop = (window.F_KB_TGT === null);

                    return {
                        cachedAfterInitial: cachedAfterInitial,
                        idleCalls: idleCalls,
                        pulseCalls: pulseCalls,
                        changeCalls: changeCalls,
                        cachedAfterTm: cachedAfterTm,
                        clearedAfterBuild: clearedAfterBuild,
                        restoredAfterLoop: restoredAfterLoop,
                        clearedAfterStop: clearedAfterStop
                    };
                }"""
            )
            self.assertTrue(res["cachedAfterInitial"])
            self.assertEqual(res["idleCalls"], 0, f"Expected 0 scans on throttled idle frames, got {res['idleCalls']}")
            self.assertEqual(res["pulseCalls"], 0, f"Expected 0 scans on pulse-only frame, got {res['pulseCalls']}")
            self.assertEqual(res["changeCalls"], 1, f"Expected 1 scan on TM state change, got {res['changeCalls']}")
            self.assertTrue(res["cachedAfterTm"])
            self.assertTrue(res["clearedAfterBuild"])
            self.assertTrue(res["restoredAfterLoop"])
            self.assertTrue(res["clearedAfterStop"])
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
        finally:
            ctx.close()

    def test_field_cursor_badge_truncates_and_bounds_text_on_narrow_viewports(self):
        for width in (320, 360, 390):
            with self.subTest(viewport_width=width):
                ctx, page, errors = self._open_page(viewport={"width": width, "height": 700})
                try:
                    res = page.evaluate(
                        """() => {
                            var nowSec = Math.floor(Date.now() / 1000);
                            window.FNEXT = Date.now();
                            window.FL = { wifi: 1, lte: 1, evt: 1, watch: 1 };
                            window.TM.on = false;
                            window.TM.play = false;
                            var k = "w:aa:00:00:00:00:99";
                            window.WATCH = {};
                            window.WATCH[k] = 1;
                            window.F = {
                                mins: 120,
                                t1: nowSec,
                                watch: [k],
                                keys: [
                                    {
                                        k: k,
                                        ck: k,
                                        label: "VERY-LONG-WATCHED-EMITTER-SSID-99",
                                        mhz: 5745,
                                        kind: "wifi",
                                        row: new Array(121).join("M")
                                    }
                                ],
                                evts: []
                            };
                            window.setView("field");
                            window.syncFieldSize();
                            window.buildField();
                            window.stopFieldLoop();
                            window.F_KB_SEL = { mode: "emitter", id: k };
                            window.F_DIRTY = true;

                            var c = document.getElementById("field");
                            var ctx = c.getContext("2d");
                            var origFillRect = ctx.fillRect;
                            var origFillText = ctx.fillText;
                            var badgeBox = null;
                            var badgeText = null;
                            ctx.fillRect = function(rx, ry, rw, rh) {
                                if (ry === 22 && rh === 24) {
                                    badgeBox = { x: rx, y: ry, w: rw, h: rh };
                                }
                                return origFillRect.apply(this, arguments);
                            };
                            ctx.fillText = function(txt, tx, ty, maxW) {
                                if (ty === 38) {
                                    var m = ctx.measureText(txt);
                                    badgeText = {
                                        txt: txt,
                                        x: tx,
                                        y: ty,
                                        maxW: maxW,
                                        measuredW: m ? m.width : null
                                    };
                                }
                                return origFillText.apply(this, arguments);
                            };
                            try {
                                window.fieldLoop();
                            } finally {
                                ctx.fillRect = origFillRect;
                                ctx.fillText = origFillText;
                            }
                            return { fw: window.FW, badgeBox: badgeBox, badgeText: badgeText };
                        }"""
                    )
                    self.assertIsNotNone(res["badgeBox"], "Cursor badge box was not drawn")
                    self.assertIsNotNone(res["badgeText"], "Cursor badge text was not drawn")
                    kbx = res["badgeBox"]["x"]
                    kbw = res["badgeBox"]["w"]
                    max_w = res["badgeText"]["maxW"]
                    txt = res["badgeText"]["txt"]
                    tx = res["badgeText"]["x"]
                    measured_w = res["badgeText"]["measuredW"]

                    self.assertIsNotNone(max_w, "fillText must receive explicit maxWidth")
                    self.assertLessEqual(max_w, kbw - 18)
                    self.assertEqual(max_w, max(16, kbw - 18))
                    self.assertTrue(txt.endswith("..."), f"Expected truncated badge ending in '...', got {txt!r}")
                    self.assertLessEqual(measured_w, max_w + 0.5)
                    self.assertLessEqual(tx + min(measured_w, max_w), kbx + kbw)
                    self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
                finally:
                    ctx.close()

    def test_graph_selected_label_fallback_renders_all_30_nodes_across_viewports(self):
        viewports = [
            (1280, 800),
            (800, 1280),
            (360, 800),
        ]
        for vw, vh in viewports:
            with self.subTest(viewport=f"{vw}x{vh}@2x"):
                ctx, page, errors = self._open_page(
                    viewport={"width": vw, "height": vh},
                    device_scale_factor=2,
                )
                try:
                    res = page.evaluate(
                        """() => {
                            var nowSec = Math.floor(Date.now() / 1000);
                            window.HISTS_MINS = 1440;
                            if (window._LAST_FETCH) window._LAST_FETCH.fm = Date.now();
                            window.WATCH = {
                                "w:dd:00:00:00:00:00": 1,
                                "w:dd:00:00:00:00:05": 1
                            };
                            var contacts = {};
                            var hists = {};
                            var allLabels = {};
                            for (var i = 0; i < 30; i++) {
                                var hex = (i < 16 ? "0" : "") + i.toString(16);
                                var k = (i % 3 === 0 ? "b:dd:00:00:00:00:" : "w:dd:00:00:00:00:") + hex;
                                var lbl = "NODE-" + (i < 10 ? "0" : "") + i + "-ALPHA";
                                contacts[k] = { label: lbl };
                                var pts = [];
                                // First 15: transient (8 buckets < 50% of 30); Next 15: anchor (18 buckets >= 50% of 30)
                                var cnt = (i < 15) ? 8 : 18;
                                var startBucket = (i < 15) ? (i % 10) : 0;
                                for (var b = 0; b < cnt; b++) {
                                    pts.push([nowSec - (startBucket + b) * 300, -52 - (i % 15)]);
                                }
                                hists[k] = pts;
                            }
                            window.INS = { contacts: contacts };
                            window.HISTS = hists;
                            window.setView("graph");
                            window.loadGraph();

                            var gc = document.getElementById("graphC");
                            var gsz = (typeof window.canvasLogicalSize === "function")
                                ? window.canvasLogicalSize(gc, 1816, 940)
                                : { W: gc.width || 1816, H: gc.height || 940, dpr: 1 };
                            var W = gsz.W, H = gsz.H;
                            var gctx = gc.getContext("2d");
                            var origStrokeRect = gctx.strokeRect;
                            var origFillText = gctx.fillText;

                            for (var j = 0; j < window.GN.nodes.length; j++) {
                                var nk = window.GN.nodes[j].k;
                                var rawLbl = contacts[nk] ? contacts[nk].label : nk.slice(2, 14);
                                allLabels[rawLbl.slice(0, W < 480 ? 12 : 18)] = nk;
                                allLabels[rawLbl.slice(0, W < 480 ? 8 : 10)] = nk;
                            }

                            var perNode = [];
                            for (var idx = 0; idx < window.GN.nodes.length; idx++) {
                                var node = window.GN.nodes[idx];
                                window.GRAPH_KB_KEY = node.k;
                                var expectedLbl = String(contacts[node.k].label).slice(0, W < 480 ? 12 : 18);
                                var seq = 0;
                                var pill = null;
                                var selText = null;
                                var maxOtherLabelSeq = 0;
                                var lineWidthAfter = null;

                                gctx.strokeRect = function(rx, ry, rw, rh) {
                                    if (String(this.strokeStyle).toLowerCase() === "#2dccd3" && this.lineWidth >= 1.5) {
                                        pill = { x: rx, y: ry, w: rw, h: rh, lw: this.lineWidth, seq: ++seq };
                                    }
                                    return origStrokeRect.apply(this, arguments);
                                };
                                gctx.fillText = function(txt, tx, ty) {
                                    if (txt === expectedLbl) {
                                        selText = { txt: txt, font: this.font, seq: ++seq };
                                    } else if (allLabels[txt]) {
                                        maxOtherLabelSeq = ++seq;
                                    }
                                    return origFillText.apply(this, arguments);
                                };
                                try {
                                    window.drawGraph();
                                    lineWidthAfter = gctx.lineWidth;
                                } finally {
                                    gctx.strokeRect = origStrokeRect;
                                    gctx.fillText = origFillText;
                                }
                                perNode.push({
                                    k: node.k,
                                    pill: pill,
                                    selText: selText,
                                    maxOtherLabelSeq: maxOtherLabelSeq,
                                    lineWidthAfter: lineWidthAfter
                                });
                            }
                            return {
                                W: W,
                                H: H,
                                nodeCount: window.GN.nodes.length,
                                perNode: perNode
                            };
                        }"""
                    )
                    self.assertEqual(res["nodeCount"], 30)
                    self.assertEqual(len(res["perNode"]), 30)
                    W = res["W"]
                    H = res["H"]
                    rendered = 0
                    for entry in res["perNode"]:
                        pill = entry["pill"]
                        sel_text = entry["selText"]
                        self.assertIsNotNone(
                            pill,
                            f"Selected pill dropped for {entry['k']} at {vw}x{vh}@2x",
                        )
                        self.assertIsNotNone(
                            sel_text,
                            f"Selected label text dropped for {entry['k']} at {vw}x{vh}@2x",
                        )
                        rendered += 1
                        self.assertGreaterEqual(pill["x"] - pill["lw"] / 2.0, 0)
                        self.assertGreaterEqual(pill["y"] - pill["lw"] / 2.0, 0)
                        self.assertLessEqual(pill["x"] + pill["w"] + pill["lw"] / 2.0, W)
                        self.assertLessEqual(pill["y"] + pill["h"] + pill["lw"] / 2.0, H)
                        self.assertTrue(
                            sel_text["font"].startswith("bold "),
                            f"Expected bold selected font, got {sel_text['font']!r}",
                        )
                        self.assertGreater(
                            pill["seq"],
                            entry["maxOtherLabelSeq"],
                            f"Selected pill for {entry['k']} did not paint on final overlay pass",
                        )
                        self.assertGreater(
                            sel_text["seq"],
                            entry["maxOtherLabelSeq"],
                            f"Selected text for {entry['k']} did not paint on final overlay pass",
                        )
                        self.assertEqual(entry["lineWidthAfter"], 1)
                    self.assertEqual(rendered, 30)
                    self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
                finally:
                    ctx.close()


if __name__ == "__main__":
    unittest.main()
