#!/usr/bin/env python3
"""Unit and Playwright regression tests for enriched /api/estate telemetry,
sleep power controls, and visibility-gated fallback polling with WS recovery.
"""

import http.server
import json
import os
import re
import socketserver
import sys
import threading
import time
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=DECK_DIR, **kwargs)

    def log_message(self, format, *args):
        pass


class _ReusableTCPServer(socketserver.TCPServer):
    allow_reuse_address = True


class TestEstateEndpoint(unittest.TestCase):
    def test_estate_includes_legacy_and_compact_power_thermal_fields(self):
        fake_files = {
            "/sys/class/power_supply/battery/capacity": "84",
            "/sys/class/power_supply/usb/online": "1",
            "/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor": "powersave",
            "/sys/class/leds/lcd-backlight/brightness": "190",
            "/sys/class/leds/lcd-backlight/max_brightness": "255",
        }

        def fake_rd(path, default=None):
            return fake_files.get(path, default)

        fake_zones = [
            {"zone": "tsens_tz_sensor0", "c": 38.5},
            {"zone": "tsens_tz_sensor1", "c": 41.2},
            {"zone": "bms", "c": 31.0},
        ]
        fake_bat = {
            "capacity": "84",
            "voltage_now": "4120000",
            "current_now": "441747",
            "temp": "315",
            "status": "Charging",
            "charge_full": "7000000",
            "mW": 1820,
            "guard": "on",
        }

        with mock.patch.object(deck_server, "rd", side_effect=fake_rd), \
             mock.patch.object(deck_server, "thermal_zones", return_value=fake_zones), \
             mock.patch.object(deck_server, "battery", return_value=fake_bat), \
             mock.patch.object(deck_server, "_get_daemons", return_value={"rf_collector": 1}), \
             mock.patch.object(deck_server, "alerts_count", return_value=2):
            res = deck_server.estate()

        # Legacy fields preserved
        for key in ("ts", "battery_pct", "usb_online", "daemons", "daemons_up",
                    "daemons_total", "rfdb_bytes", "alerts_n", "mac"):
            self.assertIn(key, res)
        self.assertEqual(res["battery_pct"], 84)
        self.assertEqual(res["usb_online"], "1")
        self.assertEqual(res["daemons_up"], 1)
        self.assertEqual(res["alerts_n"], 2)

        # Compact thermal/power/guard/gov/brightness fields
        self.assertEqual(res["temp_c"], 41.2)
        self.assertEqual(res["temp_zone"], "tsens_tz_sensor1")
        self.assertEqual(res["battery_temp_c"], 31.5)
        self.assertEqual(res["power_mw"], 1820)
        self.assertEqual(res["battery_status"], "Charging")
        self.assertEqual(res["guard"], "on")
        self.assertEqual(res["gov"], "powersave")
        self.assertEqual(res["brightness"], 190)
        self.assertEqual(res["max_brightness"], 255)

        # Lightweight: does not include heavy /api/telemetry arrays
        self.assertNotIn("cpu", res)
        self.assertNotIn("thermal", res)
        self.assertNotIn("ips", res)

        # Valid JSON round-trip
        encoded = json.dumps(res)
        self.assertIsInstance(json.loads(encoded), dict)

    def test_estate_degrades_cleanly_to_null_when_sysfs_unreadable(self):
        def missing_rd(path, default=None):
            return default

        empty_bat = {
            "capacity": None,
            "voltage_now": None,
            "current_now": None,
            "temp": None,
            "status": None,
            "charge_full": None,
            "mW": None,
            "guard": "unknown",
        }

        with mock.patch.object(deck_server, "rd", side_effect=missing_rd), \
             mock.patch.object(deck_server, "thermal_zones", return_value=[]), \
             mock.patch.object(deck_server, "battery", return_value=empty_bat), \
             mock.patch.object(deck_server, "_get_daemons", return_value={}), \
             mock.patch.object(deck_server, "alerts_count", return_value=0):
            res = deck_server.estate()

        self.assertEqual(res["battery_pct"], -1)
        self.assertIsNone(res["temp_c"])
        self.assertIsNone(res["temp_zone"])
        self.assertIsNone(res["battery_temp_c"])
        self.assertIsNone(res["power_mw"])
        self.assertIsNone(res["battery_status"])
        self.assertIsNone(res["guard"])
        self.assertIsNone(res["gov"])
        self.assertIsNone(res["brightness"])
        self.assertIsNone(res["max_brightness"])

        parsed = json.loads(json.dumps(res))
        for k in ("temp_c", "temp_zone", "battery_temp_c", "power_mw",
                  "battery_status", "guard", "gov", "brightness", "max_brightness"):
            self.assertIsNone(parsed[k])


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestEstateUIAndSleepControls(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = _ReusableTCPServer(("127.0.0.1", 0), _QuietHandler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.pw = sync_playwright().start()
        launch_kwargs = {
            "headless": True,
            "args": ["--no-sandbox", "--disable-dev-shm-usage"],
        }
        if os.path.exists("/usr/bin/google-chrome"):
            launch_kwargs["executable_path"] = "/usr/bin/google-chrome"
        cls.browser = cls.pw.chromium.launch(**launch_kwargs)

    @classmethod
    def tearDownClass(cls):
        try:
            cls.browser.close()
        finally:
            cls.pw.stop()
            cls.httpd.shutdown()
            cls.httpd.server_close()

    def _new_page(self, estate_fn=None, action_fn=None, stage2_fn=None, ws_script=None):
        context = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))

        default_ws = """
            window._wsInstances = [];
            window.WebSocket = function(url) {
                this.url = url;
                this.readyState = 1;
                this.close = function() { this.readyState = 3; };
                this.send = function() {};
                window._wsInstances.push(this);
            };
        """
        page.add_init_script(ws_script or default_ws)

        def handle_api(route):
            url = route.request.url
            if "/api/estate" in url:
                body = estate_fn() if estate_fn else {
                    "ts": time.time(),
                    "battery_pct": 84,
                    "battery_status": "Charging",
                    "temp_c": 41.2,
                    "battery_temp_c": 31.5,
                    "power_mw": 1820,
                    "guard": "on",
                    "gov": "powersave",
                    "brightness": 190,
                    "max_brightness": 255,
                    "usb_online": "1",
                    "daemons_up": 4,
                    "daemons_total": 4,
                    "rfdb_bytes": 10485760,
                    "uptime_s": 7260,
                    "alerts_n": 0,
                    "mac": {"brain": "ok", "ts": time.time() - 60},
                }
            elif "/api/action" in url:
                payload = json.loads(route.request.post_data or "{}")
                body = action_fn(payload) if action_fn else {"ok": True, "v": payload.get("value", 128)}
            elif "/api/stage2" in url:
                body = stage2_fn() if stage2_fn else {
                    "state": {"lte": "STANDBY", "wifi": "SCANNING"},
                    "watchdog": {"alerts": []},
                    "wifi": [],
                    "ring": [],
                }
            elif "/api/meta" in url:
                body = {"watch": [], "occ": {"2.4G": 2, "SUB5": 1, "5G": 1}, "presence_1h": 2}
            elif "/api/insights" in url:
                body = {"contacts": {}, "arrivals": [], "approaching": [], "receding": []}
            else:
                body = {}
            route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

        page.route("**/api/**", handle_api)
        page.goto(f"http://127.0.0.1:{self.port}/index.html", wait_until="domcontentloaded")
        page.evaluate("""() => {
            var eb = document.getElementById('enterB');
            if (eb) eb.click();
            var b = document.getElementById('bootz');
            if (b && b.parentNode) b.parentNode.removeChild(b);
        }""")
        return context, page, page_errors

    def test_strict_es5_syntax_in_new_helpers(self):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html = fh.read()
        patterns = [
            r"var POLL_TIMER=.*?function poll\(\)\{.*?\}\n",
            r"function _fmtBattStatus\(.*?function fetchEST\(\)\{.*?\}\)\}\n",
            r"function _sleepBrightnessVal\(.*?syncSleepBtn\(\);\n\}\n",
        ]
        es6_patterns = [
            (r"\blet\b", "let"),
            (r"\bconst\b", "const"),
            (r"=>", "arrow function"),
            (r"\basync\b", "async"),
            (r"\bawait\b", "await"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
            (r"\bclass\b", "class"),
        ]
        for pat in patterns:
            m = re.search(pat, html, re.DOTALL)
            self.assertIsNotNone(m, f"Could not find block matching {pat}")
            snippet = m.group(0)
            for es6, label in es6_patterns:
                self.assertIsNone(re.search(es6, snippet), f"Non-ES5 {label} in {snippet[:120]}")

    def test_estate_bar_renders_enriched_chips_and_warning_states(self):
        state = {
            "payload": {
                "ts": time.time(),
                "battery_pct": 84,
                "battery_status": "Charging",
                "temp_c": 41.2,
                "battery_temp_c": 31.5,
                "power_mw": 1820,
                "guard": "on",
                "gov": "powersave",
                "brightness": 190,
                "max_brightness": 255,
                "usb_online": "1",
                "daemons_up": 4,
                "daemons_total": 4,
                "rfdb_bytes": 10485760,
                "uptime_s": 7260,
                "alerts_n": 0,
                "mac": {"brain": "ok", "ts": time.time() - 60},
            }
        }
        context, page, page_errors = self._new_page(estate_fn=lambda: state["payload"])
        try:
            page.wait_for_function("() => document.getElementById('ebBatt').textContent.indexOf('84%') !== -1")
            chips = page.evaluate("""() => ({
                batt: document.getElementById('ebBatt').textContent,
                battCls: document.getElementById('ebBatt').className,
                temp: document.getElementById('ebTemp').textContent,
                tempCls: document.getElementById('ebTemp').className,
                pwr: document.getElementById('ebPwr').textContent,
                pwrCls: document.getElementById('ebPwr').className,
                guard: document.getElementById('ebGuard').textContent,
                guardCls: document.getElementById('ebGuard').className,
                gov: document.getElementById('ebGov').textContent,
                govCls: document.getElementById('ebGov').className,
            })""")
            self.assertEqual(chips["batt"], "BATT 84% CHG")
            self.assertIn("ok", chips["battCls"])
            self.assertEqual(chips["temp"], "TEMP 41C")
            self.assertIn("ok", chips["tempCls"])
            self.assertEqual(chips["pwr"], "PWR 1820mW")
            self.assertIn("ok", chips["pwrCls"])
            self.assertEqual(chips["guard"], "GUARD ON")
            self.assertIn("ok", chips["guardCls"])
            self.assertEqual(chips["gov"], "GOV POWERSAVE")
            self.assertIn("ok", chips["govCls"])

            # Unreadable battery (-1), high temp (68C), inactive guard ("off"), null power/gov
            state["payload"] = {
                "ts": time.time(),
                "battery_pct": -1,
                "battery_status": None,
                "temp_c": 68.4,
                "battery_temp_c": 46.0,
                "power_mw": None,
                "guard": "off",
                "gov": None,
                "usb_online": "0",
                "daemons_up": 4,
                "daemons_total": 4,
                "rfdb_bytes": 10485760,
                "uptime_s": 7260,
                "alerts_n": 0,
                "mac": None,
            }
            page.evaluate("fetchEST();")
            page.wait_for_function("() => document.getElementById('ebBatt').textContent.indexOf('BATT --') !== -1")
            warn_chips = page.evaluate("""() => ({
                batt: document.getElementById('ebBatt').textContent,
                battCls: document.getElementById('ebBatt').className,
                temp: document.getElementById('ebTemp').textContent,
                tempCls: document.getElementById('ebTemp').className,
                pwr: document.getElementById('ebPwr').textContent,
                guard: document.getElementById('ebGuard').textContent,
                guardCls: document.getElementById('ebGuard').className,
                gov: document.getElementById('ebGov').textContent,
            })""")
            self.assertNotIn("-1%", warn_chips["batt"])
            self.assertIn("BATT --", warn_chips["batt"])
            self.assertIn("warn", warn_chips["battCls"])
            self.assertIn("TEMP 68C", warn_chips["temp"])
            self.assertIn("warn", warn_chips["tempCls"])
            self.assertEqual(warn_chips["pwr"], "PWR --")
            self.assertIn("GUARD OFF", warn_chips["guard"])
            self.assertIn("warn", warn_chips["guardCls"])
            self.assertEqual(warn_chips["gov"], "GOV --")

            # Also test null battery_pct
            state["payload"]["battery_pct"] = None
            page.evaluate("fetchEST();")
            page.wait_for_timeout(80)
            self.assertIn("BATT --", page.locator("#ebBatt").text_content())
            self.assertIn("warn", page.locator("#ebBatt").get_attribute("class"))
            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_sleep_mode_dims_brightness_pauses_canvas_loops_and_restores_on_wake(self):
        actions = []

        def record_action(payload):
            actions.append(payload)
            return {"ok": True, "v": payload.get("value", 128)}

        context, page, page_errors = self._new_page(action_fn=record_action)
        try:
            # Wait for initial /api/estate to set LAST_BRIGHTNESS = 190
            page.wait_for_function("() => LAST_BRIGHTNESS === 190")
            # Confirm hudScopeLoop is running before sleep
            frm_before = page.evaluate("HUD_FRM")
            page.wait_for_timeout(120)
            frm_running = page.evaluate("HUD_FRM")
            self.assertGreater(frm_running, frm_before, "hudScopeLoop should run before sleep")

            # Activate sleep via applyScene('sleep')
            page.evaluate("applyScene('sleep');")
            page.wait_for_timeout(120)

            sleep_state = page.evaluate("""() => ({
                sleepMode: SLEEP_MODE,
                bodySleep: document.body.classList.contains('sleep'),
                hudRaf: HUD_RAF,
                btnText: document.getElementById('sleepBtn').textContent,
                btnPressed: document.getElementById('sleepBtn').getAttribute('aria-pressed'),
                snd: SND,
                opState: document.getElementById('opState').textContent,
                hudFrm: HUD_FRM,
            })""")
            self.assertTrue(sleep_state["sleepMode"])
            self.assertTrue(sleep_state["bodySleep"])
            self.assertEqual(sleep_state["hudRaf"], 0)
            self.assertEqual(sleep_state["btnText"], "DIM 15%")
            self.assertEqual(sleep_state["btnPressed"], "true")
            self.assertFalse(sleep_state["snd"])
            self.assertIn("SLEEP", sleep_state["opState"])

            # Verify brightness dim action was sent (15% of 255 = 38, >= 10)
            br_actions = [a for a in actions if a.get("action") == "brightness"]
            self.assertEqual(len(br_actions), 1)
            self.assertEqual(br_actions[0]["value"], 38)

            # Verify hudScopeLoop and drawOpRig stay paused (zero rAF callbacks scheduled for either loop)
            sleep_rafs = page.evaluate("""() => new Promise(function(resolve) {
                var orig = window.requestAnimationFrame;
                var hits = [];
                window.requestAnimationFrame = function(cb) {
                    var nm = (cb && cb.name) ? cb.name : "";
                    if (nm === "hudScopeLoop" || nm === "drawOpRig") hits.push(nm);
                    return orig.call(window, cb);
                };
                setTimeout(function() {
                    window.requestAnimationFrame = orig;
                    resolve(hits);
                }, 180);
            })""")
            self.assertEqual(sleep_rafs, [], "Expected zero hudScopeLoop/drawOpRig rAF calls during sleep")
            self.assertEqual(page.evaluate("HUD_FRM"), sleep_state["hudFrm"])
            self.assertEqual(page.evaluate("HUD_RAF"), 0)

            # Wake via applyScene('patrol') and verify both hudScopeLoop and drawOpRig resume
            wake_rafs = page.evaluate("""() => new Promise(function(resolve) {
                var orig = window.requestAnimationFrame;
                var hits = {hudScopeLoop: 0, drawOpRig: 0};
                window.requestAnimationFrame = function(cb) {
                    var nm = (cb && cb.name) ? cb.name : "";
                    if (nm === "hudScopeLoop" || nm === "drawOpRig") hits[nm]++;
                    return orig.call(window, cb);
                };
                applyScene('patrol');
                setTimeout(function() {
                    window.requestAnimationFrame = orig;
                    resolve(hits);
                }, 150);
            })""")
            self.assertGreater(wake_rafs["hudScopeLoop"], 0, "hudScopeLoop should resume on wake")
            self.assertGreater(wake_rafs["drawOpRig"], 0, "drawOpRig should resume on wake")

            wake_state = page.evaluate("""() => ({
                sleepMode: SLEEP_MODE,
                bodySleep: document.body.classList.contains('sleep'),
                btnText: document.getElementById('sleepBtn').textContent,
                btnPressed: document.getElementById('sleepBtn').getAttribute('aria-pressed'),
                hudFrm: HUD_FRM,
                hudRaf: HUD_RAF,
            })""")
            self.assertFalse(wake_state["sleepMode"])
            self.assertFalse(wake_state["bodySleep"])
            self.assertEqual(wake_state["btnText"], "SLEEP")
            self.assertEqual(wake_state["btnPressed"], "false")
            self.assertGreater(wake_state["hudFrm"], sleep_state["hudFrm"], "hudScopeLoop should resume on wake")

            # Verify prior brightness (190) was restored
            br_actions = [a for a in actions if a.get("action") == "brightness"]
            self.assertEqual(len(br_actions), 2)
            self.assertEqual(br_actions[1]["value"], 190)

            # Test topbar #sleepBtn toggle enters sleep and wakes cleanly
            page.locator("#sleepBtn").click()
            page.wait_for_timeout(80)
            self.assertTrue(page.evaluate("SLEEP_MODE"))
            page.locator("#sleepBtn").click()
            page.wait_for_timeout(80)
            self.assertFalse(page.evaluate("SLEEP_MODE"))
            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_fallback_poll_pauses_when_hidden_and_recovers_on_ws_open(self):
        stage2_hits = []

        def stage2_fn():
            stage2_hits.append(time.time())
            return {
                "state": {"lte": "STANDBY", "wifi": "SCANNING"},
                "watchdog": {"alerts": []},
                "wifi": [],
                "ring": [],
            }

        context, page, page_errors = self._new_page(stage2_fn=stage2_fn)
        try:
            # Wait for initial boot-splash /api/stage2 fetch to settle, then clear counter
            page.wait_for_timeout(150)
            stage2_hits.clear()

            # Make document.hidden = true BEFORE triggering 2 WS close events
            page.evaluate("""() => {
                window._fakeHidden = true;
                Object.defineProperty(document, 'hidden', {
                    configurable: true,
                    get: function() { return window._fakeHidden; }
                });
                var w = window._wsInstances[window._wsInstances.length - 1];
                w.onclose();
                w.onclose();
            }""")
            page.wait_for_timeout(200)

            # Zero /api/stage2 requests while hidden!
            self.assertEqual(len(stage2_hits), 0)
            self.assertEqual(page.evaluate("window.pollOn"), 1)
            self.assertTrue(page.evaluate("POLL_DEFERRED"))

            # Become visible and fire visibilitychange -> should immediately fetch /api/stage2
            page.evaluate("""() => {
                window._fakeHidden = false;
                document.dispatchEvent(new Event('visibilitychange'));
            }""")
            page.wait_for_function("() => window.pollOn === 1 && POLL_DEFERRED === false")
            page.wait_for_timeout(150)
            self.assertGreaterEqual(len(stage2_hits), 1)

            # Verify WS reconnect backoff caps at 30000ms
            delays = page.evaluate("""() => {
                var out = [];
                for (var i = 0; i < 5; i++) {
                    var w = window._wsInstances[window._wsInstances.length - 1];
                    w.onclose();
                    out.push(WS_RETRY_DELAY);
                }
                return out;
            }""")
            self.assertEqual(delays, [10000, 20000, 30000, 30000, 30000])

            # Simulate WebSocket opening -> must stop fallback polling & clear timers
            hits_before_open = len(stage2_hits)
            page.evaluate("""() => {
                connect();
                var w = window._wsInstances[window._wsInstances.length - 1];
                w.readyState = 1;
                w.onopen();
            }""")
            res = page.evaluate("""() => ({
                pollOn: window.pollOn,
                pollTimer: POLL_TIMER,
                wsRetryTimer: WS_RETRY_TIMER,
                wsRetryDelay: WS_RETRY_DELAY,
            })""")
            self.assertEqual(res["pollOn"], 0)
            self.assertEqual(res["pollTimer"], 0)
            self.assertEqual(res["wsRetryTimer"], 0)
            self.assertEqual(res["wsRetryDelay"], 5000)

            page.wait_for_timeout(150)
            self.assertEqual(len(stage2_hits), hits_before_open)
            self.assertEqual(page_errors, [])
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main()
