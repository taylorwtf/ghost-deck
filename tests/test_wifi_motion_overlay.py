#!/usr/bin/env python3
"""Unit, HTTP, Chrome 56 guard, and browser tests for GET /api/lab/wifi_motion and floorplan overlay."""

from __future__ import annotations

import json
import re
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

REPO_ROOT = Path(__file__).resolve().parent.parent
DECK_DIR = REPO_ROOT / "deck"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(DECK_DIR) not in sys.path:
    sys.path.insert(0, str(DECK_DIR))

import deck_server
from deck.lab import wifi_motion_lab
from deck.lab.runtime import write_json_atomic


class _MockHAHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/api/states":
            payload = [
                {
                    "entity_id": "light.living_room_lr1",
                    "state": "on",
                    "attributes": {"friendly_name": "Living 1", "brightness": 180},
                },
                {
                    "entity_id": "light.kitchen_ki1",
                    "state": "off",
                    "attributes": {"friendly_name": "Kitchen 1"},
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


class TestWifiMotionSnapshotContract(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="wifi_motion_api_test_"))
        self.state_path = self.tmpdir / "wifi_motion_state.json"
        self._orig_state_file = deck_server.WIFI_MOTION_STATE_FILE
        deck_server.WIFI_MOTION_STATE_FILE = str(self.state_path)

    def tearDown(self) -> None:
        deck_server.WIFI_MOTION_STATE_FILE = self._orig_state_file
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_missing_state_file_returns_standby_via_read_motion_state(self) -> None:
        with mock.patch.object(
            wifi_motion_lab,
            "read_motion_state",
            wraps=wifi_motion_lab.read_motion_state,
        ) as spy:
            snap = deck_server.get_wifi_motion_snapshot(now=1_750_000_000.0)
            self.assertEqual(spy.call_count, 1)
            self.assertEqual(spy.call_args[0][0], str(self.state_path))

        self.assertTrue(snap["ok"])
        self.assertEqual(snap["state"], "STANDBY")
        self.assertEqual(snap["reason"], "STATE_FILE_MISSING")
        self.assertIsNone(snap["variance"])
        self.assertIsNone(snap["z_score"])
        self.assertIsNone(snap["rssi_dbm"])
        self.assertIsNone(snap["age_s"])
        # Must serialize cleanly as strict RFC 8259 JSON
        encoded = json.dumps(snap, allow_nan=False)
        self.assertEqual(json.loads(encoded)["state"], "STANDBY")

    def test_malformed_state_file_returns_standby(self) -> None:
        self.state_path.write_text("{corrupt json", encoding="utf-8")
        snap = deck_server.get_wifi_motion_snapshot(now=1_750_000_000.0)
        self.assertTrue(snap["ok"])
        self.assertEqual(snap["state"], "STANDBY")
        self.assertTrue(snap["reason"].startswith("STATE_READ_ERROR:"))
        self.assertIsNone(snap["variance"])
        self.assertIsNone(snap["z_score"])

    def test_stale_motion_downgrades_to_standby_with_null_metrics(self) -> None:
        now = 1_750_000_000.0
        write_json_atomic(
            self.state_path,
            {
                "state": "MOTION",
                "link_status": "ASSOCIATED",
                "reason": "VARIANCE_AND_Z",
                "source": "wpa_socket",
                "sensing_mode": "associated_link",
                "ts": "2026-01-01T00:00:00Z",
                "ts_epoch": now - 25.0,
                "bssid": "aa:bb:cc:dd:ee:ff",
                "rssi_dbm": -54.0,
                "ewma_dbm": -58.0,
                "variance": 3.5,
                "std_dbm": 1.87,
                "z_score": 4.1,
            },
        )
        snap = deck_server.get_wifi_motion_snapshot(now=now, max_stale_s=10.0)
        self.assertEqual(snap["state"], "STANDBY")
        self.assertEqual(snap["reason"], "STALE_STATE")
        self.assertTrue(snap["stale"])
        self.assertAlmostEqual(snap["age_s"], 25.0, places=2)
        self.assertIsNone(snap["variance"])
        self.assertIsNone(snap["z_score"])
        self.assertIsNone(snap["rssi_dbm"])

    def test_fresh_still_and_motion_return_live_metrics(self) -> None:
        now = 1_750_000_000.0
        for st, var_v, z_v in (("STILL", 0.35, 0.72), ("MOTION", 3.84, 4.15)):
            write_json_atomic(
                self.state_path,
                {
                    "state": st,
                    "link_status": "ASSOCIATED",
                    "reason": "OK" if st == "STILL" else "VARIANCE_EXCEEDED",
                    "source": "wpa_socket",
                    "sensing_mode": "associated_link",
                    "ts": "2026-01-01T00:00:00Z",
                    "ts_epoch": now - 1.2,
                    "bssid": "aa:bb:cc:dd:ee:ff",
                    "ambient_bssid_count": 4,
                    "rssi_dbm": -56.0,
                    "ewma_dbm": -58.0,
                    "variance": var_v,
                    "std_dbm": 0.9,
                    "z_score": z_v,
                },
            )
            snap = deck_server.get_wifi_motion_snapshot(now=now, max_stale_s=10.0)
            self.assertTrue(snap["ok"])
            self.assertEqual(snap["state"], st)
            self.assertFalse(snap["stale"])
            self.assertAlmostEqual(snap["age_s"], 1.2, places=2)
            self.assertAlmostEqual(snap["variance"], var_v, places=3)
            self.assertAlmostEqual(snap["z_score"], z_v, places=3)
            self.assertEqual(snap["ambient_bssid_count"], 4)


class TestWifiMotionHttpAndGuards(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="wifi_motion_http_test_"))
        self.state_path = self.tmpdir / "wifi_motion_state.json"
        self._orig_state_file = deck_server.WIFI_MOTION_STATE_FILE
        self._orig_ha_url = deck_server.HA_URL
        self._orig_auth_tok = deck_server.AUTH_TOKEN
        deck_server.WIFI_MOTION_STATE_FILE = str(self.state_path)
        deck_server.AUTH_TOKEN = "test-rfmotion-token-1234567890"

        self.ha_srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockHAHandler)
        self.ha_port = self.ha_srv.server_address[1]
        self.ha_thread = threading.Thread(target=self.ha_srv.serve_forever, daemon=True)
        self.ha_thread.start()
        deck_server.HA_URL = f"http://127.0.0.1:{self.ha_port}"

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.srv.server_address[1]
        self.srv_thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.srv_thread.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.ha_srv.shutdown()
        self.ha_srv.server_close()
        deck_server.WIFI_MOTION_STATE_FILE = self._orig_state_file
        deck_server.HA_URL = self._orig_ha_url
        deck_server.AUTH_TOKEN = self._orig_auth_tok
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get(self, path: str, auth: bool = True):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}")
        if auth:
            req.add_header("Authorization", f"Bearer {deck_server.AUTH_TOKEN}")
        return urllib.request.urlopen(req, timeout=5)

    def test_endpoint_requires_auth_returns_standby_when_absent_and_valid_json_when_present(self) -> None:
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._get("/api/lab/wifi_motion", auth=False)
        self.assertEqual(ctx.exception.code, 401)

        with self._get("/api/lab/wifi_motion", auth=True) as resp:
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(data["state"], "STANDBY")
        self.assertEqual(data["reason"], "STATE_FILE_MISSING")
        self.assertIsNone(data["variance"])
        self.assertIsNone(data["z_score"])

        write_json_atomic(
            self.state_path,
            {
                "state": "MOTION",
                "link_status": "ASSOCIATED",
                "reason": "VARIANCE_AND_Z",
                "source": "wpa_socket",
                "sensing_mode": "associated_link",
                "ts_epoch": time.time(),
                "rssi_dbm": -52.5,
                "ewma_dbm": -57.0,
                "variance": 2.91,
                "std_dbm": 1.71,
                "z_score": 3.45,
            },
        )
        with self._get("/api/lab/wifi_motion", auth=True) as resp:
            self.assertEqual(resp.status, 200)
            live = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(live["state"], "MOTION")
        self.assertAlmostEqual(live["variance"], 2.91, places=2)
        self.assertAlmostEqual(live["z_score"], 3.45, places=2)

    def test_stage2_non_interference(self) -> None:
        with self._get("/api/stage2", auth=True) as resp:
            self.assertEqual(resp.status, 200)
            s2 = json.loads(resp.read().decode("utf-8"))
        self.assertNotIn("wifi_motion", s2)

    def test_chrome56_es5_and_css_guards_for_rfmotion_overlay(self) -> None:
        js = (REPO_ROOT / "deck" / "amap_es56.js").read_text(encoding="utf-8")
        m = re.search(r"  _rfMotionClearTimer\(\).*?  bindHeader\(\)", js, re.DOTALL)
        self.assertIsNotNone(m, "Expected RF Motion methods block in deck/amap_es56.js")
        block = m.group(0)
        self.assertIsNone(re.search(r"\b(let|const|async|await)\b", block))
        self.assertNotIn("=>", block)
        self.assertNotIn("`", block)
        self.assertNotIn("ResizeObserver", block)
        self.assertNotIn("?.", block)
        self.assertNotIn("??", block)

        css_m = re.search(
            r"\.amap button\.rfmotion-btn\{.*?\.amap \.rfmotion-metrics\{[^}]*\}",
            js,
            re.DOTALL,
        )
        self.assertIsNotNone(css_m, "Expected RF Motion CSS rules in deck/amap_es56.js")
        css_block = css_m.group(0)
        self.assertIsNone(re.search(r"(?<![a-zA-Z-])gap\s*:", css_block))
        self.assertNotIn("display:grid", css_block.replace(" ", ""))
        self.assertNotIn("inset:", css_block)
        self.assertNotIn(":focus-visible", css_block)
        self.assertIsNone(re.search(r"font-size\s*:\s*[0-9.]+px", css_block))


