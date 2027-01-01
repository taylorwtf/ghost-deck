#!/usr/bin/env python3
"""Unit and Playwright tests for /api/telemetry HUD strip and sleep CSS dim overlay."""

import functools
import json
import os
import re
import subprocess
import threading
import unittest
from http.server import ThreadingHTTPServer

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

from tests.test_responsive_boot_and_field import (
    DECK_DIR,
    _QuietHandler,
    _install_api_stubs,
)

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX_HTML = os.path.join(REPO_ROOT, "deck", "index.html")


def _extract_telemetry_snippets(html):
    m_esc = re.search(r"function esc\(s\)\{[^\n]+\}", html)
    if not m_esc:
        raise AssertionError("Could not locate esc() in deck/index.html")
    m_a11y = re.search(r"var A11Y=\(function\(\)\{[\s\S]*?\}\)\(\);", html)
    if not m_a11y:
        raise AssertionError("Could not locate A11Y IIFE in deck/index.html")
    m_tel = re.search(
        r"var TELEMETRY_POLL_MS=20000;[\s\S]*?function fetchTelemetry\(\)\{[\s\S]*?\}\)\.catch\(function\(\)\{\}\);\n\}",
        html,
    )
    if not m_tel:
        raise AssertionError("Could not locate fetchTelemetry() block in deck/index.html")
    return m_esc.group(0), m_a11y.group(0), m_tel.group(0)


