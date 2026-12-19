import functools
import json
import os
import re
import threading
import time
import unittest
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")


class _QuietStaticHandler(SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass


def _build_telemetry_payload(now_s, rssi_shift=0, diag_bytes=51200):
    wifi = []
    freqs = [
        (2412, 1),
        (2437, 6),
        (2462, 11),
        (5180, 36),
        (5220, 44),
        (5745, 149),
        (5785, 157),
        (5825, 165),
        (2417, 2),
        (2442, 7),
    ]
    for idx, (mhz, ch) in enumerate(freqs):
        wifi.append(
            {
                "bssid": f"aa:bb:cc:dd:ee:{idx:02x}",
                "ssid": f"GHOST_AP_{idx}" if idx != 3 else "<hidden>",
                "mhz": mhz,
                "chan": ch,
                "rssi": -48 - idx * 4 + rssi_shift,
                "first": now_s - 3600 - idx * 60,
                "last": now_s - idx * 3,
            }
        )
    alerts = [
        {
            "ts": "2026-12-18T12:00:00Z",
            "rule": "NEW_BSSID",
            "sev": "MED",
            "data": "aa:bb:cc:dd:ee:00",
        },
        {
            "ts": "2026-12-18T12:01:00Z",
            "rule": "WATCHLIST_SEEN",
            "sev": "HIGH",
            "data": "aa:bb:cc:dd:ee:01",
        },
        {
            "ts": "2026-12-18T12:02:00Z",
            "rule": "NEW_CELL",
            "sev": "LOW",
            "data": "PCI 142",
        },
    ]
    return {
        "state": {
            "ts": "2026-12-18T12:05:00Z",
            "lte": "DIAG_LIVE_VIA_USB",
            "wifi": "LIVE",
            "ble": "STANDBY",
            "gnss": "STANDBY",
            "rtl_sdr": "STANDBY",
            "lte_diag_bytes": diag_bytes,
            "wifi_networks": len(wifi),
            "lte_cells": [
                {
                    "pci": 142,
                    "earfcn": 1950,
                    "rsrp": -76 + rssi_shift,
                    "t": now_s - 5,
                    "src": "diag",
                },
                {
                    "pci": 288,
                    "earfcn": 2110,
                    "rsrp": -84 + rssi_shift,
                    "t": now_s - 8,
                    "src": "diag",
                },
            ],
        },
        "watchdog": {"alerts": alerts},
        "wifi": wifi,
        "ring": [{"name": "r0.bin"}],
        "phy": {"last_rssi": -68 + rssi_shift},
        "ha_ts": now_s - 10,
        "cells_n": 2,
        "gnss_n": 0,
    }


def _build_hists(now_s, rssi_shift=0):
    hists = {}
    for idx in range(10):
        k = f"w:aa:bb:cc:dd:ee:{idx:02x}"
        base = -52 - idx * 3 + rssi_shift
        hists[k] = [
            [now_s - 600, base - 4],
            [now_s - 300, base - 1],
            [now_s - 120, base + 2],
            [now_s - 10, base],
        ]
    hists["c:142"] = [
        [now_s - 600, -80 + rssi_shift],
        [now_s - 300, -78 + rssi_shift],
        [now_s - 10, -76 + rssi_shift],
    ]
    return hists


class TestHudTerrainAndDomReconcile(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        handler = functools.partial(_QuietStaticHandler, directory=DECK_DIR)
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def test_static_bounds_and_es5_compliance(self):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            src = fh.read()

        self.assertIn("HUD_SLICES=8", src)
        self.assertIn("for(var _hr=0;_hr<HUD_SLICES;_hr++)", src)
        self.assertIn("while(HUD_R.length>HUD_SLICES)HUD_R.pop()", src)
        self.assertIn("HIST_SLICES=8", src)
        self.assertIn("for(var hi=0;hi<HIST_SLICES;hi++)", src)
        self.assertIn("while(HIST_R.length>HIST_SLICES)HIST_R.pop()", src)
        self.assertNotIn("for(var _hr=0;_hr<12;_hr++)", src)
        self.assertNotIn("for(var hi=0;hi<16;hi++)", src)

        # Ensure reconciler helpers are strict ES5 (no let/const/=>/backticks/Map/Set)
        start = src.index('var _HUD_SVG_NS="http://www.w3.org/2000/svg";')
        end = src.index("function render(){")
        reconciler_block = src[start:end]
        for forbidden in (
            r"\blet\s+",
            r"\bconst\s+",
            r"=>",
            r"`",
            r"\bnew\s+Map\b",
            r"\bnew\s+Set\b",
        ):
            self.assertIsNone(
                re.search(forbidden, reconciler_block),
                f"Found non-ES5 pattern {forbidden} in reconciler block",
            )

    def test_playwright_terrain_waterfall_font_dom_reconcile_and_parity(self):
        from playwright.sync_api import sync_playwright

        now_s = int(time.time())
        payload = _build_telemetry_payload(now_s, rssi_shift=0, diag_bytes=51200)
        hists = _build_hists(now_s, rssi_shift=0)
        acks_store = {}
        wifi_fail = {"fail": False}

        init_script = """
        (function() {
            window.__PERF = {
                bootFrames: [],
                hudFrames: [],
                wfScrolls: 0,
                wfBlits: 0,
                curBoot: null,
                curHud: null
            };
            var proto = CanvasRenderingContext2D.prototype;
            var origFill = proto.fill;
            var origDrawImage = proto.drawImage;
            var origClearRect = proto.clearRect;
            var origFillRect = proto.fillRect;
            var fontDesc = Object.getOwnPropertyDescriptor(proto, "font");

            function ensureBoot() {
                if (!window.__PERF.curBoot) {
                    window.__PERF.curBoot = { fills: 0, fontSets: 0 };
                }
                return window.__PERF.curBoot;
            }
            function ensureHud() {
                if (!window.__PERF.curHud) {
                    window.__PERF.curHud = { fills: 0, fontSets: 0, wfBlits: 0 };
                }
                return window.__PERF.curHud;
            }

            proto.clearRect = function(x, y, w, h) {
                if (this.canvas && this.canvas.id === "bootCanvas" && w === 1920 && h === 1200) {
                    if (window.__PERF.curBoot) window.__PERF.bootFrames.push(window.__PERF.curBoot);
                    window.__PERF.curBoot = { fills: 0, fontSets: 0 };
                }
                return origClearRect.apply(this, arguments);
            };

            proto.fillRect = function(x, y, w, h) {
                if (this.canvas && this.canvas.id === "hudScopeC" && x === 0 && y === 0 && w === 1818 && h === 332) {
                    if (window.__PERF.curHud) window.__PERF.hudFrames.push(window.__PERF.curHud);
                    window.__PERF.curHud = { fills: 0, fontSets: 0, wfBlits: 0 };
                }
                return origFillRect.apply(this, arguments);
            };

            proto.fill = function() {
                if (this.canvas && this.canvas.id === "bootCanvas") {
                    ensureBoot().fills++;
                } else if (this.canvas && this.canvas.id === "hudScopeC") {
                    if (this.fillStyle === "#000000") {
                        ensureHud().fills++;
                    }
                }
                return origFill.apply(this, arguments);
            };

            proto.drawImage = function(img) {
                if (this.canvas && this.canvas.id === "hudScopeC" && img === window.HUD_WF) {
                    window.__PERF.wfBlits++;
                    ensureHud().wfBlits++;
                } else if (this.canvas && this.canvas === window.HUD_WF && img === window.HUD_WF) {
                    window.__PERF.wfScrolls++;
                }
                return origDrawImage.apply(this, arguments);
            };

            if (fontDesc && fontDesc.set && fontDesc.get) {
                Object.defineProperty(proto, "font", {
                    configurable: true,
                    enumerable: fontDesc.enumerable,
                    get: function() { return fontDesc.get.call(this); },
                    set: function(v) {
                        if (this.canvas && this.canvas.id === "bootCanvas") {
                            ensureBoot().fontSets++;
                        } else if (this.canvas && this.canvas.id === "hudScopeC") {
                            ensureHud().fontSets++;
                        }
                        return fontDesc.set.call(this, v);
                    }
                });
            }
        })();
        """

        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=["--no-sandbox", "--disable-dev-shm-usage"],
            )
            context = browser.new_context(viewport={"width": 1920, "height": 1200})
            page = context.new_page()
            page.add_init_script(init_script)

            def handle_route(route):
                url = route.request.url
                if "/api/stage2" in url:
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps(payload),
                    )
                elif "/api/wifi" in url:
                    if wifi_fail["fail"]:
                        route.fulfill(status=500, content_type="text/plain", body="err")
                    else:
                        route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps(payload["wifi"]),
                        )
                elif "/api/hists" in url:
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps(hists),
                    )
                elif "/api/meta" in url:
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps(
                            {
                                "watch": ["w:aa:bb:cc:dd:ee:01"],
                                "occ": {"2.4G": 5, "SUB5": 2, "5G": 5},
                                "presence_1h": 12,
                            }
                        ),
                    )
                elif "/api/acks" in url:
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps(acks_store),
                    )
                elif "/api/ack" in url:
                    body = json.loads(route.request.post_data or "{}")
                    if body.get("id"):
                        acks_store[body["id"]] = body.get("state", "ACK")
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps({"ok": True, "acks": acks_store}),
                    )
                elif "/api/insight" in url:
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps(
                            {
                                "contacts": {
                                    "w:aa:bb:cc:dd:ee:00": {
                                        "slope": 1.2,
                                        "label": "GHOST_AP_0",
                                        "last_ago": 5,
                                    }
                                },
                                "arrivals": [],
                                "approaching": [],
                                "receding": [],
                            }
                        ),
                    )
                elif "/api/estate" in url:
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps({"battery_pct": 85, "usb_online": "1"}),
                    )
                elif "/api/hist" in url:
                    route.fulfill(
                        status=200, content_type="application/json", body="[]"
                    )
                elif (
                    "/api/drawer" in url or "/api/contact" in url or "/api/note" in url
                ):
                    route.fulfill(
                        status=200, content_type="application/json", body="{}"
                    )
                else:
                    route.continue_()

            page.route("**/api/**", handle_route)
            page.goto(
                f"http://127.0.0.1:{self.port}/index.html",
                wait_until="domcontentloaded",
            )

            # Feed boot data and wait ~1.2s so #bootCanvas terrain (t >= 0.36) and sweep (t >= 0.42) are active
            page.evaluate(
                "(d) => { if (window.bootFeed) window.bootFeed(d); }",
                payload,
            )
            page.wait_for_timeout(1200)
            if os.environ.get("HUD_SCREENSHOTS") == "1":
                page.screenshot(path="/tmp/boot_canvas_1920x1200.png")

            boot_metrics = page.evaluate(
                """() => {
                    var frames = window.__PERF.bootFrames.filter(function(f) { return f.fills > 0; });
                    var maxFills = 0, minFills = 999, maxFonts = 0;
                    for (var i = 0; i < frames.length; i++) {
                        if (frames[i].fills > maxFills) maxFills = frames[i].fills;
                        if (frames[i].fills < minFills) minFills = frames[i].fills;
                        if (frames[i].fontSets > maxFonts) maxFonts = frames[i].fontSets;
                    }
                    return { count: frames.length, minFills: minFills, maxFills: maxFills, maxFonts: maxFonts };
                }"""
            )
            self.assertGreater(
                boot_metrics["count"], 5, "Expected active #bootCanvas terrain frames"
            )
            self.assertEqual(
                boot_metrics["maxFills"],
                8,
                f"Expected 8 boot terrain fills/frame, got {boot_metrics}",
            )
            self.assertEqual(
                boot_metrics["minFills"],
                8,
                f"Expected 8 boot terrain fills/frame, got {boot_metrics}",
            )
            self.assertLessEqual(
                boot_metrics["maxFonts"],
                3,
                f"Expected <= 3 boot ctx.font sets/frame, got {boot_metrics}",
            )

            # Dismiss boot overlay via ENTER DECK and verify HUD
            page.locator("#enterB").click()
            page.wait_for_timeout(500)

            # Seed live telemetry and reset HUD perf counters, then sample for 2.2s
            page.evaluate(
                """(args) => {
                    window.M = args.payload;
                    window.HISTS = args.hists;
                    window.OCC = {"2.4G": 5, "SUB5": 2, "5G": 5};
                    window.PRES = 12;
                    window.WATCH = {"w:aa:bb:cc:dd:ee:01": 1};
                    window.lastMsg = Date.now();
                    window.render();
                    window.__PERF.hudFrames = [];
                    window.__PERF.wfScrolls = 0;
                    window.__PERF.wfBlits = 0;
                    window.__PERF.curHud = null;
                }""",
                {"payload": payload, "hists": hists},
            )
            page.wait_for_timeout(2200)

            hud_metrics = page.evaluate(
                """() => {
                    var frames = window.__PERF.hudFrames;
                    var maxFills = 0, minFills = 999, maxFonts = 0;
                    for (var i = 0; i < frames.length; i++) {
                        if (frames[i].fills > maxFills) maxFills = frames[i].fills;
                        if (frames[i].fills < minFills) minFills = frames[i].fills;
                        if (frames[i].fontSets > maxFonts) maxFonts = frames[i].fontSets;
                    }
                    return {
                        hudRLen: window.HUD_R.length,
                        frameCount: frames.length,
                        minFills: minFills,
                        maxFills: maxFills,
                        maxFonts: maxFonts,
                        wfScrolls: window.__PERF.wfScrolls,
                        wfBlits: window.__PERF.wfBlits
                    };
                }"""
            )
            self.assertEqual(
                hud_metrics["hudRLen"], 8, f"HUD_R.length must be 8: {hud_metrics}"
            )
            self.assertGreater(
                hud_metrics["frameCount"],
                20,
                f"Expected >20 HUD frames in 2.2s: {hud_metrics}",
            )
            self.assertEqual(
                hud_metrics["maxFills"],
                8,
                f"Expected 8 HUD terrain fills/frame: {hud_metrics}",
            )
            self.assertEqual(
                hud_metrics["minFills"],
                8,
                f"Expected 8 HUD terrain fills/frame: {hud_metrics}",
            )
            self.assertLessEqual(
                hud_metrics["maxFonts"],
                2,
                f"Expected <= 2 HUD ctx.font sets/frame: {hud_metrics}",
            )
            self.assertGreaterEqual(
                hud_metrics["wfScrolls"],
                5,
                f"Expected 7Hz waterfall scrolls: {hud_metrics}",
            )
            self.assertLessEqual(
                hud_metrics["wfBlits"],
                hud_metrics["wfScrolls"] + 1,
                f"HUD_WF blits must not exceed scroll count + 1: {hud_metrics}",
            )

            # Steady-state MutationObserver check across all 6 containers
            payload2 = _build_telemetry_payload(
                now_s + 15, rssi_shift=-3, diag_bytes=65536
            )
            hists2 = _build_hists(now_s + 15, rssi_shift=-3)
            mut_result = page.evaluate(
                """(args) => {
                    var ids = ["cb", "alrBox", "pTiles", "occ", "ribbon", "fStats"];
                    var cbRowsBefore = Array.prototype.slice.call(document.querySelectorAll("#cb .row"));
                    var spkgBefore = Array.prototype.slice.call(document.querySelectorAll("#cb svg.spkg"));
                    var firstPolyBefore = spkgBefore.length ? spkgBefore[0].querySelector("polyline").getAttribute("points") : "";
                    var firstSigBefore = cbRowsBefore.length ? cbRowsBefore[0].querySelector(".sigv").textContent : "";

                    var mutations = {};
                    var observers = [];
                    for (var i = 0; i < ids.length; i++) {
                        (function(id) {
                            mutations[id] = { added: 0, removed: 0 };
                            var el = document.getElementById(id);
                            var obs = new MutationObserver(function(recs) {
                                for (var j = 0; j < recs.length; j++) {
                                    mutations[id].added += recs[j].addedNodes.length;
                                    mutations[id].removed += recs[j].removedNodes.length;
                                }
                            });
                            obs.observe(el, { childList: true, subtree: true });
                            observers.push(obs);
                        })(ids[i]);
                    }

                    // Run 3 steady-state ticks with updated RSSI, sparkline points, diag bytes, and timestamps
                    window.M = args.payload2;
                    window.HISTS = args.hists2;
                    window.OCC = {"2.4G": 6, "SUB5": 2, "5G": 4};
                    window.PRES = 13;
                    window.lastMsg = Date.now();
                    window.render();
                    window.render();
                    window.render();

                    for (var oi = 0; oi < observers.length; oi++) {
                        var pending = observers[oi].takeRecords();
                        // MutationObserver callbacks run as microtasks; flush via takeRecords
                        var id = ids[oi];
                        for (var pj = 0; pj < pending.length; pj++) {
                            mutations[id].added += pending[pj].addedNodes.length;
                            mutations[id].removed += pending[pj].removedNodes.length;
                        }
                        observers[oi].disconnect();
                    }

                    var cbRowsAfter = Array.prototype.slice.call(document.querySelectorAll("#cb .row"));
                    var spkgAfter = Array.prototype.slice.call(document.querySelectorAll("#cb svg.spkg"));
                    var sameRows = cbRowsBefore.length === cbRowsAfter.length && cbRowsBefore.length > 0;
                    for (var ri = 0; ri < cbRowsBefore.length && sameRows; ri++) {
                        if (cbRowsBefore[ri] !== cbRowsAfter[ri]) sameRows = false;
                    }
                    var sameSpkg = spkgBefore.length === spkgAfter.length && spkgBefore.length > 0;
                    for (var si = 0; si < spkgBefore.length && sameSpkg; si++) {
                        if (spkgBefore[si] !== spkgAfter[si]) sameSpkg = false;
                    }
                    var firstPolyAfter = spkgAfter.length ? spkgAfter[0].querySelector("polyline").getAttribute("points") : "";
                    var firstSigAfter = cbRowsAfter.length ? cbRowsAfter[0].querySelector(".sigv").textContent : "";

                    return {
                        mutations: mutations,
                        sameRows: sameRows,
                        sameSpkg: sameSpkg,
                        rowCount: cbRowsAfter.length,
                        spkgCount: spkgAfter.length,
                        polyChanged: firstPolyBefore !== firstPolyAfter,
                        sigChanged: firstSigBefore !== firstSigAfter
                    };
                }""",
                {"payload2": payload2, "hists2": hists2},
            )
            for cid, counts in mut_result["mutations"].items():
                self.assertEqual(
                    counts["added"],
                    0,
                    f"Unexpected childList additions in #{cid}: {counts}",
                )
                self.assertEqual(
                    counts["removed"],
                    0,
                    f"Unexpected childList removals in #{cid}: {counts}",
                )
            self.assertTrue(
                mut_result["sameRows"], f"#cb row nodes were replaced: {mut_result}"
            )
            self.assertTrue(
                mut_result["sameSpkg"],
                f"<svg class='spkg'> nodes were recreated: {mut_result}",
            )
            self.assertTrue(
                mut_result["polyChanged"],
                "Expected SVG polyline points to update in place",
            )
            self.assertTrue(
                mut_result["sigChanged"], "Expected signal text to update in place"
            )

            # Interactive parity: hover peak on #hudScopeC -> highlights matching #cb row
            hover_ok = page.evaluate(
                """() => {
                    var sc = document.getElementById("hudScopeC");
                    var r = sc.getBoundingClientRect();
                    if (!window.HUD_PEAKS || !window.HUD_PEAKS.length) return false;
                    var pk = window.HUD_PEAKS[0];
                    var cx = r.left + (pk.x / 1818) * r.width;
                    var cy = r.top + r.height * 0.5;
                    sc.dispatchEvent(new MouseEvent("mousemove", { clientX: cx, clientY: cy, bubbles: true }));
                    var hiRow = document.querySelector('#cb .row.hi[data-k="' + pk.c.skey + '"]');
                    var hasHi = !!hiRow;
                    sc.dispatchEvent(new MouseEvent("mouseleave", { bubbles: true }));
                    var cleared = !document.querySelector("#cb .row.hi");
                    return hasHi && cleared;
                }"""
            )
            self.assertTrue(
                hover_ok,
                "Hovering peak on #hudScopeC should highlight and clear matching #cb row",
            )

            # Interactive parity: click emitter row in #cb -> opens drawer
            if os.environ.get("HUD_SCREENSHOTS") == "1":
                page.screenshot(path="/tmp/hud_live_1920x1200.png")
            page.locator("#cb .row").first.click()
            page.wait_for_function(
                "document.getElementById('drawer').style.display === 'block'",
                timeout=3000,
            )
            drawer_display = page.evaluate(
                "document.getElementById('drawer').style.display"
            )
            self.assertEqual(
                drawer_display, "block", "Clicking #cb row should open #drawer"
            )
            page.evaluate("document.getElementById('drawer').style.display = 'none';")

            # Interactive parity: click ACK on an alert in #alrBox
            page.locator('#alrBox .alr-act[data-st="ACK"]').first.click()
            page.wait_for_timeout(150)
            acked_count = page.locator("#alrBox .alr.alr-acked").count()
            self.assertGreaterEqual(
                acked_count, 1, "Clicking ACK should mark alert row as alr-acked"
            )

            # Interactive parity: Time Machine slider scrub & return to LIVE
            page.evaluate(
                """() => {
                    var sl = document.getElementById("tmsl");
                    sl.value = "5";
                    sl.oninput();
                }"""
            )
            tm_label = page.locator("#tmv").text_content()
            self.assertIn("REPLAY", tm_label)
            page.locator("#tmlv").click()
            self.assertEqual(page.locator("#tmv").text_content(), "LIVE")

            # Coalesced fallback poll(): single render() per merged /api/stage2 + /api/wifi
            poll_ok = page.evaluate(
                """() => {
                    return new Promise(function(resolve) {
                        var origRender = window.render;
                        var count = 0;
                        window.render = function() {
                            count++;
                            return origRender.apply(this, arguments);
                        };
                        window.poll();
                        setTimeout(function() {
                            window.render = origRender;
                            resolve({ count: count, wifiLen: (window.M && window.M.wifi) ? window.M.wifi.length : -1 });
                        }, 350);
                    });
                }"""
            )
            self.assertEqual(
                poll_ok["count"],
                1,
                f"poll() should call render() once per cycle: {poll_ok}",
            )
            self.assertEqual(poll_ok["wifiLen"], len(payload["wifi"]))

            # Fallback poll() when /api/wifi fails -> still renders once gracefully
            wifi_fail["fail"] = True
            poll_fallback = page.evaluate(
                """() => {
                    return new Promise(function(resolve) {
                        var origRender = window.render;
                        var count = 0;
                        window.render = function() {
                            count++;
                            return origRender.apply(this, arguments);
                        };
                        window.poll();
                        setTimeout(function() {
                            window.render = origRender;
                            resolve({ count: count, wifiLen: (window.M && window.M.wifi) ? window.M.wifi.length : -1 });
                        }, 350);
                    });
                }"""
            )
            self.assertEqual(
                poll_fallback["count"],
                1,
                f"poll() should render once when /api/wifi fails: {poll_fallback}",
            )
            self.assertEqual(poll_fallback["wifiLen"], len(payload["wifi"]))

            browser.close()


if __name__ == "__main__":
    unittest.main()
