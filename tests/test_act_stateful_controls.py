#!/usr/bin/env python3
"""Tests for stateful ACT controls driven by live /api/telemetry in deck_server.py and deck/index.html."""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


def _read_index_html():
    with open(INDEX_HTML, "r", encoding="utf-8") as fh:
        return fh.read()


def _extract_act_js(html):
    start = html.index("var ACTS=[")
    end = html.index("function connect(){", start)
    return html[start:end]


def _run_node(script_body):
    proc = subprocess.run(
        ["node", "-e", script_body],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if proc.returncode != 0:
        raise AssertionError(
            "Node test failed (rc=%d):\nSTDOUT:\n%s\nSTDERR:\n%s"
            % (proc.returncode, proc.stdout, proc.stderr)
        )
    return json.loads(proc.stdout.strip())


class TestTelemetryBacklightAndDoActionContract(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_act_stateful_")
        self.token = "act-stateful-token-0123456789abcdef"
        self.actlog_path = os.path.join(self.tmpdir, "actlog.jsonl")
        self.sent_dir = os.path.join(self.tmpdir, "sent")
        os.makedirs(self.sent_dir, exist_ok=True)
        self.bright_path = os.path.join(self.tmpdir, "brightness")
        self.max_bright_path = os.path.join(self.tmpdir, "max_brightness")
        self.gov_path = os.path.join(self.tmpdir, "scaling_governor")

        with open(self.bright_path, "w", encoding="utf-8") as fh:
            fh.write("128\n")
        with open(self.max_bright_path, "w", encoding="utf-8") as fh:
            fh.write("255\n")
        with open(self.gov_path, "w", encoding="utf-8") as fh:
            fh.write("interactive\n")
        with open(os.path.join(self.sent_dir, "guard.state"), "w", encoding="utf-8") as fh:
            fh.write("off 80 1700000000\n")

        self._orig = {
            "AUTH_TOKEN": deck_server.AUTH_TOKEN,
            "ACTLOG_JSONL": deck_server.ACTLOG_JSONL,
            "SENT": deck_server.SENT,
            "BACKLIGHT_BRIGHTNESS_PATH": deck_server.BACKLIGHT_BRIGHTNESS_PATH,
            "BACKLIGHT_MAX_BRIGHTNESS_PATH": deck_server.BACKLIGHT_MAX_BRIGHTNESS_PATH,
            "_TELEMETRY_SNAPSHOT": deck_server._TELEMETRY_SNAPSHOT,
            "_TELEMETRY_LAST_REQUEST_TS": deck_server._TELEMETRY_LAST_REQUEST_TS,
        }
        deck_server.AUTH_TOKEN = self.token
        deck_server.ACTLOG_JSONL = self.actlog_path
        deck_server.SENT = self.sent_dir
        deck_server.BACKLIGHT_BRIGHTNESS_PATH = self.bright_path
        deck_server.BACKLIGHT_MAX_BRIGHTNESS_PATH = self.max_bright_path
        deck_server._TELEMETRY_SNAPSHOT = None
        deck_server._TELEMETRY_LAST_REQUEST_TS = None
        deck_server._ACTLOG_TAILER.reset()

    def tearDown(self):
        for k, v in self._orig.items():
            setattr(deck_server, k, v)
        deck_server._ACTLOG_TAILER.reset()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_empty_telemetry_snapshot_includes_backlight_fields(self):
        snap = deck_server._empty_telemetry_snapshot()
        self.assertIn("brightness", snap)
        self.assertIn("max_brightness", snap)
        self.assertIn("gov", snap)
        self.assertIn("battery", snap)
        self.assertIsNone(snap["brightness"])
        self.assertIsNone(snap["max_brightness"])

    def test_collect_telemetry_once_reads_backlight_gov_and_guard(self):
        orig_rd = deck_server.rd

        def _fake_rd(path, default=None):
            if path == "/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor":
                return orig_rd(self.gov_path, default)
            return orig_rd(path, default)

        with mock.patch.object(deck_server, "rd", side_effect=_fake_rd):
            snap = deck_server.collect_telemetry_once()

        self.assertEqual(snap["gov"], "interactive")
        self.assertEqual(snap["brightness"], 128)
        self.assertEqual(snap["max_brightness"], 255)
        self.assertEqual(snap["battery"].get("guard"), "off")

    def test_collect_telemetry_once_handles_missing_and_invalid_backlight(self):
        # Missing files -> None
        deck_server.BACKLIGHT_BRIGHTNESS_PATH = os.path.join(self.tmpdir, "missing_b")
        deck_server.BACKLIGHT_MAX_BRIGHTNESS_PATH = os.path.join(self.tmpdir, "missing_mb")
        snap_missing = deck_server.collect_telemetry_once()
        self.assertIsNone(snap_missing["brightness"])
        self.assertIsNone(snap_missing["max_brightness"])

        # Invalid/negative/zero max_brightness -> None
        with open(self.bright_path, "w", encoding="utf-8") as fh:
            fh.write("-5\n")
        with open(self.max_bright_path, "w", encoding="utf-8") as fh:
            fh.write("0\n")
        deck_server.BACKLIGHT_BRIGHTNESS_PATH = self.bright_path
        deck_server.BACKLIGHT_MAX_BRIGHTNESS_PATH = self.max_bright_path
        snap_bad = deck_server.collect_telemetry_once()
        self.assertIsNone(snap_bad["brightness"])
        self.assertIsNone(snap_bad["max_brightness"])

    def test_do_action_rejects_missing_or_invalid_values_explicitly(self):
        for payload in (
            {"action": "governor"},
            {"action": "governor", "value": None},
            {"action": "governor", "value": "schedutil"},
            {"action": "brightness"},
            {"action": "brightness", "value": None},
            {"action": "brightness", "value": ""},
            {"action": "brightness", "value": "abc"},
            {"action": "brightness", "value": True},
            {"action": "guard_toggle"},
            {"action": "guard_toggle", "value": None},
            {"action": "guard_toggle", "value": ""},
            {"action": "guard_toggle", "value": "toggle"},
            {"action": "guard_toggle", "value": True},
        ):
            with self.subTest(payload=payload):
                res = deck_server.do_action(payload, auth_token=self.token)
                self.assertEqual(res, {"ok": False, "err": "missing_or_invalid_value"})

    def test_http_api_telemetry_action_and_actlog_receipts(self):
        orig_rd = deck_server.rd

        def _fake_rd(path, default=None):
            if path == "/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor":
                return orig_rd(self.gov_path, default)
            return orig_rd(path, default)

        with mock.patch.object(deck_server, "rd", side_effect=_fake_rd):
            deck_server.collect_telemetry_once()

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()

        def _get(path):
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}{path}",
                headers={"Authorization": f"Bearer {self.token}"},
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                return json.loads(resp.read().decode("utf-8"))

        def _post(path, payload):
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}{path}",
                data=json.dumps(payload).encode("utf-8"),
                method="POST",
                headers={
                    "Authorization": f"Bearer {self.token}",
                    "Content-Type": "application/json",
                },
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                return json.loads(resp.read().decode("utf-8"))

        try:
            telem0 = _get("/api/telemetry")
            self.assertEqual(telem0["gov"], "interactive")
            self.assertEqual(telem0["brightness"], 128)
            self.assertEqual(telem0["max_brightness"], 255)
            self.assertEqual(telem0["battery"]["guard"], "off")

            with mock.patch.object(deck_server.glob, "glob", return_value=[self.gov_path]):
                res_gov = _post("/api/action", {"action": "governor", "value": "performance"})
            self.assertTrue(res_gov["ok"])
            self.assertEqual(res_gov["msg"], "governor -> performance")

            res_bri = _post("/api/action", {"action": "brightness", "value": 179})
            self.assertTrue(res_bri["ok"])
            self.assertEqual(res_bri["v"], 179)
            self.assertEqual(res_bri["msg"], "brightness -> 179/255")

            # Cached telemetry reflects updates immediately without waiting for telemetry_loop
            telem1 = _get("/api/telemetry")
            self.assertEqual(telem1["gov"], "performance")
            self.assertEqual(telem1["brightness"], 179)
            self.assertEqual(telem1["max_brightness"], 255)

            # Verify actlog.jsonl recorded explicit params.value and result.msg
            rows = _get("/api/actlog")
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["action"], "governor")
            self.assertEqual(rows[0]["params"].get("value"), "performance")
            self.assertEqual(rows[0]["result"].get("msg"), "governor -> performance")
            self.assertEqual(rows[1]["action"], "brightness")
            self.assertEqual(rows[1]["params"].get("value"), "179")
            self.assertEqual(rows[1]["result"].get("msg"), "brightness -> 179/255")
        finally:
            httpd.shutdown()
            httpd.server_close()


