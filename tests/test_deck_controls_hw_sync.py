#!/usr/bin/env python3
"""Tests for explicit Deck Controls parameter handling, live hardware telemetry sync,
strict do_action validation, selfpull failure reporting, and Chrome 56 ES5 compliance.
"""

import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
from http.server import ThreadingHTTPServer
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None


class TestBacklightTelemetryAndStrictActions(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_hw_sync_")
        self.token = "hw-sync-test-token-0123456789abcdef"
        self._orig = {
            "AUTH_TOKEN": deck_server.AUTH_TOKEN,
            "SENT": deck_server.SENT,
            "DECK_DIR": deck_server.DECK_DIR,
            "BACKLIGHT_BRIGHTNESS_PATH": deck_server.BACKLIGHT_BRIGHTNESS_PATH,
            "BACKLIGHT_MAX_BRIGHTNESS_PATH": deck_server.BACKLIGHT_MAX_BRIGHTNESS_PATH,
            "_TELEMETRY_SNAPSHOT": deck_server._TELEMETRY_SNAPSHOT,
        }
        deck_server.AUTH_TOKEN = self.token
        deck_server.SENT = self.tmpdir
        deck_server.DECK_DIR = self.tmpdir
        deck_server._TELEMETRY_SNAPSHOT = None

    def tearDown(self):
        for k, v in self._orig.items():
            setattr(deck_server, k, v)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_telemetry_includes_real_backlight_brightness_and_max_brightness(self):
        bright_path = os.path.join(self.tmpdir, "brightness")
        max_path = os.path.join(self.tmpdir, "max_brightness")
        with open(bright_path, "w", encoding="utf-8") as fh:
            fh.write("160\n")
        with open(max_path, "w", encoding="utf-8") as fh:
            fh.write("255\n")
        with open(os.path.join(self.tmpdir, "guard.state"), "w", encoding="utf-8") as fh:
            fh.write("off 80 1700000000\n")

        deck_server.BACKLIGHT_BRIGHTNESS_PATH = bright_path
        deck_server.BACKLIGHT_MAX_BRIGHTNESS_PATH = max_path

        orig_rd = deck_server.rd

        def _fake_rd(path, default=None):
            if path == "/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor":
                return "interactive"
            return orig_rd(path, default)

        with mock.patch.object(deck_server, "rd", side_effect=_fake_rd), \
             mock.patch.object(deck_server, "_collect_wifi_with_cached_fallback", return_value={}), \
             mock.patch.object(deck_server, "_collect_cached_ips", return_value=[]):
            snap = deck_server.collect_telemetry_once()

        self.assertEqual(snap["gov"], "interactive")
        self.assertEqual(snap["brightness"], 160)
        self.assertEqual(snap["max_brightness"], 255)
        self.assertEqual(snap["battery"]["guard"], "off")

        tel = deck_server.telemetry()
        self.assertEqual(tel["brightness"], 160)
        self.assertEqual(tel["max_brightness"], 255)
        self.assertEqual(tel["gov"], "interactive")
        self.assertEqual(tel["battery"]["guard"], "off")

    def test_telemetry_returns_none_when_backlight_sysfs_missing_or_corrupt(self):
        deck_server.BACKLIGHT_BRIGHTNESS_PATH = os.path.join(self.tmpdir, "missing_b")
        deck_server.BACKLIGHT_MAX_BRIGHTNESS_PATH = os.path.join(self.tmpdir, "missing_m")
        empty = deck_server._empty_telemetry_snapshot()
        self.assertIn("brightness", empty)
        self.assertIn("max_brightness", empty)
        self.assertIsNone(empty["brightness"])
        self.assertIsNone(empty["max_brightness"])

        with mock.patch.object(deck_server, "_collect_wifi_with_cached_fallback", return_value={}), \
             mock.patch.object(deck_server, "_collect_cached_ips", return_value=[]):
            snap = deck_server.collect_telemetry_once()
        self.assertIsNone(snap["brightness"])
        self.assertIsNone(snap["max_brightness"])

        corrupt = os.path.join(self.tmpdir, "corrupt_b")
        with open(corrupt, "w", encoding="utf-8") as fh:
            fh.write("not-a-number\n")
        deck_server.BACKLIGHT_BRIGHTNESS_PATH = corrupt
        with mock.patch.object(deck_server, "_collect_wifi_with_cached_fallback", return_value={}), \
             mock.patch.object(deck_server, "_collect_cached_ips", return_value=[]):
            snap2 = deck_server.collect_telemetry_once()
        self.assertIsNone(snap2["brightness"])

    def test_do_action_rejects_missing_or_invalid_values_with_err_string(self):
        # governor missing / empty / invalid
        for payload in (
            {"action": "governor"},
            {"action": "governor", "value": None},
            {"action": "governor", "value": ""},
            {"action": "governor", "value": "turbo"},
        ):
            res = deck_server.do_action(payload, auth_token=self.token)
            self.assertFalse(res["ok"], f"Expected failure for {payload}")
            self.assertIsInstance(res.get("err"), str)
            self.assertTrue(len(res["err"]) > 0)

        # brightness missing / None / invalid (must not silently default to 128)
        for payload in (
            {"action": "brightness"},
            {"action": "brightness", "value": None},
            {"action": "brightness", "value": True},
            {"action": "brightness", "value": "bright"},
        ):
            with mock.patch("builtins.open") as mock_open:
                res = deck_server.do_action(payload, auth_token=self.token)
            self.assertFalse(res["ok"], f"Expected failure for {payload}")
            self.assertIsInstance(res.get("err"), str)
            self.assertTrue(len(res["err"]) > 0)
            mock_open.assert_not_called()

        # guard_toggle missing / None / invalid (must not start or stop daemon)
        for payload in (
            {"action": "guard_toggle"},
            {"action": "guard_toggle", "value": None},
            {"action": "guard_toggle", "value": ""},
            {"action": "guard_toggle", "value": "toggle"},
            {"action": "guard_toggle", "value": True},
        ):
            with mock.patch.object(deck_server.subprocess, "Popen") as mock_popen, \
                 mock.patch.object(deck_server.os, "kill") as mock_kill:
                res = deck_server.do_action(payload, auth_token=self.token)
            self.assertFalse(res["ok"], f"Expected failure for {payload}")
            self.assertIsInstance(res.get("err"), str)
            self.assertTrue(len(res["err"]) > 0)
            mock_popen.assert_not_called()
            mock_kill.assert_not_called()

    def test_brightness_and_governor_sync_cached_telemetry_snapshot_on_success(self):
        bright_path = os.path.join(self.tmpdir, "brightness")
        max_path = os.path.join(self.tmpdir, "max_brightness")
        gov_path = os.path.join(self.tmpdir, "cpu0_scaling_governor")
        with open(bright_path, "w", encoding="utf-8") as fh:
            fh.write("100\n")
        with open(max_path, "w", encoding="utf-8") as fh:
            fh.write("255\n")
        with open(gov_path, "w", encoding="utf-8") as fh:
            fh.write("interactive\n")

        deck_server.BACKLIGHT_BRIGHTNESS_PATH = bright_path
        deck_server.BACKLIGHT_MAX_BRIGHTNESS_PATH = max_path
        deck_server._TELEMETRY_SNAPSHOT = {
            "ts": 1.0,
            "gov": "interactive",
            "brightness": 100,
            "max_brightness": 255,
            "battery": {"guard": "off"},
        }

        res_b = deck_server.do_action({"action": "brightness", "value": 164}, auth_token=self.token)
        self.assertEqual(res_b, {"ok": True, "v": 164})
        self.assertEqual(deck_server.telemetry()["brightness"], 164)

        with mock.patch.object(deck_server.glob, "glob", return_value=[gov_path]):
            res_g = deck_server.do_action({"action": "governor", "value": "performance"}, auth_token=self.token)
        self.assertEqual(res_g, {"ok": True, "gov": "performance", "updated": 1})
        self.assertEqual(deck_server.telemetry()["gov"], "performance")

    def test_selfpull_all_fail_partial_fail_and_all_success(self):
        # 1. All fetches fail (port 8099 down)
        with mock.patch.object(
            deck_server.urllib.request,
            "urlopen",
            side_effect=urllib.error.URLError("Connection refused"),
        ):
            res_all_fail = deck_server.do_action({"action": "selfpull"}, auth_token=self.token)

        self.assertFalse(res_all_fail["ok"])
        self.assertEqual(res_all_fail["failed"], 7)
        self.assertEqual(res_all_fail["succeeded"], 0)
        self.assertEqual(res_all_fail["total"], 7)
        self.assertIn("7/7", res_all_fail["msg"])
        self.assertIn("7/7", res_all_fail["err"])
        self.assertEqual(len(res_all_fail["pulled"]), 7)
        # Ensure failure count appears within first 60 chars of serialized JSON for Command Receipts
        self.assertIn('"failed": 7', json.dumps(res_all_fail)[:60])

        # 2. Partial failure (2 succeed, 5 fail)
        class _FakeResp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.close()
                return False

        def _partial_open(url, timeout=20):
            if url.endswith("index.html") or url.endswith("deck_server.py"):
                return _FakeResp(b"# ok\n")
            raise urllib.error.URLError("404 not found")

        with mock.patch.object(deck_server.urllib.request, "urlopen", side_effect=_partial_open):
            res_partial = deck_server.do_action({"action": "selfpull"}, auth_token=self.token)

        self.assertFalse(res_partial["ok"])
        self.assertEqual(res_partial["failed"], 5)
        self.assertEqual(res_partial["succeeded"], 2)
        self.assertEqual(res_partial["total"], 7)
        self.assertIn("5/7", res_partial["msg"])
        self.assertIn("2 pulled", res_partial["msg"])
        self.assertTrue(os.path.isfile(os.path.join(self.tmpdir, "index.html")))

        # 3. All succeed
        with mock.patch.object(
            deck_server.urllib.request,
            "urlopen",
            side_effect=lambda url, timeout=20: _FakeResp(b"data"),
        ):
            res_ok = deck_server.do_action({"action": "selfpull"}, auth_token=self.token)

        self.assertTrue(res_ok["ok"])
        self.assertEqual(res_ok["failed"], 0)
        self.assertEqual(res_ok["succeeded"], 7)
        self.assertEqual(res_ok["total"], 7)
        self.assertIn("7/7", res_ok["msg"])


class TestDeckControlsEs5Compliance(unittest.TestCase):
    def test_index_html_inline_scripts_are_es5_compliant(self):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html = fh.read()

        # Extract the ACT controls block and check with regex
        start = html.index("var ACTS=[")
        end = html.index("function renderFoot(", start)
        act_block = html[start:end]

        for pattern, label in (
            (r"\blet\s+", "let"),
            (r"\bconst\s+", "const"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
            (r"\basync\b", "async"),
            (r"\bawait\b", "await"),
            (r"\bNumber\.isFinite\b", "Number.isFinite"),
        ):
            self.assertIsNone(
                re.search(pattern, act_block),
                f"Non-ES5 syntax ({label}) found in Deck Controls JS",
            )

        acorn = shutil.which("acorn")
        if not acorn and os.path.isfile("/opt/npm-tools/node_modules/.bin/acorn"):
            acorn = "/opt/npm-tools/node_modules/.bin/acorn"
        if acorn:
            scripts = re.findall(r"<script(?:\s[^>]*)?>(.*?)</script>", html, re.DOTALL | re.IGNORECASE)
            self.assertTrue(scripts, "Expected inline <script> blocks in deck/index.html")
            for idx, body in enumerate(scripts):
                if not body.strip():
                    continue
                proc = subprocess.run(
                    [acorn, "--ecma5", "--silent"],
                    input=body,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(
                    proc.returncode,
                    0,
                    f"acorn --ecma5 failed on script #{idx}: {proc.stderr}",
                )


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestDeckControlsPlaywrightE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_e2e_hw_")
        cls.token = "e2e-hw-sync-token-0123456789abcdef"
        cls._orig = {
            "AUTH_TOKEN": deck_server.AUTH_TOKEN,
            "ACTLOG_JSONL": deck_server.ACTLOG_JSONL,
        }
        deck_server.AUTH_TOKEN = cls.token
        deck_server.ACTLOG_JSONL = os.path.join(cls.tmpdir, "actlog.jsonl")

        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        cls.port = cls.httpd.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(headless=True, args=["--no-sandbox"])

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.httpd.shutdown()
        cls.httpd.server_close()
        for k, v in cls._orig.items():
            setattr(deck_server, k, v)
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def _open_act_page(self, telemetry_handler, action_handler, actlog_rows=None):
        ctx = self.browser.new_context(viewport={"width": 960, "height": 600})
        page = ctx.new_page()

        def _route_api(route):
            url = route.request.url
            if "/api/telemetry" in url:
                telemetry_handler(route)
                return
            if "/api/action" in url:
                action_handler(route)
                return
            if "/api/actlog" in url:
                rows = actlog_rows() if callable(actlog_rows) else (actlog_rows or [])
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(rows),
                )
                return
            route.fulfill(status=200, content_type="application/json", body="{}")

        page.route("**/api/**", _route_api)
        page.goto(f"{self.base_url}/?deck_token={self.token}&boot=0", wait_until="domcontentloaded", timeout=15000)
        page.wait_for_selector("#main", timeout=10000)
        page.evaluate(
            """() => {
                var bz = document.getElementById('bootz');
                if (bz && bz.parentNode) bz.parentNode.removeChild(bz);
                if (typeof renderActs === 'function') renderActs();
                if (typeof setView === 'function') setView('act');
            }"""
        )
        page.wait_for_timeout(150)
        return ctx, page

    def test_live_state_sync_explicit_payloads_and_selfpull_error(self):
        hw_state = {
            "gov": "interactive",
            "brightness": 128,
            "max_brightness": 255,
            "battery": {"guard": "paused"},
        }
        posted = []
        receipts = []

        def _on_tel(route):
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(hw_state),
            )

        def _on_act(route):
            body = json.loads(route.request.post_data or "{}")
            posted.append(body)
            a = body.get("action")
            v = body.get("value")
            if a == "governor":
                hw_state["gov"] = v
                res = {"ok": True, "gov": v, "updated": 4}
            elif a == "brightness":
                hw_state["brightness"] = int(v)
                res = {"ok": True, "v": int(v)}
            elif a == "guard_toggle":
                hw_state["battery"]["guard"] = "off" if v == "off" else "charging"
                res = {"ok": True}
            elif a == "selfpull":
                res = {
                    "ok": False,
                    "failed": 7,
                    "succeeded": 0,
                    "total": 7,
                    "msg": "7/7 files failed (0 pulled)",
                    "err": "7/7 files failed (0 pulled)",
                    "pulled": [["index.html", "Connection refused"]],
                }
            else:
                res = {"ok": True}
            receipts.append({"ts": 1700000000, "action": a, "result": res})
            route.fulfill(status=200, content_type="application/json", body=json.dumps(res))

        ctx, page = self._open_act_page(_on_tel, _on_act, actlog_rows=lambda: receipts)
        try:
            # 1. Verify initial live telemetry display & active highlights
            self.assertEqual(page.locator("#hwGovVal").text_content(), "INTERACTIVE")
            self.assertEqual(page.locator("#hwBrightVal").text_content(), "128 / 255")
            self.assertEqual(page.locator("#hwGuardVal").text_content(), "ON (PAUSED)")
            self.assertTrue(
                "on" in (page.locator('.hw-btn[data-a="governor"][data-val="interactive"]').get_attribute("class") or "")
            )
            self.assertTrue(
                "on" in (page.locator('.hw-btn[data-a="guard_toggle"][data-val="on"]').get_attribute("class") or "")
            )

            # 2. Click PERFORMANCE governor preset -> posts {action: "governor", value: "performance"} & refreshes UI
            page.locator('.hw-btn[data-a="governor"][data-val="performance"]').click()
            page.wait_for_timeout(120)
            self.assertEqual(posted[-1], {"action": "governor", "value": "performance"})
            self.assertEqual(page.locator("#hwGovVal").text_content(), "PERFORMANCE")
            self.assertTrue(
                "on" in (page.locator('.hw-btn[data-a="governor"][data-val="performance"]').get_attribute("class") or "")
            )

            # 3. Click BRIGHTNESS + -> posts {action: "brightness", value: 160} & refreshes UI
            page.locator('.hw-btn[data-a="brightness"][data-step="1"]').click()
            page.wait_for_timeout(120)
            self.assertEqual(posted[-1], {"action": "brightness", "value": 160})
            self.assertEqual(page.locator("#hwBrightVal").text_content(), "160 / 255")

            # 4. Click GUARD OFF -> posts {action: "guard_toggle", value: "off"} & updates to OFF
            page.locator('.hw-btn[data-a="guard_toggle"][data-val="off"]').click()
            page.wait_for_timeout(120)
            self.assertEqual(posted[-1], {"action": "guard_toggle", "value": "off"})
            self.assertEqual(page.locator("#hwGuardVal").text_content(), "OFF")
            self.assertTrue(
                "on" in (page.locator('.hw-btn[data-a="guard_toggle"][data-val="off"]').get_attribute("class") or "")
            )

            # 5. Click SELF-PULL -> displays ERR toast with failure count and FAIL in Command Receipts
            page.locator('#actGrid [data-a="selfpull"]').click()
            page.wait_for_timeout(120)
            self.assertEqual(posted[-1], {"action": "selfpull"})
            toast_txt = page.locator("#toast").text_content()
            self.assertIn("ERR", toast_txt)
            self.assertIn("7/7", toast_txt)
            actlog_txt = page.locator("#actLog").text_content()
            self.assertIn("FAIL", actlog_txt)
            self.assertIn("7", actlog_txt)
        finally:
            ctx.close()

    def test_unavailable_telemetry_blocks_invented_brightness_and_surfaces_error(self):
        posted = []

        def _on_tel(route):
            route.fulfill(status=503, content_type="application/json", body='{"ok":false,"err":"down"}')

        def _on_act(route):
            posted.append(json.loads(route.request.post_data or "{}"))
            route.fulfill(status=200, content_type="application/json", body='{"ok":true}')

        ctx, page = self._open_act_page(_on_tel, _on_act)
        try:
            self.assertIn("HTTP 503", page.locator("#actHwMeta").text_content())
            self.assertEqual(page.locator("#hwBrightVal").text_content(), "ERR")
            self.assertEqual(page.locator("#hwGovVal").text_content(), "ERR")
            self.assertEqual(page.locator("#hwGuardVal").text_content(), "ERR")

            # Clicking BRIGHTNESS + must NOT POST an invented brightness value
            page.locator('.hw-btn[data-a="brightness"][data-step="1"]').click()
            page.wait_for_timeout(100)
            self.assertEqual(posted, [])
            toast_txt = page.locator("#toast").text_content()
            self.assertIn("ERR", toast_txt)
            self.assertIn("HTTP 503", toast_txt)
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
