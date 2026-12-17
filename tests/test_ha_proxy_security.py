import http.client
import io
import json
import os
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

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
        if self.path == "/local/apartment-map/apartment-map.js":
            payload = b"/* mock apartment-map.js */\n"
            content_type = "text/javascript"
        else:
            payload = json.dumps(
                [
                    {
                        "entity_id": "light.living_room",
                        "state": "on",
                        "attributes": {"friendly_name": "Living Room"},
                    }
                ]
            ).encode("utf-8")
            content_type = "application/json"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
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


def _generate_test_ca_and_server_certs(cert_dir):
    """Generate an ephemeral local CA and a server cert signed by it for 127.0.0.1."""
    ca_key = os.path.join(cert_dir, "ca.key")
    ca_cert = os.path.join(cert_dir, "ca.pem")
    srv_key = os.path.join(cert_dir, "server.key")
    srv_csr = os.path.join(cert_dir, "server.csr")
    srv_cert = os.path.join(cert_dir, "server.pem")
    ext_file = os.path.join(cert_dir, "server.ext")

    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            ca_key,
            "-out",
            ca_cert,
            "-days",
            "1",
            "-subj",
            "/CN=GhostDeckTestCA",
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "openssl",
            "req",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            srv_key,
            "-out",
            srv_csr,
            "-subj",
            "/CN=127.0.0.1",
        ],
        check=True,
        capture_output=True,
    )
    with open(ext_file, "w", encoding="utf-8") as f:
        f.write(
            "basicConstraints=CA:FALSE\n"
            "keyUsage=digitalSignature,keyEncipherment\n"
            "extendedKeyUsage=serverAuth\n"
            "subjectAltName=IP:127.0.0.1,DNS:localhost\n"
        )
    subprocess.run(
        [
            "openssl",
            "x509",
            "-req",
            "-in",
            srv_csr,
            "-CA",
            ca_cert,
            "-CAkey",
            ca_key,
            "-CAcreateserial",
            "-out",
            srv_cert,
            "-days",
            "1",
            "-extfile",
            ext_file,
        ],
        check=True,
        capture_output=True,
    )
    return ca_cert, srv_cert, srv_key


