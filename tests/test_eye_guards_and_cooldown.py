"""Regression tests for EYE interruptibility guards, SLEEP pause/resume, recency window, and cooldown."""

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
    _QuietHandler,
    _install_api_stubs,
)

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX_HTML = os.path.join(REPO_ROOT, "deck", "index.html")


def _read_index_html():
    with open(INDEX_HTML, "r", encoding="utf-8") as fh:
        return fh.read()


class TestEyeEs5Compliance(unittest.TestCase):
    def test_inline_scripts_parse_as_strict_es5_with_acorn(self):
        acorn_bin = shutil.which("acorn") or "/opt/npm-tools/node_modules/.bin/acorn"
        if not os.path.exists(acorn_bin):
            self.skipTest("acorn is not installed")
        html = _read_index_html()
        scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, re.S)
        self.assertGreater(len(scripts), 0, "Expected inline <script> block in deck/index.html")
        for idx, script in enumerate(scripts):
            proc = subprocess.run(
                [acorn_bin, "--ecma5", "--silent"],
                input=script,
                text=True,
                capture_output=True,
                timeout=20,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"Inline script #{idx} failed acorn --ecma5:\n{proc.stderr}",
            )


@unittest.skipIf(sync_playwright is None, "playwright not installed")
class TestEyeGuardsSleepAndCooldownBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        handler = functools.partial(_QuietHandler, directory=DECK_DIR)
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.port}/index.html"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def _open_deck(self, browser, dismiss_boot=True):
        ctx = browser.new_context(viewport={"width": 1280, "height": 800})
        page = ctx.new_page()
        contact_fetches = []

        _install_api_stubs(page)

        def handle_contact_and_hists(route):
            url = route.request.url
            if "/api/contact" in url:
                contact_fetches.append(url)
                m = re.search(r"[?&]key=([^&]+)", url)
                raw_key = m.group(1) if m else "w:aa:bb:cc:dd:ee:01"
                key = raw_key.replace("%3A", ":").replace("%3a", ":")
                now_s = int(time.time())
                body = json.dumps(
                    {
                        "key": key,
                        "facts": {
                            "ssid": "CORP-AP-01" if key.endswith("01") else "LAB-5G",
                            "bssid": key[2:] if key.startswith("w:") else key,
                            "mhz": 2437 if key.endswith("01") else 5180,
                            "chan": 6 if key.endswith("01") else 36,
                            "rssi": -50,
                            "first": now_s - 600,
                            "last": now_s - 2,
                        },
                        "hist": [
                            [now_s - 90, -72],
                            [now_s - 60, -64],
                            [now_s - 30, -56],
                            [now_s - 5, -50],
                        ],
                        "note": "",
                        "watch": False,
                        "active_days_7d": 2,
                    }
                )
                route.fulfill(status=200, content_type="application/json", body=body)
                return
            route.fallback()

        page.route("**/api/contact**", handle_contact_and_hists)
        page.goto(self.base_url, wait_until="domcontentloaded")
        page.wait_for_function("() => typeof eyeTick === 'function' && typeof applyScene === 'function'")

        if dismiss_boot:
            page.evaluate(
                """() => {
                    var bz = document.getElementById('bootz');
                    if (bz && bz.parentNode) bz.parentNode.removeChild(bz);
                }"""
            )
        return ctx, page, contact_fetches

    def _seed_contacts_and_hists(self, page, hists_payload):
        page.evaluate(
            """(hists) => {
                var nowS = Math.floor(Date.now() / 1000);
                M = M || { state: {}, watchdog: {} };
                M.wifi = [
                    { bssid: 'aa:bb:cc:dd:ee:01', ssid: 'CORP-AP-01', rssi: -50, mhz: 2437, last: nowS },
                    { bssid: 'aa:bb:cc:dd:ee:02', ssid: 'LAB-5G', rssi: -58, mhz: 5180, last: nowS }
                ];
                HISTS = hists;
                EYE_COOLDOWN = {};
            }""",
            hists_payload,
        )

    def test_eye_blocked_on_boot_sleep_and_all_overlays(self):
        now_s = int(time.time())
        recent_volatile = {
            "w:aa:bb:cc:dd:ee:01": [
                [now_s - 120, -76],
                [now_s - 90, -68],
                [now_s - 60, -58],
                [now_s - 15, -52],
            ]
        }

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                # 1. Cold-boot splash (#bootz mounted and not morphing)
                ctx, page, fetches = self._open_deck(browser, dismiss_boot=False)
                self._seed_contacts_and_hists(page, recent_volatile)
                page.evaluate("() => { EYE = true; EYE_PAUSED = false; eyeTick(); }")
                page.wait_for_timeout(150)
                self.assertEqual(len(fetches), 0, "eyeTick fetched /api/contact while #bootz was mounted")
                self.assertNotEqual(
                    page.evaluate("() => getComputedStyle(document.getElementById('drawer')).display"),
                    "block",
                    "#drawer opened while #bootz was mounted",
                )

                # Remove #bootz for modal and SLEEP checks
                page.evaluate(
                    "() => { var bz = document.getElementById('bootz'); if (bz && bz.parentNode) bz.parentNode.removeChild(bz); }"
                )

                # 2. Blocking overlays: #rep, #pal, #opDrawer, #deckAuthOverlay, #tmrail
                overlay_cases = [
                    ("#rep", "document.getElementById('rep').style.display = 'block'", "document.getElementById('rep').style.display = 'none'"),
                    ("#pal", "document.getElementById('pal').style.display = 'block'", "document.getElementById('pal').style.display = 'none'"),
                    ("#opDrawer", "document.getElementById('opDrawer').style.display = 'block'", "document.getElementById('opDrawer').style.display = 'none'"),
                    ("#deckAuthOverlay", "showDeckAuthPrompt('test')", "var o = document.getElementById('deckAuthOverlay'); if (o && o.parentNode) o.parentNode.removeChild(o);"),
                    ("#tmrail", "tmOpen()", "tmClose(false)"),
                ]
                for label, show_js, hide_js in overlay_cases:
                    fetches.clear()
                    page.evaluate(f"() => {{ {show_js}; eyeTick(); }}")
                    page.wait_for_timeout(120)
                    self.assertEqual(len(fetches), 0, f"eyeTick fetched /api/contact while {label} was open")
                    self.assertNotEqual(
                        page.evaluate("() => document.getElementById('drawer').style.display"),
                        "block",
                        f"#drawer opened while {label} was open",
                    )
                    page.evaluate(f"() => {{ {hide_js}; }}")

                # 3. SLEEP mode
                fetches.clear()
                page.evaluate("() => { applyScene('sleep'); eyeTick(); }")
                page.wait_for_timeout(120)
                self.assertEqual(len(fetches), 0, "eyeTick fetched /api/contact during SLEEP")
                self.assertEqual(
                    page.evaluate("() => document.getElementById('eyeBtn').textContent"),
                    "EYE PAUSED",
                )
                ctx.close()
            finally:
                browser.close()

    def test_sleep_pauses_eye_closes_eye_drawer_and_resumes_on_patrol_or_hunt(self):
        now_s = int(time.time())
        recent_volatile = {
            "w:aa:bb:cc:dd:ee:01": [
                [now_s - 100, -78],
                [now_s - 70, -68],
                [now_s - 40, -56],
                [now_s - 10, -50],
            ]
        }

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                ctx, page, fetches = self._open_deck(browser, dismiss_boot=True)
                self._seed_contacts_and_hists(page, recent_volatile)

                # Enable EYE via button click in patrol
                page.click("#eyeBtn")
                self.assertEqual(page.evaluate("() => document.getElementById('eyeBtn').textContent"), "EYE ON")
                self.assertTrue(page.evaluate("() => EYE && !EYE_PAUSED"))

                # Trigger EYE to open #drawer
                page.evaluate("() => eyeTick()")
                page.wait_for_function("() => document.getElementById('drawer').style.display === 'block'")
                self.assertEqual(page.evaluate("() => DRAWK"), "w:aa:bb:cc:dd:ee:01")
                self.assertTrue(page.evaluate("() => DRAW_OPENED_BY_EYE"))

                # Enter SLEEP -> pauses EYE, updates #eyeBtn, closes EYE-opened #drawer
                page.evaluate("() => applyScene('sleep')")
                self.assertEqual(page.evaluate("() => document.getElementById('eyeBtn').textContent"), "EYE PAUSED")
                self.assertTrue(page.evaluate("() => EYE && EYE_PAUSED"))
                self.assertEqual(page.evaluate("() => document.getElementById('drawer').style.display"), "none")

                # Manual open during SLEEP still works and is not closed by SLEEP
                page.evaluate("() => openDrawer('w:aa:bb:cc:dd:ee:01')")
                page.wait_for_function("() => document.getElementById('drawer').style.display === 'block'")
                self.assertFalse(page.evaluate("() => DRAW_OPENED_BY_EYE"))
                page.evaluate("() => applyScene('sleep')")
                self.assertEqual(
                    page.evaluate("() => document.getElementById('drawer').style.display"),
                    "block",
                    "Manually opened #drawer should stay open when entering SLEEP",
                )
                page.evaluate("() => closeDrawer()")

                # Switch SLEEP -> PATROL resumes EYE automatically
                page.evaluate("() => applyScene('patrol')")
                self.assertEqual(page.evaluate("() => document.getElementById('eyeBtn').textContent"), "EYE ON")
                self.assertTrue(page.evaluate("() => EYE && !EYE_PAUSED"))

                # Switch PATROL -> SLEEP -> HUNT also resumes EYE automatically
                page.evaluate("() => applyScene('sleep')")
                self.assertEqual(page.evaluate("() => document.getElementById('eyeBtn').textContent"), "EYE PAUSED")
                page.evaluate("() => applyScene('hunt')")
                self.assertEqual(page.evaluate("() => document.getElementById('eyeBtn').textContent"), "EYE ON")
                self.assertTrue(page.evaluate("() => EYE && !EYE_PAUSED"))

                # If operator manually turns EYE off during SLEEP, resuming PATROL keeps EYE off
                page.evaluate("() => applyScene('sleep')")
                page.click("#eyeBtn")
                self.assertEqual(page.evaluate("() => document.getElementById('eyeBtn').textContent"), "EYE")
                self.assertFalse(page.evaluate("() => EYE"))
                page.evaluate("() => applyScene('patrol')")
                self.assertEqual(page.evaluate("() => document.getElementById('eyeBtn').textContent"), "EYE")
                self.assertFalse(page.evaluate("() => EYE"))

                # hydrateSavedScene with saved "sleep" pauses EYE if enabled
                page.evaluate(
                    """() => {
                        EYE = true;
                        EYE_PAUSED = false;
                        localStorage.setItem('deck_scene', 'sleep');
                        _sceneHydrated = false;
                        hydrateSavedScene();
                    }"""
                )
                self.assertEqual(page.evaluate("() => SCENE"), "sleep")
                self.assertTrue(page.evaluate("() => EYE && EYE_PAUSED"))
                self.assertEqual(page.evaluate("() => document.getElementById('eyeBtn').textContent"), "EYE PAUSED")
                ctx.close()
            finally:
                browser.close()

    def test_cooldown_prevents_immediate_reopen_and_recency_window_ignores_stale_spread(self):
        now_s = int(time.time())
        hists_two = {
            "w:aa:bb:cc:dd:ee:01": [
                [now_s - 100, -82],
                [now_s - 70, -70],
                [now_s - 40, -58],
                [now_s - 10, -50],
            ],
            "w:aa:bb:cc:dd:ee:02": [
                [now_s - 100, -74],
                [now_s - 70, -68],
                [now_s - 40, -62],
                [now_s - 10, -58],
            ],
        }

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                ctx, page, fetches = self._open_deck(browser, dismiss_boot=True)
                self._seed_contacts_and_hists(page, hists_two)

                page.click("#eyeBtn")
                # First tick opens strongest spread contact (01, spread 32 dB)
                page.evaluate("() => eyeTick()")
                page.wait_for_function("() => document.getElementById('drawer').style.display === 'block'")
                self.assertEqual(page.evaluate("() => DRAWK"), "w:aa:bb:cc:dd:ee:01")

                # Operator closes drawer -> 01 enters cooldown; next tick must pick 02, NOT 01
                page.click("#dwX")
                self.assertEqual(page.evaluate("() => document.getElementById('drawer').style.display"), "none")
                page.evaluate("() => eyeTick()")
                page.wait_for_function("() => document.getElementById('drawer').style.display === 'block'")
                self.assertEqual(
                    page.evaluate("() => DRAWK"),
                    "w:aa:bb:cc:dd:ee:02",
                    "eyeTick should skip cooled-down 01 and evaluate 02 instead",
                )

                # Close 02 as well -> both on cooldown -> next tick does nothing (0 fetches)
                page.click("#dwX")
                fetches.clear()
                page.evaluate("() => eyeTick()")
                page.wait_for_timeout(150)
                self.assertEqual(len(fetches), 0, "eyeTick reopened a contact while on cooldown")
                self.assertEqual(page.evaluate("() => document.getElementById('drawer').style.display"), "none")

                # Manual open on cooled-down contact still works
                page.evaluate("() => openDrawer('w:aa:bb:cc:dd:ee:01')")
                page.wait_for_function("() => document.getElementById('drawer').style.display === 'block'")
                self.assertEqual(page.evaluate("() => DRAWK"), "w:aa:bb:cc:dd:ee:01")
                page.click("#dwX")

                # Stale spread outside 5-minute rolling window must NOT trigger eyeTick
                stale_hists = {
                    "w:aa:bb:cc:dd:ee:01": [
                        [now_s - 1800, -90],
                        [now_s - 1500, -45],
                        [now_s - 1200, -88],
                        [now_s - 900, -48],
                        [now_s - 60, -60],
                        [now_s - 40, -61],
                        [now_s - 20, -60],
                        [now_s - 5, -62],
                    ]
                }
                self._seed_contacts_and_hists(page, stale_hists)
                fetches.clear()
                page.evaluate("() => eyeTick()")
                page.wait_for_timeout(150)
                self.assertEqual(
                    len(fetches),
                    0,
                    "eyeTick triggered on RSSI spread that occurred outside the rolling recency window",
                )
                self.assertEqual(page.evaluate("() => document.getElementById('drawer').style.display"), "none")
                ctx.close()
            finally:
                browser.close()

    def test_cooldown_normalizes_lte_and_mixed_case_wifi_keys(self):
        now_s = int(time.time())
        volatile_hists = {
            "c:123": [
                [now_s - 100, -108],
                [now_s - 70, -96],
                [now_s - 40, -84],
                [now_s - 10, -76],
            ],
            "w:aa:bb:cc:dd:ee:01": [
                [now_s - 100, -82],
                [now_s - 70, -70],
                [now_s - 40, -58],
                [now_s - 10, -50],
            ],
        }

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                ctx, page, fetches = self._open_deck(browser, dismiss_boot=True)
                page.evaluate(
                    """(hists) => {
                        var nowS = Math.floor(Date.now() / 1000);
                        M = M || { state: {}, watchdog: {} };
                        M.state = M.state || {};
                        M.state.lte_cells = [
                            { pci: 123, earfcn: 5110, rsrp: -76, t: nowS }
                        ];
                        M.wifi = [
                            { bssid: 'aa:bb:cc:dd:ee:01', ssid: 'CORP-AP-01', rssi: -50, mhz: 2437, last: nowS }
                        ];
                        HISTS = hists;
                        EYE_COOLDOWN = {};
                    }""",
                    volatile_hists,
                )

                page.click("#eyeBtn")

                # 1. Dismiss LTE contact opened with Spectrum Field raw key L:123:5110
                #    (mock /api/contact echoes raw key in d.key, exercising recordEyeCooldown normalization)
                page.evaluate("() => openDrawer('L:123:5110')")
                page.wait_for_function("() => document.getElementById('drawer').style.display === 'block'")
                page.click("#dwX")
                self.assertEqual(page.evaluate("() => document.getElementById('drawer').style.display"), "none")
                self.assertTrue(
                    page.evaluate("() => isEyeCoolingDown('c:123')"),
                    "Dismissing L:123:5110 must cool down canonical c:123",
                )
                self.assertTrue(
                    page.evaluate("() => isEyeCoolingDown('L:123:5110')"),
                    "isEyeCoolingDown must normalize L:123:5110 to c:123",
                )
                self.assertIn(
                    "c:123",
                    page.evaluate("() => Object.keys(EYE_COOLDOWN)"),
                    "EYE_COOLDOWN should store canonical c:123 key",
                )

                # 2. Dismiss Wi-Fi contact opened with uppercase BSSID w:AA:BB:CC:DD:EE:01
                page.evaluate("() => openDrawer('w:AA:BB:CC:DD:EE:01')")
                page.wait_for_function("() => document.getElementById('drawer').style.display === 'block'")
                page.click("#dwX")
                self.assertEqual(page.evaluate("() => document.getElementById('drawer').style.display"), "none")
                self.assertTrue(
                    page.evaluate("() => isEyeCoolingDown('w:aa:bb:cc:dd:ee:01')"),
                    "Dismissing w:AA:BB:CC:DD:EE:01 must cool down lowercase w:aa:bb:cc:dd:ee:01",
                )
                self.assertTrue(
                    page.evaluate("() => isEyeCoolingDown('w:AA:BB:CC:DD:EE:01')"),
                    "isEyeCoolingDown must normalize uppercase Wi-Fi BSSID",
                )

                # 3. eyeTick() polling canonical c:123 and lowercase w:aa:bb:cc:dd:ee:01 must NOT re-open either
                fetches.clear()
                page.evaluate("() => eyeTick()")
                page.wait_for_timeout(150)
                self.assertEqual(
                    len(fetches),
                    0,
                    "eyeTick re-opened dismissed L:123:5110 or w:AA:BB:CC:DD:EE:01 contact",
                )
                self.assertEqual(page.evaluate("() => document.getElementById('drawer').style.display"), "none")

                # 4. closeDrawer() prefers canonical DW.key over raw DRAWK when present
                pref_res = page.evaluate(
                    """() => {
                        EYE_COOLDOWN = {};
                        DRAWK = 'raw-alias';
                        DW = { key: 'c:42' };
                        document.getElementById('drawer').style.display = 'block';
                        closeDrawer();
                        return {
                            keys: Object.keys(EYE_COOLDOWN),
                            cooling: isEyeCoolingDown('c:42'),
                            rawCooling: isEyeCoolingDown('raw-alias')
                        };
                    }"""
                )
                self.assertEqual(pref_res["keys"], ["c:42"])
                self.assertTrue(pref_res["cooling"])
                self.assertFalse(pref_res["rawCooling"])

                # 5. Edge cases: empty/whitespace/non-string keys ignored; out-of-range PCI stays trimmed
                edge_res = page.evaluate(
                    """() => {
                        EYE_COOLDOWN = {};
                        recordEyeCooldown('');
                        recordEyeCooldown('   ');
                        recordEyeCooldown(null);
                        recordEyeCooldown(undefined);
                        recordEyeCooldown(123);
                        var emptyKeys = Object.keys(EYE_COOLDOWN).slice();
                        var emptyCooling = (
                            isEyeCoolingDown('') ||
                            isEyeCoolingDown('   ') ||
                            isEyeCoolingDown(null) ||
                            isEyeCoolingDown(undefined) ||
                            isEyeCoolingDown(123)
                        );
                        recordEyeCooldown(' L:999:5110 ');
                        return {
                            emptyKeys: emptyKeys,
                            emptyCooling: emptyCooling,
                            oorKeys: Object.keys(EYE_COOLDOWN),
                            oorSelf: isEyeCoolingDown('L:999:5110'),
                            oorCell: isEyeCoolingDown('c:999')
                        };
                    }"""
                )
                self.assertEqual(edge_res["emptyKeys"], [])
                self.assertFalse(edge_res["emptyCooling"])
                self.assertEqual(edge_res["oorKeys"], ["L:999:5110"])
                self.assertTrue(edge_res["oorSelf"])
                self.assertFalse(edge_res["oorCell"])
                ctx.close()
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
