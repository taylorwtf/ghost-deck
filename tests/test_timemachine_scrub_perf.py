"""Unit and Playwright tests for Time Machine scrub coalescing, binary search, and reflow/render gating."""

import http.server
import json
import os
import re
import shutil
import socketserver
import subprocess
import threading
import time
import unittest

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=DECK_DIR, **kwargs)

    def log_message(self, format, *args):
        pass


class _ReusableTCPServer(socketserver.TCPServer):
    allow_reuse_address = True


def _read_index_html():
    with open(INDEX_HTML, "r", encoding="utf-8") as fh:
        return fh.read()


def _extract_js_block(html, start_marker, end_marker):
    start = html.find(start_marker)
    if start < 0:
        raise AssertionError(f"Start marker not found: {start_marker!r}")
    end = html.find(end_marker, start)
    if end < 0:
        raise AssertionError(f"End marker not found: {end_marker!r}")
    return html[start:end]


def _run_node(script_body):
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node not installed")
    proc = subprocess.run(
        [node, "-e", script_body],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"Node script failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return json.loads(proc.stdout.strip())


def _make_stage2_and_hists(now_s, n_contacts=60, n_samples=720):
    wifis = []
    hists = {}
    for i in range(n_contacts):
        bssid = f"aa:bb:cc:dd:{i // 256:02x}:{i % 256:02x}"
        wifis.append(
            {
                "bssid": bssid,
                "ssid": f"EMITTER_{i:02d}",
                "mhz": 2412 + (i % 11) * 5 if i < 30 else 5180 + (i % 12) * 20,
                "chan": 1 + (i % 11) if i < 30 else 36 + (i % 12) * 4,
                "rssi": -50 - (i % 35),
                "cipher": "WPA2",
                "first": now_s - 86400,
                "last": now_s - (i % 10),
            }
        )
        base = -50 - (i % 35)
        hists["w:" + bssid] = [
            [now_s - (n_samples - 1 - j) * 120, base + ((i + j) % 7) - 3]
            for j in range(n_samples)
        ]

    stage2 = {
        "state": {
            "lte": "DIAG_LIVE_VIA_USB",
            "wifi": "SCANNING",
            "ble": "STANDBY",
            "gnss": "STANDBY",
            "rtl_sdr": "STANDBY",
            "lte_diag_bytes": 512000,
            "wifi_networks": n_contacts,
            "lte_cells": [],
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_s)),
        },
        "wifi": wifis,
        "watchdog": {
            "alerts": [
                {
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_s - 30)),
                    "rule": "NEW_BSSID",
                    "sev": "INFO",
                    "data": "test alert",
                }
            ]
        },
        "phy": {"last_rssi": -68, "vals": [-70 + (j % 8) for j in range(60)]},
        "ring": [{"name": "ring_0.dlf", "size": 1048576}],
        "ha_ts": now_s - 5,
    }
    field_row = "".join(chr(143 - 60) if m > 1200 else " " for m in range(1440))
    field_data = {
        "t1": now_s,
        "mins": 1440,
        "keys": [
            {
                "k": "w:aa:bb:cc:dd:00:00",
                "kind": "wifi",
                "mhz": 2437,
                "label": "EMITTER_00",
                "row": field_row,
            }
        ],
        "evts": [],
        "watch": [],
    }
    return stage2, hists, field_data


