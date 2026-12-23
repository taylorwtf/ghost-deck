#!/usr/bin/env python3
"""Regression tests for HUD scope callout box recording and upgraded hit-testing."""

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


def _strip_js_strings_and_comments(src):
    out = []
    i = 0
    n = len(src)
    while i < n:
        c = src[i]
        nxt = src[i + 1] if i + 1 < n else ""
        if c == "/" and nxt == "/":
            i += 2
            while i < n and src[i] != "\n":
                i += 1
        elif c == "/" and nxt == "*":
            i += 2
            while i + 1 < n and not (src[i] == "*" and src[i + 1] == "/"):
                i += 1
            i += 2
        elif c in ("'", '"'):
            quote = c
            out.append(" ")
            i += 1
            while i < n and src[i] != quote:
                if src[i] == "\\" and i + 1 < n:
                    i += 2
                else:
                    i += 1
            i += 1
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _make_scope_payload():
    """Build deterministic Wi-Fi payload covering callout offsets, overlap, and co-channel ties."""
    now = time.time()
    wifis = [
        # Pair 1: ALPHA_NET callout extends rightward over BRAVO_NET's stem
        {
            "bssid": "aa:00:00:00:00:01",
            "ssid": "ALPHA_NET",
            "mhz": 2412,
            "chan": 1,
            "rssi": -40,
            "cipher": "WPA2",
            "first": now - 600,
            "last": now - 2,
        },
        {
            "bssid": "aa:00:00:00:00:02",
            "ssid": "BRAVO_NET",
            "mhz": 2422,
            "chan": 3,
            "rssi": -55,
            "cipher": "WPA2",
            "first": now - 600,
            "last": now - 2,
        },
        # Pair 2: Co-channel bin (2462 MHz / ch11) with stronger unwatched, weaker watched, and weakest unwatched
        {
            "bssid": "aa:00:00:00:00:03",
            "ssid": "COCHAN_STRONG",
            "mhz": 2462,
            "chan": 11,
            "rssi": -44,
            "cipher": "WPA2",
            "first": now - 600,
            "last": now - 2,
        },
        {
            "bssid": "aa:00:00:00:00:04",
            "ssid": "WATCHED_AP",
            "mhz": 2462,
            "chan": 11,
            "rssi": -66,
            "cipher": "WPA2",
            "first": now - 600,
            "last": now - 2,
        },
        {
            "bssid": "aa:00:00:00:00:05",
            "ssid": "COCHAN_WEAK",
            "mhz": 2462,
            "chan": 11,
            "rssi": -78,
            "cipher": "WPA2",
            "first": now - 600,
            "last": now - 2,
        },
        # Pair 3: 5 GHz normal callout + slightly weaker [LOCK] callout positioned to overlap it
        {
            "bssid": "aa:00:00:00:00:06",
            "ssid": "NORMAL_5G",
            "mhz": 5240,
            "chan": 48,
            "rssi": -46,
            "cipher": "WPA2",
            "first": now - 600,
            "last": now - 2,
        },
        {
            "bssid": "aa:00:00:00:00:07",
            "ssid": "LOCK_5G",
            "mhz": 5260,
            "chan": 52,
            "rssi": -58,
            "cipher": "WPA2",
            "first": now - 600,
            "last": now - 2,
        },
    ]
    hists = {}
    for w in wifis:
        hists["w:" + w["bssid"]] = [[now - 120, w["rssi"]], [now - 5, w["rssi"]]]
    return {
        "M": {
            "state": {
                "lte": "STANDBY",
                "wifi": "SCANNING",
                "ble": "STANDBY",
                "gnss": "STANDBY",
                "rtl_sdr": "STANDBY",
                "lte_diag_bytes": 0,
                "wifi_networks": len(wifis),
                "lte_cells": [],
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
            },
            "wifi": wifis,
            "watchdog": {"alerts": [], "rules_active": []},
            "phy": {"last_rssi": -60, "vals": [-60] * 10},
            "ring": [],
            "ha_ts": now - 5,
        },
        "HISTS": hists,
        "OCC": {"2.4G": 5, "SUB5": 0, "5G": 2},
        "PRES": 7,
        "WATCH": {
            "w:aa:00:00:00:00:04": 1,
            "w:aa:00:00:00:00:07": 1,
        },
        "INS": {"contacts": {}, "arrivals": [], "approaching": [], "receding": []},
    }


