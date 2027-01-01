#!/usr/bin/env python3
"""Unit and UI tests for replacing HTTP self-pull with safe capture sync."""

import hashlib
import hmac
import json
import os
import re
import shutil
import socket
import struct
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import usb_pull  # noqa: E402


def _make_valid_pcap(total_size=64):
    hdr = b"\xd4\xc3\xb2\xa1" + struct.pack("<HHlIII", 2, 4, 0, 0, 65535, 1)
    if total_size <= len(hdr):
        return hdr
    payload_len = total_size - len(hdr) - 16
    pkt_hdr = struct.pack("<IIII", 1, 0, payload_len, payload_len)
    return hdr + pkt_hdr + (b"\x42" * payload_len)


def _make_valid_dlf(total_size=48, log_code=0xB0C0):
    assert total_size >= 12
    hdr = struct.pack("<HHQ", total_size, log_code, 1)
    return hdr + (b"\x11" * (total_size - 12))


def _resp_hmac(token, path, nonce):
    msg = f"RESP:{path}:{nonce}".encode("utf-8")
    return hmac.new(token.encode("utf-8"), msg, hashlib.sha256).hexdigest()


class TestSelfpullDisabledAndSyncCaptures(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_sync_captures_test_")
        self.out_dir = os.path.join(self.tmpdir, "usb_ring")
        self.state_file = os.path.join(self.tmpdir, "usb_pull_state.json")
        self.deck_auth_token = "deck-auth-token-0123456789abcdef"
        self.usb_token = "usb-pull-token-0123456789abcdef"

        self.remote_files = {}
        self.content_types = {}
        self.send_auth = True
        self.listing_body = None

        tc = self

        class CaptureHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def _maybe_send_auth(self):
                if tc.send_auth:
                    nonce = self.headers.get(usb_pull.HEADER_NONCE, "")
                    self.send_header(
                        usb_pull.HEADER_AUTH,
                        _resp_hmac(tc.usb_token, self.path, nonce),
                    )

            def do_GET(self):
                if self.path == "/":
                    if tc.listing_body is not None:
                        body = tc.listing_body
                    else:
                        links = "\n".join(
                            f'<a href="{name}">{name}</a>'
                            for name in sorted(tc.remote_files.keys())
                        )
                        body = f"<html><body>{links}</body></html>".encode("utf-8")
                    self.send_response(200)
                    self._maybe_send_auth()
                    self.send_header("Content-Type", "text/html")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                name = self.path.lstrip("/")
                if name in tc.remote_files:
                    data = tc.remote_files[name]
                    ct = tc.content_types.get(name, "application/octet-stream")
                    self.send_response(200)
                    self._maybe_send_auth()
                    self.send_header("Content-Type", ct)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return

                self.send_response(404)
                self.end_headers()

        self.capture_httpd = ThreadingHTTPServer(("127.0.0.1", 0), CaptureHandler)
        self.capture_port = self.capture_httpd.server_address[1]
        self.capture_thread = threading.Thread(
            target=self.capture_httpd.serve_forever, daemon=True
        )
        self.capture_thread.start()

        self._orig_deck_token = deck_server.AUTH_TOKEN
        self._orig_base = usb_pull.BASE
        self._orig_out = usb_pull.OUT
        self._orig_state = usb_pull.STATE
        self._orig_state_file = usb_pull.STATE_FILE
        self._orig_token_file = usb_pull.TOKEN_FILE
        self._orig_cap = usb_pull.CAP
        self._orig_last_sync_status = usb_pull._last_sync_status
        self._orig_env_token = os.environ.get("USB_PULL_TOKEN")

        deck_server.AUTH_TOKEN = self.deck_auth_token
        os.environ["USB_PULL_TOKEN"] = self.usb_token
        usb_pull.BASE = f"http://127.0.0.1:{self.capture_port}/"
        usb_pull.OUT = self.out_dir
        usb_pull.STATE = self.state_file
        usb_pull.STATE_FILE = usb_pull._DEFAULT_STATE
        usb_pull.TOKEN_FILE = os.path.join(self.tmpdir, "missing_token")
        usb_pull.CAP = 250 * 1024 * 1024
        usb_pull._last_sync_status = None

    def tearDown(self):
        self.capture_httpd.shutdown()
        self.capture_httpd.server_close()
        deck_server.AUTH_TOKEN = self._orig_deck_token
        usb_pull.BASE = self._orig_base
        usb_pull.OUT = self._orig_out
        usb_pull.STATE = self._orig_state
        usb_pull.STATE_FILE = self._orig_state_file
        usb_pull.TOKEN_FILE = self._orig_token_file
        usb_pull.CAP = self._orig_cap
        usb_pull._last_sync_status = self._orig_last_sync_status
        if self._orig_env_token is None:
            os.environ.pop("USB_PULL_TOKEN", None)
        else:
            os.environ["USB_PULL_TOKEN"] = self._orig_env_token
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_selfpull_rejected_logged_and_leaves_files_untouched(self):
        with mock.patch.object(deck_server, "evt") as mock_evt, \
             mock.patch.object(deck_server.urllib.request, "urlopen") as mock_urlopen:
            res = deck_server.do_action(
                {"action": "selfpull"}, auth_token=self.deck_auth_token
            )

        self.assertFalse(res["ok"])
        err = res.get("err", "").lower()
        self.assertIn("deprecated", err)
        self.assertIn("adb", err)
        self.assertIn("ssh", err)
        mock_urlopen.assert_not_called()
        mock_evt.assert_called_once()
        self.assertEqual(mock_evt.call_args[0][0], "CTRL")
        self.assertIn("selfpull", mock_evt.call_args[0][1].lower())

    def test_selfpull_via_http_post_api_action(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            with mock.patch.object(deck_server, "evt") as mock_evt, \
                 mock.patch.object(deck_server, "append_actlog"):
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/action",
                    data=json.dumps({"action": "selfpull"}).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "X-Deck-Token": self.deck_auth_token,
                    },
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    body = json.loads(resp.read().decode("utf-8"))
            self.assertFalse(body["ok"])
            self.assertIn("adb", body["err"].lower())
            self.assertIn("ssh", body["err"].lower())
            mock_evt.assert_called_once()
        finally:
            server.shutdown()
            server.server_close()

    def test_sync_captures_pulls_valid_pcap_and_dlf_atomically(self):
        pcap_bytes = _make_valid_pcap(96)
        dlf_bytes = _make_valid_dlf(64)
        self.remote_files = {
            "lte_001.pcap": pcap_bytes,
            "lte_002.dlf": dlf_bytes,
        }

        with mock.patch.object(deck_server, "evt") as mock_evt:
            res = deck_server.do_action(
                {"action": "sync_captures"}, auth_token=self.deck_auth_token
            )

        self.assertTrue(res["ok"])
        self.assertEqual(res["pulled"], 2)
        self.assertEqual(res["files"], 2)
        self.assertEqual(res["status"], "ok")
        self.assertIn("2 captures", res["msg"])
        mock_evt.assert_called_once()

        with open(os.path.join(self.out_dir, "lte_001.pcap"), "rb") as fh:
            self.assertEqual(fh.read(), pcap_bytes)
        with open(os.path.join(self.out_dir, "lte_002.dlf"), "rb") as fh:
            self.assertEqual(fh.read(), dlf_bytes)
        leftover_parts = [
            f for f in os.listdir(self.out_dir) if f.endswith(".part")
        ]
        self.assertEqual(leftover_parts, [])

        with open(self.state_file, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        self.assertEqual(st["status"], "ok")
        self.assertEqual(st["pulled"], 2)
        self.assertEqual(st["files"], 2)

        # Second sync reports up to date
        with mock.patch.object(deck_server, "evt"):
            res2 = deck_server.do_action(
                {"action": "sync_captures"}, auth_token=self.deck_auth_token
            )
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["pulled"], 0)
        self.assertIn("up to date", res2["msg"])

    def test_sync_captures_channel_down_returns_structured_error(self):
        # Pick an unused localhost port so connection is refused immediately
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            closed_port = s.getsockname()[1]
        usb_pull.BASE = f"http://127.0.0.1:{closed_port}/"

        with mock.patch.object(deck_server, "evt"):
            res = deck_server.do_action(
                {"action": "sync_captures"}, auth_token=self.deck_auth_token
            )

        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "channel_down")
        self.assertIn("8099", res["err"])
        with open(self.state_file, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        self.assertEqual(st["status"], "channel_down")

    def test_sync_captures_stale_unauthenticated_html_tunnel_rejected(self):
        self.send_auth = False
        self.listing_body = b"<!DOCTYPE html><html><title>GHOST DECK</title></html>"

        with mock.patch.object(deck_server, "evt"):
            res = deck_server.do_action(
                {"action": "sync_captures"}, auth_token=self.deck_auth_token
            )

        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "channel_down")
        self.assertIn("8099", res["err"])
        self.assertEqual(os.listdir(self.out_dir), [])

    def test_sync_captures_rejects_html_and_empty_capture_payloads(self):
        self.remote_files = {
            "html_ct.pcap": b"<!DOCTYPE html><html><body>Ghost Deck</body></html>",
            "html_body.dlf": b"   <!doctype html><html><body>Wrong Service</body></html>",
            "empty.pcap": b"",
        }
        self.content_types = {
            "html_ct.pcap": "text/html; charset=utf-8",
            "html_body.dlf": "application/octet-stream",
            "empty.pcap": "application/octet-stream",
        }

        with mock.patch.object(deck_server, "evt"):
            res = deck_server.do_action(
                {"action": "sync_captures"}, auth_token=self.deck_auth_token
            )

        self.assertFalse(res["ok"])
        self.assertEqual(res["pulled"], 0)
        self.assertEqual(res["errors"], 3)
        self.assertTrue(res["err"])
        self.assertEqual(os.listdir(self.out_dir), [])

        # Also test individual HTML and empty error messages directly
        self.remote_files = {
            "only_html.dlf": b"<!DOCTYPE html><html><body>Stale 8099</body></html>",
        }
        self.content_types = {"only_html.dlf": "application/octet-stream"}
        res_html = usb_pull.sync_detailed()
        self.assertFalse(res_html["ok"])
        self.assertIn("HTML", res_html["err"])
        self.assertEqual(os.listdir(self.out_dir), [])

        self.remote_files = {"only_empty.pcap": b""}
        self.content_types = {"only_empty.pcap": "application/octet-stream"}
        res_empty = usb_pull.sync_detailed()
        self.assertFalse(res_empty["ok"])
        self.assertIn("Empty", res_empty["err"])
        self.assertEqual(os.listdir(self.out_dir), [])

    def test_sync_captures_busy_lock_prevents_overlap(self):
        acquired = deck_server._SYNC_CAPTURES_LOCK.acquire(blocking=False)
        self.assertTrue(acquired)
        try:
            with mock.patch.object(deck_server, "evt") as mock_evt:
                res = deck_server.do_action(
                    {"action": "sync_captures"}, auth_token=self.deck_auth_token
                )
            self.assertFalse(res["ok"])
            self.assertTrue(res["busy"])
            self.assertIn("in progress", res["err"])
            mock_evt.assert_called_once()
        finally:
            deck_server._SYNC_CAPTURES_LOCK.release()

    def test_watchdog_and_supervisors_target_canonical_lte_watch_path(self):
        with open(os.path.join(DECK_DIR, "deck_watchdog.sh"), "r", encoding="utf-8") as fh:
            wd = fh.read()
        self.assertIn("lte/lte_watch", wd)
        self.assertNotRegex(wd, r'(?<!lte/)lte_watch\.py')

        with open(os.path.join(DECK_DIR, "deck_supervisor.py"), "r", encoding="utf-8") as fh:
            sup = fh.read()
        self.assertIn("lte/lte_watch.py", sup)

        with open(
            os.path.join(REPO_ROOT, "boot", "stage2-service.sh"), "r", encoding="utf-8"
        ) as fh:
            s2 = fh.read()
        self.assertIn("/root/deck/lte/lte_watch.py", s2)

        self.assertEqual(deck_server.DAEMON_NAMES.get("lte_watch"), "lte/lte_watch.py")

    def test_index_html_replaces_selfpull_with_sync_captures(self):
        with open(os.path.join(DECK_DIR, "index.html"), "r", encoding="utf-8") as fh:
            html = fh.read()
        self.assertIn(
            '["sync_captures","SYNC CAPTURES","fetch latest LTE captures from i9"]',
            html,
        )
        self.assertNotIn('"selfpull"', html)
        self.assertNotIn("SELF-PULL", html)