class TestTimeMachineScrubUnit(unittest.TestCase):
    def test_strict_es5_syntax_across_modified_blocks(self):
        html = _read_index_html()
        tm_block = _extract_js_block(html, "var TM_HISTS=null;", "var DIRTY=")
        render_block = _extract_js_block(html, "function render(isLivePush){", "function shortSt(")
        view_block = _extract_js_block(html, "function setView(v){", "setTimeout(function(){fetch(\"/api/hist\")")
        sync_block = _extract_js_block(html, "function syncFieldSize(){", "addEventListener(\"resize\",syncFieldSize);")
        combined = "\n".join([tm_block, render_block, view_block, sync_block])

        forbidden = [
            (r"\blet\s+", "ES6 let"),
            (r"\bconst\s+", "ES6 const"),
            (r"=>", "ES6 arrow function"),
            (r"`", "ES6 template literal"),
            (r"\bclass\s+", "ES6 class"),
            (r"\basync\s+", "ES2017 async"),
            (r"\bawait\s+", "ES2017 await"),
            (r"\?\.", "ES2020 optional chaining"),
            (r"\?\?", "ES2020 nullish coalescing"),
            (r"\bResizeObserver\b", "ResizeObserver"),
        ]
        for pat, label in forbidden:
            self.assertIsNone(re.search(pat, combined), f"Found forbidden {label} in modified JS")

        res = _run_node(
            "new Function(" + json.dumps(combined) + "); console.log(JSON.stringify({ok: true}));"
        )
        self.assertTrue(res["ok"])

    def test_binary_search_tmCons_matches_linear_scan_exact_equivalence(self):
        html = _read_index_html()
        tm_block = _extract_js_block(html, "var TM_HISTS=null;", "var _renderCons=null")
        script = f"""
var FIXED_NOW = 1766000000;
Date.now = function() {{ return FIXED_NOW * 1000; }};
var VIEW = "hud", M = null, HISTS = {{}}, HISTS_REV = 0;
var domNodes = {{}};
function $(id) {{
  if (!domNodes[id]) domNodes[id] = {{ style: {{ display: "none" }}, textContent: "", value: 0, setAttribute: function() {{}} }};
  return domNodes[id];
}}
function render() {{}}
function fetch() {{ return Promise.resolve({{ ok: true, json: function() {{ return Promise.resolve({{}}); }} }}); }}
{tm_block}

function linearTmCons(cons) {{
  var src = TM_HISTS || HISTS;
  if (!TM.on || !src) return cons;
  var t = TM.t, out = [];
  for (var i = 0; i < cons.length; i++) {{
    var c = cons[i], pts = src[c.skey || c.key] || [], best = null, bd = 1e9;
    for (var j = 0; j < pts.length; j++) {{
      var d = Math.abs(pts[j][0] - t);
      if (d < bd) {{ bd = d; best = pts[j]; }}
    }}
    if (best && bd <= 300) {{
      var cc = {{}};
      for (var kk in c) cc[kk] = c[kk];
      cc.sig = best[1];
      cc._age = bd;
      out.push(cc);
    }}
  }}
  out.sort(function(a, b) {{ return a._age - b._age; }});
  return out;
}}

var h720 = [];
for (var j = 0; j < 720; j++) h720.push([FIXED_NOW - (719 - j) * 120, -45 - (j % 40)]);

TM_HISTS = {{
  "empty": [],
  "single": [[FIXED_NOW - 1000, -61]],
  "tie": [[FIXED_NOW - 1200, -52], [FIXED_NOW - 1000, -77]],
  "dups": [[FIXED_NOW - 1200, -51], [FIXED_NOW - 1200, -88], [FIXED_NOW - 900, -64]],
  "dense": h720
}};
var contacts = [
  {{ key: "empty", skey: "empty", type: "WIFI BSS", sig: -90 }},
  {{ key: "single", skey: "single", type: "WIFI BSS", sig: -90 }},
  {{ key: "tie", skey: "tie", type: "WIFI BSS", sig: -90 }},
  {{ key: "dups", skey: "dups", type: "WIFI BSS", sig: -90 }},
  {{ key: "dense", skey: "dense", type: "WIFI BSS", sig: -90 }}
];

TM.on = true;
var probeTs = [
  FIXED_NOW - 1301, // 301s before single -> excluded
  FIXED_NOW - 1300, // exact 300s boundary for single -> included
  FIXED_NOW - 1100, // exact midpoint tie between 1200 and 1000 -> earlier (-52) wins
  FIXED_NOW - 1150, // duplicate timestamp at 1200 -> first (-51) wins
  FIXED_NOW - 1000, // exact match
  FIXED_NOW - 700,  // exact 300s after single -> included
  FIXED_NOW - 699,  // 301s after single -> excluded
  FIXED_NOW - 43200,
  FIXED_NOW - 86280,
  FIXED_NOW,
  FIXED_NOW + 500
];

var mismatches = [];
for (var p = 0; p < probeTs.length; p++) {{
  TM.t = probeTs[p];
  var got = tmCons(contacts);
  var exp = linearTmCons(contacts);
  if (JSON.stringify(got) !== JSON.stringify(exp)) {{
    mismatches.push({{ t: TM.t, got: got, exp: exp }});
  }}
}}

// Also verify fallback to HISTS when TM_HISTS is null
TM_HISTS = null;
HISTS = {{ "single": [[FIXED_NOW - 1000, -66]] }};
TM.t = FIXED_NOW - 900;
var fbGot = tmCons(contacts);
var fbExp = linearTmCons(contacts);

console.log(JSON.stringify({{
  mismatches: mismatches,
  fallbackMatch: JSON.stringify(fbGot) === JSON.stringify(fbExp),
  fallbackCount: fbGot.length
}}));
"""
        res = _run_node(script)
        self.assertEqual(res["mismatches"], [])
        self.assertTrue(res["fallbackMatch"])
        self.assertEqual(res["fallbackCount"], 1)

    def test_raf_coalescing_and_flush_on_change_live_and_play(self):
        html = _read_index_html()
        tm_block = _extract_js_block(html, "var TM_HISTS=null;", "var _renderCons=null")
        script = f"""
var FIXED_NOW_MS = 1766000000000;
Date.now = function() {{ return FIXED_NOW_MS; }};
var VIEW = "hud", M = {{ state: {{}} }}, HISTS = {{}}, HISTS_REV = 0;
var domNodes = {{}};
function $(id) {{
  if (!domNodes[id]) domNodes[id] = {{ style: {{ display: "none" }}, textContent: "", value: 0, setAttribute: function() {{}} }};
  return domNodes[id];
}}
var renderCount = 0;
function render() {{ renderCount++; }}
function fetch() {{ return Promise.resolve({{ ok: true, json: function() {{ return Promise.resolve({{}}); }} }}); }}
var rafQueue = [];
var nextRafId = 1;
function requestAnimationFrame(cb) {{
  var id = nextRafId++;
  rafQueue.push({{ id: id, cb: cb, cancelled: false }});
  return id;
}}
function cancelAnimationFrame(id) {{
  for (var i = 0; i < rafQueue.length; i++) {{
    if (rafQueue[i].id === id) rafQueue[i].cancelled = true;
  }}
}}
function runRaf() {{
  var batch = rafQueue.slice();
  rafQueue = [];
  for (var i = 0; i < batch.length; i++) {{
    if (!batch[i].cancelled) batch[i].cb();
  }}
}}
var ivFn = null;
function setInterval(fn) {{ ivFn = fn; return 42; }}
function clearInterval() {{ ivFn = null; }}

{tm_block}

var tmSetLog = [];
var origTmSet = tmSet;
tmSet = function(m) {{ tmSetLog.push(m); return origTmSet(m); }};

// 1. 20 rapid oninput events coalesce to 1 tmSet on rAF with latest offset (200)
var sl = $("tmsl");
for (var i = 1; i <= 20; i++) {{
  sl.value = String(i * 10);
  sl.oninput.call(sl);
}}
var beforeRafCalls = tmSetLog.length;
runRaf();
var afterRafCalls = tmSetLog.slice();

// 2. onchange flushes pending offset immediately before rAF fires
tmSetLog = [];
sl.value = "330";
sl.oninput.call(sl);
sl.onchange.call(sl);
var afterChangeCalls = tmSetLog.slice();
runRaf();
var afterChangeRafCalls = tmSetLog.slice();

// 3. tmLive cancels pending rAF so next frame does not overwrite LIVE
tmSetLog = [];
sl.value = "500";
sl.oninput.call(sl);
tmLive();
runRaf();
var afterLiveState = {{ on: TM.on, calls: tmSetLog.slice() }};

// 4. PLAY toggle flushes pending offset before starting interval from latest minute
tmSetLog = [];
sl.value = "120";
sl.oninput.call(sl);
$("tmpb").onclick.call($("tmpb"));
var afterPlayCalls = tmSetLog.slice();
if (ivFn) ivFn();
var afterFirstTick = tmSetLog.slice();
$("tmpb").onclick.call($("tmpb"));

console.log(JSON.stringify({{
  beforeRafCalls: beforeRafCalls,
  afterRafCalls: afterRafCalls,
  afterChangeCalls: afterChangeCalls,
  afterChangeRafCalls: afterChangeRafCalls,
  afterLiveState: afterLiveState,
  afterPlayCalls: afterPlayCalls,
  afterFirstTick: afterFirstTick
}}));
"""
        res = _run_node(script)
        self.assertEqual(res["beforeRafCalls"], 0)
        self.assertEqual(res["afterRafCalls"], [200])
        self.assertEqual(res["afterChangeCalls"], [330])
        self.assertEqual(res["afterChangeRafCalls"], [330])
        self.assertEqual(res["afterLiveState"], {"on": False, "calls": []})
        self.assertEqual(res["afterPlayCalls"], [120])
        self.assertEqual(res["afterFirstTick"], [120, 122])


