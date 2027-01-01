"""Regression tests for contact drawer request guards, note preservation, and watch error handling."""

import functools
import json
import os
import re
import subprocess
import tempfile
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


def _read_index_html():
    with open(INDEX_HTML, encoding="utf-8") as fh:
        return fh.read()


def _extract_block(html, start_marker, end_marker):
    start = html.find(start_marker)
    if start == -1:
        raise AssertionError(f"Missing start marker in deck/index.html: {start_marker!r}")
    end = html.find(end_marker, start)
    if end == -1:
        raise AssertionError(f"Missing end marker in deck/index.html: {end_marker!r}")
    return html[start:end]


def _extract_drawer_sources():
    html = _read_index_html()
    field_err_src = _extract_block(html, "function _resolveEl(", "\n(function(){")
    globals_line = _extract_block(html, "var WATCH={},", "\nvar INS=")
    fm_src = _extract_block(html, "function fm(){", "\nsetTimeout(function(){if(!document.hidden")
    drawer_src = _extract_block(html, "function openDrawer(", "\nvar PCMD=")
    eye_guards_src = _extract_block(html, "function isBootSplashActive(){", '\n$("eyeBtn").onclick=')
    eye_src = _extract_block(html, "function eyeTick(){", "\nsetInterval(function(){if(!document.hidden)eyeTick();}")
    return {
        "field_err": field_err_src,
        "globals": globals_line,
        "fm": fm_src,
        "drawer": drawer_src,
        "eye_guards": eye_guards_src,
        "eye": eye_src,
    }


def _run_node_harness(scenario_js):
    sources = _extract_drawer_sources()
    combined_src = "\n".join(
        [
            sources["field_err"],
            sources["globals"],
            "var INS=null,M=null,VIEW='hud',_LAST_FETCH={};",
            sources["fm"],
            sources["drawer"],
            sources["eye_guards"],
            sources["eye"],
        ]
    )

    harness = (
        r"""
const extractedSrc = %s;

function makeEl(id) {
  const attrs = {};
  const listeners = {};
  return {
    id: id,
    value: "",
    textContent: "",
    innerHTML: "",
    style: { display: "none" },
    focusCount: 0,
    setAttribute: function(k, v) { attrs[k] = String(v); },
    getAttribute: function(k) { return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; },
    removeAttribute: function(k) { delete attrs[k]; },
    addEventListener: function(ev, fn) {
      if (!listeners[ev]) listeners[ev] = [];
      listeners[ev].push(fn);
    },
    dispatch: function(ev) {
      const fns = listeners[ev] || [];
      for (let i = 0; i < fns.length; i++) fns[i]({ target: this });
    },
    focus: function() {
      this.focusCount++;
      document.activeElement = this;
    },
    getContext: function() {
      return {
        fillStyle: "",
        strokeStyle: "",
        font: "",
        fillRect: function(){},
        strokeRect: function(){},
        beginPath: function(){},
        moveTo: function(){},
        lineTo: function(){},
        stroke: function(){},
        fillText: function(){}
      };
    }
  };
}

const els = {
  drawer: makeEl("drawer"),
  dwT: makeEl("dwT"),
  dwB: makeEl("dwB"),
  dwN: makeEl("dwN"),
  dwNErr: makeEl("dwNErr"),
  dwS: makeEl("dwS"),
  dwNB: makeEl("dwNB"),
  dwX: makeEl("dwX"),
  dwC: makeEl("dwC")
};

global.document = {
  activeElement: null,
  getElementById: function(id) { return els[id] || null; }
};
function $(id) { return els[id] || null; }
function esc(s) { return String(s); }
function ago(ts) { return "5s"; }
const toasts = [];
function toast(msg) { toasts.push(msg); }
function drawFx2() {}
function drawSigLab() {}
let renderCount = 0;
function render() { renderCount++; }
let mockContacts = [];
function normContacts() { return mockContacts; }
function computeOpState(liveN, hudHover, alertPulse) {
  if (alertPulse > 0.15) return "ANOMALY LOCK";
  if (hudHover || DRAWK) return "TARGET LOCK";
  return liveN > 0 ? ("TRACKING " + liveN) : "STANDBY";
}

const pendingFetches = [];
const fetchLog = [];
function fetch(url, opts) {
  fetchLog.push({ url: url, opts: opts || null });
  return new Promise(function(resolve, reject) {
    pendingFetches.push({ url: url, opts: opts || null, resolve: resolve, reject: reject });
  });
}
function makeResp(ok, status, body, badJson) {
  return {
    ok: ok,
    status: status,
    json: function() {
      if (badJson) return Promise.reject(new Error("bad json"));
      return Promise.resolve(body);
    }
  };
}
function flush() {
  return new Promise(function(resolve) { setImmediate(resolve); })
    .then(function() { return new Promise(function(resolve) { setImmediate(resolve); }); })
    .then(function() { return new Promise(function(resolve) { setImmediate(resolve); }); });
}
function popFetch(prefix) {
  for (let i = 0; i < pendingFetches.length; i++) {
    if (pendingFetches[i].url.indexOf(prefix) === 0) {
      return pendingFetches.splice(i, 1)[0];
    }
  }
  throw new Error("No pending fetch matching " + prefix);
}

eval(extractedSrc);

(async function() {
%s
})().catch(function(err) {
  console.error(err && err.stack ? err.stack : String(err));
  process.exit(1);
});
"""
        % (json.dumps(combined_src), scenario_js)
    )

    proc = subprocess.run(
        ["node", "-e", harness],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"Node harness failed (rc={proc.returncode}):\nSTDERR:\n{proc.stderr}\nSTDOUT:\n{proc.stdout}")
    return json.loads(proc.stdout)


