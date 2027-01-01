#!/usr/bin/env python3
"""Regression tests for ACT and FX GET fetchers (HTTP status, payload shape, ES5)."""

import json
import os
import re
import subprocess
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX_HTML = os.path.join(REPO_ROOT, "deck", "index.html")


def _read_index_html():
    with open(INDEX_HTML, "r", encoding="utf-8") as fh:
        return fh.read()


def _extract_blocks(html):
    esc_m = re.search(r"function esc\(s\)\{[^\n]+\}", html)
    if not esc_m:
        raise AssertionError("Failed to extract esc() from deck/index.html")

    fx_start = html.index("function renderFx(){")
    fx_end = html.index("var ACTS=[", fx_start)
    fx_js = html[fx_start:fx_end]

    vault_start = html.index("function _vaultErr(")
    vault_end = html.index("(function(){var el=document.getElementById(\"vaultRows\")", vault_start)
    vault_js = html[vault_start:vault_end]

    alr_start = html.index('(function(){var b=document.getElementById("alrExport")')
    alr_end = html.index('setTimeout(function(){if(!document.hidden&&VIEW==="fx")drawVault();}', alr_start)
    alr_js = html[alr_start:alr_end]

    act_start = html.index("function _actLogErr(")
    act_end = html.index('setTimeout(function(){if(!document.hidden&&VIEW==="act")drawACTLog();}', act_start)
    act_js = html[act_start:act_end]

    return {
        "esc": esc_m.group(0),
        "fx": fx_js,
        "vault": vault_js,
        "alr": alr_js,
        "act": act_js,
    }


