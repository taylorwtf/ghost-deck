#!/usr/bin/env python3
"""Unit and integration tests for replacing selfpull with sync_captures."""

import hashlib
import hmac
import json
import os
import re
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import usb_pull  # noqa: E402


def _init_test_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS notes (key TEXT PRIMARY KEY, txt TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS events (ts REAL, src TEXT, kind TEXT, data TEXT)")
    conn.commit()
    conn.close()


def _make_valid_pcap(total_size=128):
    hdr = b"\xd4\xc3\xb2\xa1" + struct.pack("<HHlIII", 2, 4, 0, 0, 65535, 1)
    return hdr + (b"\x11" * max(0, total_size - len(hdr)))


def _make_valid_dlf(total_size=128, log_code=0xB0C0):
    rec_len = min(total_size, 65535)
    hdr = struct.pack("<HHQ", rec_len, log_code, 0x1000000000)
    return hdr + (b"\x22" * max(0, total_size - len(hdr)))


def _resp_hmac(token, path, nonce):
    msg = f"RESP:{path}:{nonce}".encode("utf-8")
    return hmac.new(token.encode("utf-8"), msg, hashlib.sha256).hexdigest()


class _FakeCaptureHost:
    def __init__(self, routes, token=None, auth=True, content_types=None):
        self.routes = dict(routes)
        self.token = token
        self.auth = auth
        self.content_types = dict(content_types or {})
        self.requests = []
        host = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                host.requests.append(self.path)
                if self.path not in host.routes:
                    self.send_response(404)
                    self.end_headers()
                    return
                body = host.routes[self.path]
                self.send_response(200)
                if host.auth and host.token:
                    nonce = self.headers.get(usb_pull.HEADER_NONCE, "")
                    self.send_header(
                        usb_pull.HEADER_AUTH,
                        _resp_hmac(host.token, self.path, nonce),
                    )
                default_ct = "text/html" if self.path == "/" else "application/octet-stream"
                ct = host.content_types.get(self.path, default_ct)
                self.send_header("Content-Type", ct)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}/"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)


