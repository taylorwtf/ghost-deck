"""Regression tests for unified HUD signal validity across scope, table, header, and operator rig."""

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
    _install_api_stubs,
)
from tests.test_terrain_and_boot_perf import _extract_function_body


def _extract_function_full(html, signature):
    body = _extract_function_body(html, signature)
    return signature + body


class TestHudSignalValidityStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()
        cls.is_valid_sig_src = _extract_function_full(cls.html, "function isValidSig(sig)")
        cls.update_cb_row_src = _extract_function_full(cls.html, "function updateCbRow(row,c,nowS)")
        cls.update_hud_scope_src = _extract_function_full(cls.html, "function updateHudScope(cons)")
        cls.hud_scope_loop_src = _extract_function_full(cls.html, "function hudScopeLoop()")
        cls.draw_op_rig_src = _extract_function_full(cls.html, "function drawOpRig(now)")
        cls.load_boot_data_src = _extract_function_full(cls.html, "function loadBootData(d)")

    def test_shared_helper_used_and_strict_es5(self):
        self.assertIn("isValidSig(c.sig)", self.update_cb_row_src)
        self.assertIn("isValidSig(", self.update_hud_scope_src)
        self.assertIn("isValidSig", self.hud_scope_loop_src)
        self.assertIn("isValidSig", self.draw_op_rig_src)
        self.assertIn("isValidSig(", self.load_boot_data_src)

        forbidden = [
            (r"\bconst\b", "const"),
            (r"\blet\b", "let"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
            (r"\bNumber\.isFinite\b", "Number.isFinite"),
        ]
        for fn_name, src in (
            ("isValidSig", self.is_valid_sig_src),
            ("updateCbRow", self.update_cb_row_src),
            ("updateHudScope", self.update_hud_scope_src),
            ("hudScopeLoop", self.hud_scope_loop_src),
            ("drawOpRig", self.draw_op_rig_src),
            ("loadBootData", self.load_boot_data_src),
        ):
            for pat, label in forbidden:
                self.assertIsNone(
                    re.search(pat, src),
                    f"ES5 violation ({label}) found in {fn_name}",
                )

    def test_is_valid_sig_edge_cases_in_node(self):
        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required for JS unit verification")
        script = (
            self.is_valid_sig_src
            + """
            var res = {
                nullVal: isValidSig(null),
                undefVal: isValidSig(undefined),
                zeroVal: isValidSig(0),
                negZeroVal: isValidSig(-0),
                nanVal: isValidSig(NaN),
                infVal: isValidSig(Infinity),
                negInfVal: isValidSig(-Infinity),
                eqNeg200: isValidSig(-200),
                ltNeg200: isValidSig(-201),
                strVal: isValidSig("-60"),
                validMin: isValidSig(-199),
                validFloor: isValidSig(-110),
                validMid: isValidSig(-62),
                validStrong: isValidSig(-16)
            };
            console.log(JSON.stringify(res));
            """
        )
        proc = subprocess.run(
            [node_bin, "-e", script],
            capture_output=True,
            text=True,
            check=True,
        )
        res = json.loads(proc.stdout.strip())
        for invalid_key in (
            "nullVal",
            "undefVal",
            "zeroVal",
            "negZeroVal",
            "nanVal",
            "infVal",
            "negInfVal",
            "eqNeg200",
            "ltNeg200",
            "strVal",
        ):
            self.assertFalse(res[invalid_key], f"Expected {invalid_key} to be invalid")
        for valid_key in ("validMin", "validFloor", "validMid", "validStrong"):
            self.assertTrue(res[valid_key], f"Expected {valid_key} to be valid")


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestHudSignalValidityBrowser(unittest.TestCase):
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

    def _open_hud(self):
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
        _install_api_stubs(page)
        page.goto(f"{self.base_url}?boot=0", wait_until="domcontentloaded")
        page.wait_for_timeout(200)
        page.evaluate(
            """() => {
                var b = document.getElementById('bootz');
                if (b) b.style.display = 'none';
                var h = document.getElementById('bootHero');
                if (h) h.style.display = 'none';
                if (window.ws) { window.ws.onclose = null; try { window.ws.close(); } catch(e) {} }
                window.connect = function(){};
                window.poll = function(){};
                window.VIEW = 'hud';
            }"""
        )
        return ctx, page, errors

    def test_mixed_fixture_filters_zero_and_null_signals(self):
        ctx, page, errors = self._open_hud()
        try:
            now = time.time()
            payload = {
                "state": {
                    "lte": "DIAG_LIVE_VIA_USB",
                    "wifi": "SCANNING",
                    "ble": "STANDBY",
                    "gnss": "STANDBY",
                    "rtl_sdr": "STANDBY",
                    "lte_diag_bytes": 128000,
                    "wifi_networks": 4,
                    "lte_cells": [
                        {"pci": 101, "earfcn": 600, "rsrp": None, "t": now - 2, "src": "modem"},
                        {"pci": 102, "earfcn": 700, "rsrp": 0, "t": now - 3, "src": "modem"},
                    ],
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
                },
                "wifi": [
                    {"bssid": "aa:bb:cc:dd:ee:01", "ssid": "STRONG_AP", "mhz": 5180, "chan": 36, "rssi": -16, "cipher": "WPA2", "first": now - 600, "last": now - 1},
                    {"bssid": "aa:bb:cc:dd:ee:02", "ssid": "MID_AP", "mhz": 2437, "chan": 6, "rssi": -62, "cipher": "WPA2", "first": now - 600, "last": now - 2},
                    {"bssid": "aa:bb:cc:dd:ee:03", "ssid": "ZERO_AP", "mhz": 2412, "chan": 1, "rssi": 0, "cipher": "WPA2", "first": now - 600, "last": now - 3},
                    {"bssid": "aa:bb:cc:dd:ee:04", "ssid": "NULL_AP", "mhz": 5240, "chan": 48, "rssi": None, "cipher": "WPA2", "first": now - 600, "last": now - 4},
                ],
                "watchdog": {"alerts": [], "rules_active": []},
                "phy": {"last_rssi": -62, "vals": [-62, -63]},
                "ring": [],
                "ha_ts": now - 5,
            }
            page.evaluate(
                """(m) => {
                    window.M = m;
                    window.HISTS = {};
                    window.OCC = {"2.4G": 2, "SUB5": 2, "5G": 2};
                    window.PRES = 6;
                    window.WATCH = {};
                    window.INS = {contacts: {}, arrivals: [], approaching: [], receding: []};
                    window.lastMsg = Date.now();
                    window.IS_CACHED = false;
                    if (typeof resetHudScopeHistory === 'function') resetHudScopeHistory();
                    if (typeof hudWfClear === 'function') hudWfClear();
                    window.render();
                    window.hudScopeLoop();
                }""",
                payload,
            )
            # Wait for drawOpRig's bio update to reflect the 2 valid-signal contacts
            page.wait_for_function(
                "() => { var s = document.getElementById('opState'); return s && s.textContent === 'TRACKING 2'; }",
                timeout=5000,
            )

            res = page.evaluate(
                """() => {
                    var rows = document.querySelectorAll('#cb .row');
                    var noReadCount = 0;
                    var zeroBarCount = 0;
                    for (var i = 0; i < rows.length; i++) {
                        var sv = rows[i].querySelector('.sigv');
                        var sf = rows[i].querySelector('.sigfill');
                        if (sv && sv.textContent === 'NO READ') {
                            noReadCount++;
                            if (sf && sf.style.width === '0%') zeroBarCount++;
                        }
                    }
                    return {
                        rowCount: rows.length,
                        noReadCount: noReadCount,
                        zeroBarCount: zeroBarCount,
                        peaks: (window.HUD_PEAKS || []).map(function(p) {
                            return { id: p.c.id, sig: p.sig };
                        }),
                        scopeMeta: (document.getElementById('scopeMeta') || {}).textContent || '',
                        opPeak: (document.getElementById('opPeak') || {}).textContent || ''
                    };
                }"""
            )
            self.assertEqual(res["rowCount"], 6)
            self.assertEqual(res["noReadCount"], 4)
            self.assertEqual(res["zeroBarCount"], 4)
            self.assertEqual(
                res["peaks"],
                [
                    {"id": "STRONG_AP", "sig": -16},
                    {"id": "MID_AP", "sig": -62},
                ],
            )
            self.assertIn("2 ACTIVE CARRIERS", res["scopeMeta"])
            self.assertIn("PEAK -16 dBm", res["scopeMeta"])
            self.assertEqual(res["opPeak"], "-16 dBm")
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")

            if os.environ.get("CAPTURE_MIXED_SCREENSHOT"):
                page.screenshot(path=os.environ["CAPTURE_MIXED_SCREENSHOT"])
        finally:
            ctx.close()

    def test_simless_lte_only_fixture_reports_floor_and_empty_peaks(self):
        ctx, page, errors = self._open_hud()
        try:
            now = time.time()
            payload = {
                "state": {
                    "lte": "MODEM_LOG_NO_SIM",
                    "wifi": "STANDBY",
                    "ble": "STANDBY",
                    "gnss": "STANDBY",
                    "rtl_sdr": "STANDBY",
                    "lte_diag_bytes": 0,
                    "wifi_networks": 0,
                    "lte_cells": [
                        {"pci": 211, "earfcn": 600, "rsrp": None, "t": now - 2, "src": "modem"},
                        {"pci": 212, "earfcn": 900, "rsrp": None, "t": now - 4, "src": "modem"},
                    ],
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
                },
                "wifi": [],
                "watchdog": {"alerts": [], "rules_active": []},
                "phy": {"last_rssi": None, "vals": []},
                "ring": [],
                "ha_ts": now - 5,
            }
            page.evaluate(
                """(m) => {
                    window.M = m;
                    window.HISTS = {};
                    window.OCC = {"2.4G": 0, "SUB5": 2, "5G": 0};
                    window.PRES = 2;
                    window.WATCH = {};
                    window.INS = {contacts: {}, arrivals: [], approaching: [], receding: []};
                    window.lastMsg = Date.now();
                    window.IS_CACHED = false;
                    if (typeof resetHudScopeHistory === 'function') resetHudScopeHistory();
                    if (typeof hudWfClear === 'function') hudWfClear();
                    window.render();
                    window.hudScopeLoop();
                }""",
                payload,
            )
            page.wait_for_function(
                "() => { var s = document.getElementById('opState'); var p = document.getElementById('opPeak'); return s && s.textContent === 'STANDBY' && p && p.textContent === '-- dBm'; }",
                timeout=5000,
            )

            res = page.evaluate(
                """() => {
                    var rows = document.querySelectorAll('#cb .row');
                    var noReadCount = 0;
                    for (var i = 0; i < rows.length; i++) {
                        var sv = rows[i].querySelector('.sigv');
                        if (sv && sv.textContent === 'NO READ') noReadCount++;
                    }
                    var maxCur = 0;
                    for (var j = 0; j < window.HUD_CUR.length; j++) {
                        if (window.HUD_CUR[j] > maxCur) maxCur = window.HUD_CUR[j];
                    }
                    return {
                        rowCount: rows.length,
                        noReadCount: noReadCount,
                        peaksLen: (window.HUD_PEAKS || []).length,
                        maxCur: maxCur,
                        scopeMeta: (document.getElementById('scopeMeta') || {}).textContent || '',
                        opPeak: (document.getElementById('opPeak') || {}).textContent || ''
                    };
                }"""
            )
            self.assertEqual(res["rowCount"], 2)
            self.assertEqual(res["noReadCount"], 2)
            self.assertEqual(res["peaksLen"], 0)
            self.assertLessEqual(res["maxCur"], 4.0)
            self.assertIn("0 ACTIVE CARRIERS", res["scopeMeta"])
            self.assertIn("PEAK FLOOR", res["scopeMeta"])
            self.assertEqual(res["opPeak"], "-- dBm")
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")

            if os.environ.get("CAPTURE_SIMLESS_SCREENSHOT"):
                page.screenshot(path=os.environ["CAPTURE_SIMLESS_SCREENSHOT"])
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
