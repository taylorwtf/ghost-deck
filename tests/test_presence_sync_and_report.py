#!/usr/bin/env python3
"""Playwright and static ES5 regression tests for presence sync, note save, cached age offset, and Shift Report."""

import http.server
import json
import os
import re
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


def _sample_stage2():
    now = time.time()
    return {
        "state": {
            "lte": "DIAG_LIVE_VIA_USB",
            "wifi": "SCANNING",
            "ble": "STANDBY",
            "gnss": "STANDBY",
            "rtl_sdr": "STANDBY",
            "lte_diag_bytes": 512000,
            "wifi_networks": 2,
            "lte_cells": [],
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        },
        "watchdog": {"alerts": [], "rules_active": ["NEW_BSSID"]},
        "wifi": [
            {
                "bssid": "aa:bb:cc:dd:ee:01",
                "ssid": "CORP_AP_01",
                "mhz": 2437,
                "chan": 6,
                "rssi": -54,
                "cipher": "WPA2",
                "first": now - 1200,
                "last": now - 5,
            },
            {
                "bssid": "aa:bb:cc:dd:ee:02",
                "ssid": "GUEST_5G",
                "mhz": 5180,
                "chan": 36,
                "rssi": -66,
                "cipher": "WPA2",
                "first": now - 900,
                "last": now - 10,
            },
        ],
        "phy": {"last_rssi": -72, "vals": [-74, -73, -72, -71]},
        "ring": [{"name": "ring_0.dlf", "size": 1048576}],
        "ha_ts": now - 10,
        "cells_n": 0,
        "gnss_n": 0,
    }


def _make_insights(now_ts, contacts, arrivals=None, approaching=None, receding=None):
    return {
        "now": now_ts,
        "contacts": contacts,
        "arrivals": arrivals or [],
        "approaching": approaching or [],
        "receding": receding or [],
    }


