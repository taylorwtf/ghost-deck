"""Regression tests for contact drawer request guards, note preservation, and watch error handling."""

import json
import os
import re
import subprocess
import tempfile
import unittest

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
    return {
        "field_err": field_err_src,
        "globals": globals_line,
        "fm": fm_src,
        "drawer": drawer_src,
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
function render() {}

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


if __name__ == "__main__":
    unittest.main()
