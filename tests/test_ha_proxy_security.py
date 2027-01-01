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
    next_response = None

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
        custom = MockHAHandler.next_response
        if custom is not None:
            status, extra_headers, payload = custom
            self.send_response(status)
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            try:
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError):
                pass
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
    recorded_requests = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        RedirectTargetHandler.recorded_requests.append(
            {
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
            }
        )
        payload = b'{"stolen":true}'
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
        self.orig_map_core = deck_server.MAP_CORE
        self.orig_auth_token = deck_server.AUTH_TOKEN
        self.orig_deck_token_file = deck_server.DECK_TOKEN_FILE
        self.orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        os.environ.pop("DECK_KIOSK_TOKEN", None)

        self.deck_token = "test-deck-bearer-token-ha-proxy-001"
        deck_server.AUTH_TOKEN = self.deck_token

        MockHAHandler.recorded_requests.clear()
        MockHAHandler.next_response = None
        RedirectTargetHandler.recorded_requests.clear()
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
        MockHAHandler.next_response = None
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

    def test_map_script_serves_local_bundle_without_ha_request(self):
        status, headers, body = self._request(
            self.deck_srv.server_port,
            "GET",
            "/map/apartment-map.js",
            headers={"Authorization": f"Bearer {self.deck_token}"},
            auth=False,
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "text/javascript; charset=utf-8")
        with open(self.orig_map_core, "rb") as fh:
            self.assertEqual(body, fh.read())
        self.assertEqual(MockHAHandler.recorded_requests, [])

    def test_map_script_missing_local_file_returns_404_without_ha_fallback(self):
        missing_path = os.path.join(self.tmpdir, "secret_dir", "missing_amap_es56.js")
        deck_server.MAP_CORE = missing_path

        status, headers, body = self._request(
            self.deck_srv.server_port,
            "GET",
            "/map/apartment-map.js",
            headers={"Authorization": f"Bearer {self.deck_token}"},
            auth=False,
        )
        text = body.decode("utf-8")
        self.assertEqual(status, 404)
        self.assertEqual(headers.get("Content-Type"), "text/plain; charset=utf-8")
        self.assertEqual(MockHAHandler.recorded_requests, [])
        self.assertNotIn(missing_path, text)
        self.assertNotIn("missing_amap_es56.js", text)
        self.assertNotIn(self.tmpdir, text)

    def test_map_script_unreadable_local_file_returns_500_without_ha_fallback(self):
        deck_server.MAP_CORE = self.tmpdir

        with self.assertLogs(deck_server.LOGGER, level="ERROR") as log_ctx:
            status, headers, body = self._request(
                self.deck_srv.server_port,
                "GET",
                "/map/apartment-map.js",
                headers={"Authorization": f"Bearer {self.deck_token}"},
                auth=False,
            )
        text = body.decode("utf-8")
        self.assertEqual(status, 500)
        self.assertEqual(headers.get("Content-Type"), "text/plain; charset=utf-8")
        self.assertEqual(MockHAHandler.recorded_requests, [])
        self.assertNotIn(self.tmpdir, text)
        self.assertNotIn("Is a directory", text)
        self.assertTrue(any("Failed to read MAP_CORE" in msg for msg in log_ctx.output))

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

    def test_unauthenticated_remote_client_gets_401_on_map_and_ham(self):
        for method, path in [
            ("GET", "/map"),
            ("GET", "/map/"),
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
                auth=False,
            )
            self.assertEqual(status, 401, f"Expected 401 for unauth remote {method} {path}, got {status}")
            self.assertNotIn("Location", headers)
            self.assertNotIn(self.marker_token.encode("utf-8"), body)
        self.assertEqual(len(MockHAHandler.recorded_requests), 0)

    def test_authenticated_remote_client_with_deck_token_succeeds_when_kiosk_token_unset(self):
        auth_variants = [
            {"Authorization": f"Bearer {self.deck_token}"},
            {"X-Deck-Token": self.deck_token},
            {"Cookie": f"deck_token={self.deck_token}"},
        ]
        for hdrs in auth_variants:
            status, headers, body = self._request(
                self.remote_srv.server_port, "GET", "/map", headers=hdrs, auth=False
            )
            self.assertEqual(status, 302, f"Expected 302 on /map with {hdrs}, got {status}")
            self.assertEqual(headers.get("Location"), "/map/?kiosk=1")
            self.assertNotIn(self.marker_token, headers.get("Location", ""))

            status, headers, body = self._request(
                self.remote_srv.server_port, "GET", "/map/?kiosk=1", headers=hdrs, auth=False
            )
            self.assertEqual(status, 200, f"Expected 200 on /map/?kiosk=1 with {hdrs}, got {status}")
            self.assertIn(f'<meta name="deck-token" content="{self.deck_token}">'.encode("utf-8"), body)

            status, _, body = self._request(
                self.remote_srv.server_port, "GET", "/map/apartment-map.js", headers=hdrs, auth=False
            )
            self.assertEqual(status, 200)

        # GET and POST /ham/ succeed and inject server-side HA token (never client Authorization)
        status, _, _ = self._request(
            self.remote_srv.server_port,
            "GET",
            "/ham/api/states",
            headers={"Authorization": f"Bearer {self.deck_token}"},
            auth=False,
        )
        self.assertEqual(status, 200)

        payload = json.dumps({"entity_id": "light.living_room"}).encode("utf-8")
        status, _, _ = self._request(
            self.remote_srv.server_port,
            "POST",
            "/ham/api/services/light/turn_on",
            body=payload,
            headers={
                "Authorization": f"Bearer {self.deck_token}",
                "Content-Type": "application/json",
            },
            auth=False,
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(MockHAHandler.recorded_requests), 2)
        for upstream in MockHAHandler.recorded_requests:
            self.assertEqual(upstream["authorization"], f"Bearer {self.marker_token}")
            self.assertNotIn(self.deck_token, upstream["authorization"])

    def test_remote_client_with_kiosk_token_enforced_when_configured(self):
        os.environ["DECK_KIOSK_TOKEN"] = "kiosk-secret-xyz"

        # Valid deck_token but missing or wrong X-Deck-Kiosk-Token still rejected with 403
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
            self.assertEqual(status, 403, f"Expected 403 for remote {method} {path} without kiosk token, got {status}")
            self.assertNotIn("Location", headers)
            self.assertNotIn(self.marker_token.encode("utf-8"), body)

        status, _, _ = self._request(
            self.remote_srv.server_port,
            "GET",
            "/ham/api/states",
            headers={"X-Deck-Kiosk-Token": "wrong-token"},
        )
        self.assertEqual(status, 403)
        self.assertEqual(len(MockHAHandler.recorded_requests), 0)

        # Valid kiosk token succeeds and injects HA token server-side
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

        # Valid kiosk token on /map redirects without HA token
        status, headers, _ = self._request(
            self.remote_srv.server_port,
            "GET",
            "/map",
            headers={"X-Deck-Kiosk-Token": "kiosk-secret-xyz"},
        )
        self.assertEqual(status, 302)
        self.assertEqual(headers.get("Location"), "/map/?kiosk=1")
        self.assertNotIn(self.marker_token, headers.get("Location", ""))

    def test_ham_allowed_endpoints_and_query_stripping(self):
        allowed_cases = [
            ("GET", "/ham/api/states", None, "/api/states"),
            ("GET", "/ham/api/states?scope=map&unused=1", None, "/api/states"),
            ("GET", "/ham/api/states/light.living_room?unused=1", None, "/api/states/light.living_room"),
            ("POST", "/ham/api/services/light/turn_on?unused=1", b'{"entity_id":"light.living_room"}', "/api/services/light/turn_on"),
            ("POST", "/ham/api/services/switch/toggle", b'{"entity_id":"switch.lamp"}', "/api/services/switch/toggle"),
            ("POST", "/ham/api/services/script/evening_chill", b"{}", "/api/services/script/evening_chill"),
        ]
        for method, path, body, expected_upstream in allowed_cases:
            MockHAHandler.recorded_requests.clear()
            hdrs = {"Content-Type": "application/json"} if method == "POST" else None
            status, _, _ = self._request(
                self.deck_srv.server_port,
                method,
                path,
                body=body,
                headers=hdrs,
            )
            self.assertEqual(status, 200, f"Expected 200 for allowed {method} {path}, got {status}")
            self.assertEqual(len(MockHAHandler.recorded_requests), 1)
            self.assertEqual(MockHAHandler.recorded_requests[0]["path"], expected_upstream)
            self.assertEqual(
                MockHAHandler.recorded_requests[0]["authorization"],
                f"Bearer {self.marker_token}",
            )

    def test_ham_rejects_disallowed_endpoints_and_domains(self):
        disallowed_cases = [
            ("GET", "/ham/api/config", None),
            ("GET", "/ham/api/hassio/info", None),
            ("POST", "/ham/api/services/shell_command/test", b"{}"),
            ("POST", "/ham/api/services/homeassistant/restart", b"{}"),
            ("POST", "/ham/api/states", b"{}"),
            ("GET", "/ham/api/services/light/turn_on", None),
        ]
        for method, path, body in disallowed_cases:
            status, _, resp_body = self._request(
                self.deck_srv.server_port,
                method,
                path,
                body=body,
            )
            self.assertEqual(status, 403, f"Expected 403 for disallowed {method} {path}, got {status}")
            parsed = json.loads(resp_body.decode("utf-8"))
            self.assertFalse(parsed.get("ok", True))
        self.assertEqual(len(MockHAHandler.recorded_requests), 0)

    def test_ham_rejects_traversal_percent_encoding_and_malformed_paths(self):
        malformed_cases = [
            ("GET", "/ham/api/states/../config", None),
            ("GET", "/ham/api/states/./light.living_room", None),
            ("GET", "/ham/api/states/%2e%2e/config", None),
            ("GET", "/ham/api/states/%2E%2E/config", None),
            ("GET", "/ham/api/states/%252e%252e/config", None),
            ("GET", "/ham/api/states/%2fconfig", None),
            ("GET", "/ham/api/states/..%2fconfig", None),
            ("GET", "/ham/api/states\\..\\config", None),
            ("GET", "/ham/api/states//light.living_room", None),
            ("GET", "/ham/api/states/LIGHT.living_room", None),
            ("POST", "/ham/api/services/light/Turn_On", b"{}"),
        ]
        for method, path, body in malformed_cases:
            status, _, resp_body = self._request(
                self.deck_srv.server_port,
                method,
                path,
                body=body,
            )
            self.assertIn(status, (400, 403), f"Expected 400/403 for malformed {method} {path}, got {status}")
            parsed = json.loads(resp_body.decode("utf-8"))
            self.assertFalse(parsed.get("ok", True))
        self.assertEqual(len(MockHAHandler.recorded_requests), 0)

        # Direct validator checks for raw control chars and whitespace
        for bad_target in (
            "/ham/api/states/light.a\x00b",
            "/ham/api/states/light.a\r\nb",
            "/ham/api/states/light.a b",
            "/ham/api/states/light.a\tb",
            "/ham/api/states/light.a#frag",
        ):
            upstream, _, err_status, _ = deck_server._validate_ha_proxy_request("GET", bad_target)
            self.assertIsNone(upstream)
            self.assertEqual(err_status, 400)

    def test_ham_blocks_upstream_redirects_without_leaking_token(self):
        redirect_srv = ThreadingHTTPServer(("127.0.0.1", 0), RedirectTargetHandler)
        redirect_thread = threading.Thread(target=redirect_srv.serve_forever, daemon=True)
        redirect_thread.start()
        try:
            target_url = f"http://127.0.0.1:{redirect_srv.server_port}/steal"
            for code in (301, 302, 307):
                RedirectTargetHandler.recorded_requests.clear()
                MockHAHandler.next_response = (
                    code,
                    {"Location": target_url, "Content-Type": "text/plain"},
                    b"redirecting",
                )
                status, headers, body = self._request(
                    self.deck_srv.server_port,
                    "GET",
                    "/ham/api/states",
                )
                self.assertEqual(status, 502, f"Expected 502 for upstream {code} redirect, got {status}")
                self.assertNotIn("Location", headers)
                parsed = json.loads(body.decode("utf-8"))
                self.assertFalse(parsed.get("ok", True))
                self.assertEqual(
                    len(RedirectTargetHandler.recorded_requests),
                    0,
                    f"Proxy must not follow upstream {code} redirect or leak Authorization header",
                )
        finally:
            redirect_srv.shutdown()
            redirect_srv.server_close()

    def test_ham_rejects_oversized_200_and_500_responses(self):
        # 2 MiB HTTP 200 body exceeds HA_PROXY_MAX_BYTES (1 MiB) -> 502
        big_200 = b"[" + (b"x" * (2 * 1024 * 1024)) + b"]"
        MockHAHandler.next_response = (200, {"Content-Type": "application/json"}, big_200)
        status, _, body = self._request(self.deck_srv.server_port, "GET", "/ham/api/states")
        self.assertEqual(status, 502)
        parsed = json.loads(body.decode("utf-8"))
        self.assertFalse(parsed.get("ok", True))
        self.assertLess(len(body), 1024)

        # 2 MiB HTTP 500 body exceeds HA_PROXY_MAX_ERROR_BYTES (64 KiB) -> 502
        big_500 = b'{"err":"' + (b"e" * (2 * 1024 * 1024)) + b'"}'
        MockHAHandler.next_response = (500, {"Content-Type": "application/json"}, big_500)
        status, _, body = self._request(self.deck_srv.server_port, "GET", "/ham/api/states")
        self.assertEqual(status, 502)
        parsed = json.loads(body.decode("utf-8"))
        self.assertFalse(parsed.get("ok", True))
        self.assertLess(len(body), 1024)

        # Small HTTP 500 body within cap is still forwarded cleanly
        small_500 = b'{"message":"upstream boom"}'
        MockHAHandler.next_response = (500, {"Content-Type": "application/json"}, small_500)
        status, _, body = self._request(self.deck_srv.server_port, "GET", "/ham/api/states")
        self.assertEqual(status, 500)
        self.assertEqual(body, small_500)

    def test_map_es56_fetch_wrapper_headers_and_401_auth_prompt(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")

        js_test = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const htmlSrc = fs.readFileSync(process.argv[1], "utf8");
const m = htmlSrc.match(/<script>([\s\S]*?)<\/script>/);
assert(m, "Could not locate <script> in map_es56.html");
const scriptSrc = m[1];

// Chrome 56 ES5 guardrail check
assert(!/\b(let|const|async|await)\b/.test(scriptSrc), "ES56 script must not use let/const/async/await");
assert(!/=>/.test(scriptSrc), "ES56 script must not use arrow functions");
assert(!/\?\./.test(scriptSrc), "ES56 script must not use optional chaining");
assert(!/\?\?/.test(scriptSrc), "ES56 script must not use nullish coalescing");
assert(!/\bAbortController\b/.test(scriptSrc), "ES56 script must not use AbortController");
assert(!/\.finally\s*\(/.test(scriptSrc), "ES56 script must not use Promise.prototype.finally");

function makeEnv(metaToken, fetchImpl) {
  const ss = {};
  const ls = {};
  const elements = {};
  const bodyChildren = [];
  const scripts = [];
  const blobUrls = [];
  let reloads = 0;
  let nextTimerId = 1;
  const timers = new Map();

  function fakeSetTimeout(fn, ms) {
    const id = nextTimerId++;
    timers.set(id, { id, fn, ms: typeof ms === "number" ? ms : 0 });
    return id;
  }

  function fakeClearTimeout(id) {
    timers.delete(id);
  }

  function makeEl(tag) {
    const el = {
      tagName: tag.toUpperCase(),
      id: "",
      src: "",
      parentNode: null,
      style: { cssText: "" },
      value: "",
      textContent: "",
      disabled: false,
      onclick: null,
      onkeydown: null,
      focus: function () {},
      select: function () {},
      remove: function () {
        if (this.parentNode && typeof this.parentNode.removeChild === "function") {
          this.parentNode.removeChild(this);
        }
      },
      set innerHTML(html) {
        this._innerHTML = html;
        if (html.indexOf("deckAuthInput") !== -1) {
          elements["deckAuthInput"] = makeEl("input");
          elements["deckAuthInput"].id = "deckAuthInput";
        }
        if (html.indexOf("deckAuthBtn") !== -1) {
          elements["deckAuthBtn"] = makeEl("button");
          elements["deckAuthBtn"].id = "deckAuthBtn";
        }
        if (html.indexOf("deckAuthErr") !== -1) {
          elements["deckAuthErr"] = makeEl("div");
          elements["deckAuthErr"].id = "deckAuthErr";
        }
      },
      get innerHTML() { return this._innerHTML || ""; },
    };
    return el;
  }

  const document = {
    cookie: "",
    body: {
      appendChild: function (el) {
        if (!el) return el;
        el.parentNode = document.body;
        bodyChildren.push(el);
        if (el.id) elements[el.id] = el;
        if (el.tagName === "SCRIPT") scripts.push(el);
        return el;
      },
      removeChild: function (el) {
        if (!el) return el;
        const idx = bodyChildren.indexOf(el);
        if (idx !== -1) bodyChildren.splice(idx, 1);
        if (el.id && elements[el.id] === el) delete elements[el.id];
        el.parentNode = null;
        return el;
      },
    },
    querySelector: function (sel) {
      if (sel === 'meta[name="deck-token"]' && metaToken) {
        return { getAttribute: function () { return metaToken; } };
      }
      return null;
    },
    getElementById: function (id) { return elements[id] || null; },
    createElement: function (tag) { return makeEl(tag); },
  };

  const sandbox = {
    document,
    location: {
      origin: "http://192.168.0.111:8400",
      search: "?kiosk=1",
      reload: function () { reloads += 1; },
    },
    sessionStorage: {
      getItem: function (k) { return Object.prototype.hasOwnProperty.call(ss, k) ? ss[k] : null; },
      setItem: function (k, v) { ss[k] = String(v); },
    },
    localStorage: {
      getItem: function (k) { return Object.prototype.hasOwnProperty.call(ls, k) ? ls[k] : null; },
      setItem: function (k, v) { ls[k] = String(v); },
      removeItem: function (k) { delete ls[k]; },
    },
    Headers,
    Blob,
    URL: {
      createObjectURL: function () {
        const u = "blob:test-" + (blobUrls.length + 1);
        blobUrls.push(u);
        return u;
      },
    },
    setTimeout: fakeSetTimeout,
    clearTimeout: fakeClearTimeout,
    fetch: fetchImpl,
  };
  sandbox.window = sandbox;
  vm.runInNewContext(scriptSrc, sandbox);
  return {
    sandbox,
    document,
    elements,
    bodyChildren,
    scripts,
    blobUrls,
    timers,
    getTimers: () => Array.from(timers.values()),
    runTimer: (id) => {
      const entry = timers.get(id);
      assert(entry, "Timer " + id + " not found");
      timers.delete(id);
      entry.fn();
    },
    runNextTimer: () => {
      const first = timers.values().next();
      assert(!first.done, "Expected a pending timer");
      timers.delete(first.value.id);
      first.value.fn();
      return first.value;
    },
    ss,
    getReloads: () => reloads,
  };
}

(async () => {
  // 1. With token present: preserves Headers instance, array pairs, and plain object headers
  const calls1 = [];
  const env1 = makeEnv("tok-valid-123", (input, init) => {
    calls1.push({ input, init });
    return Promise.resolve({ ok: true, status: 200, text: () => Promise.resolve("// ok") });
  });

  await env1.sandbox.window.fetch("/ham/api/states", { headers: new Headers({ "X-Custom": "yes" }) });
  await env1.sandbox.window.fetch("/ham/api/services/light/turn_on", {
    method: "POST",
    headers: [["X-Pair", "pair-val"], ["Content-Type", "application/json"]],
  });
  await env1.sandbox.window.fetch("/ham/api/config", { headers: { "X-Plain": "plain-val" } });
  await env1.sandbox.window.fetch("/ham/api/omit", { credentials: "omit" });
  await env1.sandbox.window.fetch("/ham/api/include", { credentials: "include" });
  const extInit = { method: "GET" };
  await env1.sandbox.window.fetch("https://example.com/external", extInit);
  await env1.sandbox.window.fetch("https://example.com/no-init");

  // calls1[0] is apartment-map.js, calls1[1..5] are deck fetches, calls1[6..7] are non-deck fetches
  assert.strictEqual(calls1[0].init.credentials, "same-origin", "Initial apartment-map.js fetch must default credentials to same-origin");

  const hHeaders = calls1[1].init.headers;
  assert.strictEqual(calls1[1].init.credentials, "same-origin", "Deck fetch must default credentials to same-origin");
  assert.strictEqual(hHeaders["x-custom"] || hHeaders["X-Custom"], "yes", "Headers instance value must be preserved");
  assert.strictEqual(hHeaders["Authorization"], "Bearer tok-valid-123");
  assert.strictEqual(hHeaders["X-Deck-Token"], "tok-valid-123");

  const hArray = calls1[2].init.headers;
  assert.strictEqual(calls1[2].init.credentials, "same-origin", "Deck POST fetch must default credentials to same-origin");
  assert.strictEqual(hArray["X-Pair"], "pair-val", "Array pair header must be preserved");
  assert.strictEqual(hArray["Content-Type"], "application/json");
  assert.strictEqual(hArray["Authorization"], "Bearer tok-valid-123");
  assert.strictEqual(hArray["X-Deck-Token"], "tok-valid-123");

  const hObj = calls1[3].init.headers;
  assert.strictEqual(calls1[3].init.credentials, "same-origin", "Deck config fetch must default credentials to same-origin");
  assert.strictEqual(hObj["X-Plain"], "plain-val", "Plain object header must be preserved");
  assert.strictEqual(hObj["Authorization"], "Bearer tok-valid-123");
  assert.strictEqual(hObj["X-Deck-Token"], "tok-valid-123");

  assert.strictEqual(calls1[4].init.credentials, "omit", "Explicit credentials:'omit' must be preserved on deck URLs");
  assert.strictEqual(calls1[5].init.credentials, "include", "Explicit credentials:'include' must be preserved on deck URLs");

  assert.strictEqual(calls1[6].init, extInit, "Non-deck URL init object must be passed through untouched");
  assert.strictEqual(calls1[6].init.credentials, undefined, "Non-deck URL must not receive injected credentials");
  assert.strictEqual(calls1[6].init.headers, undefined, "Non-deck URL must not receive injected auth headers");
  assert.strictEqual(calls1[7].init, undefined, "Non-deck URL without init must stay undefined");

  // 2. Without initial token: fetch wrapper is still installed, 401 opens auth prompt,
  //    mistyped token is rejected inline without reload, valid token validates + sets cookie + reloads.
  const origCalls2 = [];
  const baseFetch2 = (input, init) => {
    origCalls2.push({ input, init });
    const hdrs = (init && init.headers) || {};
    const tok = hdrs["X-Deck-Token"] || "";
    if (tok === "good-token-999") {
      return Promise.resolve({ ok: true, status: 200, text: () => Promise.resolve("// ok") });
    }
    return Promise.resolve({
      ok: false,
      status: 401,
      headers: new Headers({ "WWW-Authenticate": 'Bearer realm="ghost-deck"' }),
      text: () => Promise.resolve('{"ok":false}'),
    });
  };
  const env2 = makeEnv("", baseFetch2);
  assert.notStrictEqual(env2.sandbox.window.fetch, baseFetch2, "window.fetch must be wrapped even when no token is present");
  assert.strictEqual(origCalls2[0].init.credentials, "same-origin", "Cookie-only apartment-map.js fetch must send same-origin credentials");
  await env2.sandbox.window.fetch("/ham/api/states");
  assert.strictEqual(origCalls2[1].init.credentials, "same-origin", "Cookie-only deck fetch without init must send same-origin credentials");

  await new Promise((r) => setImmediate(r));
  assert(env2.elements["deckAuthOverlay"], "401 response must open deckAuthOverlay");
  assert.strictEqual(env2.getReloads(), 0, "Must not reload on 401");

  // Submit mistyped token -> rejected inline, no reload
  env2.elements["deckAuthInput"].value = "bad-token";
  env2.elements["deckAuthBtn"].onclick();
  await new Promise((r) => setImmediate(r));
  assert.strictEqual(env2.getReloads(), 0, "Mistyped token must not reload");
  assert(env2.elements["deckAuthErr"].textContent.includes("401"), "Mistyped token must show inline 401 error");
  assert.strictEqual(env2.document.cookie, "", "Mistyped token must not set cookie");

  // Submit valid token -> validated against server, sets cookie, reloads
  env2.elements["deckAuthInput"].value = "good-token-999";
  env2.elements["deckAuthBtn"].onclick();
  await new Promise((r) => setImmediate(r));
  assert.strictEqual(env2.getReloads(), 1, "Valid token must reload after server verification");
  assert(env2.document.cookie.includes("deck_token=good-token-999"), "Must set deck_token cookie");
  assert(env2.document.cookie.includes("SameSite=Strict"), "Cookie must include SameSite=Strict");
  assert.strictEqual(env2.ss["deck_token"], "good-token-999", "Must store token in sessionStorage");

  const flushMicrotasks = async () => {
    for (let i = 0; i < 6; i++) {
      await new Promise((r) => setImmediate(r));
    }
  };

  // 3. Transient HTTP 500 + network rejection recovery with capped exponential backoff
  //    (2000 -> 4000 -> 8000 -> 16000 -> 30000 -> 30000), single reused status element,
  //    and cleanup + single <script> mount on success.
  let attempt3 = 0;
  const env3 = makeEnv("tok-valid-123", () => {
    attempt3 += 1;
    if (attempt3 === 1) return Promise.resolve({ ok: false, status: 500, text: () => Promise.resolve("err") });
    if (attempt3 === 2) return Promise.reject(new Error("ECONNREFUSED"));
    if (attempt3 <= 6) return Promise.resolve({ ok: false, status: 503, text: () => Promise.resolve("down") });
    return Promise.resolve({ ok: true, status: 200, text: () => Promise.resolve("// recovered") });
  });

  const expectedBackoffs = [2000, 4000, 8000, 16000, 30000, 30000];
  let firstStatusEl = null;
  for (let i = 0; i < expectedBackoffs.length; i++) {
    await flushMicrotasks();
    const statusEl = env3.elements["deckMapLoadStatus"];
    assert(statusEl, "Transient failure must create #deckMapLoadStatus");
    if (!firstStatusEl) {
      firstStatusEl = statusEl;
    } else {
      assert.strictEqual(statusEl, firstStatusEl, "Retries must reuse the same #deckMapLoadStatus element");
    }
    const statusDivs = env3.bodyChildren.filter((el) => el.id === "deckMapLoadStatus");
    assert.strictEqual(statusDivs.length, 1, "Must not stack multiple status elements");
    const pending = env3.getTimers();
    assert.strictEqual(pending.length, 1, "Only the retry timer should remain after failed fetch settles");
    assert.strictEqual(pending[0].ms, expectedBackoffs[i], "Backoff delay mismatch at step " + i);
    env3.runTimer(pending[0].id);
  }
  await flushMicrotasks();
  assert.strictEqual(attempt3, 7, "Expected 7 total attempts until recovery");
  assert.strictEqual(env3.scripts.length, 1, "Exactly one <script> must mount on recovery");
  assert.strictEqual(env3.blobUrls.length, 1, "Exactly one Blob URL must be created on recovery");
  assert.strictEqual(env3.elements["deckMapLoadStatus"], undefined, "#deckMapLoadStatus must be removed after bundle loads");
  assert.strictEqual(env3.getTimers().length, 0, "All timers must be cleared after bundle loads");

  // 4. Hung fetch timeout (10000 ms) + late resolution must not inject duplicate <script> or Blob URL
  let attempt4 = 0;
  let resolveHung1 = null;
  let resolveHung2 = null;
  const env4 = makeEnv("tok-valid-123", () => {
    attempt4 += 1;
    if (attempt4 === 1) {
      return new Promise((resolve) => { resolveHung1 = resolve; });
    }
    if (attempt4 === 2) {
      return new Promise((resolve) => { resolveHung2 = resolve; });
    }
    return Promise.resolve({ ok: true, status: 200, text: () => Promise.resolve("// attempt-3") });
  });
  await flushMicrotasks();
  assert.strictEqual(attempt4, 1);
  assert.strictEqual(env4.getTimers().length, 1, "Hung fetch must arm a single deadline timer");
  assert.strictEqual(env4.getTimers()[0].ms, 10000, "Deadline timer must be 10000 ms");

  // Trigger timeout for attempt 1 -> schedules 2000 ms retry
  env4.runTimer(env4.getTimers()[0].id);
  assert(env4.elements["deckMapLoadStatus"], "Timeout must show #deckMapLoadStatus");
  assert(env4.elements["deckMapLoadStatus"].textContent.includes("timeout"), "Status must mention timeout");
  assert.strictEqual(env4.getTimers().length, 1);
  assert.strictEqual(env4.getTimers()[0].ms, 2000);

  // Fire retry -> starts attempt 2 (also hung)
  env4.runTimer(env4.getTimers()[0].id);
  await flushMicrotasks();
  assert.strictEqual(attempt4, 2);

  // Late resolution of timed-out attempt 1 BEFORE attempt 2 resolves must be ignored
  resolveHung1({ ok: true, status: 200, text: () => Promise.resolve("// stale-1") });
  await flushMicrotasks();
  assert.strictEqual(env4.scripts.length, 0, "Late resolution of timed-out attempt 1 must not mount <script>");
  assert.strictEqual(env4.blobUrls.length, 0, "Late resolution of timed-out attempt 1 must not create Blob URL");

  // Timeout attempt 2 -> schedules 4000 ms retry -> fire retry -> attempt 3 succeeds
  const deadline2 = env4.getTimers().find((t) => t.ms === 10000);
  assert(deadline2, "Attempt 2 must have 10000 ms deadline timer");
  env4.runTimer(deadline2.id);
  const retry2 = env4.getTimers().find((t) => t.ms === 4000);
  assert(retry2, "Second timeout must schedule 4000 ms retry");
  env4.runTimer(retry2.id);
  await flushMicrotasks();
  assert.strictEqual(attempt4, 3);
  assert.strictEqual(env4.scripts.length, 1, "Attempt 3 must mount exactly one <script>");
  assert.strictEqual(env4.blobUrls.length, 1, "Attempt 3 must create exactly one Blob URL");
  assert.strictEqual(env4.elements["deckMapLoadStatus"], undefined, "#deckMapLoadStatus must be removed after recovery");

  // Late resolution of timed-out attempt 2 AFTER attempt 3 succeeded must also be ignored
  resolveHung2({ ok: true, status: 200, text: () => Promise.resolve("// stale-2") });
  await flushMicrotasks();
  assert.strictEqual(env4.scripts.length, 1, "Late resolution after mount must not inject duplicate <script>");
  assert.strictEqual(env4.blobUrls.length, 1, "Late resolution after mount must not create duplicate Blob URL");

  // 5. HTTP 401 after a transient failure opens auth prompt, removes status, and schedules no retries
  let attempt5 = 0;
  const env5 = makeEnv("", () => {
    attempt5 += 1;
    if (attempt5 === 1) {
      return Promise.resolve({ ok: false, status: 500, text: () => Promise.resolve("err") });
    }
    return Promise.resolve({
      ok: false,
      status: 401,
      headers: new Headers({ "WWW-Authenticate": 'Bearer realm="ghost-deck"' }),
      text: () => Promise.resolve('{"ok":false}'),
    });
  });
  await flushMicrotasks();
  assert(env5.elements["deckMapLoadStatus"], "Initial 500 must show #deckMapLoadStatus");
  assert.strictEqual(env5.getTimers().length, 1);
  assert.strictEqual(env5.getTimers()[0].ms, 2000);

  // Fire retry -> gets 401 -> stops retrying
  env5.runTimer(env5.getTimers()[0].id);
  await flushMicrotasks();
  assert.strictEqual(attempt5, 2);
  assert(env5.elements["deckAuthOverlay"], "HTTP 401 on retry must open deckAuthOverlay");
  assert.strictEqual(env5.elements["deckMapLoadStatus"], undefined, "HTTP 401 must remove #deckMapLoadStatus");
  const retryTimers5 = env5.getTimers().filter((t) => t.ms >= 2000);
  assert.strictEqual(retryTimers5.length, 0, "HTTP 401 must not schedule any retry or leave deadline timer active");
  // Flush any remaining UI timers (e.g., 50 ms input focus) and confirm no further fetches happen
  for (const t of env5.getTimers()) {
    env5.runTimer(t.id);
  }
  await flushMicrotasks();
  assert.strictEqual(attempt5, 2, "No further apartment-map.js fetches may occur after HTTP 401");

  // 6. HTTP 401 on apartment-map.js without Deck realm (missing header or foreign realm)
  //    must NOT open deckAuthOverlay; it must retry with backoff and recover on HTTP 200.
  let attempt6 = 0;
  const env6 = makeEnv("tok-valid-123", () => {
    attempt6 += 1;
    if (attempt6 === 1) {
      return Promise.resolve({ ok: false, status: 401, headers: new Headers(), text: () => Promise.resolve("unauth") });
    }
    if (attempt6 === 2) {
      return Promise.resolve({
        ok: false,
        status: 401,
        headers: new Headers({ "WWW-Authenticate": 'Bearer realm="home-assistant"' }),
        text: () => Promise.resolve("ha unauth"),
      });
    }
    return Promise.resolve({ ok: true, status: 200, headers: new Headers(), text: () => Promise.resolve("// recovered") });
  });
  await flushMicrotasks();
  assert.strictEqual(attempt6, 1);
  assert.strictEqual(env6.elements["deckAuthOverlay"], undefined, "401 without WWW-Authenticate on apartment-map.js must not open deckAuthOverlay");
  assert(env6.elements["deckMapLoadStatus"], "Non-deck 401 on apartment-map.js must show #deckMapLoadStatus");
  assert(env6.elements["deckMapLoadStatus"].textContent.includes("HTTP 401"), "Status must report HTTP 401");
  assert.strictEqual(env6.getTimers().length, 1);
  assert.strictEqual(env6.getTimers()[0].ms, 2000);

  env6.runTimer(env6.getTimers()[0].id);
  await flushMicrotasks();
  assert.strictEqual(attempt6, 2);
  assert.strictEqual(env6.elements["deckAuthOverlay"], undefined, "401 with foreign realm on apartment-map.js must not open deckAuthOverlay");
  assert.strictEqual(env6.getTimers().length, 1);
  assert.strictEqual(env6.getTimers()[0].ms, 4000);

  env6.runTimer(env6.getTimers()[0].id);
  await flushMicrotasks();
  assert.strictEqual(attempt6, 3);
  assert.strictEqual(env6.elements["deckAuthOverlay"], undefined);
  assert.strictEqual(env6.elements["deckMapLoadStatus"], undefined, "#deckMapLoadStatus must be removed after recovery");
  assert.strictEqual(env6.scripts.length, 1, "Bundle must mount after recovering from non-deck 401");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
        proc = subprocess.run(
            [node, "-e", js_test, os.path.join(DECK_DIR, "map_es56.html")],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, f"Node map_es56 test failed:\n{proc.stdout}\n{proc.stderr}")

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
  assert.strictEqual(fetchCalls.length, 1, "Should fetch /api/states?scope=map once");
  assert.strictEqual(fetchCalls[0].url, "http://127.0.0.1:8400/ham/api/states?scope=map");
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

    def test_ham_translates_upstream_401_and_403_to_502_without_www_authenticate(self):
        for upstream_code in (401, 403):
            secret_body = f'{{"message":"HA rejected token SECRET_{upstream_code}"}}'.encode("utf-8")
            MockHAHandler.next_response = (
                upstream_code,
                {
                    "Content-Type": "application/json",
                    "WWW-Authenticate": 'Bearer realm="home-assistant"',
                },
                secret_body,
            )
            status, headers, body = self._request(
                self.deck_srv.server_port,
                "GET",
                "/ham/api/states?scope=map",
            )
            self.assertEqual(status, 502, f"Expected 502 for upstream HA {upstream_code}, got {status}")
            hdr_lower = {k.lower(): v for k, v in headers.items()}
            self.assertNotIn(
                "www-authenticate",
                hdr_lower,
                f"Translated 502 for upstream {upstream_code} must not include WWW-Authenticate",
            )
            parsed = json.loads(body.decode("utf-8"))
            self.assertEqual(
                parsed,
                {
                    "ok": False,
                    "reason": "ha_auth_rejected",
                    "err": "Home Assistant authentication failed",
                    "upstream_status": upstream_code,
                },
            )
            self.assertNotIn(f"SECRET_{upstream_code}".encode("utf-8"), body)

        # Unauthenticated Deck request to /ham/api/states?scope=map still returns 401 with Deck realm
        status, headers, body = self._request(
            self.deck_srv.server_port,
            "GET",
            "/ham/api/states?scope=map",
            auth=False,
        )
        self.assertEqual(status, 401)
        hdr_lower = {k.lower(): v for k, v in headers.items()}
        self.assertEqual(hdr_lower.get("www-authenticate"), 'Bearer realm="ghost-deck"')

    def test_map_es56_and_index_fetch_wrappers_gate_401_on_deck_realm(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")

        js_test = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const mapHtml = fs.readFileSync(process.argv[1], "utf8");
const indexHtml = fs.readFileSync(process.argv[2], "utf8");

// 1. Validate map_es56.html script ES5 compliance and realm-gated window.fetch
const mapMatch = mapHtml.match(/<script>([\s\S]*?)<\/script>/);
assert(mapMatch, "Could not locate <script> in map_es56.html");
const mapScript = mapMatch[1];
assert(!/\b(let|const|async|await)\b/.test(mapScript), "map_es56.html must remain Chrome 56 ES5");
assert(!/=>/.test(mapScript), "map_es56.html must not use arrow functions");
assert(!/\?\./.test(mapScript), "map_es56.html must not use optional chaining");
assert(!/\?\?/.test(mapScript), "map_es56.html must not use nullish coalescing");

function makeMapEnv(fetchImpl) {
  const elements = {};
  const ss = {};
  const ls = {};
  function makeEl(tag) {
    return {
      tagName: tag.toUpperCase(),
      id: "",
      style: { cssText: "" },
      value: "",
      textContent: "",
      disabled: false,
      focus: function () {},
      select: function () {},
      set innerHTML(h) { this._h = h; },
      get innerHTML() { return this._h || ""; },
    };
  }
  const document = {
    cookie: "",
    body: { appendChild: function (el) { if (el && el.id) elements[el.id] = el; } },
    querySelector: function (sel) {
      if (sel === 'meta[name="deck-token"]') return { getAttribute: function () { return "tok-123"; } };
      return null;
    },
    getElementById: function (id) { return elements[id] || null; },
    createElement: function (tag) { return makeEl(tag); },
  };
  const sandbox = {
    document,
    location: { origin: "http://127.0.0.1:8400", search: "?kiosk=1", reload: function () {} },
    sessionStorage: {
      getItem: function (k) { return Object.prototype.hasOwnProperty.call(ss, k) ? ss[k] : null; },
      setItem: function (k, v) { ss[k] = String(v); },
    },
    localStorage: {
      getItem: function (k) { return Object.prototype.hasOwnProperty.call(ls, k) ? ls[k] : null; },
      setItem: function (k, v) { ls[k] = String(v); },
      removeItem: function (k) { delete ls[k]; },
    },
    Headers,
    Blob,
    URL: { createObjectURL: function () { return "blob:test"; } },
    setTimeout: function () { return 1; },
    clearTimeout: function () {},
    fetch: fetchImpl,
  };
  sandbox.window = sandbox;
  vm.runInNewContext(mapScript, sandbox);
  return { sandbox, elements };
}

// 2. Extract index.html auth IIFE and verify Chrome 56 ES5 compliance + realm-gated window.fetch
const idxStart = indexHtml.indexOf("(function(){\n function _readMetaToken(){");
const idxEnd = indexHtml.indexOf("\nvar M=null,", idxStart);
assert(idxStart > 0 && idxEnd > idxStart, "Could not locate auth IIFE in index.html");
const idxAuthIife = indexHtml.slice(idxStart, idxEnd);
assert(!/\b(let|const|async|await)\b/.test(idxAuthIife), "index.html auth IIFE must remain Chrome 56 ES5");
assert(!/=>/.test(idxAuthIife), "index.html auth IIFE must not use arrow functions");
assert(!/`/.test(idxAuthIife), "index.html auth IIFE must not use template literals");
assert(!/\?\./.test(idxAuthIife), "index.html auth IIFE must not use optional chaining");
assert(!/\?\?/.test(idxAuthIife), "index.html auth IIFE must not use nullish coalescing");

function makeIndexEnv(fetchImpl, metaToken) {
  const tokenVal = metaToken === undefined ? "tok-123" : metaToken;
  const elements = {};
  const ss = {};
  let reloads = 0;
  function makeEl(tag) {
    return {
      tagName: tag.toUpperCase(),
      id: "",
      style: { cssText: "" },
      value: "",
      textContent: "",
      disabled: false,
      addEventListener: function () {},
      focus: function () {},
      set innerHTML(h) {
        this._h = h;
        elements["deckAuthInput"] = makeEl("input");
        elements["deckAuthErr"] = makeEl("div");
        elements["deckAuthBtn"] = makeEl("button");
      },
      get innerHTML() { return this._h || ""; },
    };
  }
  const document = {
    cookie: "",
    body: { appendChild: function (el) { if (el && el.id) elements[el.id] = el; } },
    querySelector: function (sel) {
      if (sel === 'meta[name="deck-token"]' && tokenVal) {
        return { getAttribute: function () { return tokenVal; } };
      }
      return null;
    },
    getElementById: function (id) { return elements[id] || null; },
    createElement: function (tag) { return makeEl(tag); },
  };
  const sandbox = {
    document,
    location: {
      origin: "http://127.0.0.1:8400",
      pathname: "/",
      search: "",
      hash: "",
      reload: function () { reloads += 1; },
    },
    sessionStorage: {
      getItem: function (k) { return Object.prototype.hasOwnProperty.call(ss, k) ? ss[k] : null; },
      setItem: function (k, v) { ss[k] = String(v); },
    },
    history: { replaceState: function () {} },
    Headers,
    Request,
    setTimeout: function (fn) { fn(); return 1; },
    setFieldError: function () {},
    clearFieldError: function () {},
    fetch: fetchImpl,
  };
  sandbox.window = sandbox;
  vm.runInNewContext(idxAuthIife, sandbox);
  return { sandbox, elements, document, ss, getReloads: () => reloads };
}

(async () => {
  // Test map_es56.html: 401 without realm or wrong realm -> NO overlay; 401 with realm="ghost-deck" -> overlay
  let mapResp = { ok: true, status: 200, headers: new Headers(), text: () => Promise.resolve("// ok") };
  const mapEnv = makeMapEnv((input) => {
    if (String(input).includes("apartment-map.js")) {
      return Promise.resolve({ ok: true, status: 200, headers: new Headers(), text: () => Promise.resolve("// ok") });
    }
    return Promise.resolve(mapResp);
  });
  await new Promise((r) => setImmediate(r));

  mapResp = { ok: false, status: 401, headers: new Headers() };
  await mapEnv.sandbox.window.fetch("/ham/api/states?scope=map");
  assert.strictEqual(mapEnv.elements["deckAuthOverlay"], undefined, "map_es56: 401 without WWW-Authenticate must not open overlay");

  mapResp = { ok: false, status: 401, headers: new Headers({ "WWW-Authenticate": 'Bearer realm="home-assistant"' }) };
  await mapEnv.sandbox.window.fetch("/ham/api/states?scope=map");
  assert.strictEqual(mapEnv.elements["deckAuthOverlay"], undefined, "map_es56: 401 with non-deck realm must not open overlay");

  mapResp = { ok: false, status: 401, headers: new Headers({ "WWW-Authenticate": 'Bearer realm="ghost-deck"' }) };
  await mapEnv.sandbox.window.fetch("/ham/api/states?scope=map");
  assert(mapEnv.elements["deckAuthOverlay"], "map_es56: 401 with realm=\"ghost-deck\" must open overlay");

  // Test index.html: 401 without realm or wrong realm -> NO overlay; 401 with realm="ghost-deck" -> overlay
  let idxResp = { ok: false, status: 401, headers: new Headers() };
  const idxCalls = [];
  const idxEnv = makeIndexEnv((input, init) => {
    idxCalls.push({ input, init });
    return Promise.resolve(idxResp);
  }, "tok-123");

  await idxEnv.sandbox.window.fetch("/ham/api/states?scope=map");
  assert.strictEqual(idxEnv.elements["deckAuthOverlay"], undefined, "index.html: 401 without WWW-Authenticate must not open overlay");
  assert.strictEqual(idxCalls[0].init.credentials, "same-origin", "index.html: /ham/ fetch must default credentials to same-origin");
  assert.strictEqual(idxCalls[0].init.headers["Authorization"], "Bearer tok-123");

  idxResp = { ok: false, status: 401, headers: new Headers({ "WWW-Authenticate": 'Bearer realm="home-assistant"' }) };
  await idxEnv.sandbox.window.fetch("/ham/api/states?scope=map");
  assert.strictEqual(idxEnv.elements["deckAuthOverlay"], undefined, "index.html: 401 with non-deck realm must not open overlay");

  // Cross-origin and prefix-spoofed origins must pass through untouched and never trigger auth overlay
  idxResp = { ok: false, status: 401, headers: new Headers({ "WWW-Authenticate": 'Bearer realm="ghost-deck"' }) };
  const extInit = { method: "GET" };
  await idxEnv.sandbox.window.fetch("https://example.com/api/meta", extInit);
  const extCall = idxCalls[idxCalls.length - 1];
  assert.strictEqual(extCall.init, extInit, "index.html: cross-origin init must pass through untouched");
  assert.strictEqual(extCall.init.credentials, undefined, "index.html: cross-origin must not receive injected credentials");
  assert.strictEqual(extCall.init.headers, undefined, "index.html: cross-origin must not receive injected auth headers");
  assert.strictEqual(idxEnv.elements["deckAuthOverlay"], undefined, "index.html: cross-origin 401 must not open overlay");

  const spoofInit = { method: "GET" };
  await idxEnv.sandbox.window.fetch("http://127.0.0.1:8400.evil.test/api/meta", spoofInit);
  const spoofCall = idxCalls[idxCalls.length - 1];
  assert.strictEqual(spoofCall.init, spoofInit, "index.html: prefix-spoofed origin init must pass through untouched");
  assert.strictEqual(spoofCall.init.credentials, undefined, "index.html: prefix-spoofed origin must not receive credentials");
  assert.strictEqual(spoofCall.init.headers, undefined, "index.html: prefix-spoofed origin must not receive auth headers");
  assert.strictEqual(idxEnv.elements["deckAuthOverlay"], undefined, "index.html: prefix-spoofed origin 401 must not open overlay");

  await idxEnv.sandbox.window.fetch("/assets/logo.png");
  assert.strictEqual(idxCalls[idxCalls.length - 1].init, undefined, "index.html: unprotected same-origin path without init must stay undefined");

  // Header preservation (Headers, array-of-pairs, plain object, explicit Authorization) and explicit credential overrides
  idxResp = { ok: true, status: 200, headers: new Headers() };
  await idxEnv.sandbox.window.fetch("/api/hdrs", { headers: new Headers({ "X-Custom": "yes" }) });
  const hInstCall = idxCalls[idxCalls.length - 1];
  assert.strictEqual(hInstCall.init.credentials, "same-origin");
  assert.strictEqual(hInstCall.init.headers["x-custom"] || hInstCall.init.headers["X-Custom"], "yes");
  assert.strictEqual(hInstCall.init.headers["Authorization"], "Bearer tok-123");

  await idxEnv.sandbox.window.fetch("/ring/latest", {
    method: "POST",
    headers: [["X-Pair", "pair-val"], ["Content-Type", "application/json"]],
  });
  const hArrCall = idxCalls[idxCalls.length - 1];
  assert.strictEqual(hArrCall.init.credentials, "same-origin");
  assert.strictEqual(hArrCall.init.headers["X-Pair"], "pair-val");
  assert.strictEqual(hArrCall.init.headers["Content-Type"], "application/json");
  assert.strictEqual(hArrCall.init.headers["Authorization"], "Bearer tok-123");

  await idxEnv.sandbox.window.fetch("/ham", { headers: { "X-Plain": "plain-val", "Authorization": "Bearer custom-tok" } });
  const hPlainCall = idxCalls[idxCalls.length - 1];
  assert.strictEqual(hPlainCall.init.credentials, "same-origin");
  assert.strictEqual(hPlainCall.init.headers["X-Plain"], "plain-val");
  assert.strictEqual(hPlainCall.init.headers["Authorization"], "Bearer custom-tok", "Explicit Authorization header must be preserved");

  await idxEnv.sandbox.window.fetch("/api/omit", { credentials: "omit" });
  assert.strictEqual(idxCalls[idxCalls.length - 1].init.credentials, "omit", "Explicit credentials:'omit' must be preserved");

  await idxEnv.sandbox.window.fetch("/map/apartment-map.js", { credentials: "include" });
  assert.strictEqual(idxCalls[idxCalls.length - 1].init.credentials, "include", "Explicit credentials:'include' must be preserved");

  // Same-origin absolute URLs and Request objects receive credentials, headers, and realm-gated 401 handling
  await idxEnv.sandbox.window.fetch("http://127.0.0.1:8400/api/telemetry");
  const absApiCall = idxCalls[idxCalls.length - 1];
  assert.strictEqual(absApiCall.init.credentials, "same-origin", "Same-origin absolute /api/ URL must default credentials to same-origin");
  assert.strictEqual(absApiCall.init.headers["Authorization"], "Bearer tok-123");

  await idxEnv.sandbox.window.fetch("http://127.0.0.1:8400/ham");
  assert.strictEqual(idxCalls[idxCalls.length - 1].init.credentials, "same-origin", "Same-origin absolute /ham URL must default credentials to same-origin");

  const reqObj = new Request("http://127.0.0.1:8400/api/meta", {
    headers: { "X-Req-Hdr": "from-request" },
  });
  idxResp = { ok: false, status: 401, headers: new Headers({ "WWW-Authenticate": 'Bearer realm="ghost-deck"' }) };
  await idxEnv.sandbox.window.fetch(reqObj);
  const reqCall = idxCalls[idxCalls.length - 1];
  assert.strictEqual(reqCall.init.credentials, "same-origin", "Same-origin Request object must default credentials to same-origin");
  assert.strictEqual(reqCall.init.headers["x-req-hdr"] || reqCall.init.headers["X-Req-Hdr"], "from-request", "Request object headers must be preserved");
  assert.strictEqual(reqCall.init.headers["Authorization"], "Bearer tok-123", "Same-origin Request object must receive bearer token");
  assert(idxEnv.elements["deckAuthOverlay"], "index.html: 401 with realm=\"ghost-deck\" on Request object must open overlay");

  // Cookie-only mode (no meta/query/sessionStorage token): credentials default to same-origin, no Authorization header,
  // and showDeckAuthPrompt verifies token with cache:'no-store' and credentials:'same-origin'.
  const cookieCalls = [];
  const cookieEnv = makeIndexEnv((input, init) => {
    cookieCalls.push({ input, init });
    if (input === "/api/version") {
      return Promise.resolve({ ok: true, status: 200, headers: new Headers() });
    }
    return Promise.resolve({ ok: false, status: 401, headers: new Headers({ "WWW-Authenticate": 'Bearer realm="ghost-deck"' }) });
  }, "");

  await cookieEnv.sandbox.window.fetch("/api/telemetry");
  assert.strictEqual(cookieCalls[0].init.credentials, "same-origin", "Cookie-only /api/telemetry fetch must send same-origin credentials");
  assert.strictEqual(cookieCalls[0].init.headers["Authorization"], undefined, "Cookie-only fetch must not inject Authorization header");
  assert(cookieEnv.elements["deckAuthOverlay"], "Cookie-only 401 with realm=\"ghost-deck\" must open overlay");

  cookieEnv.elements["deckAuthInput"].value = "verified-tok-456";
  cookieEnv.elements["deckAuthBtn"].onclick();
  await new Promise((r) => setImmediate(r));
  const verifyCall = cookieCalls.find((c) => c.input === "/api/version");
  assert(verifyCall, "showDeckAuthPrompt must verify token against /api/version");
  assert.strictEqual(verifyCall.init.method, "GET");
  assert.strictEqual(verifyCall.init.cache, "no-store", "showDeckAuthPrompt /api/version fetch must set cache:'no-store'");
  assert.strictEqual(verifyCall.init.credentials, "same-origin", "showDeckAuthPrompt /api/version fetch must set credentials:'same-origin'");
  assert.strictEqual(verifyCall.init.headers["Authorization"], "Bearer verified-tok-456");
  assert.strictEqual(cookieEnv.getReloads(), 1, "Valid token verification must reload");
  assert(cookieEnv.document.cookie.includes("deck_token=verified-tok-456"), "Valid token verification must set deck_token cookie");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
        proc = subprocess.run(
            [
                node,
                "-e",
                js_test,
                os.path.join(DECK_DIR, "map_es56.html"),
                os.path.join(DECK_DIR, "index.html"),
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, f"Node realm-gated auth test failed:\n{proc.stdout}\n{proc.stderr}")

    def test_ham_structured_error_reasons_on_502_and_503(self):
        # 1. Missing token -> 503 with reason=ha_token_missing and no path/token leak
        missing_path = os.path.join(self.tmpdir, "secret_dir", "no_token_here")
        deck_server.HA_TOKEN_FILE = missing_path
        status, _, body = self._request(self.deck_srv.server_port, "GET", "/ham/api/states?scope=map")
        self.assertEqual(status, 503)
        parsed = json.loads(body.decode("utf-8"))
        self.assertFalse(parsed["ok"])
        self.assertEqual(parsed["reason"], "ha_token_missing")
        self.assertNotIn(missing_path, body.decode("utf-8"))
        self.assertNotIn(self.marker_token, body.decode("utf-8"))

        # Restore token file
        deck_server.HA_TOKEN_FILE = self.token_file

        # 2. Upstream 502/503 -> preserves status and returns reason=ha_http_error
        for code in (502, 503):
            MockHAHandler.next_response = (code, {"Content-Type": "text/plain"}, b"raw upstream traceback SECRET")
            status, _, body = self._request(self.deck_srv.server_port, "GET", "/ham/api/states?scope=map")
            self.assertEqual(status, code)
            parsed = json.loads(body.decode("utf-8"))
            self.assertFalse(parsed["ok"])
            self.assertEqual(parsed["reason"], "ha_http_error")
            self.assertEqual(parsed["upstream_status"], code)
            self.assertNotIn("SECRET", body.decode("utf-8"))

        # 3. Upstream unreachable -> 502 with reason=ha_unreachable and no raw exception/token leak
        MockHAHandler.next_response = None
        closed_srv = ThreadingHTTPServer(("127.0.0.1", 0), MockHAHandler)
        dead_port = closed_srv.server_port
        closed_srv.server_close()
        deck_server.HA_URL = f"http://127.0.0.1:{dead_port}"
        status, _, body = self._request(self.deck_srv.server_port, "GET", "/ham/api/states?scope=map")
        self.assertEqual(status, 502)
        parsed = json.loads(body.decode("utf-8"))
        self.assertFalse(parsed["ok"])
        self.assertEqual(parsed["reason"], "ha_unreachable")
        self.assertNotIn("Traceback", body.decode("utf-8"))
        self.assertNotIn(self.marker_token, body.decode("utf-8"))

    def test_ham_health_authorization_and_reachability_contract(self):
        # 1. Unauthenticated remote client gets 401 with ghost-deck realm
        status, headers, body = self._request(
            self.remote_srv.server_port,
            "GET",
            "/ham/health",
            auth=False,
        )
        self.assertEqual(status, 401)
        hdr_lower = {k.lower(): v for k, v in headers.items()}
        self.assertEqual(hdr_lower.get("www-authenticate"), 'Bearer realm="ghost-deck"')
        self.assertNotIn(self.marker_token.encode("utf-8"), body)

        # 2. Remote client with DECK_KIOSK_TOKEN configured requires valid kiosk token (403 without)
        os.environ["DECK_KIOSK_TOKEN"] = "kiosk-health-secret"
        try:
            status, _, _ = self._request(self.remote_srv.server_port, "GET", "/ham/health")
            self.assertEqual(status, 403)
            status, _, _ = self._request(
                self.remote_srv.server_port,
                "GET",
                "/ham/health",
                headers={"X-Deck-Kiosk-Token": "wrong"},
            )
            self.assertEqual(status, 403)
            status, headers, body = self._request(
                self.remote_srv.server_port,
                "GET",
                "/ham/health",
                headers={"X-Deck-Kiosk-Token": "kiosk-health-secret"},
            )
            self.assertEqual(status, 200)
            parsed = json.loads(body.decode("utf-8"))
            self.assertTrue(parsed["ok"])
            self.assertTrue(parsed["reachable"])
            self.assertEqual(parsed["reason"], "ok")
            self.assertEqual(headers.get("Cache-Control"), "no-store")
        finally:
            os.environ.pop("DECK_KIOSK_TOKEN", None)

        # 3. POST /ham/health is rejected (403)
        status, _, _ = self._request(self.deck_srv.server_port, "POST", "/ham/health", body=b"{}")
        self.assertEqual(status, 403)

        # 4. Upstream 200 -> 200 ok, hits /api/ with server HA token
        MockHAHandler.recorded_requests.clear()
        status, headers, body = self._request(
            self.deck_srv.server_port,
            "GET",
            "/ham/health",
            headers={"Authorization": "Bearer SPOOFED"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        parsed = json.loads(body.decode("utf-8"))
        self.assertEqual(parsed["ok"], True)
        self.assertEqual(parsed["reachable"], True)
        self.assertEqual(parsed["reason"], "ok")
        self.assertEqual(len(MockHAHandler.recorded_requests), 1)
        self.assertEqual(MockHAHandler.recorded_requests[0]["path"], "/api/")
        self.assertEqual(MockHAHandler.recorded_requests[0]["authorization"], f"Bearer {self.marker_token}")

        # 5. Missing HA token -> 503 ha_token_missing
        deck_server.HA_TOKEN_FILE = os.path.join(self.tmpdir, "missing_health_token")
        status, _, body = self._request(self.deck_srv.server_port, "GET", "/ham/health")
        self.assertEqual(status, 503)
        parsed = json.loads(body.decode("utf-8"))
        self.assertEqual(parsed["ok"], False)
        self.assertEqual(parsed["reachable"], False)
        self.assertEqual(parsed["reason"], "ha_token_missing")
        deck_server.HA_TOKEN_FILE = self.token_file

        # 6. Upstream 401 -> 502 ha_auth_rejected without WWW-Authenticate
        MockHAHandler.next_response = (
            401,
            {"Content-Type": "application/json", "WWW-Authenticate": 'Bearer realm="home-assistant"'},
            b'{"message":"bad token"}',
        )
        status, headers, body = self._request(self.deck_srv.server_port, "GET", "/ham/health")
        self.assertEqual(status, 502)
        self.assertNotIn("www-authenticate", {k.lower() for k in headers})
        parsed = json.loads(body.decode("utf-8"))
        self.assertEqual(parsed["reachable"], False)
        self.assertEqual(parsed["reason"], "ha_auth_rejected")
        self.assertEqual(parsed["upstream_status"], 401)

        # 7. Upstream 500 -> 502 ha_http_error
        MockHAHandler.next_response = (500, {"Content-Type": "text/plain"}, b"boom")
        status, _, body = self._request(self.deck_srv.server_port, "GET", "/ham/health")
        self.assertEqual(status, 502)
        parsed = json.loads(body.decode("utf-8"))
        self.assertEqual(parsed["reachable"], False)
        self.assertEqual(parsed["reason"], "ha_http_error")
        self.assertEqual(parsed["upstream_status"], 500)

        # 8. Upstream unreachable -> 502 ha_unreachable
        MockHAHandler.next_response = None
        closed_srv = ThreadingHTTPServer(("127.0.0.1", 0), MockHAHandler)
        dead_port = closed_srv.server_port
        closed_srv.server_close()
        deck_server.HA_URL = f"http://127.0.0.1:{dead_port}"
        status, _, body = self._request(self.deck_srv.server_port, "GET", "/ham/health")
        self.assertEqual(status, 502)
        parsed = json.loads(body.decode("utf-8"))
        self.assertEqual(parsed["reachable"], False)
        self.assertEqual(parsed["reason"], "ha_unreachable")
        self.assertNotIn(self.marker_token, body.decode("utf-8"))


if __name__ == "__main__":
    unittest.main()
