"""Regression tests for HUD canvas rAF lifecycle helpers (hudScopeLoop & drawOpRig)."""

import functools
import http.server
import os
import re
import threading
import unittest

try:
    from playwright.sync_api import sync_playwright

    HAS_PLAYWRIGHT = True
except ImportError:
    HAS_PLAYWRIGHT = False

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass


_RAF_INIT_SCRIPT = """
(function() {
    var origRaf = window.requestAnimationFrame.bind(window);
    var origCaf = window.cancelAnimationFrame.bind(window);
    window._hudRafState = {
        hudQueued: {},
        hudMaxQueued: 0,
        hudRuns: 0,
        opQueued: {},
        opMaxQueued: 0,
        opRuns: 0,
        hidden: false
    };
    Object.defineProperty(document, "hidden", {
        configurable: true,
        get: function() { return window._hudRafState.hidden; }
    });
    window.requestAnimationFrame = function(cb) {
        var name = cb && cb.name ? cb.name : "";
        var id = origRaf(function(ts) {
            if (window._hudRafState.hudQueued[id]) {
                delete window._hudRafState.hudQueued[id];
            }
            if (window._hudRafState.opQueued[id]) {
                delete window._hudRafState.opQueued[id];
            }
            if (name === "hudScopeLoop") {
                window._hudRafState.hudRuns++;
            } else if (name === "drawOpRig") {
                window._hudRafState.opRuns++;
            }
            cb(ts);
        });
        if (name === "hudScopeLoop") {
            window._hudRafState.hudQueued[id] = true;
            var hc = Object.keys(window._hudRafState.hudQueued).length;
            if (hc > window._hudRafState.hudMaxQueued) {
                window._hudRafState.hudMaxQueued = hc;
            }
        } else if (name === "drawOpRig") {
            window._hudRafState.opQueued[id] = true;
            var oc = Object.keys(window._hudRafState.opQueued).length;
            if (oc > window._hudRafState.opMaxQueued) {
                window._hudRafState.opMaxQueued = oc;
            }
        }
        return id;
    };
    window.cancelAnimationFrame = function(id) {
        if (window._hudRafState.hudQueued[id]) {
            delete window._hudRafState.hudQueued[id];
        }
        if (window._hudRafState.opQueued[id]) {
            delete window._hudRafState.opQueued[id];
        }
        return origCaf(id);
    };
})();
"""


class TestHudRafLifecycleStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()

    def test_hud_and_op_rig_lifecycle_helpers_present_and_wired(self):
        # Boot-state check and HUD lifecycle helpers
        self.assertIn("function isBootActive()", self.html)
        self.assertIn("function stopHudScopeLoop()", self.html)
        self.assertIn("function stopHudLoops()", self.html)
        self.assertIn("function startHudLoops()", self.html)
        self.assertIn(
            "function hudScopeLoop(){stopHudScopeLoop();"
            'if(VIEW!=="hud"||document.hidden||isBootActive()){HUD_RAF=0;return;}',
            self.html,
        )

        # Operator rig lifecycle helpers and no unconditional startup rAF
        op_start = self.html.index("// Reactive 2D Canvas Operator Rig")
        op_end = self.html.index("</script>", op_start)
        op_js = self.html[op_start:op_end]
        self.assertIn("var OP_RAF=0;", op_js)
        self.assertIn("function stopOpRigLoop()", op_js)
        self.assertIn("function startOpRigLoop()", op_js)
        self.assertIn("window.stopOpRigLoop=stopOpRigLoop;", op_js)
        self.assertIn("window.startOpRigLoop=startOpRigLoop;", op_js)
        self.assertIn("stopOpRigLoop();", op_js)
        self.assertIn(
            'if(VIEW!=="hud"||document.hidden||isBootActive()){OP_RAF=0;return;}',
            op_js,
        )
        self.assertIn("OP_RAF=requestAnimationFrame(drawOpRig);", op_js)
        self.assertNotIn("\n requestAnimationFrame(drawOpRig);", op_js)
        self.assertIn("startOpRigLoop();", op_js)

        # setView wires startHudLoops / stopHudLoops
        sv_start = self.html.index("function setView(")
        sv_end = self.html.index("function connect(", sv_start)
        sv_js = self.html[sv_start:sv_end]
        self.assertIn("startHudLoops()", sv_js)
        self.assertIn("stopHudLoops()", sv_js)
        self.assertNotIn("requestAnimationFrame(hudScopeLoop)", sv_js)

        # visibilitychange wires stopHudLoops / startHudLoops on a single line
        vis_match = re.search(
            r'document\.addEventListener\("visibilitychange",[^\n]+\);',
            self.html,
        )
        self.assertIsNotNone(vis_match, "visibilitychange listener not found")
        vis_js = vis_match.group(0)
        self.assertIn("stopHudLoops()", vis_js)
        self.assertIn('VIEW==="hud"', vis_js)
        self.assertIn("startHudLoops()", vis_js)

        # Boot done() calls startHudLoops() after removing #bootz
        done_start = self.html.index("function done(){")
        done_end = self.html.index("function leave()", done_start)
        done_js = self.html[done_start:done_end]
        self.assertIn("bz.parentNode.removeChild(bz)", done_js)
        self.assertIn("startHudLoops()", done_js)

    def test_chrome_56_strict_es5_syntax(self):
        # Extract modified JS blocks and verify strict ES5 (Chrome 56 WebView safe)
        snippets = []
        sv_start = self.html.index("function setView(")
        snippets.append(
            self.html[sv_start : self.html.index("function connect(", sv_start)]
        )

        hud_start = self.html.index("var HUD_CONS=")
        snippets.append(
            self.html[
                hud_start : self.html.index("function hudScopeLoop()", hud_start) + 200
            ]
        )

        vis_match = re.search(
            r'document\.addEventListener\("visibilitychange",[^\n]+\);',
            self.html,
        )
        self.assertIsNotNone(vis_match)
        snippets.append(vis_match.group(0))

        op_start = self.html.index("// Reactive 2D Canvas Operator Rig")
        snippets.append(self.html[op_start : self.html.index("</script>", op_start)])

        forbidden = [
            (r"\blet\s+", "let declaration"),
            (r"\bconst\s+", "const declaration"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
            (r"\basync\s+function", "async function"),
            (r"\bawait\s+", "await expression"),
        ]
        for snippet in snippets:
            for pattern, label in forbidden:
                self.assertIsNone(
                    re.search(pattern, snippet),
                    f"Found non-ES5 {label} in snippet: {snippet[:120]!r}",
                )


@unittest.skipUnless(HAS_PLAYWRIGHT, "playwright is not installed")
class TestHudRafLifecycleBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        handler = functools.partial(_QuietHandler, directory=DECK_DIR)
        cls.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.port = cls.httpd.server_address[1]
        cls.server_thread = threading.Thread(
            target=cls.httpd.serve_forever, daemon=True
        )
        cls.server_thread.start()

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

    def _open_deck_page(self, strip_bootz=False):
        page = self.browser.new_page(viewport={"width": 1920, "height": 1200})
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.add_init_script(_RAF_INIT_SCRIPT)

        def _route_api(route):
            route.fulfill(status=200, content_type="application/json", body="{}")

        page.route("**/api/**", _route_api)

        if strip_bootz:
            with open(INDEX_HTML, "r", encoding="utf-8") as fh:
                raw_html = fh.read()
            # Remove the #bootz element from initial HTML to test absent-#bootz edge case
            b_start = raw_html.index('<div id="bootz">')
            b_end = raw_html.index("\n</div>\n\n<script>", b_start)
            patched_html = raw_html[:b_start] + raw_html[b_end:]

            def _route_index(route):
                route.fulfill(
                    status=200,
                    content_type="text/html; charset=utf-8",
                    body=patched_html,
                )

            page.route("**/index.html", _route_index)

        page.goto(
            f"http://127.0.0.1:{self.port}/index.html",
            wait_until="domcontentloaded",
        )
        return page, errors

    def test_zero_frames_during_boot_off_tab_and_hidden_and_clean_resume(self):
        page, errors = self._open_deck_page(strip_bootz=False)
        try:
            # 1. While #bootz is active, neither hudScopeLoop nor drawOpRig should run
            page.wait_for_timeout(300)
            boot_state = page.evaluate(
                """() => ({
                    bootExists: !!document.getElementById("bootz"),
                    hudRuns: window._hudRafState.hudRuns,
                    opRuns: window._hudRafState.opRuns,
                    hudQueued: Object.keys(window._hudRafState.hudQueued).length,
                    opQueued: Object.keys(window._hudRafState.opQueued).length,
                    hudRaf: HUD_RAF
                })"""
            )
            self.assertTrue(boot_state["bootExists"])
            self.assertEqual(boot_state["hudRuns"], 0)
            self.assertEqual(boot_state["opRuns"], 0)
            self.assertEqual(boot_state["hudQueued"], 0)
            self.assertEqual(boot_state["opQueued"], 0)
            self.assertEqual(boot_state["hudRaf"], 0)

            # Even if updateHudScope / startHudLoops are invoked behind #bootz, zero frames start
            page.evaluate(
                """() => {
                    updateHudScope([{skey: "w1", id: "AP1", mhz: 2437, sig: -48}]);
                    startHudLoops();
                }"""
            )
            page.wait_for_timeout(120)
            boot_after_update = page.evaluate(
                """() => ({
                    hudRuns: window._hudRafState.hudRuns,
                    opRuns: window._hudRafState.opRuns,
                    hudQueued: Object.keys(window._hudRafState.hudQueued).length,
                    opQueued: Object.keys(window._hudRafState.opQueued).length
                })"""
            )
            self.assertEqual(boot_after_update["hudRuns"], 0)
            self.assertEqual(boot_after_update["opRuns"], 0)
            self.assertEqual(boot_after_update["hudQueued"], 0)
            self.assertEqual(boot_after_update["opQueued"], 0)

            # 2. Dismiss #bootz via #enterB -> wait past 440ms morph -> both loops start cleanly
            page.locator("#enterB").click()
            page.wait_for_function("!document.getElementById('bootz')", timeout=3000)
            page.wait_for_timeout(200)
            active_state = page.evaluate(
                """() => ({
                    hudRuns: window._hudRafState.hudRuns,
                    opRuns: window._hudRafState.opRuns,
                    hudQueued: Object.keys(window._hudRafState.hudQueued).length,
                    opQueued: Object.keys(window._hudRafState.opQueued).length,
                    hudMaxQueued: window._hudRafState.hudMaxQueued,
                    opMaxQueued: window._hudRafState.opMaxQueued,
                    hudRaf: HUD_RAF
                })"""
            )
            self.assertGreaterEqual(active_state["hudRuns"], 2)
            self.assertGreaterEqual(active_state["opRuns"], 2)
            self.assertEqual(active_state["hudQueued"], 1)
            self.assertEqual(active_state["opQueued"], 1)
            self.assertLessEqual(active_state["hudMaxQueued"], 1)
            self.assertLessEqual(active_state["opMaxQueued"], 1)
            self.assertNotEqual(active_state["hudRaf"], 0)

            # 3. Switch to non-HUD tabs -> both loops stop immediately and stay stopped
            page.evaluate("if (!window.M) window.M = {state: {}, wifi: []};")
            for tab in ("wifi", "lte", "alr", "fx", "field", "pres", "graph", "act"):
                page.evaluate(
                    """(v) => {
                        setView(v);
                        window._hudRafState.hudRuns = 0;
                        window._hudRafState.opRuns = 0;
                        updateHudScope([{skey: "w1", id: "AP1", mhz: 2437, sig: -48}]);
                        startHudLoops();
                    }""",
                    tab,
                )
                page.wait_for_timeout(80)
                off_tab = page.evaluate(
                    """() => ({
                        hudRuns: window._hudRafState.hudRuns,
                        opRuns: window._hudRafState.opRuns,
                        hudQueued: Object.keys(window._hudRafState.hudQueued).length,
                        opQueued: Object.keys(window._hudRafState.opQueued).length,
                        hudRaf: HUD_RAF
                    })"""
                )
                self.assertEqual(off_tab["hudRuns"], 0, f"hudScopeLoop ran on {tab}")
                self.assertEqual(off_tab["opRuns"], 0, f"drawOpRig ran on {tab}")
                self.assertEqual(off_tab["hudQueued"], 0, f"HUD_RAF queued on {tab}")
                self.assertEqual(off_tab["opQueued"], 0, f"OP_RAF queued on {tab}")
                self.assertEqual(off_tab["hudRaf"], 0, f"HUD_RAF non-zero on {tab}")

            # 4. Return to HUD and spam startHudLoops / updateHudScope / hudScopeLoop -> no duplicate rAFs
            page.evaluate(
                """() => {
                    setView("hud");
                    for (var i = 0; i < 10; i++) {
                        startHudLoops();
                        updateHudScope([{skey: "w1", id: "AP1", mhz: 2437, sig: -46}]);
                    }
                    for (var j = 0; j < 5; j++) {
                        hudScopeLoop();
                    }
                }"""
            )
            page.wait_for_timeout(150)
            resumed_hud = page.evaluate(
                """() => ({
                    hudRuns: window._hudRafState.hudRuns,
                    opRuns: window._hudRafState.opRuns,
                    hudQueued: Object.keys(window._hudRafState.hudQueued).length,
                    opQueued: Object.keys(window._hudRafState.opQueued).length,
                    hudMaxQueued: window._hudRafState.hudMaxQueued,
                    opMaxQueued: window._hudRafState.opMaxQueued
                })"""
            )
            self.assertGreaterEqual(resumed_hud["hudRuns"], 2)
            self.assertGreaterEqual(resumed_hud["opRuns"], 2)
            self.assertEqual(resumed_hud["hudQueued"], 1)
            self.assertEqual(resumed_hud["opQueued"], 1)
            self.assertLessEqual(resumed_hud["hudMaxQueued"], 1)
            self.assertLessEqual(resumed_hud["opMaxQueued"], 1)

            # 5. Hide document via visibilitychange -> both loops stop and stay stopped
            page.evaluate(
                """() => {
                    window._hudRafState.hidden = true;
                    document.dispatchEvent(new Event("visibilitychange"));
                    window._hudRafState.hudRuns = 0;
                    window._hudRafState.opRuns = 0;
                    updateHudScope([{skey: "w1", id: "AP1", mhz: 2437, sig: -44}]);
                    startHudLoops();
                    hudScopeLoop();
                    // Simulate long hidden period (>10s) to verify HUD_WF_TS resets on resume
                    HUD_WF_TS = Date.now() - 60000;
                }"""
            )
            page.wait_for_timeout(150)
            hidden_state = page.evaluate(
                """() => ({
                    hudRuns: window._hudRafState.hudRuns,
                    opRuns: window._hudRafState.opRuns,
                    hudQueued: Object.keys(window._hudRafState.hudQueued).length,
                    opQueued: Object.keys(window._hudRafState.opQueued).length,
                    hudRaf: HUD_RAF
                })"""
            )
            self.assertEqual(hidden_state["hudRuns"], 0)
            self.assertEqual(hidden_state["opRuns"], 0)
            self.assertEqual(hidden_state["hudQueued"], 0)
            self.assertEqual(hidden_state["opQueued"], 0)
            self.assertEqual(hidden_state["hudRaf"], 0)

            # 6. Restore document.hidden = false -> both loops resume cleanly and HUD_WF_TS recovers
            page.evaluate(
                """() => {
                    window._hudRafState.hidden = false;
                    document.dispatchEvent(new Event("visibilitychange"));
                }"""
            )
            page.wait_for_timeout(180)
            visible_again = page.evaluate(
                """() => ({
                    hudRuns: window._hudRafState.hudRuns,
                    opRuns: window._hudRafState.opRuns,
                    hudQueued: Object.keys(window._hudRafState.hudQueued).length,
                    opQueued: Object.keys(window._hudRafState.opQueued).length,
                    hudMaxQueued: window._hudRafState.hudMaxQueued,
                    opMaxQueued: window._hudRafState.opMaxQueued,
                    wfLagMs: Date.now() - HUD_WF_TS
                })"""
            )
            self.assertGreaterEqual(visible_again["hudRuns"], 2)
            self.assertGreaterEqual(visible_again["opRuns"], 2)
            self.assertEqual(visible_again["hudQueued"], 1)
            self.assertEqual(visible_again["opQueued"], 1)
            self.assertLessEqual(visible_again["hudMaxQueued"], 1)
            self.assertLessEqual(visible_again["opMaxQueued"], 1)
            self.assertLess(visible_again["wfLagMs"], 5000)

            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            page.close()

    def test_starts_immediately_when_bootz_is_absent_on_load(self):
        page, errors = self._open_deck_page(strip_bootz=True)
        try:
            page.wait_for_timeout(200)
            state = page.evaluate(
                """() => ({
                    bootExists: !!document.getElementById("bootz"),
                    hudRuns: window._hudRafState.hudRuns,
                    opRuns: window._hudRafState.opRuns,
                    hudQueued: Object.keys(window._hudRafState.hudQueued).length,
                    opQueued: Object.keys(window._hudRafState.opQueued).length,
                    hudMaxQueued: window._hudRafState.hudMaxQueued,
                    opMaxQueued: window._hudRafState.opMaxQueued
                })"""
            )
            self.assertFalse(state["bootExists"])
            self.assertGreaterEqual(state["hudRuns"], 2)
            self.assertGreaterEqual(state["opRuns"], 2)
            self.assertEqual(state["hudQueued"], 1)
            self.assertEqual(state["opQueued"], 1)
            self.assertLessEqual(state["hudMaxQueued"], 1)
            self.assertLessEqual(state["opMaxQueued"], 1)
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            page.close()


if __name__ == "__main__":
    unittest.main()