class TestSyncCapturesAndSelfpull(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_sync_captures_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_test_db(self.db_path)

        self.out_dir = os.path.join(self.tmpdir, "usb_ring")
        self.state_file = os.path.join(self.tmpdir, "usb_pull_state.json")
        self.deck_token = "deck-test-token-0123456789abcdef0123456789"
        self.pull_token = "usb-pull-secret-token-0123456789abcdef"

        self._orig_rfdb = deck_server.RFDB
        self._orig_deck_token = deck_server.AUTH_TOKEN
        self._orig_usb = {
            "BASE": usb_pull.BASE,
            "OUT": usb_pull.OUT,
            "STATE": usb_pull.STATE,
            "STATE_FILE": usb_pull.STATE_FILE,
            "CAP": usb_pull.CAP,
        }
        self._orig_env_pull_tok = os.environ.get("USB_PULL_TOKEN")

        deck_server.RFDB = self.db_path
        deck_server.AUTH_TOKEN = self.deck_token
        os.environ["USB_PULL_TOKEN"] = self.pull_token
        usb_pull.OUT = self.out_dir
        usb_pull.STATE = self.state_file
        usb_pull.STATE_FILE = self.state_file
        usb_pull.CAP = 250 * 1024 * 1024

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)
        deck_server.RFDB = self._orig_rfdb
        deck_server.AUTH_TOKEN = self._orig_deck_token
        for k, v in self._orig_usb.items():
            setattr(usb_pull, k, v)
        if self._orig_env_pull_tok is None:
            os.environ.pop("USB_PULL_TOKEN", None)
        else:
            os.environ["USB_PULL_TOKEN"] = self._orig_env_pull_tok
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _post_action(self, payload):
        req = urllib.request.Request(
            self.base_url + "/api/action",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.deck_token}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def _get_ctrl_events(self):
        with deck_server.LOCK:
            return [
                e for e in list(deck_server.STATE.get("last_evt", []))
                if e.get("src") == "CTRL"
            ]

    # ------------------------------------------------------------------
    # 1. Deprecated selfpull rejection
    # ------------------------------------------------------------------
    def test_selfpull_action_rejected_logged_and_leaves_files_untouched(self):
        # Record mtimes/sizes of live deck files to confirm nothing is touched
        tracked = [
            "deck_server.py",
            "usb_pull.py",
            "index.html",
            "lte_decode.py",
            "rf_collector.py",
            "rf_watchdog.py",
        ]
        before = {
            name: (
                os.stat(os.path.join(DECK_DIR, name)).st_mtime_ns,
                os.stat(os.path.join(DECK_DIR, name)).st_size,
            )
            for name in tracked
        }

        status, body = self._post_action({"action": "selfpull"})
        self.assertEqual(status, 200)
        self.assertIs(body.get("ok"), False)
        err = body.get("err", "")
        self.assertIn("deprecated", err.lower())
        self.assertIn("ADB", err)
        self.assertIn("SSH", err)

        events = self._get_ctrl_events()
        self.assertTrue(
            any("selfpull" in e.get("msg", "").lower() and "blocked" in e.get("msg", "").lower() for e in events),
            f"Expected blocked selfpull event in {events}",
        )

        after = {
            name: (
                os.stat(os.path.join(DECK_DIR, name)).st_mtime_ns,
                os.stat(os.path.join(DECK_DIR, name)).st_size,
            )
            for name in tracked
        }
        self.assertEqual(before, after)

    # ------------------------------------------------------------------
    # 2. sync_captures success (atomic .pcap + .dlf pull + state update)
    # ------------------------------------------------------------------
    def test_sync_captures_pulls_valid_pcap_and_dlf_atomically(self):
        pcap_bytes = _make_valid_pcap(256)
        dlf_bytes = _make_valid_dlf(512)
        host = _FakeCaptureHost(
            {
                "/": b'<a href="c1.pcap">c1.pcap</a><a href="c2.dlf">c2.dlf</a>',
                "/c1.pcap": pcap_bytes,
                "/c2.dlf": dlf_bytes,
            },
            token=self.pull_token,
            auth=True,
        )
        try:
            usb_pull.BASE = host.base_url
            status, body = self._post_action({"action": "sync_captures"})
            self.assertEqual(status, 200)
            self.assertIs(body.get("ok"), True)
            self.assertEqual(body.get("status"), "ok")
            self.assertEqual(body.get("pulled"), 2)
            self.assertEqual(body.get("files"), 2)
            self.assertIn("2", body.get("msg", ""))

            self.assertEqual(sorted(os.listdir(self.out_dir)), ["c1.pcap", "c2.dlf"])
            with open(os.path.join(self.out_dir, "c1.pcap"), "rb") as fh:
                self.assertEqual(fh.read(), pcap_bytes)
            with open(os.path.join(self.out_dir, "c2.dlf"), "rb") as fh:
                self.assertEqual(fh.read(), dlf_bytes)

            with open(self.state_file, "r", encoding="utf-8") as fh:
                st = json.load(fh)
            self.assertEqual(st["status"], "ok")
            self.assertEqual(st["pulled"], 2)
            self.assertEqual(st["files"], 2)
        finally:
            host.close()

    # ------------------------------------------------------------------
    # 3. sync_captures failure modes: channel down & stale HTML payloads
    # ------------------------------------------------------------------
    def test_sync_captures_reports_channel_down_when_port_unreachable(self):
        # Grab an unused port then close it immediately
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        unused_port = sock.getsockname()[1]
        sock.close()

        usb_pull.BASE = f"http://127.0.0.1:{unused_port}/"
        status, body = self._post_action({"action": "sync_captures"})
        self.assertEqual(status, 200)
        self.assertIs(body.get("ok"), False)
        self.assertEqual(body.get("status"), "channel_down")
        self.assertIn("8099", body.get("err", ""))
        self.assertEqual(os.listdir(self.out_dir), [])

        with open(self.state_file, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        self.assertEqual(st["status"], "channel_down")

    def test_sync_captures_rejects_stale_unauthenticated_html_service(self):
        # Simulates stale `adb reverse tcp:8099 tcp:8400` serving deck index.html
        stale_html = b"<!DOCTYPE html><html><head><title>GHOST DECK</title></head><body>UI</body></html>"
        host = _FakeCaptureHost(
            {"/": stale_html},
            token=None,
            auth=False,
            content_types={"/": "text/html; charset=utf-8"},
        )
        try:
            usb_pull.BASE = host.base_url
            status, body = self._post_action({"action": "sync_captures"})
            self.assertEqual(status, 200)
            self.assertIs(body.get("ok"), False)
            self.assertEqual(body.get("status"), "channel_down")
            self.assertIn("8099", body.get("err", ""))
            self.assertEqual(os.listdir(self.out_dir), [])
        finally:
            host.close()

    def test_sync_captures_rejects_empty_and_large_html_payloads_before_rename(self):
        # Even if a server is authenticated, HTML (including large >=10KiB <!DOCTYPE html>
        # whose first two bytes '<!' = 8508 would otherwise look like a DLF record length)
        # and 0-byte empty responses must be rejected before os.replace().
        large_html = b"<!DOCTYPE html><html><body>" + (b"x" * 12000) + b"</body></html>"
        host = _FakeCaptureHost(
            {
                "/": (
                    b'<a href="empty.pcap">empty.pcap</a>'
                    b'<a href="html_ct.pcap">html_ct.pcap</a>'
                    b'<a href="large_html.dlf">large_html.dlf</a>'
                ),
                "/empty.pcap": b"",
                "/html_ct.pcap": b"<html><body>error</body></html>",
                "/large_html.dlf": large_html,
            },
            token=self.pull_token,
            auth=True,
            content_types={
                "/empty.pcap": "application/octet-stream",
                "/html_ct.pcap": "text/html; charset=utf-8",
                "/large_html.dlf": "application/octet-stream",
            },
        )
        try:
            usb_pull.BASE = host.base_url
            status, body = self._post_action({"action": "sync_captures"})
            self.assertEqual(status, 200)
            self.assertIs(body.get("ok"), False)
            self.assertEqual(body.get("status"), "invalid_payload")
            self.assertEqual(body.get("pulled"), 0)
            self.assertEqual(len(body.get("rejected", [])), 3)
            self.assertIn("invalid data", body.get("err", "").lower())
            # No bad files and no leftover .part files
            self.assertEqual(os.listdir(self.out_dir), [])
        finally:
            host.close()

    def test_sync_captures_auth_unconfigured_returns_error(self):
        os.environ.pop("USB_PULL_TOKEN", None)
        orig_tf = usb_pull.TOKEN_FILE
        usb_pull.TOKEN_FILE = os.path.join(self.tmpdir, "missing_token")
        try:
            status, body = self._post_action({"action": "sync_captures"})
            self.assertEqual(status, 200)
            self.assertIs(body.get("ok"), False)
            self.assertEqual(body.get("status"), "auth_unconfigured")
            self.assertIn("token", body.get("err", "").lower())
        finally:
            usb_pull.TOKEN_FILE = orig_tf

    # ------------------------------------------------------------------
    # 4. UI control mapping, act() toast error handling, and watchdog path
    # ------------------------------------------------------------------
    def test_index_html_maps_sync_captures_and_removes_selfpull_button(self):
        with open(os.path.join(DECK_DIR, "index.html"), "r", encoding="utf-8") as fh:
            html_src = fh.read()
        self.assertIn(
            '["sync_captures","SYNC CAPTURES","fetch latest LTE captures from i9"]',
            html_src,
        )
        self.assertNotIn('"selfpull"', html_src)
        self.assertNotIn('"SELF-PULL"', html_src)

    def test_act_function_displays_server_errors_and_success_counts(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        with open(os.path.join(DECK_DIR, "index.html"), "r", encoding="utf-8") as fh:
            html_src = fh.read()
        m = re.search(
            r"function act\(a,label\)\{.*?\n\}\)\.catch\(function\(e\)\{.*?\}\);\}",
            html_src,
            re.S,
        )
        self.assertIsNotNone(m, "Could not locate act() in deck/index.html")
        act_src = m.group(0)

        script = f"""
const toasts = [];
function toast(t) {{ toasts.push(t); }}
let nextResp = null;
function fetch(url, opts) {{ return Promise.resolve(nextResp); }}
{act_src}

async function run() {{
  nextResp = {{ ok: true, status: 200, text: () => Promise.resolve(JSON.stringify({{ ok: true, pulled: 2, msg: "pulled 2 captures (2 in ring)" }})) }};
  act("sync_captures", "SYNC CAPTURES");
  await new Promise(r => setTimeout(r, 20));

  nextResp = {{ ok: true, status: 200, text: () => Promise.resolve(JSON.stringify({{ ok: false, err: "port 8099 channel down or returned invalid data" }})) }};
  act("sync_captures", "SYNC CAPTURES");
  await new Promise(r => setTimeout(r, 20));

  nextResp = {{ ok: false, status: 500, text: () => Promise.resolve("<html>500</html>") }};
  act("sync_captures", "SYNC CAPTURES");
  await new Promise(r => setTimeout(r, 20));

  console.log(JSON.stringify(toasts));
}}
run();
"""
        proc = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True)
        toasts = json.loads(proc.stdout.strip())
        self.assertEqual(len(toasts), 3)
        self.assertEqual(toasts[0], "SYNC CAPTURES: pulled 2 captures (2 in ring)")
        self.assertEqual(
            toasts[1],
            "SYNC CAPTURES: ERR port 8099 channel down or returned invalid data",
        )
        self.assertEqual(toasts[2], "SYNC CAPTURES: ERR HTTP 500")

    def test_deck_watchdog_targets_canonical_lte_watch_path(self):
        with open(os.path.join(DECK_DIR, "deck_watchdog.sh"), "r", encoding="utf-8") as fh:
            wd_src = fh.read()
        self.assertIn("lte/lte_watch", wd_src)
        self.assertNotIn(" rf_watchdog lte_watch ", wd_src)


if __name__ == "__main__":
    unittest.main()
