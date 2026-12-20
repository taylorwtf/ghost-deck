"""Regression tests for POST routing guards, action failure receipts, and ACT view rendering/polling."""

import http.server
import json
import os
import shutil
import socket
import socketserver
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

from playwright.sync_api import sync_playwright

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")
sys.path.insert(0, DECK_DIR)

import deck_server


def _init_test_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS notes (key TEXT PRIMARY KEY, txt TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS rssi_hist (key TEXT, ts REAL, v REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS cells (ts REAL, sim TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS gnss (ts REAL, lat REAL, lon REAL, alt REAL, sats INT, cn0 REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS events (ts REAL, src TEXT, kind TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS phy (ts REAL, rssi REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS mib (ts REAL, json TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS sib1 (ts REAL, pci INT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS ring_manifest (path TEXT, size INT, sha TEXT, ts REAL)")
    conn.commit()
    conn.close()


class TestPostRoutingAndActionReceipts(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_action_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_test_db(self.db_path)
        self.actlog_path = os.path.join(self.tmpdir, "actlog.jsonl")
        self.acks_file = os.path.join(self.tmpdir, "acks.json")
        self.token = "action-receipt-test-token-0123456789abcdef"

        self._orig_rfdb = deck_server.RFDB
        self._orig_actlog = deck_server.ACTLOG_JSONL
        self._orig_acks = deck_server.ACKS_FILE
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_webhook = deck_server.WEBHOOK_URL

        deck_server.RFDB = self.db_path
        deck_server.ACTLOG_JSONL = self.actlog_path
        deck_server.ACKS_FILE = self.acks_file
        deck_server.AUTH_TOKEN = self.token
        deck_server.WEBHOOK_URL = ""
        deck_server._ACTLOG_TAILER.reset()

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        deck_server.RFDB = self._orig_rfdb
        deck_server.ACTLOG_JSONL = self._orig_actlog
        deck_server.ACKS_FILE = self._orig_acks
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.WEBHOOK_URL = self._orig_webhook
        deck_server._ACTLOG_TAILER.reset()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _post_raw(self, path, raw_bytes, content_type="application/json"):
        req = urllib.request.Request(
            self.base_url + path,
            data=raw_bytes,
            headers={
                "Content-Type": content_type,
                "Authorization": f"Bearer {self.token}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def _post_json(self, path, payload):
        return self._post_raw(path, json.dumps(payload).encode("utf-8"))

    def _get_actlog(self):
        req = urllib.request.Request(
            f"{self.base_url}/api/actlog",
            headers={"Authorization": f"Bearer {self.token}"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def _raw_http_post(self, path, content_length_hdr, body_bytes=b""):
        raw = (
            f"POST {path} HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{self.port}\r\n"
            f"Authorization: Bearer {self.token}\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: {content_length_hdr}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode() + body_bytes
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            sock.sendall(raw)
            chunks = []
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                chunks.append(chunk)
        resp = b"".join(chunks).decode("utf-8", errors="replace")
        head, _, body = resp.partition("\r\n\r\n")
        status_code = int(head.splitlines()[0].split()[1])
        return status_code, json.loads(body)

    def _read_receipts_file(self):
        if not os.path.exists(self.actlog_path):
            return []
        with open(self.actlog_path, "r", encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def test_unknown_post_paths_return_404_without_receipts(self):
        for path in ("/api/unknown", "/api/act", "/api/action/extra", "/does-not-exist"):
            status, body = self._post_json(path, {"action": "watch_add", "key": "k1"})
            self.assertEqual(status, 404, f"Expected 404 for POST {path}, got {status}")
            self.assertEqual(body, {"ok": False, "err": "not_found"})

        # Unknown path with empty body also returns 404
        status, body = self._raw_http_post("/api/unknown", "0")
        self.assertEqual(status, 404)
        self.assertEqual(body, {"ok": False, "err": "not_found"})

        self.assertEqual(self._read_receipts_file(), [])
        get_status, rows = self._get_actlog()
        self.assertEqual(get_status, 200)
        self.assertEqual(rows, [])

    def test_invalid_action_payloads_return_400_without_receipts(self):
        # Empty body (Content-Length: 0)
        status, body = self._raw_http_post("/api/action", "0")
        self.assertEqual(status, 400)
        self.assertFalse(body.get("ok"))

        # Negative and non-numeric Content-Length headers
        for bad_len in ("-1", "-42", "abc"):
            status, body = self._raw_http_post("/api/action", bad_len)
            self.assertEqual(status, 400, f"Expected 400 for Content-Length: {bad_len}")
            self.assertFalse(body.get("ok"))

        # Malformed JSON and invalid UTF-8
        for bad_raw in (b"{not-valid-json", b"\xff\xfe"):
            status, body = self._post_raw("/api/action", bad_raw)
            self.assertEqual(status, 400)
            self.assertFalse(body.get("ok"))

        # Non-dict JSON payloads
        for bad_raw in (b"[]", b'["watch_add"]', b'"hello"', b"123", b"null", b"true"):
            status, body = self._post_raw("/api/action", bad_raw)
            self.assertEqual(status, 400, f"Expected 400 for non-dict payload {bad_raw!r}")
            self.assertFalse(body.get("ok"))

        self.assertEqual(self._read_receipts_file(), [])
        _, rows = self._get_actlog()
        self.assertEqual(rows, [])

    def test_failing_actions_return_200_and_write_failure_receipts(self):
        # 1. brightness with invalid int value (ValueError)
        status, body = self._post_json("/api/action", {"action": "brightness", "value": "not-a-number"})
        self.assertEqual(status, 200)
        self.assertFalse(body.get("ok"))
        self.assertTrue(body.get("err"))

        # 2. watch_add when SQLite DB write fails
        with mock.patch("deck_server.wr_db", side_effect=sqlite3.OperationalError("database is locked")):
            status, body = self._post_json("/api/action", {"action": "watch_add", "key": "w:fail"})
        self.assertEqual(status, 200)
        self.assertFalse(body.get("ok"))
        self.assertIn("database is locked", body.get("err", ""))

        # 3. reload_kiosk when subprocess fails
        with mock.patch("deck_server.subprocess.run", side_effect=FileNotFoundError("/system/bin/am missing")):
            status, body = self._post_json("/api/action", {"action": "reload_kiosk"})
        self.assertEqual(status, 200)
        self.assertFalse(body.get("ok"))
        self.assertIn("/system/bin/am missing", body.get("err", ""))

        # 4. webhook when network call fails
        deck_server.WEBHOOK_URL = "http://127.0.0.1:1/hook"
        orig_urlopen = urllib.request.urlopen

        def _fail_webhook_only(req, *args, **kwargs):
            url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
            if url == deck_server.WEBHOOK_URL:
                raise urllib.error.URLError("connection refused")
            return orig_urlopen(req, *args, **kwargs)

        with mock.patch("urllib.request.urlopen", side_effect=_fail_webhook_only):
            status, body = self._post_json("/api/action", {"action": "webhook"})
        self.assertEqual(status, 200)
        self.assertFalse(body.get("ok"))
        self.assertIn("connection refused", body.get("err", ""))

        receipts = self._read_receipts_file()
        self.assertEqual(len(receipts), 4)
        self.assertEqual(
            [r["action"] for r in receipts],
            ["brightness", "watch_add", "reload_kiosk", "webhook"],
        )
        for r in receipts:
            self.assertIs(r["result"]["ok"], False)
            self.assertTrue(r["result"].get("err"))

        get_status, api_rows = self._get_actlog()
        self.assertEqual(get_status, 200)
        self.assertEqual(len(api_rows), 4)
        self.assertEqual([r["action"] for r in api_rows], ["brightness", "watch_add", "reload_kiosk", "webhook"])

    def test_actlog_write_failure_does_not_prevent_http_response(self):
        deck_server.ACTLOG_JSONL = os.path.join(self.tmpdir, "nonexistent_dir", "actlog.jsonl")
        status, body = self._post_json("/api/action", {"action": "watch_add", "key": "w:io-resilient"})
        self.assertEqual(status, 200)
        self.assertEqual(body, {"ok": True})

    def test_existing_post_endpoints_and_successful_actions_preserved(self):
        # Successful /api/action calls write ok: True receipts
        status, body = self._post_json("/api/action", {"action": "watch_add", "key": "w:ok1"})
        self.assertEqual(status, 200)
        self.assertEqual(body, {"ok": True})

        status, body = self._post_json("/api/action", {"action": "note_set", "key": "w:ok1", "txt": "hello"})
        self.assertEqual(status, 200)
        self.assertEqual(body, {"ok": True})

        status, body = self._post_json("/api/action", {"action": "watch_del", "key": "w:ok1"})
        self.assertEqual(status, 200)
        self.assertEqual(body, {"ok": True})

        # Existing /api/ack endpoint still works
        status, body = self._post_json("/api/ack", {"id": "alert-1", "state": "ACK"})
        self.assertEqual(status, 200)
        self.assertTrue(body.get("ok"))
        self.assertEqual(body["acks"]["alert-1"], "ACK")

        receipts = self._read_receipts_file()
        self.assertEqual([r["action"] for r in receipts], ["watch_add", "note_set", "watch_del"])
        self.assertTrue(all(r["result"]["ok"] is True for r in receipts))


class _QuietDeckHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=DECK_DIR, **kwargs)

    def log_message(self, format, *args):
        pass


class _ReusableTCPServer(socketserver.TCPServer):
    allow_reuse_address = True


class TestActViewRenderingAndPolling(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = _ReusableTCPServer(("127.0.0.1", 0), _QuietDeckHandler)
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

    def _make_receipts(self, count=30):
        now = time.time()
        rows = []
        for idx in range(count):
            ok = idx % 3 != 0
            rows.append(
                {
                    "ts": now - (count - idx) * 10,
                    "action": f"act_{idx:02d}",
                    "params": {},
                    "result": {"ok": True, "v": idx} if ok else {"ok": False, "err": f"boom_{idx:02d}"},
                }
            )
        return rows

    def _new_page(self, actlog_fn):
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
            window.__REGISTERED_INTERVALS__ = [];
            var _origSetInterval = window.setInterval;
            window.setInterval = function(fn, ms) {
                window.__REGISTERED_INTERVALS__.push({fn: fn, ms: ms, src: String(fn)});
                return _origSetInterval.apply(window, arguments);
            };
            """
        )

        def handle_api(route):
            url = route.request.url
            if "/api/actlog" in url:
                body = actlog_fn()
            elif "/api/meta" in url:
                body = {"watch": [], "occ": {"2.4G": 1, "SUB5": 0, "5G": 1}, "presence_1h": 1}
            elif "/api/estate" in url:
                body = {"battery_pct": 85, "usb_online": "1", "daemons_up": 4, "daemons_total": 4, "rfdb_bytes": 1024, "alerts_n": 0}
            elif "/api/insights" in url:
                body = {"contacts": {}, "arrivals": [], "approaching": [], "receding": []}
            else:
                body = {}
            route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

        page.route("**/api/**", handle_api)
        page.goto(f"http://127.0.0.1:{self.port}/index.html", wait_until="domcontentloaded")
        page.evaluate("var b=document.getElementById('bootz'); if(b) b.style.display='none';")
        return context, page, page_errors

    def test_draw_act_log_renders_all_30_receipts_and_polls_active_tab(self):
        calls = []
        receipts = self._make_receipts(30)

        def actlog_fn():
            calls.append(time.time())
            return receipts

        context, page, page_errors = self._new_page(actlog_fn)
        try:
            # Switch to ACT tab -> single fetch (refreshStaleEndpoints skips because _LAST_FETCH.actLog is fresh)
            page.evaluate("setView('act');")
            page.wait_for_function("document.querySelectorAll('#actLog > div').length === 30")

            row_count = page.evaluate("document.querySelectorAll('#actLog > div').length")
            self.assertEqual(row_count, 30)

            meta_text = page.evaluate("document.getElementById('actLogMeta').textContent")
            self.assertEqual(meta_text, "30 receipts · newest first")

            first_row_text = page.evaluate("document.querySelectorAll('#actLog > div')[0].textContent")
            last_row_text = page.evaluate("document.querySelectorAll('#actLog > div')[29].textContent")
            self.assertIn("act_29", first_row_text)
            self.assertIn("OK", first_row_text)
            self.assertIn("act_00", last_row_text)
            self.assertIn("FAIL", last_row_text)
            self.assertIn("boom_00", last_row_text)

            # _LAST_FETCH.actLog recorded and no duplicate fetch on setView('act')
            last_fetch = page.evaluate("_LAST_FETCH.actLog")
            self.assertIsInstance(last_fetch, (int, float))
            self.assertGreater(last_fetch, 0)
            self.assertEqual(len(calls), 1)

            # refreshStaleEndpoints('act') refreshes once stale
            with page.expect_request("**/api/actlog"):
                page.evaluate("_LAST_FETCH.actLog = Date.now() - 20000; refreshStaleEndpoints('act');")
            page.wait_for_timeout(50)
            self.assertEqual(len(calls), 2)

            # Verify setInterval for drawACTLog is registered and gated on VIEW === "act"
            act_interval_count = page.evaluate(
                "window.__REGISTERED_INTERVALS__.filter(function(x){return x.src.indexOf('drawACTLog')!==-1;}).length"
            )
            self.assertEqual(act_interval_count, 1)

            # Triggering the interval callback while VIEW === 'act' fetches /api/actlog
            with page.expect_request("**/api/actlog"):
                page.evaluate(
                    "window.__REGISTERED_INTERVALS__.filter(function(x){return x.src.indexOf('drawACTLog')!==-1;})[0].fn();"
                )
            page.wait_for_timeout(50)
            self.assertEqual(len(calls), 3)

            # Switching away from ACT tab prevents the interval callback from fetching
            page.evaluate("setView('hud');")
            page.evaluate(
                "window.__REGISTERED_INTERVALS__.filter(function(x){return x.src.indexOf('drawACTLog')!==-1;})[0].fn();"
            )
            page.wait_for_timeout(150)
            self.assertEqual(len(calls), 3)

            self.assertEqual(page_errors, [])
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main()
