#!/usr/bin/env python3
"""Node-backed ES5 tests for estate bar battery and Mac sync telemetry rendering."""

import json
import os
import re
import subprocess
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX_HTML = os.path.join(REPO_ROOT, "deck", "index.html")


def _extract_js_snippets(html):
    m_esc = re.search(r"function esc\(s\)\{[^\n]+\}", html)
    if not m_esc:
        raise AssertionError("Could not locate esc() in deck/index.html")
    m_a11y = re.search(r"var A11Y=\(function\(\)\{[\s\S]*?\}\)\(\);", html)
    if not m_a11y:
        raise AssertionError("Could not locate A11Y IIFE in deck/index.html")
    m_est = re.search(r"function fetchEST\(\)\{[\s\S]*?\}\)\.catch\(function\(\)\{\}\)\}", html)
    if not m_est:
        raise AssertionError("Could not locate fetchEST() in deck/index.html")
    return m_esc.group(0), m_a11y.group(0), m_est.group(0)


class TestEstateBarTelemetry(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()
        cls.esc_src, cls.a11y_src, cls.fetch_est_src = _extract_js_snippets(cls.html)

    def _run_fetch_est(self, payload):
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

var ids = ["ebBatt", "ebUsb", "ebDaemon", "ebDb", "ebAlr", "ebUp", "ebMac"];
var els = {};
for (var i = 0; i < ids.length; i++) els[ids[i]] = makeEl(ids[i]);

var payload = input.payload;
var sandbox = {
  _LAST_FETCH: {},
  document: {
    getElementById: function(id) { return els[id] || null; }
  },
  $: function(id) { return els[id] || null; },
  fetch: function() {
    return Promise.resolve({
      ok: true,
      json: function() { return Promise.resolve(payload); }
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
sandbox.fetchEST();

setImmediate(function() {
  var out = {};
  for (var j = 0; j < ids.length; j++) {
    var e = els[ids[j]];
    out[ids[j]] = {
      className: e.className,
      textContent: e.textContent,
      innerHTML: e.innerHTML,
      ariaLabel: e.attrs["aria-label"] || null,
      title: e.attrs["title"] || null
    };
  }
  process.stdout.write(JSON.stringify(out));
});
"""
        code = self.esc_src + "\n" + self.a11y_src + "\n" + self.fetch_est_src
        proc = subprocess.run(
            ["node", "-e", driver],
            input=json.dumps({"code": code, "payload": payload}),
            text=True,
            capture_output=True,
            check=True,
            timeout=15,
        )
        return json.loads(proc.stdout)

    def test_fetch_est_is_strictly_chrome56_es5(self):
        src = self.fetch_est_src
        for forbidden in [
            r"\blet\b",
            r"\bconst\b",
            r"=>",
            r"`",
            r"\?\.",
            r"\?\?",
            r"Number\.isFinite",
        ]:
            self.assertNotRegex(src, forbidden, f"Non-ES5 syntax found in fetchEST(): {forbidden}")
        # Validate syntax of extracted bundle via node --check
        bundle = self.esc_src + "\n" + self.a11y_src + "\n" + self.fetch_est_src
        proc = subprocess.run(
            ["node", "--check"],
            input=bundle,
            text=True,
            capture_output=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_battery_rendering_guards_invalid_and_preserves_zero(self):
        base = {
            "ts": 1700000600,
            "usb_online": "1",
            "daemons_up": 4,
            "daemons_total": 4,
            "rfdb_bytes": 1048576,
            "alerts_n": 0,
            "uptime_s": 3660,
            "mac": None,
        }

        # Invalid battery values -> BATT -- with warn state
        for bad_val in [-1, None, 101, -50, "85", True]:
            with self.subTest(bad_battery=bad_val):
                p = dict(base, battery_pct=bad_val)
                res = self._run_fetch_est(p)["ebBatt"]
                self.assertEqual(res["className"], "eb-c warn")
                self.assertEqual(res["ariaLabel"], "WARNING: BATT --")
                self.assertIn("BATT --", res["innerHTML"])
                self.assertNotIn("-1%", res["innerHTML"])
                self.assertNotIn("0%", res["innerHTML"])

        # Missing battery_pct key -> BATT -- with warn state
        p_missing = dict(base)
        res_missing = self._run_fetch_est(p_missing)["ebBatt"]
        self.assertEqual(res_missing["className"], "eb-c warn")
        self.assertEqual(res_missing["ariaLabel"], "WARNING: BATT --")

        # Genuine 0% -> BATT 0% with warn state
        res_zero = self._run_fetch_est(dict(base, battery_pct=0))["ebBatt"]
        self.assertEqual(res_zero["className"], "eb-c warn")
        self.assertEqual(res_zero["ariaLabel"], "WARNING: BATT 0%")
        self.assertIn("BATT 0%", res_zero["innerHTML"])

        # Low battery (20%) -> BATT 20% with warn state
        res_low = self._run_fetch_est(dict(base, battery_pct=20))["ebBatt"]
        self.assertEqual(res_low["className"], "eb-c warn")
        self.assertEqual(res_low["ariaLabel"], "WARNING: BATT 20%")

        # Healthy battery (85%) -> BATT 85% with ok state
        res_ok = self._run_fetch_est(dict(base, battery_pct=85))["ebBatt"]
        self.assertEqual(res_ok["className"], "eb-c ok")
        self.assertEqual(res_ok["textContent"], "BATT 85%")
        self.assertEqual(res_ok["ariaLabel"], "OK: BATT 85%")

    def test_mac_sync_rendering_guards_missing_non_finite_and_stale(self):
        base = {
            "ts": 1700001600,
            "battery_pct": 85,
            "usb_online": "1",
            "daemons_up": 4,
            "daemons_total": 4,
            "rfdb_bytes": 1048576,
            "alerts_n": 0,
            "uptime_s": 3660,
        }

        # Healthy sync within 30m -> ok
        res_ok = self._run_fetch_est(dict(base, mac={"brain": "ok", "ts": 1700001000}))["ebMac"]
        self.assertEqual(res_ok["className"], "eb-c ok")
        self.assertEqual(res_ok["textContent"], "MAC BRAIN OK \u00b7 SYNC 10m")
        self.assertEqual(res_ok["ariaLabel"], "OK: MAC BRAIN OK \u00b7 SYNC 10m")

        # Minor clock skew (mac.ts slightly ahead of d.ts) -> clamped to 0m, ok
        res_skew = self._run_fetch_est(dict(base, mac={"brain": "ok", "ts": 1700001720}))["ebMac"]
        self.assertEqual(res_skew["className"], "eb-c ok")
        self.assertEqual(res_skew["textContent"], "MAC BRAIN OK \u00b7 SYNC 0m")

        # Brain ok but sync age > 30m -> warn
        res_old = self._run_fetch_est(dict(base, mac={"brain": "ok", "ts": 1700001600 - 35 * 60}))["ebMac"]
        self.assertEqual(res_old["className"], "eb-c warn")
        self.assertEqual(res_old["ariaLabel"], "WARNING: MAC BRAIN OK \u00b7 SYNC 35m")

        # Brain ok with missing/null/string mac.ts -> MAC BRAIN OK · SYNC -- with warn state (never NaNm / ok)
        for bad_mac in [
            {"brain": "ok"},
            {"brain": "ok", "ts": None},
            {"brain": "ok", "ts": "1700001000"},
            {"brain": "ok", "ts": True},
        ]:
            with self.subTest(bad_mac=bad_mac):
                res = self._run_fetch_est(dict(base, mac=bad_mac))["ebMac"]
                self.assertEqual(res["className"], "eb-c warn")
                self.assertEqual(res["ariaLabel"], "WARNING: MAC BRAIN OK \u00b7 SYNC --")
                self.assertNotIn("NaN", res["innerHTML"])

        # Missing top-level d.ts with brain ok -> MAC BRAIN OK · SYNC -- with warn state
        p_no_ts = dict(base, ts=None, mac={"brain": "ok", "ts": 1700001000})
        res_no_ts = self._run_fetch_est(p_no_ts)["ebMac"]
        self.assertEqual(res_no_ts["className"], "eb-c warn")
        self.assertEqual(res_no_ts["ariaLabel"], "WARNING: MAC BRAIN OK \u00b7 SYNC --")

        # Stale Mac with valid ts -> MAC STALE 10m with warn state
        res_stale = self._run_fetch_est(dict(base, mac={"brain": "stale", "ts": 1700001000}))["ebMac"]
        self.assertEqual(res_stale["className"], "eb-c warn")
        self.assertEqual(res_stale["ariaLabel"], "WARNING: MAC STALE 10m")

        # Stale Mac with missing/invalid ts -> MAC STALE -- with warn state
        for bad_stale in [{"brain": "stale"}, {"brain": "stale", "ts": "bad"}, {}]:
            with self.subTest(bad_stale=bad_stale):
                res = self._run_fetch_est(dict(base, mac=bad_stale))["ebMac"]
                self.assertEqual(res["className"], "eb-c warn")
                self.assertEqual(res["ariaLabel"], "WARNING: MAC STALE --")
                self.assertNotIn("NaN", res["innerHTML"])

        # Null or non-object mac -> MAC -- with warn state
        for non_obj in [None, [], "ok", 123]:
            with self.subTest(non_obj=non_obj):
                res = self._run_fetch_est(dict(base, mac=non_obj))["ebMac"]
                self.assertEqual(res["className"], "eb-c warn")
                self.assertEqual(res["ariaLabel"], "WARNING: MAC --")

    def test_power_tier_display_and_eco_fx_class_toggling(self):
        base = {
            "ts": 1700001600,
            "usb_online": "1",
            "daemons_up": 4,
            "daemons_total": 4,
            "rfdb_bytes": 1048576,
            "alerts_n": 0,
            "uptime_s": 3660,
            "mac": None,
        }
        res_eco = self._run_fetch_est(dict(base, battery_pct=18, battery_status="Discharging", power_tier="eco"))["ebBatt"]
        self.assertEqual(res_eco["className"], "eb-c warn")
        self.assertEqual(res_eco["ariaLabel"], "WARNING: BATT 18% ECO")
        self.assertIn("BATT 18% ECO", res_eco["innerHTML"])

        res_shed_ui = self._run_fetch_est(dict(base, battery_pct=14, battery_status="Discharging", power_tier="shed_ui"))["ebBatt"]
        self.assertEqual(res_shed_ui["className"], "eb-c warn")
        self.assertEqual(res_shed_ui["ariaLabel"], "WARNING: BATT 14% SHED UI")

        res_shed_daem = self._run_fetch_est(dict(base, battery_pct=7, battery_status="Discharging", power_tier="shed_daemons"))["ebBatt"]
        self.assertEqual(res_shed_daem["className"], "eb-c warn")
        self.assertEqual(res_shed_daem["ariaLabel"], "WARNING: BATT 7% SHED")

        res_chg = self._run_fetch_est(dict(base, battery_pct=24, battery_status="Charging", power_tier="normal"))["ebBatt"]
        self.assertEqual(res_chg["className"], "eb-c ok")
        self.assertEqual(res_chg["textContent"], "BATT 24% CHG")
        self.assertEqual(res_chg["ariaLabel"], "OK: BATT 24% CHG")


if __name__ == "__main__":
    unittest.main()