class TestActFrontendTelemetryControls(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = _read_index_html()
        cls.act_js = _extract_act_js(cls.html)

    def test_es5_syntax_and_acorn_gate(self):
        es6_patterns = [
            (r"\blet\s+", "let declaration"),
            (r"\bconst\s+", "const declaration"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
            (r"\basync\b", "async keyword"),
            (r"\bawait\b", "await keyword"),
            (r"\bNumber\.isFinite\b", "Number.isFinite"),
        ]
        for pattern, label in es6_patterns:
            self.assertIsNone(
                re.search(pattern, self.act_js),
                "Non-ES5 construct (%s) found in ACT JS block" % label,
            )

        acorn_bin = shutil.which("acorn")
        if acorn_bin:
            proc = subprocess.run(
                [acorn_bin, "--ecma5", "--silent"],
                input=self.act_js,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(proc.returncode, 0, "acorn --ecma5 failed: %s" % proc.stderr)

    def test_compute_values_badges_prefetch_double_tap_and_tab_scoping(self):
        harness = r"""
var _elements = {};
function makeEl(id) {
  var attrs = {};
  var classes = {};
  var _inner = "";
  var _text = "";
  var el = {
    id: id,
    style: {},
    childNodes: [],
    scrollLeft: 0,
    scrollWidth: 0,
    clientWidth: 0,
    offsetLeft: 0,
    offsetWidth: 0,
    className: "",
    get innerHTML() { return _inner; },
    set innerHTML(v) {
      _inner = String(v);
      _text = _inner.replace(/<[^>]*>/g, "");
      el.childNodes = [];
      var reBtn = /data-a="([^"]+)"[^>]*data-label="([^"]+)"/g;
      var m;
      while ((m = reBtn.exec(_inner)) !== null) {
        var btn = makeEl("btn_" + m[1]);
        btn.setAttribute("data-a", m[1]);
        btn.setAttribute("data-label", m[2]);
        btn.textContent = m[2];
        el.childNodes.push(btn);
      }
      var reSt = /data-act-state="([^"]+)"[^>]*>([^<]*)</g;
      while ((m = reSt.exec(_inner)) !== null) {
        var st = makeEl("st_" + m[1]);
        st.setAttribute("data-act-state", m[1]);
        st.textContent = m[2];
        el.childNodes.push(st);
      }
    },
    get textContent() { return _text; },
    set textContent(v) { _text = String(v); },
    setAttribute: function(k, v) { attrs[k] = String(v); },
    getAttribute: function(k) { return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; },
    removeAttribute: function(k) { delete attrs[k]; },
    classList: {
      add: function(c) { classes[c] = true; },
      remove: function(c) { delete classes[c]; },
      contains: function(c) { return !!classes[c]; }
    },
    querySelector: function(sel) {
      var mA = sel.match(/\[data-a="([^"]+)"\]/);
      if (mA) return _elements["btn_" + mA[1]] || null;
      var mS = sel.match(/\[data-act-state="([^"]+)"\]/);
      if (mS) return _elements["st_" + mS[1]] || null;
      return null;
    }
  };
  _elements[id] = el;
  return el;
}
function $(id) { return _elements[id] || null; }
makeEl("actGrid");
makeEl("btnExport");
makeEl("toast");
makeEl("tabs");
makeEl("fStats");

var document = {
  hidden: false,
  querySelectorAll: function() { return []; }
};
var _LAST_FETCH = {};
function _isStale(k, ms) { return !_LAST_FETCH[k] || (Date.now() - _LAST_FETCH[k] >= ms); }
var VIEW = "hud";
var HISTS_MINS = 1440;
var PRES_HEAT = {};
var F = {};
var FNEXT = Date.now();
var M = null;
var NOW = Date.now();
var t0 = 0;
var seen = {};
function esc(s) { return String(s); }
function renderActiveView() {}
function drawACTLog() { actLogCalls++; }
function loadExports() {}
function drawVault() {}
function loadField() {}
function loadPres() {}
function drawPresLedger() {}
function loadGraph() {}
function drawSigLab() {}
function fetchEST() { otherCalls.push("est"); }
function fetchINS() { otherCalls.push("ins"); }
function fm() { otherCalls.push("fm"); }
function fetchHist() { otherCalls.push("hist"); }
function drawHeat() { otherCalls.push("heat"); }
function drawFP() { otherCalls.push("fp"); }
function drawLTETruth() { otherCalls.push("lteTruth"); }
function fetchPresenceHeat() { otherCalls.push("presHeat"); }
function drawFPProv() { otherCalls.push("fpProv"); }

var actLogCalls = 0;
var otherCalls = [];
var fetchCalls = [];
var fetchResolvers = [];

function fetch(url, opts) {
  var body = opts && opts.body ? JSON.parse(opts.body) : null;
  fetchCalls.push({ url: url, method: (opts && opts.method) || "GET", body: body });
  return new Promise(function(resolve, reject) {
    fetchResolvers.push({ url: url, resolve: resolve, reject: reject });
  });
}
function respondNext(status, body) {
  var r = fetchResolvers.shift();
  r.resolve({
    ok: status >= 200 && status < 300,
    status: status,
    json: function() { return Promise.resolve(body); }
  });
}
function tick() {
  return new Promise(function(resolve) { setTimeout(resolve, 0); });
}
""" + "\n" + self.act_js + r"""

(function() {
  var out = {};
  renderActs();

  // 1. Check computeActValue edge cases
  out.compute = {
    gov_ps: computeActValue("governor", { gov: "powersave" }),
    gov_int: computeActValue("governor", { gov: "interactive" }),
    gov_perf: computeActValue("governor", { gov: "performance" }),
    gov_unk: computeActValue("governor", { gov: null }),
    bri_step: computeActValue("brightness", { brightness: 128, max_brightness: 255 }),
    bri_cap: computeActValue("brightness", { brightness: 230, max_brightness: 255 }),
    bri_wrap: computeActValue("brightness", { brightness: 255, max_brightness: 255 }),
    bri_custom: computeActValue("brightness", { brightness: 100, max_brightness: 200 }),
    bri_missing: computeActValue("brightness", { brightness: null, max_brightness: 255 }),
    grd_charging: computeActValue("guard_toggle", { battery: { guard: "charging" } }),
    grd_paused: computeActValue("guard_toggle", { battery: { guard: "paused" } }),
    grd_off: computeActValue("guard_toggle", { battery: { guard: "off" } }),
    grd_standby: computeActValue("guard_toggle", { battery: { guard: "standby" } })
  };

  // 2. Non-ACT tabs must NOT call /api/telemetry
  var nonActTabs = ["hud", "wifi", "lte", "alr", "fx", "field", "pres", "graph"];
  for (var i = 0; i < nonActTabs.length; i++) {
    refreshStaleEndpoints(nonActTabs[i]);
  }
  out.nonActTelemetryCalls = fetchCalls.filter(function(c) { return c.url === "/api/telemetry"; }).length;

  // 3. Tapping governor BEFORE initial telemetry loads must pre-fetch /api/telemetry,
  //    block double-taps while in-flight, POST computed value, and refresh telemetry before unlocking.
  act("governor", "GOVERNOR CYCLE");
  // Attempt duplicate tap while pre-fetch is in flight
  act("governor", "GOVERNOR CYCLE");
  out.busyDuringPrefetch = {
    inflight: !!ACT_INFLIGHT.governor,
    ariaDisabled: $("btn_governor").getAttribute("aria-disabled"),
    fetchCount: fetchCalls.length,
    firstUrl: fetchCalls[0].url
  };

  // Resolve pre-fetch telemetry
  respondNext(200, { gov: "interactive", brightness: 128, max_brightness: 255, battery: { guard: "paused" } });
  tick().then(function() {
    out.badgesAfterPrefetch = {
      gov: $("st_governor").textContent,
      bri: $("st_brightness").textContent,
      grd: $("st_guard_toggle").textContent
    };
    out.actionPost = fetchCalls[1];
    // Duplicate tap while action POST is in flight must be ignored
    act("governor", "GOVERNOR CYCLE");
    out.fetchCountDuringPost = fetchCalls.length;

    // Resolve POST /api/action
    respondNext(200, { ok: true, gov: "performance", msg: "governor -> performance" });
    return tick();
  }).then(function() {
    // Still busy while post-action telemetry refresh is in flight!
    out.busyDuringRefresh = {
      inflight: !!ACT_INFLIGHT.governor,
      ariaDisabled: $("btn_governor").getAttribute("aria-disabled"),
      toast: $("toast").textContent,
      refreshUrl: fetchCalls[2] ? fetchCalls[2].url : null
    };
    act("governor", "GOVERNOR CYCLE");
    out.fetchCountDuringRefresh = fetchCalls.length;

    // Resolve post-action telemetry refresh
    respondNext(200, { gov: "performance", brightness: 128, max_brightness: 255, battery: { guard: "paused" } });
    return tick();
  }).then(function() {
    out.afterRefresh = {
      inflight: !!ACT_INFLIGHT.governor,
      ariaDisabled: $("btn_governor").getAttribute("aria-disabled"),
      govBadge: $("st_governor").textContent
    };

    // 4. Tap brightness and guard_toggle using fresh cached telemetry (no extra pre-fetch)
    act("brightness", "BRIGHTNESS +");
    act("guard_toggle", "BATTERY GUARD");
    return tick();
  }).then(function() {
    out.briPost = fetchCalls[3];
    out.grdPost = fetchCalls[4];
    respondNext(200, { ok: true, v: 179, msg: "brightness -> 179/255" });
    respondNext(200, { ok: true, msg: "guard OFF" });
    return tick();
  }).then(function() {
    respondNext(200, { gov: "performance", brightness: 179, max_brightness: 255, battery: { guard: "off" } });
    respondNext(200, { gov: "performance", brightness: 179, max_brightness: 255, battery: { guard: "off" } });
    return tick();
  }).then(function() {
    out.finalBadges = {
      gov: $("st_governor").textContent,
      bri: $("st_brightness").textContent,
      grd: $("st_guard_toggle").textContent
    };
    process.stdout.write(JSON.stringify(out));
  });
})();
"""
        res = _run_node(harness)

        c = res["compute"]
        self.assertEqual(c["gov_ps"], "interactive")
        self.assertEqual(c["gov_int"], "performance")
        self.assertEqual(c["gov_perf"], "powersave")
        self.assertEqual(c["gov_unk"], "powersave")
        self.assertEqual(c["bri_step"], 179)
        self.assertEqual(c["bri_cap"], 255)
        self.assertEqual(c["bri_wrap"], 26)
        self.assertEqual(c["bri_custom"], 140)
        self.assertEqual(c["bri_missing"], 128)
        self.assertEqual(c["grd_charging"], "off")
        self.assertEqual(c["grd_paused"], "off")
        self.assertEqual(c["grd_off"], "on")
        self.assertEqual(c["grd_standby"], "on")

        self.assertEqual(res["nonActTelemetryCalls"], 0)

        self.assertTrue(res["busyDuringPrefetch"]["inflight"])
        self.assertEqual(res["busyDuringPrefetch"]["ariaDisabled"], "true")
        self.assertEqual(res["busyDuringPrefetch"]["fetchCount"], 1)
        self.assertEqual(res["busyDuringPrefetch"]["firstUrl"], "/api/telemetry")

        self.assertEqual(res["badgesAfterPrefetch"]["gov"], "INTERACTIVE")
        self.assertEqual(res["badgesAfterPrefetch"]["bri"], "128/255 (50%)")
        self.assertEqual(res["badgesAfterPrefetch"]["grd"], "PAUSED")

        self.assertEqual(res["actionPost"]["url"], "/api/action")
        self.assertEqual(res["actionPost"]["body"], {"action": "governor", "value": "performance"})
        self.assertEqual(res["fetchCountDuringPost"], 2)

        self.assertTrue(res["busyDuringRefresh"]["inflight"])
        self.assertEqual(res["busyDuringRefresh"]["ariaDisabled"], "true")
        self.assertEqual(res["busyDuringRefresh"]["toast"], "GOVERNOR CYCLE: governor -> performance")
        self.assertEqual(res["busyDuringRefresh"]["refreshUrl"], "/api/telemetry")
        self.assertEqual(res["fetchCountDuringRefresh"], 3)

        self.assertFalse(res["afterRefresh"]["inflight"])
        self.assertIsNone(res["afterRefresh"]["ariaDisabled"])
        self.assertEqual(res["afterRefresh"]["govBadge"], "PERFORMANCE")

        self.assertEqual(res["briPost"]["body"], {"action": "brightness", "value": 179})
        self.assertEqual(res["grdPost"]["body"], {"action": "guard_toggle", "value": "off"})

        self.assertEqual(res["finalBadges"]["gov"], "PERFORMANCE")
        self.assertEqual(res["finalBadges"]["bri"], "179/255 (70%)")
        self.assertEqual(res["finalBadges"]["grd"], "OFF")


if __name__ == "__main__":
    unittest.main()