def _run_node(script_body):
    proc = subprocess.run(
        ["node", "-e", script_body],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if proc.returncode != 0:
        raise AssertionError(
            "Node test script failed (rc=%d):\nSTDOUT:\n%s\nSTDERR:\n%s"
            % (proc.returncode, proc.stdout, proc.stderr)
        )
    return json.loads(proc.stdout.strip())


HARNESS_PREFIX = r"""
var _elements = {};
function makeEl(id) {
  var _inner = "";
  var _text = "";
  var listeners = {};
  var el = {
    id: id,
    get innerHTML() { return _inner; },
    set innerHTML(v) {
      _inner = String(v);
      _text = _inner.replace(/<[^>]*>/g, "");
    },
    get textContent() { return _text; },
    set textContent(v) {
      _text = String(v);
      _inner = _text;
    },
    addEventListener: function(ev, fn) {
      listeners[ev] = listeners[ev] || [];
      listeners[ev].push(fn);
    },
    click: function() {
      var list = listeners["click"] || [];
      for (var i = 0; i < list.length; i++) list[i]();
    }
  };
  _elements[id] = el;
  return el;
}
function $(id) { return _elements[id] || null; }

var createdLinks = [];
var revokedUrls = [];
var blobCounter = 0;
var scheduledTimers = [];
var toasts = [];
var fetchCalls = [];
var fetchQueue = [];

var document = {
  getElementById: function(id) { return _elements[id] || null; },
  createElement: function(tag) {
    var node = {
      tagName: String(tag).toUpperCase(),
      href: "",
      download: "",
      clicked: false,
      appended: false,
      removed: false,
      click: function() { node.clicked = true; }
    };
    if (node.tagName === "A") createdLinks.push(node);
    return node;
  },
  body: {
    appendChild: function(n) { n.appended = true; return n; },
    removeChild: function(n) { n.removed = true; return n; }
  }
};

function Blob(parts, opts) {
  this.parts = parts;
  this.opts = opts;
}

var URL = {
  createObjectURL: function(blob) {
    blobCounter++;
    return "blob:mock-" + blobCounter;
  },
  revokeObjectURL: function(u) {
    revokedUrls.push(u);
  }
};

var _origSetTimeout = setTimeout;
setTimeout = function(fn, ms) {
  scheduledTimers.push({ fn: fn, ms: ms });
  return scheduledTimers.length;
};

function flushTimers() {
  while (scheduledTimers.length) {
    var t = scheduledTimers.shift();
    t.fn();
  }
}

function toast(msg) { toasts.push(String(msg)); }

var _LAST_FETCH = {};
function _isStale(k, ms) { return !_LAST_FETCH[k] || (Date.now() - _LAST_FETCH[k] >= ms); }
var M = { state: {} };
var VIEW = "fx";
var DIRTY = { fx: false };

function queueResponse(spec) {
  fetchQueue.push(spec);
}

function fetch(url) {
  fetchCalls.push(url);
  var spec = fetchQueue.shift();
  if (!spec) {
    return Promise.reject(new Error("unexpected fetch: " + url));
  }
  if (spec.networkError) {
    return Promise.reject(new Error(spec.networkError));
  }
  return Promise.resolve({
    ok: !!spec.ok,
    status: spec.status || (spec.ok ? 200 : 500),
    json: function() {
      if (spec.badJson) {
        return Promise.reject(new SyntaxError("Unexpected token < in JSON"));
      }
      return Promise.resolve(spec.body);
    }
  });
}

function flushMicrotasks() {
  return new Promise(function(resolve) {
    _origSetTimeout(resolve, 0);
  });
}
"""


class TestActFxFetchGuards(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = _read_index_html()
        cls.blocks = _extract_blocks(cls.html)

    def test_es5_compliance_and_static_guards(self):
        combined = "\n".join(
            [
                self.blocks["fx"],
                self.blocks["vault"],
                self.blocks["alr"],
                self.blocks["act"],
            ]
        )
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
                re.search(pattern, combined),
                "Non-ES5 construct (%s) found in ACT/FX fetcher blocks" % label,
            )

        # Static checks mirroring test_spectrum_field.py
        self.assertIn("!r.ok", self.blocks["fx"])
        self.assertIn("Array.isArray(d.exports)", self.blocks["fx"])
        self.assertIn("_LAST_FETCH.exports=0;", self.blocks["fx"])

        self.assertIn("!r.ok", self.blocks["vault"])
        self.assertIn("Array.isArray(rows)", self.blocks["vault"])
        self.assertIn(".catch(", self.blocks["vault"])

        self.assertIn("!r.ok", self.blocks["alr"])
        self.assertIn("Array.isArray(d.alerts)", self.blocks["alr"])
        self.assertIn("URL.revokeObjectURL", self.blocks["alr"])
        self.assertIn("toast(", self.blocks["alr"])

        self.assertIn("!r.ok", self.blocks["act"])
        self.assertIn("Array.isArray(rows)", self.blocks["act"])
        self.assertIn(".catch(", self.blocks["act"])

        # Verify syntax with node --check via stdin
        proc = subprocess.run(
            ["node", "--check"],
            input=combined,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, "node --check failed: %s" % proc.stderr)

    def test_load_exports_and_render_fx_error_handling_and_retry(self):
        script = (
            HARNESS_PREFIX
            + "\n"
            + self.blocks["esc"]
            + "\n"
            + self.blocks["fx"]
            + r"""
makeEl("fxLegend");
makeEl("exportsList");

(function() {
  var results = {};

  // 1. HTTP 401 JSON error object -> explicit error, _LAST_FETCH.exports=0, FXLOADED=false, no WS fetch loop
  queueResponse({ ok: false, status: 401, body: { ok: false, err: "unauthorized" } });
  renderFx();
  flushMicrotasks().then(function() {
    var callsAfter401 = fetchCalls.length;
    // Simulate repeated WebSocket messages calling renderFx() while failed
    renderFx();
    renderFx();
    renderFx();
    results.after401 = {
      html: $("exportsList").innerHTML,
      lastFetch: _LAST_FETCH.exports,
      stale: _isStale("exports", 60000),
      fxLoaded: FXLOADED,
      callsBeforeWs: callsAfter401,
      callsAfterWs: fetchCalls.length
    };

    // 2. HTTP 500 on tab revisit retry
    queueResponse({ ok: false, status: 500, body: { error: "internal server error" } });
    if (_isStale("exports", 60000)) loadExports();
    return flushMicrotasks();
  }).then(function() {
    results.after500 = {
      html: $("exportsList").innerHTML,
      lastFetch: _LAST_FETCH.exports,
      fxLoaded: FXLOADED
    };

    // 3. Invalid JSON on HTTP 200
    queueResponse({ ok: true, status: 200, badJson: true });
    loadExports();
    return flushMicrotasks();
  }).then(function() {
    results.afterBadJson = {
      html: $("exportsList").innerHTML,
      lastFetch: _LAST_FETCH.exports,
      fxLoaded: FXLOADED
    };

    // 4. Invalid shape (non-array exports) on HTTP 200
    queueResponse({ ok: true, status: 200, body: { exports: "nope" } });
    loadExports();
    return flushMicrotasks();
  }).then(function() {
    results.afterBadShape = {
      html: $("exportsList").innerHTML,
      lastFetch: _LAST_FETCH.exports,
      fxLoaded: FXLOADED
    };

    // 5. Network failure
    queueResponse({ networkError: "offline" });
    loadExports();
    return flushMicrotasks();
  }).then(function() {
    results.afterNetErr = {
      html: $("exportsList").innerHTML,
      lastFetch: _LAST_FETCH.exports,
      fxLoaded: FXLOADED
    };

    // 6. Successful retry on HTTP 200
    queueResponse({
      ok: true,
      status: 200,
      body: {
        exports: [{ dir: "2026-12-23", tables: { wifi: [12, "abc"] } }],
        total: 1,
        returned: 1
      }
    });
    if (_isStale("exports", 60000)) loadExports();
    return flushMicrotasks();
  }).then(function() {
    results.afterSuccess = {
      html: $("exportsList").innerHTML,
      lastFetchPositive: _LAST_FETCH.exports > 0,
      fxLoaded: FXLOADED,
      exportsLen: FXEXPORTS.length
    };

    // 7. Subsequent refresh failure preserves prior FXEXPORTS and reports error
    queueResponse({ ok: false, status: 500, body: { error: "internal server error" } });
    loadExports();
    return flushMicrotasks();
  }).then(function() {
    results.afterRefreshFail = {
      html: $("exportsList").innerHTML,
      lastFetch: _LAST_FETCH.exports,
      fxLoaded: FXLOADED,
      exportsLen: FXEXPORTS.length
    };

    process.stdout.write(JSON.stringify(results));
  });
})();
"""
        )
        res = _run_node(script)

        self.assertIn("EXPORTS ERROR (HTTP 401)", res["after401"]["html"])
        self.assertNotIn("NO EXPORTS YET", res["after401"]["html"])
        self.assertEqual(res["after401"]["lastFetch"], 0)
        self.assertTrue(res["after401"]["stale"])
        self.assertFalse(res["after401"]["fxLoaded"])
        self.assertEqual(res["after401"]["callsBeforeWs"], 1)
        self.assertEqual(res["after401"]["callsAfterWs"], 1)

        self.assertIn("EXPORTS ERROR (HTTP 500)", res["after500"]["html"])
        self.assertEqual(res["after500"]["lastFetch"], 0)
        self.assertFalse(res["after500"]["fxLoaded"])

        self.assertIn("EXPORTS TEMPORARILY UNAVAILABLE", res["afterBadJson"]["html"])
        self.assertEqual(res["afterBadJson"]["lastFetch"], 0)
        self.assertFalse(res["afterBadJson"]["fxLoaded"])

        self.assertIn("EXPORTS TEMPORARILY UNAVAILABLE", res["afterBadShape"]["html"])
        self.assertEqual(res["afterBadShape"]["lastFetch"], 0)
        self.assertFalse(res["afterBadShape"]["fxLoaded"])

        self.assertIn("EXPORTS TEMPORARILY UNAVAILABLE", res["afterNetErr"]["html"])
        self.assertEqual(res["afterNetErr"]["lastFetch"], 0)
        self.assertFalse(res["afterNetErr"]["fxLoaded"])

        self.assertIn("2026-12-23", res["afterSuccess"]["html"])
        self.assertTrue(res["afterSuccess"]["lastFetchPositive"])
        self.assertTrue(res["afterSuccess"]["fxLoaded"])
        self.assertEqual(res["afterSuccess"]["exportsLen"], 1)

        # Prior exports preserved on subsequent refresh error
        self.assertIn("2026-12-23", res["afterRefreshFail"]["html"])
        self.assertIn("EXPORTS ERROR (HTTP 500)", res["afterRefreshFail"]["html"])
        self.assertEqual(res["afterRefreshFail"]["lastFetch"], 0)
        self.assertEqual(res["afterRefreshFail"]["exportsLen"], 1)

    def test_draw_vault_guards_and_row_preservation(self):
        script = (
            HARNESS_PREFIX
            + "\n"
            + self.blocks["esc"]
            + "\n"
            + self.blocks["vault"]
            + r"""
makeEl("vaultRows");
makeEl("vaultMeta");

(function() {
  var results = {};

  // 1. HTTP 401 when empty -> unavailable state + HTTP 401 in meta (not NO MANIFEST ENTRIES)
  queueResponse({ ok: false, status: 401, body: { ok: false, err: "unauthorized" } });
  drawVault();
  flushMicrotasks().then(function() {
    results.after401Empty = {
      rows: $("vaultRows").innerHTML,
      meta: $("vaultMeta").textContent
    };

    // 2. Invalid shape on HTTP 200
    queueResponse({ ok: true, status: 200, body: { ok: false } });
    drawVault();
    return flushMicrotasks();
  }).then(function() {
    results.afterBadShape = {
      rows: $("vaultRows").innerHTML,
      meta: $("vaultMeta").textContent
    };

    // 3. Valid HTTP 200 rows
    queueResponse({
      ok: true,
      status: 200,
      body: [{ name: "ring_001.bin", size: 4096, sha: "abcdef0123456789" }]
    });
    drawVault();
    return flushMicrotasks();
  }).then(function() {
    results.afterValid = {
      rows: $("vaultRows").innerHTML,
      meta: $("vaultMeta").textContent
    };

    // 4. Subsequent HTTP 500 preserves existing rows and updates meta
    queueResponse({ ok: false, status: 500, body: { error: "internal server error" } });
    drawVault();
    return flushMicrotasks();
  }).then(function() {
    results.after500Preserve = {
      rows: $("vaultRows").innerHTML,
      meta: $("vaultMeta").textContent
    };

    // 5. Subsequent network error preserves existing rows
    queueResponse({ networkError: "down" });
    drawVault();
    return flushMicrotasks();
  }).then(function() {
    results.afterNetPreserve = {
      rows: $("vaultRows").innerHTML,
      meta: $("vaultMeta").textContent
    };

    // 6. Valid empty array restores NO MANIFEST ENTRIES and default meta
    queueResponse({ ok: true, status: 200, body: [] });
    drawVault();
    return flushMicrotasks();
  }).then(function() {
    results.afterValidEmpty = {
      rows: $("vaultRows").innerHTML,
      meta: $("vaultMeta").textContent
    };

    process.stdout.write(JSON.stringify(results));
  });
})();
"""
        )
        res = _run_node(script)

        self.assertIn("VAULT TEMPORARILY UNAVAILABLE", res["after401Empty"]["rows"])
        self.assertNotIn("NO MANIFEST ENTRIES", res["after401Empty"]["rows"])
        self.assertIn("HTTP 401", res["after401Empty"]["meta"])

        self.assertEqual(res["afterBadShape"]["meta"], "VAULT TEMPORARILY UNAVAILABLE")

        self.assertIn("ring_001.bin", res["afterValid"]["rows"])
        self.assertIn("1 entries", res["afterValid"]["meta"])

        self.assertIn("ring_001.bin", res["after500Preserve"]["rows"])
        self.assertIn("HTTP 500", res["after500Preserve"]["meta"])

        self.assertIn("ring_001.bin", res["afterNetPreserve"]["rows"])
        self.assertEqual(res["afterNetPreserve"]["meta"], "VAULT TEMPORARILY UNAVAILABLE")

        self.assertIn("NO MANIFEST ENTRIES", res["afterValidEmpty"]["rows"])
        self.assertIn("ring manifest", res["afterValidEmpty"]["meta"])

    def test_draw_actlog_guards_and_row_preservation(self):
        script = (
            HARNESS_PREFIX
            + "\n"
            + self.blocks["esc"]
            + "\nfunction ago(ts){return ts?(Math.round(NOW/1000-ts)+'s'):'-';}\n"
            + self.blocks["act"]
            + r"""
makeEl("actLog");
makeEl("actLogMeta");
var NOW = Date.now();

(function() {
  var results = {};

  // 1. HTTP 401 when empty
  queueResponse({ ok: false, status: 401, body: { ok: false, err: "unauthorized" } });
  drawACTLog();
  flushMicrotasks().then(function() {
    results.after401Empty = {
      html: $("actLog").innerHTML,
      meta: $("actLogMeta").textContent
    };

    // 2. Bad JSON on HTTP 200
    queueResponse({ ok: true, status: 200, badJson: true });
    drawACTLog();
    return flushMicrotasks();
  }).then(function() {
    results.afterBadJson = {
      html: $("actLog").innerHTML,
      meta: $("actLogMeta").textContent
    };

    // 3. Valid receipts
    queueResponse({
      ok: true,
      status: 200,
      body: [{ ts: Math.floor(Date.now() / 1000) - 5, action: "decode", result: { ok: true } }]
    });
    drawACTLog();
    return flushMicrotasks();
  }).then(function() {
    results.afterValid = {
      html: $("actLog").innerHTML,
      meta: $("actLogMeta").textContent
    };

    // 4. Subsequent HTTP 500 preserves existing receipts
    queueResponse({ ok: false, status: 500, body: { error: "internal server error" } });
    drawACTLog();
    return flushMicrotasks();
  }).then(function() {
    results.after500Preserve = {
      html: $("actLog").innerHTML,
      meta: $("actLogMeta").textContent
    };

    // 5. Valid empty array renders NO RECEIPTS YET
    queueResponse({ ok: true, status: 200, body: [] });
    drawACTLog();
    return flushMicrotasks();
  }).then(function() {
    results.afterValidEmpty = {
      html: $("actLog").innerHTML,
      meta: $("actLogMeta").textContent
    };

    process.stdout.write(JSON.stringify(results));
  });
})();
"""
        )
        res = _run_node(script)

        self.assertIn("RECEIPTS TEMPORARILY UNAVAILABLE", res["after401Empty"]["html"])
        self.assertNotIn("NO RECEIPTS YET", res["after401Empty"]["html"])
        self.assertIn("HTTP 401", res["after401Empty"]["meta"])

        self.assertEqual(res["afterBadJson"]["meta"], "RECEIPTS TEMPORARILY UNAVAILABLE")

        self.assertIn("decode", res["afterValid"]["html"])
        self.assertIn("1 receipts", res["afterValid"]["meta"])

        self.assertIn("decode", res["after500Preserve"]["html"])
        self.assertIn("HTTP 500", res["after500Preserve"]["meta"])

        self.assertIn("NO RECEIPTS YET", res["afterValidEmpty"]["html"])
        self.assertIn("every action logged", res["afterValidEmpty"]["meta"])

    def test_alr_export_aborts_on_errors_and_revokes_blob_url_on_success(self):
        script = (
            HARNESS_PREFIX
            + r"""
var btn = makeEl("alrExport");
"""
            + "\n"
            + self.blocks["alr"]
            + r"""
(function() {
  var results = {};

  // 1. HTTP 401 -> no download, toast with HTTP 401
  queueResponse({ ok: false, status: 401, body: { ok: false, err: "unauthorized" } });
  btn.click();
  flushMicrotasks().then(function() {
    results.after401 = {
      links: createdLinks.length,
      toasts: toasts.slice()
    };

    // 2. HTTP 500 -> no download, toast with HTTP 500
    queueResponse({ ok: false, status: 500, body: { error: "internal server error" } });
    btn.click();
    return flushMicrotasks();
  }).then(function() {
    results.after500 = {
      links: createdLinks.length,
      toasts: toasts.slice()
    };

    // 3. Invalid JSON -> no download, toast with invalid response
    queueResponse({ ok: true, status: 200, badJson: true });
    btn.click();
    return flushMicrotasks();
  }).then(function() {
    results.afterBadJson = {
      links: createdLinks.length,
      toasts: toasts.slice()
    };

    // 4. Wrong shape (missing alerts array) -> no download, toast with invalid response
    queueResponse({ ok: true, status: 200, body: { ok: false, err: "unauthorized" } });
    btn.click();
    return flushMicrotasks();
  }).then(function() {
    results.afterBadShape = {
      links: createdLinks.length,
      toasts: toasts.slice()
    };

    // 5. Network error -> no download, toast with network error
    queueResponse({ networkError: "econnreset" });
    btn.click();
    return flushMicrotasks();
  }).then(function() {
    results.afterNetErr = {
      links: createdLinks.length,
      toasts: toasts.slice()
    };

    // 6. Valid HTTP 200 { alerts: [...] } -> downloads and revokes URL via setTimeout
    queueResponse({ ok: true, status: 200, body: { alerts: [{ rule: "test" }], acks: {} } });
    btn.click();
    return flushMicrotasks();
  }).then(function() {
    var revokedBeforeTimer = revokedUrls.slice();
    var timerCount = scheduledTimers.length;
    flushTimers();
    results.afterSuccess = {
      links: createdLinks.length,
      downloadName: createdLinks[0] ? createdLinks[0].download : "",
      clicked: createdLinks[0] ? createdLinks[0].clicked : false,
      href: createdLinks[0] ? createdLinks[0].href : "",
      revokedBeforeTimer: revokedBeforeTimer,
      timerCount: timerCount,
      revokedAfterTimer: revokedUrls.slice()
    };

    process.stdout.write(JSON.stringify(results));
  });
})();
"""
        )
        res = _run_node(script)

        self.assertEqual(res["after401"]["links"], 0)
        self.assertIn("HTTP 401", res["after401"]["toasts"][-1])

        self.assertEqual(res["after500"]["links"], 0)
        self.assertIn("HTTP 500", res["after500"]["toasts"][-1])

        self.assertEqual(res["afterBadJson"]["links"], 0)
        self.assertIn("invalid response", res["afterBadJson"]["toasts"][-1])

        self.assertEqual(res["afterBadShape"]["links"], 0)
        self.assertIn("invalid response", res["afterBadShape"]["toasts"][-1])

        self.assertEqual(res["afterNetErr"]["links"], 0)
        self.assertIn("network error", res["afterNetErr"]["toasts"][-1])

        self.assertEqual(res["afterSuccess"]["links"], 1)
        self.assertTrue(res["afterSuccess"]["clicked"])
        self.assertTrue(res["afterSuccess"]["downloadName"].startswith("alerts_ledger_"))
        self.assertEqual(res["afterSuccess"]["revokedBeforeTimer"], [])
        self.assertEqual(res["afterSuccess"]["timerCount"], 1)
        self.assertEqual(
            res["afterSuccess"]["revokedAfterTimer"],
            [res["afterSuccess"]["href"]],
        )

    def test_render_fx_ignores_empty_tables_and_act_error_toast_shows_table_count(self):
        act_fn_start = self.html.index("var ACT_INFLIGHT={};")
        act_fn_end = self.html.index("var TOAST_TIMER=null;", act_fn_start)
        act_fn_js = self.html[act_fn_start:act_fn_end]

        script = (
            HARNESS_PREFIX
            + "\n"
            + self.blocks["esc"]
            + "\n"
            + self.blocks["fx"]
            + "\n"
            + act_fn_js
            + r"""
makeEl("fxLegend");
makeEl("exportsList");

(function() {
  var results = {};

  // 1. renderFx ignores legacy bundles with empty tables
  FXLOADED = true;
  FXEXPORTS = [
    { dir: "20261217_100002", tables: {} },
    { dir: "20261217_100001", tables: { wifi: [5, "abc"] } }
  ];
  FXEXPORTS_TOTAL = 2;
  FXEXPORTS_RETURNED = 2;
  renderFx();
  results.fxHtml = $("exportsList").innerHTML;

  // 2. act() with ok: false and 1 table error displays "(1 table err)" and does not call loadExports
  var callsBefore = fetchCalls.length;
  queueResponse({
    ok: true,
    status: 200,
    body: {
      ok: false,
      tables: 0,
      errors: { paging: "no such table: paging" },
      err: "incomplete export"
    }
  });
  act("export", "EXPORT");
  flushMicrotasks().then(function() {
    results.singleErrToast = toasts[toasts.length - 1];
    results.callsAfterSingleErr = fetchCalls.length - callsBefore;

    // 3. act() with ok: false and multiple table errors displays "(2 table errs)"
    queueResponse({
      ok: true,
      status: 200,
      body: {
        ok: false,
        tables: 0,
        errors: { cells: "locked", phy: "locked" },
        err: "no tables exported"
      }
    });
    act("export", "EXPORT");
    return flushMicrotasks();
  }).then(function() {
    results.multiErrToast = toasts[toasts.length - 1];

    // 4. act() with ok: false and no errors map omits table err suffix
    queueResponse({
      ok: true,
      status: 200,
      body: { ok: false, err: "unauthorized" }
    });
    act("export", "EXPORT");
    return flushMicrotasks();
  }).then(function() {
    results.plainErrToast = toasts[toasts.length - 1];
    process.stdout.write(JSON.stringify(results));
  });
})();
"""
        )
        res = _run_node(script)

        self.assertNotIn("20261217_100002", res["fxHtml"])
        self.assertIn("20261217_100001", res["fxHtml"])
        self.assertEqual(res["singleErrToast"], "EXPORT: ERR incomplete export (1 table err)")
        self.assertEqual(res["callsAfterSingleErr"], 1)
        self.assertEqual(res["multiErrToast"], "EXPORT: ERR no tables exported (2 table errs)")
        self.assertEqual(res["plainErrToast"], "EXPORT: ERR unauthorized")


if __name__ == "__main__":
    unittest.main()
