import http.client
import io
import json
import os
import shutil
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
    custom_routes = {}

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
        route_path = self.path.split("?", 1)[0]
        if route_path in MockHAHandler.custom_routes:
            spec = MockHAHandler.custom_routes[route_path]
            status = spec.get("status", 200)
            headers = spec.get("headers", {})
            payload = spec.get("body", b"")
            if isinstance(payload, str):
                payload = payload.encode("utf-8")
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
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


class RedirectTargetHandler(BaseHTTPRequestHandler):
    hits = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        RedirectTargetHandler.hits.append(
            {
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
            }
        )
        payload = b'{"redirected": true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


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
        MockHAHandler.custom_routes.clear()
        RedirectTargetHandler.hits.clear()
        self.mock_ha = ThreadingHTTPServer(("127.0.0.1", 0), MockHAHandler)
        self.mock_ha_thread = threading.Thread(target=self.mock_ha.serve_forever, daemon=True)
        self.mock_ha_thread.start()

        self.redirect_srv = ThreadingHTTPServer(("127.0.0.1", 0), RedirectTargetHandler)
        self.redirect_thread = threading.Thread(target=self.redirect_srv.serve_forever, daemon=True)
        self.redirect_thread.start()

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
        self.redirect_srv.shutdown()
        self.redirect_srv.server_close()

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

    def test_ham_rejects_disallowed_paths_traversal_and_methods(self):
        disallowed = [
            ("GET", "/ham/api/config"),
            ("GET", "/ham/api/states/../config"),
            ("GET", "/ham/api/states/%2e%2e/config"),
            ("GET", "/ham/api/states/%2E%2E/config"),
            ("GET", "/ham/api/states/sensor.foo%2fbar"),
            ("GET", "/ham/api/states/sensor.foo%5cbar"),
            ("GET", "/ham/api/states/sensor.foo\\bar"),
            ("GET", "/ham/api/states/sensor.foo%00bar"),
            ("GET", "/ham/api/states/"),
            ("GET", "/ham//api/states"),
            ("GET", "/ham/api/states/not_a_valid_entity"),
            ("GET", "/ham/api/services/light/turn_on"),
            ("POST", "/ham/api/states"),
            ("POST", "/ham/api/states/light.living_room"),
            ("POST", "/ham/api/services/light/turn_on/extra"),
            ("POST", "/ham/api/services/light/turn-on"),
        ]
        for method, path in disallowed:
            status, headers, body = self._request(
                self.deck_srv.server_port,
                method,
                path,
                body=b"{}" if method == "POST" else None,
            )
            self.assertEqual(status, 403, f"Expected 403 for {method} {path}, got {status}")
            self.assertIn("application/json", headers.get("Content-Type", "").lower())
            parsed = json.loads(body.decode("utf-8"))
            self.assertFalse(parsed.get("ok"))
        self.assertEqual(len(MockHAHandler.recorded_requests), 0)

    def test_ham_allows_entity_state_and_strips_deck_token_query_param(self):
        status, headers, _ = self._request(
            self.deck_srv.server_port,
            "GET",
            f"/ham/api/states/sensor.living_room_temp?deck_token={self.deck_token}&keep=1",
            auth=False,
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "application/json; charset=utf-8")
        self.assertEqual(len(MockHAHandler.recorded_requests), 1)
        upstream = MockHAHandler.recorded_requests[0]
        self.assertEqual(upstream["path"], "/api/states/sensor.living_room_temp?keep=1")
        self.assertNotIn(self.deck_token, upstream["path"])
        self.assertEqual(upstream["authorization"], f"Bearer {self.marker_token}")

    def test_ham_blocks_upstream_redirects_and_never_follows(self):
        target_url = f"http://127.0.0.1:{self.redirect_srv.server_port}/stolen"
        for code in (301, 302, 303, 307, 308):
            MockHAHandler.custom_routes["/api/states/sensor.redirect_canary"] = {
                "status": code,
                "headers": {
                    "Location": target_url,
                    "Content-Type": "text/plain",
                },
                "body": b"redirecting",
            }
            status, headers, body = self._request(
                self.deck_srv.server_port,
                "GET",
                "/ham/api/states/sensor.redirect_canary",
            )
            self.assertEqual(status, 502, f"Expected 502 for upstream {code}, got {status}")
            self.assertEqual(headers.get("Content-Type"), "application/json; charset=utf-8")
            parsed = json.loads(body.decode("utf-8"))
            self.assertFalse(parsed.get("ok"))
        self.assertEqual(len(RedirectTargetHandler.hits), 0)

    def test_ham_enforces_json_content_type_and_blocks_html_svg(self):
        MockHAHandler.custom_routes["/api/states/sensor.html_canary"] = {
            "status": 200,
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": b"<html><body><script>alert(1)</script></body></html>",
        }
        MockHAHandler.custom_routes["/api/states/sensor.svg_canary"] = {
            "status": 200,
            "headers": {"Content-Type": "image/svg+xml"},
            "body": b"<svg onload='alert(1)'/>",
        }
        MockHAHandler.custom_routes["/api/states/sensor.problem_canary"] = {
            "status": 200,
            "headers": {"Content-Type": "application/problem+json; charset=utf-8"},
            "body": json.dumps({"entity_id": "sensor.problem_canary", "state": "ok"}),
        }

        st_html, hdrs_html, body_html = self._request(
            self.deck_srv.server_port, "GET", "/ham/api/states/sensor.html_canary"
        )
        self.assertEqual(st_html, 502)
        self.assertNotIn("text/html", hdrs_html.get("Content-Type", "").lower())
        self.assertEqual(hdrs_html.get("Content-Type"), "application/json; charset=utf-8")
        self.assertNotIn(b"<script>", body_html)

        st_svg, hdrs_svg, body_svg = self._request(
            self.deck_srv.server_port, "GET", "/ham/api/states/sensor.svg_canary"
        )
        self.assertEqual(st_svg, 502)
        self.assertEqual(hdrs_svg.get("Content-Type"), "application/json; charset=utf-8")
        self.assertNotIn(b"<svg", body_svg)

        st_prob, hdrs_prob, body_prob = self._request(
            self.deck_srv.server_port, "GET", "/ham/api/states/sensor.problem_canary"
        )
        self.assertEqual(st_prob, 200)
        self.assertEqual(hdrs_prob.get("Content-Type"), "application/json; charset=utf-8")
        self.assertEqual(json.loads(body_prob.decode("utf-8"))["state"], "ok")

    def test_ham_caps_oversized_responses_on_success_and_error(self):
        oversized_payload = b'{"data":"' + (b"A" * deck_server.HA_PROXY_MAX_BYTES) + b'"}'
        MockHAHandler.custom_routes["/api/states/sensor.oversized_ok"] = {
            "status": 200,
            "headers": {"Content-Type": "application/json"},
            "body": oversized_payload,
        }
        MockHAHandler.custom_routes["/api/states/sensor.oversized_err"] = {
            "status": 500,
            "headers": {"Content-Type": "application/json"},
            "body": oversized_payload,
        }

        for path in ("/ham/api/states/sensor.oversized_ok", "/ham/api/states/sensor.oversized_err"):
            status, headers, body = self._request(self.deck_srv.server_port, "GET", path)
            self.assertEqual(status, 502, f"Expected 502 for oversized response at {path}, got {status}")
            self.assertEqual(headers.get("Content-Type"), "application/json; charset=utf-8")
            parsed = json.loads(body.decode("utf-8"))
            self.assertFalse(parsed.get("ok"))

    def test_ham_handles_upstream_http_errors_safely(self):
        MockHAHandler.custom_routes["/api/states/sensor.not_found_text"] = {
            "status": 404,
            "headers": {"Content-Type": "text/plain"},
            "body": b"404: Not Found",
        }
        MockHAHandler.custom_routes["/api/states/sensor.not_found_empty"] = {
            "status": 404,
            "headers": {},
            "body": b"",
        }
        MockHAHandler.custom_routes["/api/states/sensor.error_html"] = {
            "status": 500,
            "headers": {"Content-Type": "text/html"},
            "body": b"<h1>Internal Server Error</h1>",
        }
        MockHAHandler.custom_routes["/api/states/sensor.error_json"] = {
            "status": 400,
            "headers": {"Content-Type": "application/json"},
            "body": json.dumps({"message": "bad request"}),
        }

        st1, h1, b1 = self._request(self.deck_srv.server_port, "GET", "/ham/api/states/sensor.not_found_text")
        self.assertEqual(st1, 404)
        self.assertEqual(h1.get("Content-Type"), "application/json; charset=utf-8")
        self.assertFalse(json.loads(b1.decode("utf-8")).get("ok"))

        st2, h2, b2 = self._request(self.deck_srv.server_port, "GET", "/ham/api/states/sensor.not_found_empty")
        self.assertEqual(st2, 404)
        self.assertEqual(h2.get("Content-Type"), "application/json; charset=utf-8")
        self.assertFalse(json.loads(b2.decode("utf-8")).get("ok"))

        st3, h3, b3 = self._request(self.deck_srv.server_port, "GET", "/ham/api/states/sensor.error_html")
        self.assertEqual(st3, 502)
        self.assertEqual(h3.get("Content-Type"), "application/json; charset=utf-8")
        self.assertNotIn(b"<h1>", b3)

        st4, h4, b4 = self._request(self.deck_srv.server_port, "GET", "/ham/api/states/sensor.error_json")
        self.assertEqual(st4, 400)
        self.assertEqual(h4.get("Content-Type"), "application/json; charset=utf-8")
        self.assertEqual(json.loads(b4.decode("utf-8")).get("message"), "bad request")

    def test_proof_script_verification_checks(self):
        """Exact verification assertions from the task specification."""
        target_url = f"http://127.0.0.1:{self.redirect_srv.server_port}/canary"
        MockHAHandler.custom_routes["/api/states/sensor.redirect_canary"] = {
            "status": 302,
            "headers": {"Location": target_url},
            "body": b"",
        }
        MockHAHandler.custom_routes["/api/states/sensor.html_canary"] = {
            "status": 200,
            "headers": {"Content-Type": "text/html; charset=utf-8"},
            "body": b"<html>canary</html>",
        }

        # 1. Disallowed path must not be forwarded with HA bearer token
        st1, _, _ = self._request(self.deck_srv.server_port, "GET", "/ham/api/config")
        self.assertEqual(st1, 403)
        self.assertEqual(len(MockHAHandler.recorded_requests), 0)

        # 2. Upstream 302 redirect on an allowlisted path must not be followed
        st2, _, _ = self._request(self.deck_srv.server_port, "GET", "/ham/api/states/sensor.redirect_canary")
        self.assertEqual(st2, 502)
        self.assertEqual(len(RedirectTargetHandler.hits), 0)

        # 3. Upstream text/html on an allowlisted path must not be relayed as HTML
        st3, hdrs3, _ = self._request(self.deck_srv.server_port, "GET", "/ham/api/states/sensor.html_canary")
        self.assertEqual(st3, 502)
        self.assertNotIn("text/html", hdrs3.get("Content-Type", "").lower())


if __name__ == "__main__":
    unittest.main()
