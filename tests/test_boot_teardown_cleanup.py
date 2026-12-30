"""Regression tests for full boot splash resource cleanup in stopAnim()."""

import functools
import json
import os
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


def _extract_boot_iife(html):
    start_marker = "var BOOT_RAF=0;"
    end_marker = "// ================= W3 PRESENCE ================="
    start = html.index(start_marker)
    end = html.index(end_marker, start)
    return html[start:end].strip()


class TestBootTeardownCleanupStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()

    def test_stop_anim_cleans_up_canvas_listeners_feed_and_timers(self):
        stop_anim_body = _extract_function_body(self.html, "function stopAnim()")
        done_body = _extract_function_body(self.html, "function done()")
        keydown_body = _extract_function_body(self.html, "function onBootKeydown(ev)")
        load_data_body = _extract_function_body(self.html, "function loadBootData(d)")
        count_up_body = _extract_function_body(self.html, "function countUp(el,target,suffix)")

        # Named keydown listener registered and removed
        self.assertIn('document.addEventListener("keydown",onBootKeydown)', self.html)
        self.assertIn('document.removeEventListener("keydown",onBootKeydown)', stop_anim_body)
        self.assertIn("eb.onclick=null", stop_anim_body)

        # Global bootFeed cleared in stopAnim
        self.assertIn("window.bootFeed=null", stop_anim_body)

        # Canvas zeroed in stopAnim, NOT in done (440ms morph still renders)
        self.assertIn("cv.width=0", stop_anim_body)
        self.assertIn("cv.height=0", stop_anim_body)
        self.assertNotIn("cv.width=0", done_body)
        self.assertNotIn("cv.height=0", done_body)

        # All boot timers cleared in stopAnim
        for timer_name in (
            "resizeTimer",
            "morphTimer",
            "stage2Timer",
            "armTimer",
            "wvTimer",
            "cascadeTimers",
        ):
            self.assertIn(timer_name, stop_anim_body, f"{timer_name} must be cleared in stopAnim")

        # Late /api/stage2 fetch resolution guarded with !exiting
        iife = _extract_boot_iife(self.html)
        self.assertIn("if(!bootLoaded&&!exiting)loadBootData(d)", iife)
        self.assertIn('if(typeof exiting!=="undefined"&&exiting)return;', load_data_body)
        self.assertIn("if(exiting)return;", count_up_body)

        # Strict Chrome 56 ES5 compliance
        for name, body in (
            ("stopAnim", stop_anim_body),
            ("done", done_body),
            ("onBootKeydown", keydown_body),
            ("loadBootData", load_data_body),
            ("countUp", count_up_body),
        ):
            self.assertNotRegex(body, r"\b(?:let|const)\s+", f"ES6 declaration in {name}")
            self.assertNotIn("=>", body, f"Arrow function in {name}")
            self.assertNotIn("`", body, f"Template literal in {name}")

    def test_boot_iife_parses_as_strict_es5_with_acorn(self):
        acorn_bin = shutil.which("acorn") or "/opt/npm-tools/node_modules/.bin/acorn"
        if not os.path.exists(acorn_bin):
            self.skipTest("acorn is not installed")
        iife = _extract_boot_iife(self.html)
        proc = subprocess.run(
            [acorn_bin, "--ecma5", "--silent"],
            input=iife,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"acorn --ecma5 failed: {proc.stderr}")

    def test_auth_input_and_boot_keydown_guards_static_and_es5(self):
        auth_body = _extract_function_body(
            self.html, "window.showDeckAuthPrompt=function(reasonMsg)"
        )
        keydown_body = _extract_function_body(self.html, "function onBootKeydown(ev)")

        # Auth input Enter handler stops propagation and prevents default before submit()
        self.assertIn('ev.key==="Enter"||ev.keyCode===13', auth_body)
        self.assertIn("ev.preventDefault()", auth_body)
        self.assertIn("ev.stopPropagation()", auth_body)
        self.assertLess(
            auth_body.index("ev.stopPropagation()"),
            auth_body.index("submit();}}"),
            "ev.stopPropagation() must run before submit()",
        )

        # onBootKeydown guards against defaultPrevented, #deckAuthOverlay, and editable focus
        self.assertIn("ev.defaultPrevented", keydown_body)
        self.assertIn('getElementById("deckAuthOverlay")', keydown_body)
        self.assertIn('typeof isEditableTarget==="function"', keydown_body)
        self.assertIn('"INPUT"', keydown_body)
        self.assertIn('"TEXTAREA"', keydown_body)
        self.assertIn('"SELECT"', keydown_body)
        self.assertIn("document.activeElement", keydown_body)

        # Strict Chrome 56 ES5 compliance on showDeckAuthPrompt and onBootKeydown
        for name, body in (
            ("showDeckAuthPrompt", auth_body),
            ("onBootKeydown", keydown_body),
        ):
            self.assertNotRegex(body, r"\b(?:let|const)\s+", f"ES6 declaration in {name}")
            self.assertNotIn("=>", body, f"Arrow function in {name}")
            self.assertNotIn("`", body, f"Template literal in {name}")

        acorn_bin = shutil.which("acorn") or "/opt/npm-tools/node_modules/.bin/acorn"
        if os.path.exists(acorn_bin):
            wrapped = f"(function(reasonMsg){auth_body});"
            proc = subprocess.run(
                [acorn_bin, "--ecma5", "--silent"],
                input=wrapped,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"acorn --ecma5 failed on showDeckAuthPrompt: {proc.stderr}",
            )


