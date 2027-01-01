"""Regression tests for per-loop start/stop helpers matching fieldLoop."""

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


def _stage2_payload_with_contacts():
    now = time.time()
    return {
        "ts": now,
        "state": {
            "wifi": "LIVE",
            "lte": "LIVE",
            "ble": "STANDBY",
            "gnss": "STANDBY",
            "rtl_sdr": "STANDBY",
            "sdcard": "LIVE",
        },
        "wifi": [
            {
                "bssid": "aa:bb:cc:dd:ee:01",
                "ssid": "GHOST_TEST_AP",
                "chan": 6,
                "mhz": 2437,
                "rssi": -48,
                "cipher": "WPA2",
                "vendor": "TestCorp",
                "first": now - 120,
                "last": now - 1,
            },
            {
                "bssid": "aa:bb:cc:dd:ee:02",
                "ssid": "GHOST_5G_AP",
                "chan": 36,
                "mhz": 5180,
                "rssi": -61,
                "cipher": "WPA3",
                "vendor": "TestCorp",
                "first": now - 90,
                "last": now - 1,
            },
        ],
        "cells": [],
        "watchdog": {"armed": True, "rules": [], "alerts": []},
        "watch": {},
    }


class TestLoopStartStopHelpersStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()

    def test_helpers_exist_and_are_wired(self):
        self.assertIn("function stopHudScopeLoop(){", self.html)
        self.assertIn("function startHudScopeLoop(){", self.html)
        self.assertIn("function stopOpRigLoop(){", self.html)
        self.assertIn("function startOpRigLoop(){", self.html)
        self.assertIn("window.stopOpRigLoop=stopOpRigLoop;", self.html)
        self.assertIn("window.startOpRigLoop=startOpRigLoop;", self.html)
        self.assertIn("function pauseBootLoop(){", self.html)
        self.assertIn("function resumeBootLoop(){", self.html)
        self.assertIn("window.pauseBootLoop=pauseBootLoop;", self.html)
        self.assertIn("window.resumeBootLoop=resumeBootLoop;", self.html)

        set_view_body = _extract_function_body(self.html, "function setView(v)")
        self.assertIn("stopHudScopeLoop()", set_view_body)
        self.assertIn("window.stopOpRigLoop()", set_view_body)
        self.assertIn("startHudScopeLoop()", set_view_body)
        self.assertIn("window.startOpRigLoop()", set_view_body)
        self.assertIn("stopFieldLoop()", set_view_body)

        update_hud_body = _extract_function_body(self.html, "function updateHudScope(cons)")
        self.assertIn("startHudScopeLoop()", update_hud_body)

        vis_match = re.search(
            r'document\.addEventListener\("visibilitychange",[^\n]+\);',
            self.html,
        )
        self.assertIsNotNone(vis_match, "visibilitychange listener must remain single-line")
        vis_line = vis_match.group(0)
        for token in (
            "stopHudScopeLoop()",
            "window.stopOpRigLoop()",
            "window.pauseBootLoop()",
            "stopFieldLoop()",
            "startHudScopeLoop()",
            "window.startOpRigLoop()",
            "startFieldLoop()",
            "window.resumeBootLoop()",
        ):
            self.assertIn(token, vis_line, f"{token} missing from visibilitychange listener")

    def test_inline_scripts_parse_strict_es5_with_acorn(self):
        acorn_bin = shutil.which("acorn") or "/opt/npm-tools/node_modules/.bin/acorn"
        if not os.path.exists(acorn_bin):
            self.skipTest("acorn is not installed")
        scripts = re.findall(r"<script(?:\s[^>]*)?>(.*?)</script>", self.html, re.DOTALL)
        self.assertTrue(scripts, "Expected at least one inline script in deck/index.html")
        for idx, script in enumerate(scripts):
            if not script.strip():
                continue
            proc = subprocess.run(
                [acorn_bin, "--ecma5", "--silent"],
                input=script,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"Inline script {idx} failed acorn --ecma5: {proc.stderr}",
            )


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestLoopStartStopHelpersBrowser(unittest.TestCase):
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
                Object.defineProperty(document, "visibilityState", {
                    configurable: true,
                    get: function() { return hiddenVal ? "hidden" : "visible"; }
                });
                window.__setHidden = function(v) {
                    hiddenVal = !!v;
                    document.dispatchEvent(new Event("visibilitychange"));
                };

                var origRAF = window.requestAnimationFrame.bind(window);
                var origCAF = window.cancelAnimationFrame.bind(window);
                var activeById = {};
                var runCounts = {};
                var schedCounts = {};
                var cancelCounts = {};

                window.__rafTracker = {
                    resetCounts: function() {
                        runCounts = {};
                        schedCounts = {};
                        cancelCounts = {};
                    },
                    snapshot: function() {
                        var activeByName = {};
                        Object.keys(activeById).forEach(function(id) {
                            var nm = activeById[id];
                            activeByName[nm] = (activeByName[nm] || 0) + 1;
                        });
                        return {
                            activeByName: activeByName,
                            runCounts: Object.assign({}, runCounts),
                            schedCounts: Object.assign({}, schedCounts),
                            cancelCounts: Object.assign({}, cancelCounts)
                        };
                    }
                };

                window.requestAnimationFrame = function(cb) {
                    var name = (cb && cb.name) ? cb.name : "anonymous";
                    schedCounts[name] = (schedCounts[name] || 0) + 1;
                    var id = origRAF(function(ts) {
                        delete activeById[id];
                        runCounts[name] = (runCounts[name] || 0) + 1;
                        return cb(ts);
                    });
                    activeById[id] = name;
                    return id;
                };

                window.cancelAnimationFrame = function(id) {
                    if (activeById[id]) {
                        var name = activeById[id];
                        cancelCounts[name] = (cancelCounts[name] || 0) + 1;
                        delete activeById[id];
                    }
                    return origCAF(id);
                };
            })();
            """
        )
        _install_api_stubs(page)
        page.goto(self.base_url, wait_until="domcontentloaded")
        return ctx, page, errors

    def test_visibilitychange_gates_all_four_loops_and_blocks_boot_after_stop(self):
        ctx, page, errors = self._open_instrumented_page()
        try:
            # 1) Boot splash is active: BOOT_RAF should be running
            page.wait_for_timeout(150)
            boot_running = page.evaluate(
                "() => ({ bootRaf: window.BOOT_RAF, snap: window.__rafTracker.snapshot() })"
            )
            self.assertGreater(boot_running["bootRaf"], 0)
            self.assertGreater(boot_running["snap"]["runCounts"].get("tick", 0), 0)

            # Hide during boot: BOOT_RAF canceled, zero tick callbacks while hidden
            page.evaluate("() => { window.__setHidden(true); window.__rafTracker.resetCounts(); }")
            page.wait_for_timeout(150)
            boot_hidden = page.evaluate(
                "() => ({ bootRaf: window.BOOT_RAF, snap: window.__rafTracker.snapshot() })"
            )
            self.assertEqual(boot_hidden["bootRaf"], 0)
            self.assertEqual(boot_hidden["snap"]["runCounts"].get("tick", 0), 0)
            self.assertEqual(boot_hidden["snap"]["schedCounts"].get("tick", 0), 0)

            # Become visible again during boot: BOOT_RAF resumes cleanly
            page.evaluate("() => { window.__rafTracker.resetCounts(); window.__setHidden(false); }")
            page.wait_for_timeout(150)
            boot_resumed = page.evaluate(
                "() => ({ bootRaf: window.BOOT_RAF, snap: window.__rafTracker.snapshot() })"
            )
            self.assertGreater(boot_resumed["bootRaf"], 0)
            self.assertGreater(boot_resumed["snap"]["runCounts"].get("tick", 0), 0)

            # 2) Dismiss boot splash and wait for stopAnim() to remove #bootz
            page.click("#enterB", force=True)
            page.wait_for_function("() => !document.getElementById('bootz')", timeout=3000)

            # Feed live contacts so HUD and OpRig loops are actively spinning
            page.evaluate(
                """(payload) => {
                    window.M = payload;
                    window.IS_CACHED = false;
                    window.lastMsg = Date.now();
                    window.render();
                    window.setView("hud");
                }""",
                _stage2_payload_with_contacts(),
            )
            page.wait_for_timeout(150)

            hud_active = page.evaluate(
                "() => ({ hudRaf: window.HUD_RAF, bootRaf: window.BOOT_RAF, snap: window.__rafTracker.snapshot() })"
            )
            self.assertGreater(hud_active["hudRaf"], 0)
            self.assertEqual(hud_active["bootRaf"], 0)
            self.assertGreater(hud_active["snap"]["runCounts"].get("hudScopeLoop", 0), 0)
            self.assertGreater(hud_active["snap"]["runCounts"].get("drawOpRig", 0), 0)

            # 3) Hide while on HUD: cancels HUD_RAF and OP_RAF, zero callbacks while hidden
            page.evaluate("() => { window.__rafTracker.resetCounts(); window.__setHidden(true); }")
            cancel_snap = page.evaluate(
                "() => ({ hudRaf: window.HUD_RAF, bootRaf: window.BOOT_RAF, snap: window.__rafTracker.snapshot() })"
            )
            self.assertEqual(cancel_snap["hudRaf"], 0)
            self.assertEqual(cancel_snap["bootRaf"], 0)
            self.assertEqual(cancel_snap["snap"]["activeByName"].get("hudScopeLoop", 0), 0)
            self.assertEqual(cancel_snap["snap"]["activeByName"].get("drawOpRig", 0), 0)
            self.assertGreater(cancel_snap["snap"]["cancelCounts"].get("hudScopeLoop", 0), 0)
            self.assertGreater(cancel_snap["snap"]["cancelCounts"].get("drawOpRig", 0), 0)

            page.evaluate("() => window.__rafTracker.resetCounts()")
            page.wait_for_timeout(180)
            hidden_hud = page.evaluate(
                "() => ({ hudRaf: window.HUD_RAF, bootRaf: window.BOOT_RAF, snap: window.__rafTracker.snapshot() })"
            )
            self.assertEqual(hidden_hud["hudRaf"], 0)
            self.assertEqual(hidden_hud["bootRaf"], 0)
            self.assertEqual(hidden_hud["snap"]["runCounts"].get("hudScopeLoop", 0), 0)
            self.assertEqual(hidden_hud["snap"]["runCounts"].get("drawOpRig", 0), 0)
            self.assertEqual(hidden_hud["snap"]["runCounts"].get("tick", 0), 0)

            # updateHudScope while hidden must NOT start HUD_RAF
            page.evaluate("() => window.updateHudScope(window.HUD_CONS)")
            self.assertEqual(page.evaluate("() => window.HUD_RAF"), 0)

            # 4) Return to visible: HUD and OpRig resume, but bootCanvas tick stays stopped (no-op)
            page.evaluate("() => { window.__rafTracker.resetCounts(); window.__setHidden(false); }")
            page.wait_for_timeout(180)
            resumed_hud = page.evaluate(
                "() => ({ hudRaf: window.HUD_RAF, bootRaf: window.BOOT_RAF, snap: window.__rafTracker.snapshot() })"
            )
            self.assertGreater(resumed_hud["hudRaf"], 0)
            self.assertEqual(resumed_hud["bootRaf"], 0)
            self.assertGreater(resumed_hud["snap"]["runCounts"].get("hudScopeLoop", 0), 0)
            self.assertGreater(resumed_hud["snap"]["runCounts"].get("drawOpRig", 0), 0)
            self.assertEqual(resumed_hud["snap"]["runCounts"].get("tick", 0), 0)
            self.assertEqual(resumed_hud["snap"]["schedCounts"].get("tick", 0), 0)

            # 5) Switch to field tab and verify FRAF visibility gating still works
            page.evaluate("() => window.setView('field')")
            page.wait_for_function("() => !!window.FIMG", timeout=3000)
            page.wait_for_timeout(150)
            page.evaluate("() => { window.__rafTracker.resetCounts(); window.__setHidden(true); }")
            field_hidden = page.evaluate(
                "() => ({ fraf: window.FRAF, snap: window.__rafTracker.snapshot() })"
            )
            self.assertEqual(field_hidden["fraf"], 0)
            self.assertEqual(field_hidden["snap"]["activeByName"].get("fieldLoop", 0), 0)

            page.evaluate("() => window.__rafTracker.resetCounts()")
            page.wait_for_timeout(150)
            field_still_hidden = page.evaluate("() => window.__rafTracker.snapshot()")
            self.assertEqual(field_still_hidden["runCounts"].get("fieldLoop", 0), 0)

            page.evaluate("() => { window.__rafTracker.resetCounts(); window.__setHidden(false); }")
            page.wait_for_timeout(150)
            field_resumed = page.evaluate("() => window.__rafTracker.snapshot()")
            self.assertGreater(field_resumed["runCounts"].get("fieldLoop", 0), 0)

            self.assertEqual(errors, [], f"Unexpected runtime errors: {errors}")
        finally:
            ctx.close()

    def test_set_view_cancels_hud_and_op_rig_and_blocks_update_off_tab(self):
        ctx, page, errors = self._open_instrumented_page()
        try:
            page.click("#enterB", force=True)
            page.wait_for_function("() => !document.getElementById('bootz')", timeout=3000)
            page.evaluate(
                """(payload) => {
                    window.M = payload;
                    window.IS_CACHED = false;
                    window.lastMsg = Date.now();
                    window.render();
                    window.setView("hud");
                }""",
                _stage2_payload_with_contacts(),
            )
            page.wait_for_timeout(150)

            # Switch away from HUD to wifi
            page.evaluate("() => { window.__rafTracker.resetCounts(); window.setView('wifi'); }")
            after_leave = page.evaluate(
                "() => ({ view: window.VIEW, hudRaf: window.HUD_RAF, snap: window.__rafTracker.snapshot() })"
            )
            self.assertEqual(after_leave["view"], "wifi")
            self.assertEqual(after_leave["hudRaf"], 0)
            self.assertEqual(after_leave["snap"]["activeByName"].get("hudScopeLoop", 0), 0)
            self.assertEqual(after_leave["snap"]["activeByName"].get("drawOpRig", 0), 0)

            # Neither loop runs while off-HUD
            page.evaluate("() => window.__rafTracker.resetCounts()")
            page.wait_for_timeout(180)
            off_tab = page.evaluate("() => window.__rafTracker.snapshot()")
            self.assertEqual(off_tab["runCounts"].get("hudScopeLoop", 0), 0)
            self.assertEqual(off_tab["runCounts"].get("drawOpRig", 0), 0)

            # Calling updateHudScope while off-HUD must NOT start HUD_RAF
            page.evaluate("() => window.updateHudScope(window.HUD_CONS)")
            self.assertEqual(page.evaluate("() => window.HUD_RAF"), 0)

            # Returning to HUD restarts both loops cleanly with one handle each
            page.evaluate("() => { window.__rafTracker.resetCounts(); window.setView('hud'); }")
            after_return = page.evaluate(
                "() => ({ hudRaf: window.HUD_RAF, snap: window.__rafTracker.snapshot() })"
            )
            self.assertGreater(after_return["hudRaf"], 0)
            self.assertEqual(after_return["snap"]["activeByName"].get("hudScopeLoop", 0), 1)
            self.assertEqual(after_return["snap"]["activeByName"].get("drawOpRig", 0), 1)

            page.wait_for_timeout(150)
            running_again = page.evaluate("() => window.__rafTracker.snapshot()")
            self.assertGreater(running_again["runCounts"].get("hudScopeLoop", 0), 0)
            self.assertGreater(running_again["runCounts"].get("drawOpRig", 0), 0)

            self.assertEqual(errors, [], f"Unexpected runtime errors: {errors}")
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
