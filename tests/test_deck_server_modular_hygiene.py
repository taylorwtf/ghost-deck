#!/usr/bin/env python3
"""Tests for modular deck server dispatch, static asset serving, kiosk hot-reload, and AST hygiene."""

import ast
import hashlib
import http.client
import json
import logging
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
from server import actions, config, logging_util  # noqa: E402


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
    now = time.time()
    conn.execute(
        "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
        ("aa:bb:cc:dd:ee:ff", "TEST_NET", 6, 2437, -55, "WPA2", "TEST", now - 60, now),
    )
    conn.execute("INSERT INTO rssi_hist VALUES (?,?,?)", ("w:aa:bb:cc:dd:ee:ff", now, -55))
    conn.execute("INSERT INTO gnss VALUES (?,?,?,?,?,?)", (now, 37.7749, -122.4194, 15.0, 8, 35.0))
    conn.execute("INSERT INTO ring_manifest VALUES (?,?,?,?)", ("sample.pcap", 8, "abc123", now))
    conn.commit()
    conn.close()


class TestDeckServerModularAndStatic(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_mod_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_test_db(self.db_path)

        self.ring_dir = os.path.join(self.tmpdir, "ring")
        os.makedirs(self.ring_dir, exist_ok=True)
        self.sample_bytes = b"PCAPDATA"
        with open(os.path.join(self.ring_dir, "sample.pcap"), "wb") as fh:
            fh.write(self.sample_bytes)

        self.acks_file = os.path.join(self.tmpdir, "acks.json")
        self.token_file = os.path.join(self.tmpdir, "deck_token")
        self.token = "test-modular-token-0123456789abcdef"
        with open(self.token_file, "w", encoding="utf-8") as fh:
            fh.write(self.token + "\n")
        os.chmod(self.token_file, 0o600)

        self._orig = {
            "RFDB": deck_server.RFDB,
            "RING_DIR": deck_server.RING_DIR,
            "ACKS_FILE": deck_server.ACKS_FILE,
            "AUTH_TOKEN": deck_server.AUTH_TOKEN,
            "DECK_TOKEN_FILE": deck_server.DECK_TOKEN_FILE,
        }
        deck_server.RFDB = self.db_path
        deck_server.RING_DIR = self.ring_dir
        deck_server.ACKS_FILE = self.acks_file
        deck_server.DECK_TOKEN_FILE = self.token_file
        deck_server.AUTH_TOKEN = self.token

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        for k, v in self._orig.items():
            setattr(deck_server, k, v)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _req(self, method, path, body=None, headers=None, auth=True):
        hdrs = dict(headers or {})
        if auth:
            hdrs.setdefault("Authorization", f"Bearer {self.token}")
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8") if isinstance(body, dict) else body
            hdrs.setdefault("Content-Type", "application/json")
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, body=data, headers=hdrs)
            resp = conn.getresponse()
            return resp.status, dict(resp.getheaders()), resp.read()
        finally:
            conn.close()

    def test_entrypoint_is_thin_and_syncs_config_symbols(self):
        with open(os.path.join(DECK_DIR, "deck_server.py"), "r", encoding="utf-8") as fh:
            lines = fh.readlines()
        self.assertLess(len(lines), 100, f"deck_server.py should be < 100 LOC, got {len(lines)}")
        self.assertEqual(config.RFDB, self.db_path)
        self.assertEqual(config.RING_DIR, self.ring_dir)
        self.assertEqual(config.ACKS_FILE, self.acks_file)
        self.assertEqual(config.AUTH_TOKEN, self.token)
        self.assertEqual(config.DECK_TOKEN_FILE, self.token_file)

    def test_index_links_local_static_assets_without_inline_blocks(self):
        status, hdrs, body = self._req("GET", "/", auth=False)
        self.assertEqual(status, 200)
        text = body.decode("utf-8")
        self.assertIn('<link rel="stylesheet" href="/static/styles.css">', text)
        self.assertIn('<script src="/static/app.js"></script>', text)
        self.assertNotIn("<style>", text)
        self.assertNotIn("<script>\n", text)

    def test_static_assets_served_with_mime_types_and_traversal_protection(self):
        status, hdrs, css = self._req("GET", "/static/styles.css", auth=False)
        self.assertEqual(status, 200)
        self.assertTrue(hdrs.get("Content-Type", "").startswith("text/css"))
        self.assertIn(b"#stage", css)

        status, hdrs, js = self._req("GET", "/static/app.js", auth=False)
        self.assertEqual(status, 200)
        self.assertIn("javascript", hdrs.get("Content-Type", ""))
        self.assertIn(b"_readMetaToken", js)

        status, _, _ = self._req("GET", "/static/does_not_exist.js", auth=False)
        self.assertEqual(status, 404)

        for traversal in (
            "/static/../deck_server.py",
            "/static/%2e%2e/deck_server.py",
            "/static/..%2fdeck_server.py",
            "/static/sub/../../deck_server.py",
            "/static/..\\deck_server.py",
        ):
            status, _, body = self._req("GET", traversal, auth=False)
            self.assertIn(status, (403, 404), f"Traversal {traversal} should be blocked, got {status}")
            self.assertNotIn(b"ThreadingHTTPServer", body)

    def test_modular_api_routes_dispatch_cleanly(self):
        for path in (
            "/api/telemetry",
            "/api/meta",
            "/api/stage2",
            "/api/wifi",
            "/api/ring",
            "/api/vault",
            "/api/acks",
            "/api/alerts_export",
            "/api/operator/list",
            "/api/logs",
            "/api/field",
            "/api/insights",
            "/api/hist",
            "/api/hists",
            "/api/contact?key=w:aa:bb:cc:dd:ee:ff",
        ):
            status, _, body = self._req("GET", path)
            self.assertEqual(status, 200, f"GET {path} failed with {status}")
            parsed = json.loads(body.decode("utf-8"))
            self.assertIsNotNone(parsed)

        status, hdrs, csv_body = self._req("GET", "/api/export/wifi")
        self.assertEqual(status, 200)
        self.assertIn("text/csv", hdrs.get("Content-Type", ""))
        self.assertIn(b"TEST_NET", csv_body)

        status, hdrs, geo_body = self._req("GET", "/api/export/geojson")
        self.assertEqual(status, 200)
        self.assertIn("application/geo+json", hdrs.get("Content-Type", ""))
        geo = json.loads(geo_body.decode("utf-8"))
        self.assertEqual(len(geo["features"]), 1)

        status, _, ack_body = self._req("POST", "/api/ack", body={"id": "alert-1", "state": "ACK"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(ack_body)["acks"]["alert-1"], "ACK")

        expected_sha = hashlib.sha256(self.sample_bytes).hexdigest()
        status, _, ver_body = self._req("POST", "/api/verify", body={"name": "sample.pcap", "sha": expected_sha})
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(ver_body)["ok"])


