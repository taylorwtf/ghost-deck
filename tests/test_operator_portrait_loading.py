#!/usr/bin/env python3
"""Regression tests for operator portrait HTTP caching, load deduplication, async guards, and error UI."""

import json
import os
import re
import shutil
import subprocess
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX_HTML = os.path.join(REPO_ROOT, "deck", "index.html")


def _read_index_html():
    with open(INDEX_HTML, "r", encoding="utf-8") as fh:
        return fh.read()


def _extract_operator_iife(html):
    start_marker = "// ================= NG12-NG15: OPERATOR RIG, GROK STUDIO & TACTILE AUDIO ================="
    start = html.find(start_marker)
    if start == -1:
        raise AssertionError("Missing operator IIFE start marker in deck/index.html")
    end = html.find("</script>", start)
    if end == -1:
        raise AssertionError("Missing closing </script> after operator IIFE in deck/index.html")
    return html[start:end]


def _run_node_scenario(scenario_js):
    node_bin = shutil.which("node")
    if not node_bin:
        raise unittest.SkipTest("node binary not available")

    iife_src = _extract_operator_iife(_read_index_html())

    harness = (
        r"""
const iifeSrc = %s;

function makeEl(id, extra) {
  const attrs = {};
  const listeners = {};
  const srcWrites = [];
  let _src = "";
  const el = {
    id: id,
    value: "",
    textContent: "",
    innerHTML: "",
    className: "",
    style: { display: "" },
    width: 276,
    height: 316,
    srcWrites: srcWrites,
    setAttribute: function(k, v) {
      attrs[k] = String(v);
      if (k === "src") {
        _src = String(v);
        srcWrites.push(_src);
      }
    },
    getAttribute: function(k) {
      return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null;
    },
    removeAttribute: function(k) { delete attrs[k]; },
    addEventListener: function(ev, fn) {
      if (!listeners[ev]) listeners[ev] = [];
      listeners[ev].push(fn);
    },
    querySelectorAll: function() { return []; },
    pause: function() {},
    load: function() {},
    play: function() { return Promise.resolve(); },
    onclick: null,
  };
  Object.defineProperty(el, "src", {
    get: function() { return _src; },
    set: function(v) {
      _src = String(v);
      attrs.src = _src;
      srcWrites.push(_src);
    },
    enumerable: true,
    configurable: true,
  });
  if (extra) Object.assign(el, extra);
  return el;
}

const canvasLog = { drawImage: [], fillText: [] };
const opCanvas = makeEl("opCanvas", {
  getContext: function() {
    return {
      clearRect: function() {},
      beginPath: function() {},
      moveTo: function() {},
      lineTo: function() {},
      stroke: function() {},
      fillRect: function() {},
      drawImage: function(img) { canvasLog.drawImage.push(img ? img.src : null); },
      fillText: function(txt) { canvasLog.fillText.push(String(txt)); },
      fillStyle: "",
      strokeStyle: "",
      lineWidth: 1,
      font: "",
    };
  },
});

const rosterCards = [];
const opRoster = makeEl("opRoster", {
  querySelectorAll: function() { return rosterCards; },
});

const els = {
  bootOpName: makeEl("bootOpName"),
  bootOpTag: makeEl("bootOpTag"),
  bootOpStat: makeEl("bootOpStat"),
  opTitle: makeEl("opTitle"),
  opSrc: makeEl("opSrc"),
  bootVid: makeEl("bootVid"),
  bootOpImg: makeEl("bootOpImg"),
  bootz: makeEl("bootz"),
  opRoster: opRoster,
  opGenStat: makeEl("opGenStat"),
  enterB: makeEl("enterB"),
  findBtn: makeEl("findBtn"),
  opDrawer: makeEl("opDrawer"),
  opBtn: makeEl("opBtn"),
  opGenBtn: makeEl("opGenBtn"),
  opDrwX: makeEl("opDrwX"),
  opCycleBtn: makeEl("opCycleBtn"),
  opPrompt: makeEl("opPrompt"),
  opPromptErr: makeEl("opPromptErr"),
  opName: makeEl("opName"),
  opKey: makeEl("opKey"),
  opGoBtn: makeEl("opGoBtn"),
  opCanvas: opCanvas,
  opPeak: makeEl("opPeak"),
  opFocus: makeEl("opFocus"),
  opState: makeEl("opState"),
};

global.window = global;
global.document = {
  getElementById: function(id) { return els[id] || null; },
  querySelectorAll: function() { return []; },
};
global.$ = function(id) { return els[id] || null; };
global.esc = function(s) { return String(s == null ? "" : s); };
global.sfx = function() {};
global.toasts = [];
global.toast = function(msg) { global.toasts.push(String(msg)); };
global.clearFieldError = function() {};
global.setFieldError = function() {};
global.VIEW = "hud";
global.HUD_CONS = [];
global.HUD_HOVER = null;
global.DRAWK = null;
global.DW = null;

let rafCallback = null;
global.requestAnimationFrame = function(fn) { rafCallback = fn; return 1; };
function renderFrame() {
  canvasLog.drawImage.length = 0;
  canvasLog.fillText.length = 0;
  if (rafCallback) rafCallback();
  return { drawImage: canvasLog.drawImage.slice(), fillText: canvasLog.fillText.slice() };
}

const imageLoads = [];
global.Image = function MockImage() {
  const rec = {
    onload: null,
    onerror: null,
    naturalWidth: 760,
    naturalHeight: 720,
    _src: "",
  };
  Object.defineProperty(rec, "src", {
    get: function() { return rec._src; },
    set: function(v) {
      rec._src = String(v);
      imageLoads.push(rec);
    },
    enumerable: true,
    configurable: true,
  });
  return rec;
};

const pendingFetches = [];
global.fetch = function(url, opts) {
  return new Promise(function(resolve, reject) {
    pendingFetches.push({
      url: url,
      opts: opts || {},
      resolveJson: function(obj, ok, status) {
        resolve({
          ok: ok !== false,
          status: status || 200,
          json: function() { return Promise.resolve(obj); },
        });
      },
      reject: reject,
    });
  });
};

async function flushMicrotasks() {
  for (let i = 0; i < 8; i++) {
    await Promise.resolve();
  }
}

eval(iifeSrc);

(async function run() {
  %s
})().catch(function(err) {
  console.error(err && err.stack ? err.stack : String(err));
  process.exit(1);
});
"""
        % (json.dumps(iife_src), scenario_js)
    )

    proc = subprocess.run(
        [node_bin, "-e", harness],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"Node harness failed (exit {proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return json.loads(proc.stdout.strip())


class TestOperatorPortraitLoading(unittest.TestCase):
    def test_operator_iife_is_strict_es5_and_has_no_portrait_cache_busting(self):
        iife_src = _extract_operator_iife(_read_index_html())
        for pattern, label in [
            (r"\bconst\b", "const"),
            (r"\blet\b", "let"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
        ]:
            self.assertIsNone(
                re.search(pattern, iife_src),
                f"ES5 violation ({label}) found in operator IIFE",
            )
        self.assertNotIn("Date.now()", iife_src)
        self.assertNotIn('"?t="', iife_src)
        self.assertNotIn('"+t="', iife_src)

    def test_drawer_reopen_deduplicates_portrait_and_boot_img_without_cache_busting(self):
        res = _run_node_scenario(
            r"""
            const active = { name: "RECON01", portrait: "/assets/operator_rig.webp", video: "", source: "local" };
            const listResp = { active: active, items: [active], grok_ready: false };

            // Resolve initial loadOperators() triggered on IIFE startup
            pendingFetches.shift().resolveJson(listResp);
            await flushMicrotasks();

            // Finish initial portrait image load
            imageLoads[0].onload();
            const frame1 = renderFrame();

            // Open drawer twice: should fetch /api/operator/list, but NOT create new Image() or rewrite bootOpImg.src
            els.opBtn.onclick();
            pendingFetches.shift().resolveJson(listResp);
            await flushMicrotasks();

            els.opBtn.onclick();
            pendingFetches.shift().resolveJson(listResp);
            await flushMicrotasks();

            const frame2 = renderFrame();
            console.log(JSON.stringify({
              imageCount: imageLoads.length,
              imageSrcs: imageLoads.map(function(i) { return i.src; }),
              bootImgWrites: els.bootOpImg.srcWrites,
              frame1: frame1,
              frame2: frame2,
            }));
            """
        )
        self.assertEqual(res["imageCount"], 1)
        self.assertEqual(res["imageSrcs"], ["/assets/operator_rig.webp"])
        self.assertEqual(res["bootImgWrites"], ["/assets/operator_rig.webp"])
        self.assertEqual(res["frame1"]["drawImage"], ["/assets/operator_rig.webp"])
        self.assertEqual(res["frame2"]["drawImage"], ["/assets/operator_rig.webp"])

    def test_generate_operator_loads_new_portrait_once_without_duplicate_refetch(self):
        res = _run_node_scenario(
            r"""
            const op1 = { name: "RECON01", portrait: "/assets/operator_rig.webp", video: "", source: "local" };
            const op2 = { name: "VANGUARD", portrait: "/assets/grok_1700000002.png", video: "", source: "grok" };

            pendingFetches.shift().resolveJson({ active: op1, items: [op1], grok_ready: true });
            await flushMicrotasks();
            imageLoads[0].onload();

            // Trigger Grok generation
            els.opPrompt.value = "cybernetic recon operator";
            els.opName.value = "VANGUARD";
            els.opGoBtn.onclick();
            await flushMicrotasks();

            // Resolve /api/operator/generate
            const genReq = pendingFetches.shift();
            genReq.resolveJson({ ok: true, active: op2 });
            await flushMicrotasks();

            // Resolve follow-up /api/operator/list triggered by loadOperators(true)
            const listReq = pendingFetches.shift();
            listReq.resolveJson({ active: op2, items: [op1, op2], grok_ready: true });
            await flushMicrotasks();

            imageLoads[1].onload();
            const frame = renderFrame();

            console.log(JSON.stringify({
              genUrl: genReq.url,
              listUrl: listReq.url,
              imageSrcs: imageLoads.map(function(i) { return i.src; }),
              bootImgWrites: els.bootOpImg.srcWrites,
              genStat: els.opGenStat.textContent,
              frame: frame,
            }));
            """
        )
        self.assertEqual(res["genUrl"], "/api/operator/generate")
        self.assertEqual(res["listUrl"], "/api/operator/list")
        self.assertEqual(
            res["imageSrcs"],
            ["/assets/operator_rig.webp", "/assets/grok_1700000002.png"],
        )
        self.assertEqual(
            res["bootImgWrites"],
            ["/assets/operator_rig.webp", "/assets/grok_1700000002.png"],
        )
        self.assertEqual(res["genStat"], "SYNTH LOCKED · VANGUARD")
        self.assertEqual(res["frame"]["drawImage"], ["/assets/grok_1700000002.png"])

    def test_rapid_select_and_out_of_order_image_loads_keep_latest_portrait(self):
        res = _run_node_scenario(
            r"""
            const opA = { name: "ALPHA", portrait: "/assets/a.png", video: "", source: "local" };
            const opB = { name: "BRAVO", portrait: "/assets/b.png", video: "", source: "local" };
            const opC = { name: "CHARLIE", portrait: "/assets/c.png", video: "", source: "local" };

            pendingFetches.shift().resolveJson({ active: opA, items: [opA, opB, opC], grok_ready: false });
            await flushMicrotasks();
            imageLoads[0].onload();

            // Click cycle button once -> selects opB (selectSeq 1)
            els.opCycleBtn.onclick();
            const sel1 = pendingFetches.shift();

            // Simulate a second rapid selection before sel1 finishes (via roster card click -> opC, selectSeq 2)
            // Recreate roster cards matching renderRoster's expected data-idx
            const cardC = makeEl("cardC");
            cardC.setAttribute("data-idx", "2");
            rosterCards.length = 0;
            rosterCards.push(cardC);
            // Re-run drawer list to bind roster card onclick handlers without reloading opA
            els.opBtn.onclick();
            pendingFetches.shift().resolveJson({ active: opA, items: [opA, opB, opC], grok_ready: false });
            await flushMicrotasks();
            cardC.onclick();
            const sel2 = pendingFetches.shift();

            // Out-of-order select responses: sel2 (CHARLIE) arrives FIRST, sel1 (BRAVO) arrives SECOND
            sel2.resolveJson({ ok: true, active: opC });
            await flushMicrotasks();
            sel1.resolveJson({ ok: true, active: opB });
            await flushMicrotasks();

            const afterSelectOrder = {
              opTitle: els.opTitle.textContent,
              imageSrcs: imageLoads.map(function(i) { return i.src; }),
            };

            // Now test out-of-order Image onload/onerror: switch from CHARLIE to BRAVO via cycle button
            // CHARLIE's image (imageLoads[1]) is still in-flight!
            els.opCycleBtn.onclick(); // from CHARLIE (idx 2) -> ALPHA (idx 0)
            pendingFetches.shift().resolveJson({ ok: true, active: opA });
            await flushMicrotasks();

            // Latest image is imageLoads[2] (opA). Resolve opA first, then stale opC onload & onerror.
            imageLoads[2].onload();
            imageLoads[1].onload();
            const frameAfterStaleLoad = renderFrame();
            imageLoads[1].onerror();
            const frameAfterStaleError = renderFrame();

            console.log(JSON.stringify({
              afterSelectOrder: afterSelectOrder,
              frameAfterStaleLoad: frameAfterStaleLoad,
              frameAfterStaleError: frameAfterStaleError,
              finalTitle: els.opTitle.textContent,
            }));
            """
        )
        self.assertEqual(res["afterSelectOrder"]["opTitle"], "OP · CHARLIE")
        self.assertEqual(res["afterSelectOrder"]["imageSrcs"], ["/assets/a.png", "/assets/c.png"])
        self.assertEqual(res["frameAfterStaleLoad"]["drawImage"], ["/assets/a.png"])
        self.assertEqual(res["frameAfterStaleError"]["drawImage"], ["/assets/a.png"])
        self.assertEqual(res["frameAfterStaleError"]["fillText"], [])
        self.assertEqual(res["finalTitle"], "OP · ALPHA")

    def test_load_error_renders_portrait_unavailable_and_allows_retry_on_drawer_reopen(self):
        res = _run_node_scenario(
            r"""
            const op = { name: "BROKEN", portrait: "/assets/missing.png", video: "", source: "local" };
            const listResp = { active: op, items: [op], grok_ready: false };

            pendingFetches.shift().resolveJson(listResp);
            await flushMicrotasks();

            // Before onload/onerror -> LOADING OPERATOR...
            const frameLoading = renderFrame();

            // Trigger onerror -> PORTRAIT UNAVAILABLE
            imageLoads[0].onerror();
            const frameError = renderFrame();

            // Reopen drawer -> should retry loading because OP_STATE.imgError is true
            els.opBtn.onclick();
            pendingFetches.shift().resolveJson(listResp);
            await flushMicrotasks();
            const frameRetryLoading = renderFrame();

            // Retry succeeds
            imageLoads[1].onload();
            const frameRecovered = renderFrame();

            console.log(JSON.stringify({
              imageCount: imageLoads.length,
              frameLoading: frameLoading,
              frameError: frameError,
              frameRetryLoading: frameRetryLoading,
              frameRecovered: frameRecovered,
            }));
            """
        )
        self.assertEqual(res["imageCount"], 2)
        self.assertEqual(res["frameLoading"]["fillText"], ["LOADING OPERATOR..."])
        self.assertEqual(res["frameError"]["fillText"], ["PORTRAIT UNAVAILABLE"])
        self.assertEqual(res["frameError"]["drawImage"], [])
        self.assertEqual(res["frameRetryLoading"]["fillText"], ["LOADING OPERATOR..."])
        self.assertEqual(res["frameRecovered"]["drawImage"], ["/assets/missing.png"])
        self.assertEqual(res["frameRecovered"]["fillText"], [])

    def test_empty_portrait_clears_state_and_ignores_inflight_load(self):
        res = _run_node_scenario(
            r"""
            const op1 = { name: "ALPHA", portrait: "/assets/a.png", video: "", source: "local" };
            const opEmpty = { name: "BLANK", portrait: "", video: "", source: "local" };

            pendingFetches.shift().resolveJson({ active: op1, items: [op1], grok_ready: false });
            await flushMicrotasks();

            // Leave op1 image in-flight, then switch to operator with empty portrait
            els.opBtn.onclick();
            pendingFetches.shift().resolveJson({ active: opEmpty, items: [op1], grok_ready: false });
            await flushMicrotasks();

            // Stale onload and onerror from op1 must be ignored
            imageLoads[0].onload();
            const frameAfterStaleLoad = renderFrame();
            imageLoads[0].onerror();
            const frameAfterStaleError = renderFrame();

            console.log(JSON.stringify({
              imageCount: imageLoads.length,
              bootImgDisplay: els.bootOpImg.style.display,
              frameAfterStaleLoad: frameAfterStaleLoad,
              frameAfterStaleError: frameAfterStaleError,
            }));
            """
        )
        self.assertEqual(res["imageCount"], 1)
        self.assertEqual(res["bootImgDisplay"], "none")
        self.assertEqual(res["frameAfterStaleLoad"]["drawImage"], [])
        self.assertEqual(res["frameAfterStaleLoad"]["fillText"], ["LOADING OPERATOR..."])
        self.assertEqual(res["frameAfterStaleError"]["fillText"], ["LOADING OPERATOR..."])


if __name__ == "__main__":
    unittest.main()
