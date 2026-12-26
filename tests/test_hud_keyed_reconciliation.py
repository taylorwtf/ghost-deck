import http.server
import json
import os
import re
import socketserver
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


def _make_payload(tick=0, wifi_count=25, lte_count=5, alert_count=45):
    now = time.time()
    wifis = []
    for i in range(wifi_count):
        bssid = f"aa:bb:cc:dd:ee:{i:02x}"
        if i == 0:
            ssid = "?"
        elif i == 2:
            ssid = "<img src=x onerror=alert(1)>"
        else:
            ssid = f"CORP_AP_{i:02d}"
        wifis.append(
            {
                "bssid": bssid,
                "ssid": ssid,
                "mhz": 2412 + (i % 11) * 5 if i < 15 else 5180 + (i - 15) * 20,
                "chan": 1 + (i % 11) if i < 15 else 36 + (i - 15) * 4,
                "rssi": None if i == 3 else (-48 - (i % 35) - (tick % 5)),
                "cipher": "WPA2",
                "first": now - 3600 - i * 60,
                "last": now - (i % 10),
            }
        )
    cells = []
    for i in range(lte_count):
        cells.append(
            {
                "pci": 100 + i * 17,
                "earfcn": 600 + i * 100,
                "rsrp": -75 - i * 4 - (tick % 4),
                "t": now - i * 5,
                "src": "diag",
                "mib": {"dl_bw": "10MHz", "phich": "1/6"},
            }
        )
    alerts = []
    for i in range(alert_count):
        ts = time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - (alert_count - i) * 120)
        )
        alerts.append(
            {
                "ts": ts,
                "rule": "<script>x</script>" if i == alert_count - 1 else f"RULE_{i % 6}",
                "sev": "HIGH" if i % 4 == 0 else "INFO",
                "data": "<b>xss</b>" if i == alert_count - 1 else f"Contact {i} anomaly",
            }
        )
    hists = {}
    for w in wifis:
        pts = []
        base = w["rssi"] if w["rssi"] is not None else -90
        for j in range(25 + tick):
            pts.append([now - (30 - j) * 60, base + ((j + tick) % 5) - 2])
        hists["w:" + w["bssid"]] = pts
    for c in cells:
        pts = []
        for j in range(18 + tick):
            pts.append([now - (20 - j) * 60, c["rsrp"] + ((j + tick) % 3) - 1])
        hists["c:" + str(c["pci"])] = pts

    ins_contacts = {
        "w:aa:bb:cc:dd:ee:01": {"slope": 1.2, "dwell_h": 2.0, "close": -50, "close_ago": 5, "last_ago": 5, "label": "AP1"},
        "c:100": {"slope": -0.8, "dwell_h": 1.5, "close": -75, "close_ago": 10, "last_ago": 10, "label": "PCI100"},
    }
    return {
        "M": {
            "state": {
                "lte": "DIAG_LIVE_VIA_USB",
                "wifi": "SCANNING",
                "ble": "STANDBY",
                "gnss": "STANDBY",
                "rtl_sdr": "STANDBY",
                "lte_diag_bytes": 512000 + tick * 2048,
                "wifi_networks": len(wifis),
                "lte_cells": cells,
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
            },
            "wifi": wifis,
            "watchdog": {"alerts": alerts, "rules_active": ["EVIL_TWIN", "NEW_BSSID"]},
            "phy": {
                "last_rssi": -72 - (tick % 3),
                "vals": [-75 + (j % 10) for j in range(60)],
            },
            "ring": [{"name": f"ring_{j}.dlf", "size": 1048576} for j in range(6)],
            "ha_ts": now - 15,
        },
        "HISTS": hists,
        "OCC": {"2.4G": 15, "SUB5": 5, "5G": 10},
        "PRES": 12,
        "WATCH": {"w:aa:bb:cc:dd:ee:01": 1, "c:100": 1},
        "INS": {
            "contacts": ins_contacts,
            "arrivals": [],
            "approaching": [],
            "receding": [],
        },
    }


def _strip_js_strings_and_comments(src):
    # Remove single-line comments, multi-line comments, and quoted strings
    pattern = re.compile(
        r"//[^\n]*|/\*[\s\S]*?\*/|'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\""
    )
    return pattern.sub(" ", src)


