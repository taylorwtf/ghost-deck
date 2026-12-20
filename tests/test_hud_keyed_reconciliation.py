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
        modified_js = (
            main_js[start:end]
            + "\n"
            + main_js[scope_start:scope_end]
            + "\n"
            + main_js[occ_start:occ_end]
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
            self.assertIn("30 ACTIVE CARRIERS", parity["scopeMeta"])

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
                    window.__initPts = window.__svgNodes[0].querySelector('polyline').getAttribute('points');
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
                    var newPts = cur[0].querySelector('polyline').getAttribute('points');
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


if __name__ == "__main__":
    unittest.main()