@unittest.skipIf(sync_playwright is None, "playwright not installed")
class TestTimeMachineScrubBrowser(unittest.TestCase):
    def test_browser_scrub_coalescing_layout_gating_ws_skip_and_regressions(self):
        now_s = int(time.time())
        stage2, hists_24h, field_data = _make_stage2_and_hists(now_s, 60, 720)
        hists_40m = {k: v[-21:] for k, v in hists_24h.items()}

        server = _ReusableTCPServer(("127.0.0.1", 0), _QuietHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(
                    headless=True,
                    args=["--no-sandbox", "--disable-dev-shm-usage"],
                )
                context = browser.new_context(viewport={"width": 1920, "height": 1200})
                page = context.new_page()

                def route_handler(route):
                    url = route.request.url
                    if "/api/hists?mins=1440" in url:
                        route.fulfill(status=200, content_type="application/json", body=json.dumps(hists_24h))
                    elif "/api/hists" in url:
                        route.fulfill(status=200, content_type="application/json", body=json.dumps(hists_40m))
                    elif "/api/stage2" in url:
                        route.fulfill(status=200, content_type="application/json", body=json.dumps(stage2))
                    elif "/api/wifi" in url:
                        route.fulfill(status=200, content_type="application/json", body=json.dumps(stage2["wifi"]))
                    elif "/api/field_prov" in url:
                        route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps({"fix_n": 1, "streak": 0, "nofix_n": 0, "ring_n": 1, "talk_n": 0, "alerts_n": 1}),
                        )
                    elif "/api/field" in url:
                        route.fulfill(status=200, content_type="application/json", body=json.dumps(field_data))
                    elif "/api/meta" in url:
                        route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps({"watch": [], "occ": {"2.4G": 30, "5G": 30}, "presence_1h": 60}),
                        )
                    elif "/api/insights" in url:
                        route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps({"contacts": {}, "arrivals": [], "approaching": [], "receding": []}),
                        )
                    elif "/api/estate" in url:
                        route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps(
                                {
                                    "battery_pct": 85,
                                    "usb_online": "1",
                                    "daemons_up": 4,
                                    "daemons_total": 4,
                                    "rfdb_bytes": 10485760,
                                    "alerts_n": 1,
                                    "uptime_s": 3600,
                                    "ts": now_s,
                                }
                            ),
                        )
                    elif "/api/hist" in url:
                        route.fulfill(status=200, content_type="application/json", body=json.dumps({"cellcounts": []}))
                    elif "/api/acks" in url:
                        route.fulfill(status=200, content_type="application/json", body=json.dumps({}))
                    else:
                        route.continue_()

                page.route("**/api/**", route_handler)
                page.add_init_script(
                    """
                    window._mockWsInstances = [];
                    window.WebSocket = function(url) {
                        this.url = url;
                        this.readyState = 1;
                        this.close = function() {};
                        this.send = function() {};
                        window._mockWsInstances.push(this);
                    };
                    """
                )
                page.goto(f"http://127.0.0.1:{port}/index.html", wait_until="domcontentloaded")
                page.wait_for_timeout(300)

                # Hide boot overlay, deliver initial WS snapshot, and install counters
                page.evaluate(
                    """(payload) => {
                        var b = document.getElementById('bootz');
                        if (b) b.style.display = 'none';
                        var sock = window._mockWsInstances[0];
                        if (sock && sock.onmessage) sock.onmessage({ data: JSON.stringify(payload) });

                        window._counts = { tmSet: 0, tmCons: 0, renderHud: 0, syncFieldSize: 0, fieldWrapReads: 0 };
                        var wrap = document.getElementById('fieldWrap');
                        if (wrap) {
                            var cwDesc = Object.getOwnPropertyDescriptor(Element.prototype, 'clientWidth');
                            var chDesc = Object.getOwnPropertyDescriptor(Element.prototype, 'clientHeight');
                            Object.defineProperty(wrap, 'clientWidth', {
                                get: function() { window._counts.fieldWrapReads++; return cwDesc.get.call(this); }
                            });
                            Object.defineProperty(wrap, 'clientHeight', {
                                get: function() { window._counts.fieldWrapReads++; return chDesc.get.call(this); }
                            });
                        }
                        var origTmSet = window.tmSet;
                        window.tmSet = function() { window._counts.tmSet++; return origTmSet.apply(this, arguments); };
                        var origTmCons = window.tmCons;
                        window.tmCons = function() { window._counts.tmCons++; return origTmCons.apply(this, arguments); };
                        var origRenderHud = window.renderHud;
                        window.renderHud = function() { window._counts.renderHud++; return origRenderHud.apply(this, arguments); };
                        var origSync = window.syncFieldSize;
                        window.syncFieldSize = function() { window._counts.syncFieldSize++; return origSync.apply(this, arguments); };
                        window._resetCounts = function() {
                            for (var k in window._counts) window._counts[k] = 0;
                        };
                    }""",
                    stage2,
                )

                # Enter replay once so 24h history resolves
                page.evaluate("tmSet(60);")
                page.wait_for_timeout(300)

                # 1. 20-event #tmsl scrub burst on HUD -> 1 tmSet, 0 fieldWrapReads
                hud_scrub = page.evaluate(
                    """() => new Promise(function(resolve) {
                        window._resetCounts();
                        var sl = document.getElementById('tmsl');
                        for (var i = 1; i <= 20; i++) {
                            sl.value = String(i * 10);
                            sl.dispatchEvent(new Event('input'));
                        }
                        requestAnimationFrame(function() {
                            requestAnimationFrame(function() {
                                resolve({
                                    tmSet: window._counts.tmSet,
                                    fieldWrapReads: window._counts.fieldWrapReads,
                                    syncFieldSize: window._counts.syncFieldSize,
                                    minAgo: tmMinAgo()
                                });
                            });
                        });
                    })"""
                )
                self.assertEqual(hud_scrub["tmSet"], 1)
                self.assertEqual(hud_scrub["fieldWrapReads"], 0)
                self.assertEqual(hud_scrub["syncFieldSize"], 0)
                self.assertEqual(hud_scrub["minAgo"], 200)

                # 2. 10 live WebSocket payloads while paused in replay -> 0 tmCons, 0 renderHud, live clock/ribbon/lastMsg
                ws_paused = page.evaluate(
                    """(payload) => {
                        window._resetCounts();
                        var sock = window._mockWsInstances[0];
                        var prevMsg = lastMsg;
                        for (var i = 0; i < 10; i++) {
                            var p = JSON.parse(JSON.stringify(payload));
                            p.state.lte_diag_bytes = 700000 + i * 2048;
                            p.state.wifi_networks = 60 + i;
                            sock.onmessage({ data: JSON.stringify(p) });
                        }
                        return {
                            tmCons: window._counts.tmCons,
                            renderHud: window._counts.renderHud,
                            lastMsgUpdated: lastMsg >= prevMsg,
                            ribbon: document.getElementById('ribbon').textContent,
                            clock: document.getElementById('clock').textContent
                        };
                    }""",
                    stage2,
                )
                self.assertEqual(ws_paused["tmCons"], 0)
                self.assertEqual(ws_paused["renderHud"], 0)
                self.assertTrue(ws_paused["lastMsgUpdated"])
                self.assertIn("69 BSS", ws_paused["ribbon"])
                self.assertTrue(bool(ws_paused["clock"]))

                # 3. Switching away and back via setView("hud") still triggers renderHud in replay mode
                view_switch = page.evaluate(
                    """() => {
                        setView('wifi');
                        window._resetCounts();
                        setView('hud');
                        return { renderHud: window._counts.renderHud };
                    }"""
                )
                self.assertEqual(view_switch["renderHud"], 1)

                # 4. Keyboard shortcuts [, ], l and command palette tm60 / tm360 / live
                controls = page.evaluate(
                    """() => {
                        document.dispatchEvent(new KeyboardEvent('keydown', { key: 'l' }));
                        var afterL = TM.on;
                        document.dispatchEvent(new KeyboardEvent('keydown', { key: '[' }));
                        var afterLeft = tmMinAgo();
                        document.dispatchEvent(new KeyboardEvent('keydown', { key: '[' }));
                        var afterLeft2 = tmMinAgo();
                        document.dispatchEvent(new KeyboardEvent('keydown', { key: ']' }));
                        var afterRight = tmMinAgo();
                        // Command palette actions
                        tmSet(60);
                        var afterTm60 = tmMinAgo();
                        tmSet(360);
                        var afterTm360 = tmMinAgo();
                        tmLive();
                        var afterLive = TM.on;
                        return {
                            afterL: afterL,
                            afterLeft: afterLeft,
                            afterLeft2: afterLeft2,
                            afterRight: afterRight,
                            afterTm60: afterTm60,
                            afterTm360: afterTm360,
                            afterLive: afterLive
                        };
                    }"""
                )
                self.assertFalse(controls["afterL"])
                self.assertEqual(controls["afterLeft"], 5)
                self.assertEqual(controls["afterLeft2"], 10)
                self.assertEqual(controls["afterRight"], 5)
                self.assertEqual(controls["afterTm60"], 60)
                self.assertEqual(controls["afterTm360"], 360)
                self.assertFalse(controls["afterLive"])

                # 5. FIELD scrubbing with visible #tmrail triggers 0 redundant syncFieldSize reads,
                #    while window resize on FIELD still resizes #field canvas.
                field_check = page.evaluate(
                    """() => new Promise(function(resolve) {
                        setView('field');
                        setTimeout(function() {
                            var beforeW = document.getElementById('field').width;
                            window._resetCounts();
                            var sl = document.getElementById('tmsl');
                            for (var i = 1; i <= 10; i++) {
                                sl.value = String(100 + i * 10);
                                sl.dispatchEvent(new Event('input'));
                            }
                            requestAnimationFrame(function() {
                                requestAnimationFrame(function() {
                                    resolve({
                                        beforeW: beforeW,
                                        tmSet: window._counts.tmSet,
                                        syncFieldSize: window._counts.syncFieldSize,
                                        fieldWrapReads: window._counts.fieldWrapReads,
                                        minAgo: tmMinAgo()
                                    });
                                });
                            });
                        }, 250);
                    })"""
                )
                self.assertGreater(field_check["beforeW"], 0)
                self.assertEqual(field_check["tmSet"], 1)
                self.assertEqual(field_check["syncFieldSize"], 0)
                self.assertEqual(field_check["fieldWrapReads"], 0)
                self.assertEqual(field_check["minAgo"], 200)

                # Resize viewport while on FIELD view and confirm syncFieldSize updates canvas width
                page.set_viewport_size({"width": 1280, "height": 800})
                page.wait_for_timeout(150)
                resized_w = page.evaluate("document.getElementById('field').width")
                self.assertGreater(resized_w, 0)
                self.assertLess(resized_w, field_check["beforeW"])

                browser.close()
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
