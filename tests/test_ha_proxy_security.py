import http.client
import io
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server


class MockHAHandler(BaseHTTPRequestHandler):
    recorded_requests = []

    def log_message(self, *args):
        pass

    def _handle(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length) if length else b""
        MockHAHandler.recorded_requests.append(
            {
                "method": self.command,
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
                "content_type": self.headers.get("Content-Type"),
                "body": body,
            }
        )
        payload = json.dumps(
            [
                {
                    "entity_id": "light.living_room",
                    "state": "on",
                    "attributes": {"friendly_name": "Living Room"},
                }
            ]
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        self._handle()

    def do_POST(self):
        self._handle()


class RemoteClientH(deck_server.H):
    """Subclass simulating requests from a non-loopback LAN peer."""

    forced_client_ip = "192.168.0.99"

    def setup(self):
        super().setup()
        self.client_address = (self.forced_client_ip, self.client_address[1])


class TestHAProxySecurity(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_test_")
        self.token_file = os.path.join(self.tmpdir, "ha_token")
        self.marker_token = "AUDIT_MARKER_TOKEN_001"
        with open(self.token_file, "w", encoding="utf-8") as f:
            f.write(self.marker_token + "\n")

        self.orig_token_file = deck_server.HA_TOKEN_FILE
        self.orig_ha_url = deck_server.HA_URL
        self.orig_auth_token = deck_server.AUTH_TOKEN
        self.orig_deck_token_file = deck_server.DECK_TOKEN_FILE
        self.orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        os.environ.pop("DECK_KIOSK_TOKEN", None)

        self.deck_token = "test-deck-bearer-token-ha-proxy-001"
        deck_server.AUTH_TOKEN = self.deck_token

        MockHAHandler.recorded_requests.clear()
        self.mock_ha = ThreadingHTTPServer(("127.0.0.1", 0), MockHAHandler)
        self.mock_ha_thread = threading.Thread(target=self.mock_ha.serve_forever, daemon=True)
        self.mock_ha_thread.start()

        deck_server.HA_TOKEN_FILE = self.token_file
        deck_server.HA_URL = f"http://127.0.0.1:{self.mock_ha.server_port}"

        self.deck_srv = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.deck_thread = threading.Thread(target=self.deck_srv.serve_forever, daemon=True)
        self.deck_thread.start()

        self.remote_srv = ThreadingHTTPServer(("127.0.0.1", 0), RemoteClientH)
        self.remote_thread = threading.Thread(target=self.remote_srv.serve_forever, daemon=True)
        self.remote_thread.start()

    def tearDown(self):
        self.deck_srv.shutdown()
        self.deck_srv.server_close()
        self.remote_srv.shutdown()
        self.remote_srv.server_close()
        self.mock_ha.shutdown()
        self.mock_ha.server_close()

        deck_server.HA_TOKEN_FILE = self.orig_token_file
        deck_server.HA_URL = self.orig_ha_url
        deck_server.AUTH_TOKEN = self.orig_auth_token
        deck_server.DECK_TOKEN_FILE = self.orig_deck_token_file
        if self.orig_kiosk_token is None:
            os.environ.pop("DECK_KIOSK_TOKEN", None)
        else:
            os.environ["DECK_KIOSK_TOKEN"] = self.orig_kiosk_token

        try:
            os.chmod(self.token_file, 0o600)
        except OSError:
            pass
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _request(self, port, method, path, body=None, headers=None, auth=True):
        hdrs = dict(headers or {})
        if auth:
            hdrs.setdefault("X-Deck-Token", self.deck_token)
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, dict(resp.getheaders()), data
        finally:
            conn.close()

    def test_map_redirect_never_exposes_token(self):
        status, headers, body = self._request(self.deck_srv.server_port, "GET", "/map")
        location = headers.get("Location", "")
        self.assertEqual(status, 302)
        self.assertEqual(location, "/map/?kiosk=1")
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertNotIn(self.marker_token, location)
        self.assertNotIn(self.marker_token.encode("utf-8"), body)

    def test_ham_get_injects_server_token_and_ignores_client_auth(self):
        status, _, body = self._request(
            self.deck_srv.server_port,
            "GET",
            "/ham/api/states",
            headers={"Authorization": "Bearer CLIENT_SPOOFED_TOKEN"},
        )
        self.assertEqual(status, 200)
        parsed = json.loads(body.decode("utf-8"))
        self.assertEqual(parsed[0]["entity_id"], "light.living_room")

        self.assertEqual(len(MockHAHandler.recorded_requests), 1)
        upstream = MockHAHandler.recorded_requests[0]
        self.assertEqual(upstream["method"], "GET")
        self.assertEqual(upstream["path"], "/api/states")
        self.assertEqual(upstream["authorization"], f"Bearer {self.marker_token}")

    def test_ham_post_injects_server_token_and_forwards_body(self):
        payload = json.dumps({"entity_id": "light.living_room"}).encode("utf-8")
        status, _, _ = self._request(
            self.deck_srv.server_port,
            "POST",
            "/ham/api/services/light/turn_on",
            body=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer EVIL_TOKEN",
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(MockHAHandler.recorded_requests), 1)
        upstream = MockHAHandler.recorded_requests[0]
        self.assertEqual(upstream["method"], "POST")
        self.assertEqual(upstream["path"], "/api/services/light/turn_on")
        self.assertEqual(upstream["authorization"], f"Bearer {self.marker_token}")
        self.assertEqual(upstream["content_type"], "application/json")
        self.assertEqual(upstream["body"], payload)

    def test_ham_missing_token_file_returns_503_without_leaking_path(self):
        missing_path = os.path.join(self.tmpdir, "secret_dir", "missing_ha_token")
        deck_server.HA_TOKEN_FILE = missing_path

        status, _, body = self._request(self.deck_srv.server_port, "GET", "/ham/api/states")
        text = body.decode("utf-8")
        self.assertEqual(status, 503)
        self.assertNotIn(missing_path, text)
        self.assertNotIn("missing_ha_token", text)
        self.assertNotIn(self.marker_token, text)
        self.assertEqual(len(MockHAHandler.recorded_requests), 0)

    def test_ham_empty_token_file_returns_503(self):
        with open(self.token_file, "w", encoding="utf-8") as f:
            f.write("   \n")

        status, _, body = self._request(self.deck_srv.server_port, "GET", "/ham/api/states")
        self.assertEqual(status, 503)
        self.assertNotIn(self.token_file, body.decode("utf-8"))
        self.assertEqual(len(MockHAHandler.recorded_requests), 0)

    def test_unauthorized_remote_client_gets_403_on_map_and_ham(self):
        for method, path in [
            ("GET", "/map"),
            ("GET", "/map/?kiosk=1"),
            ("GET", "/map/apartment-map.js"),
            ("GET", "/ham/api/states"),
            ("POST", "/ham/api/services/light/turn_on"),
        ]:
            status, headers, body = self._request(
                self.remote_srv.server_port,
                method,
                path,
                body=b"{}" if method == "POST" else None,
                headers={"X-Forwarded-For": "127.0.0.1"},
            )
            self.assertEqual(status, 403, f"Expected 403 for remote {method} {path}, got {status}")
            self.assertNotIn("Location", headers)
            self.assertNotIn(self.marker_token.encode("utf-8"), body)
        self.assertEqual(len(MockHAHandler.recorded_requests), 0)

    def test_remote_client_with_valid_kiosk_token_is_authorized(self):
        os.environ["DECK_KIOSK_TOKEN"] = "kiosk-secret-xyz"

        # Wrong token still rejected
        status, _, _ = self._request(
            self.remote_srv.server_port,
            "GET",
            "/ham/api/states",
            headers={"X-Deck-Kiosk-Token": "wrong-token"},
        )
        self.assertEqual(status, 403)

        # Valid token succeeds and injects HA token server-side
        status, _, _ = self._request(
            self.remote_srv.server_port,
            "GET",
            "/ham/api/states",
            headers={"X-Deck-Kiosk-Token": "kiosk-secret-xyz"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(MockHAHandler.recorded_requests), 1)
        self.assertEqual(
            MockHAHandler.recorded_requests[0]["authorization"],
            f"Bearer {self.marker_token}",
        )

        # Valid token on /map redirects without HA token
        status, headers, _ = self._request(
            self.remote_srv.server_port,
            "GET",
            "/map",
            headers={"X-Deck-Kiosk-Token": "kiosk-secret-xyz"},
        )
        self.assertEqual(status, 302)
        self.assertEqual(headers.get("Location"), "/map/?kiosk=1")
        self.assertNotIn(self.marker_token, headers.get("Location", ""))

    def test_rest_bridge_proxy_mode_clears_stale_token_and_omits_auth_header(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")

        js_test = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[1], "utf8");
const start = src.indexOf("class RestBridge {");
const end = src.indexOf("class HassBridge {");
assert(start > 0 && end > start, "Could not locate RestBridge class");
const restBridgeCode = src.slice(start, end) + "\nmodule.exports = RestBridge;";

const store = {
  amap_origin: "http://127.0.0.1:8400/ham",
  amap_token: "STALE_CACHED_SECRET_TOKEN",
};
const localStorage = {
  getItem: (k) => (Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null),
  setItem: (k, v) => { store[k] = String(v); },
  removeItem: (k) => { delete store[k]; },
};

const fetchCalls = [];
let autoAuthFetched = false;
const fetch = async (url, opts) => {
  fetchCalls.push({ url, opts });
  if (String(url).includes("amap.session")) {
    autoAuthFetched = true;
    return { ok: false, status: 404, text: async () => "" };
  }
  return {
    ok: true,
    status: 200,
    json: async () => [{ entity_id: "light.kitchen", state: "on", attributes: {} }],
  };
};

let wsCreated = false;
class FakeWebSocket {
  constructor() { wsCreated = true; }
}

const sandbox = {
  localStorage,
  location: { origin: "http://127.0.0.1:8400", search: "?kiosk=1&token=QUERY_LEAK_TOKEN" },
  URLSearchParams,
  fetch,
  WebSocket: FakeWebSocket,
  setInterval: () => 1,
  clearInterval: () => {},
  setTimeout: () => 1,
  clearTimeout: () => {},
  module: { exports: null },
};

vm.runInNewContext(restBridgeCode, sandbox);
const RestBridge = sandbox.module.exports;

const statesReceived = [];
const connStatuses = [];
const core = {
  setBridge: () => {},
  setConn: (s) => connStatuses.push(s),
  setStates: (m) => statesReceived.push(m),
  L: { rooms: [], lights: [] },
  paint: () => {},
  toast: () => {},
};

const bridge = new RestBridge(core);
setImmediate(() => {
  assert.strictEqual(localStorage.getItem("amap_token"), null, "Stale amap_token must be cleared");
  assert.strictEqual(bridge.token, null, "Proxy mode must not hold a bearer token");
  assert.strictEqual(autoAuthFetched, false, "Proxy mode must not call autoAuth()");
  assert.strictEqual(wsCreated, false, "Proxy mode must not open unauthenticated WebSocket");
  assert.strictEqual(fetchCalls.length, 1, "Should fetch /api/states once");
  assert.strictEqual(fetchCalls[0].url, "http://127.0.0.1:8400/ham/api/states");
  assert.strictEqual(fetchCalls[0].opts.headers.Authorization, undefined, "Must not send Authorization header to proxy");
  assert.strictEqual(statesReceived.length, 1, "States should be populated from proxy");
  assert.ok(connStatuses.includes("live"), "Connection status should reach live");
});
"""
        proc = subprocess.run(
            [node, "-e", js_test, os.path.join(DECK_DIR, "amap_es56.js")],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, f"Node RestBridge test failed:\n{proc.stdout}\n{proc.stderr}")


class InternalCanaryHandler(BaseHTTPRequestHandler):
    hits = []

    def log_message(self, *args):
        pass

    def _handle(self):
        InternalCanaryHandler.hits.append({"method": self.command, "path": self.path})
        body = b"CANARY_REACHED"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._handle()

    def do_POST(self):
        self._handle()


class HardeningMockHAHandler(BaseHTTPRequestHandler):
    recorded_requests = []
    canary_port = None

    def log_message(self, *args):
        pass

    def _send_raw(self, code, body, ctype="application/json", extra_headers=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length) if length else b""
        HardeningMockHAHandler.recorded_requests.append(
            {
                "method": self.command,
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
                "body": body,
            }
        )
        if self.path == "/api/states":
            self._send_raw(200, json.dumps([{"entity_id": "light.living_room", "state": "on"}]).encode("utf-8"))
        elif self.path == "/api/states/light.living_room":
            self._send_raw(200, json.dumps({"entity_id": "light.living_room", "state": "on"}).encode("utf-8"))
        elif self.path == "/api/services/light/turn_on":
            self._send_raw(200, json.dumps([{"entity_id": "light.living_room", "state": "on"}]).encode("utf-8"))
        elif self.path == "/api/states/sensor.html_test":
            self._send_raw(200, b"<html><body><script>alert(1)</script></body></html>", "text/html; charset=utf-8")
        elif self.path == "/api/states/sensor.missing":
            self._send_raw(404, b"<html><body>Not Found</body></html>", "text/html")
        elif self.path == "/api/states/sensor.unauth":
            self._send_raw(401, b'{"message":"Unauthorized"}', "application/json")
        elif self.path == "/api/states/sensor.redirect_test":
            loc = f"http://127.0.0.1:{HardeningMockHAHandler.canary_port}/internal-canary"
            self._send_raw(302, b"", "text/plain", extra_headers={"Location": loc})
        elif self.path == "/api/states/sensor.redirect_307":
            loc = f"http://127.0.0.1:{HardeningMockHAHandler.canary_port}/internal-canary"
            self._send_raw(307, b"", "text/plain", extra_headers={"Location": loc})
        elif self.path == "/api/states/sensor.huge":
            self._send_raw(200, b"A" * (deck_server.HA_PROXY_MAX_RESP_BYTES + 1024), "application/json")
        elif self.path == "/api/states/sensor.huge_err":
            self._send_raw(500, b"E" * (deck_server.HA_PROXY_MAX_RESP_BYTES + 1024), "application/json")
        elif self.path == "/admin/test_marker":
            self._send_raw(200, b"<html><body>ADMIN_MARKER</body></html>", "text/html")
        elif self.path == "/admin/post_marker":
            self._send_raw(200, b'{"admin":true}', "application/json")
        elif self.path == "/redirect_marker":
            loc = f"http://127.0.0.1:{HardeningMockHAHandler.canary_port}/internal-canary"
            self._send_raw(302, b"", "text/plain", extra_headers={"Location": loc})
        else:
            self._send_raw(404, b'{"err":"unknown"}', "application/json")

    def do_GET(self):
        self._handle()

    def do_POST(self):
        self._handle()


class TestHAProxyHardening(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_hardening_")
        self.token_file = os.path.join(self.tmpdir, "ha_token")
        with open(self.token_file, "w", encoding="utf-8") as f:
            f.write("HARDENING_HA_TOKEN\n")

        self.orig_token_file = deck_server.HA_TOKEN_FILE
        self.orig_ha_url = deck_server.HA_URL
        self.orig_auth_token = deck_server.AUTH_TOKEN

        self.deck_token = "test-deck-bearer-token-hardening-001"
        deck_server.AUTH_TOKEN = self.deck_token

        InternalCanaryHandler.hits.clear()
        self.canary_srv = ThreadingHTTPServer(("127.0.0.1", 0), InternalCanaryHandler)
        self.canary_thread = threading.Thread(target=self.canary_srv.serve_forever, daemon=True)
        self.canary_thread.start()

        HardeningMockHAHandler.recorded_requests.clear()
        HardeningMockHAHandler.canary_port = self.canary_srv.server_port
        self.mock_ha = ThreadingHTTPServer(("127.0.0.1", 0), HardeningMockHAHandler)
        self.mock_ha_thread = threading.Thread(target=self.mock_ha.serve_forever, daemon=True)
        self.mock_ha_thread.start()

        deck_server.HA_TOKEN_FILE = self.token_file
        deck_server.HA_URL = f"http://127.0.0.1:{self.mock_ha.server_port}"

        self.deck_srv = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.deck_thread = threading.Thread(target=self.deck_srv.serve_forever, daemon=True)
        self.deck_thread.start()

    def tearDown(self):
        self.deck_srv.shutdown()
        self.deck_srv.server_close()
        self.mock_ha.shutdown()
        self.mock_ha.server_close()
        self.canary_srv.shutdown()
        self.canary_srv.server_close()

        deck_server.HA_TOKEN_FILE = self.orig_token_file
        deck_server.HA_URL = self.orig_ha_url
        deck_server.AUTH_TOKEN = self.orig_auth_token
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _request(self, method, path, body=None, headers=None):
        hdrs = dict(headers or {})
        hdrs.setdefault("X-Deck-Token", self.deck_token)
        conn = http.client.HTTPConnection("127.0.0.1", self.deck_srv.server_port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, data
        finally:
            conn.close()

    def _raw_http(self, raw_request):
        with socket.create_connection(("127.0.0.1", self.deck_srv.server_port), timeout=5) as sock:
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
            return b"".join(chunks).decode("utf-8", "replace")

    def test_allowed_map_routes_succeed_with_safe_headers(self):
        status, hdrs, body = self._request("GET", "/ham/api/states")
        self.assertEqual(status, 200)
        self.assertEqual(hdrs.get("content-type"), "application/json")
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
        self.assertEqual(json.loads(body)[0]["entity_id"], "light.living_room")

        status, hdrs, body = self._request("GET", "/ham/api/states/light.living_room")
        self.assertEqual(status, 200)
        self.assertEqual(hdrs.get("content-type"), "application/json")
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
        self.assertEqual(json.loads(body)["entity_id"], "light.living_room")

        status, hdrs, body = self._request(
            "POST",
            "/ham/api/services/light/turn_on",
            body=b'{"entity_id":"light.living_room"}',
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(hdrs.get("content-type"), "application/json")
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
        self.assertEqual(len(HardeningMockHAHandler.recorded_requests), 3)

    def test_verification_checks_non_allowlisted_and_redirect_blocked(self):
        # 1. GET /ham/admin/test_marker -> must return 403 (not 200 text/html)
        status, hdrs, _ = self._request("GET", "/ham/admin/test_marker")
        self.assertEqual(status, 403)
        self.assertEqual(hdrs.get("content-type"), "application/json")

        # 2. POST /ham/admin/post_marker -> must return 403 (not 200)
        status, hdrs, _ = self._request(
            "POST",
            "/ham/admin/post_marker",
            body=b"{}",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 403)
        self.assertEqual(hdrs.get("content-type"), "application/json")

        # 3. GET /ham/redirect_marker -> must return 403 or 502 and internal server must receive 0 hits
        status, hdrs, _ = self._request("GET", "/ham/redirect_marker")
        self.assertIn(status, (403, 502))
        self.assertEqual(hdrs.get("content-type"), "application/json")
        self.assertEqual(len(InternalCanaryHandler.hits), 0)
        self.assertEqual(len(HardeningMockHAHandler.recorded_requests), 0)

    def test_method_mismatch_and_traversal_variants_return_403(self):
        disallowed = [
            ("POST", "/ham/api/states"),
            ("POST", "/ham/api/states/light.living_room"),
            ("GET", "/ham/api/services/light/turn_on"),
            ("GET", "/ham/api/config"),
            ("GET", "/ham/api/states/../../etc/passwd"),
            ("GET", "/ham/api/states/%2e%2e/config"),
            ("GET", "/ham/api/states/light.living_room%2f..%2fconfig"),
            ("GET", "/ham/api/states/light.living_room\\.."),
            ("GET", "/ham//127.0.0.1/api/states"),
            ("GET", "/ham/http://127.0.0.1/api/states"),
            ("GET", "/ham/api/states?extra=1"),
            ("GET", "/ham/api/states/light.living_room?foo=bar"),
            ("GET", "/ham/api/states/invalid_no_dot"),
            ("GET", "/ham/api/states/light.a.b"),
            ("POST", "/ham/api/services/light/turn_on/extra"),
            ("POST", "/ham/api/services/light/turn-on"),
            ("POST", "/ham/api/services/light/turn_on?x=1"),
        ]
        for method, path in disallowed:
            status, hdrs, _ = self._request(
                method,
                path,
                body=b"{}" if method == "POST" else None,
            )
            self.assertEqual(status, 403, f"Expected 403 for {method} {path}, got {status}")
            self.assertEqual(hdrs.get("content-type"), "application/json")
        self.assertEqual(len(HardeningMockHAHandler.recorded_requests), 0)

    def test_upstream_redirect_on_allowlisted_route_blocked_with_502(self):
        for path in ("/ham/api/states/sensor.redirect_test", "/ham/api/states/sensor.redirect_307"):
            status, hdrs, body = self._request("GET", path)
            self.assertEqual(status, 502, f"Expected 502 for upstream redirect on {path}, got {status}")
            self.assertEqual(hdrs.get("content-type"), "application/json")
            self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
            self.assertFalse(json.loads(body)["ok"])
        self.assertEqual(len(InternalCanaryHandler.hits), 0)

    def test_upstream_html_never_reflected_on_200_or_http_error(self):
        status, hdrs, _ = self._request("GET", "/ham/api/states/sensor.html_test")
        self.assertEqual(status, 200)
        self.assertEqual(hdrs.get("content-type"), "application/json")
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")

        status, hdrs, _ = self._request("GET", "/ham/api/states/sensor.missing")
        self.assertEqual(status, 404)
        self.assertEqual(hdrs.get("content-type"), "application/json")
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")

        status, hdrs, body = self._request("GET", "/ham/api/states/sensor.unauth")
        self.assertEqual(status, 401)
        self.assertEqual(hdrs.get("content-type"), "application/json")
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
        self.assertEqual(json.loads(body)["message"], "Unauthorized")

    def test_oversized_post_body_rejected_with_413(self):
        oversized = b"x" * (deck_server.HA_PROXY_MAX_REQ_BYTES + 1)
        status, hdrs, _ = self._request(
            "POST",
            "/ham/api/services/light/turn_on",
            body=oversized,
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 413)
        self.assertEqual(hdrs.get("content-type"), "application/json")

        # Also verify rejection happens before reading body via Content-Length header alone
        raw = (
            f"POST /ham/api/services/light/turn_on HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{self.deck_srv.server_port}\r\n"
            f"X-Deck-Token: {self.deck_token}\r\n"
            f"Content-Length: {deck_server.HA_PROXY_MAX_REQ_BYTES + 100}\r\n"
            f"Connection: close\r\n\r\n"
        )
        resp = self._raw_http(raw)
        self.assertTrue(resp.startswith("HTTP/1.0 413") or resp.startswith("HTTP/1.1 413"), resp)
        self.assertEqual(len(HardeningMockHAHandler.recorded_requests), 0)

    def test_negative_and_malformed_content_length_handled_safely(self):
        raw_neg = (
            f"POST /ham/api/services/light/turn_on HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{self.deck_srv.server_port}\r\n"
            f"X-Deck-Token: {self.deck_token}\r\n"
            f"Content-Length: -1\r\n"
            f"Connection: close\r\n\r\n"
        )
        resp_neg = self._raw_http(raw_neg)
        self.assertTrue(resp_neg.startswith("HTTP/1.0 413") or resp_neg.startswith("HTTP/1.1 413"), resp_neg)

        raw_bad = (
            f"POST /ham/api/services/light/turn_on HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{self.deck_srv.server_port}\r\n"
            f"X-Deck-Token: {self.deck_token}\r\n"
            f"Content-Length: not-a-number\r\n"
            f"Connection: close\r\n\r\n"
        )
        resp_bad = self._raw_http(raw_bad)
        self.assertTrue(resp_bad.startswith("HTTP/1.0 400") or resp_bad.startswith("HTTP/1.1 400"), resp_bad)
        self.assertEqual(len(HardeningMockHAHandler.recorded_requests), 0)

        # Verify server remains healthy after malformed requests
        status, _, _ = self._request("GET", "/ham/api/states")
        self.assertEqual(status, 200)

    def test_oversized_upstream_response_rejected_with_502(self):
        for path in ("/ham/api/states/sensor.huge", "/ham/api/states/sensor.huge_err"):
            status, hdrs, body = self._request("GET", path)
            self.assertEqual(status, 502, f"Expected 502 for oversized upstream on {path}, got {status}")
            self.assertEqual(hdrs.get("content-type"), "application/json")
            self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
            self.assertFalse(json.loads(body)["ok"])


if __name__ == "__main__":
    unittest.main()
