#!/usr/bin/env python3
"""Browser and static ES5/CSS regression tests for power-tier eco-FX coordination."""

import functools
import json
import os
import re
import shutil
import subprocess
import threading
import time
import unittest
from http.server import ThreadingHTTPServer

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

from tests.test_responsive_boot_and_field import (
    DECK_DIR,
    INDEX_HTML,
    _QuietHandler,
)


def _sample_stage2():
    now = time.time()
    return {
        "ts": now,
        "lte": "LIVE",
        "wifi_n": 3,
        "cells_n": 1,
        "alerts_n": 1,
        "wifi": [
            {
                "bssid": "aa:bb:cc:dd:ee:01",
                "ssid": "GHOST-AP",
                "rssi": -58,
                "freq": 2437,
                "chan": 6,
                "last_ts": now - 1,
            },
            {
                "bssid": "aa:bb:cc:dd:ee:02",
                "ssid": "RECON-5G",
                "rssi": -66,
                "freq": 5180,
                "chan": 36,
                "last_ts": now - 2,
            },
        ],
        "cells": [
            {
                "pci": 101,
                "earfcn": 5230,
                "band": 13,
                "mhz": 751,
                "rsrp": -84,
                "last_ts": now - 1,
            }
        ],
        "alerts": [
            {
                "ts": now - 5,
                "rule": "NEW_BSSID",
                "detail": "aa:bb:cc:dd:ee:01",
                "sev": "warn",
            }
        ],
        "gnss": {"fix": 0},
    }


def _sample_field():
    now = time.time()
    mins = 60
    return {
        "t0": now - mins * 60,
        "t1": now,
        "mins": mins,
        "keys": [
            {
                "k": "w:aa:bb:cc:dd:ee:01",
                "kind": "wifi",
                "label": "GHOST-AP",
                "mhz": 2437.0,
                "row": "8" * mins,
            },
            {
                "k": "c:101",
                "kind": "lte",
                "label": "PCI 101 B13",
                "mhz": 751.0,
                "row": "5" * mins,
            },
        ],
        "evts": [
            {
                "t": now - 120,
                "mhz": 2437.0,
                "rule": "WATCHLIST_SEEN",
                "detail": "GHOST-AP",
            }
        ],
        "watch": ["w:aa:bb:cc:dd:ee:01"],
    }


class TestPowerTierEcoFxStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()

    def test_index_html_passes_strict_es5_acorn_gate(self):
        acorn_bin = shutil.which("acorn")
        if not acorn_bin:
            self.skipTest("acorn is not installed")
        scripts = re.findall(r"<script[^>]*>([\s\S]*?)</script>", self.html)
        self.assertTrue(scripts, "No inline scripts found in deck/index.html")
        for idx, src in enumerate(scripts):
            proc = subprocess.run(
                [acorn_bin, "--ecma5"],
                input=src,
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"Inline script #{idx} failed acorn --ecma5:\n{proc.stderr}",
            )

    def test_eco_fx_css_and_polling_are_chrome56_safe(self):
        self.assertIn("body.eco-fx #light.alert", self.html)
        self.assertIn(
            "setInterval(function(){if(!document.hidden)fetchEST();},10000);if(!document.hidden)fetchEST();",
            self.html,
        )
        m_css = re.search(r"<style[^>]*>([\s\S]*?)</style>", self.html)
        self.assertIsNotNone(m_css)
        css = m_css.group(1)
        for forbidden in (
            r"\bdisplay\s*:\s*grid\b",
            r"\baspect-ratio\s*:",
            r"\blinear-gradient\s*\(",
            r"\bradial-gradient\s*\(",
        ):
            self.assertIsNone(
                re.search(forbidden, css),
                f"Forbidden Chrome 56 CSS pattern found: {forbidden}",
            )
        self.assertNotIn("ResizeObserver", self.html)


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestPowerTierEcoFxBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        handler = functools.partial(_QuietHandler, directory=DECK_DIR)
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.port = cls.httpd.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}/index.html"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(
            args=["--no-sandbox", "--disable-dev-shm-usage"]
        )

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def _open_page(self, estate_state):
        ctx = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.on(
            "console",
            lambda msg: errors.append(msg.text)
            if msg.type == "error" and "/ws" not in msg.text
            else None,
        )
        page.add_init_script(
            """
            (function() {
                window.WebSocket = function() {
                    this.readyState = 1;
                    this.close = function() {};
                    this.send = function() {};
                };
                var origRAF = window.requestAnimationFrame.bind(window);
                window.__loopCounts = { hudScopeLoop: 0, drawOpRig: 0, fieldLoop: 0 };
                window.requestAnimationFrame = function(cb) {
                    return origRAF(function(ts) {
                        if (cb && cb.name && window.__loopCounts.hasOwnProperty(cb.name)) {
                            window.__loopCounts[cb.name]++;
                        }
                        return cb(ts);
                    });
                };
            })();
            """
        )

        def handle_api(route):
            url = route.request.url
            if "/api/estate" in url:
                body = dict(estate_state)
                body["ts"] = time.time()
            elif "/api/stage2" in url:
                body = _sample_stage2()
            elif "/api/field" in url:
                body = _sample_field()
            elif "/api/meta" in url:
                body = {"watch": ["w:aa:bb:cc:dd:ee:01"], "occ": {"2.4G": 2, "SUB5": 1, "5G": 1}}
            elif "/api/operators" in url:
                body = {"active": "recon01", "items": [], "grok_ready": False}
            else:
                body = {}
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(body),
            )

        page.route("**/api/**", handle_api)
        page.goto(self.base_url, wait_until="domcontentloaded")
        page.evaluate(
            "var b=document.getElementById('bootz'); if(b) b.style.display='none';"
        )
        page.wait_for_timeout(300)
        return ctx, page, errors

    def test_eco_fx_throttles_hud_and_field_and_updates_estate_bar(self):
        estate_state = {
            "battery_pct": 85,
            "battery_status": "Discharging",
            "power_tier": "normal",
            "shed_state": {"tier": "normal", "eco_ui": False, "shed_ui": False, "shed_daemons": False},
            "usb_online": "1",
            "daemons_up": 4,
            "daemons_total": 4,
            "rfdb_bytes": 1048576,
            "alerts_n": 1,
            "uptime_s": 3660,
            "mac": None,
        }
        ctx, page, errors = self._open_page(estate_state)
        try:
            # 1. Measure normal HUD loop rates over ~600ms
            page.evaluate("window.__loopCounts = { hudScopeLoop: 0, drawOpRig: 0, fieldLoop: 0 };")
            page.wait_for_timeout(600)
            normal_hud = page.evaluate("Object.assign({}, window.__loopCounts)")
            self.assertFalse(page.evaluate("document.body.classList.contains('eco-fx')"))
            self.assertGreaterEqual(normal_hud["hudScopeLoop"], 10, f"Expected normal HUD scope rAF rate: {normal_hud}")

            # 2. Switch /api/estate to power_tier: "eco" at 18% battery
            estate_state.update({
                "battery_pct": 18,
                "battery_status": "Discharging",
                "power_tier": "eco",
                "shed_state": {"tier": "eco", "eco_ui": True, "shed_ui": False, "shed_daemons": False},
            })
            page.evaluate("fetchEST();")
            page.wait_for_timeout(150)

            self.assertTrue(page.evaluate("document.body.classList.contains('eco-fx')"))
            eb_batt = page.evaluate(
                "({text: document.getElementById('ebBatt').textContent, cls: document.getElementById('ebBatt').className, aria: document.getElementById('ebBatt').getAttribute('aria-label')})"
            )
            self.assertIn("BATT 18% ECO", eb_batt["text"])
            self.assertEqual(eb_batt["cls"], "eb-c warn")
            self.assertEqual(eb_batt["aria"], "WARNING: BATT 18% ECO")

            # Verify CSS animation is paused under body.eco-fx
            anim_name = page.evaluate(
                """
                (function() {
                    var l = document.getElementById('light');
                    if (l) l.classList.add('alert');
                    return l ? window.getComputedStyle(l).animationName : null;
                })()
                """
            )
            self.assertEqual(anim_name, "none")

            # Measure throttled HUD loop rates over 1100ms (500ms interval -> <= 4 callbacks)
            page.evaluate("window.__loopCounts = { hudScopeLoop: 0, drawOpRig: 0, fieldLoop: 0 };")
            page.wait_for_timeout(1100)
            eco_hud = page.evaluate("Object.assign({}, window.__loopCounts)")
            self.assertLessEqual(eco_hud["hudScopeLoop"], 4, f"hudScopeLoop was not throttled in eco-fx: {eco_hud}")
            self.assertLessEqual(eco_hud["drawOpRig"], 4, f"drawOpRig was not throttled in eco-fx: {eco_hud}")

            # 3. Switch to Field view while still in eco-fx
            page.click('[data-v="field"]')
            page.wait_for_timeout(400)
            self.assertTrue(page.evaluate("VIEW === 'field'"))
            self.assertTrue(page.evaluate("document.body.classList.contains('eco-fx')"))

            # Verify fetchEST also works when initiated from Field view
            estate_state["battery_pct"] = 17
            page.evaluate("fetchEST();")
            page.wait_for_timeout(150)
            self.assertIn("BATT 17% ECO", page.evaluate("document.getElementById('ebBatt').textContent"))

            # Measure throttled fieldLoop rate over 1100ms (500ms interval -> <= 4 callbacks)
            page.evaluate("window.__loopCounts = { hudScopeLoop: 0, drawOpRig: 0, fieldLoop: 0 };")
            page.wait_for_timeout(1100)
            eco_field = page.evaluate("Object.assign({}, window.__loopCounts)")
            self.assertLessEqual(eco_field["fieldLoop"], 4, f"fieldLoop was not throttled in eco-fx: {eco_field}")

            # 4. Return to normal power tier while on Field view -> body.eco-fx clears and fieldLoop resumes
            estate_state.update({
                "battery_pct": 32,
                "battery_status": "Charging",
                "power_tier": "normal",
                "shed_state": {"tier": "normal", "eco_ui": False, "shed_ui": False, "shed_daemons": False},
            })
            page.evaluate("fetchEST();")
            page.wait_for_timeout(150)
            self.assertFalse(page.evaluate("document.body.classList.contains('eco-fx')"))
            self.assertIn("BATT 32% CHG", page.evaluate("document.getElementById('ebBatt').textContent"))

            page.evaluate("window.__loopCounts = { hudScopeLoop: 0, drawOpRig: 0, fieldLoop: 0 };")
            page.wait_for_timeout(600)
            normal_field = page.evaluate("Object.assign({}, window.__loopCounts)")
            self.assertGreaterEqual(normal_field["fieldLoop"], 10, f"fieldLoop did not resume normal cadence: {normal_field}")

            self.assertEqual(errors, [], f"Unexpected browser console/page errors: {errors}")
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
