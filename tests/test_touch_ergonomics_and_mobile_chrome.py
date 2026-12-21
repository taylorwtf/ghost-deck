#!/usr/bin/env python3
"""Playwright touch-ergonomics, WCAG 2.2 SC 2.5.8, and compact mobile chrome tests."""

import json
import math
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402

AUDITED_VIEWPORTS = (
    (960, 600),
    (600, 960),
    (390, 844),
    (360, 640),
    (320, 568),
)
ALL_VIEWS = ("hud", "wifi", "lte", "alr", "fx", "field", "pres", "graph", "act")


class _MockHAHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/api/states":
            payload = [
                {
                    "entity_id": "light.living_room_lr1",
                    "state": "on",
                    "attributes": {
                        "friendly_name": "Living 1",
                        "brightness": 180,
                        "supported_color_modes": ["hs"],
                        "hs_color": [35, 45],
                    },
                },
                {
                    "entity_id": "light.kitchen_ki1",
                    "state": "on",
                    "attributes": {
                        "friendly_name": "Kitchen 1",
                        "brightness": 200,
                        "supported_color_modes": ["brightness"],
                    },
                },
                {
                    "entity_id": "light.bedroom_bed_2",
                    "state": "off",
                    "attributes": {
                        "friendly_name": "Bed 2",
                        "area_id": "bedroom",
                        "supported_color_modes": ["brightness"],
                    },
                },
            ]
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        self.send_response(404)
        self.end_headers()


def _install_deck_api_stubs(page):
    now_s = int(time.time())
    stage2 = {
        "state": {
            "wifi": "LIVE",
            "lte": "LIVE",
            "ble": "STANDBY",
            "gnss": "LIVE",
            "rtl_sdr": "STANDBY",
            "sdcard": "LIVE",
            "wifi_networks": 4,
            "lte_cells": [{"pci": 101, "rsrp": -84}],
        },
        "watchdog": {
            "alerts": [
                {"ts": now_s - 30, "sev": "HIGH", "rule": "NEW_AP", "msg": "Unseen BSSID detected"},
                {"ts": now_s - 90, "sev": "INFO", "rule": "RSSI_JUMP", "msg": "Signal spike +12 dB"},
            ]
        },
        "wifi": [
            {"bssid": "aa:bb:cc:dd:ee:01", "ssid": "CORP-AP-01", "rssi": -48, "mhz": 2437, "last": now_s},
            {"bssid": "aa:bb:cc:dd:ee:02", "ssid": "LAB-5G", "rssi": -56, "mhz": 5180, "last": now_s},
        ],
        "ring": ["ring_001.bin"],
        "mib": None,
        "paging": None,
        "phy": None,
        "ha_ts": None,
        "cells_n": 1,
        "gnss_n": 1,
    }
    ins = {
        "contacts": {
            "wifi:aa:bb:cc:dd:ee:01": {
                "label": "CORP-AP-01",
                "kind": "wifi",
                "close": -48,
                "last_ago": 3,
                "dwell_h": 2.0,
                "slope": 0.0,
                "mhz": 2437,
                "bssid": "aa:bb:cc:dd:ee:01",
            },
            "wifi:aa:bb:cc:dd:ee:02": {
                "label": "LAB-5G",
                "kind": "wifi",
                "close": -56,
                "last_ago": 8,
                "dwell_h": 1.2,
                "slope": 0.0,
                "mhz": 5180,
                "bssid": "aa:bb:cc:dd:ee:02",
            },
        }
    }

    def handle_route(route):
        url = route.request.url
        if "/api/stage2" in url:
            body = json.dumps(stage2)
        elif "/api/insights" in url:
            body = json.dumps(ins)
        elif "/api/hists" in url:
            body = json.dumps({"wifi:aa:bb:cc:dd:ee:01": [[now_s - 60, -48]]})
        elif "/api/field" in url and "/api/field_prov" not in url:
            body = json.dumps({"t1": now_s, "mins": 60, "keys": [], "evts": [], "watch": []})
        else:
            body = json.dumps({})
        route.fulfill(status=200, content_type="application/json", body=body)

    page.route("**/api/**", handle_route)
    page.route("**/favicon.ico", lambda route: route.fulfill(status=204, body=""))


