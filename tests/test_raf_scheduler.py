"""Regression tests for centralized RAF_SCHED canvas loop lifecycle gating."""

import functools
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
from tests.test_terrain_and_boot_perf import _extract_function_body


RAF_INSTRUMENT_INIT_SCRIPT = """
(function() {
    var origRaf = window.requestAnimationFrame.bind(window);
    var origCaf = window.cancelAnimationFrame.bind(window);
    window.__rafHidden = false;
    Object.defineProperty(document, 'hidden', {
        configurable: true,
        get: function() { return window.__rafHidden; }
    });
    window.__rafMon = {
        counts: {},
        queuedByName: {},
        maxQueuedByName: {},
        idToName: {},
        totalQueued: 0,
        resetCounts: function() {
            this.counts = {};
        },
        resetMaxQueued: function() {
            this.maxQueuedByName = {};
        },
        queuedCount: function(name) {
            return this.queuedByName[name] || 0;
        },
        countOf: function(name) {
            return this.counts[name] || 0;
        }
    };
    window.requestAnimationFrame = function(cb) {
        var name = (cb && cb.name) ? cb.name : 'anonymous';
        var id = origRaf(function(ts) {
            var tracked = window.__rafMon.idToName[id];
            if (tracked) {
                delete window.__rafMon.idToName[id];
                window.__rafMon.queuedByName[tracked] = Math.max(
                    0,
                    (window.__rafMon.queuedByName[tracked] || 1) - 1
                );
                window.__rafMon.totalQueued = Math.max(0, window.__rafMon.totalQueued - 1);
            }
            window.__rafMon.counts[name] = (window.__rafMon.counts[name] || 0) + 1;
            return cb(ts);
        });
        window.__rafMon.idToName[id] = name;
        var nextQ = (window.__rafMon.queuedByName[name] || 0) + 1;
        window.__rafMon.queuedByName[name] = nextQ;
        window.__rafMon.totalQueued += 1;
        if (nextQ > (window.__rafMon.maxQueuedByName[name] || 0)) {
            window.__rafMon.maxQueuedByName[name] = nextQ;
        }
        return id;
    };
    window.cancelAnimationFrame = function(id) {
        var tracked = window.__rafMon.idToName[id];
        if (tracked) {
            delete window.__rafMon.idToName[id];
            window.__rafMon.queuedByName[tracked] = Math.max(
                0,
                (window.__rafMon.queuedByName[tracked] || 1) - 1
            );
            window.__rafMon.totalQueued = Math.max(0, window.__rafMon.totalQueued - 1);
        }
        return origCaf(id);
    };
})();
"""


class TestRafSchedulerStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()

    def test_scheduler_and_helpers_present_and_strict_es5(self):
        self.assertIn("var RAF_SCHED=(function(){", self.html)
        self.assertIn("function isBootOccluding()", self.html)
        self.assertIn("function syncBootVideo()", self.html)
        for method in ("register:register", "sync:sync", "syncAll:syncAll", "stop:stop"):
            self.assertIn(method, self.html)

        sched_start = self.html.index("function isBootOccluding()")
        sched_end = self.html.index("function esc(", sched_start)
        sched_src = self.html[sched_start:sched_end]

        es6_patterns = [
            (r"\blet\s+", "let declaration"),
            (r"\bconst\s+", "const declaration"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
            (r"\basync\b", "async keyword"),
            (r"\bawait\b", "await keyword"),
            (r"\bResizeObserver\b", "ResizeObserver"),
        ]
        for pattern, label in es6_patterns:
            self.assertIsNone(
                re.search(pattern, sched_src),
                f"ES5 violation ({label}) found in RAF_SCHED / boot helpers",
            )

    def test_loops_use_scheduler_and_countup_preserved(self):
        hud_body = _extract_function_body(self.html, "function hudScopeLoop()")
        op_body = _extract_function_body(self.html, "function drawOpRig()")
        tick_body = _extract_function_body(self.html, "function tick()")
        countup_body = _extract_function_body(self.html, "function countUp(")

        self.assertNotIn("requestAnimationFrame", hud_body)
        self.assertNotIn("requestAnimationFrame", op_body)
        self.assertNotIn("requestAnimationFrame", tick_body)
        self.assertIn("requestAnimationFrame(step)", countup_body)

        self.assertIn('RAF_SCHED.register("hudScope"', self.html)
        self.assertIn('RAF_SCHED.register("opRig"', self.html)
        self.assertIn('RAF_SCHED.register("bootTick"', self.html)
        self.assertIn('RAF_SCHED.register("field"', self.html)


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestRafSchedulerBrowser(unittest.TestCase):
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

    def _open_page(self, user_agent=None):
        ctx_kwargs = {"viewport": {"width": 1280, "height": 800}}
        if user_agent:
            ctx_kwargs["user_agent"] = user_agent
        ctx = self.browser.new_context(**ctx_kwargs)
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        _install_api_stubs(page)
        page.add_init_script(RAF_INSTRUMENT_INIT_SCRIPT)
        page.goto(self.base_url, wait_until="domcontentloaded")
        return ctx, page, errors

    def test_cold_boot_occlusion_and_hidden_pauses_boot_and_video(self):
        ctx, page, errors = self._open_page()
        try:
            page.wait_for_timeout(150)
            page.evaluate("window.__rafMon.resetCounts(); window.__rafMon.resetMaxQueued();")
            page.wait_for_timeout(350)
            boot_stats = page.evaluate(
                """() => ({
                    occluding: isBootOccluding(),
                    tickCount: window.__rafMon.countOf('tick'),
                    hudCount: window.__rafMon.countOf('hudScopeLoop'),
                    opCount: window.__rafMon.countOf('drawOpRig'),
                    fieldCount: window.__rafMon.countOf('fieldLoop'),
                    maxTick: window.__rafMon.maxQueuedByName['tick'] || 0,
                    maxHud: window.__rafMon.maxQueuedByName['hudScopeLoop'] || 0,
                    maxOp: window.__rafMon.maxQueuedByName['drawOpRig'] || 0
                })"""
            )
            self.assertTrue(boot_stats["occluding"])
            self.assertGreaterEqual(boot_stats["tickCount"], 5)
            self.assertEqual(boot_stats["hudCount"], 0)
            self.assertEqual(boot_stats["opCount"], 0)
            self.assertEqual(boot_stats["fieldCount"], 0)
            self.assertLessEqual(boot_stats["maxTick"], 1)
            self.assertEqual(boot_stats["maxHud"], 0)
            self.assertEqual(boot_stats["maxOp"], 0)

            # Hide page during cold boot -> all loops stop and #bootVid pauses
            page.evaluate(
                """() => {
                    window.__rafHidden = true;
                    document.dispatchEvent(new Event('visibilitychange'));
                    window.__rafMon.resetCounts();
                }"""
            )
            page.wait_for_timeout(250)
            hidden_boot = page.evaluate(
                """() => {
                    var bv = document.getElementById('bootVid');
                    return {
                        tickCount: window.__rafMon.countOf('tick'),
                        hudCount: window.__rafMon.countOf('hudScopeLoop'),
                        opCount: window.__rafMon.countOf('drawOpRig'),
                        fieldCount: window.__rafMon.countOf('fieldLoop'),
                        queuedTick: window.__rafMon.queuedCount('tick'),
                        queuedHud: window.__rafMon.queuedCount('hudScopeLoop'),
                        queuedOp: window.__rafMon.queuedCount('drawOpRig'),
                        queuedField: window.__rafMon.queuedCount('fieldLoop'),
                        vidPaused: bv ? bv.paused : true
                    };
                }"""
            )
            self.assertEqual(hidden_boot["tickCount"], 0)
            self.assertEqual(hidden_boot["hudCount"], 0)
            self.assertEqual(hidden_boot["opCount"], 0)
            self.assertEqual(hidden_boot["fieldCount"], 0)
            self.assertEqual(hidden_boot["queuedTick"], 0)
            self.assertEqual(hidden_boot["queuedHud"], 0)
            self.assertEqual(hidden_boot["queuedOp"], 0)
            self.assertEqual(hidden_boot["queuedField"], 0)
            self.assertTrue(hidden_boot["vidPaused"])

            # Return to visible during cold boot -> only boot tick resumes
            page.evaluate(
                """() => {
                    window.__rafMon.resetCounts();
                    window.__rafMon.resetMaxQueued();
                    window.__rafHidden = false;
                    document.dispatchEvent(new Event('visibilitychange'));
                }"""
            )
            page.wait_for_timeout(250)
            resumed_boot = page.evaluate(
                """() => ({
                    tickCount: window.__rafMon.countOf('tick'),
                    hudCount: window.__rafMon.countOf('hudScopeLoop'),
                    opCount: window.__rafMon.countOf('drawOpRig'),
                    fieldCount: window.__rafMon.countOf('fieldLoop'),
                    maxTick: window.__rafMon.maxQueuedByName['tick'] || 0
                })"""
            )
            self.assertGreaterEqual(resumed_boot["tickCount"], 3)
            self.assertEqual(resumed_boot["hudCount"], 0)
            self.assertEqual(resumed_boot["opCount"], 0)
            self.assertEqual(resumed_boot["fieldCount"], 0)
            self.assertLessEqual(resumed_boot["maxTick"], 1)
            self.assertEqual(errors, [])
        finally:
            ctx.close()

    def test_off_hud_tabs_hidden_and_repeated_switches_single_handle(self):
        ctx, page, errors = self._open_page()
        try:
            page.wait_for_timeout(200)
            # Dismiss via #enterB click
            page.evaluate("if (!M) { M = {state: {wifi: 'LIVE', lte: 'LIVE'}, watchdog: {alerts: []}, wifi: [], ring: []}; }")
            page.locator("#enterB").click()
            page.wait_for_timeout(520)

            # Verify bootz removed, bootTick stopped, HUD loops running
            page.evaluate("window.__rafMon.resetCounts(); window.__rafMon.resetMaxQueued();")
            page.wait_for_timeout(250)
            hud_stats = page.evaluate(
                """() => ({
                    bootExists: !!document.getElementById('bootz'),
                    tickCount: window.__rafMon.countOf('tick'),
                    hudCount: window.__rafMon.countOf('hudScopeLoop'),
                    opCount: window.__rafMon.countOf('drawOpRig'),
                    fieldCount: window.__rafMon.countOf('fieldLoop'),
                    maxHud: window.__rafMon.maxQueuedByName['hudScopeLoop'] || 0,
                    maxOp: window.__rafMon.maxQueuedByName['drawOpRig'] || 0
                })"""
            )
            self.assertFalse(hud_stats["bootExists"])
            self.assertEqual(hud_stats["tickCount"], 0)
            self.assertGreaterEqual(hud_stats["hudCount"], 3)
            self.assertGreaterEqual(hud_stats["opCount"], 3)
            self.assertEqual(hud_stats["fieldCount"], 0)
            self.assertLessEqual(hud_stats["maxHud"], 1)
            self.assertLessEqual(hud_stats["maxOp"], 1)

            # Non-HUD tabs must produce 0 hudScopeLoop, 0 drawOpRig, 0 fieldLoop
            for tab in ("wifi", "lte", "fx", "act", "pres", "graph"):
                with self.subTest(tab=tab):
                    page.evaluate(
                        f"setView('{tab}'); window.__rafMon.resetCounts();"
                    )
                    page.wait_for_timeout(140)
                    tab_stats = page.evaluate(
                        """() => ({
                            hudCount: window.__rafMon.countOf('hudScopeLoop'),
                            opCount: window.__rafMon.countOf('drawOpRig'),
                            fieldCount: window.__rafMon.countOf('fieldLoop'),
                            queuedHud: window.__rafMon.queuedCount('hudScopeLoop'),
                            queuedOp: window.__rafMon.queuedCount('drawOpRig'),
                            queuedField: window.__rafMon.queuedCount('fieldLoop')
                        })"""
                    )
                    self.assertEqual(tab_stats["hudCount"], 0)
                    self.assertEqual(tab_stats["opCount"], 0)
                    self.assertEqual(tab_stats["fieldCount"], 0)
                    self.assertEqual(tab_stats["queuedHud"], 0)
                    self.assertEqual(tab_stats["queuedOp"], 0)
                    self.assertEqual(tab_stats["queuedField"], 0)

            # Field tab runs only fieldLoop
            page.evaluate("setView('field');")
            page.wait_for_timeout(200)
            page.evaluate("window.__rafMon.resetCounts(); window.__rafMon.resetMaxQueued();")
            page.wait_for_timeout(200)
            field_stats = page.evaluate(
                """() => ({
                    hudCount: window.__rafMon.countOf('hudScopeLoop'),
                    opCount: window.__rafMon.countOf('drawOpRig'),
                    fieldCount: window.__rafMon.countOf('fieldLoop'),
                    maxField: window.__rafMon.maxQueuedByName['fieldLoop'] || 0
                })"""
            )
            self.assertEqual(field_stats["hudCount"], 0)
            self.assertEqual(field_stats["opCount"], 0)
            self.assertGreaterEqual(field_stats["fieldCount"], 3)
            self.assertLessEqual(field_stats["maxField"], 1)

            # Hide on HUD -> 0 callbacks across all 4 loops; resume -> single handle each
            page.evaluate(
                """() => {
                    setView('hud');
                    window.__rafMon.resetMaxQueued();
                    for (var i = 0; i < 10; i++) {
                        setView('wifi');
                        setView('hud');
                        tmSet(i * 5);
                        updateHudScope(HUD_CONS);
                    }
                    window.__rafHidden = true;
                    document.dispatchEvent(new Event('visibilitychange'));
                    window.__rafMon.resetCounts();
                }"""
            )
            page.wait_for_timeout(200)
            hidden_hud = page.evaluate(
                """() => ({
                    tickCount: window.__rafMon.countOf('tick'),
                    hudCount: window.__rafMon.countOf('hudScopeLoop'),
                    opCount: window.__rafMon.countOf('drawOpRig'),
                    fieldCount: window.__rafMon.countOf('fieldLoop'),
                    maxHud: window.__rafMon.maxQueuedByName['hudScopeLoop'] || 0,
                    maxOp: window.__rafMon.maxQueuedByName['drawOpRig'] || 0
                })"""
            )
            self.assertEqual(hidden_hud["tickCount"], 0)
            self.assertEqual(hidden_hud["hudCount"], 0)
            self.assertEqual(hidden_hud["opCount"], 0)
            self.assertEqual(hidden_hud["fieldCount"], 0)
            self.assertLessEqual(hidden_hud["maxHud"], 1)
            self.assertLessEqual(hidden_hud["maxOp"], 1)

            page.evaluate(
                """() => {
                    window.__rafMon.resetCounts();
                    window.__rafMon.resetMaxQueued();
                    window.__rafHidden = false;
                    document.dispatchEvent(new Event('visibilitychange'));
                }"""
            )
            page.wait_for_timeout(200)
            resumed_hud = page.evaluate(
                """() => ({
                    tickCount: window.__rafMon.countOf('tick'),
                    hudCount: window.__rafMon.countOf('hudScopeLoop'),
                    opCount: window.__rafMon.countOf('drawOpRig'),
                    fieldCount: window.__rafMon.countOf('fieldLoop'),
                    maxHud: window.__rafMon.maxQueuedByName['hudScopeLoop'] || 0,
                    maxOp: window.__rafMon.maxQueuedByName['drawOpRig'] || 0
                })"""
            )
            self.assertEqual(resumed_hud["tickCount"], 0)
            self.assertGreaterEqual(resumed_hud["hudCount"], 3)
            self.assertGreaterEqual(resumed_hud["opCount"], 3)
            self.assertEqual(resumed_hud["fieldCount"], 0)
            self.assertLessEqual(resumed_hud["maxHud"], 1)
            self.assertLessEqual(resumed_hud["maxOp"], 1)
            self.assertEqual(errors, [])
        finally:
            ctx.close()

    def test_enter_key_dismisses_boot_pauses_video_and_starts_hud(self):
        ctx, page, errors = self._open_page()
        try:
            page.wait_for_timeout(200)
            page.keyboard.press("Enter")
            # Immediately during morph: video paused, HUD loops started
            page.wait_for_timeout(80)
            during_morph = page.evaluate(
                """() => {
                    var bv = document.getElementById('bootVid');
                    return {
                        occluding: isBootOccluding(),
                        vidPaused: bv ? bv.paused : true,
                        queuedHud: window.__rafMon.queuedCount('hudScopeLoop'),
                        queuedOp: window.__rafMon.queuedCount('drawOpRig')
                    };
                }"""
            )
            self.assertFalse(during_morph["occluding"])
            self.assertTrue(during_morph["vidPaused"])
            self.assertEqual(during_morph["queuedHud"], 1)
            self.assertEqual(during_morph["queuedOp"], 1)

            # After 440ms cleanup: tick stopped, HUD loops running
            page.wait_for_timeout(460)
            page.evaluate("window.__rafMon.resetCounts();")
            page.wait_for_timeout(200)
            after_morph = page.evaluate(
                """() => ({
                    bootExists: !!document.getElementById('bootz'),
                    tickCount: window.__rafMon.countOf('tick'),
                    hudCount: window.__rafMon.countOf('hudScopeLoop'),
                    opCount: window.__rafMon.countOf('drawOpRig')
                })"""
            )
            self.assertFalse(after_morph["bootExists"])
            self.assertEqual(after_morph["tickCount"], 0)
            self.assertGreaterEqual(after_morph["hudCount"], 3)
            self.assertGreaterEqual(after_morph["opCount"], 3)
            self.assertEqual(errors, [])
        finally:
            ctx.close()

    def test_webview_auto_dismiss_pauses_video_and_starts_hud(self):
        ctx, page, errors = self._open_page(
            user_agent="Mozilla/5.0 (Linux; Android 11; wv) AppleWebKit/537.36 Chrome/56.0.2924.87 Safari/537.36"
        )
        try:
            # Wait past 3600ms WebView auto-dismiss + 440ms morph cleanup
            page.wait_for_timeout(4300)
            page.evaluate("window.__rafMon.resetCounts();")
            page.wait_for_timeout(200)
            stats = page.evaluate(
                """() => ({
                    bootExists: !!document.getElementById('bootz'),
                    tickCount: window.__rafMon.countOf('tick'),
                    hudCount: window.__rafMon.countOf('hudScopeLoop'),
                    opCount: window.__rafMon.countOf('drawOpRig')
                })"""
            )
            self.assertFalse(stats["bootExists"])
            self.assertEqual(stats["tickCount"], 0)
            self.assertGreaterEqual(stats["hudCount"], 3)
            self.assertGreaterEqual(stats["opCount"], 3)
            self.assertEqual(errors, [])
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