class TestHudScopeHitTestingStaticES5(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()
        scripts = re.findall(r"<script[^>]*>([\s\S]*?)</script>", cls.html)
        cls.main_js = "\n".join(scripts)

    def test_chrome56_strict_es5_in_hud_scope_and_hit_testing(self):
        decl_start = self.main_js.index("var HUD_CONS=")
        hit_end = self.main_js.index("function chirp(")
        region = self.main_js[decl_start:hit_end]
        self.assertIn("HUD_BOXES=[]", region)
        self.assertIn("HUD_BOXES=boxes;", region)
        self.assertIn("hudScopeHit(ev,true)", region)

        cleaned = _strip_js_strings_and_comments(region)
        forbidden = [
            (r"\blet\b", "ES6 let"),
            (r"\bconst\b", "ES6 const"),
            (r"=>", "ES6 arrow function"),
            (r"`", "ES6 template literal"),
            (r"\bclass\b", "ES6 class"),
            (r"\basync\b", "ES8 async"),
            (r"\bawait\b", "ES8 await"),
            (r"\.\.\.", "ES6 spread/rest"),
            (r"\?\?", "ES2020 nullish coalescing"),
            (r"\?\.", "ES2020 optional chaining"),
            (r"Number\.isFinite", "ES6 Number.isFinite"),
        ]
        for pat, label in forbidden:
            self.assertIsNone(
                re.search(pat, cleaned),
                f"Found forbidden {label} in HUD scope hit-testing region",
            )

        node_bin = shutil.which("node")
        if node_bin:
            proc = subprocess.run(
                [node_bin, "-e", "new Function(require('fs').readFileSync(0,'utf8'));"],
                input=region,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestHudScopeHitTestingBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = _ReusableTCPServer(("127.0.0.1", 0), _QuietHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def _open_hud_page(self, browser, payload):
        page = browser.new_page(viewport={"width": 1280, "height": 800})
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))

        def _route_api(route):
            url = route.request.url
            if "/api/all" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(payload["M"]),
                )
            elif "/api/hists" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(payload["HISTS"]),
                )
            elif "/api/occ" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(payload["OCC"]),
                )
            elif "/api/pres" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"n": payload["PRES"], "rows": []}),
                )
            elif "/api/watch" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(payload["WATCH"]),
                )
            elif "/api/insights" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(payload["INS"]),
                )
            elif "/api/contact" in url:
                m = re.search(r"key=([^&]+)", url)
                key = m.group(1).replace("%3A", ":") if m else ""
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(
                        {
                            "key": key,
                            "facts": {"ssid": key, "bssid": key, "rssi": -50},
                            "hist": [],
                            "watch": bool(payload["WATCH"].get(key)),
                            "note": "",
                            "active_days_7d": 1,
                        }
                    ),
                )
            elif "/api/auth/status" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"authenticated": True, "auth_required": False}),
                )
            else:
                route.fulfill(status=200, content_type="application/json", body="{}")

        page.route("**/api/**", _route_api)
        page.goto(f"http://127.0.0.1:{self.port}/index.html", wait_until="domcontentloaded")
        page.evaluate(
            """(p) => {
                var bz = document.getElementById('bootz');
                if (bz) { bz.style.display = 'none'; }
                var auth = document.getElementById('deckAuthOverlay');
                if (auth) { auth.style.display = 'none'; }
                window.WATCH = p.WATCH;
                window.HISTS = p.HISTS;
                window.OCC = p.OCC;
                window.PRES = p.PRES;
                window.INS = p.INS;
                window.M = p.M;
                window.setView('hud');
                window.render();
                window.hudScopeLoop();
            }""",
            payload,
        )
        return page, page_errors

    def test_callout_coverage_neighbor_isolation_lock_overlap_and_cochannel(self):
        payload = _make_scope_payload()
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page, page_errors = self._open_hud_page(browser, payload)
            try:
                res = page.evaluate(
                    """() => {
                        var sc = document.getElementById('hudScopeC');
                        var r = sc.getBoundingClientRect();
                        var sw = sc.width || 1818, sh = sc.height || 404;
                        var toX = function(mx) { return r.left + mx * (r.width / sw); };
                        var toY = function(my) { return r.top + my * (r.height / sh); };

                        var opened = [];
                        window.openDrawer = function(skey) {
                            window.DRAWK = skey;
                            opened.push(skey);
                        };
                        var clickAt = function(mx, my) {
                            opened = [];
                            sc.onclick({clientX: toX(mx), clientY: toY(my)});
                            return opened.length ? opened[0] : null;
                        };
                        var hoverAt = function(mx, my) {
                            sc.onmousemove({clientX: toX(mx), clientY: toY(my)});
                            return window.HUD_HOVER;
                        };

                        var boxes = window.HUD_BOXES.slice();
                        var byKey = {};
                        for (var i = 0; i < boxes.length; i++) {
                            byKey[boxes[i].skey] = boxes[i];
                        }

                        // 1. Full callout coverage across every rendered box (left, center, right, top/bottom, 2px pad)
                        var coverageFailures = [];
                        for (var bi = 0; bi < boxes.length; bi++) {
                            var b = boxes[bi];
                            // Skip points covered by a later overlapping box
                            var pts = [
                                [b.x - 1.5, b.y + b.h / 2],
                                [b.x + 1, b.y + 1],
                                [b.x + b.w / 2, b.y + b.h / 2],
                                [b.x + b.w - 1, b.y + b.h - 1],
                                [b.x + b.w + 1.5, b.y + b.h / 2],
                                [b.x + b.w / 2, b.y - 1.5],
                                [b.x + b.w / 2, b.y + b.h + 1.5],
                            ];
                            for (var pi = 0; pi < pts.length; pi++) {
                                var mx = pts[pi][0], my = pts[pi][1];
                                var shadowed = false;
                                for (var later = bi + 1; later < boxes.length; later++) {
                                    var lb = boxes[later];
                                    if (mx >= lb.x - 2 && mx <= lb.x + lb.w + 2 && my >= lb.y - 2 && my <= lb.y + lb.h + 2) {
                                        shadowed = true;
                                        break;
                                    }
                                }
                                if (shadowed) continue;
                                window.DRAWK = null;
                                var hHit = hoverAt(mx, my);
                                var cHit = clickAt(mx, my);
                                if (hHit !== b.skey || cHit !== b.skey) {
                                    coverageFailures.push({skey: b.skey, mx: mx, my: my, hHit: hHit, cHit: cHit});
                                }
                            }
                        }

                        // 2. Neighbor isolation: ALPHA_NET callout extends near/over BRAVO_NET's stem
                        var alphaBox = byKey['w:aa:00:00:00:00:01'];
                        var bravoPeak = null;
                        for (var k = 0; k < window.HUD_PEAKS.length; k++) {
                            if (window.HUD_PEAKS[k].c.skey === 'w:aa:00:00:00:00:02') bravoPeak = window.HUD_PEAKS[k];
                        }
                        var alphaOverBravoX = bravoPeak ? bravoPeak.x : (alphaBox.x + alphaBox.w - 10);
                        window.DRAWK = null;
                        var neighborBoxHover = hoverAt(alphaOverBravoX, alphaBox.y + 14);
                        var neighborBoxClick = clickAt(alphaOverBravoX, alphaBox.y + 14);
                        // Below the callout box (stem region), BRAVO_NET's stem still resolves to BRAVO_NET
                        window.DRAWK = null;
                        var bravoStemClick = clickAt(bravoPeak.x, 140);

                        // 3. [LOCK] overlap priority: LOCK_5G overlaps NORMAL_5G
                        var normal5g = byKey['w:aa:00:00:00:00:06'];
                        var lock5g = byKey['w:aa:00:00:00:00:07'];
                        var ovL = Math.max(normal5g.x, lock5g.x);
                        var ovR = Math.min(normal5g.x + normal5g.w, lock5g.x + lock5g.w);
                        var ovMidX = (ovL + ovR) / 2;
                        window.DRAWK = null;
                        var overlapHover = hoverAt(ovMidX, lock5g.y + 14);
                        var overlapClick = clickAt(ovMidX, lock5g.y + 14);
                        // Non-overlapped left strip of NORMAL_5G still hits NORMAL_5G
                        var normalOnlyX = normal5g.x + 6;
                        window.DRAWK = null;
                        var normalOnlyClick = clickAt(normalOnlyX, normal5g.y + 14);

                        // 4. Co-channel watched priority & click cycling (2462 MHz: WATCHED_AP, COCHAN_STRONG, COCHAN_WEAK)
                        var coPeak = null;
                        for (var m = 0; m < window.HUD_PEAKS.length; m++) {
                            if (window.HUD_PEAKS[m].c.skey === 'w:aa:00:00:00:00:04') coPeak = window.HUD_PEAKS[m];
                        }
                        window.DRAWK = null;
                        var coHover1 = hoverAt(coPeak.x, 150);
                        // Re-paint with HUD_HOVER active and verify hover doesn't cause feedback flip
                        window.hudScopeLoop();
                        var coHover2 = hoverAt(coPeak.x, 150);

                        window.DRAWK = null;
                        var cycle1 = clickAt(coPeak.x, 150);
                        var cycle2 = clickAt(coPeak.x, 150);
                        var cycle3 = clickAt(coPeak.x, 150);
                        var cycle4 = clickAt(coPeak.x, 150);
                        // Hover after cycling must NOT advance past DRAWK; it stays on top-ranked watched emitter
                        var coHoverAfterCycle = hoverAt(coPeak.x, 150);

                        // 5. Leaving HUD view clears HUD_BOXES; empty state returns null safely
                        var boxCountBeforeLeave = window.HUD_BOXES.length;
                        window.VIEW = 'field';
                        window.hudScopeLoop();
                        var boxCountAfterLeave = window.HUD_BOXES.length;
                        window.HUD_PEAKS = [];
                        var emptyHover = hoverAt(coPeak.x, 150);
                        var emptyClick = clickAt(coPeak.x, 150);

                        return {
                            boxCountBeforeLeave: boxCountBeforeLeave,
                            boxCountAfterLeave: boxCountAfterLeave,
                            coverageFailures: coverageFailures,
                            alphaOverlapsBravoStem: !!(alphaBox && bravoPeak && bravoPeak.x >= alphaBox.x && bravoPeak.x <= alphaBox.x + alphaBox.w),
                            neighborBoxHover: neighborBoxHover,
                            neighborBoxClick: neighborBoxClick,
                            bravoStemClick: bravoStemClick,
                            lockOverlapsNormal: ovR > ovL,
                            overlapHover: overlapHover,
                            overlapClick: overlapClick,
                            normalOnlyClick: normalOnlyClick,
                            coHover1: coHover1,
                            coHover2: coHover2,
                            cycle: [cycle1, cycle2, cycle3, cycle4],
                            coHoverAfterCycle: coHoverAfterCycle,
                            emptyHover: emptyHover,
                            emptyClick: emptyClick,
                        };
                    }"""
                )

                self.assertEqual(page_errors, [], f"Unexpected page errors: {page_errors}")
                self.assertGreaterEqual(res["boxCountBeforeLeave"], 4)
                self.assertEqual(res["coverageFailures"], [])

                self.assertTrue(res["alphaOverlapsBravoStem"])
                self.assertEqual(res["neighborBoxHover"], "w:aa:00:00:00:00:01")
                self.assertEqual(res["neighborBoxClick"], "w:aa:00:00:00:00:01")
                self.assertEqual(res["bravoStemClick"], "w:aa:00:00:00:00:02")

                self.assertTrue(res["lockOverlapsNormal"])
                self.assertEqual(res["overlapHover"], "w:aa:00:00:00:00:07")
                self.assertEqual(res["overlapClick"], "w:aa:00:00:00:00:07")
                self.assertEqual(res["normalOnlyClick"], "w:aa:00:00:00:00:06")

                self.assertEqual(res["coHover1"], "w:aa:00:00:00:00:04")
                self.assertEqual(res["coHover2"], "w:aa:00:00:00:00:04")
                self.assertEqual(
                    res["cycle"],
                    [
                        "w:aa:00:00:00:00:04",  # WATCHED_AP (watched priority)
                        "w:aa:00:00:00:00:03",  # COCHAN_STRONG (-44 dBm)
                        "w:aa:00:00:00:00:05",  # COCHAN_WEAK (-78 dBm)
                        "w:aa:00:00:00:00:04",  # wraps back to WATCHED_AP
                    ],
                )
                self.assertEqual(res["coHoverAfterCycle"], "w:aa:00:00:00:00:04")

                self.assertEqual(res["boxCountAfterLeave"], 0)
                self.assertIsNone(res["emptyHover"])
                self.assertIsNone(res["emptyClick"])
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