class TestHAProxySecurity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cert_dir = tempfile.mkdtemp(prefix="ghost_deck_certs_")
        cls.ca_cert, cls.srv_cert, cls.srv_key = _generate_test_ca_and_server_certs(cls.cert_dir)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.cert_dir, ignore_errors=True)

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_test_")
        self.token_file = os.path.join(self.tmpdir, "ha_token")
        self.marker_token = "AUDIT_MARKER_TOKEN_001"
        with open(self.token_file, "w", encoding="utf-8") as f:
            f.write(self.marker_token + "\n")

        self.orig_token_file = deck_server.HA_TOKEN_FILE
        self.orig_ha_url = deck_server.HA_URL
        self.orig_map_core = deck_server.MAP_CORE
        self.orig_auth_token = deck_server.AUTH_TOKEN
        self.orig_deck_token_file = deck_server.DECK_TOKEN_FILE
        self.orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        self.orig_ha_ca_bundle = os.environ.get("DECK_HA_CA_BUNDLE")
        os.environ.pop("DECK_KIOSK_TOKEN", None)
        os.environ["DECK_HA_CA_BUNDLE"] = self.ca_cert

        self.deck_token = "test-deck-bearer-token-ha-proxy-001"
        deck_server.AUTH_TOKEN = self.deck_token

        MockHAHandler.recorded_requests.clear()
        self.mock_ha = ThreadingHTTPServer(("127.0.0.1", 0), MockHAHandler)
        srv_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        srv_ctx.load_cert_chain(certfile=self.srv_cert, keyfile=self.srv_key)
        self.mock_ha.socket = srv_ctx.wrap_socket(self.mock_ha.socket, server_side=True)
        self.mock_ha_thread = threading.Thread(target=self.mock_ha.serve_forever, daemon=True)
        self.mock_ha_thread.start()

        deck_server.HA_TOKEN_FILE = self.token_file
        deck_server.HA_URL = f"https://127.0.0.1:{self.mock_ha.server_port}"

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
        deck_server.MAP_CORE = self.orig_map_core
        deck_server.AUTH_TOKEN = self.orig_auth_token
        deck_server.DECK_TOKEN_FILE = self.orig_deck_token_file
        if self.orig_kiosk_token is None:
            os.environ.pop("DECK_KIOSK_TOKEN", None)
        else:
            os.environ["DECK_KIOSK_TOKEN"] = self.orig_kiosk_token
        if self.orig_ha_ca_bundle is None:
            os.environ.pop("DECK_HA_CA_BUNDLE", None)
        else:
            os.environ["DECK_HA_CA_BUNDLE"] = self.orig_ha_ca_bundle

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

    def test_default_ha_url_uses_https(self):
        self.assertEqual(urlparse(self.orig_ha_url).scheme.lower(), "https")
        self.assertEqual(urlparse(deck_server.DEFAULT_HA_URL).scheme.lower(), "https")

    def _start_raw_tcp_listener(self):
        captured = bytearray()
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(5)
        srv.settimeout(0.5)
        stop_evt = threading.Event()

        def _accept_loop():
            while not stop_evt.is_set():
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                with conn:
                    conn.settimeout(0.5)
                    try:
                        chunk = conn.recv(4096)
                        if chunk:
                            captured.extend(chunk)
                    except OSError:
                        pass

        t = threading.Thread(target=_accept_loop, daemon=True)
        t.start()
        return srv, srv.getsockname()[1], captured, stop_evt, t

    def test_ham_rejects_plaintext_http_ha_url_without_leaking_token(self):
        canary = "CANARY_HA_TOKEN_VERIFY_001"
        with open(self.token_file, "w", encoding="utf-8") as f:
            f.write(canary + "\n")

        srv, raw_port, captured, stop_evt, t = self._start_raw_tcp_listener()
        try:
            deck_server.HA_URL = f"http://127.0.0.1:{raw_port}"

            status_get, _, body_get = self._request(
                self.deck_srv.server_port,
                "GET",
                "/ham/api/states",
            )
            self.assertEqual(status_get, 502)
            self.assertNotIn(canary.encode("utf-8"), body_get)

            status_post, _, body_post = self._request(
                self.deck_srv.server_port,
                "POST",
                "/ham/api/services/light/turn_on",
                body=b'{"entity_id":"light.living_room"}',
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(status_post, 502)
            self.assertNotIn(canary.encode("utf-8"), body_post)
        finally:
            stop_evt.set()
            srv.close()
            t.join(timeout=2)

        self.assertEqual(len(captured), 0, f"Plaintext bytes sent on wire: {bytes(captured)!r}")
        self.assertNotIn(canary.encode("utf-8"), bytes(captured))

    def test_ham_rejects_untrusted_tls_certificate(self):
        os.environ.pop("DECK_HA_CA_BUNDLE", None)

        status, _, body = self._request(
            self.deck_srv.server_port,
            "GET",
            "/ham/api/states",
        )
        self.assertEqual(status, 502)
        self.assertNotIn(self.marker_token.encode("utf-8"), body)
        self.assertEqual(len(MockHAHandler.recorded_requests), 0)

    def test_map_fallback_rejects_plaintext_http_ha_url(self):
        deck_server.MAP_CORE = os.path.join(self.tmpdir, "missing_amap_es56.js")
        srv, raw_port, captured, stop_evt, t = self._start_raw_tcp_listener()
        try:
            deck_server.HA_URL = f"http://127.0.0.1:{raw_port}"
            status, _, _ = self._request(
                self.deck_srv.server_port,
                "GET",
                "/map/apartment-map.js",
            )
            self.assertEqual(status, 502)
        finally:
            stop_evt.set()
            srv.close()
            t.join(timeout=2)

        self.assertEqual(len(captured), 0, f"Plaintext bytes sent on wire: {bytes(captured)!r}")

    def test_map_fallback_succeeds_over_verified_https(self):
        deck_server.MAP_CORE = os.path.join(self.tmpdir, "missing_amap_es56.js")
        status, _, body = self._request(
            self.deck_srv.server_port,
            "GET",
            "/map/apartment-map.js",
        )
        self.assertEqual(status, 200)
        self.assertIn(b"mock apartment-map.js", body)
        self.assertEqual(len(MockHAHandler.recorded_requests), 1)
        self.assertEqual(MockHAHandler.recorded_requests[0]["path"], "/local/apartment-map/apartment-map.js")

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


if __name__ == "__main__":
    unittest.main()
