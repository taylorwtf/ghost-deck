#!/usr/bin/env python3
"""Playwright and strict-ES5 tests for secondary-view signature guards,
persistent #fStats text-node slots, #phyBig series caching, and Forensics WS decoupling.
"""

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

from playwright.sync_api import sync_playwright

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


def _strip_js_strings_and_comments(src):
    pattern = re.compile(
        r"//[^\n]*|/\*[\s\S]*?\*/|'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\""
    )
    return pattern.sub(" ", src)


def _make_snapshot(base_ts):
    # Use timestamps > 2h old so ago() returns stable minute/hour strings across 30 fast ticks
    old_first = base_ts - 7200
    old_last = base_ts - 3700
    return {
        "state": {
            "lte": "DIAG_LIVE_VIA_USB",
            "wifi": "SCANNING",
            "wifi_src": "wpa_ctrl",
            "ble": "STANDBY",
            "gnss": "STANDBY",
            "rtl_sdr": "STANDBY",
            "lte_diag_bytes": 524288,
            "wifi_networks": 2,
            "rrc_logs_total": 42,
            "mib_obs": 18,
            "paging_win": 7,
            "lte_sim": "NONE",
            "bridge_clients": 1,
            "lte_cells": [
                {
                    "pci": 117,
                    "earfcn": 600,
                    "rsrp": -82,
                    "tac": "0x1A2B",
                    "t": old_last,
                    "src": "diag",
                    "mib": {
                        "dl_bw": "10MHz",
                        "phich": "1/6",
                        "sched_br": 1,
                        "part_earfcn": 600,
                    },
                }
            ],
            "ts": "2026-12-21T18:00:00Z",
        },
        "wifi": [
            {
                "bssid": "aa:bb:cc:dd:ee:01",
                "ssid": "CORP_AP_01",
                "mhz": 2412,
                "chan": 1,
                "rssi": -54,
                "cipher": "WPA2",
                "first": old_first,
                "last": old_last,
            },
            {
                "bssid": "aa:bb:cc:dd:ee:02",
                "ssid": "<img src=x onerror=alert(1)>",
                "mhz": 5180,
                "chan": 36,
                "rssi": -68,
                "cipher": "<b>WPA3</b>",
                "first": old_first,
                "last": old_last,
            },
        ],
        "ring": [
            {"name": "ring_001.dlf", "size": 2097152},
            {"name": "ring_002.dlf", "size": 1048576},
        ],
        "phy": {
            "last_rssi": -76,
            "vals": [-78, -76, -75, -77, -76, -74, -75, -76],
        },
        "watchdog": {
            "rules_active": ["EVIL_TWIN", "NEW_BSSID"],
            "alerts": [
                {
                    "ts": "2026-12-21T17:50:00Z",
                    "rule": "EVIL_TWIN",
                    "sev": "HIGH",
                    "data": "Duplicate SSID detected",
                },
                {
                    "ts": "2026-12-21T17:55:00Z",
                    "rule": "<script>xss</script>",
                    "sev": "INFO",
                    "data": "<b>payload</b>",
                },
            ],
        },
        "ha_ts": old_last,
    }


def _make_exports(count=2, total=None):
    bundles = []
    for i in range(count):
        bundles.append(
            {
                "dir": f"2026-12-{20 - i:02d}_000000",
                "tables": {
                    "wifi": [120 + i, "sha256_w"],
                    "lte": [45 + i, "sha256_l"],
                },
            }
        )
    return {
        "exports": bundles,
        "returned": len(bundles),
        "total": total if total is not None else len(bundles),
    }