class TestChrome56StaticGuards(unittest.TestCase):
    def test_no_unsupported_css_syntax_in_deck_and_map_shells(self):
        for rel in ("index.html", "map_es56.html"):
            with open(os.path.join(DECK_DIR, rel), "r", encoding="utf-8") as fh:
                html = fh.read()
            styles = re.findall(r"<style>(.*?)</style>", html, re.DOTALL)
            self.assertTrue(styles, f"Expected <style> in deck/{rel}")
            css = "\n".join(styles)
            for pat, label in (
                (r"\bdisplay\s*:\s*grid\b", "CSS Grid"),
                (r"(?<![a-zA-Z-])gap\s*:", "CSS gap"),
                (r":has\s*\(", ":has()"),
                (r"@container\b", "container query"),
                (r":focus-visible\b", ":focus-visible"),
            ):
                self.assertIsNone(
                    re.search(pat, css),
                    f"Unsupported Chrome 56 CSS ({label}) in deck/{rel}",
                )

        with open(os.path.join(DECK_DIR, "amap_es56.js"), "r", encoding="utf-8") as fh:
            js = fh.read()
        m = re.search(r"@media \(max-width:600px\)\{(.*?)\n\}", js, re.DOTALL)
        self.assertIsNotNone(m, "Expected @media (max-width:600px) in deck/amap_es56.js")
        mobile_css = m.group(1)
        for pat, label in (
            (r"\bdisplay\s*:\s*grid\b", "CSS Grid"),
            (r"(?<![a-zA-Z-])gap\s*:", "CSS gap"),
            (r":has\s*\(", ":has()"),
            (r"@container\b", "container query"),
        ):
            self.assertIsNone(
                re.search(pat, mobile_css),
                f"Unsupported Chrome 56 CSS ({label}) in amap_es56.js mobile media query",
            )


