"""Regression tests for per-loop start/stop guards on hudScopeLoop, drawOpRig, and boot tick."""

import functools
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

from tests.test_boot_video_teardown import _extract_function_body
from tests.test_responsive_boot_and_field import (
    DECK_DIR,
    INDEX_HTML,
    _QuietHandler,
    _install_api_stubs,
)

ACORN_BIN = shutil.which("acorn") or "/opt/npm-tools/node_modules/.bin/acorn"
if not os.path.exists(ACORN_BIN):
    ACORN_BIN = None


class TestCanvasLoopGuardsStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()

    def test_helpers_and_wiring_present(self):
        is_boot_body = _extract_function_body(self.html, "function isBootBlocking()")
        stop_hud_body = _extract_function_body(self.html, "function stopHudScopeLoop()")
        start_hud_body = _extract_function_body(self.html, "function startHudScopeLoop()")
        stop_op_body = _extract_function_body(self.html, "function stopOpRigLoop()")
        start_op_body = _extract_function_body(self.html, "function startOpRigLoop()")
        stop_boot_body = _extract_function_body(self.html, "function stopBootTick()")
        start_boot_body = _extract_function_body(self.html, "function startBootTick()")
        set_view_body = _extract_function_body(self.html, "function setView(v)")
        done_body = _extract_function_body(self.html, "function done()")

        self.assertIn('$("bootz")', is_boot_body)
        self.assertIn('display==="none"', is_boot_body)
        self.assertIn("morph", is_boot_body)

        self.assertIn("cancelAnimationFrame(HUD_RAF)", stop_hud_body)
        self.assertIn("HUD_RAF=0", stop_hud_body)
        self.assertIn('VIEW==="hud"', start_hud_body)
        self.assertIn("!document.hidden", start_hud_body)
        self.assertIn("!isBootBlocking()", start_hud_body)
        self.assertIn('$("hudScopeC")', start_hud_body)

        self.assertIn("cancelAnimationFrame(OP_RAF)", stop_op_body)
        self.assertIn("OP_RAF=0", stop_op_body)
        self.assertIn('VIEW!=="hud"', start_op_body)
        self.assertIn("document.hidden", start_op_body)
        self.assertIn("isBootBlocking()", start_op_body)
        self.assertIn('$("opCanvas")', start_op_body)

        self.assertIn("cancelAnimationFrame(BOOT_RAF)", stop_boot_body)
        self.assertIn("BOOT_RAF=0", stop_boot_body)
        self.assertIn("!document.hidden", start_boot_body)

        self.assertIn("stopHudScopeLoop()", set_view_body)
        self.assertIn("stopOpRigLoop()", set_view_body)
        self.assertIn("startHudScopeLoop()", set_view_body)
        self.assertIn("startHudScopeLoop()", done_body)
        self.assertIn("startOpRigLoop()", done_body)
        self.assertIn("teardownBootVid(false)", done_body)

        vis_match = re.search(
            r'document\.addEventListener\("visibilitychange",[^\n]+\);',
            self.html,
        )
        self.assertIsNotNone(vis_match)
        vis_js = vis_match.group(0)
        for token in (
            "stopHudScopeLoop()",
            "stopOpRigLoop()",
            "_bootPause()",
            "_bootResume()",
            "startHudScopeLoop()",
            "stopFieldLoop()",
            "startFieldLoop()",
            "bootVid",
        ):
            self.assertIn(token, vis_js, f"Missing {token} in visibilitychange")

    @unittest.skipIf(ACORN_BIN is None, "acorn is not installed")
    def test_index_html_inline_scripts_parse_strict_es5(self):
        scripts = re.findall(r"<script[^>]*>(.*?)</script>", self.html, re.S)
        self.assertGreater(len(scripts), 0)
        for idx, script in enumerate(scripts):
            if not script.strip():
                continue
            proc = subprocess.run(
                [ACORN_BIN, "--ecma5", "--silent"],
                input=script,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"Inline script #{idx} failed strict ES5 parse: {proc.stderr}",
            )


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestCanvasLoopGuardsBrowser(unittest.TestCase):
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

    def _open_raf_instrumented_page(self):
        ctx = self.browser.new_context(viewport={"width": 1280, "height": 800})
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
        page.add_init_script(
            """
            (function() {
                var origRAF = window.requestAnimationFrame.bind(window);
                var origCAF = window.cancelAnimationFrame.bind(window);
                var pending = {};
                var counts = {};
                var maxPending = {};
                var hiddenVal = false;

                Object.defineProperty(document, "hidden", {
                    configurable: true,
                    get: function() { return hiddenVal; }
                });
                Object.defineProperty(document, "visibilityState", {
                    configurable: true,
                    get: function() { return hiddenVal ? "hidden" : "visible"; }
                });
                window.__setDocHidden = function(v) {
                    hiddenVal = !!v;
                    document.dispatchEvent(new Event("visibilitychange"));
                };

                function pendingByName(name) {
                    var n = 0;
                    var keys = Object.keys(pending);
                    for (var i = 0; i < keys.length; i++) {
                        if (pending[keys[i]] === name) n++;
                    }
                    return n;
                }

                window.__rafReset = function() {
                    counts = {};
                    maxPending = {};
                };
                window.__rafStats = function() {
                    var p = {};
                    var keys = Object.keys(pending);
                    for (var i = 0; i < keys.length; i++) {
                        var nm = pending[keys[i]];
                        p[nm] = (p[nm] || 0) + 1;
                    }
                    return {
                        counts: Object.assign({}, counts),
                        pending: p,
                        maxPending: Object.assign({}, maxPending),
                        handles: {
                            HUD_RAF: typeof HUD_RAF !== "undefined" ? HUD_RAF : null,
                            OP_RAF: typeof OP_RAF !== "undefined" ? OP_RAF : null,
                            FRAF: typeof FRAF !== "undefined" ? FRAF : null,
                            BOOT_RAF: typeof BOOT_RAF !== "undefined" ? BOOT_RAF : null
                        }
                    };
                };

                window.requestAnimationFrame = function(cb) {
                    var name = (cb && cb.name) ? cb.name : "anonymous";
                    var id = origRAF(function(ts) {
                        delete pending[id];
                        counts[name] = (counts[name] || 0) + 1;
                        return cb(ts);
                    });
                    pending[id] = name;
                    var cur = pendingByName(name);
                    if (cur > (maxPending[name] || 0)) maxPending[name] = cur;
                    return id;
                };
                window.cancelAnimationFrame = function(id) {
                    delete pending[id];
                    return origCAF(id);
                };
                window.WebSocket = function(url) {
                    this.url = url;
                    this.readyState = 1;
                    this.close = function() { this.readyState = 3; };
                };
            })();
            """
        )
        page.goto(self.base_url, wait_until="domcontentloaded")
        page.wait_for_selector("#bootCanvas", state="attached", timeout=5000)
        return ctx, page, errors

    def test_cold_boot_occludes_hud_loops_and_starts_them_on_dismiss(self):
        ctx, page, errors = self._open_raf_instrumented_page()
        try:
            # Push live telemetry during cold boot; HUD loops must still stay stopped.
            page.evaluate(
                """() => {
                    window.IS_CACHED = false;
                    window.lastMsg = Date.now();
                    window.HUD_CONS = [
                        { skey: "w:1", id: "BOOT_AP", type: "WIFI BSS", mhz: 2437, sig: -48 }
                    ];
                    updateHudScope(window.HUD_CONS);
                    if (typeof window._opSchedule === "function") window._opSchedule();
                    window.__rafReset();
                }"""
            )
            page.wait_for_timeout(450)
            boot_stats = page.evaluate("() => window.__rafStats()")

            self.assertEqual(boot_stats["counts"].get("hudScopeLoop", 0), 0)
            self.assertEqual(boot_stats["counts"].get("drawOpRig", 0), 0)
            self.assertEqual(boot_stats["counts"].get("fieldLoop", 0), 0)
            self.assertEqual(boot_stats["handles"]["HUD_RAF"], 0)
            self.assertEqual(boot_stats["handles"]["OP_RAF"], 0)
            self.assertEqual(boot_stats["handles"]["FRAF"], 0)
            self.assertGreater(boot_stats["counts"].get("tick", 0), 8)
            self.assertNotEqual(boot_stats["handles"]["BOOT_RAF"], 0)
            self.assertLessEqual(boot_stats["maxPending"].get("tick", 0), 1)

            # Dismiss boot overlay; HUD loops must start immediately with <= 1 pending chain each.
            page.evaluate("() => window.__rafReset()")
            page.locator("#enterB").click()
            page.wait_for_function("() => !document.getElementById('bootz')", timeout=3000)
            page.wait_for_timeout(250)
            after_dismiss = page.evaluate("() => window.__rafStats()")

            self.assertGreater(after_dismiss["counts"].get("hudScopeLoop", 0), 0)
            self.assertGreater(after_dismiss["counts"].get("drawOpRig", 0), 0)
            self.assertLessEqual(after_dismiss["maxPending"].get("hudScopeLoop", 0), 1)
            self.assertLessEqual(after_dismiss["maxPending"].get("drawOpRig", 0), 1)
            self.assertEqual(after_dismiss["handles"]["BOOT_RAF"], 0)

            # Confirm boot tick no longer runs after #bootz removal.
            page.evaluate("() => window.__rafReset()")
            page.wait_for_timeout(250)
            steady = page.evaluate("() => window.__rafStats()")
            self.assertEqual(steady["counts"].get("tick", 0), 0)
            self.assertGreater(steady["counts"].get("hudScopeLoop", 0), 0)
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
        finally:
            ctx.close()

    def test_visibilitychange_pauses_and_resumes_boot_and_hud_loops(self):
        ctx, page, errors = self._open_raf_instrumented_page()
        try:
            # 1) Hide during cold boot: BOOT_RAF resets to 0, #bootVid pauses, 0 RAF callbacks fire.
            page.wait_for_timeout(200)
            page.evaluate("() => { window.__setDocHidden(true); window.__rafReset(); }")
            page.wait_for_timeout(350)
            hidden_boot = page.evaluate(
                """() => {
                    var bv = document.getElementById("bootVid");
                    return {
                        raf: window.__rafStats(),
                        vidPaused: bv ? bv.paused : true
                    };
                }"""
            )
            self.assertTrue(hidden_boot["vidPaused"])
            self.assertEqual(hidden_boot["raf"]["handles"]["BOOT_RAF"], 0)
            self.assertEqual(hidden_boot["raf"]["handles"]["HUD_RAF"], 0)
            self.assertEqual(hidden_boot["raf"]["handles"]["OP_RAF"], 0)
            self.assertEqual(hidden_boot["raf"]["handles"]["FRAF"], 0)
            for fn_name in ("tick", "hudScopeLoop", "drawOpRig", "fieldLoop"):
                self.assertEqual(hidden_boot["raf"]["counts"].get(fn_name, 0), 0)

            # 2) Restore visibility during cold boot: only tick resumes; HUD loops stay occluded.
            page.evaluate("() => { window.__rafReset(); window.__setDocHidden(false); }")
            page.wait_for_timeout(300)
            resumed_boot = page.evaluate("() => window.__rafStats()")
            self.assertGreater(resumed_boot["counts"].get("tick", 0), 5)
            self.assertLessEqual(resumed_boot["maxPending"].get("tick", 0), 1)
            self.assertEqual(resumed_boot["counts"].get("hudScopeLoop", 0), 0)
            self.assertEqual(resumed_boot["counts"].get("drawOpRig", 0), 0)
            self.assertEqual(resumed_boot["handles"]["HUD_RAF"], 0)
            self.assertEqual(resumed_boot["handles"]["OP_RAF"], 0)

            # 3) Dismiss boot, activate HUD, then hide page: all RAF handles reset to 0 and 0 callbacks fire.
            page.locator("#enterB").click()
            page.wait_for_function("() => !document.getElementById('bootz')", timeout=3000)
            page.evaluate(
                """() => {
                    window.IS_CACHED = false;
                    window.lastMsg = Date.now();
                    window.M = {
                        state: { wifi: "LIVE", lte: "LIVE" },
                        wifi: [{ bssid: "aa:bb:cc:dd:ee:01", ssid: "HUD_AP", mhz: 2437, rssi: -48 }],
                        watchdog: { alerts: [] }
                    };
                    render();
                }"""
            )
            page.wait_for_timeout(150)
            page.evaluate("() => { window.__setDocHidden(true); window.__rafReset(); }")
            page.wait_for_timeout(350)
            hidden_hud = page.evaluate("() => window.__rafStats()")
            self.assertEqual(hidden_hud["handles"]["HUD_RAF"], 0)
            self.assertEqual(hidden_hud["handles"]["OP_RAF"], 0)
            self.assertEqual(hidden_hud["handles"]["FRAF"], 0)
            self.assertEqual(hidden_hud["handles"]["BOOT_RAF"], 0)
            for fn_name in ("tick", "hudScopeLoop", "drawOpRig", "fieldLoop"):
                self.assertEqual(hidden_hud["counts"].get(fn_name, 0), 0)

            # 4) Restore visibility on HUD: hudScopeLoop & drawOpRig resume with <= 1 handle each.
            page.evaluate(
                """() => {
                    window.lastMsg = Date.now();
                    window.__rafReset();
                    window.__setDocHidden(false);
                }"""
            )
            page.wait_for_timeout(300)
            resumed_hud = page.evaluate("() => window.__rafStats()")
            self.assertGreater(resumed_hud["counts"].get("hudScopeLoop", 0), 5)
            self.assertGreater(resumed_hud["counts"].get("drawOpRig", 0), 5)
            self.assertLessEqual(resumed_hud["maxPending"].get("hudScopeLoop", 0), 1)
            self.assertLessEqual(resumed_hud["maxPending"].get("drawOpRig", 0), 1)
            self.assertEqual(resumed_hud["counts"].get("tick", 0), 0)
            self.assertEqual(resumed_hud["counts"].get("fieldLoop", 0), 0)
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
        finally:
            ctx.close()

    def test_switching_to_non_hud_tabs_stops_hud_and_op_rig_loops(self):
        ctx, page, errors = self._open_raf_instrumented_page()
        try:
            page.locator("#enterB").click()
            page.wait_for_function("() => !document.getElementById('bootz')", timeout=3000)
            page.evaluate(
                """() => {
                    window.IS_CACHED = false;
                    window.lastMsg = Date.now();
                    window.HUD_CONS = [
                        { skey: "w:1", id: "WIFI_AP", type: "WIFI BSS", mhz: 2437, sig: -48 }
                    ];
                    updateHudScope(window.HUD_CONS);
                }"""
            )
            page.wait_for_timeout(150)

            for tab in ("wifi", "lte", "fx", "pres", "graph"):
                with self.subTest(tab=tab):
                    page.evaluate(
                        """(tab) => {
                            setView(tab);
                            window.__rafReset();
                        }""",
                        tab,
                    )
                    page.wait_for_timeout(300)
                    st = page.evaluate("() => window.__rafStats()")
                    self.assertEqual(st["handles"]["HUD_RAF"], 0, f"{tab}: HUD_RAF not cleared")
                    self.assertEqual(st["handles"]["OP_RAF"], 0, f"{tab}: OP_RAF not cleared")
                    self.assertEqual(st["counts"].get("hudScopeLoop", 0), 0, f"{tab}: hudScopeLoop ran")
                    self.assertEqual(st["counts"].get("drawOpRig", 0), 0, f"{tab}: drawOpRig ran")

            # Returning to HUD restarts both loops cleanly with <= 1 pending chain each.
            page.evaluate(
                """() => {
                    window.lastMsg = Date.now();
                    window.__rafReset();
                    setView("hud");
                }"""
            )
            page.wait_for_timeout(300)
            back_hud = page.evaluate("() => window.__rafStats()")
            self.assertGreater(back_hud["counts"].get("hudScopeLoop", 0), 5)
            self.assertGreater(back_hud["counts"].get("drawOpRig", 0), 5)
            self.assertLessEqual(back_hud["maxPending"].get("hudScopeLoop", 0), 1)
            self.assertLessEqual(back_hud["maxPending"].get("drawOpRig", 0), 1)
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