class TestSectionSignatureGuards(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = _ReusableTCPServer(("127.0.0.1", 0), _QuietHandler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def test_strict_es5_syntax_in_section_guards_and_renderers(self):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html = fh.read()
        scripts = re.findall(r"<script[^>]*>([\s\S]*?)</script>", html)
        self.assertTrue(scripts, "Expected inline script block in deck/index.html")
        main_js = "\n".join(scripts)

        helper_s = main_js.index("var _secHtmlSig={};")
        helper_e = main_js.index("var _HUD_SVG_NS=")
        render_s = main_js.index("function render(){")
        render_e = main_js.index("function shortSt(")
        sec_s = main_js.index("function renderWifi(){")
        sec_e = main_js.index("var ACTS=[")
        foot_s = main_js.index("var _footSlots=null;")
        foot_e = main_js.index("function refreshStaleEndpoints(")

        modified_js = "\n".join(
            [
                main_js[helper_s:helper_e],
                main_js[render_s:render_e],
                main_js[sec_s:sec_e],
                main_js[foot_s:foot_e],
            ]
        )
        cleaned = _strip_js_strings_and_comments(modified_js)
        forbidden = [
            (r"\blet\b", "ES6 let"),
            (r"\bconst\b", "ES6 const"),
            (r"=>", "ES6 arrow function"),
            (r"`", "ES6 template literal"),
            (r"\bclass\b", "ES6 class"),
            (r"\basync\b", "ES8 async"),
            (r"\bawait\b", "ES8 await"),
            (r"\?\?", "ES2020 nullish coalescing"),
            (r"\?\.", "ES2020 optional chaining"),
            (r"\.\.\.", "ES6 spread/rest"),
            (r"Number\.isFinite", "ES6 Number.isFinite"),
        ]
        for pat, label in forbidden:
            self.assertIsNone(
                re.search(pat, cleaned),
                f"Found forbidden {label} in modified section-guard script",
            )

        # Ensure full inline script parses cleanly in Node
        node = shutil.which("node")
        if node:
            for idx, body in enumerate(scripts):
                if not body.strip():
                    continue
                proc = subprocess.run(
                    [
                        node,
                        "-e",
                        "var fs=require('fs'); new Function(fs.readFileSync(0,'utf8'));",
                    ],
                    input=body,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(
                    proc.returncode, 0, f"Script #{idx} syntax error: {proc.stderr}"
                )

    def test_unchanged_ticks_zero_writes_forensics_click_and_live_updates(self):
        exports_state = {"payload": _make_exports(2, total=2), "calls": 0}
        export_downloads = []

        def handle_api(route):
            url = route.request.url
            if "/api/exports" in url:
                exports_state["calls"] += 1
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(exports_state["payload"]),
                )
            elif "/api/exportfile" in url:
                export_downloads.append(url)
                route.fulfill(
                    status=200,
                    content_type="text/csv",
                    body="col1,col2\n1,2\n",
                )
            else:
                route.fulfill(status=200, content_type="application/json", body="{}")

        with sync_playwright() as p:
            browser = p.chromium.launch(
                args=["--no-sandbox", "--disable-dev-shm-usage"]
            )
            ctx = browser.new_context(viewport={"width": 1280, "height": 800})
            page = ctx.new_page()
            page_errors = []
            page.on("pageerror", lambda exc: page_errors.append(str(exc)))
            page.route("**/api/**", handle_api)

            # Spy on Element.prototype.innerHTML setter and #phyBig 2D context before page scripts run
            page.add_init_script(
                """
                (function() {
                    var watchedIds = {
                        fStats: 1, sensorCards: 1, wifiRows: 1, lteCells: 1,
                        ringList: 1, decStats: 1, rulesList: 1, haBox: 1,
                        alertRows: 1, fxLegend: 1, exportsList: 1
                    };
                    window.__ihCounts = {};
                    window.__resetIhCounts = function() {
                        for (var k in watchedIds) window.__ihCounts[k] = 0;
                    };
                    window.__resetIhCounts();

                    var desc = Object.getOwnPropertyDescriptor(Element.prototype, 'innerHTML');
                    if (desc && desc.set) {
                        Object.defineProperty(Element.prototype, 'innerHTML', {
                            get: desc.get,
                            set: function(v) {
                                if (this && this.id && watchedIds[this.id]) {
                                    window.__ihCounts[this.id] = (window.__ihCounts[this.id] || 0) + 1;
                                }
                                return desc.set.call(this, v);
                            },
                            configurable: true
                        });
                    }

                    window.__phyBigDraws = 0;
                    var origGetCtx = HTMLCanvasElement.prototype.getContext;
                    HTMLCanvasElement.prototype.getContext = function(type) {
                        var ctx = origGetCtx.apply(this, arguments);
                        if (this && this.id === 'phyBig' && type === '2d' && ctx && !ctx.__spied) {
                            ctx.__spied = true;
                            var origFillRect = ctx.fillRect;
                            ctx.fillRect = function() {
                                window.__phyBigDraws++;
                                return origFillRect.apply(this, arguments);
                            };
                        }
                        return ctx;
                    };
                })();
                """
            )

            page.goto(
                f"http://127.0.0.1:{self.port}/index.html",
                wait_until="domcontentloaded",
            )
            page.evaluate(
                """() => {
                    var b = document.getElementById('bootz');
                    if (b) b.style.display = 'none';
                    if (window.ws) { window.ws.onclose = null; try { window.ws.close(); } catch(e) {} }
                    window.connect = function(){};
                    window.poll = function(){};
                }"""
            )

            base_ts = time.time()
            snap = _make_snapshot(base_ts)

            # Seed initial telemetry and visit every view once so all 11 targets + #phyBig perform initial render
            page.evaluate(
                """(m) => {
                    window.M = m;
                    window.HISTS = {};
                    window.OCC = {};
                    window.PRES = 0;
                    window.WATCH = {};
                    window.INS = null;
                    window.lastMsg = Date.now();
                    window.IS_CACHED = false;
                    window.render();
                }""",
                snap,
            )

            for view in ("wifi", "lte", "alr", "fx"):
                page.evaluate("(v) => window.setView(v)", view)
                if view == "fx":
                    page.wait_for_function(
                        "window.FXLOADED === true && document.querySelectorAll('#exportsList a.btn').length > 0"
                    )

            # Optional screenshot capture of all 4 secondary views
            shot_dir = os.environ.get("CAPTURE_SECTION_SCREENSHOT_DIR")
            if shot_dir:
                os.makedirs(shot_dir, exist_ok=True)
                for view in ("wifi", "lte", "alr", "fx"):
                    page.evaluate("(v) => window.setView(v)", view)
                    page.wait_for_timeout(120)
                    page.screenshot(path=os.path.join(shot_dir, f"view_{view}.png"))

            # Verify initial XSS escaping and rendered parity across all views
            xss_check = page.evaluate(
                """() => ({
                    injected: !!document.querySelector(
                        '#fStats img, #wifiRows img, #wifiRows b, #lteCells script, ' +
                        '#rulesList script, #alertRows script, #alertRows b, #exportsList script'
                    ),
                    fStatsText: document.getElementById('fStats').textContent,
                    fxLegendText: document.getElementById('fxLegend').textContent,
                    wifiCount: document.querySelectorAll('#wifiRows .row').length,
                    lteCellsCount: document.querySelectorAll('#lteCells .card').length,
                    alertCount: document.querySelectorAll('#alertRows .alr').length,
                    exportLinks: document.querySelectorAll('#exportsList a.btn').length
                })"""
            )
            self.assertFalse(xss_check["injected"])
            self.assertIn("UP ", xss_check["fStatsText"])
            self.assertIn("SEEN ", xss_check["fStatsText"])
            self.assertIn("MODE DIAG_LIVE_VIA_USB", xss_check["fStatsText"])
            self.assertIn("SHA256-manifested", xss_check["fxLegendText"])
            self.assertEqual(xss_check["wifiCount"], 2)
            self.assertEqual(xss_check["lteCellsCount"], 1)
            self.assertEqual(xss_check["alertCount"], 2)
            self.assertEqual(xss_check["exportLinks"], 4)

            # 1. Acceptance Criterion 1:
            # 30 consecutive WS snapshots with unchanged secondary-view data across every view
            # -> 0 innerHTML writes across all 11 targets and 0 #phyBig redraws.
            for view in ("hud", "wifi", "lte", "alr", "fx"):
                page.evaluate(
                    """(v) => {
                        window.setView(v);
                        window.__resetIhCounts();
                        window.__phyBigDraws = 0;
                    }""",
                    view,
                )
                res_30 = page.evaluate(
                    """(m) => {
                        for (var i = 0; i < 30; i++) {
                            window.M = JSON.parse(JSON.stringify(m));
                            window.lastMsg = Date.now();
                            window.render();
                        }
                        return {
                            ih: Object.assign({}, window.__ihCounts),
                            phyDraws: window.__phyBigDraws,
                            dirtyFx: window.DIRTY.fx
                        };
                    }""",
                    snap,
                )
                for target_id, count in res_30["ih"].items():
                    self.assertEqual(
                        count,
                        0,
                        f"Expected 0 innerHTML writes to #{target_id} on view={view} over 30 unchanged ticks, got {count}",
                    )
                self.assertEqual(
                    res_30["phyDraws"],
                    0,
                    f"Expected 0 #phyBig redraws on view={view} over 30 unchanged ticks, got {res_30['phyDraws']}",
                )
                self.assertFalse(
                    res_30["dirtyFx"],
                    f"DIRTY.fx must stay false during WS render() ticks (view={view})",
                )

            # Verify switching views does NOT reset cached signatures
            switch_res = page.evaluate(
                """() => {
                    window.__resetIhCounts();
                    window.__phyBigDraws = 0;
                    window.setView('wifi');
                    window.setView('lte');
                    window.setView('alr');
                    window.setView('fx');
                    window.setView('hud');
                    return {ih: Object.assign({}, window.__ihCounts), phyDraws: window.__phyBigDraws};
                }"""
            )
            for target_id, count in switch_res["ih"].items():
                self.assertEqual(
                    count,
                    0,
                    f"View switch unexpectedly wrote innerHTML to #{target_id} ({count})",
                )
            self.assertEqual(switch_res["phyDraws"], 0)

            # 2. Acceptance Criterion 2:
            # Clicking an export link in #exportsList during active 2-second WS ticks
            # never loses the target anchor node between pointerdown and click.
            page.evaluate("window.setView('fx');")
            click_res = page.evaluate(
                """(m) => {
                    var link = document.querySelector('#exportsList a.btn');
                    if (!link) return {ok: false, reason: 'missing link'};
                    var clicked = false;
                    link.addEventListener('click', function(ev) {
                        ev.preventDefault();
                        clicked = true;
                    });
                    link.dispatchEvent(new PointerEvent('pointerdown', {bubbles: true}));
                    // Simulate 5 incoming 2-second WS snapshots between pointerdown and click
                    for (var i = 0; i < 5; i++) {
                        var nextM = JSON.parse(JSON.stringify(m));
                        nextM.state.lte_diag_bytes += (i + 1) * 4096;
                        window.M = nextM;
                        window.lastMsg = Date.now();
                        window.render();
                    }
                    var sameNode = (document.querySelector('#exportsList a.btn') === link);
                    var connected = link.isConnected;
                    link.dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true}));
                    return {ok: true, sameNode: sameNode, connected: connected, clicked: clicked};
                }""",
                snap,
            )
            self.assertTrue(click_res["ok"])
            self.assertTrue(click_res["sameNode"])
            self.assertTrue(click_res["connected"])
            self.assertTrue(click_res["clicked"])

            # loadExports() returning identical payload keeps anchor mounted (0 innerHTML writes)
            same_exp_res = page.evaluate(
                """() => {
                    window.__savedLink = document.querySelector('#exportsList a.btn');
                    window.__resetIhCounts();
                    window.loadExports();
                }"""
            )
            page.wait_for_timeout(150)
            after_same_exp = page.evaluate(
                """() => ({
                    sameNode: document.querySelector('#exportsList a.btn') === window.__savedLink,
                    connected: !!(window.__savedLink && window.__savedLink.isConnected),
                    exportsWrites: window.__ihCounts.exportsList,
                    legendWrites: window.__ihCounts.fxLegend
                })"""
            )
            self.assertTrue(after_same_exp["sameNode"])
            self.assertTrue(after_same_exp["connected"])
            self.assertEqual(after_same_exp["exportsWrites"], 0)
            self.assertEqual(after_same_exp["legendWrites"], 0)

            # loadExports() returning changed FXEXPORTS_TOTAL / FXEXPORTS updates #exportsList
            exports_state["payload"] = _make_exports(3, total=10)
            page.evaluate(
                """() => {
                    window.__resetIhCounts();
                    window.loadExports();
                }"""
            )
            page.wait_for_function(
                "document.querySelectorAll('#exportsList a.btn').length === 6"
            )
            after_new_exp = page.evaluate(
                """() => ({
                    exportsWrites: window.__ihCounts.exportsList,
                    legendWrites: window.__ihCounts.fxLegend,
                    text: document.getElementById('exportsList').textContent
                })"""
            )
            self.assertEqual(after_new_exp["exportsWrites"], 1)
            self.assertEqual(after_new_exp["legendWrites"], 0)
            self.assertIn("Showing latest 3 of 10 retained export bundles", after_new_exp["text"])

            # 3. Acceptance Criterion 3:
            # Updating M.state, M.wifi, M.ring, M.phy.vals, M.watchdog updates ONLY the affected
            # section on the next render tick while unchanged sibling sections skip writes.

            # 3a. Footer (#fStats) updates via text nodes (0 innerHTML writes) when s.lte / seen / uptime change
            foot_res = page.evaluate(
                """(m) => {
                    var upSpan = document.querySelector('#fStats span.k');
                    window.__resetIhCounts();
                    var m2 = JSON.parse(JSON.stringify(m));
                    m2.state.lte = 'CAPTURE_STANDBY<xss>';
                    window.t0 = (Date.now() / 1000) - 600;
                    window.seen['extra_key'] = Date.now() / 1000;
                    window.M = m2;
                    window.render();
                    return {
                        sameSpan: document.querySelector('#fStats span.k') === upSpan,
                        fStatsWrites: window.__ihCounts.fStats,
                        text: document.getElementById('fStats').textContent,
                        hasXssNode: !!document.querySelector('#fStats xss')
                    };
                }""",
                snap,
            )
            self.assertTrue(foot_res["sameSpan"])
            self.assertEqual(foot_res["fStatsWrites"], 0)
            self.assertIn("10m", foot_res["text"])
            self.assertIn("CAPTURE_STANDBY<xss>", foot_res["text"])
            self.assertFalse(foot_res["hasXssNode"])

            # 3b. Wi-Fi view: change M.state.ble -> #sensorCards updates, #wifiRows skips
            #                 change M.wifi -> #wifiRows updates, #sensorCards skips
            wifi_res = page.evaluate(
                """(m) => {
                    window.M = JSON.parse(JSON.stringify(m));
                    window.setView('wifi');
                    window.render();

                    window.__resetIhCounts();
                    window.M.state.ble = 'SCANNING_LIVE';
                    window.render();
                    var afterBle = Object.assign({}, window.__ihCounts);
                    var sensorText = document.getElementById('sensorCards').textContent;

                    window.__resetIhCounts();
                    window.M.wifi.push({
                        bssid: 'aa:bb:cc:dd:ee:99',
                        ssid: 'NEW_AP_99',
                        mhz: 2437,
                        chan: 6,
                        rssi: -61,
                        cipher: 'WPA2',
                        first: window.M.wifi[0].first,
                        last: window.M.wifi[0].last
                    });
                    window.render();
                    var afterWifi = Object.assign({}, window.__ihCounts);
                    var wifiText = document.getElementById('wifiRows').textContent;

                    return {
                        afterBle: afterBle,
                        sensorText: sensorText,
                        afterWifi: afterWifi,
                        wifiText: wifiText
                    };
                }""",
                snap,
            )
            self.assertEqual(wifi_res["afterBle"]["sensorCards"], 1)
            self.assertEqual(wifi_res["afterBle"]["wifiRows"], 0)
            self.assertIn("SCANNING_LIVE", wifi_res["sensorText"])
            self.assertEqual(wifi_res["afterWifi"]["sensorCards"], 0)
            self.assertEqual(wifi_res["afterWifi"]["wifiRows"], 1)
            self.assertIn("NEW_AP_99", wifi_res["wifiText"])

            # 3c. LTE view: sibling isolation across #lteCells, #ringList, #decStats, and #phyBig + forcePhy
            lte_res = page.evaluate(
                """(m) => {
                    window.M = JSON.parse(JSON.stringify(m));
                    window.setView('lte');
                    window.render();

                    // Change M.ring only
                    window.__resetIhCounts();
                    window.__phyBigDraws = 0;
                    window.M.ring.push({name: 'ring_003.dlf', size: 3145728});
                    window.render();
                    var afterRing = {ih: Object.assign({}, window.__ihCounts), phy: window.__phyBigDraws};

                    // Change M.state.lte_diag_bytes only -> #decStats only
                    window.__resetIhCounts();
                    window.__phyBigDraws = 0;
                    window.M.state.lte_diag_bytes += 102400;
                    window.render();
                    var afterDec = {ih: Object.assign({}, window.__ihCounts), phy: window.__phyBigDraws};

                    // Change M.phy.vals only -> #phyBig only
                    window.__resetIhCounts();
                    window.__phyBigDraws = 0;
                    window.M.phy.vals = [-70, -68, -65, -66, -64, -62];
                    window.render();
                    var afterPhy = {ih: Object.assign({}, window.__ihCounts), phy: window.__phyBigDraws};

                    // Unchanged renderLte(true) -> forces #phyBig redraw (document.fonts.ready path) while HTML skips
                    window.__resetIhCounts();
                    window.__phyBigDraws = 0;
                    window.renderLte(true);
                    var afterForce = {ih: Object.assign({}, window.__ihCounts), phy: window.__phyBigDraws};

                    return {
                        afterRing: afterRing,
                        afterDec: afterDec,
                        afterPhy: afterPhy,
                        afterForce: afterForce,
                        ringText: document.getElementById('ringList').textContent
                    };
                }""",
                snap,
            )
            self.assertEqual(lte_res["afterRing"]["ih"]["ringList"], 1)
            self.assertEqual(lte_res["afterRing"]["ih"]["lteCells"], 0)
            self.assertEqual(lte_res["afterRing"]["ih"]["decStats"], 0)
            self.assertEqual(lte_res["afterRing"]["phy"], 0)
            self.assertIn("ring_003.dlf", lte_res["ringText"])

            self.assertEqual(lte_res["afterDec"]["ih"]["decStats"], 1)
            self.assertEqual(lte_res["afterDec"]["ih"]["lteCells"], 0)
            self.assertEqual(lte_res["afterDec"]["ih"]["ringList"], 0)
            self.assertEqual(lte_res["afterDec"]["phy"], 0)

            self.assertGreater(lte_res["afterPhy"]["phy"], 0)
            self.assertEqual(lte_res["afterPhy"]["ih"]["lteCells"], 0)
            self.assertEqual(lte_res["afterPhy"]["ih"]["ringList"], 0)
            self.assertEqual(lte_res["afterPhy"]["ih"]["decStats"], 0)

            self.assertGreater(lte_res["afterForce"]["phy"], 0)
            self.assertEqual(lte_res["afterForce"]["ih"]["lteCells"], 0)
            self.assertEqual(lte_res["afterForce"]["ih"]["ringList"], 0)
            self.assertEqual(lte_res["afterForce"]["ih"]["decStats"], 0)

            # 3d. Alerts view: sibling isolation across #rulesList, #haBox, #alertRows
            alr_res = page.evaluate(
                """(m) => {
                    window.M = JSON.parse(JSON.stringify(m));
                    window.setView('alr');
                    window.render();

                    // Change rules_active only
                    window.__resetIhCounts();
                    window.M.watchdog.rules_active.push('CELL_RECONFIG');
                    window.render();
                    var afterRules = Object.assign({}, window.__ihCounts);

                    // Change alerts only
                    window.__resetIhCounts();
                    window.M.watchdog.alerts.push({
                        ts: '2026-12-21T18:05:00Z',
                        rule: 'NEW_CELL',
                        sev: 'HIGH',
                        data: 'PCI 250 observed'
                    });
                    window.render();
                    var afterAlerts = Object.assign({}, window.__ihCounts);

                    // External DOM clear recovery check
                    document.getElementById('rulesList').innerHTML = '';
                    window.__resetIhCounts();
                    window.render();
                    var afterClear = Object.assign({}, window.__ihCounts);
                    var rulesCount = document.querySelectorAll('#rulesList .pill').length;

                    return {
                        afterRules: afterRules,
                        afterAlerts: afterAlerts,
                        afterClear: afterClear,
                        rulesCount: rulesCount
                    };
                }""",
                snap,
            )
            self.assertEqual(alr_res["afterRules"]["rulesList"], 1)
            self.assertEqual(alr_res["afterRules"]["haBox"], 0)
            self.assertEqual(alr_res["afterRules"]["alertRows"], 0)

            self.assertEqual(alr_res["afterAlerts"]["alertRows"], 1)
            self.assertEqual(alr_res["afterAlerts"]["rulesList"], 0)
            self.assertEqual(alr_res["afterAlerts"]["haBox"], 0)

            self.assertEqual(alr_res["afterClear"]["rulesList"], 1)
            self.assertEqual(alr_res["rulesCount"], 3)

            self.assertEqual(page_errors, [])
            browser.close()


if __name__ == "__main__":
    unittest.main()
