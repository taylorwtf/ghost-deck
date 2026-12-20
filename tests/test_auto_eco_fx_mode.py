"""Static and Playwright regression tests for automatic frontend eco FX mode with hysteresis."""

import functools
import json
import os
import re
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


def _extract_function_body(src, func_sig):
    start = src.index(func_sig)
    brace_start = src.index("{", start)
    depth = 0
    for idx in range(brace_start, len(src)):
        ch = src[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return src[brace_start : idx + 1]
    raise AssertionError(f"Unbalanced braces for {func_sig}")


class TestAutoEcoFxModeStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()

    def test_eco_helpers_and_loops_are_strict_es5(self):
        sigs = (
            "function syncBodyClasses()",
            "function parseBatteryPct(val)",
            "function setEcoMode(on)",
            "function updateEcoFromBattery(pct)",
            "function fetchEST()",
            "function refreshStaleEndpoints(v)",
            "function hudScopeLoop()",
            "function fieldLoop()",
            "function drawOpRig()",
            "function setEstate(el,text,state)",
            "function applyScene(sc)",
        )
        for sig in sigs:
            body = _extract_function_body(self.html, sig)
            self.assertNotRegex(body, r"\b(?:let|const)\s+", f"ES6 declaration in {sig}")
            self.assertNotIn("=>", body, f"Arrow function in {sig}")
            self.assertNotIn("`", body, f"Template literal in {sig}")

    def test_eco_css_is_chrome_56_safe(self):
        m = re.search(r"<style>(.*?)</style>", self.html, re.DOTALL)
        self.assertIsNotNone(m)
        css = m.group(1)
        self.assertIn("body.eco #light.alert", css)
        self.assertIn("body.eco #bootOpImg", css)
        self.assertIn("body.eco #bootz .bootbar i.scan", css)
        eco_lines = [ln for ln in css.splitlines() if "body.eco" in ln]
        self.assertGreaterEqual(len(eco_lines), 3)
        for ln in eco_lines:
            self.assertNotRegex(ln, r"\b(?:gap|grid|aspect-ratio|linear-gradient|radial-gradient)\b")

    def test_index_html_inline_scripts_parse_cleanly_in_node(self):
        scripts = re.findall(r"<script(?:\s[^>]*)?>(.*?)</script>", self.html, re.DOTALL)
        self.assertTrue(scripts, "Expected at least one inline script in deck/index.html")
        combined = "\n;\n".join(scripts)
        proc = subprocess.run(
            ["node", "-e", "const vm=require('vm'); const fs=require('fs'); new vm.Script(fs.readFileSync(0,'utf8'));"],
            input=combined,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"JS syntax error: {proc.stderr}")


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestAutoEcoFxModeBrowser(unittest.TestCase):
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

    def _new_page(self, estate_state, viewport=None):
        vp = viewport or {"width": 1280, "height": 800}
        context = self.browser.new_context(viewport=vp)
        page = context.new_page()

        # Disable live WebSocket so tests are deterministic
        page.add_init_script(
            """
            window.WebSocket = function() {
                var ws = {};
                setTimeout(function() { if (ws.onclose) ws.onclose(); }, 10);
                return ws;
            };
            """
        )

        # Install base API stubs first, then override /api/estate dynamically
        _install_api_stubs(page)

        estate_calls = []

        def _handle_estate(route):
            estate_calls.append(time.time())
            payload = {
                "ts": time.time(),
                "battery_pct": estate_state["battery_pct"],
                "usb_online": estate_state["usb_online"],
                "daemons_up": 8,
                "daemons_total": 8,
                "rfdb_bytes": 4 * 1024 * 1024,
                "alerts_n": 1,
                "uptime_s": 7200,
                "mac": {"brain": "ok", "ts": time.time() - 60},
            }
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(payload),
            )

        page.route("**/api/estate*", _handle_estate)
        return context, page, estate_calls

    def _dismiss_boot(self, page):
        page.evaluate(
            """
            () => {
                var eb = document.getElementById('enterB');
                if (eb) eb.click();
                var b = document.getElementById('bootz');
                if (b) b.style.display = 'none';
            }
            """
        )

    def test_eco_activation_hysteresis_invalid_values_and_css_disable(self):
        estate = {"battery_pct": 18, "usb_online": "1"}
        ctx, page, estate_calls = self._new_page(estate)
        try:
            page.goto(self.base_url, wait_until="domcontentloaded")
            page.wait_for_function("() => document.body.classList.contains('eco')", timeout=5000)

            # Check #ebBatt badge shows both 18% and ECO even with usb_online="1"
            batt = page.evaluate(
                """
                () => {
                    var el = document.getElementById('ebBatt');
                    return {
                        text: el ? el.textContent : '',
                        cls: el ? el.className : '',
                        aria: el ? el.getAttribute('aria-label') : ''
                    };
                }
                """
            )
            self.assertIn("18%", batt["text"])
            self.assertIn("ECO", batt["text"])
            self.assertIn("eco", batt["cls"])
            self.assertIn("ECO", batt["aria"])

            # Check CSS infinite animations are disabled under body.eco
            anim = page.evaluate(
                """
                () => {
                    var light = document.getElementById('light');
                    if (light) light.classList.add('alert');
                    var img = document.getElementById('bootOpImg');
                    var bar = document.querySelector('#bootz .bootbar i');
                    if (bar) bar.classList.add('scan');
                    var csL = light ? getComputedStyle(light) : null;
                    var csI = img ? getComputedStyle(img) : null;
                    var csB = bar ? getComputedStyle(bar) : null;
                    return {
                        lightAnim: csL ? csL.animationName : null,
                        lightBg: csL ? csL.backgroundColor : null,
                        lightOpacity: csL ? csL.opacity : null,
                        imgAnim: csI ? csI.animationName : null,
                        barAnim: csB ? csB.animationName : null
                    };
                }
                """
            )
            self.assertEqual(anim["lightAnim"], "none")
            self.assertEqual(anim["lightBg"], "rgb(226, 27, 121)")
            self.assertEqual(anim["lightOpacity"], "1")
            self.assertEqual(anim["imgAnim"], "none")
            self.assertEqual(anim["barAnim"], "none")

            # Hysteresis: 18 -> 22 must keep eco active
            estate["battery_pct"] = 22
            page.evaluate("() => fetchEST()")
            page.wait_for_function(
                "() => document.getElementById('ebBatt').textContent.indexOf('22%') !== -1",
                timeout=5000,
            )
            self.assertTrue(page.evaluate("() => document.body.classList.contains('eco')"))
            self.assertIn("ECO", page.evaluate("() => document.getElementById('ebBatt').textContent"))

            # Invalid negative telemetry (-1) must not exit eco mode
            estate["battery_pct"] = -1
            page.evaluate("() => fetchEST()")
            page.wait_for_function(
                "() => document.getElementById('ebBatt').textContent.indexOf('--') !== -1",
                timeout=5000,
            )
            self.assertTrue(page.evaluate("() => document.body.classList.contains('eco')"))

            # Recovery: 25 exits eco mode and restores normal badge
            estate["battery_pct"] = 25
            page.evaluate("() => fetchEST()")
            page.wait_for_function("() => !document.body.classList.contains('eco')", timeout=5000)
            batt25 = page.evaluate("() => document.getElementById('ebBatt').textContent")
            self.assertIn("25%", batt25)
            self.assertNotIn("ECO", batt25)

            # Invalid telemetry (-1) from normal must NOT enter eco mode
            estate["battery_pct"] = -1
            page.evaluate("() => fetchEST()")
            page.wait_for_function(
                "() => document.getElementById('ebBatt').textContent.indexOf('--') !== -1",
                timeout=5000,
            )
            self.assertFalse(page.evaluate("() => document.body.classList.contains('eco')"))

            # 22 from normal must NOT enter eco mode
            estate["battery_pct"] = 22
            page.evaluate("() => fetchEST()")
            page.wait_for_function(
                "() => document.getElementById('ebBatt').textContent.indexOf('22%') !== -1",
                timeout=5000,
            )
            self.assertFalse(page.evaluate("() => document.body.classList.contains('eco')"))

            # 20 from normal enters eco mode
            estate["battery_pct"] = 20
            page.evaluate("() => fetchEST()")
            page.wait_for_function("() => document.body.classList.contains('eco')", timeout=5000)
        finally:
            ctx.close()

    def test_night_and_scene_presets_preserve_eco_class(self):
        estate = {"battery_pct": 18, "usb_online": "1"}
        ctx, page, _ = self._new_page(estate)
        try:
            page.goto(self.base_url, wait_until="domcontentloaded")
            page.wait_for_function("() => document.body.classList.contains('eco')", timeout=5000)
            self._dismiss_boot(page)

            # Toggle night on -> night + eco
            page.click("#nightBtn")
            classes = page.evaluate("() => Array.prototype.slice.call(document.body.classList)")
            self.assertIn("eco", classes)
            self.assertIn("night", classes)

            # Switch to sleep scene -> sleep + night + eco
            page.evaluate("() => applyScene('sleep')")
            classes = page.evaluate("() => Array.prototype.slice.call(document.body.classList)")
            self.assertIn("eco", classes)
            self.assertIn("night", classes)
            self.assertIn("sleep", classes)

            # Toggle night off -> sleep + eco
            page.click("#nightBtn")
            classes = page.evaluate("() => Array.prototype.slice.call(document.body.classList)")
            self.assertIn("eco", classes)
            self.assertIn("sleep", classes)
            self.assertNotIn("night", classes)

            # Switch to patrol scene -> eco only
            page.evaluate("() => applyScene('patrol')")
            classes = page.evaluate("() => Array.prototype.slice.call(document.body.classList)")
            self.assertIn("eco", classes)
            self.assertNotIn("sleep", classes)
            self.assertNotIn("night", classes)
        finally:
            ctx.close()

    def test_raf_throttling_on_hud_and_field_and_field_estate_polling(self):
        estate = {"battery_pct": 18, "usb_online": "1"}
        ctx, page, estate_calls = self._new_page(estate)
        try:
            page.add_init_script(
                """
                window.__ecoProbe = {
                    active: false,
                    t0: 0,
                    total: 0,
                    byName: {}
                };
                var _origRAF = window.requestAnimationFrame.bind(window);
                window.requestAnimationFrame = function(cb) {
                    var nm = (cb && cb.name) ? cb.name : 'anon';
                    return _origRAF(function(ts) {
                        if (window.__ecoProbe.active) {
                            window.__ecoProbe.total++;
                            window.__ecoProbe.byName[nm] = (window.__ecoProbe.byName[nm] || 0) + 1;
                        }
                        return cb(ts);
                    });
                };
                """
            )
            page.goto(self.base_url, wait_until="domcontentloaded")
            page.wait_for_function("() => document.body.classList.contains('eco')", timeout=5000)
            self._dismiss_boot(page)
            page.evaluate("() => { if (typeof poll === 'function' && !window.pollOn) poll(); }")
            page.wait_for_function("() => (window.HUD_PEAKS || []).length > 0", timeout=5000)
            page.wait_for_timeout(350)

            # Measure HUD rAF rates in eco mode for 1.5s
            page.evaluate(
                """
                () => {
                    window.__ecoProbe.total = 0;
                    window.__ecoProbe.byName = {};
                    window.__ecoProbe.t0 = performance.now();
                    window.__ecoProbe.active = true;
                }
                """
            )
            page.wait_for_timeout(1500)
            hud_stats = page.evaluate(
                """
                () => {
                    window.__ecoProbe.active = false;
                    var sec = (performance.now() - window.__ecoProbe.t0) / 1000;
                    return {
                        sec: sec,
                        total: window.__ecoProbe.total,
                        rate: window.__ecoProbe.total / sec,
                        byName: window.__ecoProbe.byName,
                        peaks: (window.HUD_PEAKS || []).length
                    };
                }
                """
            )
            self.assertLessEqual(
                hud_stats["rate"],
                10.0,
                f"Expected <= 10 rAF/s on HUD in eco mode, got {hud_stats}",
            )
            hud_scope_rate = hud_stats["byName"].get("hudScopeLoop", 0) / hud_stats["sec"]
            op_rig_rate = hud_stats["byName"].get("drawOpRig", 0) / hud_stats["sec"]
            self.assertLessEqual(hud_scope_rate, 10.0, f"hudScopeLoop too fast: {hud_stats}")
            self.assertLessEqual(op_rig_rate, 2.5, f"drawOpRig too fast in eco: {hud_stats}")
            self.assertGreater(hud_stats["peaks"], 0, "HUD emitter peaks should remain visible in eco mode")

            # Switch to Field view
            page.evaluate("() => setView('field')")
            page.wait_for_function("() => VIEW === 'field' && !!FIMG", timeout=5000)
            page.wait_for_timeout(350)

            # Confirm eco badge and body.eco stay active on Field
            self.assertTrue(page.evaluate("() => document.body.classList.contains('eco')"))
            self.assertIn("ECO", page.evaluate("() => document.getElementById('ebBatt').textContent"))

            # Verify refreshStaleEndpoints polls /api/estate on Field when stale
            calls_before = len(estate_calls)
            page.evaluate("() => { _LAST_FETCH.est = 0; refreshStaleEndpoints('field'); }")
            page.wait_for_function(
                "() => _LAST_FETCH.est > 0",
                timeout=3000,
            )
            page.wait_for_timeout(200)
            self.assertGreater(
                len(estate_calls),
                calls_before,
                "Expected /api/estate to be polled on Field view",
            )

            # Verify refreshStaleEndpoints pauses /api/estate when document.hidden is true
            calls_hidden_before = len(estate_calls)
            page.evaluate(
                """
                () => {
                    Object.defineProperty(document, 'hidden', { configurable: true, get: function() { return true; } });
                    _LAST_FETCH.est = 0;
                    refreshStaleEndpoints('field');
                }
                """
            )
            page.wait_for_timeout(200)
            self.assertEqual(
                len(estate_calls),
                calls_hidden_before,
                "Expected /api/estate polling to pause when document.hidden is true",
            )
            page.evaluate(
                """
                () => {
                    Object.defineProperty(document, 'hidden', { configurable: true, get: function() { return false; } });
                }
                """
            )

            # Measure Field rAF rates in eco mode for 1.5s
            page.evaluate(
                """
                () => {
                    window.__ecoProbe.total = 0;
                    window.__ecoProbe.byName = {};
                    window.__ecoProbe.t0 = performance.now();
                    window.__ecoProbe.active = true;
                }
                """
            )
            page.wait_for_timeout(1500)
            field_stats = page.evaluate(
                """
                () => {
                    window.__ecoProbe.active = false;
                    var sec = (performance.now() - window.__ecoProbe.t0) / 1000;
                    return {
                        sec: sec,
                        total: window.__ecoProbe.total,
                        rate: window.__ecoProbe.total / sec,
                        byName: window.__ecoProbe.byName
                    };
                }
                """
            )
            self.assertLessEqual(
                field_stats["rate"],
                10.0,
                f"Expected <= 10 rAF/s on Field in eco mode, got {field_stats}",
            )
            self.assertEqual(
                field_stats["byName"].get("drawOpRig", 0),
                0,
                f"drawOpRig must not run on Field view: {field_stats}",
            )
            self.assertEqual(
                field_stats["byName"].get("hudScopeLoop", 0),
                0,
                f"hudScopeLoop must not run on Field view: {field_stats}",
            )

            # Restore battery to 25% while on Field -> exits eco mode and restores normal rate
            estate["battery_pct"] = 25
            page.evaluate("() => fetchEST()")
            page.wait_for_function("() => !document.body.classList.contains('eco')", timeout=5000)
            page.wait_for_timeout(200)

            page.evaluate(
                """
                () => {
                    window.__ecoProbe.total = 0;
                    window.__ecoProbe.byName = {};
                    window.__ecoProbe.t0 = performance.now();
                    window.__ecoProbe.active = true;
                }
                """
            )
            page.wait_for_timeout(700)
            normal_field = page.evaluate(
                """
                () => {
                    window.__ecoProbe.active = false;
                    var sec = (performance.now() - window.__ecoProbe.t0) / 1000;
                    return {
                        rate: window.__ecoProbe.total / sec,
                        byName: window.__ecoProbe.byName
                    };
                }
                """
            )
            self.assertGreater(
                normal_field["rate"],
                15.0,
                f"Expected normal Field rAF rate > 15/s after exiting eco, got {normal_field}",
            )
            self.assertEqual(
                normal_field["byName"].get("drawOpRig", 0),
                0,
                "drawOpRig must stay stopped on Field even after exiting eco mode",
            )
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
