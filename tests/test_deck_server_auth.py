#!/usr/bin/env python3
"""Unit and integration tests for Ghost Deck bearer-token auth, Host/Origin validation, and localhost binding."""

import base64
import json
import os
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.error
import urllib.request
import warnings
from http.server import ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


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


class TestDeckServerAuth(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_test_db(self.db_path)

        self.ring_dir = os.path.join(self.tmpdir, "ring")
        os.makedirs(self.ring_dir, exist_ok=True)
        with open(os.path.join(self.ring_dir, "sample.pcap"), "wb") as fh:
            fh.write(b"PCAPDATA")

        self.acks_file = os.path.join(self.tmpdir, "acks.json")
        self.token_file = os.path.join(self.tmpdir, "deck_token")
        self.token = "test-high-entropy-token-0123456789abcdef"
        with open(self.token_file, "w", encoding="utf-8") as fh:
            fh.write(self.token + "\n")
        os.chmod(self.token_file, 0o600)

        self._orig_rfdb = deck_server.RFDB
        self._orig_ring = deck_server.RING_DIR
        self._orig_acks = deck_server.ACKS_FILE
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_token_file = deck_server.DECK_TOKEN_FILE

        deck_server.RFDB = self.db_path
        deck_server.RING_DIR = self.ring_dir
        deck_server.ACKS_FILE = self.acks_file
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
        deck_server.RFDB = self._orig_rfdb
        deck_server.RING_DIR = self._orig_ring
        deck_server.ACKS_FILE = self._orig_acks
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.DECK_TOKEN_FILE = self._orig_token_file

    def _request(self, method, path, body=None, headers=None):
        hdrs = dict(headers or {})
        data = None
        if body is not None:
            if isinstance(body, dict):
                data = json.dumps(body).encode("utf-8")
                hdrs.setdefault("Content-Type", "application/json")
            else:
                data = body
        req = urllib.request.Request(self.base_url + path, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read(), dict(resp.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read(), dict(e.headers)

    def _raw_http(self, raw_request):
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            sock.sendall(raw_request.encode("utf-8"))
            sock.settimeout(2)
            chunks = []
            try:
                while True:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    if b"\r\n\r\n" in b"".join(chunks):
                        break
            except socket.timeout:
                pass
            return b"".join(chunks)

    def test_default_bind_host_is_loopback(self):
        orig = os.environ.pop("DECK_BIND_HOST", None)
        try:
            self.assertEqual(deck_server.get_bind_host(), "127.0.0.1")
            os.environ["DECK_BIND_HOST"] = "192.168.0.55"
            self.assertEqual(deck_server.get_bind_host(), "192.168.0.55")
        finally:
            if orig is not None:
                os.environ["DECK_BIND_HOST"] = orig
            else:
                os.environ.pop("DECK_BIND_HOST", None)

    def test_loopback_auto_provisions_0600_token(self):
        tf = os.path.join(self.tmpdir, "auto_token")
        orig_env = os.environ.pop("DECK_AUTH_TOKEN", None)
        try:
            tok = deck_server.init_auth_token(bind_host="127.0.0.1", token_file=tf)
            self.assertGreaterEqual(len(tok), 32)
            self.assertTrue(os.path.isfile(tf))
            mode = stat.S_IMODE(os.stat(tf).st_mode)
            self.assertEqual(mode, 0o600)
        finally:
            deck_server.AUTH_TOKEN = self.token
            if orig_env is not None:
                os.environ["DECK_AUTH_TOKEN"] = orig_env

    def test_non_loopback_fails_closed_without_token(self):
        missing_tf = os.path.join(self.tmpdir, "does_not_exist_token")
        orig_env = os.environ.pop("DECK_AUTH_TOKEN", None)
        try:
            with self.assertRaises(RuntimeError):
                deck_server.init_auth_token(bind_host="0.0.0.0", token_file=missing_tf)
            self.assertFalse(os.path.exists(missing_tf))
        finally:
            deck_server.AUTH_TOKEN = self.token
            if orig_env is not None:
                os.environ["DECK_AUTH_TOKEN"] = orig_env

    def test_non_loopback_fails_closed_with_empty_token_file(self):
        empty_tf = os.path.join(self.tmpdir, "empty_token")
        with open(empty_tf, "w", encoding="utf-8") as fh:
            fh.write("   \n")
        orig_env = os.environ.pop("DECK_AUTH_TOKEN", None)
        try:
            with self.assertRaises(RuntimeError):
                deck_server.init_auth_token(bind_host="0.0.0.0", token_file=empty_tf)
        finally:
            deck_server.AUTH_TOKEN = self.token
            if orig_env is not None:
                os.environ["DECK_AUTH_TOKEN"] = orig_env

    def test_unauth_post_verification_check_and_db_unchanged(self):
        """Exact verification check from the task spec."""
        payload = json.dumps({"action": "watch_add", "key": "audit-marker-unauth"}).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/action",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 401)

        conn = sqlite3.connect(self.db_path)
        rows = conn.execute("SELECT key FROM watch").fetchall()
        conn.close()
        self.assertEqual(rows, [])

    def test_unauth_posts_return_401(self):
        endpoints = [
            ("/api/action", {"action": "watch_add", "key": "unauth-k"}),
            ("/api/operator/select", {"name": "HACKED"}),
            ("/api/operator/generate", {"prompt": "test"}),
            ("/api/ack", {"id": "a1", "state": "ACK"}),
            ("/api/verify", {"name": "sample.pcap", "sha": "abc"}),
            ("/ham/api/states", {"state": "on"}),
        ]
        for path, body in endpoints:
            code, _, _ = self._request("POST", path, body=body)
            self.assertEqual(code, 401, f"Expected 401 for unauthenticated POST {path}, got {code}")
        self.assertFalse(os.path.exists(self.acks_file))

    def test_unauth_gets_return_401(self):
        endpoints = [
            "/api/meta",
            "/api/telemetry",
            "/api/logs",
            "/api/export/wifi",
            "/api/export/geojson",
            "/api/stage2",
            "/ring/sample.pcap",
            "/map",
            "/map/",
            "/map/apartment-map.js",
            "/ham/api/states",
            "/ws",
        ]
        for path in endpoints:
            code, _, _ = self._request("GET", path)
            self.assertEqual(code, 401, f"Expected 401 for unauthenticated GET {path}, got {code}")

    def test_wrong_token_returns_401(self):
        code, _, _ = self._request(
            "GET",
            "/api/meta",
            headers={"Authorization": "Bearer wrong-token"},
        )
        self.assertEqual(code, 401)

    def test_mismatched_origin_on_post_returns_403(self):
        # Both with and without a valid token, mismatched Origin must return 403
        for headers in (
            {"Origin": "https://evil.example"},
            {"Origin": "https://evil.example", "Authorization": f"Bearer {self.token}"},
            {"Origin": "null", "Authorization": f"Bearer {self.token}"},
            {"Origin": f"http://127.0.0.1:{self.port + 1}", "Authorization": f"Bearer {self.token}"},
        ):
            code, _, _ = self._request("POST", "/api/action", body={"action": "watch_add", "key": "csrf"}, headers=headers)
            self.assertEqual(code, 403, f"Expected 403 for headers={headers}, got {code}")

    def test_mismatched_origin_on_ws_returns_403(self):
        ws_key = base64.b64encode(b"0123456789abcdef").decode("ascii")
        raw = (
            f"GET /ws?token={self.token} HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{self.port}\r\n"
            f"Origin: http://evil.example\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        resp = self._raw_http(raw)
        self.assertTrue(resp.startswith(b"HTTP/1.0 403") or resp.startswith(b"HTTP/1.1 403"), resp[:80])

    def test_dns_rebinding_host_header_returns_403(self):
        raw = (
            f"GET /api/meta HTTP/1.1\r\n"
            f"Host: attacker.rebind.example:{self.port}\r\n"
            f"Authorization: Bearer {self.token}\r\n\r\n"
        )
        resp = self._raw_http(raw)
        self.assertTrue(resp.startswith(b"HTTP/1.0 403") or resp.startswith(b"HTTP/1.1 403"), resp[:80])

    def test_authenticated_api_and_action_succeed(self):
        hdrs = {
            "Authorization": f"Bearer {self.token}",
            "Origin": f"http://127.0.0.1:{self.port}",
        }
        code, body, _ = self._request("POST", "/api/action", body={"action": "watch_add", "key": "legit-key"}, headers=hdrs)
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(body)["ok"])

        code, body, _ = self._request("GET", "/api/meta", headers={"Authorization": f"Bearer {self.token}"})
        self.assertEqual(code, 200)
        self.assertIn("legit-key", json.loads(body)["watch"])

        code, body, _ = self._request("GET", "/ring/sample.pcap", headers={"X-Deck-Token": self.token})
        self.assertEqual(code, 200)
        self.assertEqual(body, b"PCAPDATA")

    def test_authenticated_ws_upgrade_succeeds(self):
        ws_key = base64.b64encode(b"0123456789abcdef").decode("ascii")
        raw = (
            f"GET /ws?token={self.token} HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{self.port}\r\n"
            f"Origin: http://127.0.0.1:{self.port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        resp = self._raw_http(raw)
        self.assertTrue(resp.startswith(b"HTTP/1.0 101") or resp.startswith(b"HTTP/1.1 101"), resp[:120])

    def test_do_action_direct_call_requires_token(self):
        res = deck_server.do_action({"action": "watch_add", "key": "direct-unauth"})
        self.assertFalse(res.get("ok"))
        self.assertEqual(res.get("err"), "unauthorized")
        res_ok = deck_server.do_action({"action": "watch_add", "key": "direct-auth"}, auth_token=self.token)
        self.assertTrue(res_ok.get("ok"))

    def test_loopback_index_injects_token_for_kiosk(self):
        code, body, hdrs = self._request("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn(f'<meta name="deck-token" content="{self.token}">'.encode("utf-8"), body)
        self.assertIn(f"deck_token={self.token}", hdrs.get("Set-Cookie", ""))

    def test_non_loopback_index_does_not_leak_token(self):
        orig_loopback = deck_server.H._client_is_loopback
        try:
            deck_server.H._client_is_loopback = lambda self: False
            code, body, hdrs = self._request("GET", "/")
            self.assertEqual(code, 200)
            self.assertNotIn(self.token.encode("utf-8"), body)
            self.assertNotIn("deck_token=", hdrs.get("Set-Cookie", ""))
        finally:
            deck_server.H._client_is_loopback = orig_loopback

    def test_authenticated_map_routes_succeed(self):
        code, body, hdrs = self._request(
            "GET",
            "/map/?kiosk=1",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        self.assertEqual(code, 200)
        self.assertIn(f'<meta name="deck-token" content="{self.token}">'.encode("utf-8"), body)
        code, body, _ = self._request(
            "GET",
            "/map/apartment-map.js",
            headers={"X-Deck-Token": self.token},
        )
        self.assertEqual(code, 200)
        self.assertGreater(len(body), 100)

    def test_subprocess_refuses_non_loopback_without_token(self):
        env = dict(os.environ)
        env.pop("DECK_AUTH_TOKEN", None)
        env["DECK_BIND_HOST"] = "0.0.0.0"
        env["DECK_PORT"] = "0"
        env["DECK_TOKEN_FILE"] = os.path.join(self.tmpdir, "nonexistent_subprocess_token")
        proc = subprocess.run(
            [sys.executable, os.path.join(DECK_DIR, "deck_server.py")],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("AUTH INIT FAILED", proc.stderr)

    def test_api_error_handlers_return_500_valid_json_with_quotes(self):
        err_msg = 'boom "quoted" \\ error'
        auth_hdrs = {"Authorization": f"Bearer {self.token}"}

        for path, attr in (
            ("/api/field", "field_bundle"),
            ("/api/stage2", "s2_bundle"),
            ("/api/insights", "insights_bundle"),
            ("/api/hist", "hist_bundle"),
        ):
            with mock.patch.object(deck_server, attr, side_effect=RuntimeError(err_msg)):
                code, body, _ = self._request("GET", path, headers=auth_hdrs)
            self.assertEqual(code, 500, f"Expected HTTP 500 for {path}, got {code}")
            parsed = json.loads(body.decode("utf-8"))
            self.assertEqual(parsed, {"error": err_msg})

        orig_listdir = os.listdir

        def failing_listdir(p):
            if p == "/data/adb/edge-core/export":
                raise OSError(err_msg)
            return orig_listdir(p)

        with mock.patch("os.listdir", side_effect=failing_listdir):
            code, body, _ = self._request("GET", "/api/exports", headers=auth_hdrs)
        self.assertEqual(code, 500)
        self.assertEqual(json.loads(body.decode("utf-8")), {"error": err_msg})

    def test_field_prov_reads_deck_dir_ring_manifest_and_closes_handles(self):
        fake_deck = os.path.join(self.tmpdir, "chroot_deck")
        lte_dir = os.path.join(fake_deck, "lte")
        os.makedirs(lte_dir, exist_ok=True)
        manifest_path = os.path.join(lte_dir, "ring_manifest.txt")
        with open(manifest_path, "w", encoding="utf-8") as fh:
            fh.write("ring1.pcap\nring2.pcap\nring3.pcap\n")

        with mock.patch.object(deck_server, "DECK_DIR", fake_deck):
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always", ResourceWarning)
                res = deck_server.field_prov()
        self.assertEqual(res["ring_n"], 3)
        resource_warnings = [w for w in caught if issubclass(w.category, ResourceWarning)]
        self.assertEqual(resource_warnings, [])

        # Missing ring_manifest.txt falls back to s2_db() and closes connection
        os.remove(manifest_path)
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO ring_manifest VALUES ('a.pcap', 10, 'sha1', 1.0)")
        conn.execute("INSERT INTO ring_manifest VALUES ('b.pcap', 20, 'sha2', 2.0)")
        conn.commit()
        conn.close()

        closed_flags = []
        orig_s2_db = deck_server.s2_db

        class TrackingConn:
            def __init__(self, inner):
                self._inner = inner
                self.closed = False

            def execute(self, *args, **kwargs):
                return self._inner.execute(*args, **kwargs)

            def close(self):
                self.closed = True
                closed_flags.append(True)
                return self._inner.close()

        def tracked_s2_db():
            return TrackingConn(orig_s2_db())

        with mock.patch.object(deck_server, "DECK_DIR", fake_deck), mock.patch.object(
            deck_server, "s2_db", side_effect=tracked_s2_db
        ):
            res_db = deck_server.field_prov()
        self.assertEqual(res_db["ring_n"], 2)
        self.assertEqual(closed_flags, [True])

        # Missing both file and DB returns -1
        with mock.patch.object(deck_server, "DECK_DIR", fake_deck), mock.patch.object(
            deck_server, "RFDB", os.path.join(self.tmpdir, "missing.db")
        ):
            res_missing = deck_server.field_prov()
        self.assertEqual(res_missing["ring_n"], -1)

    def test_field_bundle_closes_db_connection(self):
        closed_flags = []
        orig_s2_db = deck_server.s2_db

        class TrackingConn:
            def __init__(self, inner, fail_on_watch=False):
                self._inner = inner
                self._fail_on_watch = fail_on_watch

            def execute(self, sql, *args, **kwargs):
                if self._fail_on_watch and "from watch" in sql:
                    raise RuntimeError("simulated query failure")
                return self._inner.execute(sql, *args, **kwargs)

            def close(self):
                closed_flags.append(True)
                return self._inner.close()

        with mock.patch.object(deck_server, "s2_db", side_effect=lambda: TrackingConn(orig_s2_db())):
            bundle = deck_server.field_bundle()
        self.assertIn("keys", bundle)
        self.assertEqual(closed_flags, [True])

        closed_flags.clear()
        with mock.patch.object(
            deck_server, "s2_db", side_effect=lambda: TrackingConn(orig_s2_db(), fail_on_watch=True)
        ):
            with self.assertRaises(RuntimeError):
                deck_server.field_bundle()
        self.assertEqual(closed_flags, [True])

    def test_show_deck_auth_prompt_validates_token_and_sets_cookie(self):
        index_path = os.path.join(DECK_DIR, "index.html")
        with open(index_path, "r", encoding="utf-8") as fh:
            html_src = fh.read()

        start_marker = "window.deckToken=function(){"
        end_marker = "var M=null,ws=null"
        self.assertIn(start_marker, html_src)
        self.assertIn(end_marker, html_src)
        iife_start = html_src.rfind("(function(){", 0, html_src.index(start_marker))
        iife_end = html_src.rindex("})();", iife_start, html_src.index(end_marker)) + len("})();")
        auth_iife = html_src[iife_start:iife_end]

        self.assertIn("deckAuthErr", auth_iife)
        self.assertIn('_origFetch.call(window,"/api/meta"', auth_iife)
        self.assertIn("encodeURIComponent", auth_iife)
        self.assertIn("Path=/; SameSite=Strict", auth_iife)

        node_bin = shutil.which("node")
        if not node_bin:
            return

        harness = r"""
const assert = require('assert');
const vm = require('vm');
const fs = require('fs');

const authIife = fs.readFileSync(process.argv[2], 'utf8');

function runScenario() {
  const elements = {};
  const storage = {};
  let reloadCount = 0;
  let fetchCalls = [];
  let pendingResolve = null;
  let pendingReject = null;
  let fetchMode = 'pending';

  function makeEl(id) {
    return {
      id: id || '',
      value: '',
      textContent: '',
      disabled: false,
      style: {},
      focused: false,
      onclick: null,
      onkeydown: null,
      focus() { this.focused = true; },
      set innerHTML(html) {
        this._html = html;
        for (const m of html.matchAll(/id="([^"]+)"/g)) {
          elements[m[1]] = makeEl(m[1]);
        }
      },
      get innerHTML() { return this._html || ''; }
    };
  }

  const document = {
    cookie: '',
    body: {
      children: [],
      appendChild(el) {
        this.children.push(el);
        if (el.id) elements[el.id] = el;
      }
    },
    querySelector() { return null; },
    createElement() { return makeEl(''); },
    getElementById(id) { return elements[id] || null; }
  };

  const sessionStorage = {
    getItem(k) { return Object.prototype.hasOwnProperty.call(storage, k) ? storage[k] : null; },
    setItem(k, v) { storage[k] = String(v); }
  };

  const location = {
    search: '',
    pathname: '/',
    hash: '',
    reload() { reloadCount += 1; }
  };

  const origFetch = function(url, init) {
    fetchCalls.push({ url, init });
    if (fetchMode === 'pending') {
      return new Promise((resolve, reject) => {
        pendingResolve = resolve;
        pendingReject = reject;
      });
    }
    if (fetchMode === '401') return Promise.resolve({ status: 401 });
    if (fetchMode === 'network') return Promise.reject(new Error('offline'));
    if (fetchMode === '200') return Promise.resolve({ status: 200 });
    return Promise.resolve({ status: 500 });
  };

  const windowObj = { fetch: origFetch, history: null };
  const ctx = vm.createContext({
    window: windowObj,
    document,
    sessionStorage,
    location,
    history: null,
    encodeURIComponent,
    decodeURIComponent,
    setTimeout: (fn) => fn()
  });

  vm.runInContext(authIife, ctx);
  assert.notStrictEqual(windowObj.fetch, origFetch, 'window.fetch should be wrapped');

  // Open prompt
  windowObj.showDeckAuthPrompt();
  assert.ok(elements.deckAuthOverlay, 'overlay created');
  assert.ok(elements.deckAuthErr, 'inline error element created');
  const inp = elements.deckAuthInput;
  const err = elements.deckAuthErr;
  const btn = elements.deckAuthBtn;

  // 1) In-flight disables button and calls _origFetch directly with Authorization header
  fetchMode = 'pending';
  inp.value = 'bad-token';
  btn.onclick();
  assert.strictEqual(btn.disabled, true, 'button disabled while verifying');
  assert.strictEqual(fetchCalls.length, 1);
  assert.strictEqual(fetchCalls[0].url, '/api/meta');
  assert.strictEqual(fetchCalls[0].init.headers.Authorization, 'Bearer bad-token');

  // Resolve as 401
  pendingResolve({ status: 401 });
  return Promise.resolve().then(() => new Promise(r => setImmediate(r))).then(() => {
    assert.strictEqual(reloadCount, 0, 'must not reload on 401');
    assert.strictEqual(storage.deck_token, undefined, 'must not save unverified token');
    assert.strictEqual(document.cookie, '', 'must not set cookie on 401');
    assert.strictEqual(btn.disabled, false, 'button re-enabled on 401');
    assert.ok(err.textContent.length > 0, 'inline error shown on 401');
    assert.ok(elements.deckAuthOverlay, 'overlay remains open on 401');

    // 2) Network error keeps modal open, shows inline error, re-enables button
    fetchMode = 'network';
    inp.value = 'some-token';
    btn.onclick();
    return new Promise(r => setImmediate(r));
  }).then(() => {
    assert.strictEqual(reloadCount, 0, 'must not reload on network error');
    assert.strictEqual(btn.disabled, false, 'button re-enabled on network error');
    assert.ok(err.textContent.length > 0, 'inline error shown on network error');

    // 3) Valid token (200) saves sessionStorage, sets encoded cookie, and reloads
    fetchMode = '200';
    const goodTok = 'valid-token+with=chars/123';
    inp.value = goodTok;
    btn.onclick();
    return new Promise(r => setImmediate(r));
  }).then(() => {
    assert.strictEqual(storage.deck_token, 'valid-token+with=chars/123');
    assert.strictEqual(
      document.cookie,
      'deck_token=' + encodeURIComponent('valid-token+with=chars/123') + '; Path=/; SameSite=Strict'
    );
    assert.strictEqual(reloadCount, 1, 'reloads once on 200');
  });
}

runScenario().catch((e) => { console.error(e); process.exit(1); });
"""
        iife_file = os.path.join(self.tmpdir, "auth_iife.js")
        harness_file = os.path.join(self.tmpdir, "auth_harness.js")
        with open(iife_file, "w", encoding="utf-8") as fh:
            fh.write(auth_iife)
        with open(harness_file, "w", encoding="utf-8") as fh:
            fh.write(harness)

        proc = subprocess.run(
            [node_bin, harness_file, iife_file],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, f"Node auth prompt test failed:\n{proc.stderr}")


if __name__ == "__main__":
    unittest.main()