class TestKioskWatchAndLogging(unittest.TestCase):
    def test_kiosk_watch_triggers_on_any_ui_file_change(self):
        tmpdir = tempfile.mkdtemp(prefix="ghost_deck_kiosk_")
        try:
            idx = os.path.join(tmpdir, "index.html")
            css = os.path.join(tmpdir, "styles.css")
            js = os.path.join(tmpdir, "app.js")
            for p in (idx, css, js):
                with open(p, "w", encoding="utf-8") as fh:
                    fh.write("v1")
            watch_paths = (idx, css, js)
            commands = []
            orig_ts = config.LAST_KIOSK_TS[0]
            config.LAST_KIOSK_TS[0] = 0.0
            try:
                m0, reloaded = actions.kiosk_watch_tick(
                    None, {}, watch_paths=watch_paths, runner=lambda cmd, env=None: commands.append(cmd), sleep_fn=lambda _: None
                )
                self.assertFalse(reloaded)
                self.assertEqual(commands, [])

                # Unchanged tick does not reload
                m1, reloaded = actions.kiosk_watch_tick(
                    m0, {}, watch_paths=watch_paths, runner=lambda cmd, env=None: commands.append(cmd), sleep_fn=lambda _: None
                )
                self.assertFalse(reloaded)

                # Modifying each of index.html, styles.css, app.js triggers reload
                last = m1
                for target in (idx, css, js):
                    commands.clear()
                    new_mt = (last[target] or time.time()) + 5.0
                    os.utime(target, (new_mt, new_mt))
                    last, reloaded = actions.kiosk_watch_tick(
                        last, {}, watch_paths=watch_paths, runner=lambda cmd, env=None: commands.append(cmd), sleep_fn=lambda _: None
                    )
                    self.assertTrue(reloaded, f"Expected kiosk reload when {os.path.basename(target)} changed")
                    self.assertGreaterEqual(len(commands), 1)
            finally:
                config.LAST_KIOSK_TS[0] = orig_ts
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_rate_limited_logger_suppresses_bursts(self):
        rl = logging_util.RateLimitedLogger("deck.test.rl", interval=60.0)
        exc = OSError("disk busy")
        self.assertTrue(rl.log("probe", exc, level=logging.DEBUG))
        self.assertFalse(rl.log("probe", exc, level=logging.DEBUG))
        self.assertFalse(rl.log("probe", exc, level=logging.DEBUG))


class TestDeckASTHygiene(unittest.TestCase):
    def _first_party_python_files(self):
        files = []
        for root, _, fnames in os.walk(DECK_DIR):
            if "qcsuper" in root.split(os.sep):
                continue
            for fn in sorted(fnames):
                if fn.endswith(".py"):
                    files.append(os.path.join(root, fn))
        files.sort()
        return files

    def test_zero_unmanaged_open_calls_across_deck(self):
        violations = []
        for path in self._first_party_python_files():
            with open(path, "r", encoding="utf-8") as fh:
                tree = ast.parse(fh.read(), path)
            managed = set()
            for node in ast.walk(tree):
                if isinstance(node, (ast.With, ast.AsyncWith)):
                    for item in node.items:
                        if isinstance(item.context_expr, ast.Call):
                            fn = item.context_expr.func
                            if (isinstance(fn, ast.Name) and fn.id == "open") or (
                                isinstance(fn, ast.Attribute) and fn.attr == "open"
                            ):
                                managed.add(id(item.context_expr))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    fn = node.func
                    if isinstance(fn, ast.Name) and fn.id == "open" and id(node) not in managed:
                        rel = os.path.relpath(path, REPO_ROOT)
                        violations.append(f"{rel}:{node.lineno}")
        self.assertEqual(violations, [], f"Found unmanaged open() calls: {violations}")

    def test_zero_silent_broad_except_handlers_across_deck(self):
        violations = []
        for path in self._first_party_python_files():
            with open(path, "r", encoding="utf-8") as fh:
                tree = ast.parse(fh.read(), path)
            for node in ast.walk(tree):
                if isinstance(node, ast.ExceptHandler):
                    is_broad = node.type is None or (
                        isinstance(node.type, ast.Name) and node.type.id in ("Exception", "BaseException")
                    )
                    if is_broad and len(node.body) == 1 and isinstance(
                        node.body[0], (ast.Pass, ast.Continue, ast.Break)
                    ):
                        rel = os.path.relpath(path, REPO_ROOT)
                        violations.append(f"{rel}:{node.lineno} ({type(node.body[0]).__name__})")
        self.assertEqual(violations, [], f"Found silent broad except handlers: {violations}")


if __name__ == "__main__":
    unittest.main()