@unittest.skipIf(NODE_BIN is None, "node is not installed")
class TestBootTeardownCleanupNode(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.boot_iife = _extract_boot_iife(fh.read())

    def _run_node_scenario(self, scenario):
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const payload = JSON.parse(fs.readFileSync(0, "utf8"));
const code = payload.code;
const scenario = payload.scenario;

function makeClassTracker(initial) {
  let cls = initial || "";
  let mutations = 0;
  return {
    get value() { return cls; },
    set value(v) { cls = String(v); mutations++; },
    get mutations() { return mutations; },
    resetMutations() { mutations = 0; }
  };
}

function makeEl(id, extra) {
  const ct = makeClassTracker("");
  let textVal = "";
  let textMutations = 0;
  let htmlVal = "";
  let htmlMutations = 0;
  const listeners = {};
  const el = Object.assign({
    id: id,
    parentNode: null,
    style: {},
    clientWidth: 1920,
    clientHeight: 1200,
    offsetWidth: 1920,
    offsetHeight: 1200,
    offsetTop: 0,
    offsetParent: null,
    onclick: null,
    get className() { return ct.value; },
    set className(v) { ct.value = v; },
    get _classMutations() { return ct.mutations; },
    _resetMutations() { ct.resetMutations(); textMutations = 0; htmlMutations = 0; },
    get textContent() { return textVal; },
    set textContent(v) { textVal = String(v); textMutations++; },
    get _textMutations() { return textMutations; },
    get innerHTML() { return htmlVal; },
    set innerHTML(v) { htmlVal = String(v); htmlMutations++; },
    get _htmlMutations() { return htmlMutations; },
    getBoundingClientRect() { return { left: 0, top: 0, right: 1920, bottom: 1200, width: 1920, height: 1200 }; },
    addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
    removeEventListener(type, fn) {
      if (!listeners[type]) return;
      listeners[type] = listeners[type].filter(f => f !== fn);
    },
    _listeners: listeners,
    querySelector() { return null; },
    querySelectorAll() { return []; },
    removeChild(child) { if (child) child.parentNode = null; },
    pause() {},
    removeAttribute() {},
    load() {}
  }, extra || {});
  return el;
}

const root = { removeChild(c) { if (c) c.parentNode = null; } };
const bz = makeEl("bootz", { parentNode: root });
const bi = makeEl("booti", { parentNode: bz });
const bm = makeEl("bootMsg", { parentNode: bz });
const eb = makeEl("enterB", { parentNode: bz });
const clk = makeEl("bootClk", { parentNode: bz });
const bv = makeEl("bootVid", { parentNode: bz });
const cv = makeEl("bootCanvas", {
  parentNode: bz,
  width: 1920,
  height: 1200,
  getContext() {
    return {
      setTransform() {}, clearRect() {}, fillRect() {}, strokeRect() {},
      beginPath() {}, moveTo() {}, lineTo() {}, closePath() {}, stroke() {}, fill() {},
      save() {}, restore() {}, rect() {}, clip() {}, fillText() {},
      measureText(t) { return { width: String(t).length * 6 }; },
      fillStyle: "", strokeStyle: "", lineWidth: 1, font: "", textAlign: "left"
    };
  }
});

const bays = [];
for (let i = 0; i < 6; i++) {
  const stEl = makeEl("st_" + i);
  const bay = makeEl("bay_" + i, {
    querySelector(sel) { return sel === ".bb-st" ? stEl : null; },
    _stEl: stEl
  });
  bays.push(bay);
}
const bootMods = makeEl("bootMods", {
  parentNode: bz,
  querySelectorAll(sel) { return sel === ".bb-bay" ? bays : []; }
});

const elems = {
  bootz: bz, booti: bi, bootMsg: bm, enterB: eb, bootCanvas: cv,
  bootClk: clk, bootVid: bv, bootMods: bootMods
};

let now = 1000;
let nextTimerId = 1;
const timers = new Map();
let nextRafId = 1;
const rafs = new Map();
const docListeners = {};
const winListeners = {};
let pendingStage2Resolve = null;

function setTimeoutStub(fn, ms) {
  const id = nextTimerId++;
  timers.set(id, { id, fn, at: now + (ms || 0), ms: ms || 0 });
  return id;
}
function clearTimeoutStub(id) {
  timers.delete(id);
}
function runTimersUntil(targetNow) {
  while (true) {
    let next = null;
    for (const t of timers.values()) {
      if (t.at <= targetNow && (!next || t.at < next.at || (t.at === next.at && t.id < next.id))) {
        next = t;
      }
    }
    if (!next) break;
    timers.delete(next.id);
    now = next.at;
    next.fn();
  }
  now = targetNow;
}

const sandbox = {
  Date: { now: () => now },
  Math: Math,
  Float32Array: Float32Array,
  Array: Array,
  Error: Error,
  parseFloat: parseFloat,
  isFinite: isFinite,
  SND: false,
  M: null,
  HUD_SCOPE_PLOT: { W: 1920, H: 400, pL: 64, pR: 1856, baseNear: 360, baseFar: 120, peakH: 200, pIn: 84 },
  SPEC_PROJ: {
    BANDS: [
      { label: "LTE", compactLabel: "LTE", tinyLabel: "L" },
      { label: "2.4G", compactLabel: "2.4", tinyLabel: "2" },
      { label: "5G", compactLabel: "5G", tinyLabel: "5" }
    ],
    mapBin: () => 40,
    bandForBin: () => ({ divStart: 0, divEnd: 120 }),
    binToMhz: () => 2437,
    calloutTag: (l) => l
  },
  isValidSig: (v) => typeof v === "number" && isFinite(v),
  bandOf: () => "B2",
  bandFreq: () => ({ dl: "1960" }),
  setView: () => {},
  $: (id) => elems[id] || null,
  setTimeout: setTimeoutStub,
  clearTimeout: clearTimeoutStub,
  requestAnimationFrame: (fn) => { const id = nextRafId++; rafs.set(id, fn); return id; },
  cancelAnimationFrame: (id) => { rafs.delete(id); },
  navigator: {
    userAgent: scenario === "webview"
      ? "Mozilla/5.0 (Linux; Android 11; wv) Chrome/56.0.2924.87"
      : "Mozilla/5.0 (X11; Linux x86_64) Chrome/120.0.0.0"
  },
  document: {
    addEventListener(type, fn) { (docListeners[type] = docListeners[type] || []).push(fn); },
    removeEventListener(type, fn) {
      if (!docListeners[type]) return;
      docListeners[type] = docListeners[type].filter(f => f !== fn);
    }
  },
  window: {
    innerWidth: 1920,
    innerHeight: 1200,
    addEventListener(type, fn) { (winListeners[type] = winListeners[type] || []).push(fn); },
    removeEventListener(type, fn) {
      if (!winListeners[type]) return;
      winListeners[type] = winListeners[type].filter(f => f !== fn);
    }
  },
  fetch(url) {
    if (scenario === "late_stage2") {
      return new Promise((resolve) => {
        pendingStage2Resolve = () => resolve({
          ok: true,
          json: () => Promise.resolve({
            state: { wifi: "LIVE", lte: "LIVE", wifi_networks: 12 },
            wifi: [{ mhz: 2437, rssi: -52, ssid: "LATE_AP" }]
          })
        });
      });
    }
    return Promise.resolve({
      ok: true,
      json: () => Promise.resolve({
        state: { wifi: "LIVE", lte: "LIVE", wifi_networks: 5 },
        wifi: [{ mhz: 2437, rssi: -55, ssid: "TEST_AP" }]
      })
    });
  }
};

vm.runInNewContext(code, sandbox);

(async () => {
  const initialCanvas = { width: cv.width, height: cv.height };
  const initialKeydownCount = (docListeners.keydown || []).length;
  const initialHasBootFeed = typeof sandbox.window.bootFeed === "function";

  let morphCanvas = null;

  if (scenario === "click") {
    eb.onclick();
    morphCanvas = { width: cv.width, height: cv.height };
    runTimersUntil(now + 440);
  } else if (scenario === "keydown") {
    (docListeners.keydown || []).slice().forEach(fn => fn({ key: "Enter", keyCode: 13 }));
    morphCanvas = { width: cv.width, height: cv.height };
    runTimersUntil(now + 440);
  } else if (scenario === "webview") {
    runTimersUntil(now + 3600);
    morphCanvas = { width: cv.width, height: cv.height };
    runTimersUntil(now + 440);
  } else if (scenario === "late_stage2") {
    // Let 250ms stage2 fetch kick off, then exit before fetch resolves
    runTimersUntil(now + 260);
    eb.onclick();
    morphCanvas = { width: cv.width, height: cv.height };
    runTimersUntil(now + 440);
  } else if (scenario === "cascade_early_exit") {
    // Trigger bootFeed to schedule bus cascade timers, then exit immediately
    sandbox.window.bootFeed({
      state: { wifi: "LIVE", lte: "LIVE", ble: "LIVE", gnss: "OK", rtl_sdr: "LIVE", sdcard: "OK", wifi_networks: 9 },
      wifi: [{ mhz: 2437, rssi: -50, ssid: "CASCADE_AP" }]
    });
    runTimersUntil(now + 60);
    eb.onclick();
    morphCanvas = { width: cv.width, height: cv.height };
    runTimersUntil(now + 440);
  }

  const afterStop = {
    canvasWidth: cv.width,
    canvasHeight: cv.height,
    bootFeed: sandbox.window.bootFeed,
    ebOnclick: eb.onclick,
    keydownCount: (docListeners.keydown || []).length,
    winResizeCount: (winListeners.resize || []).length,
    winLoadCount: (winListeners.load || []).length,
    bzScrollCount: (bz._listeners.scroll || []).length,
    pendingTimers: timers.size,
    pendingRafs: rafs.size,
    bzDetached: bz.parentNode === null
  };

  // Reset mutation counters on detached nodes and flush 15s + late fetch
  bm._resetMutations();
  eb._resetMutations();
  bays.forEach(b => { b._resetMutations(); b._stEl._resetMutations(); });

  if (pendingStage2Resolve) {
    pendingStage2Resolve();
    await new Promise(r => setImmediate(r));
    await new Promise(r => setImmediate(r));
  }
  runTimersUntil(now + 15000);

  const postFlush = {
    bmTextMutations: bm._textMutations,
    ebClassMutations: eb._classMutations,
    bayClassMutations: bays.reduce((a, b) => a + b._classMutations, 0),
    bayStHtmlMutations: bays.reduce((a, b) => a + b._stEl._htmlMutations, 0),
    pendingTimers: timers.size,
    canvasWidth: cv.width,
    canvasHeight: cv.height
  };

  console.log(JSON.stringify({
    initialCanvas,
    initialKeydownCount,
    initialHasBootFeed,
    morphCanvas,
    afterStop,
    postFlush
  }));
})();
"""
        proc = subprocess.run(
            [NODE_BIN, "-e", harness],
            input=json.dumps({"code": self.boot_iife, "scenario": scenario}),
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Node scenario '{scenario}' failed: {proc.stderr}\n{proc.stdout}",
        )
        return json.loads(proc.stdout.strip())

    def test_all_exit_paths_release_resources_and_prevent_post_exit_mutations(self):
        for scenario in ("click", "keydown", "webview", "late_stage2", "cascade_early_exit"):
            with self.subTest(scenario=scenario):
                res = self._run_node_scenario(scenario)
                self.assertEqual(res["initialCanvas"], {"width": 1920, "height": 1200})
                self.assertEqual(res["initialKeydownCount"], 1)
                self.assertTrue(res["initialHasBootFeed"])

                # During 440ms morph, canvas must remain non-zero so morph renders
                self.assertEqual(res["morphCanvas"], {"width": 1920, "height": 1200})

                after = res["afterStop"]
                self.assertTrue(after["bzDetached"])
                self.assertEqual(after["canvasWidth"], 0)
                self.assertEqual(after["canvasHeight"], 0)
                self.assertIsNone(after["bootFeed"])
                self.assertIsNone(after["ebOnclick"])
                self.assertEqual(after["keydownCount"], 0)
                self.assertEqual(after["winResizeCount"], 0)
                self.assertEqual(after["winLoadCount"], 0)
                self.assertEqual(after["bzScrollCount"], 0)
                self.assertEqual(after["pendingTimers"], 0)
                self.assertEqual(after["pendingRafs"], 0)

                post = res["postFlush"]
                self.assertEqual(post["bmTextMutations"], 0)
                self.assertEqual(post["ebClassMutations"], 0)
                self.assertEqual(post["bayClassMutations"], 0)
                self.assertEqual(post["bayStHtmlMutations"], 0)
                self.assertEqual(post["pendingTimers"], 0)
                self.assertEqual(post["canvasWidth"], 0)
                self.assertEqual(post["canvasHeight"], 0)

    def test_boot_keydown_guards_in_node_vm(self):
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const payload = JSON.parse(fs.readFileSync(0, "utf8"));

function runCase(cfg) {
  let bzParent = { removeChild(c) { if (c) c.parentNode = null; } };
  let bzClass = "";
  const bz = {
    id: "bootz",
    parentNode: bzParent,
    style: {},
    get className() { return bzClass; },
    set className(v) { bzClass = String(v); },
    addEventListener() {},
    removeEventListener() {}
  };
  const cv = {
    id: "bootCanvas",
    parentNode: bz,
    width: 1920,
    height: 1200,
    getBoundingClientRect() { return { left: 0, top: 0, width: 1920, height: 1200 }; },
    getContext() {
      return {
        setTransform() {}, clearRect() {}, fillRect() {}, strokeRect() {},
        beginPath() {}, moveTo() {}, lineTo() {}, closePath() {}, stroke() {}, fill() {},
        save() {}, restore() {}, rect() {}, clip() {}, fillText() {},
        measureText(t) { return { width: String(t).length * 6 }; },
        fillStyle: "", strokeStyle: "", lineWidth: 1, font: "", textAlign: "left"
      };
    }
  };
  const elems = { bootz: bz, bootCanvas: cv };
  const docListeners = {};
  let isEditableCalls = 0;
  const sandbox = {
    Date: { now: () => 1000 },
    Math, Float32Array, Array, Error, parseFloat, isFinite,
    SND: false, M: null,
    HUD_SCOPE_PLOT: { W: 1920, H: 400, pL: 64, pR: 1856, baseNear: 360, baseFar: 120, peakH: 200, pIn: 84 },
    SPEC_PROJ: {
      BANDS: [{ label: "LTE", compactLabel: "LTE", tinyLabel: "L" }],
      mapBin: () => 40, bandForBin: () => ({ divStart: 0, divEnd: 120 }),
      binToMhz: () => 2437, calloutTag: (l) => l
    },
    isValidSig: (v) => typeof v === "number" && isFinite(v),
    bandOf: () => "B2",
    bandFreq: () => ({ dl: "1960" }),
    setView: () => {},
    $: (id) => elems[id] || null,
    setTimeout: () => 1,
    clearTimeout: () => {},
    requestAnimationFrame: () => 1,
    cancelAnimationFrame: () => {},
    navigator: { userAgent: "Mozilla/5.0 (X11; Linux x86_64) Chrome/120.0.0.0" },
    document: {
      activeElement: cfg.activeElement || null,
      getElementById(id) {
        if (id === "deckAuthOverlay" && cfg.hasAuthOverlay) return { id: "deckAuthOverlay" };
        return elems[id] || null;
      },
      addEventListener(type, fn) { (docListeners[type] = docListeners[type] || []).push(fn); },
      removeEventListener(type, fn) {
        if (!docListeners[type]) return;
        docListeners[type] = docListeners[type].filter(f => f !== fn);
      }
    },
    window: {
      innerWidth: 1920, innerHeight: 1200,
      addEventListener() {}, removeEventListener() {}
    },
    fetch: () => Promise.resolve({ ok: true, json: () => Promise.resolve({}) })
  };
  if (cfg.defineIsEditableTarget) {
    sandbox.isEditableTarget = function(el) {
      isEditableCalls++;
      return !!(el && el.customEditable);
    };
  }
  vm.runInNewContext(payload.code, sandbox);
  (docListeners.keydown || []).slice().forEach(fn => fn(cfg.event));
  return { morphed: bzClass === "morph", isEditableCalls };
}

const results = {
  defaultPrevented: runCase({ event: { key: "Enter", keyCode: 13, defaultPrevented: true } }),
  authOverlayWithButtonFocus: runCase({
    hasAuthOverlay: true,
    activeElement: { tagName: "BUTTON" },
    event: { key: "Enter", keyCode: 13, target: { tagName: "BUTTON" } }
  }),
  inputTargetFallback: runCase({
    event: { key: "Enter", keyCode: 13, target: { tagName: "INPUT" } }
  }),
  textareaActiveFallback: runCase({
    activeElement: { tagName: "TEXTAREA" },
    event: { key: "Enter", keyCode: 13, target: { tagName: "BODY" } }
  }),
  selectTargetFallback: runCase({
    event: { key: "Enter", keyCode: 13, target: { tagName: "SELECT" } }
  }),
  contentEditableTextNodeFallback: runCase({
    event: { key: "Enter", keyCode: 13, target: { nodeType: 3, parentNode: { isContentEditable: true } } }
  }),
  delegatesToIsEditableTarget: runCase({
    defineIsEditableTarget: true,
    event: { key: "Enter", keyCode: 13, target: { tagName: "DIV", customEditable: true } }
  }),
  unblockedNormalEnter: runCase({
    activeElement: { tagName: "BODY" },
    event: { key: "Enter", keyCode: 13, target: { tagName: "BODY" } }
  })
};
console.log(JSON.stringify(results));
"""
        proc = subprocess.run(
            [NODE_BIN, "-e", harness],
            input=json.dumps({"code": self.boot_iife}),
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"Node guard test failed: {proc.stderr}\n{proc.stdout}")
        res = json.loads(proc.stdout.strip())
        self.assertFalse(res["defaultPrevented"]["morphed"])
        self.assertFalse(res["authOverlayWithButtonFocus"]["morphed"])
        self.assertFalse(res["inputTargetFallback"]["morphed"])
        self.assertFalse(res["textareaActiveFallback"]["morphed"])
        self.assertFalse(res["selectTargetFallback"]["morphed"])
        self.assertFalse(res["contentEditableTextNodeFallback"]["morphed"])
        self.assertFalse(res["delegatesToIsEditableTarget"]["morphed"])
        self.assertGreaterEqual(res["delegatesToIsEditableTarget"]["isEditableCalls"], 1)
        self.assertTrue(res["unblockedNormalEnter"]["morphed"])


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestBootTeardownCleanupBrowser(unittest.TestCase):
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

    def _open_instrumented_boot_page(self, user_agent=None, custom_routes=None):
        ctx_kwargs = {"viewport": {"width": 1920, "height": 1200}}
        if user_agent:
            ctx_kwargs["user_agent"] = user_agent
        ctx = self.browser.new_context(**ctx_kwargs)
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        _install_api_stubs(page)
        if custom_routes:
            custom_routes(page)

        page.add_init_script(
            """
            (function() {
                window.__bootKeydownAdded = [];
                window.__bootKeydownRemoved = [];
                var origDocAdd = Document.prototype.addEventListener;
                var origDocRem = Document.prototype.removeEventListener;
                Document.prototype.addEventListener = function(type, fn, opts) {
                    if (type === 'keydown' && typeof fn === 'function' && fn.name === 'onBootKeydown') {
                        window.__bootKeydownAdded.push(fn);
                    }
                    return origDocAdd.apply(this, arguments);
                };
                Document.prototype.removeEventListener = function(type, fn, opts) {
                    if (type === 'keydown' && typeof fn === 'function' && fn.name === 'onBootKeydown') {
                        window.__bootKeydownRemoved.push(fn);
                    }
                    return origDocRem.apply(this, arguments);
                };
            })();
            """
        )

        page.goto(self.base_url, wait_until="domcontentloaded")
        page.wait_for_selector("#bootCanvas", state="attached", timeout=5000)
        page.evaluate(
            """() => {
                window.__bootCanvasRef = document.getElementById('bootCanvas');
                window.__enterBRef = document.getElementById('enterB');
                window.__bootMsgRef = document.getElementById('bootMsg');
            }"""
        )
        return ctx, page, errors

    def _assert_clean_after_exit(self, page, errors):
        page.wait_for_selector("#bootz.morph", timeout=6000)
        morph_dims = page.evaluate(
            "() => ({ w: window.__bootCanvasRef.width, h: window.__bootCanvasRef.height })"
        )
        self.assertGreater(morph_dims["w"], 0, "#bootCanvas must stay sized during 440ms morph")
        self.assertGreater(morph_dims["h"], 0, "#bootCanvas must stay sized during 440ms morph")

        page.wait_for_function("() => !document.getElementById('bootz')", timeout=3000)
        state = page.evaluate(
            """() => ({
                canvasW: window.__bootCanvasRef.width,
                canvasH: window.__bootCanvasRef.height,
                bootFeed: window.bootFeed,
                ebOnclick: window.__enterBRef ? window.__enterBRef.onclick : null,
                keydownAdded: window.__bootKeydownAdded.length,
                keydownRemoved: window.__bootKeydownRemoved.length,
                keydownMatched: window.__bootKeydownAdded.length > 0 &&
                    window.__bootKeydownRemoved.indexOf(window.__bootKeydownAdded[0]) >= 0,
                bootRaf: window.BOOT_RAF
            })"""
        )
        self.assertEqual(state["canvasW"], 0)
        self.assertEqual(state["canvasH"], 0)
        self.assertIsNone(state["bootFeed"])
        self.assertIsNone(state["ebOnclick"])
        self.assertEqual(state["keydownAdded"], 1)
        self.assertGreaterEqual(state["keydownRemoved"], 1)
        self.assertTrue(state["keydownMatched"])
        self.assertEqual(state["bootRaf"], 0)
        self.assertEqual(errors, [], f"Unexpected page errors: {errors}")

    def test_click_exit_cleans_up_resources(self):
        ctx, page, errors = self._open_instrumented_boot_page()
        try:
            page.locator("#enterB").click()
            self._assert_clean_after_exit(page, errors)
        finally:
            ctx.close()

    def test_enter_keydown_exit_cleans_up_resources(self):
        ctx, page, errors = self._open_instrumented_boot_page()
        try:
            page.keyboard.press("Enter")
            self._assert_clean_after_exit(page, errors)
        finally:
            ctx.close()

    def test_auth_overlay_enter_in_input_and_button_keeps_boot_splash_intact(self):
        def return_401_challenge(page):
            def handle_401(route):
                route.fulfill(
                    status=401,
                    headers={"WWW-Authenticate": 'Bearer realm="ghost-deck"'},
                    content_type="application/json",
                    body='{"error":"unauthorized"}',
                )

            page.route("**/api/**", handle_401)

        ctx, page, errors = self._open_instrumented_boot_page(
            custom_routes=return_401_challenge
        )
        try:
            page.wait_for_selector("#deckAuthOverlay", state="visible", timeout=5000)
            page.wait_for_selector("#deckAuthInput", state="visible", timeout=5000)

            # Press Enter inside #deckAuthInput with empty token
            page.locator("#deckAuthInput").focus()
            page.keyboard.press("Enter")
            page.wait_for_timeout(600)

            after_input_enter = page.evaluate(
                """() => {
                    var bz = document.getElementById('bootz');
                    var ov = document.getElementById('deckAuthOverlay');
                    var err = document.getElementById('deckAuthErr');
                    return {
                        bootExists: !!bz,
                        bootClass: bz ? bz.className : null,
                        overlayExists: !!ov,
                        errText: err ? err.textContent : ''
                    };
                }"""
            )
            self.assertTrue(after_input_enter["bootExists"], "#bootz must remain intact")
            self.assertNotEqual(after_input_enter["bootClass"], "morph")
            self.assertTrue(after_input_enter["overlayExists"])
            self.assertIn("Bearer token is required.", after_input_enter["errText"])

            # Press Enter while #deckAuthBtn has focus
            page.locator("#deckAuthBtn").focus()
            page.keyboard.press("Enter")
            page.wait_for_timeout(600)

            after_btn_enter = page.evaluate(
                """() => {
                    var bz = document.getElementById('bootz');
                    var ov = document.getElementById('deckAuthOverlay');
                    return {
                        bootExists: !!bz,
                        bootClass: bz ? bz.className : null,
                        overlayExists: !!ov
                    };
                }"""
            )
            self.assertTrue(
                after_btn_enter["bootExists"],
                "#bootz must remain intact when pressing Enter on #deckAuthBtn",
            )
            self.assertNotEqual(after_btn_enter["bootClass"], "morph")
            self.assertTrue(after_btn_enter["overlayExists"])
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            ctx.close()

    def test_android_webview_auto_exit_cleans_up_resources(self):
        ctx, page, errors = self._open_instrumented_boot_page(user_agent=ANDROID_WV_UA)
        try:
            self._assert_clean_after_exit(page, errors)
        finally:
            ctx.close()

    def test_late_stage2_response_after_exit_does_not_mutate_detached_nodes(self):
        pending_stage2 = []

        def hold_stage2(page):
            def handle_stage2(route):
                pending_stage2.append(route)

            page.route("**/api/stage2**", handle_stage2)

        ctx, page, errors = self._open_instrumented_boot_page(custom_routes=hold_stage2)
        try:
            # Wait briefly so the 250ms fallback fetch is in flight, then dismiss
            page.wait_for_timeout(320)
            page.locator("#enterB").click()
            self._assert_clean_after_exit(page, errors)

            before_text = page.evaluate("() => window.__bootMsgRef.textContent")
            before_cls = page.evaluate("() => window.__enterBRef.className")

            payload = json.dumps(
                {
                    "state": {"wifi": "LIVE", "lte": "LIVE", "wifi_networks": 7},
                    "wifi": [{"mhz": 2437, "rssi": -50, "ssid": "LATE_NET"}],
                }
            )
            while pending_stage2:
                pending_stage2.pop(0).fulfill(
                    status=200, content_type="application/json", body=payload
                )

            page.wait_for_timeout(150)
            after_state = page.evaluate(
                """() => ({
                    msgText: window.__bootMsgRef.textContent,
                    ebCls: window.__enterBRef.className,
                    canvasW: window.__bootCanvasRef.width,
                    canvasH: window.__bootCanvasRef.height,
                    bootFeed: window.bootFeed
                })"""
            )
            self.assertEqual(after_state["msgText"], before_text)
            self.assertEqual(after_state["ebCls"], before_cls)
            self.assertEqual(after_state["canvasW"], 0)
            self.assertEqual(after_state["canvasH"], 0)
            self.assertIsNone(after_state["bootFeed"])
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
