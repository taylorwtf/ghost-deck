#!/usr/bin/env python3
"""Unit and HTTP integration tests for xAI cloud call gating in deck/deck_server.py."""

import base64
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


def _init_minimal_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS events (ts REAL, src TEXT, kind TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS cells (ts REAL, sim TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS rssi_hist (key TEXT, ts REAL, v REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS notes (key TEXT PRIMARY KEY, txt TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS gnss (ts REAL, lat REAL, lon REAL, alt REAL, sats INT, cn0 REAL)")
    conn.commit()
    conn.close()


class TestXaiCloudGate(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_xai_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_minimal_db(self.db_path)

        self.token = "test-xai-gate-token-0123456789abcdef012345"
        self.token_file = os.path.join(self.tmpdir, "deck_token")
        with open(self.token_file, "w", encoding="utf-8") as fh:
            fh.write(self.token + "\n")
        os.chmod(self.token_file, 0o600)

        self._orig_deck_dir = deck_server.DECK_DIR
        self._orig_rfdb = deck_server.RFDB
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_token_file = deck_server.DECK_TOKEN_FILE
        self._orig_allow_xai = os.environ.pop("DECK_ALLOW_CLOUD_XAI", None)
        self._orig_xai_key = os.environ.pop("XAI_API_KEY", None)

        deck_server.DECK_DIR = self.tmpdir
        deck_server.RFDB = self.db_path
        deck_server.DECK_TOKEN_FILE = self.token_file
        deck_server.AUTH_TOKEN = self.token

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        deck_server.DECK_DIR = self._orig_deck_dir
        deck_server.RFDB = self._orig_rfdb
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.DECK_TOKEN_FILE = self._orig_token_file
        if self._orig_allow_xai is not None:
            os.environ["DECK_ALLOW_CLOUD_XAI"] = self._orig_allow_xai
        else:
            os.environ.pop("DECK_ALLOW_CLOUD_XAI", None)
        if self._orig_xai_key is not None:
            os.environ["XAI_API_KEY"] = self._orig_xai_key
        else:
            os.environ.pop("XAI_API_KEY", None)

    def _request(self, method, path, body=None, authed=True):
        hdrs = {}
        if authed:
            hdrs["Authorization"] = f"Bearer {self.token}"
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base_url + path, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def test_xai_cloud_disabled_by_default(self):
        self.assertFalse(deck_server.xai_cloud_enabled())
        for falsy in ("", "0", "false", "FALSE", "no", "off"):
            os.environ["DECK_ALLOW_CLOUD_XAI"] = falsy
            self.assertFalse(deck_server.xai_cloud_enabled(), f"Expected False for {falsy!r}")
        for truthy in ("1", "true", "TRUE", "yes", "on"):
            os.environ["DECK_ALLOW_CLOUD_XAI"] = truthy
            self.assertTrue(deck_server.xai_cloud_enabled(), f"Expected True for {truthy!r}")

    def test_post_operator_generate_blocked_by_default_zero_network_calls(self):
        os.environ["XAI_API_KEY"] = "sk-should-never-be-sent"
        real_urlopen = urllib.request.urlopen

        def guarded_urlopen(req, *args, **kwargs):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "api.x.ai" in url:
                raise AssertionError(f"Unexpected outbound xAI network call: {url}")
            return real_urlopen(req, *args, **kwargs)

        with mock.patch("urllib.request.urlopen", side_effect=guarded_urlopen):
            status, body = self._request(
                "POST",
                "/api/operator/generate",
                body={"prompt": "cyberpunk operator", "api_key": "sk-inline-key", "save_key": True},
            )

        self.assertEqual(status, 403)
        self.assertFalse(body["ok"])
        self.assertTrue(body["offline"])
        self.assertEqual(body["status"], "OFFLINE_DISABLED")
        self.assertIn("DECK_ALLOW_CLOUD_XAI", body["err"])
        # Must not persist xai.key when offline gate rejects the call
        self.assertFalse(os.path.exists(os.path.join(self.tmpdir, "xai.key")))

    def test_operator_list_reports_grok_not_ready_when_cloud_disabled(self):
        os.environ["XAI_API_KEY"] = "sk-configured-but-gated"
        status, body = self._request("GET", "/api/operator/list")
        self.assertEqual(status, 200)
        self.assertFalse(body["grok_ready"])
        self.assertFalse(body["cloud_xai_enabled"])

    def test_explicit_opt_in_allows_xai_call(self):
        os.environ["DECK_ALLOW_CLOUD_XAI"] = "1"
        os.environ["XAI_API_KEY"] = "sk-opt-in-test"

        # 1x1 PNG bytes encoded as base64
        fake_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        fake_resp_payload = json.dumps(
            {"data": [{"b64_json": base64.b64encode(fake_png).decode("ascii")}]}
        ).encode("utf-8")

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return fake_resp_payload

        real_urlopen = urllib.request.urlopen
        seen_urls = []

        def intercept_urlopen(req, *args, **kwargs):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "api.x.ai" in url:
                seen_urls.append(url)
                return _FakeResp()
            return real_urlopen(req, *args, **kwargs)

        with mock.patch("urllib.request.urlopen", side_effect=intercept_urlopen):
            status, body = self._request(
                "POST",
                "/api/operator/generate",
                body={"prompt": "field recon operator", "name": "TEST_OP"},
            )

        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(len(seen_urls), 1)
        self.assertIn("https://api.x.ai/v1/images/generations", seen_urls[0])
        self.assertEqual(body["active"]["name"], "TEST_OP")


if __name__ == "__main__":
    unittest.main()
