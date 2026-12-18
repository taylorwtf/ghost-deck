#!/usr/bin/env python3
"""Unit tests for Home Assistant push endpoint, ha_ok sentinel, and s2_bundle() link health."""

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import rf_watchdog  # noqa: E402


class _MockHAHandler(BaseHTTPRequestHandler):
    response_code = 200
    recorded = []

    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length) if length else b""
        _MockHAHandler.recorded.append(
            {
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
                "content_type": self.headers.get("Content-Type"),
                "body": json.loads(body.decode("utf-8")) if body else None,
            }
        )
        payload = b'{"ok": true}'
        self.send_response(_MockHAHandler.response_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class TestHAPush(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_ha_test_")
        self.token_file = os.path.join(self.tmpdir, "ha_token")
        self.ha_ok_file = os.path.join(self.tmpdir, "edge-core", "ha_ok")
        with open(self.token_file, "w", encoding="utf-8") as fh:
            fh.write("test-ha-bearer-token\n")

        self._orig_token_file = rf_watchdog.HA_TOKEN_FILE
        self._orig_ha_ok = rf_watchdog.HA_OK
        self._orig_ha_url = rf_watchdog.HA_URL
        self._orig_env_ha_url = os.environ.get("DECK_HA_URL")

        rf_watchdog.HA_TOKEN_FILE = self.token_file
        rf_watchdog.HA_OK = self.ha_ok_file
        os.environ.pop("DECK_HA_URL", None)

        _MockHAHandler.recorded.clear()
        _MockHAHandler.response_code = 200
        self.mock_ha = ThreadingHTTPServer(("127.0.0.1", 0), _MockHAHandler)
        self.mock_ha_url = f"http://127.0.0.1:{self.mock_ha.server_port}"
        self.mock_ha_thread = threading.Thread(target=self.mock_ha.serve_forever, daemon=True)
        self.mock_ha_thread.start()

    def tearDown(self):
        self.mock_ha.shutdown()
        self.mock_ha.server_close()
        rf_watchdog.HA_TOKEN_FILE = self._orig_token_file
        rf_watchdog.HA_OK = self._orig_ha_ok
        rf_watchdog.HA_URL = self._orig_ha_url
        if self._orig_env_ha_url is None:
            os.environ.pop("DECK_HA_URL", None)
        else:
            os.environ["DECK_HA_URL"] = self._orig_env_ha_url
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_default_ha_url_is_authoritative_and_not_banned_ip(self):
        self.assertEqual(rf_watchdog.DEFAULT_HA_URL, "http://192.168.137.1:8123")
        with open(os.path.join(DECK_DIR, "rf_watchdog.py"), "r", encoding="utf-8") as fh:
            src = fh.read()
        self.assertNotIn("172.20.10.8", src)

        captured = {}

        class _FakeResp:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self):
                return b"{}"

        def _fake_urlopen(req, timeout=5):
            captured["url"] = req.full_url
            captured["auth"] = req.get_header("Authorization")
            captured["timeout"] = timeout
            return _FakeResp()

        rf_watchdog.HA_URL = rf_watchdog.DEFAULT_HA_URL
        with mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            rf_watchdog.ha_push("sensor.rfdeck_link", "LIVE", {"deck": "tb-x704v"})

        self.assertEqual(captured["url"], "http://192.168.137.1:8123/api/states/sensor.rfdeck_link")
        self.assertEqual(captured["auth"], "Bearer test-ha-bearer-token")
        self.assertTrue(os.path.exists(self.ha_ok_file))
        self.assertFalse(os.path.exists(self.ha_ok_file + ".tmp"))

    def test_deck_ha_url_env_override_creates_ha_ok_on_2xx(self):
        os.environ["DECK_HA_URL"] = self.mock_ha_url + "/"
        _MockHAHandler.response_code = 201

        rf_watchdog.ha_push("sensor.rfdeck_alert", "EVIL_TWIN", {"sev": "HIGH"})

        self.assertEqual(len(_MockHAHandler.recorded), 1)
        rec = _MockHAHandler.recorded[0]
        self.assertEqual(rec["path"], "/api/states/sensor.rfdeck_alert")
        self.assertEqual(rec["authorization"], "Bearer test-ha-bearer-token")
        self.assertEqual(rec["content_type"], "application/json")
        self.assertEqual(rec["body"], {"state": "EVIL_TWIN", "attributes": {"sev": "HIGH"}})
        self.assertTrue(os.path.exists(self.ha_ok_file))
        self.assertFalse(os.path.exists(self.ha_ok_file + ".tmp"))

    def test_http_error_does_not_create_ha_ok(self):
        os.environ["DECK_HA_URL"] = self.mock_ha_url
        for code in (401, 404, 500, 503):
            _MockHAHandler.response_code = code
            rf_watchdog.ha_push("sensor.rfdeck_link", "LIVE", {"code": code})
            self.assertFalse(
                os.path.exists(self.ha_ok_file),
                f"ha_ok should not be created on HTTP {code}",
            )

    def test_unreachable_endpoint_does_not_raise_or_create_ha_ok(self):
        os.environ["DECK_HA_URL"] = "http://127.0.0.1:1"
        rf_watchdog.ha_push("sensor.rfdeck_link", "LIVE", {"deck": "tb-x704v"})
        self.assertFalse(os.path.exists(self.ha_ok_file))

    def test_missing_or_empty_token_does_not_raise_or_create_ha_ok(self):
        os.environ["DECK_HA_URL"] = self.mock_ha_url
        rf_watchdog.HA_TOKEN_FILE = os.path.join(self.tmpdir, "does_not_exist")
        rf_watchdog.ha_push("sensor.rfdeck_link", "LIVE", {})
        self.assertFalse(os.path.exists(self.ha_ok_file))
        self.assertEqual(len(_MockHAHandler.recorded), 0)

        empty_tok = os.path.join(self.tmpdir, "empty_token")
        with open(empty_tok, "w", encoding="utf-8") as fh:
            fh.write("   \n")
        rf_watchdog.HA_TOKEN_FILE = empty_tok
        rf_watchdog.ha_push("sensor.rfdeck_link", "LIVE", {})
        self.assertFalse(os.path.exists(self.ha_ok_file))
        self.assertEqual(len(_MockHAHandler.recorded), 0)


class TestS2BundleLinkHealth(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_s2_test_")
        self._orig_sent = deck_server.SENT
        self._orig_rfdb = deck_server.RFDB
        self._orig_ring = deck_server.RING_DIR
        self._orig_auth_token = deck_server.AUTH_TOKEN
        with deck_server.LOCK:
            self._orig_hb_ok = deck_server.STATE["hb_ok"]
            self._orig_hb_ms = deck_server.STATE["hb_ms"]

        deck_server.SENT = self.tmpdir
        deck_server.RFDB = os.path.join(self.tmpdir, "missing_rf.db")
        deck_server.RING_DIR = os.path.join(self.tmpdir, "ring")
        os.makedirs(deck_server.RING_DIR, exist_ok=True)
        deck_server.AUTH_TOKEN = "test-s2-link-health-token"

    def tearDown(self):
        deck_server.SENT = self._orig_sent
        deck_server.RFDB = self._orig_rfdb
        deck_server.RING_DIR = self._orig_ring
        deck_server.AUTH_TOKEN = self._orig_auth_token
        with deck_server.LOCK:
            deck_server.STATE["hb_ok"] = self._orig_hb_ok
            deck_server.STATE["hb_ms"] = self._orig_hb_ms
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_s2_bundle_when_ha_ok_missing_and_hb_offline(self):
        with deck_server.LOCK:
            deck_server.STATE["hb_ok"] = False
            deck_server.STATE["hb_ms"] = None

        bundle = deck_server.s2_bundle()
        self.assertIsNone(bundle["ha_ts"])
        self.assertIs(bundle["hb_ok"], False)
        self.assertIsNone(bundle["hb_ms"])

    def test_s2_bundle_when_ha_ok_present_and_hb_online(self):
        ha_ok_path = os.path.join(self.tmpdir, "ha_ok")
        with open(ha_ok_path, "w", encoding="utf-8") as fh:
            fh.write("1700000000\n")
        expected_mtime = os.path.getmtime(ha_ok_path)

        with deck_server.LOCK:
            deck_server.STATE["hb_ok"] = True
            deck_server.STATE["hb_ms"] = 14.7

        bundle = deck_server.s2_bundle()
        self.assertAlmostEqual(bundle["ha_ts"], expected_mtime, places=3)
        self.assertIs(bundle["hb_ok"], True)
        self.assertEqual(bundle["hb_ms"], 14.7)

    def test_api_stage2_exposes_ha_ts_hb_ok_and_hb_ms(self):
        ha_ok_path = os.path.join(self.tmpdir, "ha_ok")
        with open(ha_ok_path, "w", encoding="utf-8") as fh:
            fh.write(str(int(time.time())) + "\n")
        with deck_server.LOCK:
            deck_server.STATE["hb_ok"] = True
            deck_server.STATE["hb_ms"] = 8.3

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/stage2",
                headers={"Authorization": f"Bearer {deck_server.AUTH_TOKEN}"},
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                data = json.loads(resp.read().decode("utf-8"))
            self.assertIsNotNone(data["ha_ts"])
            self.assertIs(data["hb_ok"], True)
            self.assertEqual(data["hb_ms"], 8.3)
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()