@unittest.skipUnless(sync_playwright is not None, "playwright is not installed")
class TestTouchErgonomicsAndMobileChrome(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_touch_audit_")
        cls.token_file = os.path.join(cls.tmpdir, "ha_token")
        with open(cls.token_file, "w", encoding="utf-8") as f:
            f.write("TEST_HA_TOKEN\n")

        cls.orig_token_file = deck_server.HA_TOKEN_FILE
        cls.orig_ha_url = deck_server.HA_URL
        cls.orig_auth_token = deck_server.AUTH_TOKEN
        cls.orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        os.environ.pop("DECK_KIOSK_TOKEN", None)

        cls.deck_token = "test-deck-token-touch-ergonomics"
        deck_server.AUTH_TOKEN = cls.deck_token

        cls.mock_ha = ThreadingHTTPServer(("127.0.0.1", 0), _MockHAHandler)
        cls.mock_ha_thread = threading.Thread(target=cls.mock_ha.serve_forever, daemon=True)
        cls.mock_ha_thread.start()

        deck_server.HA_TOKEN_FILE = cls.token_file
        deck_server.HA_URL = f"http://127.0.0.1:{cls.mock_ha.server_port}"

        cls.deck_srv = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        cls.deck_thread = threading.Thread(target=cls.deck_srv.serve_forever, daemon=True)
        cls.deck_thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.deck_srv.server_port}"

        cls.pw = sync_playwright().start()
        launch_kwargs = {"headless": True, "args": ["--no-sandbox", "--disable-dev-shm-usage"]}
        if os.path.exists("/usr/bin/google-chrome"):
            launch_kwargs["executable_path"] = "/usr/bin/google-chrome"
        cls.browser = cls.pw.chromium.launch(**launch_kwargs)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.deck_srv.shutdown()
        cls.deck_srv.server_close()
        cls.mock_ha.shutdown()
        cls.mock_ha.server_close()
        deck_server.HA_TOKEN_FILE = cls.orig_token_file
        deck_server.HA_URL = cls.orig_ha_url
        deck_server.AUTH_TOKEN = cls.orig_auth_token
        if cls.orig_kiosk_token is not None:
            os.environ["DECK_KIOSK_TOKEN"] = cls.orig_kiosk_token
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def _open_deck(self, width, height):
        ctx = self.browser.new_context(viewport={"width": width, "height": height})
        page = ctx.new_page()
        _install_deck_api_stubs(page)
        page.goto(f"{self.base_url}/?deck_token={self.deck_token}", wait_until="domcontentloaded")
        page.wait_for_selector("#main", timeout=10000)
        page.evaluate(
            """() => {
                var bz = document.getElementById('bootz');
                if (bz && bz.parentNode) bz.parentNode.removeChild(bz);
                if (typeof renderActs === 'function') renderActs();
                var cc = document.getElementById('conCount');
                if (cc) cc.textContent = '12 CONTACTS · 3 WATCHED';
                var pn = document.getElementById('presNow');
                if (pn && !pn.children.length) {
                    pn.innerHTML = '<span class="chip hot">CORP-AP-01</span><span class="chip">LAB-5G</span>';
                }
                var pl = document.getElementById('presLegend');
                if (pl && !pl.children.length) {
                    pl.innerHTML = '<span class="fk-lbl">KEY</span>' +
                        '<span class="fk-item"><i class="fk-sw fk-sw-t4"><b></b></i>STRONG DETECTION SIGNAL TIER</span>' +
                        '<span class="fk-item"><i class="fk-sw fk-sw-empty"></i>NO ACTIVITY IN BUCKET</span>';
                }
                var ss = document.getElementById('sigSel');
                if (ss && !ss.options.length) {
                    ss.innerHTML = '<option value="wifi:1">CORP-AP-01</option><option value="wifi:2">LAB-5G</option>';
                }
            }"""
        )
        page.wait_for_timeout(120)
        return ctx, page

    def _switch_view(self, page, view_name):
        page.evaluate(
            """(v) => {
                var tab = document.querySelector('#tabs .tab[data-v="' + v + '"]');
                if (tab) tab.click();
            }""",
            view_name,
        )
        page.wait_for_timeout(60)

    def _measure_selectors(self, page, selectors):
        return page.evaluate(
            """(sels) => {
                var out = [];
                for (var i = 0; i < sels.length; i++) {
                    var els = document.querySelectorAll(sels[i]);
                    for (var j = 0; j < els.length; j++) {
                        var el = els[j];
                        var cs = getComputedStyle(el);
                        if (cs.display === 'none' || cs.visibility === 'hidden') continue;
                        var r = el.getBoundingClientRect();
                        if (r.width === 0 && r.height === 0) continue;
                        out.push({
                            sel: sels[i],
                            id: el.id || '',
                            cls: el.className || '',
                            w: r.width,
                            h: r.height,
                            left: r.left,
                            right: r.right,
                            top: r.top,
                            bottom: r.bottom,
                            cx: r.left + r.width / 2,
                            cy: r.top + r.height / 2,
                        });
                    }
                }
                return out;
            }""",
            selectors,
        )

    def test_deck_touch_targets_mobile_chrome_and_overflow_across_viewports(self):
        tol = 0.5
        primary_selectors = [
            "#tbtns .tb",
            ".btn",
            ".btn.sm",
            "#fbar .tb",
            "#sigSel",
            "#dwN",
            "#palI",
            "#opPrompt",
            "#opName",
            "#opKey",
            "#tmpb",
            "#tmlv",
            ".x",
        ]
        secondary_selectors = [
            "#alrExport",
            "#opCycleBtn",
            "#opGenBtn",
            ".op-chip",
            "#presNow .chip",
            "#tmsl",
            ".tab",
        ]

        for width, height in AUDITED_VIEWPORTS:
            ctx, page = self._open_deck(width, height)
            try:
                # Reveal #tmrail so time-machine controls are audited too
                page.evaluate("() => { var tm = document.getElementById('tmrail'); if (tm) tm.style.display = 'flex'; }")

                for view_name in ALL_VIEWS:
                    with self.subTest(viewport=f"{width}x{height}", view=view_name):
                        self._switch_view(page, view_name)
                        prim = self._measure_selectors(page, primary_selectors)
                        for item in prim:
                            self.assertGreaterEqual(
                                item["w"], 44.0 - tol, f"Primary control width < 44px at {width}x{height} ({view_name}): {item}"
                            )
                            self.assertGreaterEqual(
                                item["h"], 44.0 - tol, f"Primary control height < 44px at {width}x{height} ({view_name}): {item}"
                            )

                        sec = self._measure_selectors(page, secondary_selectors)
                        for item in sec:
                            self.assertGreaterEqual(
                                item["w"], 24.0 - tol, f"Secondary control width < 24px at {width}x{height} ({view_name}): {item}"
                            )
                            self.assertGreaterEqual(
                                item["h"], 24.0 - tol, f"Secondary control height < 24px at {width}x{height} ({view_name}): {item}"
                            )

                        # Verify >= 8px spacing between #opCycleBtn and #opGenBtn when on HUD
                        if view_name == "hud":
                            op_btns = self._measure_selectors(page, ["#opCycleBtn", "#opGenBtn"])
                            self.assertEqual(len(op_btns), 2)
                            gap_x = op_btns[1]["left"] - op_btns[0]["right"]
                            self.assertGreaterEqual(gap_x, 8.0 - tol, f"Insufficient spacing between SWAP and GROK at {width}x{height}: {gap_x}")

                        if width == 320 and view_name == "pres":
                            ovf = page.evaluate(
                                """() => {
                                    var vw = window.innerWidth;
                                    var items = document.querySelectorAll('#v-pres .fx-key .fk-item');
                                    var bad = 0;
                                    for (var i = 0; i < items.length; i++) {
                                        var r = items[i].getBoundingClientRect();
                                        if (r.right > vw + 0.5) bad++;
                                    }
                                    return { bad: bad, docScrollW: document.documentElement.scrollWidth };
                                }"""
                            )
                            self.assertEqual(ovf["bad"], 0, f".fx-key .fk-item overflowed at 320x568: {ovf}")
                            self.assertLessEqual(ovf["docScrollW"], 320 + tol)

                # Hide #tmrail before measuring chrome height
                page.evaluate("() => { var tm = document.getElementById('tmrail'); if (tm) tm.style.display = 'none'; }")
                self._switch_view(page, "hud")

                if width == 320:
                    chrome = page.evaluate(
                        """() => {
                            var topR = document.getElementById('top').getBoundingClientRect();
                            var tabsR = document.getElementById('tabs').getBoundingClientRect();
                            var tbtnsCS = getComputedStyle(document.getElementById('tbtns'));
                            var tabsCS = getComputedStyle(document.getElementById('tabs'));
                            return {
                                topH: topR.height,
                                tabsH: tabsR.height,
                                totalH: topR.height + tabsR.height,
                                tbtnsWrap: tbtnsCS.flexWrap,
                                tbtnsOverflowX: tbtnsCS.overflowX,
                                tabsWrap: tabsCS.flexWrap,
                                tabsOverflowX: tabsCS.overflowX,
                                docScrollW: document.documentElement.scrollWidth,
                            };
                        }"""
                    )
                    self.assertLess(chrome["totalH"], 140.0, f"#top + #tabs >= 140px at 320x568: {chrome}")
                    self.assertEqual(chrome["tbtnsWrap"], "nowrap")
                    self.assertEqual(chrome["tbtnsOverflowX"], "auto")
                    self.assertEqual(chrome["tabsWrap"], "nowrap")
                    self.assertEqual(chrome["tabsOverflowX"], "auto")
                    self.assertLessEqual(chrome["docScrollW"], 320 + tol)

                if width == 960:
                    ri_clip = page.evaluate(
                        """() => {
                            var el = document.querySelector('#conHead .ri');
                            return { scrollW: el.scrollWidth, clientW: el.clientWidth };
                        }"""
                    )
                    self.assertLessEqual(
                        ri_clip["scrollW"],
                        ri_clip["clientW"] + 1,
                        f"#conHead .ri clipped at 960x600: {ri_clip}",
                    )

                # Audit all overlays (#rep, #drawer, #pal, #opDrawer, #deckAuthOverlay)
                for ov_id in ("rep", "drawer", "pal", "opDrawer"):
                    with self.subTest(viewport=f"{width}x{height}", overlay=ov_id):
                        page.evaluate(f"() => {{ document.getElementById('{ov_id}').style.display = 'block'; }}")
                        prim = self._measure_selectors(page, [f"#{ov_id} .btn", f"#{ov_id} .btn.sm", f"#{ov_id} .x", f"#{ov_id} input", f"#{ov_id} textarea"])
                        for item in prim:
                            self.assertGreaterEqual(item["w"], 44.0 - tol, f"Overlay #{ov_id} control width < 44px: {item}")
                            self.assertGreaterEqual(item["h"], 44.0 - tol, f"Overlay #{ov_id} control height < 44px: {item}")
                        if ov_id == "drawer" and width == 320:
                            dw = page.evaluate(
                                """() => {
                                    var n = document.getElementById('dwN').getBoundingClientRect();
                                    var nb = document.getElementById('dwNB').getBoundingClientRect();
                                    return { nWidth: n.width, nBottom: n.bottom, nbTop: nb.top };
                                }"""
                            )
                            self.assertGreater(dw["nWidth"], 240.0, f"#dwN too narrow at 320x568: {dw}")
                            self.assertGreaterEqual(dw["nbTop"], dw["nBottom"] - 1.0, f"#dwNB not stacked below #dwN: {dw}")
                        if ov_id == "opDrawer":
                            chips = self._measure_selectors(page, ["#opPresets .op-chip"])
                            for c in chips:
                                self.assertGreaterEqual(c["w"], 24.0 - tol)
                                self.assertGreaterEqual(c["h"], 24.0 - tol)
                        page.evaluate(f"() => {{ document.getElementById('{ov_id}').style.display = 'none'; }}")

                # Auth overlay
                page.evaluate("() => window.showDeckAuthPrompt('Token required')")
                auth_ctrls = self._measure_selectors(page, ["#deckAuthInput", "#deckAuthBtn"])
                self.assertEqual(len(auth_ctrls), 2)
                for item in auth_ctrls:
                    self.assertGreaterEqual(item["w"], 44.0 - tol, f"Auth control width < 44px: {item}")
                    self.assertGreaterEqual(item["h"], 44.0 - tol, f"Auth control height < 44px: {item}")
            finally:
                ctx.close()

    def test_map_touch_targets_svg_lamps_and_compact_header_across_viewports(self):
        tol = 0.5
        for width, height in AUDITED_VIEWPORTS:
            with self.subTest(viewport=f"{width}x{height}"):
                ctx = self.browser.new_context(viewport={"width": width, "height": height})
                page = ctx.new_page()
                page.route("**/favicon.ico", lambda route: route.fulfill(status=204, body=""))
                page.goto(
                    f"{self.base_url}/map/?deck_token={self.deck_token}&layout=reset",
                    wait_until="domcontentloaded",
                )
                page.wait_for_function("() => Boolean(window.amap && window.amap.core)")
                page.wait_for_selector(".amap g.lamp")
                # Wait for HA states merge + rAF homeVB()
                page.wait_for_timeout(200)

                m = page.evaluate(
                    """() => {
                        var hdr = document.querySelector('.amap header').getBoundingClientRect();
                        var stage = document.getElementById('stage').getBoundingClientRect();
                        var lamps = [];
                        var gs = document.querySelectorAll('.amap g.lamp');
                        for (var i = 0; i < gs.length; i++) {
                            var g = gs[i];
                            var hit = g.querySelector('circle[fill="transparent"]');
                            var r = (hit || g).getBoundingClientRect();
                            lamps.push({
                                e: g.getAttribute('data-light') || '',
                                w: r.width,
                                h: r.height,
                                cx: r.left + r.width / 2,
                                cy: r.top + r.height / 2,
                            });
                        }
                        var btns = [];
                        var bs = document.querySelectorAll('.amap header button');
                        for (var j = 0; j < bs.length; j++) {
                            var cs = getComputedStyle(bs[j]);
                            if (cs.display === 'none' || cs.visibility === 'hidden') continue;
                            var br = bs[j].getBoundingClientRect();
                            btns.push({ id: bs[j].id, w: br.width, h: br.height });
                        }
                        return {
                            docScrollW: document.documentElement.scrollWidth,
                            hdrHeight: hdr.height,
                            stageTop: stage.top,
                            lamps: lamps,
                            btns: btns,
                        };
                    }"""
                )

                self.assertLessEqual(m["docScrollW"], width + tol)
                self.assertGreaterEqual(len(m["lamps"]), 17)
                for b in m["btns"]:
                    self.assertGreaterEqual(b["w"], 44.0 - tol, f"/map/ header btn width < 44px at {width}x{height}: {b}")
                    self.assertGreaterEqual(b["h"], 44.0 - tol, f"/map/ header btn height < 44px at {width}x{height}: {b}")

                # Check every SVG lamp >= 24x24px and pairwise center distance >= 24px (WCAG 2.2 SC 2.5.8)
                for l in m["lamps"]:
                    self.assertGreaterEqual(l["w"], 24.0 - tol, f"SVG lamp width < 24px at {width}x{height}: {l}")
                    self.assertGreaterEqual(l["h"], 24.0 - tol, f"SVG lamp height < 24px at {width}x{height}: {l}")
                for i in range(len(m["lamps"])):
                    for j in range(i + 1, len(m["lamps"])):
                        a, b = m["lamps"][i], m["lamps"][j]
                        dist = math.hypot(a["cx"] - b["cx"], a["cy"] - b["cy"])
                        self.assertGreaterEqual(
                            dist,
                            24.0 - tol,
                            f"WCAG 2.5.8 SVG lamp spacing failure ({dist:.1f}px < 24px) at {width}x{height}: {a['e']} vs {b['e']}",
                        )

                if width == 320:
                    self.assertLess(m["stageTop"], 120.0, f"/map/ stageTop >= 120px at 320x568: {m}")
                    # Verify collapsible drawer toggle works
                    page.click("#bMenu")
                    opened = page.evaluate("() => document.querySelector('.amap header').classList.contains('drawer-open')")
                    self.assertTrue(opened)
                    page.click("#bMenu")

                # Open light sheet and verify #barS >= 44px
                page.evaluate("() => window.amap.core.openLightSheet('light.living_room_lr1')")
                page.wait_for_selector("#sheet.show #barS")
                bar_s = page.evaluate("() => { var r = document.getElementById('barS').getBoundingClientRect(); return { w: r.width, h: r.height }; }")
                self.assertGreaterEqual(bar_s["h"], 44.0 - tol, f"#barS height < 44px at {width}x{height}: {bar_s}")

                # Open settings dialog and verify fields >= 44px
                page.evaluate("() => { var d = document.getElementById('dlgSettings'); if (d.showModal) d.showModal(); else d.setAttribute('open', ''); }")
                for sel in ("#tok", "#origin", "#bmode", "#saveSettings", "#closeSettings"):
                    rect = page.evaluate("(s) => { var r = document.querySelector(s).getBoundingClientRect(); return { w: r.width, h: r.height }; }", sel)
                    self.assertGreaterEqual(rect["h"], 44.0 - tol, f"#dlgSettings {sel} height < 44px at {width}x{height}: {rect}")
                    self.assertGreaterEqual(rect["w"], 44.0 - tol, f"#dlgSettings {sel} width < 44px at {width}x{height}: {rect}")

                # Auth overlay on /map/
                page.evaluate("() => window.showDeckAuthPrompt()")
                for sel in ("#deckAuthInput", "#deckAuthBtn"):
                    rect = page.evaluate("(s) => { var r = document.querySelector(s).getBoundingClientRect(); return { w: r.width, h: r.height }; }", sel)
                    self.assertGreaterEqual(rect["h"], 44.0 - tol, f"/map/ auth {sel} height < 44px: {rect}")
                    self.assertGreaterEqual(rect["w"], 44.0 - tol, f"/map/ auth {sel} width < 44px: {rect}")

                ctx.close()

    def test_map_edit_tray_delete_buttons_44x44(self):
        tol = 0.5
        ctx = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = ctx.new_page()
        try:
            page.route("**/favicon.ico", lambda route: route.fulfill(status=204, body=""))
            page.goto(f"{self.base_url}/map/?deck_token={self.deck_token}&layout=reset", wait_until="domcontentloaded")
            page.wait_for_function("() => Boolean(window.amap && window.amap.core)")
            page.click("#bEdit")
            page.wait_for_selector("#tray [data-del]")
            ctrls = page.evaluate(
                """() => {
                    var out = [];
                    var els = document.querySelectorAll('#tray [data-del], #tray [data-rm], #tray .item input');
                    for (var i = 0; i < els.length; i++) {
                        var r = els[i].getBoundingClientRect();
                        out.push({ tag: els[i].tagName, w: r.width, h: r.height });
                    }
                    return out;
                }"""
            )
            self.assertGreater(len(ctrls), 0)
            for c in ctrls:
                self.assertGreaterEqual(c["w"], 44.0 - tol, f"Edit tray control width < 44px: {c}")
                self.assertGreaterEqual(c["h"], 44.0 - tol, f"Edit tray control height < 44px: {c}")
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