class TestUiTelemetryStaticAndVm(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()
        cls.esc_src, cls.a11y_src, cls.tel_src = _extract_telemetry_snippets(cls.html)

    def _run_fetch_telemetry(self, payload, hidden=False, view="hud", scene="patrol", ws_ready=1, poll_on=0):
        driver = r"""
var vm = require("vm");
var input = JSON.parse(require("fs").readFileSync(0, "utf8"));

function makeEl(id) {
  var attrs = {};
  return {
    id: id,
    className: "eb-c",
    textContent: "",
    innerHTML: "",
    attrs: attrs,
    setAttribute: function(k, v) { attrs[k] = String(v); },
    removeAttribute: function(k) { delete attrs[k]; }
  };
}

var ids = ["ebTemp", "ebPower", "ebGuard", "ebGov", "ebTelMeta"];
var els = {};
for (var i = 0; i < ids.length; i++) els[ids[i]] = makeEl(ids[i]);

var fetchCalls = [];
var sandbox = {
  _LAST_FETCH: {},
  VIEW: input.view,
  SCENE: input.scene,
  ws: input.ws_ready !== null ? { readyState: input.ws_ready } : null,
  window: { pollOn: input.poll_on },
  document: {
    hidden: !!input.hidden,
    getElementById: function(id) { return els[id] || null; }
  },
  $: function(id) { return els[id] || null; },
  fetch: function(url) {
    fetchCalls.push(url);
    return Promise.resolve({
      ok: true,
      json: function() { return Promise.resolve(input.payload); }
    });
  },
  Date: Date,
  Math: Math,
  Array: Array,
  Object: Object,
  String: String,
  Number: Number,
  isFinite: isFinite,
  Error: Error
};

vm.runInNewContext(input.code, sandbox);
sandbox.fetchTelemetry();

setImmediate(function() {
  var out = { fetchCalls: fetchCalls, els: {} };
  for (var j = 0; j < ids.length; j++) {
    var e = els[ids[j]];
    out.els[ids[j]] = {
      className: e.className,
      textContent: e.textContent,
      innerHTML: e.innerHTML,
      ariaLabel: e.attrs["aria-label"] || null
    };
  }
  process.stdout.write(JSON.stringify(out));
});
"""
        code = self.esc_src + "\n" + self.a11y_src + "\n" + self.tel_src
        proc = subprocess.run(
            ["node", "-e", driver],
            input=json.dumps({
                "code": code,
                "payload": payload,
                "hidden": hidden,
                "view": view,
                "scene": scene,
                "ws_ready": ws_ready,
                "poll_on": poll_on,
            }),
            text=True,
            capture_output=True,
            check=True,
            timeout=15,
        )
        return json.loads(proc.stdout)

    def test_fetch_telemetry_is_strictly_chrome56_es5(self):
        for forbidden in [
            r"\blet\b",
            r"\bconst\b",
            r"=>",
            r"`",
            r"\?\.",
            r"\?\?",
            r"Number\.isFinite",
        ]:
            self.assertNotRegex(self.tel_src, forbidden)
        acorn = "/opt/npm-tools/node_modules/.bin/acorn"
        if os.path.exists(acorn):
            proc = subprocess.run(
                [acorn, "--ecma5", "--silent"],
                input=self.tel_src,
                text=True,
                capture_output=True,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_renders_peak_temp_power_guard_governor_and_meta(self):
        payload = {
            "gov": "powersave",
            "thermal": [
                {"zone": "tsens_tz_sensor0", "c": 36.2},
                {"zone": "tsens_tz_sensor1", "c": 41.4},
                {"zone": "case_therm", "c": 33.0},
            ],
            "battery": {"mW": 1820, "guard": "on", "capacity": "82"},
        }
        res = self._run_fetch_telemetry(payload)
        self.assertEqual(res["fetchCalls"], ["/api/telemetry"])
        els = res["els"]
        self.assertEqual(els["ebTemp"]["textContent"], "SOC 41C")
        self.assertEqual(els["ebTemp"]["className"], "eb-c ok")
        self.assertEqual(els["ebPower"]["textContent"], "DRAW 1820mW")
        self.assertEqual(els["ebPower"]["className"], "eb-c ok")
        self.assertEqual(els["ebGuard"]["textContent"], "GUARD ON")
        self.assertEqual(els["ebGuard"]["className"], "eb-c ok")
        self.assertEqual(els["ebGov"]["textContent"], "GOV POWERSAVE")
        self.assertEqual(els["ebGov"]["className"], "eb-c ok")
        self.assertEqual(els["ebTelMeta"]["textContent"], "POLL 20s \u00b7 WS LIVE")

    def test_high_temp_and_paused_guard_trigger_warn_and_missing_values_fallback(self):
        hot = self._run_fetch_telemetry({
            "gov": "performance",
            "thermal": [{"zone": "tsens0", "c": 74.6}],
            "battery": {"mW": -2150, "guard": "paused"},
        })["els"]
        self.assertEqual(hot["ebTemp"]["className"], "eb-c warn")
        self.assertIn("SOC 75C", hot["ebTemp"]["innerHTML"])
        self.assertEqual(hot["ebPower"]["textContent"], "DRAW 2150mW")
        self.assertEqual(hot["ebGuard"]["className"], "eb-c warn")
        self.assertIn("GUARD PAUSED", hot["ebGuard"]["innerHTML"])
        self.assertEqual(hot["ebGov"]["textContent"], "GOV PERFORMANCE")

        empty = self._run_fetch_telemetry({"thermal": [], "battery": {}, "gov": None})["els"]
        self.assertEqual(empty["ebTemp"]["textContent"], "SOC --")
        self.assertEqual(empty["ebPower"]["textContent"], "DRAW --")
        self.assertEqual(empty["ebGuard"]["textContent"], "GUARD --")
        self.assertEqual(empty["ebGov"]["textContent"], "GOV --")

    def test_gating_skips_fetch_when_hidden_non_hud_or_sleep(self):
        res_hidden = self._run_fetch_telemetry({}, hidden=True, view="hud", scene="patrol")
        self.assertEqual(res_hidden["fetchCalls"], [])

        res_view = self._run_fetch_telemetry({}, hidden=False, view="wifi", scene="patrol")
        self.assertEqual(res_view["fetchCalls"], [])

        res_sleep = self._run_fetch_telemetry({}, hidden=False, view="hud", scene="sleep")
        self.assertEqual(res_sleep["fetchCalls"], [])
        self.assertEqual(res_sleep["els"]["ebTelMeta"]["textContent"], "PAUSED \u00b7 SLEEP")


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestUiTelemetryAndSleepDimBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        handler = functools.partial(_QuietHandler, directory=DECK_DIR)
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

        cls.pw = sync_playwright().start()
        launch_kwargs = {"headless": True, "args": ["--no-sandbox"]}
        if os.path.exists("/usr/bin/google-chrome"):
            launch_kwargs["executable_path"] = "/usr/bin/google-chrome"
        cls.browser = cls.pw.chromium.launch(**launch_kwargs)

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "browser", None) is not None:
            cls.browser.close()
        if getattr(cls, "pw", None) is not None:
            cls.pw.stop()
        if getattr(cls, "httpd", None) is not None:
            cls.httpd.shutdown()
            cls.httpd.server_close()

    def test_hud_displays_telemetry_strip_and_sleep_applies_dim_overlay(self):
        ctx = self.browser.new_context(viewport={"width": 1376, "height": 768})
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        telemetry_hits = {"count": 0}

        _install_api_stubs(page)

        def handle_estate(route):
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({
                    "ts": 1700001000,
                    "battery_pct": -1,
                    "usb_online": "1",
                    "daemons_up": 4,
                    "daemons_total": 4,
                    "rfdb_bytes": 2 * 1048576,
                    "alerts_n": 0,
                    "uptime_s": 7320,
                    "mac": {"brain": "ok", "ts": 1700000900},
                }),
            )

        def handle_telemetry(route):
            telemetry_hits["count"] += 1
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({
                    "gov": "powersave",
                    "thermal": [
                        {"zone": "tsens_tz_sensor0", "c": 38.5},
                        {"zone": "tsens_tz_sensor1", "c": 41.2},
                    ],
                    "battery": {"mW": 1820, "guard": "on", "capacity": "-1"},
                }),
            )

        page.route("**/api/estate**", handle_estate)
        page.route("**/api/telemetry**", handle_telemetry)

        try:
            page.goto(f"http://127.0.0.1:{self.port}/index.html?boot=0", wait_until="domcontentloaded")
            page.evaluate("() => { var bz = document.getElementById('bootz'); if (bz) bz.style.display = 'none'; }")
            page.wait_for_selector("#telemetryBar", timeout=10000)
            page.wait_for_function("() => document.getElementById('ebTemp').textContent === 'SOC 41C'", timeout=5000)

            hud_state = page.evaluate(
                """() => {
                    var eb = document.getElementById('estateBar');
                    var tb = document.getElementById('telemetryBar');
                    var afterStyle = getComputedStyle(document.body, '::after');
                    return {
                        containedInEstateBar: eb.contains(tb),
                        batt: document.getElementById('ebBatt').textContent,
                        battCls: document.getElementById('ebBatt').className,
                        temp: document.getElementById('ebTemp').textContent,
                        power: document.getElementById('ebPower').textContent,
                        guard: document.getElementById('ebGuard').textContent,
                        gov: document.getElementById('ebGov').textContent,
                        meta: document.getElementById('ebTelMeta').textContent,
                        sleepAfterContent: afterStyle.content,
                        noHorizOverflow: document.documentElement.scrollWidth <= window.innerWidth
                    };
                }"""
            )
            self.assertTrue(hud_state["containedInEstateBar"])
            self.assertIn("BATT --", hud_state["batt"])
            self.assertNotIn("-1%", hud_state["batt"])
            self.assertEqual(hud_state["battCls"], "eb-c warn")
            self.assertEqual(hud_state["temp"], "SOC 41C")
            self.assertEqual(hud_state["power"], "DRAW 1820mW")
            self.assertEqual(hud_state["guard"], "GUARD ON")
            self.assertEqual(hud_state["gov"], "GOV POWERSAVE")
            self.assertIn("POLL 20s", hud_state["meta"])
            self.assertEqual(hud_state["sleepAfterContent"], "none")
            self.assertTrue(hud_state["noHorizOverflow"])
            self.assertGreaterEqual(telemetry_hits["count"], 1)

            page.screenshot(path="/tmp/ghost_deck_hud_telemetry.png")

            # Switch to SLEEP: verify dark CSS dim overlay and telemetry polling skip
            hits_before_sleep = telemetry_hits["count"]
            page.evaluate('() => { applyScene("sleep"); fetchTelemetry(); }')
            page.wait_for_timeout(150)

            sleep_state = page.evaluate(
                """() => {
                    var afterStyle = getComputedStyle(document.body, '::after');
                    return {
                        hasSleep: document.body.classList.contains('sleep'),
                        meta: document.getElementById('ebTelMeta').textContent,
                        afterPosition: afterStyle.position,
                        afterBg: afterStyle.backgroundColor,
                        afterPointerEvents: afterStyle.pointerEvents,
                        afterContent: afterStyle.content
                    };
                }"""
            )
            self.assertTrue(sleep_state["hasSleep"])
            self.assertEqual(sleep_state["meta"], "PAUSED \u00b7 SLEEP")
            self.assertEqual(sleep_state["afterPosition"], "fixed")
            self.assertEqual(sleep_state["afterPointerEvents"], "none")
            self.assertIn("rgba(2, 4, 10", sleep_state["afterBg"])
            self.assertEqual(telemetry_hits["count"], hits_before_sleep)

            page.screenshot(path="/tmp/ghost_deck_hud_sleep_dim.png")

            # Switch back to PATROL: dim overlay removed and stale telemetry resumes
            page.evaluate('() => { _LAST_FETCH.telemetry = 0; applyScene("patrol"); }')
            page.wait_for_function("() => !document.body.classList.contains('sleep')", timeout=5000)
            page.wait_for_timeout(150)
            after_wake = page.evaluate("() => getComputedStyle(document.body, '::after').content")
            self.assertEqual(after_wake, "none")
            self.assertGreater(telemetry_hits["count"], hits_before_sleep)
            self.assertEqual(errors, [])
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
