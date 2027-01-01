"""Static ES5 and Playwright browser tests for centralized RAF_SCHED lifecycle gating."""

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

from tests.test_boot_video_teardown import ANDROID_WV_UA, _extract_function_body
from tests.test_responsive_boot_and_field import (
    DECK_DIR,
    INDEX_HTML,
    _QuietHandler,
    _install_api_stubs,
)

NODE_BIN = shutil.which("node") or "/opt/nvm/versions/node/v22.23.5/bin/node"
if not os.path.exists(NODE_BIN):
    NODE_BIN = None

ACORN_BIN = shutil.which("acorn") or "/opt/npm-tools/node_modules/.bin/acorn"
if not os.path.exists(ACORN_BIN):
    ACORN_BIN = None


RAF_INSTRUMENT_INIT_SCRIPT = r"""
(function() {
    var origRAF = window.requestAnimationFrame.bind(window);
    var origCAF = window.cancelAnimationFrame.bind(window);
    var active = {};
    var counts = {};
    var maxQueued = {};
    var activeByName = {};

    window.__mockHidden = false;
    try {
        Object.defineProperty(document, "hidden", {
            configurable: true,
            get: function() { return !!window.__mockHidden; }
        });
    } catch (e) {}

    function cbName(cb) {
        if (!cb) return "anonymous";
        if (cb.name) return cb.name;
        return "anonymous";
    }

    function trackQueued(name, delta) {
        activeByName[name] = Math.max(0, (activeByName[name] || 0) + delta);
        if (activeByName[name] > (maxQueued[name] || 0)) {
            maxQueued[name] = activeByName[name];
        }
    }

    window.requestAnimationFrame = function(cb) {
        var name = cbName(cb);
        var id = origRAF(function(ts) {
            if (active[id]) {
                delete active[id];
                trackQueued(name, -1);
            }
            counts[name] = (counts[name] || 0) + 1;
            return cb(ts);
        });
        active[id] = name;
        trackQueued(name, 1);
        return id;
    };

    window.cancelAnimationFrame = function(id) {
        if (active[id]) {
            var name = active[id];
            delete active[id];
            trackQueued(name, -1);
        }
        return origCAF(id);
    };

    window.__rafStats = {
        reset: function() {
            counts = {};
            maxQueued = {};
            for (var k in activeByName) {
                if (Object.prototype.hasOwnProperty.call(activeByName, k)) {
                    maxQueued[k] = activeByName[k];
                }
            }
        },
        snapshot: function() {
            var c = {}, m = {}, a = {};
            var k;
            for (k in counts) if (Object.prototype.hasOwnProperty.call(counts, k)) c[k] = counts[k];
            for (k in maxQueued) if (Object.prototype.hasOwnProperty.call(maxQueued, k)) m[k] = maxQueued[k];
            for (k in activeByName) if (Object.prototype.hasOwnProperty.call(activeByName, k)) a[k] = activeByName[k];
            return { counts: c, maxQueued: m, activeByName: a };
        }
    };
})();
"""


class TestRafSchedulerStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()
        cls.sched_start = cls.html.index("function isBootOccluding()")
        cls.sched_end = cls.html.index("function esc(s)", cls.sched_start)
        cls.sched_src = cls.html[cls.sched_start : cls.sched_end]

    def test_scheduler_and_helpers_present_and_wired(self):
        self.assertIn("function isBootOccluding()", self.sched_src)
        self.assertIn("function syncBootVideo()", self.sched_src)
        self.assertIn("var RAF_SCHED=(function()", self.sched_src)
        for method in ("register:register", "sync:sync", "syncAll:syncAll", "stop:stop"):
            self.assertIn(method, self.sched_src)

        # All four canvas loops registered
        self.assertIn('RAF_SCHED.register("hudScope",', self.html)
        self.assertIn('RAF_SCHED.register("opRig",', self.html)
        self.assertIn('RAF_SCHED.register("boot",', self.html)
        self.assertIn('RAF_SCHED.register("field",', self.html)

        # Lifecycle hooks route through RAF_SCHED.syncAll()
        set_view_body = _extract_function_body(self.html, "function setView(v)")
        update_hud_body = _extract_function_body(self.html, "function updateHudScope(cons)")
        done_body = _extract_function_body(self.html, "function done()")
        stop_anim_body = _extract_function_body(self.html, "function stopAnim()")

        self.assertIn("RAF_SCHED.syncAll()", set_view_body)
        self.assertIn("RAF_SCHED.syncAll()", update_hud_body)
        self.assertIn("RAF_SCHED.syncAll()", done_body)
        self.assertIn('RAF_SCHED.unregister("boot")', stop_anim_body)

        vis_match = re.search(
            r'document\.addEventListener\("visibilitychange",[^\n]+\);',
            self.html,
        )
        self.assertIsNotNone(vis_match)
        self.assertIn("RAF_SCHED.syncAll()", vis_match.group(0))
        self.assertIn("syncBootVideo()", vis_match.group(0))

    def test_strict_es5_syntax(self):
        forbidden = [
            (r"\blet\s+", "let"),
            (r"\bconst\s+", "const"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
            (r"\bResizeObserver\b", "ResizeObserver"),
        ]
        for pat, label in forbidden:
            self.assertIsNone(
                re.search(pat, self.sched_src),
                f"ES5 violation ({label}) found in RAF_SCHED/boot helpers",
            )

        if ACORN_BIN is not None:
            proc = subprocess.run(
                [ACORN_BIN, "--ecma5", "--silent"],
                input=self.sched_src,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"acorn --ecma5 failed: {proc.stderr}")

        if NODE_BIN is not None:
            scripts = re.findall(r"<script(?:\s[^>]*)?>(.*?)</script>", self.html, re.DOTALL)
            main_script = max(scripts, key=len)
            proc = subprocess.run(
                [NODE_BIN, "--check"],
                input=main_script,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"node --check failed: {proc.stderr}")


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
        page.wait_for_selector("#bootz", state="attached", timeout=5000)
        return ctx, page, errors

    def _seed_live_hud(self, page):
        page.evaluate(
            """() => {
                window.poll = function() {};
                window.connect = function() {};
                window.SCENE = "patrol";
                window.TM.on = false;
                window.TM.play = false;
                window.IS_CACHED = false;
                window.lastMsg = Date.now();
                window.updateHudScope([
                    { skey: "w:aa:bb:cc:dd:ee:01", id: "CORP-AP-01", type: "WIFI BSS", mhz: 2437, sig: -48 },
                    { skey: "w:aa:bb:cc:dd:ee:02", id: "LAB-5G", type: "WIFI BSS", mhz: 5180, sig: -56 }
                ]);
            }"""
        )

    def test_cold_boot_occlusion_and_hidden_visibility_gating(self):
        ctx, page, errors = self._open_page()
        try:
            # Wait for boot video to start playing
            page.wait_for_function(
                "() => { var bv = document.getElementById('bootVid'); return !!bv && bv.readyState >= 2 && !bv.paused; }",
                timeout=5000,
            )
            # Even if live HUD data arrives during cold boot, HUD loops must stay at 0
            self._seed_live_hud(page)
            page.evaluate("window.__rafStats.reset();")
            page.wait_for_timeout(450)
            boot_snap = page.evaluate(
                """() => ({
                    stats: window.__rafStats.snapshot(),
                    occluding: window.isBootOccluding(),
                    vidPaused: document.getElementById("bootVid").paused,
                    hudRaf: window.HUD_RAF,
                    opRaf: window.RAF_SCHED.getHandle("opRig"),
                    bootRaf: window.BOOT_RAF
                })"""
            )
            self.assertTrue(boot_snap["occluding"])
            self.assertFalse(boot_snap["vidPaused"])
            self.assertGreaterEqual(boot_snap["stats"]["counts"].get("tick", 0), 8)
            self.assertEqual(boot_snap["stats"]["counts"].get("hudScopeLoop", 0), 0)
            self.assertEqual(boot_snap["stats"]["counts"].get("drawOpRig", 0), 0)
            self.assertEqual(boot_snap["stats"]["counts"].get("fieldLoop", 0), 0)
            self.assertEqual(boot_snap["hudRaf"], 0)
            self.assertEqual(boot_snap["opRaf"], 0)
            self.assertLessEqual(boot_snap["stats"]["maxQueued"].get("tick", 0), 1)

            # Hide document during cold boot: all loops must cancel and fire 0 callbacks, #bootVid must pause
            page.evaluate(
                """() => {
                    window.__mockHidden = true;
                    document.dispatchEvent(new Event("visibilitychange"));
                    window.__rafStats.reset();
                }"""
            )
            page.wait_for_timeout(400)
            hidden_boot = page.evaluate(
                """() => ({
                    stats: window.__rafStats.snapshot(),
                    vidPaused: document.getElementById("bootVid").paused,
                    bootRaf: window.BOOT_RAF,
                    hudRaf: window.HUD_RAF,
                    opRaf: window.RAF_SCHED.getHandle("opRig"),
                    fraf: window.FRAF
                })"""
            )
            self.assertTrue(hidden_boot["vidPaused"], "#bootVid must pause when document.hidden is true")
            self.assertEqual(hidden_boot["bootRaf"], 0)
            self.assertEqual(hidden_boot["hudRaf"], 0)
            self.assertEqual(hidden_boot["opRaf"], 0)
            self.assertEqual(hidden_boot["fraf"], 0)
            for loop_name in ("tick", "hudScopeLoop", "drawOpRig", "fieldLoop"):
                self.assertEqual(
                    hidden_boot["stats"]["counts"].get(loop_name, 0),
                    0,
                    f"Expected 0 {loop_name} callbacks while hidden during boot",
                )

            # Unhide during cold boot: only boot tick and #bootVid resume; HUD loops remain 0
            page.evaluate(
                """() => {
                    window.__mockHidden = false;
                    document.dispatchEvent(new Event("visibilitychange"));
                    window.__rafStats.reset();
                }"""
            )
            page.wait_for_timeout(400)
            resumed_boot = page.evaluate(
                """() => ({
                    stats: window.__rafStats.snapshot(),
                    vidPaused: document.getElementById("bootVid").paused
                })"""
            )
            self.assertFalse(resumed_boot["vidPaused"])
            self.assertGreaterEqual(resumed_boot["stats"]["counts"].get("tick", 0), 8)
            self.assertEqual(resumed_boot["stats"]["counts"].get("hudScopeLoop", 0), 0)
            self.assertEqual(resumed_boot["stats"]["counts"].get("drawOpRig", 0), 0)
            self.assertLessEqual(resumed_boot["stats"]["maxQueued"].get("tick", 0), 1)
            self.assertEqual(errors, [])
        finally:
            ctx.close()

    def test_dismiss_tabs_hidden_and_single_queued_handle(self):
        ctx, page, errors = self._open_page()
        try:
            page.wait_for_timeout(200)
            self._seed_live_hud(page)

            # Dismiss via #enterB click -> pauses #bootVid, starts HUD loops, stops boot tick after morph
            page.locator("#enterB").click()
            page.wait_for_selector("#bootz.morph", timeout=3000)
            vid_paused_on_morph = page.evaluate("document.getElementById('bootVid').paused")
            self.assertTrue(vid_paused_on_morph)
            page.wait_for_function("() => !document.getElementById('bootz')", timeout=3000)

            self._seed_live_hud(page)
            page.evaluate("window.__rafStats.reset();")
            page.wait_for_timeout(400)
            hud_snap = page.evaluate("window.__rafStats.snapshot()")
            self.assertEqual(hud_snap["counts"].get("tick", 0), 0)
            self.assertGreaterEqual(hud_snap["counts"].get("hudScopeLoop", 0), 8)
            self.assertGreaterEqual(hud_snap["counts"].get("drawOpRig", 0), 8)
            self.assertLessEqual(hud_snap["maxQueued"].get("hudScopeLoop", 0), 1)
            self.assertLessEqual(hud_snap["maxQueued"].get("drawOpRig", 0), 1)

            # Hide on HUD -> 0 callbacks across all loops
            page.evaluate(
                """() => {
                    window.__mockHidden = true;
                    document.dispatchEvent(new Event("visibilitychange"));
                    window.__rafStats.reset();
                }"""
            )
            page.wait_for_timeout(350)
            hidden_hud = page.evaluate(
                """() => ({
                    stats: window.__rafStats.snapshot(),
                    hudRaf: window.HUD_RAF,
                    opRaf: window.RAF_SCHED.getHandle("opRig"),
                    fraf: window.FRAF,
                    bootRaf: window.BOOT_RAF
                })"""
            )
            self.assertEqual(hidden_hud["hudRaf"], 0)
            self.assertEqual(hidden_hud["opRaf"], 0)
            self.assertEqual(hidden_hud["fraf"], 0)
            self.assertEqual(hidden_hud["bootRaf"], 0)
            for loop_name in ("tick", "hudScopeLoop", "drawOpRig", "fieldLoop"):
                self.assertEqual(hidden_hud["stats"]["counts"].get(loop_name, 0), 0)

            # Unhide on HUD -> resumes hudScopeLoop and drawOpRig with <= 1 queued handle each
            page.evaluate(
                """() => {
                    window.__mockHidden = false;
                    document.dispatchEvent(new Event("visibilitychange"));
                }"""
            )
            self._seed_live_hud(page)
            page.evaluate("window.__rafStats.reset();")
            page.wait_for_timeout(450)
            resumed_hud = page.evaluate("window.__rafStats.snapshot()")
            self.assertGreaterEqual(resumed_hud["counts"].get("hudScopeLoop", 0), 5)
            self.assertGreaterEqual(resumed_hud["counts"].get("drawOpRig", 0), 5)
            self.assertLessEqual(resumed_hud["maxQueued"].get("hudScopeLoop", 0), 1)
            self.assertLessEqual(resumed_hud["maxQueued"].get("drawOpRig", 0), 1)

            # Every non-HUD, non-field tab produces 0 hudScopeLoop, 0 drawOpRig, and 0 fieldLoop callbacks
            for tab in ("wifi", "lte", "fx", "act", "pres", "graph"):
                page.evaluate(
                    """(v) => {
                        window.setView(v);
                        window.__rafStats.reset();
                    }""",
                    tab,
                )
                page.wait_for_timeout(200)
                tab_snap = page.evaluate(
                    """() => ({
                        stats: window.__rafStats.snapshot(),
                        hudRaf: window.HUD_RAF,
                        opRaf: window.RAF_SCHED.getHandle("opRig"),
                        fraf: window.FRAF
                    })"""
                )
                self.assertEqual(tab_snap["hudRaf"], 0, f"HUD_RAF non-zero on tab {tab}")
                self.assertEqual(tab_snap["opRaf"], 0, f"opRig RAF non-zero on tab {tab}")
                self.assertEqual(tab_snap["fraf"], 0, f"FRAF non-zero on tab {tab}")
                for loop_name in ("hudScopeLoop", "drawOpRig", "fieldLoop"):
                    self.assertEqual(
                        tab_snap["stats"]["counts"].get(loop_name, 0),
                        0,
                        f"Expected 0 {loop_name} callbacks on tab {tab}",
                    )

            # Switch to field -> only fieldLoop runs; hide -> 0 callbacks; unhide -> resumes
            page.evaluate("window.setView('field');")
            page.wait_for_function("() => !!window.FIMG && window.FRAF > 0", timeout=4000)
            page.evaluate("window.__rafStats.reset();")
            page.wait_for_timeout(300)
            field_snap = page.evaluate("window.__rafStats.snapshot()")
            self.assertGreaterEqual(field_snap["counts"].get("fieldLoop", 0), 4)
            self.assertEqual(field_snap["counts"].get("hudScopeLoop", 0), 0)
            self.assertEqual(field_snap["counts"].get("drawOpRig", 0), 0)
            self.assertLessEqual(field_snap["maxQueued"].get("fieldLoop", 0), 1)

            page.evaluate(
                """() => {
                    window.__mockHidden = true;
                    document.dispatchEvent(new Event("visibilitychange"));
                    window.__rafStats.reset();
                }"""
            )
            page.wait_for_timeout(250)
            hidden_field = page.evaluate("window.__rafStats.snapshot()")
            self.assertEqual(hidden_field["counts"].get("fieldLoop", 0), 0)

            page.evaluate(
                """() => {
                    window.__mockHidden = false;
                    document.dispatchEvent(new Event("visibilitychange"));
                }"""
            )
            page.wait_for_timeout(100)

            # Stress: repeated tab switches, tmSet calls, and visibility flips never queue > 1 handle per loop
            page.evaluate(
                """() => {
                    window.__rafStats.reset();
                    var views = ["hud", "wifi", "field", "hud", "lte", "graph", "hud", "field", "hud"];
                    for (var i = 0; i < views.length; i++) {
                        window.setView(views[i]);
                        if (typeof window.tmSet === "function") window.tmSet(i % 2 === 0 ? 15 : 0);
                        window.__mockHidden = true;
                        document.dispatchEvent(new Event("visibilitychange"));
                        window.__mockHidden = false;
                        document.dispatchEvent(new Event("visibilitychange"));
                    }
                    if (typeof window.tmLive === "function") window.tmLive();
                }"""
            )
            page.wait_for_timeout(250)
            stress_snap = page.evaluate("window.__rafStats.snapshot()")
            for loop_name in ("tick", "hudScopeLoop", "drawOpRig", "fieldLoop"):
                self.assertLessEqual(
                    stress_snap["maxQueued"].get(loop_name, 0),
                    1,
                    f"{loop_name} queued more than 1 concurrent RAF handle: {stress_snap['maxQueued']}",
                )
            self.assertEqual(errors, [])
        finally:
            ctx.close()

    def test_enter_key_and_webview_dismiss_pause_video_and_start_hud(self):
        # 1. Enter key dismissal
        ctx, page, errors = self._open_page()
        try:
            page.wait_for_timeout(200)
            self._seed_live_hud(page)
            page.keyboard.press("Enter")
            page.wait_for_function("() => !document.getElementById('bootz')", timeout=3000)
            self._seed_live_hud(page)
            page.evaluate("window.__rafStats.reset();")
            page.wait_for_timeout(350)
            snap = page.evaluate("window.__rafStats.snapshot()")
            self.assertGreaterEqual(snap["counts"].get("hudScopeLoop", 0), 5)
            self.assertGreaterEqual(snap["counts"].get("drawOpRig", 0), 5)
            self.assertEqual(snap["counts"].get("tick", 0), 0)
            self.assertEqual(errors, [])
        finally:
            ctx.close()

        # 2. Android WebView auto-dismissal
        ctx2, page2, errors2 = self._open_page(user_agent=ANDROID_WV_UA)
        try:
            self._seed_live_hud(page2)
            page2.wait_for_function("() => !document.getElementById('bootz')", timeout=7000)
            self._seed_live_hud(page2)
            page2.evaluate("window.__rafStats.reset();")
            page2.wait_for_timeout(350)
            snap2 = page2.evaluate("window.__rafStats.snapshot()")
            self.assertGreaterEqual(snap2["counts"].get("hudScopeLoop", 0), 5)
            self.assertGreaterEqual(snap2["counts"].get("drawOpRig", 0), 5)
            self.assertEqual(snap2["counts"].get("tick", 0), 0)
            self.assertEqual(errors2, [])
        finally:
            ctx2.close()


if __name__ == "__main__":
    unittest.main()