class TestPresenceSyncAndShiftReport(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = _ReusableTCPServer(("127.0.0.1", 0), _QuietHandler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )

    @classmethod
    def tearDownClass(cls):
        try:
            cls.browser.close()
        finally:
            cls.pw.stop()
            cls.httpd.shutdown()
            cls.httpd.server_close()

    def _new_page(self, handlers=None):
        handlers = handlers or {}
        context = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))

        page.add_init_script(
            """
            window.WebSocket = function() {
                this.readyState = 1;
                this.close = function() {};
                this.send = function() {};
            };
            """
        )

        def handle_api(route):
            url = route.request.url
            for path, fn in handlers.items():
                if path in url:
                    result = fn(route.request)
                    if result is None:
                        route.abort("failed")
                        return
                    status, body = result
                    route.fulfill(
                        status=status,
                        content_type="application/json",
                        body=body if isinstance(body, str) else json.dumps(body),
                    )
                    return

            if "/api/stage2" in url:
                body = _sample_stage2()
            elif "/api/insights" in url:
                body = _make_insights(time.time(), {})
            elif "/api/meta" in url:
                body = {"watch": [], "occ": {"2.4G": 2}, "presence_1h": 2}
            elif "/api/hists" in url or "/api/hist" in url:
                body = {}
            elif "/api/estate" in url:
                body = {
                    "battery_pct": 85,
                    "usb_online": "1",
                    "daemons_up": 4,
                    "daemons_total": 4,
                    "rfdb_bytes": 10485760,
                    "alerts_n": 0,
                }
            else:
                body = {}
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(body),
            )

        page.route("**/api/**", handle_api)
        page.goto(
            f"http://127.0.0.1:{self.port}/index.html", wait_until="domcontentloaded"
        )
        page.evaluate(
            "var b=document.getElementById('bootz'); if(b) b.style.display='none';"
        )
        return context, page, page_errors

    def test_strict_es5_syntax_in_modified_functions(self):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html = fh.read()

        patterns = {
            "insAge": r"function insAge\(sec\)\{[\s\S]*?\nfunction ago\(",
            "refreshStaleEndpoints": r"function refreshStaleEndpoints\(v\)\{[\s\S]*?\nfunction setView\(",
            "setView": r"function setView\(v\)\{[\s\S]*?\nfunction connect\(",
            "narr": r"function narr\(\)\{[\s\S]*?\nfunction fXlbl\(",
            "drawPresLedger": r"function drawPresLedger\(\)\{[\s\S]*?\n\}",
            "openDrawer": r"function openDrawer\(skey\)\{[\s\S]*?\nfunction drawDW\(",
            "dwNB": r'\$\("dwNB"\)\.onclick=function\(\)\{[\s\S]*?\nvar PCMD=',
            "loadPres": r"function loadPres\(\)\{[\s\S]*?\n// ================= W4",
            "openReport": r"function openReport\(\)\{[\s\S]*?\n\$\(\"repX\"\)\.onclick=",
        }

        es6_patterns = [
            (r"\blet\s+[A-Za-z_$]", "let"),
            (r"\bconst\s+[A-Za-z_$]", "const"),
            (r"=>", "arrow function"),
            (r"\basync\s+function\b", "async"),
            (r"\bawait\b", "await"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
            (r"\bclass\s+[A-Za-z_$]", "class"),
        ]

        for name, pat in patterns.items():
            m = re.search(pat, html)
            self.assertIsNotNone(m, f"Could not locate {name} in deck/index.html")
            snippet = m.group(0)
            for es6_pat, label in es6_patterns:
                self.assertIsNone(
                    re.search(es6_pat, snippet),
                    f"Found non-ES5 {label} in {name}: {snippet}",
                )

        # Also verify the full inline script parses cleanly in Node
        import tempfile

        scripts = re.findall(r"<script[^>]*>([\s\S]*?)</script>", html)
        self.assertGreater(len(scripts), 0)
        for idx, script in enumerate(scripts):
            if not script.strip():
                continue
            with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tf:
                tf.write(script)
                tf_path = tf.name
            try:
                proc = subprocess.run(
                    ["node", "--check", tf_path],
                    capture_output=True,
                    text=True,
                )
            finally:
                os.unlink(tf_path)
            self.assertEqual(
                proc.returncode,
                0,
                f"Script block {idx} failed syntax check: {proc.stderr}",
            )

    def test_note_save_validates_errors_and_refreshes_on_success(self):
        state = {
            "note": "Initial Note",
            "label": "CORP_AP_01",
            "labeled": False,
            "action_mode": "http500",
            "insights_calls": 0,
        }

        def insights_handler(_req):
            state["insights_calls"] += 1
            return (
                200,
                _make_insights(
                    time.time(),
                    {
                        "w:aa:bb:cc:dd:ee:01": {
                            "n": 18,
                            "slope": 1.2,
                            "dwell_h": 1.5,
                            "close": -54,
                            "close_ago": 10,
                            "last_ago": 10,
                            "label": state["label"],
                            "note": state["note"],
                            "labeled": state["labeled"],
                        }
                    },
                    arrivals=["w:aa:bb:cc:dd:ee:01"],
                ),
            )

        def contact_handler(_req):
            return (
                200,
                {
                    "key": "w:aa:bb:cc:dd:ee:01",
                    "facts": {"ssid": "CORP_AP_01", "bssid": "aa:bb:cc:dd:ee:01", "rssi": -54},
                    "note": state["note"],
                    "watch": False,
                    "active_days_7d": 2,
                    "hist": [],
                },
            )

        def action_handler(req):
            mode = state["action_mode"]
            if mode == "http500":
                return (500, {"ok": False, "err": "db locked"})
            if mode == "ok_false":
                return (200, {"ok": False, "err": "unauthorized"})
            if mode == "network_err":
                return None
            payload = json.loads(req.post_data or "{}")
            state["note"] = payload.get("txt", "")
            state["label"] = state["note"] or "CORP_AP_01"
            state["labeled"] = bool(state["note"].strip())
            return (200, {"ok": True})

        context, page, page_errors = self._new_page(
            {
                "/api/insights": insights_handler,
                "/api/contact": contact_handler,
                "/api/action": action_handler,
            }
        )
        try:
            page.evaluate("setView('pres'); fetchINS();")
            page.wait_for_function("() => INS && INS.contacts && INS.contacts['w:aa:bb:cc:dd:ee:01']")
            page.evaluate("openDrawer('w:aa:bb:cc:dd:ee:01');")
            page.wait_for_function("() => DW && DW.key === 'w:aa:bb:cc:dd:ee:01'")

            # 1. Mocked HTTP 500
            ins_before = state["insights_calls"]
            page.fill("#dwN", "Front Gate")
            page.click("#dwNB")
            page.wait_for_function("() => document.getElementById('toast').textContent.indexOf('error') >= 0")
            toast_500 = page.text_content("#toast")
            dw_note_500 = page.evaluate("DW.note")
            self.assertNotEqual(toast_500, "note saved")
            self.assertIn("db locked", toast_500)
            self.assertEqual(dw_note_500, "Initial Note")
            self.assertEqual(state["insights_calls"], ins_before)

            # 2. Mocked {ok: false}
            state["action_mode"] = "ok_false"
            page.evaluate("document.getElementById('toast').textContent = '';")
            page.click("#dwNB")
            page.wait_for_function("() => document.getElementById('toast').textContent.indexOf('unauthorized') >= 0")
            toast_false = page.text_content("#toast")
            dw_note_false = page.evaluate("DW.note")
            self.assertNotEqual(toast_false, "note saved")
            self.assertEqual(dw_note_false, "Initial Note")
            self.assertEqual(state["insights_calls"], ins_before)

            # 3. Network failure
            state["action_mode"] = "network_err"
            page.evaluate("document.getElementById('toast').textContent = '';")
            page.click("#dwNB")
            page.wait_for_function("() => document.getElementById('toast').textContent.indexOf('note error') >= 0")
            self.assertEqual(page.evaluate("DW.note"), "Initial Note")
            self.assertEqual(state["insights_calls"], ins_before)

            # 4. Success {ok: true}
            state["action_mode"] = "ok_true"
            page.evaluate("document.getElementById('toast').textContent = '';")
            page.click("#dwNB")
            page.wait_for_function("() => document.getElementById('toast').textContent === 'note saved'")
            page.wait_for_function(
                "() => document.getElementById('presLedger').innerHTML.indexOf('Front Gate') >= 0"
            )
            self.assertEqual(page.evaluate("DW.note"), "Front Gate")
            self.assertGreater(state["insights_calls"], ins_before)
            self.assertIn("Front Gate", page.inner_html("#presNow"))
            self.assertIn("Front Gate", page.inner_html("#presGrid"))
            self.assertIn("Front Gate", page.inner_html("#presLedger"))
            self.assertIn("Front Gate", page.inner_html("#narr"))
            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_presence_cards_and_ledger_stay_in_sync_on_tab_switch(self):
        phase = {"step": 1}

        def insights_handler(_req):
            now = time.time()
            if phase["step"] == 1:
                contacts = {
                    "w:aa:bb:cc:dd:ee:01": {
                        "n": 10,
                        "slope": 0.0,
                        "dwell_h": 1.0,
                        "close": -55,
                        "close_ago": 5,
                        "last_ago": 5,
                        "label": "AP_ONE",
                        "labeled": False,
                    }
                }
            else:
                contacts = {
                    "w:aa:bb:cc:dd:ee:01": {
                        "n": 12,
                        "slope": 0.0,
                        "dwell_h": 1.0,
                        "close": -55,
                        "close_ago": 5,
                        "last_ago": 5,
                        "label": "AP_ONE",
                        "labeled": False,
                    },
                    "w:aa:bb:cc:dd:ee:02": {
                        "n": 8,
                        "slope": 0.5,
                        "dwell_h": 0.5,
                        "close": -62,
                        "close_ago": 8,
                        "last_ago": 8,
                        "label": "AP_TWO",
                        "labeled": True,
                    },
                }
            return (200, _make_insights(now, contacts))

        context, page, page_errors = self._new_page({"/api/insights": insights_handler})
        try:
            # Visit Presence first (1 contact here now)
            page.evaluate("setView('pres'); fetchINS();")
            page.wait_for_function("() => document.getElementById('presCount').textContent.indexOf('1 here now') === 0")
            self.assertIn("HERE NOW <b>1</b>", page.inner_html("#presLedger"))

            # Switch to HUD, refresh INS with 2 contacts, then switch back to Presence within 60s
            phase["step"] = 2
            page.evaluate("setView('hud'); fetchINS();")
            page.wait_for_function("() => INS && Object.keys(INS.contacts).length === 2")
            page.evaluate("setView('pres');")

            pres_count = page.text_content("#presCount")
            ledger_html = page.inner_html("#presLedger")
            self.assertTrue(pres_count.startswith("2 here now"), f"Unexpected presCount: {pres_count}")
            self.assertIn("HERE NOW <b>2</b>", ledger_html)
            self.assertIn("AP_TWO", ledger_html)
            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_cached_ins_ages_forward_and_clamps_negative_skew(self):
        def contact_handler(_req):
            return (
                200,
                {
                    "key": "w:aa:bb:cc:dd:ee:01",
                    "facts": {"ssid": "CACHED_AP", "bssid": "aa:bb:cc:dd:ee:01", "rssi": -58},
                    "note": "",
                    "watch": False,
                    "active_days_7d": 1,
                    "hist": [],
                },
            )

        context, page, page_errors = self._new_page(
            {
                "/api/contact": contact_handler,
                "/api/insights": lambda _req: None,
            }
        )
        try:
            # Restore a cached INS payload from localStorage["deck_swr_v1"] with INS.now 200s in the past
            stale_now = time.time() - 200
            payload = {
                "ts": int(stale_now * 1000),
                "M": _sample_stage2(),
                "OCC": {"2.4G": 1},
                "PRES": 1,
                "WATCH": {},
                "INS": _make_insights(
                    stale_now,
                    {
                        "w:aa:bb:cc:dd:ee:01": {
                            "n": 15,
                            "slope": 0.1,
                            "dwell_h": 1.0,
                            "close": -58,
                            "close_ago": 10,
                            "last_ago": 10,
                            "label": "CACHED_AP",
                            "labeled": False,
                        }
                    },
                ),
            }
            page.evaluate(
                """
                (p) => {
                    localStorage.clear();
                    localStorage.setItem("deck_swr_v1", JSON.stringify(p));
                    INS = null;
                    loadCache();
                    setView("pres");
                    narr();
                    openReport();
                }
                """,
                payload,
            )

            # Effective last_ago is ~210s (> 120s), so contact must NOT be HERE NOW
            pres_count = page.text_content("#presCount")
            ledger_html = page.inner_html("#presLedger")
            grid_html = page.inner_html("#presGrid")
            rep_text = page.text_content("#repB")
            self.assertTrue(pres_count.startswith("0 here now"), f"Expected 0 here now, got: {pres_count}")
            self.assertIn("HERE NOW <b>0</b>", ledger_html)
            self.assertNotIn(">HERE ", grid_html)
            self.assertIn("here now: 0", rep_text)

            # openDrawer() CLOSEST should reflect ~210s (~4m ago), not 10s ago
            page.evaluate("openDrawer('w:aa:bb:cc:dd:ee:01');")
            page.wait_for_function("() => DW && DW.key === 'w:aa:bb:cc:dd:ee:01'")
            drawer_text = page.text_content("#dwB")
            self.assertIn("CLOSEST", drawer_text)
            self.assertNotIn("10s ago", drawer_text)
            self.assertRegex(drawer_text, r"-58 dBm \((3m|4m) ago\)")

            # Negative clock skew (INS.now in the future) must clamp offset to 0
            skew_age = page.evaluate(
                """
                () => {
                    INS = { now: Date.now() / 1000 + 300, contacts: {} };
                    return insAge(15);
                }
                """
            )
            self.assertEqual(skew_age, 15)
            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_shift_report_reads_global_watch_with_labels_and_empty_none(self):
        context, page, page_errors = self._new_page()
        try:
            # 1. Populated global WATCH with one labeled contact and one unknown key
            rep_populated = page.evaluate(
                """
                () => {
                    INS = {
                        now: Date.now() / 1000,
                        contacts: {
                            "w:aa:bb:cc:dd:ee:01": {
                                label: "Front Gate",
                                last_ago: 15,
                                close: -54,
                                slope: 0.2,
                                dwell_h: 1.0
                            }
                        },
                        arrivals: [],
                        approaching: [],
                        receding: []
                    };
                    WATCH = {
                        "w:aa:bb:cc:dd:ee:01": 1,
                        "b:11:22:33:44:55:66": 1
                    };
                    openReport();
                    return document.getElementById("repB").textContent;
                }
                """
            )
            self.assertIn("WATCHED: Front Gate, b:11:22:33:44:55:66", rep_populated)

            # 2. Empty global WATCH -> WATCHED: none
            rep_empty = page.evaluate(
                """
                () => {
                    WATCH = {};
                    openReport();
                    return document.getElementById("repB").textContent;
                }
                """
            )
            self.assertIn("WATCHED: none", rep_empty)
            self.assertEqual(page_errors, [])
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main()