class TestContactDrawerState(unittest.TestCase):
    def test_drawer_code_is_strict_es5_and_full_script_parses(self):
        sources = _extract_drawer_sources()
        for name, src in sources.items():
            self.assertNotIn("=>", src, f"{name} must not use arrow functions")
            self.assertNotRegex(src, r"\b(let|const)\b", f"{name} must not use let/const")
            self.assertNotIn("`", src, f"{name} must not use template literals")
            self.assertNotIn("AbortController", src, f"{name} must not use AbortController")
            self.assertNotIn("...", src, f"{name} must not use spread/rest syntax")

        # Validate full inline <script> blocks with node --check via temp file
        html = _read_index_html()
        scripts = re.findall(r"<script(?:\s[^>]*)?>(.*?)</script>", html, re.S)
        self.assertTrue(scripts, "Expected inline <script> blocks in deck/index.html")
        for idx, script in enumerate(scripts):
            if not script.strip():
                continue
            with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tf:
                tf.write(script)
                tf_path = tf.name
            try:
                proc = subprocess.run(["node", "--check", tf_path], capture_output=True, text=True, check=False)
                self.assertEqual(proc.returncode, 0, f"Script block #{idx} failed node --check:\n{proc.stderr}")
            finally:
                os.unlink(tf_path)

    def test_stale_contact_response_after_close_and_hidden_refresh_are_ignored(self):
        res = _run_node_harness(
            r"""
openDrawer("w:aa:01");
const req1 = popFetch("/api/contact?key=w%3Aaa%3A01");
closeDrawer();
const afterClose = {
  display: els.drawer.style.display,
  DRAWK: DRAWK,
  DW: DW,
  DW_NOTE_DIRTY: DW_NOTE_DIRTY
};
req1.resolve(makeResp(true, 200, { key: "w:aa:01", facts: { ssid: "ALPHA" }, note: "old", watch: false, hist: [] }));
await flush();
const afterStaleResolve = {
  display: els.drawer.style.display,
  DRAWK: DRAWK,
  DW: DW,
  title: els.dwT.textContent
};

// Background refresh resolves after drawer is hidden without closeDrawer
openDrawer("w:aa:02");
const req2 = popFetch("/api/contact?key=w%3Aaa%3A02");
req2.resolve(makeResp(true, 200, { key: "w:aa:02", facts: { ssid: "BETA" }, note: "n2", watch: false, hist: [] }));
await flush();
openDrawer("w:aa:02", { refresh: true });
const req3 = popFetch("/api/contact?key=w%3Aaa%3A02");
els.drawer.style.display = "none";
req3.resolve(makeResp(true, 200, { key: "w:aa:02", facts: { ssid: "BETA-NEW" }, note: "n3", watch: true, hist: [] }));
await flush();

console.log(JSON.stringify({
  afterClose: afterClose,
  afterStaleResolve: afterStaleResolve,
  hiddenRefreshDisplay: els.drawer.style.display,
  hiddenRefreshTitle: els.dwT.textContent
}));
"""
        )
        self.assertEqual(res["afterClose"]["display"], "none")
        self.assertIsNone(res["afterClose"]["DRAWK"])
        self.assertIsNone(res["afterClose"]["DW"])
        self.assertFalse(res["afterClose"]["DW_NOTE_DIRTY"])

        self.assertEqual(res["afterStaleResolve"]["display"], "none")
        self.assertIsNone(res["afterStaleResolve"]["DRAWK"])
        self.assertIsNone(res["afterStaleResolve"]["DW"])
        self.assertEqual(res["afterStaleResolve"]["title"], "")

        self.assertEqual(res["hiddenRefreshDisplay"], "none")
        self.assertEqual(res["hiddenRefreshTitle"], "BETA")

    def test_contact_switch_race_and_non_ok_http_response_are_discarded(self):
        res = _run_node_harness(
            r"""
openDrawer("w:aa:01");
const reqA = popFetch("/api/contact?key=w%3Aaa%3A01");
openDrawer("w:aa:02");
const reqB = popFetch("/api/contact?key=w%3Aaa%3A02");

// Contact B resolves first
reqB.resolve(makeResp(true, 200, { key: "w:aa:02", facts: { ssid: "CONTACT-B" }, note: "note-b", watch: true, hist: [] }));
await flush();

// Contact A resolves late and must be discarded
reqA.resolve(makeResp(true, 200, { key: "w:aa:01", facts: { ssid: "CONTACT-A" }, note: "note-a", watch: false, hist: [] }));
await flush();
const afterSwitchRace = {
  key: DW && DW.key,
  title: els.dwT.textContent,
  note: els.dwN.value,
  watchBtn: els.dwS.textContent
};

// Non-OK HTTP response on refresh must not corrupt DW or clear note
openDrawer("w:aa:02", { refresh: true });
const reqErr = popFetch("/api/contact?key=w%3Aaa%3A02");
reqErr.resolve(makeResp(false, 500, { err: "db locked" }));
await flush();

console.log(JSON.stringify({
  afterSwitchRace: afterSwitchRace,
  afterNonOk: {
    key: DW && DW.key,
    title: els.dwT.textContent,
    note: els.dwN.value
  }
}));
"""
        )
        self.assertEqual(res["afterSwitchRace"]["key"], "w:aa:02")
        self.assertEqual(res["afterSwitchRace"]["title"], "CONTACT-B")
        self.assertEqual(res["afterSwitchRace"]["note"], "note-b")
        self.assertEqual(res["afterSwitchRace"]["watchBtn"], "UNWATCH")

        self.assertEqual(res["afterNonOk"]["key"], "w:aa:02")
        self.assertEqual(res["afterNonOk"]["title"], "CONTACT-B")
        self.assertEqual(res["afterNonOk"]["note"], "note-b")

    def test_fm_refresh_preserves_dirty_focused_or_errored_note_and_clears_dirty_on_save(self):
        res = _run_node_harness(
            r"""
openDrawer("w:bb:01");
popFetch("/api/contact?key=w%3Abb%3A01").resolve(
  makeResp(true, 200, { key: "w:bb:01", facts: { ssid: "TARGET" }, note: "server-v1", watch: false, hist: [] })
);
await flush();

// 1. User types unsaved note (DW_NOTE_DIRTY = true)
els.dwN.value = "unsaved draft";
els.dwN.dispatch("input");
const dirtyAfterInput = DW_NOTE_DIRTY;

// Periodic fm() runs and triggers openDrawer(DRAWK, {refresh: true})
fm();
popFetch("/api/meta").resolve(makeResp(true, 200, { watch: ["w:bb:01"], occ: {}, presence_1h: 1 }));
popFetch("/api/hists").resolve(makeResp(true, 200, {}));
await flush();
popFetch("/api/contact?key=w%3Abb%3A01").resolve(
  makeResp(true, 200, { key: "w:bb:01", facts: { ssid: "TARGET" }, note: "server-v2", watch: true, hist: [] })
);
await flush();
const afterDirtyRefresh = {
  note: els.dwN.value,
  dirty: DW_NOTE_DIRTY,
  watchBtn: els.dwS.textContent
};

// 2. Save note via #dwNB clears DW_NOTE_DIRTY
els.dwNB.onclick();
popFetch("/api/action").resolve(makeResp(true, 200, { ok: true }));
await flush();
const dirtyAfterSave = DW_NOTE_DIRTY;

// 3. Focused #dwN (even when clean) is preserved during refresh
document.activeElement = els.dwN;
openDrawer("w:bb:01", { refresh: true });
popFetch("/api/contact?key=w%3Abb%3A01").resolve(
  makeResp(true, 200, { key: "w:bb:01", facts: { ssid: "TARGET" }, note: "server-v3", watch: true, hist: [] })
);
await flush();
const noteWhileFocused = els.dwN.value;

// 4. Unfocused #dwN with non-empty #dwNErr preserves error banner during refresh
document.activeElement = null;
setFieldError(els.dwN, els.dwNErr, "Failed to save note: unauthorized", { focus: false });
openDrawer("w:bb:01", { refresh: true });
popFetch("/api/contact?key=w%3Abb%3A01").resolve(
  makeResp(true, 200, { key: "w:bb:01", facts: { ssid: "TARGET" }, note: "server-v4", watch: true, hist: [] })
);
await flush();
const afterErrorRefresh = {
  note: els.dwN.value,
  err: els.dwNErr.textContent
};

// 5. Clean, unfocused #dwN with empty #dwNErr updates on refresh
clearFieldError(els.dwN, els.dwNErr);
openDrawer("w:bb:01", { refresh: true });
popFetch("/api/contact?key=w%3Abb%3A01").resolve(
  makeResp(true, 200, { key: "w:bb:01", facts: { ssid: "TARGET" }, note: "server-v5", watch: true, hist: [] })
);
await flush();
const afterCleanRefresh = {
  note: els.dwN.value,
  err: els.dwNErr.textContent,
  dirty: DW_NOTE_DIRTY
};

console.log(JSON.stringify({
  dirtyAfterInput: dirtyAfterInput,
  afterDirtyRefresh: afterDirtyRefresh,
  dirtyAfterSave: dirtyAfterSave,
  noteWhileFocused: noteWhileFocused,
  afterErrorRefresh: afterErrorRefresh,
  afterCleanRefresh: afterCleanRefresh
}));
"""
        )
        self.assertTrue(res["dirtyAfterInput"])
        self.assertEqual(res["afterDirtyRefresh"]["note"], "unsaved draft")
        self.assertTrue(res["afterDirtyRefresh"]["dirty"])
        self.assertEqual(res["afterDirtyRefresh"]["watchBtn"], "UNWATCH")
        self.assertFalse(res["dirtyAfterSave"])
        self.assertEqual(res["noteWhileFocused"], "unsaved draft")
        self.assertEqual(res["afterErrorRefresh"]["note"], "unsaved draft")
        self.assertEqual(res["afterErrorRefresh"]["err"], "Failed to save note: unauthorized")
        self.assertEqual(res["afterCleanRefresh"]["note"], "server-v5")
        self.assertEqual(res["afterCleanRefresh"]["err"], "")
        self.assertFalse(res["afterCleanRefresh"]["dirty"])

    def test_fm_meta_304_refreshes_open_drawer_without_calling_render(self):
        res = _run_node_harness(
            r"""
M = { state: {} };
openDrawer("w:304:01");
popFetch("/api/contact?key=w%3A304%3A01").resolve(
  makeResp(true, 200, {
    key: "w:304:01",
    facts: { ssid: "AP-304", bssid: "aa:bb:cc:dd:ee:01", chan: 6, mhz: 2437, rssi: -70 },
    note: "note-v1",
    watch: false,
    hist: []
  })
);
await flush();

// Prime meta state via HTTP 200
fm();
popFetch("/api/meta").resolve(makeResp(true, 200, { watch: ["w:304:01"], occ: { "w:304:01": 3 }, presence_1h: 2 }));
popFetch("/api/hists").resolve(makeResp(true, 200, {}));
await flush();
popFetch("/api/contact?key=w%3A304%3A01").resolve(
  makeResp(true, 200, {
    key: "w:304:01",
    facts: { ssid: "AP-304", bssid: "aa:bb:cc:dd:ee:01", chan: 6, mhz: 2437, rssi: -70 },
    note: "note-v1",
    watch: true,
    hist: []
  })
);
await flush();

// 1. /api/meta returns HTTP 304 while drawer is open -> must refresh drawer without calling render() or mutating WATCH/OCC/PRES
renderCount = 0;
fetchLog.length = 0;
fm();
popFetch("/api/meta").resolve(makeResp(false, 304, null));
popFetch("/api/hists").resolve(makeResp(false, 304, null));
await flush();
const refreshReq = popFetch("/api/contact?key=w%3A304%3A01");
refreshReq.resolve(
  makeResp(true, 200, {
    key: "w:304:01",
    facts: { ssid: "AP-304", bssid: "aa:bb:cc:dd:ee:01", chan: 6, mhz: 2437, rssi: -58 },
    note: "note-v2",
    watch: true,
    hist: []
  })
);
await flush();
const afterMeta304Open = {
  renderCount: renderCount,
  refreshUrl: refreshReq.url,
  note: els.dwN.value,
  html: els.dwB.innerHTML,
  watchHasKey: !!WATCH["w:304:01"],
  occVal: OCC["w:304:01"],
  pres: PRES
};

// 2. Dirty unsaved note is preserved across /api/meta 304 refresh
els.dwN.value = "unsaved-304-draft";
els.dwN.dispatch("input");
renderCount = 0;
fetchLog.length = 0;
fm();
popFetch("/api/meta").resolve(makeResp(false, 304, null));
popFetch("/api/hists").resolve(makeResp(false, 304, null));
await flush();
popFetch("/api/contact?key=w%3A304%3A01").resolve(
  makeResp(true, 200, {
    key: "w:304:01",
    facts: { ssid: "AP-304", bssid: "aa:bb:cc:dd:ee:01", chan: 6, mhz: 2437, rssi: -52 },
    note: "note-v3",
    watch: true,
    hist: []
  })
);
await flush();
const afterDirtyMeta304 = {
  renderCount: renderCount,
  note: els.dwN.value,
  dirty: DW_NOTE_DIRTY,
  html: els.dwB.innerHTML
};

// 3. When DRAW_PENDING is true (manual switch in flight), /api/meta 304 skips drawer refresh
openDrawer("w:304:02");
const pendingSwitch = popFetch("/api/contact?key=w%3A304%3A02");
renderCount = 0;
fetchLog.length = 0;
fm();
popFetch("/api/meta").resolve(makeResp(false, 304, null));
popFetch("/api/hists").resolve(makeResp(false, 304, null));
await flush();
const pendingContactFetches = fetchLog.filter(function(x) { return x.url.indexOf("/api/contact") === 0; }).length;
const pendingRenderCount = renderCount;
pendingSwitch.resolve(makeResp(false, 500, { err: "cancelled" }));
await flush();

// 4. When drawer is hidden, /api/meta 304 skips drawer refresh
els.drawer.style.display = "none";
renderCount = 0;
fetchLog.length = 0;
fm();
popFetch("/api/meta").resolve(makeResp(false, 304, null));
popFetch("/api/hists").resolve(makeResp(false, 304, null));
await flush();
const hiddenContactFetches = fetchLog.filter(function(x) { return x.url.indexOf("/api/contact") === 0; }).length;
const hiddenRenderCount = renderCount;

console.log(JSON.stringify({
  afterMeta304Open: afterMeta304Open,
  afterDirtyMeta304: afterDirtyMeta304,
  pendingContactFetches: pendingContactFetches,
  pendingRenderCount: pendingRenderCount,
  hiddenContactFetches: hiddenContactFetches,
  hiddenRenderCount: hiddenRenderCount
}));
"""
        )
        self.assertEqual(res["afterMeta304Open"]["renderCount"], 0)
        self.assertEqual(res["afterMeta304Open"]["refreshUrl"], "/api/contact?key=w%3A304%3A01")
        self.assertEqual(res["afterMeta304Open"]["note"], "note-v2")
        self.assertIn("-58 dBm", res["afterMeta304Open"]["html"])
        self.assertTrue(res["afterMeta304Open"]["watchHasKey"])
        self.assertEqual(res["afterMeta304Open"]["occVal"], 3)
        self.assertEqual(res["afterMeta304Open"]["pres"], 2)

        self.assertEqual(res["afterDirtyMeta304"]["renderCount"], 0)
        self.assertEqual(res["afterDirtyMeta304"]["note"], "unsaved-304-draft")
        self.assertTrue(res["afterDirtyMeta304"]["dirty"])
        self.assertIn("-52 dBm", res["afterDirtyMeta304"]["html"])

        self.assertEqual(res["pendingContactFetches"], 0)
        self.assertEqual(res["pendingRenderCount"], 0)
        self.assertEqual(res["hiddenContactFetches"], 0)
        self.assertEqual(res["hiddenRenderCount"], 0)

    def test_watch_toggle_handles_auth_http_and_network_errors_without_focus_or_fm(self):
        res = _run_node_harness(
            r"""
openDrawer("w:cc:01");
popFetch("/api/contact?key=w%3Acc%3A01").resolve(
  makeResp(true, 200, { key: "w:cc:01", facts: { ssid: "WATCH-AP" }, note: "keep-me", watch: false, hist: [] })
);
await flush();

els.dwN.value = "operator draft";
els.dwN.dispatch("input");
els.dwN.focusCount = 0;
document.activeElement = null;

// 1. HTTP 200 with {ok: false, err: "unauthorized"}
fetchLog.length = 0;
els.dwS.onclick();
popFetch("/api/action").resolve(makeResp(true, 200, { ok: false, err: "unauthorized" }));
await flush();
const authErr = {
  err: els.dwNErr.textContent,
  watch: DW.watch,
  btn: els.dwS.textContent,
  note: els.dwN.value,
  focusCount: els.dwN.focusCount,
  calledMeta: fetchLog.some(function(x) { return x.url === "/api/meta"; })
};

// 2. HTTP 400 error without JSON body
fetchLog.length = 0;
els.dwS.onclick();
popFetch("/api/action").resolve(makeResp(false, 400, null, true));
await flush();
const httpErr = {
  err: els.dwNErr.textContent,
  watch: DW.watch,
  btn: els.dwS.textContent,
  focusCount: els.dwN.focusCount,
  calledMeta: fetchLog.some(function(x) { return x.url === "/api/meta"; })
};

// 3. Network rejection (.catch)
fetchLog.length = 0;
els.dwS.onclick();
popFetch("/api/action").reject(new Error("offline"));
await flush();
const netErr = {
  err: els.dwNErr.textContent,
  watch: DW.watch,
  btn: els.dwS.textContent,
  focusCount: els.dwN.focusCount,
  calledMeta: fetchLog.some(function(x) { return x.url === "/api/meta"; })
};

console.log(JSON.stringify({ authErr: authErr, httpErr: httpErr, netErr: netErr }));
"""
        )
        self.assertIn("unauthorized", res["authErr"]["err"])
        self.assertFalse(res["authErr"]["watch"])
        self.assertEqual(res["authErr"]["btn"], "WATCH *")
        self.assertEqual(res["authErr"]["note"], "operator draft")
        self.assertEqual(res["authErr"]["focusCount"], 0)
        self.assertFalse(res["authErr"]["calledMeta"])

        self.assertIn("400", res["httpErr"]["err"])
        self.assertFalse(res["httpErr"]["watch"])
        self.assertEqual(res["httpErr"]["btn"], "WATCH *")
        self.assertEqual(res["httpErr"]["focusCount"], 0)
        self.assertFalse(res["httpErr"]["calledMeta"])

        self.assertIn("Network error", res["netErr"]["err"])
        self.assertFalse(res["netErr"]["watch"])
        self.assertEqual(res["netErr"]["btn"], "WATCH *")
        self.assertEqual(res["netErr"]["focusCount"], 0)
        self.assertFalse(res["netErr"]["calledMeta"])

    def test_watch_toggle_success_and_contact_switch_guard(self):
        res = _run_node_harness(
            r"""
openDrawer("w:dd:01");
popFetch("/api/contact?key=w%3Add%3A01").resolve(
  makeResp(true, 200, { key: "w:dd:01", facts: { ssid: "AP-ONE" }, note: "", watch: false, hist: [] })
);
await flush();

// 1. Successful watch_add updates DW.watch, #dwS, and triggers fm()
fetchLog.length = 0;
els.dwS.onclick();
const act1 = popFetch("/api/action");
const act1Body = JSON.parse(act1.opts.body);
act1.resolve(makeResp(true, 200, { ok: true }));
await flush();
const afterSuccess = {
  action: act1Body.action,
  key: act1Body.key,
  watch: DW.watch,
  btn: els.dwS.textContent,
  err: els.dwNErr.textContent,
  calledMeta: fetchLog.some(function(x) { return x.url === "/api/meta"; })
};
// Drain fm() fetches
popFetch("/api/meta").resolve(makeResp(true, 200, { watch: ["w:dd:01"], occ: {}, presence_1h: 0 }));
popFetch("/api/hists").resolve(makeResp(true, 200, {}));
await flush();
popFetch("/api/contact?key=w%3Add%3A01").resolve(
  makeResp(true, 200, { key: "w:dd:01", facts: { ssid: "AP-ONE" }, note: "", watch: true, hist: [] })
);
await flush();

// 2. Operator clicks watch_del on AP-ONE, then switches to AP-TWO before it resolves
els.dwS.onclick();
const act2 = popFetch("/api/action");
openDrawer("w:dd:02");
popFetch("/api/contact?key=w%3Add%3A02").resolve(
  makeResp(true, 200, { key: "w:dd:02", facts: { ssid: "AP-TWO" }, note: "", watch: true, hist: [] })
);
await flush();

// Now AP-ONE's watch_del resolves; must NOT mutate AP-TWO's DW.watch or #dwS
act2.resolve(makeResp(true, 200, { ok: true }));
await flush();

console.log(JSON.stringify({
  afterSuccess: afterSuccess,
  afterSwitchWatchResolve: {
    key: DW.key,
    watch: DW.watch,
    btn: els.dwS.textContent
  }
}));
"""
        )
        self.assertEqual(res["afterSuccess"]["action"], "watch_add")
        self.assertEqual(res["afterSuccess"]["key"], "w:dd:01")
        self.assertTrue(res["afterSuccess"]["watch"])
        self.assertEqual(res["afterSuccess"]["btn"], "UNWATCH")
        self.assertEqual(res["afterSuccess"]["err"], "")
        self.assertTrue(res["afterSuccess"]["calledMeta"])

        self.assertEqual(res["afterSwitchWatchResolve"]["key"], "w:dd:02")
        self.assertTrue(res["afterSwitchWatchResolve"]["watch"])
        self.assertEqual(res["afterSwitchWatchResolve"]["btn"], "UNWATCH")

    def test_note_save_trims_whitespace_calls_fetchins_and_toasts_errors(self):
        res = _run_node_harness(
            r"""
let fetchInsCalls = 0;
global.fetchINS = function() { fetchInsCalls++; };

openDrawer("w:nn:01");
popFetch("/api/contact?key=w%3Ann%3A01").resolve(
  makeResp(true, 200, { key: "w:nn:01", facts: { ssid: "NOTE-AP" }, note: "old label", watch: false, hist: [] })
);
await flush();

// 1. Saving whitespace-only note trims to "" before posting, clears dirty, toasts, and calls fetchINS()
els.dwN.value = "   \t  ";
els.dwN.dispatch("input");
toasts.length = 0;
fetchInsCalls = 0;
els.dwNB.onclick();
const reqTrimEmpty = popFetch("/api/action");
const bodyTrimEmpty = JSON.parse(reqTrimEmpty.opts.body);
reqTrimEmpty.resolve(makeResp(true, 200, { ok: true }));
await flush();
const afterWhitespaceSave = {
  body: bodyTrimEmpty,
  inputVal: els.dwN.value,
  dirty: DW_NOTE_DIRTY,
  toasts: toasts.slice(),
  fetchInsCalls: fetchInsCalls
};

// 2. Saving padded label trims surrounding whitespace
els.dwN.value = "  Front Gate  ";
els.dwN.dispatch("input");
toasts.length = 0;
fetchInsCalls = 0;
els.dwNB.onclick();
const reqTrimLabel = popFetch("/api/action");
const bodyTrimLabel = JSON.parse(reqTrimLabel.opts.body);
reqTrimLabel.resolve(makeResp(true, 200, { ok: true }));
await flush();
const afterLabelSave = {
  body: bodyTrimLabel,
  inputVal: els.dwN.value,
  dirty: DW_NOTE_DIRTY,
  toasts: toasts.slice(),
  fetchInsCalls: fetchInsCalls
};

// 3. HTTP 500 error shows failure toast (not "note saved") and skips fetchINS()
els.dwN.value = "new label";
els.dwN.dispatch("input");
toasts.length = 0;
fetchInsCalls = 0;
els.dwNB.onclick();
popFetch("/api/action").resolve(makeResp(false, 500, { ok: false, err: "db locked" }));
await flush();
const afterHttpErr = {
  err: els.dwNErr.textContent,
  toasts: toasts.slice(),
  fetchInsCalls: fetchInsCalls
};

// 4. HTTP 200 with {ok: false} shows failure toast (not "note saved") and skips fetchINS()
toasts.length = 0;
fetchInsCalls = 0;
els.dwNB.onclick();
popFetch("/api/action").resolve(makeResp(true, 200, { ok: false, err: "unauthorized" }));
await flush();
const afterApiFalse = {
  err: els.dwNErr.textContent,
  toasts: toasts.slice(),
  fetchInsCalls: fetchInsCalls
};

// 5. Network rejection shows failure toast (not "note saved") and skips fetchINS()
toasts.length = 0;
fetchInsCalls = 0;
els.dwNB.onclick();
popFetch("/api/action").reject(new Error("offline"));
await flush();
const afterNetErr = {
  err: els.dwNErr.textContent,
  toasts: toasts.slice(),
  fetchInsCalls: fetchInsCalls
};

console.log(JSON.stringify({
  afterWhitespaceSave: afterWhitespaceSave,
  afterLabelSave: afterLabelSave,
  afterHttpErr: afterHttpErr,
  afterApiFalse: afterApiFalse,
  afterNetErr: afterNetErr
}));
"""
        )
        self.assertEqual(res["afterWhitespaceSave"]["body"], {"action": "note_set", "key": "w:nn:01", "txt": ""})
        self.assertEqual(res["afterWhitespaceSave"]["inputVal"], "")
        self.assertFalse(res["afterWhitespaceSave"]["dirty"])
        self.assertEqual(res["afterWhitespaceSave"]["toasts"], ["note saved"])
        self.assertEqual(res["afterWhitespaceSave"]["fetchInsCalls"], 1)

        self.assertEqual(res["afterLabelSave"]["body"], {"action": "note_set", "key": "w:nn:01", "txt": "Front Gate"})
        self.assertEqual(res["afterLabelSave"]["inputVal"], "Front Gate")
        self.assertFalse(res["afterLabelSave"]["dirty"])
        self.assertEqual(res["afterLabelSave"]["toasts"], ["note saved"])
        self.assertEqual(res["afterLabelSave"]["fetchInsCalls"], 1)

        self.assertIn("db locked", res["afterHttpErr"]["err"])
        self.assertEqual(len(res["afterHttpErr"]["toasts"]), 1)
        self.assertIn("db locked", res["afterHttpErr"]["toasts"][0])
        self.assertNotIn("note saved", res["afterHttpErr"]["toasts"])
        self.assertEqual(res["afterHttpErr"]["fetchInsCalls"], 0)

        self.assertIn("unauthorized", res["afterApiFalse"]["err"])
        self.assertEqual(len(res["afterApiFalse"]["toasts"]), 1)
        self.assertIn("unauthorized", res["afterApiFalse"]["toasts"][0])
        self.assertNotIn("note saved", res["afterApiFalse"]["toasts"])
        self.assertEqual(res["afterApiFalse"]["fetchInsCalls"], 0)

        self.assertIn("Network error", res["afterNetErr"]["err"])
        self.assertEqual(len(res["afterNetErr"]["toasts"]), 1)
        self.assertIn("Network error", res["afterNetErr"]["toasts"][0])
        self.assertNotIn("note saved", res["afterNetErr"]["toasts"])
        self.assertEqual(res["afterNetErr"]["fetchInsCalls"], 0)

    def test_closed_drawer_fetch_errors_leave_state_clean_and_toast(self):
        res = _run_node_harness(
            r"""
const results = {};

// 1. HTTP 500 with JSON err from closed drawer
openDrawer("w:ee:01");
const inFlightClosed = {
  DRAWK: DRAWK,
  DW: DW,
  DRAW_PENDING: DRAW_PENDING,
  opState: computeOpState(2, null, 0)
};
popFetch("/api/contact?key=w%3Aee%3A01").resolve(makeResp(false, 500, { err: "db locked" }));
await flush();
results.http500Json = {
  DRAWK: DRAWK,
  DW: DW,
  DRAW_PENDING: DRAW_PENDING,
  DW_NOTE_DIRTY: DW_NOTE_DIRTY,
  display: els.drawer.style.display,
  opState: computeOpState(2, null, 0),
  toast: toasts[toasts.length - 1]
};

// 2. HTTP 500 with invalid JSON body
openDrawer("w:ee:02");
popFetch("/api/contact?key=w%3Aee%3A02").resolve(makeResp(false, 500, null, true));
await flush();
results.http500BadJson = {
  DRAWK: DRAWK,
  DRAW_PENDING: DRAW_PENDING,
  display: els.drawer.style.display,
  toast: toasts[toasts.length - 1]
};

// 3. HTTP 200 with invalid JSON
openDrawer("w:ee:03");
popFetch("/api/contact?key=w%3Aee%3A03").resolve(makeResp(true, 200, null, true));
await flush();
results.invalidJson = {
  DRAWK: DRAWK,
  DRAW_PENDING: DRAW_PENDING,
  display: els.drawer.style.display,
  toast: toasts[toasts.length - 1]
};

// 4. HTTP 200 with error payload / missing key
openDrawer("w:ee:04");
popFetch("/api/contact?key=w%3Aee%3A04").resolve(makeResp(true, 200, { err: "contact missing" }));
await flush();
results.errorPayload = {
  DRAWK: DRAWK,
  DRAW_PENDING: DRAW_PENDING,
  display: els.drawer.style.display,
  toast: toasts[toasts.length - 1]
};

// 5. Network rejection from closed drawer
openDrawer("w:ee:05");
popFetch("/api/contact?key=w%3Aee%3A05").reject(new Error("offline"));
await flush();
results.networkErr = {
  DRAWK: DRAWK,
  DW: DW,
  DRAW_PENDING: DRAW_PENDING,
  display: els.drawer.style.display,
  opState: computeOpState(2, null, 0),
  toast: toasts[toasts.length - 1]
};

// 6. eyeTick must still work after failed lookup from closed drawer
EYE = true;
mockContacts = [{ skey: "w:ee:99" }];
const nowS = Math.floor(Date.now() / 1000);
HISTS = { "w:ee:99": [[nowS - 90, -80], [nowS - 60, -70], [nowS - 30, -65], [nowS - 5, -55]] };
fetchLog.length = 0;
eyeTick();
results.eyeTriggeredUrl = fetchLog.length ? fetchLog[0].url : null;
results.eyePending = DRAW_PENDING;

// Clean up pending eyeTick fetch
popFetch("/api/contact?key=w%3Aee%3A99").resolve(
  makeResp(true, 200, { key: "w:ee:99", facts: { ssid: "EYE-AP" }, note: "", watch: false, hist: [] })
);
await flush();
results.eyeOpenedKey = DRAWK;

console.log(JSON.stringify({ inFlightClosed: inFlightClosed, results: results }));
"""
        )
        self.assertIsNone(res["inFlightClosed"]["DRAWK"])
        self.assertIsNone(res["inFlightClosed"]["DW"])
        self.assertTrue(res["inFlightClosed"]["DRAW_PENDING"])
        self.assertEqual(res["inFlightClosed"]["opState"], "TRACKING 2")

        r = res["results"]
        self.assertIsNone(r["http500Json"]["DRAWK"])
        self.assertIsNone(r["http500Json"]["DW"])
        self.assertFalse(r["http500Json"]["DRAW_PENDING"])
        self.assertFalse(r["http500Json"]["DW_NOTE_DIRTY"])
        self.assertEqual(r["http500Json"]["display"], "none")
        self.assertEqual(r["http500Json"]["opState"], "TRACKING 2")
        self.assertEqual(r["http500Json"]["toast"], "CONTACT LOAD FAILED (HTTP 500: db locked)")

        self.assertIsNone(r["http500BadJson"]["DRAWK"])
        self.assertFalse(r["http500BadJson"]["DRAW_PENDING"])
        self.assertEqual(r["http500BadJson"]["display"], "none")
        self.assertEqual(r["http500BadJson"]["toast"], "CONTACT LOAD FAILED (HTTP 500)")

        self.assertIsNone(r["invalidJson"]["DRAWK"])
        self.assertFalse(r["invalidJson"]["DRAW_PENDING"])
        self.assertEqual(r["invalidJson"]["display"], "none")
        self.assertEqual(r["invalidJson"]["toast"], "CONTACT LOAD FAILED (invalid JSON)")

        self.assertIsNone(r["errorPayload"]["DRAWK"])
        self.assertFalse(r["errorPayload"]["DRAW_PENDING"])
        self.assertEqual(r["errorPayload"]["display"], "none")
        self.assertEqual(r["errorPayload"]["toast"], "CONTACT LOAD FAILED (contact missing)")

        self.assertIsNone(r["networkErr"]["DRAWK"])
        self.assertIsNone(r["networkErr"]["DW"])
        self.assertFalse(r["networkErr"]["DRAW_PENDING"])
        self.assertEqual(r["networkErr"]["display"], "none")
        self.assertEqual(r["networkErr"]["opState"], "TRACKING 2")
        self.assertEqual(r["networkErr"]["toast"], "CONTACT LOAD FAILED (network error)")

        self.assertEqual(r["eyeTriggeredUrl"], "/api/contact?key=w%3Aee%3A99")
        self.assertTrue(r["eyePending"])
        self.assertEqual(r["eyeOpenedKey"], "w:ee:99")

    def test_open_drawer_switch_failures_preserve_active_contact_dirty_note_and_fm_refresh(self):
        res = _run_node_harness(
            r"""
// Open contact A and dirty its note
openDrawer("w:aa:01");
popFetch("/api/contact?key=w%3Aaa%3A01").resolve(
  makeResp(true, 200, { key: "w:aa:01", facts: { ssid: "CONTACT-A" }, note: "orig-a", watch: false, hist: [] })
);
await flush();
els.dwN.value = "unsaved-a";
els.dwN.dispatch("input");

// Start switching from A to B
openDrawer("w:bb:02");
const reqB1 = popFetch("/api/contact?key=w%3Abb%3A02");
const whileSwitching = {
  DRAWK: DRAWK,
  DW_key: DW && DW.key,
  DRAW_PENDING: DRAW_PENDING,
  DW_NOTE_DIRTY: DW_NOTE_DIRTY
};

// Periodic fm() ticks while B is in-flight: must NOT start a refresh for A or cancel B
fetchLog.length = 0;
fm();
popFetch("/api/meta").resolve(makeResp(true, 200, { watch: [], occ: {}, presence_1h: 1 }));
popFetch("/api/hists").resolve(makeResp(true, 200, {}));
await flush();
const fmWhilePendingContactFetches = fetchLog.filter(function(x) { return x.url.indexOf("/api/contact") === 0; }).length;

// B fails with HTTP 500
toasts.length = 0;
reqB1.resolve(makeResp(false, 500, { err: "timeout" }));
await flush();
const afterHttp500 = {
  DRAWK: DRAWK,
  DW_key: DW && DW.key,
  DRAW_PENDING: DRAW_PENDING,
  DW_NOTE_DIRTY: DW_NOTE_DIRTY,
  note: els.dwN.value,
  title: els.dwT.textContent,
  display: els.drawer.style.display,
  toast: toasts[0] || null
};

// Next fm() tick must refresh A (not B!) and preserve dirty note
fetchLog.length = 0;
fm();
popFetch("/api/meta").resolve(makeResp(true, 200, { watch: ["w:aa:01"], occ: {}, presence_1h: 1 }));
popFetch("/api/hists").resolve(makeResp(true, 200, {}));
await flush();
const refreshReq = popFetch("/api/contact?key=w%3Aaa%3A01");
const fmRefreshUrl = refreshReq.url;
refreshReq.resolve(
  makeResp(true, 200, { key: "w:aa:01", facts: { ssid: "CONTACT-A" }, note: "server-a-v2", watch: true, hist: [] })
);
await flush();
const afterFmRefreshA = {
  DRAWK: DRAWK,
  note: els.dwN.value,
  dirty: DW_NOTE_DIRTY,
  watchBtn: els.dwS.textContent
};

// Switch from A to B fails with invalid JSON
toasts.length = 0;
openDrawer("w:bb:02");
popFetch("/api/contact?key=w%3Abb%3A02").resolve(makeResp(true, 200, null, true));
await flush();
const afterBadJson = {
  DRAWK: DRAWK,
  DW_key: DW && DW.key,
  DRAW_PENDING: DRAW_PENDING,
  DW_NOTE_DIRTY: DW_NOTE_DIRTY,
  note: els.dwN.value,
  toast: toasts[0] || null
};

// Switch from A to B fails with network rejection
toasts.length = 0;
openDrawer("w:bb:02");
popFetch("/api/contact?key=w%3Abb%3A02").reject(new Error("net down"));
await flush();
const afterNetErr = {
  DRAWK: DRAWK,
  DW_key: DW && DW.key,
  DRAW_PENDING: DRAW_PENDING,
  DW_NOTE_DIRTY: DW_NOTE_DIRTY,
  note: els.dwN.value,
  toast: toasts[0] || null
};

console.log(JSON.stringify({
  whileSwitching: whileSwitching,
  fmWhilePendingContactFetches: fmWhilePendingContactFetches,
  afterHttp500: afterHttp500,
  fmRefreshUrl: fmRefreshUrl,
  afterFmRefreshA: afterFmRefreshA,
  afterBadJson: afterBadJson,
  afterNetErr: afterNetErr
}));
"""
        )
        self.assertEqual(res["whileSwitching"]["DRAWK"], "w:aa:01")
        self.assertEqual(res["whileSwitching"]["DW_key"], "w:aa:01")
        self.assertTrue(res["whileSwitching"]["DRAW_PENDING"])
        self.assertTrue(res["whileSwitching"]["DW_NOTE_DIRTY"])
        self.assertEqual(res["fmWhilePendingContactFetches"], 0)

        self.assertEqual(res["afterHttp500"]["DRAWK"], "w:aa:01")
        self.assertEqual(res["afterHttp500"]["DW_key"], "w:aa:01")
        self.assertFalse(res["afterHttp500"]["DRAW_PENDING"])
        self.assertTrue(res["afterHttp500"]["DW_NOTE_DIRTY"])
        self.assertEqual(res["afterHttp500"]["note"], "unsaved-a")
        self.assertEqual(res["afterHttp500"]["title"], "CONTACT-A")
        self.assertEqual(res["afterHttp500"]["display"], "block")
        self.assertEqual(res["afterHttp500"]["toast"], "CONTACT LOAD FAILED (HTTP 500: timeout)")

        self.assertEqual(res["fmRefreshUrl"], "/api/contact?key=w%3Aaa%3A01")
        self.assertEqual(res["afterFmRefreshA"]["DRAWK"], "w:aa:01")
        self.assertEqual(res["afterFmRefreshA"]["note"], "unsaved-a")
        self.assertTrue(res["afterFmRefreshA"]["dirty"])
        self.assertEqual(res["afterFmRefreshA"]["watchBtn"], "UNWATCH")

        self.assertEqual(res["afterBadJson"]["DRAWK"], "w:aa:01")
        self.assertEqual(res["afterBadJson"]["DW_key"], "w:aa:01")
        self.assertFalse(res["afterBadJson"]["DRAW_PENDING"])
        self.assertTrue(res["afterBadJson"]["DW_NOTE_DIRTY"])
        self.assertEqual(res["afterBadJson"]["note"], "unsaved-a")
        self.assertEqual(res["afterBadJson"]["toast"], "CONTACT LOAD FAILED (invalid JSON)")

        self.assertEqual(res["afterNetErr"]["DRAWK"], "w:aa:01")
        self.assertEqual(res["afterNetErr"]["DW_key"], "w:aa:01")
        self.assertFalse(res["afterNetErr"]["DRAW_PENDING"])
        self.assertTrue(res["afterNetErr"]["DW_NOTE_DIRTY"])
        self.assertEqual(res["afterNetErr"]["note"], "unsaved-a")
        self.assertEqual(res["afterNetErr"]["toast"], "CONTACT LOAD FAILED (network error)")

    def test_stale_failure_and_silent_refresh_failure_suppress_toast_and_preserve_newer_open(self):
        res = _run_node_harness(
            r"""
// 1. User clicks A then quickly clicks B; A fails after B starts
openDrawer("w:aa:01");
const reqA = popFetch("/api/contact?key=w%3Aaa%3A01");
openDrawer("w:bb:02");
const reqB = popFetch("/api/contact?key=w%3Abb%3A02");

toasts.length = 0;
reqA.resolve(makeResp(false, 500, { err: "boom" }));
await flush();
const afterStaleAError = {
  toasts: toasts.slice(),
  DRAW_PENDING: DRAW_PENDING,
  DRAWK: DRAWK
};

// B resolves and opens cleanly
reqB.resolve(makeResp(true, 200, { key: "w:bb:02", facts: { ssid: "CONTACT-B" }, note: "nb", watch: false, hist: [] }));
await flush();
const afterBSuccess = {
  DRAWK: DRAWK,
  DW_key: DW && DW.key,
  DRAW_PENDING: DRAW_PENDING,
  display: els.drawer.style.display,
  toasts: toasts.slice()
};

// 2. Stale network failure after closeDrawer emits no toast
openDrawer("w:cc:03");
const reqC = popFetch("/api/contact?key=w%3Acc%3A03");
closeDrawer();
toasts.length = 0;
reqC.reject(new Error("aborted"));
await flush();
const afterCloseStaleNetErr = {
  toasts: toasts.slice(),
  DRAWK: DRAWK,
  DRAW_PENDING: DRAW_PENDING,
  display: els.drawer.style.display
};

// 3. Re-open B, then silent refresh failures (HTTP 500 and network error) emit NO toast
openDrawer("w:bb:02");
popFetch("/api/contact?key=w%3Abb%3A02").resolve(
  makeResp(true, 200, { key: "w:bb:02", facts: { ssid: "CONTACT-B" }, note: "nb", watch: false, hist: [] })
);
await flush();
toasts.length = 0;

openDrawer("w:bb:02", { refresh: true });
popFetch("/api/contact?key=w%3Abb%3A02").resolve(makeResp(false, 500, { err: "transient" }));
await flush();

openDrawer("w:bb:02", { refresh: true });
popFetch("/api/contact?key=w%3Abb%3A02").reject(new Error("transient net"));
await flush();

const afterSilentRefreshErrors = {
  toasts: toasts.slice(),
  DRAWK: DRAWK,
  DW_key: DW && DW.key,
  display: els.drawer.style.display
};

console.log(JSON.stringify({
  afterStaleAError: afterStaleAError,
  afterBSuccess: afterBSuccess,
  afterCloseStaleNetErr: afterCloseStaleNetErr,
  afterSilentRefreshErrors: afterSilentRefreshErrors
}));
"""
        )
        self.assertEqual(res["afterStaleAError"]["toasts"], [])
        self.assertTrue(res["afterStaleAError"]["DRAW_PENDING"])
        self.assertIsNone(res["afterStaleAError"]["DRAWK"])

        self.assertEqual(res["afterBSuccess"]["DRAWK"], "w:bb:02")
        self.assertEqual(res["afterBSuccess"]["DW_key"], "w:bb:02")
        self.assertFalse(res["afterBSuccess"]["DRAW_PENDING"])
        self.assertEqual(res["afterBSuccess"]["display"], "block")
        self.assertEqual(res["afterBSuccess"]["toasts"], [])

        self.assertEqual(res["afterCloseStaleNetErr"]["toasts"], [])
        self.assertIsNone(res["afterCloseStaleNetErr"]["DRAWK"])
        self.assertFalse(res["afterCloseStaleNetErr"]["DRAW_PENDING"])
        self.assertEqual(res["afterCloseStaleNetErr"]["display"], "none")

        self.assertEqual(res["afterSilentRefreshErrors"]["toasts"], [])
        self.assertEqual(res["afterSilentRefreshErrors"]["DRAWK"], "w:bb:02")
        self.assertEqual(res["afterSilentRefreshErrors"]["DW_key"], "w:bb:02")
        self.assertEqual(res["afterSilentRefreshErrors"]["display"], "block")

    def test_open_drawer_formats_lte_earfcn_and_preserves_wifi_channel(self):
        res = _run_node_harness(
            r"""
openDrawer("c:248");
popFetch("/api/contact?key=c%3A248").resolve(
  makeResp(true, 200, {
    key: "c:248",
    facts: {
      pci: 248,
      earfcn: 66786,
      mhz: 2145.0,
      rsrp: -95,
      rssi: -95,
      cell_id: 44123456,
      tac: 15432,
      mcc: "310",
      mnc: "410",
      first: 1700000000,
      last: 1700000500
    },
    note: "",
    watch: false,
    hist: [[1700000000, -100], [1700000500, -95]],
    active_days_7d: 1
  })
);
await flush();
const lteHtml = els.dwB.innerHTML;
const lteTitle = els.dwT.textContent;

openDrawer("c:0");
popFetch("/api/contact?key=c%3A0").resolve(
  makeResp(true, 200, {
    key: "c:0",
    facts: { pci: 0, earfcn: 0, mhz: 2110.0, rsrp: null, rssi: null },
    note: "",
    watch: false,
    hist: [],
    active_days_7d: 0
  })
);
await flush();
const lteZeroHtml = els.dwB.innerHTML;

openDrawer("w:aa:bb:cc:dd:ee:01");
popFetch("/api/contact?key=w%3Aaa%3Abb%3Acc%3Add%3Aee%3A01").resolve(
  makeResp(true, 200, {
    key: "w:aa:bb:cc:dd:ee:01",
    facts: { bssid: "aa:bb:cc:dd:ee:01", ssid: "HOME-AP", chan: 6, mhz: 2437, rssi: -55 },
    note: "",
    watch: false,
    hist: [],
    active_days_7d: 2
  })
);
await flush();
const wifiHtml = els.dwB.innerHTML;

console.log(JSON.stringify({
  lteTitle: lteTitle,
  lteHtml: lteHtml,
  lteZeroHtml: lteZeroHtml,
  wifiHtml: wifiHtml
}));
"""
        )
        self.assertEqual(res["lteTitle"], "C:248")
        self.assertIn("2145 MHz  EARFCN 66786", res["lteHtml"])
        self.assertNotIn("ch?", res["lteHtml"])
        self.assertIn("CELL ID", res["lteHtml"])
        self.assertIn("44123456", res["lteHtml"])
        self.assertIn("TAC", res["lteHtml"])
        self.assertIn("15432", res["lteHtml"])
        self.assertIn("310/410", res["lteHtml"])
        self.assertIn("-95 dBm", res["lteHtml"])

        self.assertIn("2110 MHz  EARFCN 0", res["lteZeroHtml"])
        self.assertNotIn("ch?", res["lteZeroHtml"])
        self.assertNotIn("RSSI", res["lteZeroHtml"])

        self.assertIn("2437 MHz  ch6", res["wifiHtml"])
        self.assertNotIn("EARFCN", res["wifiHtml"])

    def test_drawer_event_row_persists_across_fm_refresh_and_watch_toggle_and_clears_on_close_or_switch(self):
        res = _run_node_harness(
            r"""
const hitEvt = { rule: "CELL_RECONFIG", detail: "PCI 42 EARFCN 1300 n50", k: "L:42:1300" };
openDrawer("L:42:1300", { evt: hitEvt });
popFetch("/api/contact?key=L%3A42%3A1300").resolve(
  makeResp(true, 200, {
    key: "L:42:1300",
    facts: { pci: 42, earfcn: 1300, mhz: 1815.0 },
    note: "",
    watch: false,
    hist: []
  })
);
await flush();
const afterOpen = {
  DRAWK: DRAWK,
  DRAW_EVT: DRAW_EVT,
  html: els.dwB.innerHTML,
  btn: els.dwS.textContent
};

// 1. Periodic fm() refresh must preserve EVENT row and DRAW_EVT
fm();
popFetch("/api/meta").resolve(makeResp(true, 200, { watch: [], occ: {}, presence_1h: 1 }));
popFetch("/api/hists").resolve(makeResp(true, 200, {}));
await flush();
popFetch("/api/contact?key=L%3A42%3A1300").resolve(
  makeResp(true, 200, {
    key: "L:42:1300",
    facts: { pci: 42, earfcn: 1300, mhz: 1815.0 },
    note: "",
    watch: false,
    hist: []
  })
);
await flush();
const afterFmRefresh = {
  DRAWK: DRAWK,
  DRAW_EVT: DRAW_EVT,
  html: els.dwB.innerHTML
};

// 2. Clicking WATCH * triggers /api/action -> fm() -> openDrawer(DRAWK, {refresh:true}) and keeps EVENT row
els.dwS.onclick();
popFetch("/api/action").resolve(makeResp(true, 200, { ok: true }));
await flush();
popFetch("/api/meta").resolve(makeResp(true, 200, { watch: ["L:42:1300"], occ: {}, presence_1h: 1 }));
popFetch("/api/hists").resolve(makeResp(true, 200, {}));
await flush();
popFetch("/api/contact?key=L%3A42%3A1300").resolve(
  makeResp(true, 200, {
    key: "L:42:1300",
    facts: { pci: 42, earfcn: 1300, mhz: 1815.0 },
    note: "",
    watch: true,
    hist: []
  })
);
await flush();
const afterWatchToggle = {
  DRAWK: DRAWK,
  DRAW_EVT: DRAW_EVT,
  html: els.dwB.innerHTML,
  btn: els.dwS.textContent
};

// 3. Failed switch to another contact without evt must preserve active contact's DRAW_EVT
openDrawer("w:aa:bb:cc:dd:ee:01");
popFetch("/api/contact?key=w%3Aaa%3Abb%3Acc%3Add%3Aee%3A01").resolve(makeResp(false, 500, { err: "db busy" }));
await flush();
const afterFailedSwitch = {
  DRAWK: DRAWK,
  DRAW_EVT: DRAW_EVT,
  html: els.dwB.innerHTML
};

// 4. Successful switch to another contact without evt clears DRAW_EVT and omits EVENT row
openDrawer("w:aa:bb:cc:dd:ee:01");
popFetch("/api/contact?key=w%3Aaa%3Abb%3Acc%3Add%3Aee%3A01").resolve(
  makeResp(true, 200, {
    key: "w:aa:bb:cc:dd:ee:01",
    facts: { bssid: "aa:bb:cc:dd:ee:01", ssid: "OTHER-AP", chan: 6, mhz: 2437 },
    note: "",
    watch: false,
    hist: []
  })
);
await flush();
const afterSwitchNoEvt = {
  DRAWK: DRAWK,
  DRAW_EVT: DRAW_EVT,
  html: els.dwB.innerHTML
};

// 5. Re-open with evt then closeDrawer() clears DRAW_EVT to null
openDrawer("L:42:1300", { evt: hitEvt });
popFetch("/api/contact?key=L%3A42%3A1300").resolve(
  makeResp(true, 200, {
    key: "L:42:1300",
    facts: { pci: 42, earfcn: 1300, mhz: 1815.0 },
    note: "",
    watch: true,
    hist: []
  })
);
await flush();
closeDrawer();
const afterClose = {
  DRAWK: DRAWK,
  DRAW_EVT: DRAW_EVT,
  display: els.drawer.style.display
};

console.log(JSON.stringify({
  afterOpen: afterOpen,
  afterFmRefresh: afterFmRefresh,
  afterWatchToggle: afterWatchToggle,
  afterFailedSwitch: afterFailedSwitch,
  afterSwitchNoEvt: afterSwitchNoEvt,
  afterClose: afterClose
}));
"""
        )
        self.assertEqual(res["afterOpen"]["DRAWK"], "L:42:1300")
        self.assertEqual(res["afterOpen"]["DRAW_EVT"]["rule"], "CELL_RECONFIG")
        self.assertIn("EVENT", res["afterOpen"]["html"])
        self.assertIn("CELL_RECONFIG - PCI 42 EARFCN 1300 n50", res["afterOpen"]["html"])
        self.assertEqual(res["afterOpen"]["btn"], "WATCH *")

        self.assertEqual(res["afterFmRefresh"]["DRAW_EVT"]["rule"], "CELL_RECONFIG")
        self.assertIn("CELL_RECONFIG - PCI 42 EARFCN 1300 n50", res["afterFmRefresh"]["html"])

        self.assertEqual(res["afterWatchToggle"]["DRAW_EVT"]["rule"], "CELL_RECONFIG")
        self.assertIn("CELL_RECONFIG - PCI 42 EARFCN 1300 n50", res["afterWatchToggle"]["html"])
        self.assertEqual(res["afterWatchToggle"]["btn"], "UNWATCH")

        self.assertEqual(res["afterFailedSwitch"]["DRAWK"], "L:42:1300")
        self.assertEqual(res["afterFailedSwitch"]["DRAW_EVT"]["rule"], "CELL_RECONFIG")
        self.assertIn("CELL_RECONFIG - PCI 42 EARFCN 1300 n50", res["afterFailedSwitch"]["html"])

        self.assertEqual(res["afterSwitchNoEvt"]["DRAWK"], "w:aa:bb:cc:dd:ee:01")
        self.assertIsNone(res["afterSwitchNoEvt"]["DRAW_EVT"])
        self.assertNotIn(">EVENT<", res["afterSwitchNoEvt"]["html"])
        self.assertNotIn("CELL_RECONFIG", res["afterSwitchNoEvt"]["html"])

        self.assertIsNone(res["afterClose"]["DRAWK"])
        self.assertIsNone(res["afterClose"]["DRAW_EVT"])
        self.assertEqual(res["afterClose"]["display"], "none")

    def test_drawdw_replay_filters_future_samples_anchors_ticks_and_readout(self):
        html = _read_index_html()
        time_helpers = _extract_block(html, "function fmtDur(", "function fit(){}")
        draw_dw_src = _extract_block(html, "function drawDW(){", "\nfunction closeDrawer(){")
        combined = "\n".join([time_helpers, draw_dw_src])

        for label, src in [("time_helpers", time_helpers), ("drawDW", draw_dw_src)]:
            self.assertNotIn("=>", src, f"{label} must not use arrow functions")
            self.assertNotRegex(src, r"\b(let|const)\b", f"{label} must not use let/const")
            self.assertNotIn("`", src, f"{label} must not use template literals")

        scenario = r"""
const src = %s;
const NOW = 1766000000 * 1000;
const nowS = NOW / 1000;
var TM = { on: false, t: 0 };
var DW = null;

function makeRecorderCtx() {
  const texts = [];
  const moves = [];
  const lines = [];
  let strokes = 0;
  return {
    texts: texts,
    moves: moves,
    lines: lines,
    get strokes() { return strokes; },
    fillStyle: "",
    strokeStyle: "",
    lineWidth: 1,
    font: "",
    fillRect: function() {},
    strokeRect: function() {},
    beginPath: function() {},
    moveTo: function(x, y) { moves.push([x, y]); },
    lineTo: function(x, y) { lines.push([x, y]); },
    stroke: function() { strokes++; },
    fillText: function(txt, x, y) { texts.push({ txt: String(txt), x: x, y: y }); },
    measureText: function(txt) { return { width: String(txt).length * 6 }; }
  };
}

let activeCtx = makeRecorderCtx();
const dwC = {
  width: 860,
  height: 160,
  getContext: function() { return activeCtx; }
};
function $(id) { return id === "dwC" ? dwC : null; }

eval(src);

// 4 samples: two at/before -110m (including exact boundary ts === TM.t), two future samples
const hist = [
  [nowS - 7200, -82],
  [nowS - 6600, -70],
  [nowS - 1800, -52],
  [nowS, -40]
];
const origSnapshot = JSON.stringify(hist);
DW = { key: "w:aa:01", hist: hist };

// 1. Live mode: plots all 4 points, draws NOW tick, and live 0s ago readout
TM = { on: false, t: 0 };
activeCtx = makeRecorderCtx();
drawDW();
const liveTexts = activeCtx.texts.map(function(t) { return t.txt; });
const livePoints = activeCtx.moves.length + activeCtx.lines.length;

// 2. Replay at -110m (nowS - 6600): drops 2 future points, keeps boundary point, draws REPLAY tick and replay readout
TM = { on: true, t: nowS - 6600 };
activeCtx = makeRecorderCtx();
drawDW();
const replayTexts = activeCtx.texts.map(function(t) { return t.txt; });
const replayPoints = activeCtx.moves.length + activeCtx.lines.length;

// 3. Replay at -115m (nowS - 6900): only 1 sample <= TM.t -> replay empty state, no stroke
TM = { on: true, t: nowS - 6900 };
activeCtx = makeRecorderCtx();
drawDW();
const emptyReplayTexts = activeCtx.texts.map(function(t) { return t.txt; });
const emptyReplayStrokes = activeCtx.strokes;

// 4. Live mode with < 2 samples -> keeps live empty state message
TM = { on: false, t: 0 };
DW = { key: "w:aa:01", hist: [[nowS - 10, -60]] };
activeCtx = makeRecorderCtx();
drawDW();
const emptyLiveTexts = activeCtx.texts.map(function(t) { return t.txt; });

// 5. Fallback renderer without TSChart and without agoAt globals
const fallbackOnly = (function() {
  var TSChart = undefined;
  var agoAt = undefined;
  var NOW = 1766000000 * 1000;
  var TM = { on: true, t: nowS - 6600 };
  var DW = { key: "w:aa:01", hist: hist };
  var fbCtx = makeRecorderCtx();
  function $(id) {
    return id === "dwC" ? { width: 860, height: 160, getContext: function() { return fbCtx; } } : null;
  }
  function ago() { return "0s"; }
  eval(%s);
  drawDW();
  return {
    texts: fbCtx.texts.map(function(t) { return t.txt; }),
    points: fbCtx.moves.length + fbCtx.lines.length
  };
})();

console.log(JSON.stringify({
  mutated: JSON.stringify(hist) !== origSnapshot,
  liveTexts: liveTexts,
  livePoints: livePoints,
  replayTexts: replayTexts,
  replayPoints: replayPoints,
  emptyReplayTexts: emptyReplayTexts,
  emptyReplayStrokes: emptyReplayStrokes,
  emptyLiveTexts: emptyLiveTexts,
  fallback: fallbackOnly
}));
""" % (json.dumps(combined), json.dumps(draw_dw_src))

        proc = subprocess.run(["node", "-e", scenario], capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise AssertionError(f"Node replay harness failed:\nSTDERR:\n{proc.stderr}\nSTDOUT:\n{proc.stdout}")
        res = json.loads(proc.stdout)

        self.assertFalse(res["mutated"], "drawDW must not mutate DW.hist during replay filtering")

        self.assertEqual(res["livePoints"], 4)
        self.assertIn("NOW", res["liveTexts"])
        self.assertTrue(any("-40 dBm 0s ago" in t for t in res["liveTexts"]), res["liveTexts"])

        self.assertEqual(res["replayPoints"], 2)
        self.assertIn("REPLAY", res["replayTexts"])
        self.assertNotIn("NOW", res["replayTexts"])
        self.assertFalse(any("0s ago" in t for t in res["replayTexts"]), res["replayTexts"])
        self.assertFalse(any("-40 dBm" in t for t in res["replayTexts"]), res["replayTexts"])
        self.assertTrue(any("-70 dBm" in t and "(REPLAY)" in t for t in res["replayTexts"]), res["replayTexts"])

        self.assertEqual(res["emptyReplayStrokes"], 0)
        self.assertIn("NO REPLAY HISTORY AT THIS TIME", res["emptyReplayTexts"])
        self.assertNotIn("NO HISTORY YET - COLLECTING", res["emptyReplayTexts"])

        self.assertIn("NO HISTORY YET - COLLECTING", res["emptyLiveTexts"])

        self.assertEqual(res["fallback"]["points"], 2)
        self.assertIn("REPLAY", res["fallback"]["texts"])
        self.assertNotIn("NOW", res["fallback"]["texts"])
        self.assertFalse(any("0s ago" in t for t in res["fallback"]["texts"]), res["fallback"]["texts"])
        self.assertTrue(any("-70 dBm" in t and "(REPLAY)" in t for t in res["fallback"]["texts"]), res["fallback"]["texts"])

    def test_tm_controls_redraw_open_drawer_and_skip_when_closed(self):
        html = _read_index_html()
        tm_block = _extract_block(html, "var TM_HISTS=null;", "var _renderCons=null")
        self.assertNotIn("=>", tm_block, "tm_block must not use arrow functions")
        self.assertNotRegex(tm_block, r"\b(let|const)\b", "tm_block must not use let/const")
        self.assertNotIn("`", tm_block, "tm_block must not use template literals")

        scenario = r"""
const tmSrc = %s;
var NOW_MS = 1766000000 * 1000;
Date.now = function() { return NOW_MS; };
var M = { state: {} };
var VIEW = "hud";
var HISTS = {};
var HISTS_REV = 0;
var DW = null;
var renderCount = 0;
var drawDWCalls = [];

function render() { renderCount++; }
function drawDW() { drawDWCalls.push({ on: TM.on, t: TM.t }); }
function fetch() { return new Promise(function() {}); }

const dom = {};
function $(id) {
  if (!dom[id]) {
    dom[id] = {
      id: id,
      style: { display: "none" },
      textContent: "",
      value: 0,
      setAttribute: function() {},
      focus: function() {}
    };
  }
  return dom[id];
}

eval(tmSrc);

// 1. Drawer closed (DW = null, display = "none") -> no drawDW calls
tmSet(110);
tmLive();
tmSet(60);
tmClose(false);
const closedCalls = drawDWCalls.length;

// 2. DW loaded but #drawer hidden -> no drawDW calls
DW = { key: "w:aa:01", hist: [] };
$("drawer").style.display = "none";
tmSet(110);
tmLive();
const hiddenCalls = drawDWCalls.length;

// 3. Open drawer (DW loaded and display === "block") -> tmSet, tmLive, tmClose all redraw
$("drawer").style.display = "block";
drawDWCalls.length = 0;
tmSet(110);
const afterTmSet = drawDWCalls.slice();
tmLive();
const afterTmLive = drawDWCalls.slice();
tmSet(45);
tmClose(false);
const afterTmClose = drawDWCalls.slice();

console.log(JSON.stringify({
  closedCalls: closedCalls,
  hiddenCalls: hiddenCalls,
  afterTmSet: afterTmSet,
  afterTmLive: afterTmLive,
  afterTmClose: afterTmClose
}));
""" % json.dumps(tm_block)

        proc = subprocess.run(["node", "-e", scenario], capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise AssertionError(f"Node TM redraw harness failed:\nSTDERR:\n{proc.stderr}\nSTDOUT:\n{proc.stdout}")
        res = json.loads(proc.stdout)

        self.assertEqual(res["closedCalls"], 0)
        self.assertEqual(res["hiddenCalls"], 0)
        self.assertEqual(len(res["afterTmSet"]), 1)
        self.assertTrue(res["afterTmSet"][0]["on"])
        self.assertEqual(len(res["afterTmLive"]), 2)
        self.assertFalse(res["afterTmLive"][1]["on"])
        self.assertEqual(len(res["afterTmClose"]), 4)
        self.assertTrue(res["afterTmClose"][2]["on"])
        self.assertFalse(res["afterTmClose"][3]["on"])


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestContactDrawerErrorBrowser(unittest.TestCase):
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

    def test_contact_500_keeps_drawer_hidden_avoids_target_lock_and_shows_toast(self):
        ctx = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        _install_api_stubs(page)

        contact_requests = []

        def _handle_contact_500(route):
            contact_requests.append(route.request.url)
            route.fulfill(
                status=500,
                content_type="application/json",
                body=json.dumps({"ok": False, "err": "internal server error"}),
            )

        page.route("**/api/contact*", _handle_contact_500)

        try:
            page.goto(self.base_url, wait_until="load")
            page.evaluate("document.fonts ? document.fonts.ready : Promise.resolve()")
            page.wait_for_timeout(200)
            page.locator("#enterB").click()
            page.wait_for_timeout(350)

            page.evaluate("window.openDrawer('w:aa:bb:cc:dd:ee')")
            page.wait_for_timeout(400)

            state = page.evaluate(
                """() => {
                    var drawer = document.getElementById("drawer");
                    var toast = document.getElementById("toast");
                    var opState = document.getElementById("opState");
                    return {
                        drawerDisplay: drawer ? getComputedStyle(drawer).display : null,
                        toastDisplay: toast ? getComputedStyle(toast).display : null,
                        toastText: toast ? toast.textContent : "",
                        opStateText: opState ? opState.textContent : "",
                        DRAWK: window.DRAWK,
                        DW: window.DW,
                        DRAW_PENDING: window.DRAW_PENDING
                    };
                }"""
            )
            self.assertEqual(errors, [])
            self.assertTrue(contact_requests, "Expected /api/contact request to be issued")
            self.assertEqual(state["drawerDisplay"], "none")
            self.assertIsNone(state["DRAWK"])
            self.assertIsNone(state["DW"])
            self.assertFalse(state["DRAW_PENDING"])
            self.assertNotEqual(state["opStateText"], "TARGET LOCK")
            self.assertEqual(state["toastDisplay"], "block")
            self.assertIn("CONTACT LOAD FAILED", state["toastText"])
            self.assertIn("HTTP 500", state["toastText"])
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