@unittest.skipUnless(sync_playwright is not None, "playwright is not installed")
class TestWifiMotionOverlayBrowser(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="wifi_motion_pw_test_"))
        self.state_path = self.tmpdir / "wifi_motion_state.json"
        self._orig_state_file = deck_server.WIFI_MOTION_STATE_FILE
        self._orig_ha_url = deck_server.HA_URL
        self._orig_auth_tok = deck_server.AUTH_TOKEN
        deck_server.WIFI_MOTION_STATE_FILE = str(self.state_path)
        deck_server.AUTH_TOKEN = "pw-rfmotion-token-1234567890"
        self._ha_tok_patch = mock.patch.object(deck_server, "_read_ha_token", return_value="fake-ha-tok")
        self._ha_tok_patch.start()
        self.addCleanup(self._ha_tok_patch.stop)

        self.ha_srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockHAHandler)
        self.ha_port = self.ha_srv.server_address[1]
        self.ha_thread = threading.Thread(target=self.ha_srv.serve_forever, daemon=True)
        self.ha_thread.start()
        deck_server.HA_URL = f"http://127.0.0.1:{self.ha_port}"

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.srv.server_address[1]
        self.srv_thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.srv_thread.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.ha_srv.shutdown()
        self.ha_srv.server_close()
        deck_server.WIFI_MOTION_STATE_FILE = self._orig_state_file
        deck_server.HA_URL = self._orig_ha_url
        deck_server.AUTH_TOKEN = self._orig_auth_tok
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_floorplan_rf_motion_standby_still_and_motion_overlay(self) -> None:
        console_errors = []
        page_errors = []
        motion_requests = []

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1280, "height": 800})
            page = context.new_page()
            page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.on(
                "request",
                lambda req: motion_requests.append(req.url) if "/api/lab/wifi_motion" in req.url else None,
            )

            page.goto(f"http://127.0.0.1:{self.port}/map/?kiosk=1", wait_until="domcontentloaded")
            page.wait_for_selector("#bRfMotion", timeout=10000)

            # Opt-in: off by default, zero requests
            self.assertEqual(page.get_attribute("#bRfMotion", "aria-pressed"), "false")
            self.assertEqual(page.get_attribute("#gRfMotion", "display"), "none")
            self.assertEqual(len(motion_requests), 0)

            # Toggle ON with missing state file -> STANDBY, zero errors
            page.click("#bRfMotion")
            page.wait_for_function(
                "() => { var el = document.querySelector('#gRfMotion [data-rf-motion-label=\"metrics\"]'); return el && el.textContent.indexOf('STATE_FILE_MISSING') !== -1; }",
                timeout=10000,
            )
            self.assertEqual(page.get_attribute("#bRfMotion", "aria-pressed"), "true")
            self.assertEqual(
                page.text_content('#gRfMotion [data-rf-motion-label="state"]'),
                "RF STANDBY",
            )
            self.assertEqual(
                page.locator("#gRfMotion circle.rfmotion-ring-outer.st-standby").count(),
                1,
            )

            # Live STILL state
            write_json_atomic(
                self.state_path,
                {
                    "state": "STILL",
                    "link_status": "ASSOCIATED",
                    "reason": "OK",
                    "source": "wpa_socket",
                    "sensing_mode": "associated_link",
                    "ts_epoch": time.time(),
                    "rssi_dbm": -58.0,
                    "ewma_dbm": -58.1,
                    "variance": 0.42,
                    "std_dbm": 0.65,
                    "z_score": 0.85,
                },
            )
            page.click("#bRfMotion")  # OFF
            page.click("#bRfMotion")  # ON (immediate poll)
            page.wait_for_function(
                "() => { var el = document.querySelector('#gRfMotion [data-rf-motion-label=\"state\"]'); return el && el.textContent === 'RF STILL'; }",
                timeout=10000,
            )
            self.assertIn(
                "VAR 0.42",
                page.text_content('#gRfMotion [data-rf-motion-label="metrics"]'),
            )
            self.assertIn(
                "Z 0.85",
                page.text_content('#gRfMotion [data-rf-motion-label="metrics"]'),
            )
            self.assertEqual(
                page.locator("#gRfMotion circle.rfmotion-ring-outer.st-still").count(),
                1,
            )

            # Live MOTION state -> highlights tablet anchor zone
            write_json_atomic(
                self.state_path,
                {
                    "state": "MOTION",
                    "link_status": "ASSOCIATED",
                    "reason": "VARIANCE_AND_Z",
                    "source": "wpa_socket",
                    "sensing_mode": "associated_link",
                    "ts_epoch": time.time(),
                    "rssi_dbm": -51.0,
                    "ewma_dbm": -58.0,
                    "variance": 3.75,
                    "std_dbm": 1.94,
                    "z_score": 4.20,
                },
            )
            page.click("#bRfMotion")  # OFF
            page.click("#bRfMotion")  # ON (immediate poll)
            page.wait_for_function(
                "() => { var el = document.querySelector('#gRfMotion [data-rf-motion-label=\"state\"]'); return el && el.textContent === 'RF MOTION'; }",
                timeout=10000,
            )
            self.assertIn(
                "VAR 3.75",
                page.text_content('#gRfMotion [data-rf-motion-label="metrics"]'),
            )
            self.assertIn(
                "Z 4.20",
                page.text_content('#gRfMotion [data-rf-motion-label="metrics"]'),
            )
            self.assertEqual(
                page.locator("#gRfMotion circle.rfmotion-ring-outer.st-motion").count(),
                1,
            )

            # Toggle OFF -> hides cleanly
            page.click("#bRfMotion")
            self.assertEqual(page.get_attribute("#bRfMotion", "aria-pressed"), "false")
            self.assertEqual(page.get_attribute("#gRfMotion", "display"), "none")

            browser.close()

        self.assertEqual(console_errors, [], f"Unexpected console errors: {console_errors}")
        self.assertEqual(page_errors, [], f"Unexpected page errors: {page_errors}")


if __name__ == "__main__":
    unittest.main()
