"""Regression tests for the centralized DeckLoops rAF visibility controller."""

import functools
import os
import re
import shutil
import subprocess
import threading
import time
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


def _mock_field_payload():
    now = int(time.time())
    mins = 1440
    return {
        "t0": now - mins * 60,
        "t1": now,
        "mins": mins,
        "keys": [
            {
                "k": "w:aa:bb:cc:dd:ee:01",
                "kind": "wifi",
                "mhz": 2437.0,
                "label": "TEST-AP",
                "row": " " * 1200 + "S" * 240,
            }
        ],
        "evts": [{"t": now - 120, "mhz": 2437.0, "rule": "DEAUTH", "detail": "test"}],
        "watch": ["w:aa:bb:cc:dd:ee:01"],
    }


class TestRafVisibilityControllerStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()

    def test_deck_loops_controller_and_registrations_present(self):
        self.assertIn("var DeckLoops=(function(){", self.html)
        for name in ("hudScope", "field", "bootCanvas", "opRig"):
            self.assertIn(
                f'DeckLoops.register("{name}"',
                self.html,
                f"Expected DeckLoops.register for {name}",
            )

        set_view_body = _extract_function_body(self.html, "function setView(v)")
        self.assertIn("DeckLoops.sync()", set_view_body)

        stop_anim_body = _extract_function_body(self.html, "function stopAnim()")
        self.assertIn('DeckLoops.unregister("bootCanvas")', stop_anim_body)

        vis_m = re.search(
            r'document\.addEventListener\("visibilitychange",[^\n]+\);',
            self.html,
        )
        self.assertIsNotNone(vis_m, "Could not locate visibilitychange listener")
        self.assertIn("DeckLoops.sync()", vis_m.group(0))

    def test_deck_loops_strict_es5_with_acorn(self):
        start = self.html.index("var DeckLoops=(function(){")
        end = self.html.index("function setView(v){", start)
        ctrl_src = self.html[start:end]
        for pat, label in (
            (r"\bconst\b", "const"),
            (r"\blet\b", "let"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
            (r"\bclass\b", "class"),
        ):
            self.assertIsNone(
                re.search(pat, ctrl_src),
                f"ES5 violation ({label}) in DeckLoops",
            )

        acorn_bin = shutil.which("acorn") or "/opt/npm-tools/node_modules/.bin/acorn"
        if not os.path.exists(acorn_bin):
            self.skipTest("acorn is not installed")
        scripts = re.findall(r"<script(?:\s[^>]*)?>(.*?)</script>", self.html, re.DOTALL)
        main_script = max(scripts, key=len)
        proc = subprocess.run(
            [acorn_bin, "--ecma5", "--silent"],
            input=main_script,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"acorn --ecma5 failed: {proc.stderr}")


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestRafVisibilityControllerBrowser(unittest.TestCase):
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

    def _open_instrumented_page(self, with_boot=True):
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
        page.add_init_script(
            """
            (function() {
                var hiddenVal = false;
                Object.defineProperty(document, "hidden", {
                    configurable: true,
                    get: function() { return hiddenVal; }
                });
                window.__setDocHidden = function(v) {
                    hiddenVal = !!v;
                    document.dispatchEvent(new Event("visibilitychange"));
                };

                var origRAF = window.requestAnimationFrame.bind(window);
                var origCAF = window.cancelAnimationFrame.bind(window);
                var pending = {};
                var counts = {};
                var cancels = {};
                var maxPending = {};

                function countPendingByName(name) {
                    var n = 0;
                    for (var k in pending) {
                        if (Object.prototype.hasOwnProperty.call(pending, k) && pending[k] === name) {
                            n++;
                        }
                    }
                    return n;
                }

                window.requestAnimationFrame = function(cb) {
                    var name = (cb && cb.name) ? cb.name : "anon";
                    var id = origRAF(function(ts) {
                        delete pending[id];
                        counts[name] = (counts[name] || 0) + 1;
                        return cb(ts);
                    });
                    pending[id] = name;
                    var cur = countPendingByName(name);
                    if (!maxPending[name] || cur > maxPending[name]) {
                        maxPending[name] = cur;
                    }
                    return id;
                };

                window.cancelAnimationFrame = function(id) {
                    if (pending[id]) {
                        var name = pending[id];
                        cancels[name] = (cancels[name] || 0) + 1;
                        delete pending[id];
                    }
                    return origCAF(id);
                };

                window.__rafResetCounts = function() {
                    counts = {};
                };
                window.__rafStats = function() {
                    var pendByName = {};
                    for (var k in pending) {
                        if (Object.prototype.hasOwnProperty.call(pending, k)) {
                            var nm = pending[k];
                            pendByName[nm] = (pendByName[nm] || 0) + 1;
                        }
                    }
                    return {
                        counts: Object.assign({}, counts),
                        cancels: Object.assign({}, cancels),
                        pending: pendByName,
                        maxPending: Object.assign({}, maxPending)
                    };
                };
            })();
            """
        )
        _install_api_stubs(page)
        field_payload = _mock_field_payload()
        page.route(
            "**/api/field",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=__import__("json").dumps(field_payload),
            ),
        )
        url = self.base_url if with_boot else f"{self.base_url}?boot=0"
        page.goto(url, wait_until="domcontentloaded")
        page.wait_for_timeout(300)
        return ctx, page, errors

    def _seed_live_hud_contacts(self, page):
        page.evaluate(
            """() => {
                window.IS_CACHED = false;
                window.TM.on = false;
                window.TM.play = false;
                window.lastMsg = Date.now();
                if (typeof window.applyScene === "function") window.applyScene("patrol");
                window.updateHudScope([
                    { skey: "w:aa:bb:cc:dd:ee:01", id: "LIVE-AP", type: "WIFI BSS", mhz: 2437, sig: -48 }
                ]);
            }"""
        )

    def test_hidden_cancels_all_loops_on_boot_hud_and_field(self):
        ctx, page, errors = self._open_instrumented_page(with_boot=True)
        try:
            # 1. Boot splash active: bootCanvas tick runs while visible, cancels & stops when hidden
            boot_before = page.evaluate(
                """() => ({
                    hasBoot: window.DeckLoops.has("bootCanvas"),
                    bootHandle: window.DeckLoops.getHandle("bootCanvas"),
                    stats: window.__rafStats()
                })"""
            )
            self.assertTrue(boot_before["hasBoot"])
            self.assertGreater(boot_before["stats"]["counts"].get("tick", 0), 0)

            page.evaluate(
                """() => {
                    window.__setDocHidden(true);
                    window.__rafResetCounts();
                }"""
            )
            hidden_boot_handles = page.evaluate(
                """() => ({
                    boot: window.DeckLoops.getHandle("bootCanvas"),
                    hud: window.DeckLoops.getHandle("hudScope"),
                    op: window.DeckLoops.getHandle("opRig"),
                    field: window.DeckLoops.getHandle("field"),
                    bootRaf: window.BOOT_RAF,
                    hudRaf: window.HUD_RAF,
                    fraf: window.FRAF
                })"""
            )
            for key, val in hidden_boot_handles.items():
                self.assertEqual(val, 0, f"Expected {key} === 0 while hidden on #bootz")

            page.wait_for_timeout(160)
            hidden_boot_stats = page.evaluate("() => window.__rafStats()")
            for cb_name in ("tick", "hudScopeLoop", "drawOpRig", "fieldLoop"):
                self.assertEqual(
                    hidden_boot_stats["counts"].get(cb_name, 0),
                    0,
                    f"{cb_name} ran while document.hidden on #bootz",
                )

            # Unhide on #bootz -> tick resumes
            page.evaluate("() => { window.__rafResetCounts(); window.__setDocHidden(false); }")
            page.wait_for_timeout(120)
            resumed_boot = page.evaluate("() => window.__rafStats()")
            self.assertGreater(resumed_boot["counts"].get("tick", 0), 0)

            # 2. Dismiss #bootz -> stopAnim unregisters bootCanvas permanently
            page.locator("#enterB").click()
            page.wait_for_function("() => !document.getElementById('bootz')", timeout=3000)
            after_boot = page.evaluate(
                """() => ({
                    hasBoot: window.DeckLoops.has("bootCanvas"),
                    bootRaf: window.BOOT_RAF
                })"""
            )
            self.assertFalse(after_boot["hasBoot"])
            self.assertEqual(after_boot["bootRaf"], 0)

            # 3. HUD active: both hudScopeLoop and drawOpRig run, cancel on hide, resume on visible
            self._seed_live_hud_contacts(page)
            page.wait_for_timeout(120)
            hud_active = page.evaluate("() => window.__rafStats()")
            self.assertGreater(hud_active["counts"].get("hudScopeLoop", 0), 0)
            self.assertGreater(hud_active["counts"].get("drawOpRig", 0), 0)

            page.evaluate("() => { window.__setDocHidden(true); window.__rafResetCounts(); }")
            hud_hidden_handles = page.evaluate(
                """() => ({
                    hud: window.DeckLoops.getHandle("hudScope"),
                    op: window.DeckLoops.getHandle("opRig"),
                    hudRaf: window.HUD_RAF
                })"""
            )
            self.assertEqual(hud_hidden_handles, {"hud": 0, "op": 0, "hudRaf": 0})
            page.wait_for_timeout(160)
            hud_hidden_stats = page.evaluate("() => window.__rafStats()")
            for cb_name in ("tick", "hudScopeLoop", "drawOpRig", "fieldLoop"):
                self.assertEqual(
                    hud_hidden_stats["counts"].get(cb_name, 0),
                    0,
                    f"{cb_name} ran while document.hidden on HUD",
                )

            # Unhide on HUD -> hudScopeLoop & drawOpRig resume, bootCanvas tick NEVER restarts
            page.evaluate("() => { window.__rafResetCounts(); window.__setDocHidden(false); }")
            page.wait_for_timeout(150)
            hud_resumed = page.evaluate("() => window.__rafStats()")
            self.assertGreater(hud_resumed["counts"].get("hudScopeLoop", 0), 0)
            self.assertGreater(hud_resumed["counts"].get("drawOpRig", 0), 0)
            self.assertEqual(
                hud_resumed["counts"].get("tick", 0),
                0,
                "bootCanvas tick restarted after stopAnim() on visibilitychange",
            )

            # 4. Field tab: fieldLoop runs, cancels on hide, resumes on visible
            page.evaluate('() => window.setView("field")')
            page.wait_for_function("() => !!window.FIMG", timeout=3000)
            page.wait_for_timeout(150)
            field_active = page.evaluate("() => window.__rafStats()")
            self.assertGreater(field_active["counts"].get("fieldLoop", 0), 0)

            page.evaluate("() => { window.__setDocHidden(true); window.__rafResetCounts(); }")
            self.assertEqual(page.evaluate('() => window.DeckLoops.getHandle("field")'), 0)
            self.assertEqual(page.evaluate("() => window.FRAF"), 0)
            page.wait_for_timeout(160)
            field_hidden = page.evaluate("() => window.__rafStats()")
            for cb_name in ("tick", "hudScopeLoop", "drawOpRig", "fieldLoop"):
                self.assertEqual(
                    field_hidden["counts"].get(cb_name, 0),
                    0,
                    f"{cb_name} ran while document.hidden on field",
                )

            page.evaluate("() => { window.__rafResetCounts(); window.__setDocHidden(false); }")
            page.wait_for_timeout(150)
            field_resumed = page.evaluate("() => window.__rafStats()")
            self.assertGreater(field_resumed["counts"].get("fieldLoop", 0), 0)
            self.assertEqual(field_resumed["counts"].get("hudScopeLoop", 0), 0)
            self.assertEqual(field_resumed["counts"].get("drawOpRig", 0), 0)
            self.assertEqual(field_resumed["counts"].get("tick", 0), 0)
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            ctx.close()

    def test_set_view_off_hud_and_hidden_guards(self):
        ctx, page, errors = self._open_instrumented_page(with_boot=False)
        try:
            self._seed_live_hud_contacts(page)
            page.wait_for_timeout(120)

            # Leaving HUD cancels both hudScopeLoop and drawOpRig across all non-HUD tabs
            for tab in ("wifi", "lte", "fx", "field", "pres", "graph", "alr", "act"):
                handles = page.evaluate(
                    """(t) => {
                        window.setView(t);
                        return {
                            hud: window.DeckLoops.getHandle("hudScope"),
                            op: window.DeckLoops.getHandle("opRig"),
                            hudRaf: window.HUD_RAF
                        };
                    }""",
                    tab,
                )
                self.assertEqual(
                    handles,
                    {"hud": 0, "op": 0, "hudRaf": 0},
                    f"HUD loops still active on tab {tab}",
                )

            # On non-HUD tab, updateHudScope must not schedule hudScopeLoop or drawOpRig
            page.evaluate(
                """() => {
                    window.setView("wifi");
                    window.__rafResetCounts();
                    window.updateHudScope([
                        { skey: "w:aa:bb:cc:dd:ee:01", id: "LIVE-AP", type: "WIFI BSS", mhz: 2437, sig: -48 }
                    ]);
                }"""
            )
            page.wait_for_timeout(150)
            off_hud_stats = page.evaluate("() => window.__rafStats()")
            self.assertEqual(off_hud_stats["counts"].get("hudScopeLoop", 0), 0)
            self.assertEqual(off_hud_stats["counts"].get("drawOpRig", 0), 0)

            # setView("hud") while document.hidden === true must not start HUD loops until visible
            hidden_hud = page.evaluate(
                """() => {
                    window.__setDocHidden(true);
                    window.__rafResetCounts();
                    window.setView("hud");
                    window.updateHudScope([
                        { skey: "w:aa:bb:cc:dd:ee:01", id: "LIVE-AP", type: "WIFI BSS", mhz: 2437, sig: -48 }
                    ]);
                    return {
                        hud: window.DeckLoops.getHandle("hudScope"),
                        op: window.DeckLoops.getHandle("opRig")
                    };
                }"""
            )
            self.assertEqual(hidden_hud, {"hud": 0, "op": 0})
            page.wait_for_timeout(150)
            still_hidden = page.evaluate("() => window.__rafStats()")
            self.assertEqual(still_hidden["counts"].get("hudScopeLoop", 0), 0)
            self.assertEqual(still_hidden["counts"].get("drawOpRig", 0), 0)

            # Returning to visible starts both HUD loops
            page.evaluate("() => { window.__rafResetCounts(); window.__setDocHidden(false); }")
            page.wait_for_timeout(150)
            resumed = page.evaluate("() => window.__rafStats()")
            self.assertGreater(resumed["counts"].get("hudScopeLoop", 0), 0)
            self.assertGreater(resumed["counts"].get("drawOpRig", 0), 0)
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            ctx.close()

    def test_rapid_toggles_deduplicate_handles_and_field_respects_fimg(self):
        ctx, page, errors = self._open_instrumented_page(with_boot=False)
        try:
            self._seed_live_hud_contacts(page)

            # Field loop must not start when FIMG is not loaded
            no_fimg = page.evaluate(
                """() => {
                    window.FIMG = null;
                    window.VIEW = "field";
                    window.DeckLoops.sync();
                    return {
                        fieldHandle: window.DeckLoops.getHandle("field"),
                        fraf: window.FRAF
                    };
                }"""
            )
            self.assertEqual(no_fimg, {"fieldHandle": 0, "fraf": 0})

            # Rapid tab switches, repeated visibilitychange toggles, and repeated sync/updateHudScope
            res = page.evaluate(
                """() => {
                    var tabs = ["hud", "wifi", "hud", "lte", "hud", "act", "hud"];
                    for (var i = 0; i < tabs.length; i++) {
                        window.setView(tabs[i]);
                        window.DeckLoops.sync();
                        window.updateHudScope([
                            { skey: "w:aa:bb:cc:dd:ee:01", id: "LIVE-AP", type: "WIFI BSS", mhz: 2437, sig: -48 }
                        ]);
                    }
                    for (var j = 0; j < 5; j++) {
                        window.__setDocHidden(true);
                        window.__setDocHidden(false);
                        window.DeckLoops.sync();
                    }
                    return window.__rafStats();
                }"""
            )
            for cb_name in ("hudScopeLoop", "drawOpRig", "fieldLoop", "tick"):
                self.assertLessEqual(
                    res["maxPending"].get(cb_name, 0),
                    1,
                    f"Duplicate pending rAF handles detected for {cb_name}: {res}",
                )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