class TestSyncCapturesUI(unittest.TestCase):
    """Headless browser verification of SYNC CAPTURES button and error toasts."""

    @classmethod
    def setUpClass(cls):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:  # pragma: no cover
            raise unittest.SkipTest(f"playwright unavailable: {exc}")
        cls._pw = sync_playwright().start()
        cls._browser = cls._pw.chromium.launch(headless=True)

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "_browser"):
            cls._browser.close()
        if hasattr(cls, "_pw"):
            cls._pw.stop()

    def test_sync_captures_button_and_toasts(self):
        html_path = os.path.join(DECK_DIR, "index.html")
        with open(html_path, "rb") as fh:
            index_bytes = fh.read()

        action_response = {"status": 200, "body": {"ok": True, "pulled": 2, "msg": "pulled 2 captures"}}
        received_actions = []

        class UIHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                path = self.path.split("?", 1)[0]
                if path in ("/", "/index.html"):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(index_bytes)))
                    self.end_headers()
                    self.wfile.write(index_bytes)
                    return
                body = b"{}"
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                n = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(n) if n else b"{}"
                try:
                    received_actions.append(json.loads(raw.decode("utf-8")))
                except Exception:
                    pass
                body = json.dumps(action_response["body"]).encode("utf-8")
                self.send_response(action_response["status"])
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), UIHandler)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        ctx = self._browser.new_context(viewport={"width": 1280, "height": 800})
        try:
            page = ctx.new_page()
            page.goto(f"http://127.0.0.1:{port}/?boot=0&noboot=1", wait_until="domcontentloaded")
            page.evaluate(
                "() => { var bz = document.getElementById('bootz'); if (bz) bz.remove(); "
                "var sp = document.getElementById('splash'); if (sp) sp.remove(); "
                "if (typeof setView === 'function') setView('act'); }"
            )
            btn = page.locator('#actGrid [data-a="sync_captures"]')
            self.assertEqual(btn.count(), 1)
            self.assertEqual(btn.text_content().strip(), "SYNC CAPTURES")
            self.assertEqual(page.locator('#actGrid [data-a="selfpull"]').count(), 0)
            legend = page.locator(
                '#actGrid .actcell:has([data-a="sync_captures"]) .legend'
            ).text_content().strip()
            self.assertEqual(legend, "fetch latest LTE captures from i9")

            # Success toast
            btn.click()
            page.wait_for_function(
                "() => document.getElementById('toast').textContent.indexOf('pulled 2 captures') !== -1",
                timeout=5000,
            )
            self.assertEqual(
                page.locator("#toast").text_content().strip(),
                "SYNC CAPTURES: pulled 2 captures",
            )
            self.assertEqual(received_actions[-1], {"action": "sync_captures"})

            # Error toast on ok: false
            action_response["status"] = 200
            action_response["body"] = {
                "ok": False,
                "status": "channel_down",
                "err": "port 8099 returned invalid or unauthenticated data",
            }
            btn.click()
            page.wait_for_function(
                "() => document.getElementById('toast').textContent.indexOf('ERR port 8099') !== -1",
                timeout=5000,
            )
            self.assertEqual(
                page.locator("#toast").text_content().strip(),
                "SYNC CAPTURES: ERR port 8099 returned invalid or unauthenticated data",
            )

            # Error toast on HTTP 500
            action_response["status"] = 500
            action_response["body"] = {"ok": False, "err": "sync crash"}
            btn.click()
            page.wait_for_function(
                "() => document.getElementById('toast').textContent.indexOf('ERR sync crash') !== -1",
                timeout=5000,
            )
            self.assertEqual(
                page.locator("#toast").text_content().strip(),
                "SYNC CAPTURES: ERR sync crash",
            )
        finally:
            ctx.close()
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()
