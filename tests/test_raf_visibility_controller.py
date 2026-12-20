"""Static ES5 and Playwright browser tests for centralized DeckLoops rAF visibility controller."""

import functools
import os
import re
import threading
import unittest
from http.server import ThreadingHTTPServer

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

from tests.test_responsive_boot_and_field import (
    DECK_DIR,
    INDEX_HTML,
    _QuietHandler,
    _install_api_stubs,
)


def _extract_block(src, start_marker, open_ch="{", close_ch="}"):
    start = src.index(start_marker)
    brace_start = src.index(open_ch, start)
    depth = 0
    for idx in range(brace_start, len(src)):
        ch = src[idx]
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return src[start : idx + 1]
    raise AssertionError(f"Unbalanced {open_ch}{close_ch} for {start_marker}")


class TestDeckLoopsStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()

    def test_controller_and_registrations_present(self):
        self.assertIn("var DeckLoops=(function(){", self.html)
        self.assertIn('DeckLoops.register("hudScope"', self.html)
        self.assertIn('DeckLoops.register("field"', self.html)
        self.assertIn('DeckLoops.register("bootCanvas"', self.html)
        self.assertIn('DeckLoops.register("opRig"', self.html)
        self.assertIn('DeckLoops.unregister("bootCanvas")', self.html)

        set_view_block = _extract_block(self.html, "function setView(")
        self.assertIn("DeckLoops.sync();", set_view_block)

        vis_match = re.search(
            r'document\.addEventListener\("visibilitychange",[^\n]+\);',
            self.html,
        )
        self.assertIsNotNone(vis_match)
        self.assertIn("DeckLoops.sync();", vis_match.group(0))

        draw_op_rig = _extract_block(self.html, "function drawOpRig()")
        enter_idx = draw_op_rig.index('DeckLoops.enter("opRig")')
        next_idx = draw_op_rig.index('DeckLoops.next("opRig")')
        self.assertLess(enter_idx, next_idx)
        self.assertNotIn("requestAnimationFrame(drawOpRig)", draw_op_rig)

    def test_deck_loops_and_modified_functions_strict_es5(self):
        snippets = {
            "DeckLoops": _extract_block(self.html, "var DeckLoops=(function(){"),
            "setView": _extract_block(self.html, "function setView("),
            "updateHudScope": _extract_block(self.html, "function updateHudScope("),
            "hudScopeLoop": _extract_block(self.html, "function hudScopeLoop()"),
            "fieldLoop": _extract_block(self.html, "function fieldLoop()"),
            "stopAnim": _extract_block(self.html, "function stopAnim()"),
            "drawOpRig": _extract_block(self.html, "function drawOpRig()"),
        }
        es6_patterns = [
            (r"\blet\b", "let"),
            (r"\bconst\b", "const"),
            (r"=>", "arrow function"),
            (r"\bclass\b", "class"),
            (r"`", "template literal"),
        ]
        for name, code in snippets.items():
            for pat, label in es6_patterns:
                self.assertNotRegex(
                    code, pat, f"Forbidden ES6 syntax ({label}) in {name}"
                )


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestDeckLoopsBrowser(unittest.TestCase):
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

    def _open_instrumented_page(self):
        ctx = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        _install_api_stubs(page)
        page.add_init_script(
            """
            (function() {
                window.__testHidden = false;
                Object.defineProperty(document, 'hidden', {
                    configurable: true,
                    get: function() { return window.__testHidden; }
                });
                var origRaf = window.requestAnimationFrame.bind(window);
                var origCaf = window.cancelAnimationFrame.bind(window);
                window.__rafTrack = {
                    queued: {},
                    runs: { hudScopeLoop: 0, drawOpRig: 0, tick: 0, fieldLoop: 0 },
                    maxPerName: { hudScopeLoop: 0, drawOpRig: 0, tick: 0, fieldLoop: 0 }
                };
                function countByName(name) {
                    var n = 0;
                    var ks = Object.keys(window.__rafTrack.queued);
                    for (var i = 0; i < ks.length; i++) {
                        if (window.__rafTrack.queued[ks[i]] === name) n++;
                    }
                    return n;
                }
                window.requestAnimationFrame = function(cb) {
                    var name = (cb && cb.name) ? cb.name : 'anon';
                    var id = origRaf(function(ts) {
                        delete window.__rafTrack.queued[id];
                        if (window.__rafTrack.runs.hasOwnProperty(name)) {
                            window.__rafTrack.runs[name]++;
                        }
                        cb(ts);
                    });
                    window.__rafTrack.queued[id] = name;
                    if (window.__rafTrack.maxPerName.hasOwnProperty(name)) {
                        var c = countByName(name);
                        if (c > window.__rafTrack.maxPerName[name]) {
                            window.__rafTrack.maxPerName[name] = c;
                        }
                    }
                    return id;
                };
                window.cancelAnimationFrame = function(id) {
                    delete window.__rafTrack.queued[id];
                    return origCaf(id);
                };
                window.__resetRuns = function() {
                    window.__rafTrack.runs = { hudScopeLoop: 0, drawOpRig: 0, tick: 0, fieldLoop: 0 };
                };
                window.__queuedCounts = function() {
                    var out = { hudScopeLoop: 0, drawOpRig: 0, tick: 0, fieldLoop: 0, total: 0 };
                    var ks = Object.keys(window.__rafTrack.queued);
                    for (var i = 0; i < ks.length; i++) {
                        var nm = window.__rafTrack.queued[ks[i]];
                        if (out.hasOwnProperty(nm)) {
                            out[nm]++;
                            out.total++;
                        }
                    }
                    return out;
                };
            })();
            """
        )
        page.goto(self.base_url, wait_until="load")
        page.wait_for_timeout(120)
        page.evaluate(
            """() => {
                if (!M) {
                    M = {
                        state: { lte: 'DIAG_LIVE_VIA_USB', wifi: 'SCANNING', lte_cells: [] },
                        watchdog: { alerts: [] },
                        wifi: [{ bssid: 'aa:bb:cc:dd:ee:01', ssid: 'TEST_AP', mhz: 2437, rssi: -55 }],
                        ring: [],
                        mib: null,
                        paging: null,
                        phy: null
                    };
                }
            }"""
        )
        return ctx, page, errors

    def test_visibility_gating_on_boot_hud_and_field(self):
        ctx, page, errors = self._open_instrumented_page()
        try:
            # 1. On initial load (#bootz visible, VIEW === "hud"), boot tick + hudScopeLoop + drawOpRig are active
            init_q = page.evaluate("window.__queuedCounts()")
            self.assertEqual(init_q["tick"], 1)
            self.assertEqual(init_q["hudScopeLoop"], 1)
            self.assertEqual(init_q["drawOpRig"], 1)
            self.assertEqual(init_q["fieldLoop"], 0)

            # 2. Hide document while on #bootz -> all handles cancelled, zero runs while hidden
            page.evaluate(
                """() => {
                    window.__testHidden = true;
                    document.dispatchEvent(new Event('visibilitychange'));
                    window.__resetRuns();
                }"""
            )
            q_hidden_boot = page.evaluate("window.__queuedCounts()")
            self.assertEqual(q_hidden_boot["total"], 0)
            self.assertEqual(page.evaluate("DeckLoops.activeCount()"), 0)
            page.wait_for_timeout(120)
            runs_hidden_boot = page.evaluate("window.__rafTrack.runs")
            self.assertEqual(
                runs_hidden_boot,
                {"hudScopeLoop": 0, "drawOpRig": 0, "tick": 0, "fieldLoop": 0},
            )

            # 3. Return to visible while still on #bootz -> boot tick + hud loops resume
            page.evaluate(
                """() => {
                    window.__testHidden = false;
                    document.dispatchEvent(new Event('visibilitychange'));
                    window.__resetRuns();
                }"""
            )
            page.wait_for_timeout(120)
            runs_vis_boot = page.evaluate("window.__rafTrack.runs")
            self.assertGreaterEqual(runs_vis_boot["tick"], 1)
            self.assertGreaterEqual(runs_vis_boot["hudScopeLoop"], 1)
            self.assertGreaterEqual(runs_vis_boot["drawOpRig"], 1)
            self.assertEqual(runs_vis_boot["fieldLoop"], 0)

            # 4. Dismiss #bootz -> wait > 440ms for stopAnim() -> tick unregisters permanently
            page.locator("#enterB").click()
            page.wait_for_timeout(550)
            self.assertEqual(page.evaluate("DeckLoops.handle('bootCanvas')"), 0)
            self.assertEqual(page.evaluate("window.__queuedCounts().tick"), 0)

            # Toggle hidden -> visible after boot dismissal: tick must NEVER restart
            page.evaluate(
                """() => {
                    window.__testHidden = true;
                    document.dispatchEvent(new Event('visibilitychange'));
                    window.__testHidden = false;
                    document.dispatchEvent(new Event('visibilitychange'));
                    window.__resetRuns();
                }"""
            )
            page.wait_for_timeout(120)
            after_dismiss = page.evaluate(
                "({ runs: window.__rafTrack.runs, q: window.__queuedCounts() })"
            )
            self.assertEqual(after_dismiss["runs"]["tick"], 0)
            self.assertEqual(after_dismiss["q"]["tick"], 0)
            self.assertGreaterEqual(after_dismiss["runs"]["hudScopeLoop"], 1)
            self.assertGreaterEqual(after_dismiss["runs"]["drawOpRig"], 1)

            # 5. Switch to every non-HUD tab -> hudScopeLoop and drawOpRig cancel immediately and run 0 times
            for tab in ("wifi", "lte", "fx", "pres", "graph", "alr", "act"):
                page.evaluate(
                    """(tab) => {
                        setView(tab);
                        window.__resetRuns();
                        updateHudScope([{skey:'w:1', id:'AP1', mhz:2437, sig:-55}]);
                    }""",
                    tab,
                )
                q_tab = page.evaluate("window.__queuedCounts()")
                self.assertEqual(q_tab["hudScopeLoop"], 0, f"hudScopeLoop queued on {tab}")
                self.assertEqual(q_tab["drawOpRig"], 0, f"drawOpRig queued on {tab}")
                page.wait_for_timeout(70)
                runs_tab = page.evaluate("window.__rafTrack.runs")
                self.assertEqual(runs_tab["hudScopeLoop"], 0, f"hudScopeLoop ran on {tab}")
                self.assertEqual(runs_tab["drawOpRig"], 0, f"drawOpRig ran on {tab}")

            # 6. Switch to field -> hud loops stay 0, fieldLoop runs once FIMG loads
            page.evaluate("setView('field');")
            page.wait_for_timeout(200)
            field_active = page.evaluate(
                "({ q: window.__queuedCounts(), fimg: !!FIMG })"
            )
            self.assertTrue(field_active["fimg"])
            self.assertEqual(field_active["q"]["fieldLoop"], 1)
            self.assertEqual(field_active["q"]["hudScopeLoop"], 0)
            self.assertEqual(field_active["q"]["drawOpRig"], 0)

            # Hide on field -> all loops stop
            page.evaluate(
                """() => {
                    window.__testHidden = true;
                    document.dispatchEvent(new Event('visibilitychange'));
                    window.__resetRuns();
                }"""
            )
            self.assertEqual(page.evaluate("window.__queuedCounts().total"), 0)
            page.wait_for_timeout(100)
            self.assertEqual(
                page.evaluate("window.__rafTrack.runs"),
                {"hudScopeLoop": 0, "drawOpRig": 0, "tick": 0, "fieldLoop": 0},
            )

            # 7. Calling setView('hud') and updateHudScope() while document.hidden is true starts nothing
            page.evaluate(
                """() => {
                    setView('hud');
                    updateHudScope([{skey:'w:2', id:'AP2', mhz:5180, sig:-60}]);
                    window.__resetRuns();
                }"""
            )
            self.assertEqual(page.evaluate("window.__queuedCounts().total"), 0)
            page.wait_for_timeout(100)
            self.assertEqual(
                page.evaluate("window.__rafTrack.runs"),
                {"hudScopeLoop": 0, "drawOpRig": 0, "tick": 0, "fieldLoop": 0},
            )

            # Unhide on hud -> both hudScopeLoop and drawOpRig resume with 1 handle each
            page.evaluate(
                """() => {
                    window.__testHidden = false;
                    document.dispatchEvent(new Event('visibilitychange'));
                    window.__resetRuns();
                }"""
            )
            page.wait_for_timeout(120)
            resumed_hud = page.evaluate(
                "({ runs: window.__rafTrack.runs, q: window.__queuedCounts() })"
            )
            self.assertGreaterEqual(resumed_hud["runs"]["hudScopeLoop"], 1)
            self.assertGreaterEqual(resumed_hud["runs"]["drawOpRig"], 1)
            self.assertEqual(resumed_hud["q"]["hudScopeLoop"], 1)
            self.assertEqual(resumed_hud["q"]["drawOpRig"], 1)
            self.assertEqual(resumed_hud["q"]["fieldLoop"], 0)
            self.assertEqual(resumed_hud["q"]["tick"], 0)

            # 8. Rapid tab switches and repeated visibilitychange toggles leave at most 1 handle per loop
            page.evaluate(
                """() => {
                    var tabs = ['hud', 'wifi', 'field', 'lte', 'hud', 'fx', 'field', 'hud'];
                    for (var r = 0; r < 4; r++) {
                        for (var i = 0; i < tabs.length; i++) {
                            setView(tabs[i]);
                            updateHudScope([{skey:'w:3', id:'AP3', mhz:2412, sig:-50}]);
                            window.__testHidden = true;
                            document.dispatchEvent(new Event('visibilitychange'));
                            window.__testHidden = false;
                            document.dispatchEvent(new Event('visibilitychange'));
                        }
                    }
                }"""
            )
            final_state = page.evaluate(
                "({ q: window.__queuedCounts(), maxPerName: window.__rafTrack.maxPerName })"
            )
            self.assertEqual(final_state["q"]["hudScopeLoop"], 1)
            self.assertEqual(final_state["q"]["drawOpRig"], 1)
            self.assertEqual(final_state["q"]["fieldLoop"], 0)
            self.assertEqual(final_state["q"]["tick"], 0)
            for name, mx in final_state["maxPerName"].items():
                self.assertLessEqual(
                    mx, 1, f"Loop {name} exceeded 1 concurrent rAF handle: {mx}"
                )

            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