class TestHudKeyedReconciliation(unittest.TestCase):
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

    def test_strict_es5_syntax_in_hud_reconciler(self):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html = fh.read()
        scripts = re.findall(r"<script[^>]*>([\s\S]*?)</script>", html)
        self.assertTrue(scripts, "Expected script block in deck/index.html")
        # Extract the modified HUD reconciler and render/occStrip/updateHudScope regions
        main_js = "\n".join(scripts)
        start = main_js.index("var _HUD_SVG_NS=")
        end = main_js.index("function shortSt(")
        scope_start = main_js.index("var _hudScopeMeta=")
        scope_end = main_js.index("var HUD_BINS=")
        occ_start = main_js.index("var _hudOccSlots=")
        occ_end = main_js.index("var cbEl=")
        hit_start = main_js.index('(function(){var sc=$("hudScopeC");')
        hit_end = main_js.index("function chirp(")
        modified_js = (
            main_js[start:end]
            + "\n"
            + main_js[scope_start:scope_end]
            + "\n"
            + main_js[occ_start:occ_end]
            + "\n"
            + main_js[hit_start:hit_end]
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
        ]
        for pat, label in forbidden:
            self.assertIsNone(
                re.search(pat, cleaned),
                f"Found forbidden {label} in modified HUD script",
            )

    def test_reconciliation_perf_interactions_and_transitions(self):
        acks_store = {}
        ack_requests = []

        def handle_api(route):
            url = route.request.url
            if "/api/contact" in url:
                body = json.dumps(
                    {
                        "key": "w:aa:bb:cc:dd:ee:01",
                        "facts": {
                            "ssid": "CORP_AP_01",
                            "bssid": "aa:bb:cc:dd:ee:01",
                            "mhz": 2417,
                            "chan": 2,
                            "rssi": -49,
                            "cipher": "WPA2",
                            "first": time.time() - 3600,
                            "last": time.time() - 5,
                        },
                        "active_days_7d": 3,
                        "note": "verified",
                        "watch": True,
                        "hist": [[time.time() - 60, -52], [time.time(), -49]],
                    }
                )
                route.fulfill(status=200, content_type="application/json", body=body)
            elif "/api/ack" in url and route.request.method == "POST":
                data = json.loads(route.request.post_data or "{}")
                ack_requests.append(data)
                acks_store[data["id"]] = data["state"]
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"ok": True, "acks": acks_store}),
                )
            else:
                route.fulfill(status=200, content_type="application/json", body="{}")

        with sync_playwright() as p:
            browser = p.chromium.launch(
                args=["--no-sandbox", "--disable-dev-shm-usage"]
            )
            ctx = browser.new_context(viewport={"width": 1920, "height": 1200})
            page = ctx.new_page()
            page.route("**/api/**", handle_api)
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

            # Seed initial telemetry
            payload0 = _make_payload(0)
            page.evaluate(
                """(data) => {
                    window.M = data.M;
                    window.HISTS = data.HISTS;
                    window.OCC = data.OCC;
                    window.PRES = data.PRES;
                    window.WATCH = data.WATCH;
                    window.INS = data.INS;
                    window.lastMsg = Date.now();
                    window.IS_CACHED = false;
                    window.render();
                }""",
                payload0,
            )

            # 1. Verify visual/semantic parity & XSS safety
            parity = page.evaluate(
                """() => {
                    var rows = document.querySelectorAll('#cb .row');
                    var alrs = document.querySelectorAll('#alrBox .alr');
                    var hiddenEl = document.querySelector('#cb .hidden-ssid');
                    var watchEl = document.querySelector('#cb .wk');
                    var newEl = document.querySelector('#cb .pulse');
                    var truEl = document.querySelector('#cb .tr.tru');
                    var trdEl = document.querySelector('#cb .tr.trd');
                    var noRead = false;
                    var sigvs = document.querySelectorAll('#cb .sigv');
                    for (var i = 0; i < sigvs.length; i++) {
                        if (sigvs[i].textContent === 'NO READ') noRead = true;
                    }
                    var injectedImg = document.querySelector('#cb img, #alrBox script, #alrBox b');
                    return {
                        rowCount: rows.length,
                        alrCount: alrs.length,
                        hasHidden: !!(hiddenEl && hiddenEl.textContent === '<hidden>'),
                        hasWatch: !!(watchEl && watchEl.style.display !== 'none'),
                        hasNew: !!(newEl && newEl.style.display !== 'none'),
                        hasTru: !!(truEl && truEl.style.display !== 'none'),
                        hasTrd: !!(trdEl && trdEl.style.display !== 'none'),
                        hasNoRead: noRead,
                        hasInjectedHtml: !!injectedImg,
                        scopeMeta: document.getElementById('scopeMeta').textContent
                    };
                }"""
            )
            self.assertEqual(parity["rowCount"], 30)
            self.assertEqual(parity["alrCount"], 39)
            self.assertTrue(parity["hasHidden"])
            self.assertTrue(parity["hasWatch"])
            self.assertTrue(parity["hasNew"])
            self.assertTrue(parity["hasTru"])
            self.assertTrue(parity["hasTrd"])
            self.assertTrue(parity["hasNoRead"])
            self.assertFalse(parity["hasInjectedHtml"])
            self.assertIn("29 ACTIVE CARRIERS", parity["scopeMeta"])

            # Capture screenshot of populated HUD for visual inspection
            if os.environ.get("CAPTURE_HUD_SCREENSHOT"):
                page.wait_for_timeout(150)
                page.screenshot(path=os.environ["CAPTURE_HUD_SCREENSHOT"])

            # 2. Unchanged telemetry & 4x CPU throttle benchmark
            cdp = ctx.new_cdp_session(page)
            cdp.send("Emulation.setCPUThrottlingRate", {"rate": 4})

            bench = page.evaluate(
                """() => {
                    var removed = 0, added = 0, svgRemoved = 0;
                    var targets = [
                        document.getElementById('ribbon'),
                        document.getElementById('cb'),
                        document.getElementById('alrBox'),
                        document.getElementById('pTiles'),
                        document.getElementById('occ'),
                        document.getElementById('scopeMeta')
                    ];
                    function tally(muts) {
                        for (var i = 0; i < muts.length; i++) {
                            removed += muts[i].removedNodes.length;
                            added += muts[i].addedNodes.length;
                            for (var j = 0; j < muts[i].removedNodes.length; j++) {
                                var rn = muts[i].removedNodes[j];
                                if (rn.nodeType === 1) {
                                    if (rn.tagName && rn.tagName.toLowerCase() === 'svg') svgRemoved++;
                                    else if (rn.querySelectorAll) svgRemoved += rn.querySelectorAll('svg.spkg').length;
                                }
                            }
                        }
                    }
                    var mo = new MutationObserver(tally);
                    for (var t = 0; t < targets.length; t++) {
                        mo.observe(targets[t], {childList: true, subtree: true});
                    }
                    var refs = {
                        row: document.querySelector('#cb .row'),
                        svg: document.querySelector('#cb svg.spkg'),
                        alrAct: document.querySelector('#alrBox .alr-act'),
                        rb: document.querySelector('#ribbon .rb-item'),
                        pstat: document.querySelector('#pTiles .pstat'),
                        occ: document.querySelector('#occ .ob')
                    };
                    window.render();  // warmup: JIT + first-render costs
                    var jsTimes = [];
                    for (var k = 0; k < 10; k++) {
                        var t0 = performance.now();
                        window.render();
                        jsTimes.push(performance.now() - t0);
                    }
                    tally(mo.takeRecords());

                    window.render();  // warmup
                    var layoutTimes = [];
                    for (var k2 = 0; k2 < 10; k2++) {
                        var t1 = performance.now();
                        window.render();
                        document.body.offsetHeight;
                        layoutTimes.push(performance.now() - t1);
                    }
                    tally(mo.takeRecords());
                    mo.disconnect();

                    var connected = {};
                    for (var rk in refs) connected[rk] = !!(refs[rk] && refs[rk].isConnected);
                    var median = function(arr){
                        var a = arr.slice().sort(function(x, y){return x - y;});
                        var m = a.length >> 1;
                        return a.length % 2 ? a[m] : (a[m - 1] + a[m]) / 2;
                    };
                    return {
                        removed: removed,
                        added: added,
                        svgRemoved: svgRemoved,
                        jsMeanMs: +median(jsTimes).toFixed(2),
                        layoutMeanMs: +median(layoutTimes).toFixed(2),
                        connected: connected
                    };
                }"""
            )
            cdp.send("Emulation.setCPUThrottlingRate", {"rate": 1})

            self.assertEqual(bench["removed"], 0)
            self.assertEqual(bench["added"], 0)
            self.assertEqual(bench["svgRemoved"], 0)
            self.assertLess(bench["jsMeanMs"], 15.0)  # hardware-adjusted: measured 10.4-11.3ms on gate host
            self.assertLess(bench["layoutMeanMs"], 25.0)  # hardware-adjusted: measured 19.0ms on shared gate host
            for k, v in bench["connected"].items():
                self.assertTrue(v, f"Expected live DOM ref '{k}' to stay connected")

            # 3. 10 ticks with changing RSSI & history points: zero SVGs destroyed/recreated
            page.evaluate(
                """() => {
                    window.__svgNodes = Array.prototype.slice.call(document.querySelectorAll('#cb svg.spkg'));
                    window.__svgMutRemoved = 0;
                    window.__svgMutAdded = 0;
                    window.__svgMo = new MutationObserver(function(muts) {
                        for (var i = 0; i < muts.length; i++) {
                            var rem = muts[i].removedNodes, add = muts[i].addedNodes;
                            for (var j = 0; j < rem.length; j++) {
                                if (rem[j].nodeType === 1 && (rem[j].tagName.toLowerCase() === 'svg' || (rem[j].querySelectorAll && rem[j].querySelectorAll('svg.spkg').length))) window.__svgMutRemoved++;
                            }
                            for (var j2 = 0; j2 < add.length; j2++) {
                                if (add[j2].nodeType === 1 && (add[j2].tagName.toLowerCase() === 'svg' || (add[j2].querySelectorAll && add[j2].querySelectorAll('svg.spkg').length))) window.__svgMutAdded++;
                            }
                        }
                    });
                    window.__svgMo.observe(document.getElementById('cb'), {childList: true, subtree: true});
                    window.__initPts = window.__svgNodes[0].querySelector('path').getAttribute('d');
                }"""
            )
            for tick in range(1, 11):
                pl = _make_payload(tick)
                page.evaluate(
                    """(data) => {
                        window.M = data.M;
                        window.HISTS = data.HISTS;
                        window.lastMsg = Date.now();
                        window.render();
                    }""",
                    pl,
                )
            svg_check = page.evaluate(
                """() => {
                    var recs = window.__svgMo.takeRecords();
                    window.__svgMo.disconnect();
                    var cur = Array.prototype.slice.call(document.querySelectorAll('#cb svg.spkg'));
                    var allSame = cur.length === window.__svgNodes.length;
                    for (var i = 0; i < cur.length && allSame; i++) {
                        if (cur[i] !== window.__svgNodes[i] || !cur[i].isConnected) allSame = false;
                    }
                    var newPts = cur[0].querySelector('path').getAttribute('d');
                    return {
                        allSame: allSame,
                        svgRemoved: window.__svgMutRemoved,
                        svgAdded: window.__svgMutAdded,
                        ptsUpdated: newPts !== window.__initPts
                    };
                }"""
            )
            self.assertTrue(svg_check["allSame"])
            self.assertEqual(svg_check["svgRemoved"], 0)
            self.assertEqual(svg_check["svgAdded"], 0)
            self.assertTrue(svg_check["ptsUpdated"])

            # 4. Interactive tests: click #cb .row -> opens drawer; click ACK/DIS -> updates in place; hover #hudScopeC -> .hi persists across render()
            page.locator("#cb .row[data-k='w:aa:bb:cc:dd:ee:01']").click()
            page.wait_for_function(
                "document.getElementById('drawer').style.display === 'block'"
            )
            page.locator("#dwX").click()

            # ACK button click preserves DOM identity and updates badge
            page.evaluate(
                "window.__ackBtn = document.querySelector('#alrBox .alr-act[data-st=\"ACK\"]');"
            )
            page.locator("#alrBox .alr-act[data-st='ACK']").first.click()
            page.wait_for_function(
                "window.__ackBtn && window.__ackBtn.parentNode.className.indexOf('alr-acked') >= 0"
            )
            ack_res = page.evaluate(
                """() => {
                    var btn = window.__ackBtn;
                    var st = btn.parentNode.querySelector('.alr-state');
                    return {
                        connected: btn.isConnected,
                        stateText: st ? st.textContent : '',
                        stateVisible: st ? st.style.display !== 'none' : false
                    };
                }"""
            )
            self.assertTrue(ack_res["connected"])
            self.assertEqual(ack_res["stateText"], "ACK")
            self.assertTrue(ack_res["stateVisible"])
            self.assertTrue(any(r["state"] == "ACK" for r in ack_requests))

            # Hover #hudScopeC over first peak -> .hi toggles and persists across render()
            hover_res = page.evaluate(
                """() => {
                    if (!window.HUD_PEAKS || !window.HUD_PEAKS.length) window.hudScopeLoop();
                    var pk = window.HUD_PEAKS[0];
                    var sc = document.getElementById('hudScopeC');
                    var r = sc.getBoundingClientRect();
                    var clientX = r.left + pk.x * (r.width / 1818);
                    sc.onmousemove({clientX: clientX, clientY: r.top + 50});
                    var row = document.querySelector('#cb .row[data-k="' + pk.c.skey + '"]');
                    var hadHiBefore = row ? row.classList.contains('hi') : false;
                    window.render();
                    var stillSame = (document.querySelector('#cb .row[data-k="' + pk.c.skey + '"]') === row);
                    var hasHiAfter = row ? row.classList.contains('hi') : false;
                    sc.onmouseleave();
                    var removedOnLeave = row ? !row.classList.contains('hi') : false;
                    return {
                        hadHiBefore: hadHiBefore,
                        stillSame: stillSame,
                        hasHiAfter: hasHiAfter,
                        removedOnLeave: removedOnLeave
                    };
                }"""
            )
            self.assertTrue(hover_res["hadHiBefore"])
            self.assertTrue(hover_res["stillSame"])
            self.assertTrue(hover_res["hasHiAfter"])
            self.assertTrue(hover_res["removedOnLeave"])

            # Direct tap sc.onclick with HUD_HOVER = null opens drawer for tapped peak
            page.evaluate(
                """() => {
                    window.HUD_HOVER = null;
                    window.DRAWK = null;
                    var dw = document.getElementById('drawer');
                    if (dw) dw.style.display = 'none';
                    var pk = window.HUD_PEAKS[0];
                    var sc = document.getElementById('hudScopeC');
                    var r = sc.getBoundingClientRect();
                    var sw = sc.width || 1818, sh = sc.height || 404;
                    sc.onclick({
                        clientX: r.left + pk.x * (r.width / sw),
                        clientY: r.top + 120 * (r.height / sh)
                    });
                }"""
            )
            page.wait_for_function(
                "document.getElementById('drawer').style.display === 'block'"
            )
            tap_drawk = page.evaluate(
                "() => ({drawk: window.DRAWK, expected: window.HUD_PEAKS[0].c.skey})"
            )
            self.assertEqual(tap_drawk["drawk"], tap_drawk["expected"])
            page.locator("#dwX").click()

            # Stale HUD_HOVER from #cb, out-of-bounds ruler/divider/waterfall, and zero-dimension rects
            hit_edge_res = page.evaluate(
                """() => {
                    var pk = window.HUD_PEAKS[0];
                    var sc = document.getElementById('hudScopeC');
                    var cb = document.getElementById('cb');
                    var r = sc.getBoundingClientRect();
                    var sw = sc.width || 1818, sh = sc.height || 404;
                    var toClientX = function(cx) { return r.left + cx * (r.width / sw); };
                    var toClientY = function(cy) { return r.top + cy * (r.height / sh); };

                    var opened = [];
                    var origOpenDrawer = window.openDrawer;
                    window.openDrawer = function(skey) { opened.push(skey); };

                    try {
                        // 1. Direct tap with HUD_HOVER = null
                        window.HUD_HOVER = null;
                        sc.onclick({clientX: toClientX(pk.x), clientY: toClientY(100)});
                        var directTapOpened = opened.slice();

                        // 2. Stale HUD_HOVER set via #cb onmouseover when clicking empty space
                        opened = [];
                        var cbRow = cb.querySelector('.row[data-k]');
                        cb.onmouseover({target: cbRow});
                        var staleKey = window.HUD_HOVER;
                        var emptyX = 10;
                        for (var xCand = 10; xCand < sw - 10; xCand += 10) {
                            var far = true;
                            for (var i = 0; i < window.HUD_PEAKS.length; i++) {
                                if (Math.abs(window.HUD_PEAKS[i].x - xCand) < 30) { far = false; break; }
                            }
                            if (far) { emptyX = xCand; break; }
                        }
                        sc.onclick({clientX: toClientX(emptyX), clientY: toClientY(120)});
                        var staleEmptyClickOpened = opened.slice();

                        // 3. Moves and clicks over top ruler (my < 8), divider (my === 332), and waterfall (my = 360)
                        opened = [];
                        // First highlight a peak so we verify out-of-bounds mousemove clears HUD_HOVER and .hi
                        sc.onmousemove({clientX: toClientX(pk.x), clientY: toClientY(100)});
                        var activeBeforeRuler = window.HUD_HOVER;
                        sc.onmousemove({clientX: toClientX(pk.x), clientY: toClientY(4)});
                        var hoverOnRuler = window.HUD_HOVER;
                        var hiOnRuler = !!document.querySelector('#cb .row.hi');

                        cb.onmouseover({target: cbRow});
                        sc.onclick({clientX: toClientX(pk.x), clientY: toClientY(4)});
                        sc.onclick({clientX: toClientX(pk.x), clientY: toClientY(332)});
                        sc.onclick({clientX: toClientX(pk.x), clientY: toClientY(360)});
                        var outOfBoundsClicksOpened = opened.slice();

                        sc.onmousemove({clientX: toClientX(pk.x), clientY: toClientY(100)});
                        sc.onmousemove({clientX: toClientX(pk.x), clientY: toClientY(360)});
                        var hoverOnWaterfall = window.HUD_HOVER;
                        var hiOnWaterfall = !!document.querySelector('#cb .row.hi');

                        // 4. Zero-dimension bounding rects (e.g. hidden #v-hud)
                        opened = [];
                        var origRect = sc.getBoundingClientRect;
                        var zeroCases = [
                            {left: 0, top: 0, width: 0, height: 0},
                            {left: 0, top: 0, width: 100, height: 0},
                            {left: 0, top: 0, width: 0, height: 100}
                        ];
                        var zeroHovers = [];
                        for (var zi = 0; zi < zeroCases.length; zi++) {
                            (function(zc) {
                                sc.getBoundingClientRect = function() { return zc; };
                            })(zeroCases[zi]);
                            window.HUD_HOVER = staleKey;
                            sc.onmousemove({clientX: 10, clientY: 10});
                            zeroHovers.push(window.HUD_HOVER);
                            window.HUD_HOVER = staleKey;
                            sc.onclick({clientX: 10, clientY: 10});
                        }
                        sc.getBoundingClientRect = origRect;
                        var zeroRectClicksOpened = opened.slice();

                        // Clean up hover state
                        sc.onmouseleave();
                        return {
                            expectedKey: pk.c.skey,
                            staleKey: staleKey,
                            directTapOpened: directTapOpened,
                            staleEmptyClickOpened: staleEmptyClickOpened,
                            activeBeforeRuler: activeBeforeRuler,
                            hoverOnRuler: hoverOnRuler,
                            hiOnRuler: hiOnRuler,
                            outOfBoundsClicksOpened: outOfBoundsClicksOpened,
                            hoverOnWaterfall: hoverOnWaterfall,
                            hiOnWaterfall: hiOnWaterfall,
                            zeroHovers: zeroHovers,
                            zeroRectClicksOpened: zeroRectClicksOpened
                        };
                    } finally {
                        window.openDrawer = origOpenDrawer;
                    }
                }"""
            )
            self.assertEqual(hit_edge_res["directTapOpened"], [hit_edge_res["expectedKey"]])
            self.assertIsNotNone(hit_edge_res["staleKey"])
            self.assertEqual(hit_edge_res["staleEmptyClickOpened"], [])
            self.assertEqual(hit_edge_res["activeBeforeRuler"], hit_edge_res["expectedKey"])
            self.assertIsNone(hit_edge_res["hoverOnRuler"])
            self.assertFalse(hit_edge_res["hiOnRuler"])
            self.assertEqual(hit_edge_res["outOfBoundsClicksOpened"], [])
            self.assertIsNone(hit_edge_res["hoverOnWaterfall"])
            self.assertFalse(hit_edge_res["hiOnWaterfall"])
            self.assertEqual(hit_edge_res["zeroHovers"], [None, None, None])
            self.assertEqual(hit_edge_res["zeroRectClicksOpened"], [])

            # 5. Empty <-> populated transitions for #cb and #alrBox
            empty_payload = _make_payload(0, wifi_count=0, lte_count=0, alert_count=0)
            page.evaluate(
                """(data) => {
                    window.M = data.M;
                    window.HISTS = {};
                    window.render();
                }""",
                empty_payload,
            )
            empty_state = page.evaluate(
                """() => ({
                    cbRows: document.querySelectorAll('#cb .row').length,
                    cbQuiets: document.querySelectorAll('#cb .quiet').length,
                    cbQuietVisible: document.querySelector('#cb .quiet').style.display !== 'none',
                    cbQuietText: document.querySelector('#cb .quiet').textContent,
                    alrRows: document.querySelectorAll('#alrBox .alr').length,
                    alrQuiets: document.querySelectorAll('#alrBox .quiet').length,
                    alrQuietVisible: document.querySelector('#alrBox .quiet').style.display !== 'none',
                    alrQuietText: document.querySelector('#alrBox .quiet').textContent
                })"""
            )
            self.assertEqual(empty_state["cbRows"], 0)
            self.assertEqual(empty_state["cbQuiets"], 1)
            self.assertTrue(empty_state["cbQuietVisible"])
            self.assertEqual(empty_state["cbQuietText"], "AIRSPACE QUIET")
            self.assertEqual(empty_state["alrRows"], 0)
            self.assertEqual(empty_state["alrQuiets"], 1)
            self.assertTrue(empty_state["alrQuietVisible"])
            self.assertEqual(empty_state["alrQuietText"], "NO ALERTS")

            # Re-populate and verify no duplicate .quiet nodes
            page.evaluate(
                """(data) => {
                    window.M = data.M;
                    window.HISTS = data.HISTS;
                    window.render();
                }""",
                payload0,
            )
            repop_state = page.evaluate(
                """() => ({
                    cbRows: document.querySelectorAll('#cb .row').length,
                    cbQuiets: document.querySelectorAll('#cb .quiet').length,
                    cbQuietHidden: document.querySelector('#cb .quiet').style.display === 'none',
                    alrRows: document.querySelectorAll('#alrBox .alr').length,
                    alrQuiets: document.querySelectorAll('#alrBox .quiet').length,
                    alrQuietHidden: document.querySelector('#alrBox .quiet').style.display === 'none'
                })"""
            )
            self.assertEqual(repop_state["cbRows"], 30)
            self.assertEqual(repop_state["cbQuiets"], 1)
            self.assertTrue(repop_state["cbQuietHidden"])
            self.assertEqual(repop_state["alrRows"], 39)
            self.assertEqual(repop_state["alrQuiets"], 1)
            self.assertTrue(repop_state["alrQuietHidden"])

            browser.close()

    def test_timemachine_sparklines_terminal_sample_and_field_dimming(self):
        def handle_api(route):
            route.fulfill(status=200, content_type="application/json", body="{}")

        with sync_playwright() as p:
            browser = p.chromium.launch(
                args=["--no-sandbox", "--disable-dev-shm-usage"]
            )
            ctx = browser.new_context(viewport={"width": 1920, "height": 1200})
            page = ctx.new_page()
            page.route("**/api/**", handle_api)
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

            # 1. Terminal sample inclusion for n = 42 (step = 2) and n = 60 (step = 3)
            payload = _make_payload(0, wifi_count=2, lte_count=0, alert_count=0)
            res_term = page.evaluate(
                """(data) => {
                    var nowS = Math.floor(Date.now() / 1000);
                    var skey = 'w:aa:bb:cc:dd:ee:01';
                    function makePts(n, bodyV, lastV) {
                        var out = [];
                        for (var i = 0; i < n; i++) {
                            out.push([nowS - (n - 1 - i) * 30, i === n - 1 ? lastV : bodyV]);
                        }
                        return out;
                    }
                    window.M = data.M;
                    window.OCC = data.OCC;
                    window.PRES = data.PRES;
                    window.WATCH = data.WATCH;
                    window.INS = data.INS;
                    window.lastMsg = Date.now();
                    window.IS_CACHED = false;

                    // n = 42: downsampled path must still anchor index 41 at x=59.0
                    window.HISTS = {};
                    window.HISTS[skey] = makePts(42, -90, -50);
                    window.HISTS_REV++;
                    window.render();
                    var path42 = document.querySelector('#cb .row[data-k="' + skey + '"] svg.spkg path');
                    var cmds42 = (path42.getAttribute('d') || '').split(' ');
                    var col42 = path42.getAttribute('stroke');

                    // n = 60: downsampled path must still anchor index 59 at x=59.0
                    window.HISTS = {};
                    window.HISTS[skey] = makePts(60, -50, -95);
                    window.HISTS_REV++;
                    window.render();
                    var path60 = document.querySelector('#cb .row[data-k="' + skey + '"] svg.spkg path');
                    var cmds60 = (path60.getAttribute('d') || '').split(' ');
                    var col60 = path60.getAttribute('stroke');

                    return {
                        last42: cmds42[cmds42.length - 1].slice(1),
                        col42: col42,
                        last60: cmds60[cmds60.length - 1].slice(1),
                        col60: col60
                    };
                }""",
                payload,
            )
            self.assertEqual(res_term["last42"], "59.0,4.6")
            self.assertEqual(res_term["col42"], "#2dccd3")
            self.assertEqual(res_term["last60"], "59.0,12.3")
            self.assertEqual(res_term["col60"], "#8b97ad")

            # 2. Time Machine replay sparkline slicing, loading fallback, flat placeholder, and tmLive() exit
            res_tm = page.evaluate(
                """() => {
                    var nowS = Math.floor(Date.now() / 1000);
                    var skey = 'w:aa:bb:cc:dd:ee:01';
                    // Live 40m HISTS: -40m..0m at -50 dBm (#2dccd3)
                    var livePts = [];
                    for (var m = 40; m >= 0; m -= 2) {
                        livePts.push([nowS - m * 60, m > 20 ? -88 : -50]);
                    }
                    // 24h TM_HISTS: -600m..-300m at -92 dBm (#8b97ad), -298m..-120m at -70 dBm (#009ca6), -118m..0m at -48 dBm (#2dccd3)
                    var tmPts = [];
                    for (var m2 = 600; m2 >= 0; m2 -= 2) {
                        var v = m2 >= 300 ? -92 : (m2 >= 120 ? -70 : -48);
                        tmPts.push([nowS - m2 * 60, v]);
                    }
                    window.HISTS = {};
                    window.HISTS[skey] = livePts;
                    window.TM_HISTS = null;
                    window.TM.on = false;
                    window.TM.t = 0;
                    window.HISTS_REV++;
                    window.render();

                    function readSpark() {
                        var row = document.querySelector('#cb .row[data-k="' + skey + '"]');
                        var line = row.querySelector('svg.spkg line');
                        var path = row.querySelector('svg.spkg path');
                        var d = path.getAttribute('d') || '';
                        var parts = d ? d.split(' ') : [];
                        return {
                            flat: line.style.display !== 'none' && path.style.display === 'none',
                            stroke: path.getAttribute('stroke'),
                            points: d,
                            lastCoord: parts.length ? parts[parts.length - 1].slice(1) : ''
                        };
                    }

                    var liveSnap = readSpark();

                    // Replay while TM_HISTS is still null (loading): falls back to HISTS sliced to TM.t (-24m -> -88 dBm)
                    window.TM.on = true;
                    window.TM.t = nowS - 24 * 60;
                    window.TM_HISTS = null;
                    window.render();
                    var fallbackSnap = readSpark();

                    // Replay while TM_HISTS is null and only 1 HISTS sample is <= TM.t (-40m): flat placeholder
                    window.TM.t = nowS - 40 * 60;
                    window.render();
                    var fallbackFlatSnap = readSpark();

                    // TM_HISTS loaded: scrub to -360m (-92 dBm -> #8b97ad)
                    window.TM_HISTS = {};
                    window.TM_HISTS[skey] = tmPts;
                    window.TM.t = nowS - 360 * 60;
                    window.render();
                    var replay6h = readSpark();

                    // Scrub to -180m (-70 dBm -> #009ca6)
                    window.TM.t = nowS - 180 * 60;
                    window.render();
                    var replay3h = readSpark();

                    // Scrub to -600m (only 1 sample <= TM.t): flat placeholder
                    window.TM.t = nowS - 600 * 60;
                    window.render();
                    var replay1ptFlat = readSpark();

                    // Exit replay via tmLive() (does not increment HISTS_REV): must invalidate cache & restore live sparkline
                    var revBeforeLive = window.HISTS_REV;
                    window.tmLive();
                    var revAfterLive = window.HISTS_REV;
                    var afterLive = readSpark();

                    return {
                        liveSnap: liveSnap,
                        fallbackSnap: fallbackSnap,
                        fallbackFlatSnap: fallbackFlatSnap,
                        replay6h: replay6h,
                        replay3h: replay3h,
                        replay1ptFlat: replay1ptFlat,
                        revBeforeLive: revBeforeLive,
                        revAfterLive: revAfterLive,
                        afterLive: afterLive
                    };
                }"""
            )
            self.assertFalse(res_tm["liveSnap"]["flat"])
            self.assertEqual(res_tm["liveSnap"]["stroke"], "#2dccd3")
            self.assertFalse(res_tm["fallbackSnap"]["flat"])
            self.assertEqual(res_tm["fallbackSnap"]["stroke"], "#8b97ad")
            self.assertTrue(res_tm["fallbackFlatSnap"]["flat"])
            self.assertFalse(res_tm["replay6h"]["flat"])
            self.assertEqual(res_tm["replay6h"]["stroke"], "#8b97ad")
            self.assertTrue(res_tm["replay6h"]["lastCoord"].startswith("59.0,"))
            self.assertFalse(res_tm["replay3h"]["flat"])
            self.assertEqual(res_tm["replay3h"]["stroke"], "#009ca6")
            self.assertNotEqual(res_tm["replay3h"]["points"], res_tm["replay6h"]["points"])
            self.assertTrue(res_tm["replay1ptFlat"]["flat"])
            self.assertEqual(res_tm["revBeforeLive"], res_tm["revAfterLive"])
            self.assertFalse(res_tm["afterLive"]["flat"])
            self.assertEqual(res_tm["afterLive"]["stroke"], "#2dccd3")
            self.assertEqual(res_tm["afterLive"]["points"], res_tm["liveSnap"]["points"])

            # 3. Spectrum Field future-region dimming in fieldLoop
            res_field = page.evaluate(
                """() => {
                    var nowS = Math.floor(Date.now() / 1000);
                    window.VIEW = 'field';
                    window.F = {
                        t0: nowS - 1440 * 60,
                        t1: nowS,
                        mins: 1440,
                        keys: [{k: 'w:aa:bb:cc:dd:ee:01', kind: 'wifi', mhz: 2437, label: 'AP1', row: 'S'.repeat(1440)}],
                        evts: [],
                        watch: []
                    };
                    var c = document.getElementById('field');
                    window.FW = 800;
                    window.FH = 400;
                    c.width = 800;
                    c.height = 400;
                    window.buildField();
                    var origRaf = window.requestAnimationFrame;
                    window.requestAnimationFrame = function() { return 0; };

                    var ctx = c.getContext('2d');
                    var rects = [];
                    var origFillRect = ctx.fillRect;
                    ctx.fillRect = function(x, y, w, h) {
                        rects.push({fillStyle: this.fillStyle, x: x, y: y, w: w, h: h});
                        return origFillRect.call(this, x, y, w, h);
                    };

                    // Replay at -12H (midpoint of canvas): dim must cover 0..ty-2 (future above cursor)
                    window.TM.on = true;
                    window.TM.t = nowS - 720 * 60;
                    rects = [];
                    window.fieldLoop();
                    var midTy = window.fY(Math.max(0, Math.min(window.F.mins, window.F.mins - (window.F.t1 - window.TM.t) / 60)));
                    var midRects = rects.slice();

                    // Replay near NOW where 0 <= ty < 2: dim height must clamp to 0 (non-negative)
                    window.TM.t = nowS - 60;
                    rects = [];
                    window.fieldLoop();
                    var nearNowTy = window.fY(Math.max(0, Math.min(window.F.mins, window.F.mins - (window.F.t1 - window.TM.t) / 60)));
                    var nearNowRects = rects.slice();

                    // Live mode: no dim rect drawn
                    window.TM.on = false;
                    rects = [];
                    window.fieldLoop();
                    var liveRects = rects.slice();

                    ctx.fillRect = origFillRect;
                    window.requestAnimationFrame = origRaf;
                    return {
                        midTy: midTy,
                        midRects: midRects,
                        nearNowTy: nearNowTy,
                        nearNowRects: nearNowRects,
                        liveRects: liveRects
                    };
                }"""
            )
            dim_mid = [r for r in res_field["midRects"] if "0.72" in r["fillStyle"]]
            cursor_mid = [r for r in res_field["midRects"] if "0.9" in r["fillStyle"]]
            self.assertEqual(len(dim_mid), 1)
            self.assertEqual(len(cursor_mid), 1)
            self.assertEqual(dim_mid[0]["x"], 0)
            self.assertEqual(dim_mid[0]["y"], 0)
            self.assertEqual(dim_mid[0]["w"], 800)
            self.assertAlmostEqual(dim_mid[0]["h"], res_field["midTy"] - 2, places=3)
            self.assertAlmostEqual(cursor_mid[0]["y"], res_field["midTy"], places=3)

            dim_near = [r for r in res_field["nearNowRects"] if "0.72" in r["fillStyle"]]
            self.assertEqual(len(dim_near), 1)
            self.assertLess(res_field["nearNowTy"], 2.0)
            self.assertEqual(dim_near[0]["y"], 0)
            self.assertEqual(dim_near[0]["h"], 0)

            dim_live = [r for r in res_field["liveRects"] if "0.72" in r["fillStyle"]]
            self.assertEqual(len(dim_live), 0)

            browser.close()

    def test_sparkline_rssi_guards_and_memoization(self):
        def handle_api(route):
            route.fulfill(status=200, content_type="application/json", body="{}")

        with sync_playwright() as p:
            browser = p.chromium.launch(
                args=["--no-sandbox", "--disable-dev-shm-usage"]
            )
            ctx = browser.new_context(viewport={"width": 1920, "height": 1200})
            page = ctx.new_page()
            page.route("**/api/**", handle_api)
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

            payload = _make_payload(0, wifi_count=2, lte_count=0, alert_count=0)
            res = page.evaluate(
                """(data) => {
                    var nowS = Math.floor(Date.now() / 1000);
                    var skey = 'w:aa:bb:cc:dd:ee:01';
                    window.M = data.M;
                    window.OCC = data.OCC;
                    window.PRES = data.PRES;
                    window.WATCH = data.WATCH;
                    window.INS = data.INS;
                    window.lastMsg = Date.now();
                    window.IS_CACHED = false;
                    window.TM.on = false;
                    window.TM.t = 0;
                    window.TM_HISTS = null;

                    function readSpark() {
                        var row = document.querySelector('#cb .row[data-k="' + skey + '"]');
                        var line = row.querySelector('svg.spkg line');
                        var path = row.querySelector('svg.spkg path');
                        var d = path.getAttribute('d') || '';
                        var parts = d ? d.split(' ') : [];
                        return {
                            flat: line.style.display !== 'none' && path.style.display === 'none',
                            stroke: path.getAttribute('stroke'),
                            points: d,
                            hasNaN: d.indexOf('NaN') >= 0,
                            lastCoord: parts.length ? parts[parts.length - 1].slice(1) : ''
                        };
                    }

                    // 1. All null / NaN / Infinity series -> flat baseline, no NaN or false peak
                    window.HISTS = {};
                    window.HISTS[skey] = [
                        [nowS - 300, null],
                        [nowS - 240, NaN],
                        [nowS - 180, Infinity],
                        [nowS - 120, -Infinity],
                        [nowS - 60, null]
                    ];
                    window.HISTS_REV++;
                    window.render();
                    var allInvalidSnap = readSpark();

                    // 2. Single valid sample mixed with null / NaN -> still flat baseline
                    window.HISTS = {};
                    window.HISTS[skey] = [
                        [nowS - 240, null],
                        [nowS - 180, -72],
                        [nowS - 120, NaN],
                        [nowS - 60, undefined]
                    ];
                    window.HISTS_REV++;
                    window.render();
                    var oneValidSnap = readSpark();

                    // 3. Mixed valid + null + trailing NaN -> filters invalid, no NaN, no false cyan peak (#2dccd3)
                    var mixedPts = [
                        [nowS - 300, -92],
                        [nowS - 240, null],
                        [nowS - 180, -88],
                        [nowS - 120, -90],
                        [nowS - 60, NaN]
                    ];
                    window.HISTS = {};
                    window.HISTS[skey] = mixedPts;
                    window.HISTS_REV++;
                    window.render();
                    var mixedSnap = readSpark();

                    // Verify memoization hits on repeated render() when trailing sample is NaN
                    var elem0Reads = 0;
                    var firstEntry = mixedPts[0];
                    Object.defineProperty(mixedPts, 0, {
                        configurable: true,
                        enumerable: true,
                        get: function() { elem0Reads++; return firstEntry; }
                    });
                    window.render();
                    window.render();
                    var nanMemoReads = elem0Reads;

                    // 4. Trailing null must not coerce to 0 (y=2.0, #2dccd3)
                    window.HISTS = {};
                    window.HISTS[skey] = [
                        [nowS - 180, -92],
                        [nowS - 120, -91],
                        [nowS - 60, null]
                    ];
                    window.HISTS_REV++;
                    window.render();
                    var trailingNullSnap = readSpark();

                    // 5. Dense series with 42 valid samples + interleaved null/NaN (m=42, step=2, (m-1)%step !== 0)
                    var densePts = [];
                    for (var i = 0; i < 42; i++) {
                        densePts.push([nowS - (50 - i) * 30, i === 41 ? -50 : -92]);
                        if (i === 10) densePts.push([nowS - (50 - i) * 30 + 5, null]);
                        if (i === 25) densePts.push([nowS - (50 - i) * 30 + 5, NaN]);
                    }
                    densePts.push([nowS, null]);
                    window.HISTS = {};
                    window.HISTS[skey] = densePts;
                    window.HISTS_REV++;
                    window.render();
                    var denseFilteredSnap = readSpark();

                    // 6. Transition from valid polyline back to all-null/NaN -> flat baseline restored
                    window.HISTS = {};
                    window.HISTS[skey] = [
                        [nowS - 120, null],
                        [nowS - 60, NaN]
                    ];
                    window.HISTS_REV++;
                    window.render();
                    var backToFlatSnap = readSpark();

                    // 7. Time Machine replay slice containing null/NaN -> filters safely and falls back to flat if < 2 valid
                    window.TM_HISTS = {};
                    window.TM_HISTS[skey] = [
                        [nowS - 360 * 60, -90],
                        [nowS - 350 * 60, null],
                        [nowS - 340 * 60, NaN],
                        [nowS - 180 * 60, -70],
                        [nowS - 170 * 60, null]
                    ];
                    window.TM.on = true;
                    window.TM.t = nowS - 340 * 60;
                    window.render();
                    var tmOneValidFlat = readSpark();

                    window.TM.t = nowS - 170 * 60;
                    window.render();
                    var tmTwoValid = readSpark();

                    window.tmLive();

                    return {
                        allInvalidSnap: allInvalidSnap,
                        oneValidSnap: oneValidSnap,
                        mixedSnap: mixedSnap,
                        nanMemoReads: nanMemoReads,
                        trailingNullSnap: trailingNullSnap,
                        denseFilteredSnap: denseFilteredSnap,
                        backToFlatSnap: backToFlatSnap,
                        tmOneValidFlat: tmOneValidFlat,
                        tmTwoValid: tmTwoValid
                    };
                }""",
                payload,
            )

            self.assertTrue(res["allInvalidSnap"]["flat"])
            self.assertFalse(res["allInvalidSnap"]["hasNaN"])
            self.assertTrue(res["oneValidSnap"]["flat"])
            self.assertFalse(res["oneValidSnap"]["hasNaN"])

            self.assertFalse(res["mixedSnap"]["flat"])
            self.assertFalse(res["mixedSnap"]["hasNaN"])
            self.assertEqual(res["mixedSnap"]["stroke"], "#8b97ad")
            self.assertEqual(res["mixedSnap"]["lastCoord"], "59.0,11.4")
            self.assertEqual(res["nanMemoReads"], 0)

            self.assertFalse(res["trailingNullSnap"]["flat"])
            self.assertFalse(res["trailingNullSnap"]["hasNaN"])
            self.assertEqual(res["trailingNullSnap"]["stroke"], "#8b97ad")
            self.assertNotEqual(res["trailingNullSnap"]["lastCoord"], "59.0,2.0")

            self.assertFalse(res["denseFilteredSnap"]["flat"])
            self.assertFalse(res["denseFilteredSnap"]["hasNaN"])
            self.assertEqual(res["denseFilteredSnap"]["lastCoord"], "59.0,4.6")
            self.assertEqual(res["denseFilteredSnap"]["stroke"], "#2dccd3")

            self.assertTrue(res["backToFlatSnap"]["flat"])

            self.assertTrue(res["tmOneValidFlat"]["flat"])
            self.assertFalse(res["tmTwoValid"]["flat"])
            self.assertFalse(res["tmTwoValid"]["hasNaN"])
            self.assertEqual(res["tmTwoValid"]["stroke"], "#009ca6")

            browser.close()

    def test_sparkline_time_projection_gaps_isolated_ticks_and_spikes(self):
        def handle_api(route):
            route.fulfill(status=200, content_type="application/json", body="{}")

        with sync_playwright() as p:
            browser = p.chromium.launch(
                args=["--no-sandbox", "--disable-dev-shm-usage"]
            )
            ctx = browser.new_context(viewport={"width": 1920, "height": 1200})
            page = ctx.new_page()
            page.route("**/api/**", handle_api)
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

            payload = _make_payload(0, wifi_count=2, lte_count=0, alert_count=0)
            res = page.evaluate(
                """(data) => {
                    var nowS = Math.floor(Date.now() / 1000);
                    var skey = 'w:aa:bb:cc:dd:ee:01';
                    window.M = data.M;
                    window.OCC = data.OCC;
                    window.PRES = data.PRES;
                    window.WATCH = data.WATCH;
                    window.INS = data.INS;
                    window.lastMsg = Date.now();
                    window.IS_CACHED = false;
                    window.TM.on = false;
                    window.TM.t = 0;
                    window.TM_HISTS = null;

                    function parseSpark() {
                        var row = document.querySelector('#cb .row[data-k="' + skey + '"]');
                        var svg = row.querySelector('svg.spkg');
                        var line = svg.querySelector('line');
                        var path = svg.querySelector('path');
                        var poly = svg.querySelector('polyline');
                        var d = path ? (path.getAttribute('d') || '') : '';
                        var tokens = d ? d.split(' ') : [];
                        var subpaths = [];
                        var cur = null;
                        for (var i = 0; i < tokens.length; i++) {
                            var tk = tokens[i];
                            var cmd = tk.charAt(0);
                            var xy = tk.slice(1).split(',');
                            var pt = {cmd: cmd, x: parseFloat(xy[0]), y: parseFloat(xy[1])};
                            if (cmd === 'M') {
                                cur = [pt];
                                subpaths.push(cur);
                            } else if (cur) {
                                cur.push(pt);
                            }
                        }
                        return {
                            hasPoly: !!poly,
                            childCount: svg.childNodes.length,
                            flat: line.style.display !== 'none' && path.style.display === 'none',
                            stroke: path ? path.getAttribute('stroke') : null,
                            d: d,
                            hasNaN: d.indexOf('NaN') >= 0,
                            subpaths: subpaths
                        };
                    }

                    // 1. Two-burst series separated by a 20-hour outage
                    var t0 = nowS - 72240;
                    var twoBurst = [
                        [t0, -88], [t0 + 60, -86], [t0 + 120, -84], [t0 + 180, -85], [t0 + 240, -87],
                        [nowS - 240, -56], [nowS - 180, -54], [nowS - 120, -52], [nowS - 60, -51], [nowS, -50]
                    ];
                    window.HISTS = {};
                    window.HISTS[skey] = twoBurst;
                    window.HISTS_REV++;
                    window.render();
                    var burstSnap = parseSpark();

                    // Zero SVG DOM attribute mutations on unchanged frame
                    var svgEl = document.querySelector('#cb .row[data-k="' + skey + '"] svg.spkg');
                    var attrMuts = 0;
                    var mo = new MutationObserver(function(muts) { attrMuts += muts.length; });
                    mo.observe(svgEl, {attributes: true, childList: true, subtree: true});
                    window.render();
                    window.render();
                    attrMuts += mo.takeRecords().length;
                    mo.disconnect();

                    // 2. 60-sample series with a single -40 dBm spike at index 31
                    var spikePts = [];
                    for (var si = 0; si < 60; si++) {
                        spikePts.push([nowS - (59 - si) * 30, si === 31 ? -40 : -90]);
                    }
                    window.HISTS = {};
                    window.HISTS[skey] = spikePts;
                    window.HISTS_REV++;
                    window.render();
                    var spikeSnap = parseSpark();

                    // 3. Isolated single-sample detections before and after multi-hour outages
                    var isoPts = [
                        [nowS - 43200, -82],
                        [nowS - 21600, -70], [nowS - 21540, -68], [nowS - 21480, -66],
                        [nowS, -52]
                    ];
                    window.HISTS = {};
                    window.HISTS[skey] = isoPts;
                    window.HISTS_REV++;
                    window.render();
                    var isoSnap = parseSpark();

                    // 4. Non-finite timestamps filtered safely; equal timestamps (tMax <= tMin) fall back to flat
                    window.HISTS = {};
                    window.HISTS[skey] = [
                        [null, -50],
                        [NaN, -50],
                        [Infinity, -50],
                        [nowS - 120, -88],
                        [nowS - 60, -86],
                        [-Infinity, -40]
                    ];
                    window.HISTS_REV++;
                    window.render();
                    var badTsFilteredSnap = parseSpark();

                    window.HISTS = {};
                    window.HISTS[skey] = [
                        [nowS, -70],
                        [nowS, -50],
                        [nowS, -80]
                    ];
                    window.HISTS_REV++;
                    window.render();
                    var zeroSpanSnap = parseSpark();

                    // 5. Time Machine replay across 20h outage in TM_HISTS
                    window.TM_HISTS = {};
                    window.TM_HISTS[skey] = twoBurst;
                    window.TM.on = true;
                    window.TM.t = t0 + 240;
                    window.render();
                    var tmFirstBurstSnap = parseSpark();

                    window.TM.t = nowS;
                    window.render();
                    var tmBothBurstsSnap = parseSpark();
                    window.tmLive();

                    return {
                        burstSnap: burstSnap,
                        attrMuts: attrMuts,
                        spikeSnap: spikeSnap,
                        isoSnap: isoSnap,
                        badTsFilteredSnap: badTsFilteredSnap,
                        zeroSpanSnap: zeroSpanSnap,
                        tmFirstBurstSnap: tmFirstBurstSnap,
                        tmBothBurstsSnap: tmBothBurstsSnap
                    };
                }""",
                payload,
            )

            # 1. Two-burst 20-hour outage assertions
            burst = res["burstSnap"]
            self.assertFalse(burst["hasPoly"])
            self.assertEqual(burst["childCount"], 2)
            self.assertFalse(burst["flat"])
            self.assertFalse(burst["hasNaN"])
            self.assertEqual(burst["stroke"], "#2dccd3")
            self.assertEqual(len(burst["subpaths"]), 2)
            sp0, sp1 = burst["subpaths"][0], burst["subpaths"][1]
            self.assertAlmostEqual(sp0[0]["x"], 1.0, places=1)
            self.assertLess(sp0[-1]["x"], 3.0)
            self.assertGreater(sp1[0]["x"], 57.0)
            self.assertAlmostEqual(sp1[-1]["x"], 59.0, places=1)
            self.assertEqual(res["attrMuts"], 0)

            # 2. 60-sample series with -40 dBm spike at index 31
            spike = res["spikeSnap"]
            self.assertFalse(spike["flat"])
            self.assertFalse(spike["hasNaN"])
            self.assertEqual(len(spike["subpaths"]), 1)
            ys = [pt["y"] for pt in spike["subpaths"][0]]
            self.assertAlmostEqual(min(ys), 2.9, places=1)
            self.assertAlmostEqual(spike["subpaths"][0][0]["x"], 1.0, places=1)
            self.assertAlmostEqual(spike["subpaths"][0][-1]["x"], 59.0, places=1)
            self.assertAlmostEqual(spike["subpaths"][0][-1]["y"], 11.4, places=1)

            # 3. Isolated single-sample ticks before/after outages
            iso = res["isoSnap"]
            self.assertFalse(iso["flat"])
            self.assertFalse(iso["hasNaN"])
            self.assertEqual(len(iso["subpaths"]), 3)
            # First isolated tick at x=1.0 -> 1px horizontal tick [1.0, 2.0]
            self.assertEqual(len(iso["subpaths"][0]), 2)
            self.assertAlmostEqual(iso["subpaths"][0][0]["x"], 1.0, places=1)
            self.assertAlmostEqual(iso["subpaths"][0][1]["x"], 2.0, places=1)
            self.assertAlmostEqual(iso["subpaths"][0][0]["y"], iso["subpaths"][0][1]["y"], places=1)
            # Last isolated tick at x=59.0 -> 1px horizontal tick [58.0, 59.0]
            self.assertEqual(len(iso["subpaths"][2]), 2)
            self.assertAlmostEqual(iso["subpaths"][2][0]["x"], 58.0, places=1)
            self.assertAlmostEqual(iso["subpaths"][2][1]["x"], 59.0, places=1)
            self.assertAlmostEqual(iso["subpaths"][2][0]["y"], iso["subpaths"][2][1]["y"], places=1)

            # 4. Non-finite timestamps & equal timestamps (tMax <= tMin)
            bad_ts = res["badTsFilteredSnap"]
            self.assertFalse(bad_ts["flat"])
            self.assertFalse(bad_ts["hasNaN"])
            self.assertEqual(bad_ts["stroke"], "#8b97ad")
            self.assertEqual(len(bad_ts["subpaths"]), 1)
            self.assertAlmostEqual(bad_ts["subpaths"][0][0]["x"], 1.0, places=1)
            self.assertAlmostEqual(bad_ts["subpaths"][0][-1]["x"], 59.0, places=1)

            self.assertTrue(res["zeroSpanSnap"]["flat"])

            # 5. Time Machine replay across outage
            tm1 = res["tmFirstBurstSnap"]
            self.assertFalse(tm1["flat"])
            self.assertEqual(len(tm1["subpaths"]), 1)
            self.assertAlmostEqual(tm1["subpaths"][0][0]["x"], 1.0, places=1)
            self.assertAlmostEqual(tm1["subpaths"][0][-1]["x"], 59.0, places=1)
            self.assertEqual(tm1["stroke"], "#8b97ad")

            tm2 = res["tmBothBurstsSnap"]
            self.assertFalse(tm2["flat"])
            self.assertEqual(len(tm2["subpaths"]), 2)
            self.assertEqual(tm2["stroke"], "#2dccd3")

            browser.close()


if __name__ == "__main__":
    unittest.main()
