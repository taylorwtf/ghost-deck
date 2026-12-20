import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
for _p in (DECK_DIR, TESTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import deck_server
from test_amap_xss import MiniCDPClient, _find_free_port


class TestDeckIndexXSS(unittest.TestCase):
    def test_helpers_and_es5_syntax(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        js_test = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[1], "utf8");
const escStart = src.indexOf("function esc(s){");
const escEnd = src.indexOf("/* Shared ES5 A11Y helpers:");
assert.ok(escStart > 0 && escEnd > escStart, "esc and safeImageUrl helpers must be defined before A11Y");

const helperCode = src.slice(escStart, escEnd) + "\nmodule.exports = { esc: esc, safeImageUrl: safeImageUrl };";
assert.ok(!helperCode.includes("??"), "Helpers must stay Chrome 56 ES5 compatible (no ??)");
assert.ok(!helperCode.includes("?."), "Helpers must stay Chrome 56 ES5 compatible (no ?.)");
assert.ok(!helperCode.includes("=>"), "Helpers must stay Chrome 56 ES5 compatible (no arrow functions)");
assert.ok(!/\b(?:const|let)\s+/.test(helperCode), "Helpers must stay Chrome 56 ES5 compatible (no const/let)");
assert.ok(!helperCode.includes(".startsWith("), "Helpers must stay ES5 compatible (no String.prototype.startsWith)");

const sandbox = { module: { exports: null } };
vm.runInNewContext(helperCode, sandbox);
const { esc, safeImageUrl } = sandbox.module.exports;

assert.strictEqual(esc(null), "-");
assert.strictEqual(esc(undefined), "-");
assert.strictEqual(esc(42), "42");
assert.strictEqual(esc(""), "");
assert.strictEqual(esc(`<b>&"'</b>`), "&lt;b&gt;&amp;&quot;&#39;&lt;/b&gt;");
assert.strictEqual(esc(`" onclick="x" '`), "&quot; onclick=&quot;x&quot; &#39;");

assert.strictEqual(safeImageUrl("https://example.com/icon.png"), "https://example.com/icon.png");
assert.strictEqual(safeImageUrl("http://127.0.0.1/icon.png"), "http://127.0.0.1/icon.png");
assert.strictEqual(safeImageUrl("/assets/icon.png"), "/assets/icon.png");
assert.strictEqual(safeImageUrl("./icon.png"), "./icon.png");
assert.strictEqual(safeImageUrl("../icon.png"), "../icon.png");
assert.strictEqual(safeImageUrl("icon.png"), "icon.png");
assert.strictEqual(safeImageUrl("data:image/png;base64,AAAA"), "data:image/png;base64,AAAA");

assert.strictEqual(safeImageUrl("javascript:alert(1)"), null);
assert.strictEqual(safeImageUrl("  JaVaScRiPt:alert(1)"), null);
assert.strictEqual(safeImageUrl("java\nscript:alert(1)"), null);
assert.strictEqual(safeImageUrl("vbscript:msgbox(1)"), null);
assert.strictEqual(safeImageUrl("data:text/html,<script>alert(1)</script>"), null);
assert.strictEqual(safeImageUrl("//evil.example/icon.png"), null);
assert.strictEqual(safeImageUrl(""), null);
assert.strictEqual(safeImageUrl(null), null);
assert.strictEqual(safeImageUrl(undefined), null);
assert.strictEqual(safeImageUrl(123), null);
"""
        proc = subprocess.run(
            [node, "-e", js_test, os.path.join(DECK_DIR, "index.html")],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, f"Helper test failed:\n{proc.stdout}\n{proc.stderr}")

    def test_headless_browser_deck_views_escape_inert_markers(self):
        chrome = shutil.which("google-chrome") or shutil.which("chromium")
        if not chrome:
            self.skipTest("google-chrome/chromium not installed")

        tmpdir = tempfile.mkdtemp(prefix="ghost_deck_index_xss_")
        orig_auth_token = deck_server.AUTH_TOKEN
        orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        os.environ.pop("DECK_KIOSK_TOKEN", None)

        deck_token = "test-deck-index-xss-token-001"
        deck_server.AUTH_TOKEN = deck_token

        deck_srv = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        deck_thread = threading.Thread(target=deck_srv.serve_forever, daemon=True)
        deck_thread.start()

        cdp_port = _find_free_port()
        user_data_dir = os.path.join(tmpdir, "chrome_profile")
        chrome_proc = subprocess.Popen(
            [
                chrome,
                "--headless=new",
                "--no-sandbox",
                "--disable-gpu",
                "--disable-dev-shm-usage",
                f"--remote-debugging-port={cdp_port}",
                f"--user-data-dir={user_data_dir}",
                "--window-size=1280,800",
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        cdp = None
        try:
            ws_url = None
            deadline = time.time() + 15
            while time.time() < deadline:
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{cdp_port}/json/list", timeout=2) as r:
                        targets = json.loads(r.read().decode("utf-8"))
                    page = next((t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")), None)
                    if page:
                        ws_url = page["webSocketDebuggerUrl"]
                        break
                except Exception:
                    time.sleep(0.2)
            self.assertIsNotNone(ws_url, "Failed to connect to headless Chrome CDP")

            cdp = MiniCDPClient(ws_url, timeout=15)
            cdp.call("Page.enable")
            cdp.call("Runtime.enable")
            cdp.call(
                "Emulation.setDeviceMetricsOverride",
                {"width": 1280, "height": 800, "deviceScaleFactor": 1, "mobile": False},
            )

            # Intercept specific API endpoints before scripts execute so loadOperators()
            # exercises renderRoster() with inert markers and unsafe URLs on load.
            preload_js = r"""
(function() {
  var origFetch = window.fetch.bind(window);
  var mockResponses = {
    "/api/operator/list": {
      active: {
        name: '<b>active-op</b>',
        portrait: '/assets/op.png" data-audit-marker="1',
        source: 'local'
      },
      grok_ready: false,
      items: [
        {
          name: '<b>safe-op</b> & "quoted"',
          portrait: '/assets/op.png" data-audit-marker="1',
          source: 'local'
        },
        {
          name: '<b>js-op</b>',
          portrait: 'javascript:alert(1)',
          source: 'local'
        },
        {
          name: '<b>proto-rel-op</b>',
          portrait: '//evil.example/op.png',
          source: 'local'
        }
      ]
    },
    "/api/lte_truth": {
      sim: '<b>sim-marker</b>',
      bucket_count: 24,
      mib: { dl_bw: '<b>bw</b>', phich: '<b>ph</b>' },
      cells: [
        {
          pci: '<b>101</b>',
          earfcn: '<b>66486</b>',
          n: '<i class="xss-lte-n">77</i>',
          active_buckets: 3,
          first: 1700000000,
          last: 1700003600,
          bucket_runs: [[1, 3]]
        }
      ]
    },
    "/api/vault": [
      {
        name: 'ring_" data-audit-marker="1<b>vname</b>.pcap',
        size: 4096,
        sha: 'abc" data-audit-marker="1<b>vsha</b>0123456789'
      },
      {
        name: 'null_sha_entry.pcap',
        size: null,
        sha: null
      }
    ],
    "/api/hists": {},
    "/api/meta": { watch: [], occ: {}, presence_1h: 0 },
    "/api/estate": { battery_pct: 90 },
    "/api/insights": { contacts: {}, arrivals: [], approaching: [], receding: [] },
    "/api/acks": {},
    "/api/hist": { phy: [] },
    "/api/stage2": { state: {}, wifi: [], ring: [], watchdog: {} }
  };
  window.fetch = function(url, opts) {
    var path = typeof url === "string" ? url.split("?")[0] : "";
    if (Object.prototype.hasOwnProperty.call(mockResponses, path)) {
      var body = JSON.stringify(mockResponses[path]);
      return Promise.resolve(new Response(body, {
        status: 200,
        headers: { "Content-Type": "application/json" }
      }));
    }
    return origFetch(url, opts);
  };
})();
"""
            cdp.call("Page.addScriptToEvaluateOnNewDocument", {"source": preload_js})

            base_url = f"http://127.0.0.1:{deck_srv.server_port}"
            deck_url = f"{base_url}/?deck_token={deck_token}"
            cdp.call("Page.navigate", {"url": deck_url})

            # Wait for deck scripts and initial loadOperators() -> renderRoster() to finish.
            ready = False
            deadline = time.time() + 15
            while time.time() < deadline:
                ready = cdp.eval_js(
                    """
(() => {
  return typeof renderLte === "function"
    && typeof renderAlerts === "function"
    && typeof renderFx === "function"
    && typeof drawLTETruth === "function"
    && typeof drawVault === "function"
    && typeof drawSigLab === "function"
    && typeof palList === "function"
    && typeof loadPres === "function"
    && document.querySelectorAll("#opRoster .op-card").length === 3;
})()
"""
                )
                if ready:
                    break
                time.sleep(0.2)
            self.assertTrue(ready, "deck/index.html did not finish loading and rendering operator roster")

            # Exercise all remaining view builders with inert HTML/attribute marker payloads.
            results = cdp.eval_js(
                """
(async () => {
  // 1. renderLte
  window.M = {
    state: {
      lte_cells: [
        {
          pci: '<i class="xss-lte">123</i>',
          earfcn: '<i class="xss-lte">1950</i>',
          rsrp: '<i class="xss-lte">-85</i>',
          tac: '<i class="xss-lte">44</i>',
          src: '<i class="xss-lte">diag</i>',
          mib: {
            dl_bw: '<i class="xss-lte">50</i>',
            phich: '<i class="xss-lte">norm</i>',
            sched_br: '<i class="xss-lte">1</i>',
            part_earfcn: '<i class="xss-lte">2</i>'
          }
        }
      ]
    },
    watchdog: {
      rules_active: ['<b>rule-pill</b>'],
      alerts: [
        {
          sev: 'HIGH" data-audit-marker="1',
          ts: '<b>2026-01-01T00:00:00Z</b>',
          rule: '<b>alert-rule</b>',
          data: '<b>alert-data</b>'
        }
      ]
    },
    wifi: [
      {
        bssid: 'aa:bb" data-audit-marker="1<b>k</b>',
        ssid: '<b>wifi-ssid</b>',
        mhz: 2437,
        chan: 6,
        rssi: -55,
        cipher: 'WPA2'
      }
    ],
    ring: []
  };
  renderLte();

  // 2. renderAlerts
  renderAlerts();

  // 3. renderFx
  FXLOADED = true;
  FXEXPORTS_TOTAL = 1;
  FXEXPORTS_RETURNED = 1;
  FXEXPORTS = [
    {
      dir: 'bundle_" data-audit-marker="1<b>dir</b>',
      tables: {
        'wifi"<b>tbl</b>': ['<i class="xss-fx">42</i>']
      }
    }
  ];
  renderFx();

  // 4. drawLTETruth (fetches mocked /api/lte_truth)
  drawLTETruth();

  // 5. drawVault (fetches mocked /api/vault)
  drawVault();

  // Wait a microtask/tick for mocked fetch promises in drawLTETruth and drawVault to settle.
  await new Promise((r) => setTimeout(r, 150));

  // 6. drawSigLab
  var sigKey = 'w:11:22" data-audit-marker="1<b>sig</b>';
  window.HISTS = {};
  window.HISTS[sigKey] = [[1700000000, -70], [1700000060, -68]];
  window.INS = {
    contacts: {}
  };
  window.INS.contacts[sigKey] = {
    label: '<b>pres-label</b> & "quoted"',
    close: '<i class="xss-pres">-61</i>',
    last_ago: 100,
    dwell_h: '<i class="xss-pres">2.5</i>',
    slope: '<i class="xss-pres">1.2</i>'
  };
  drawSigLab(true);

  // 7. palList
  palList("");

  // 8. loadPres
  loadPres();

  // Collect DOM verification facts across all 9 sinks.
  var lteCells = document.getElementById("lteCells");
  var alertRows = document.getElementById("alertRows");
  var exportsList = document.getElementById("exportsList");
  var lteTruthKv = document.getElementById("lteTruthKv");
  var vaultRows = document.getElementById("vaultRows");
  var sigSel = document.getElementById("sigSel");
  var palL = document.getElementById("palL");
  var presNow = document.getElementById("presNow");
  var presGrid = document.getElementById("presGrid");
  var opRoster = document.getElementById("opRoster");

  var vaultVerifyBtns = vaultRows.querySelectorAll(".alr-act");
  var fxLink = exportsList.querySelector("a.btn");
  var palDataKs = Array.from(palL.querySelectorAll('.pr[data-k]')).map((el) => el.getAttribute("data-k"));
  var presChip = presNow.querySelector('.chip');
  var presRow = presGrid.querySelector('.prow');
  var rosterCards = opRoster.querySelectorAll(".op-card");

  return {
    anyAuditAttr: document.querySelectorAll("[data-audit-marker]").length,
    lteInjected: lteCells.querySelectorAll(".xss-lte, i, b").length,
    lteText: lteCells.textContent,
    alertClass: alertRows.querySelector(".alr") ? alertRows.querySelector(".alr").className : null,
    alertBolds: alertRows.querySelectorAll("b").length,
    alertText: alertRows.textContent,
    fxInjected: exportsList.querySelectorAll(".xss-fx, b, i").length,
    fxText: exportsList.textContent,
    fxHref: fxLink ? fxLink.getAttribute("href") : null,
    lteTruthInjected: lteTruthKv.querySelectorAll(".xss-lte-n, i").length,
    lteTruthText: lteTruthKv.textContent,
    vaultCount: vaultVerifyBtns.length,
    vaultBolds: vaultRows.querySelectorAll("b").length,
    vaultFirstVname: vaultVerifyBtns[0] ? vaultVerifyBtns[0].getAttribute("data-vname") : null,
    vaultFirstVsha: vaultVerifyBtns[0] ? vaultVerifyBtns[0].getAttribute("data-vsha") : null,
    vaultSecondVsha: vaultVerifyBtns[1] ? vaultVerifyBtns[1].getAttribute("data-vsha") : null,
    sigOptionCount: sigSel.options.length,
    sigOptionValue: sigSel.options[1] ? sigSel.options[1].value : null,
    sigOptionText: sigSel.options[1] ? sigSel.options[1].textContent : null,
    sigBolds: sigSel.querySelectorAll("b").length,
    palDataKs: palDataKs,
    palNestedBolds: palL.querySelectorAll("b b").length,
    presNowInjected: presNow.querySelectorAll(".xss-pres, b, i").length,
    presNowDataK: presChip ? presChip.getAttribute("data-k") : null,
    presGridInjected: presGrid.querySelectorAll(".xss-pres, .pl b, .pt b, .pw b").length,
    presGridDataK: presRow ? presRow.getAttribute("data-k") : null,
    presGridText: presGrid.textContent,
    rosterCardCount: rosterCards.length,
    rosterImgs: Array.from(rosterCards).map((c) => !!c.querySelector("img")),
    rosterFirstSrc: rosterCards[0] && rosterCards[0].querySelector("img") ? rosterCards[0].querySelector("img").getAttribute("src") : null,
    rosterFirstAlt: rosterCards[0] && rosterCards[0].querySelector("img") ? rosterCards[0].querySelector("img").getAttribute("alt") : null,
    rosterBolds: opRoster.querySelectorAll("b").length
  };
})()
"""
            )

            # Global invariant: zero attribute breakout anywhere in the document.
            self.assertEqual(results["anyAuditAttr"], 0, f"Attribute injection detected: {results}")

            # 1. renderLte
            self.assertEqual(results["lteInjected"], 0)
            self.assertIn('<i class="xss-lte">123</i>', results["lteText"])
            self.assertIn('<i class="xss-lte">50</i>', results["lteText"])

            # 2. renderAlerts
            self.assertEqual(results["alertClass"], "alr sev-OTHER")
            self.assertEqual(results["alertBolds"], 0)
            self.assertIn("<b>alert-rule</b>", results["alertText"])

            # 3. renderFx
            self.assertEqual(results["fxInjected"], 0)
            self.assertIn('WIFI"<B>TBL</B>', results["fxText"])
            self.assertIn('<i class="xss-fx">42</i>', results["fxText"])
            self.assertIsNotNone(results["fxHref"])
            self.assertTrue(results["fxHref"].startswith("/api/exportfile?dir="))
            self.assertIn(f"deck_token={deck_token}", results["fxHref"])

            # 4. drawLTETruth
            self.assertEqual(results["lteTruthInjected"], 0)
            self.assertIn('<i class="xss-lte-n">77</i>', results["lteTruthText"])
            self.assertIn("<b>101</b>", results["lteTruthText"])

            # 5. drawVault (including null d.sha guard and raw attribute round-trip)
            self.assertEqual(results["vaultCount"], 2)
            self.assertEqual(results["vaultBolds"], 0)
            self.assertEqual(results["vaultFirstVname"], 'ring_" data-audit-marker="1<b>vname</b>.pcap')
            self.assertEqual(results["vaultFirstVsha"], 'abc" data-audit-marker="1<b>vsha</b>0123456789')
            self.assertEqual(results["vaultSecondVsha"], "")

            # 6. drawSigLab (DOM option construction preserves raw value & escapes text)
            self.assertEqual(results["sigOptionCount"], 2)
            self.assertEqual(results["sigOptionValue"], 'w:11:22" data-audit-marker="1<b>sig</b>')
            self.assertEqual(results["sigOptionText"], '<b>pres-label</b> & "quoted"')
            self.assertEqual(results["sigBolds"], 0)

            # 7. palList (data-k round-trips raw key without attribute injection)
            self.assertIn('w:aa:bb" data-audit-marker="1<b>k</b>', results["palDataKs"])
            self.assertIn('c:<i class="xss-lte">123</i>', results["palDataKs"])
            self.assertEqual(results["palNestedBolds"], 0)

            # 8. loadPres (presNow + presGrid escape keys and metric fields, preserve data-k)
            self.assertEqual(results["presNowInjected"], 0)
            self.assertEqual(results["presNowDataK"], 'w:11:22" data-audit-marker="1<b>sig</b>')
            self.assertEqual(results["presGridInjected"], 0)
            self.assertEqual(results["presGridDataK"], 'w:11:22" data-audit-marker="1<b>sig</b>')
            self.assertIn('<i class="xss-pres">2.5</i>', results["presGridText"])

            # 9. renderRoster (safeImageUrl blocks javascript: and //, esc() protects src & alt)
            self.assertEqual(results["rosterCardCount"], 3)
            self.assertEqual(results["rosterImgs"], [True, False, False])
            self.assertEqual(results["rosterFirstSrc"], '/assets/op.png" data-audit-marker="1')
            self.assertEqual(results["rosterFirstAlt"], '<b>safe-op</b> & "quoted"')
            self.assertEqual(results["rosterBolds"], 0)
        finally:
            if cdp is not None:
                cdp.close()
            chrome_proc.terminate()
            try:
                chrome_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                chrome_proc.kill()
            deck_srv.shutdown()
            deck_srv.server_close()
            deck_server.AUTH_TOKEN = orig_auth_token
            if orig_kiosk_token is not None:
                os.environ["DECK_KIOSK_TOKEN"] = orig_kiosk_token
            shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
