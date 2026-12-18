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

    def test_remote_authenticated_session_succeeds_on_map_and_read_only_ham(self):
        # Authenticated via deck_token cookie (standard remote browser session)
        cookie_hdr = {"Cookie": f"deck_token={self.deck_token}"}

        status, headers, body = self._request(
            self.remote_srv.server_port,
            "GET",
            "/map",
            headers=cookie_hdr,
            auth=False,
        )
        self.assertEqual(status, 302)
        self.assertEqual(headers.get("Location"), "/map/?kiosk=1")
        self.assertNotIn(self.marker_token, headers.get("Location", ""))

        status, headers, body = self._request(
            self.remote_srv.server_port,
            "GET",
            "/map/",
            headers=cookie_hdr,
            auth=False,
        )
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers.get("Content-Type", ""))
        self.assertIn(f'<meta name="deck-token" content="{self.deck_token}">'.encode("utf-8"), body)
        self.assertNotIn(self.marker_token.encode("utf-8"), body)

        status, headers, body = self._request(
            self.remote_srv.server_port,
            "GET",
            "/map/apartment-map.js",
            headers=cookie_hdr,
            auth=False,
        )
        self.assertEqual(status, 200)
        self.assertIn("javascript", headers.get("Content-Type", ""))
        self.assertGreater(len(body), 100)

        status, _, body = self._request(
            self.remote_srv.server_port,
            "GET",
            "/ham/api/states",
            headers=cookie_hdr,
            auth=False,
        )
        self.assertEqual(status, 200)
        parsed = json.loads(body.decode("utf-8"))
        self.assertEqual(parsed[0]["entity_id"], "light.living_room")
        self.assertEqual(len(MockHAHandler.recorded_requests), 1)
        self.assertEqual(
            MockHAHandler.recorded_requests[0]["authorization"],
            f"Bearer {self.marker_token}",
        )

    def test_unauthenticated_remote_client_fails_closed_on_map_and_ham(self):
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
                auth=False,
            )
            self.assertEqual(status, 401, f"Expected 401 for unauthenticated remote {method} {path}, got {status}")
            self.assertNotIn("Location", headers)
            self.assertNotIn(self.marker_token.encode("utf-8"), body)
            self.assertNotIn(self.deck_token.encode("utf-8"), body)
        self.assertEqual(len(MockHAHandler.recorded_requests), 0)

    def test_unauthenticated_remote_html_map_renders_auth_shell(self):
        for path in ("/map", "/map/", "/map/?kiosk=1"):
            status, headers, body = self._request(
                self.remote_srv.server_port,
                "GET",
                path,
                headers={"Accept": "text/html,application/xhtml+xml", "X-Forwarded-For": "127.0.0.1"},
                auth=False,
            )
            self.assertEqual(status, 401, f"Expected 401 HTML auth shell for remote {path}, got {status}")
            self.assertIn("text/html", headers.get("Content-Type", ""))
            self.assertIn(b"GHOST DECK // MAP AUTH REQUIRED", body)
            self.assertIn(b'id="mapAuthForm"', body)
            self.assertNotIn(self.deck_token.encode("utf-8"), body)
            self.assertNotIn(self.marker_token.encode("utf-8"), body)
            self.assertNotIn(b"apartment-map.js", body)

        # Even with Accept: text/html, /map/apartment-map.js and /ham/* must fail closed with JSON 401
        for path in ("/map/apartment-map.js", "/ham/api/states"):
            status, headers, body = self._request(
                self.remote_srv.server_port,
                "GET",
                path,
                headers={"Accept": "text/html"},
                auth=False,
            )
            self.assertEqual(status, 401)
            self.assertIn("application/json", headers.get("Content-Type", ""))
            self.assertEqual(json.loads(body.decode("utf-8")), {"ok": False, "err": "unauthorized"})
        self.assertEqual(len(MockHAHandler.recorded_requests), 0)

    def test_loopback_kiosk_html_bypass_on_map_routes(self):
        status, headers, _ = self._request(
            self.deck_srv.server_port,
            "GET",
            "/map",
            headers={"Accept": "text/html,application/xhtml+xml"},
            auth=False,
        )
        self.assertEqual(status, 302)
        self.assertEqual(headers.get("Location"), "/map/?kiosk=1")
        self.assertIn(f"deck_token={self.deck_token}", headers.get("Set-Cookie", ""))

        status, headers, body = self._request(
            self.deck_srv.server_port,
            "GET",
            "/map/?kiosk=1",
            headers={"Accept": "text/html,application/xhtml+xml"},
            auth=False,
        )
        self.assertEqual(status, 200)
        self.assertIn(f'<meta name="deck-token" content="{self.deck_token}">'.encode("utf-8"), body)
        self.assertIn(f"deck_token={self.deck_token}", headers.get("Set-Cookie", ""))

    def test_remote_mutating_ham_post_still_requires_kiosk_authorization(self):
        os.environ["DECK_KIOSK_TOKEN"] = "kiosk-secret-xyz"
        payload = json.dumps({"entity_id": "light.living_room"}).encode("utf-8")

        # Authenticated remote client without X-Deck-Kiosk-Token is rejected on mutating POST /ham/*
        status, _, _ = self._request(
            self.remote_srv.server_port,
            "POST",
            "/ham/api/services/light/turn_on",
            body=payload,
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 403)

        # Wrong kiosk token still rejected on mutating POST /ham/*
        status, _, _ = self._request(
            self.remote_srv.server_port,
            "POST",
            "/ham/api/services/light/turn_on",
            body=payload,
            headers={"Content-Type": "application/json", "X-Deck-Kiosk-Token": "wrong-token"},
        )
        self.assertEqual(status, 403)
        self.assertEqual(len(MockHAHandler.recorded_requests), 0)

        # Valid deck token + valid kiosk token succeeds on POST /ham/* and injects HA token server-side
        status, _, _ = self._request(
            self.remote_srv.server_port,
            "POST",
            "/ham/api/services/light/turn_on",
            body=payload,
            headers={"Content-Type": "application/json", "X-Deck-Kiosk-Token": "kiosk-secret-xyz"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(MockHAHandler.recorded_requests), 1)
        self.assertEqual(
            MockHAHandler.recorded_requests[0]["authorization"],
            f"Bearer {self.marker_token}",
        )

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

    def test_map_es56_displays_reauth_banner_on_ham_401_and_403(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")

        js_test = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const html = fs.readFileSync(process.argv[1], "utf8");
const m = html.match(/<script>([\s\S]*?)<\/script>/);
assert(m, "Could not locate script block in map_es56.html");
const scriptCode = m[1];

const nodes = {};
const bodyChildren = [];
function makeEl(tag) {
  const el = {
    tagName: tag.toUpperCase(),
    id: "",
    innerHTML: "",
    textContent: "",
    style: {},
    attrs: {},
    parentNode: null,
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return this.attrs[k] || null; },
    querySelector(sel) {
      if (sel === ".dma-detail") {
        if (!this._detail) this._detail = makeEl("span");
        return this._detail;
      }
      return null;
    },
    removeChild(child) {
      const i = bodyChildren.indexOf(child);
      if (i >= 0) bodyChildren.splice(i, 1);
      if (child.id) delete nodes[child.id];
      child.parentNode = null;
    },
  };
  return el;
}

const document = {
  body: {
    appendChild(el) {
      el.parentNode = document.body;
      bodyChildren.push(el);
      if (el.id) nodes[el.id] = el;
      if (el.id === "deckMapAuthBanner") {
        nodes.deckMapAuthInput = makeEl("input");
        nodes.deckMapAuthSubmit = makeEl("button");
        nodes.deckMapAuthDismiss = makeEl("button");
      }
      return el;
    },
    removeChild(el) {
      const i = bodyChildren.indexOf(el);
      if (i >= 0) bodyChildren.splice(i, 1);
      if (el.id) delete nodes[el.id];
      el.parentNode = null;
    },
  },
  cookie: "",
  createElement(tag) { return makeEl(tag); },
  getElementById(id) { return nodes[id] || null; },
  querySelector(sel) {
    if (sel === 'meta[name="deck-token"]') {
      return { getAttribute: () => "tok-live-123" };
    }
    return null;
  },
};

let nextStatus = 200;
const fetchCalls = [];
const baseFetch = (input, init) => {
  const url = typeof input === "string" ? input : input.url;
  fetchCalls.push({ url, init });
  if (url === "apartment-map.js") {
    return Promise.resolve({ ok: true, status: 200, text: () => Promise.resolve("/* stub */") });
  }
  return Promise.resolve({
    ok: nextStatus >= 200 && nextStatus < 300,
    status: nextStatus,
    json: () => Promise.resolve({}),
  });
};

const sessionStore = {};
const localStore = {};
const sandbox = {
  document,
  location: { origin: "http://192.168.0.111:8400", search: "?kiosk=1", reload: () => {} },
  sessionStorage: {
    getItem: (k) => sessionStore[k] || null,
    setItem: (k, v) => { sessionStore[k] = String(v); },
  },
  localStorage: {
    getItem: (k) => localStore[k] || null,
    setItem: (k, v) => { localStore[k] = String(v); },
    removeItem: (k) => { delete localStore[k]; },
  },
  URL: { createObjectURL: () => "blob:stub" },
  Blob: function () {},
  fetch: baseFetch,
};
sandbox.window = sandbox;

vm.runInNewContext(scriptCode, sandbox);

(async () => {
  nextStatus = 401;
  await sandbox.window.fetch("http://192.168.0.111:8400/ham/api/states", {});
  let banner = document.getElementById("deckMapAuthBanner");
  assert(banner, "Banner must appear on /ham/* HTTP 401");
  assert.strictEqual(banner.getAttribute("role"), "alert");
  assert(banner.querySelector(".dma-detail").textContent.includes("401"));

  nextStatus = 403;
  await sandbox.window.fetch("/ham/api/services/light/turn_on", { method: "POST" });
  banner = document.getElementById("deckMapAuthBanner");
  assert(banner, "Banner must appear on /ham/* HTTP 403");
  assert(banner.querySelector(".dma-detail").textContent.includes("403"));

  nextStatus = 200;
  await sandbox.window.fetch("/ham/api/states", {});
  assert.strictEqual(document.getElementById("deckMapAuthBanner"), null, "Banner should clear on HTTP 200 recovery");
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
        self.assertEqual(proc.returncode, 0, f"Node map_es56.html test failed:\n{proc.stdout}\n{proc.stderr}")


if __name__ == "__main__":
    unittest.main()
