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
        self.orig_map_core = deck_server.MAP_CORE
        self.orig_map_config_file = deck_server.MAP_CONFIG_FILE
        self.orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        self.orig_voice_url = os.environ.get("DECK_VOICE_URL")
        os.environ.pop("DECK_KIOSK_TOKEN", None)
        os.environ.pop("DECK_VOICE_URL", None)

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
        deck_server.MAP_CORE = self.orig_map_core
        deck_server.MAP_CONFIG_FILE = self.orig_map_config_file
        if self.orig_kiosk_token is None:
            os.environ.pop("DECK_KIOSK_TOKEN", None)
        else:
            os.environ["DECK_KIOSK_TOKEN"] = self.orig_kiosk_token
        if self.orig_voice_url is None:
            os.environ.pop("DECK_VOICE_URL", None)
        else:
            os.environ["DECK_VOICE_URL"] = self.orig_voice_url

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
            ("GET", "/api/map/config"),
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

    def test_missing_map_core_returns_500_without_fetching_upstream(self):
        deck_server.MAP_CORE = os.path.join(self.tmpdir, "does_not_exist_amap_es56.js")
        status, _, body = self._request(self.deck_srv.server_port, "GET", "/map/apartment-map.js")
        self.assertEqual(status, 500)
        self.assertIn(b"amap_es56.js missing", body)
        self.assertEqual(len(MockHAHandler.recorded_requests), 0)

    def test_map_config_endpoint_and_html_injection(self):
        deck_server.MAP_CONFIG_FILE = os.path.join(self.tmpdir, "nonexistent_map_config.json")
        status, headers, body = self._request(self.deck_srv.server_port, "GET", "/api/map/config")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        cfg = json.loads(body.decode("utf-8"))
        self.assertEqual(cfg["layout"]["rooms"], [])
        self.assertEqual(cfg["layout"]["lights"], [])
        self.assertEqual(cfg["knownLights"], {})
        self.assertEqual(cfg["voiceUrl"], "")
        self.assertNotIn("192.168.0.127", cfg["originPlaceholder"])

        custom_cfg_path = os.path.join(self.tmpdir, "map_config.json")
        custom_cfg = {
            "layout": {
                "meta": {"name": "Test</script>Apt", "grid": 25, "planRev": 1},
                "rooms": [{"id": "studio", "name": "Studio", "p": [[0, 0], [400, 0], [400, 300], [0, 300]]}],
                "lights": [{"e": "light.studio_1", "x": 200, "y": 150, "kind": "spot"}],
                "furn": [],
                "doors": [],
                "scenes": [],
            },
            "knownLights": {"light.studio_1": "Studio Lamp"},
            "voiceUrl": "http://127.0.0.1:8321",
        }
        with open(custom_cfg_path, "w", encoding="utf-8") as f:
            json.dump(custom_cfg, f)
        deck_server.MAP_CONFIG_FILE = custom_cfg_path

        status, _, body = self._request(self.deck_srv.server_port, "GET", "/api/map/config")
        self.assertEqual(status, 200)
        parsed = json.loads(body.decode("utf-8"))
        self.assertEqual(parsed["knownLights"]["light.studio_1"], "Studio Lamp")
        self.assertEqual(parsed["voiceUrl"], "http://127.0.0.1:8321")

        status, _, html_body = self._request(self.deck_srv.server_port, "GET", "/map/?kiosk=1")
        self.assertEqual(status, 200)
        text = html_body.decode("utf-8")
        self.assertIn('<script id="amap-config" type="application/json">', text)
        self.assertNotIn("Test</script>Apt", text)
        self.assertIn(r"Test<\/script>Apt", text)

    def test_rest_bridge_proxy_mode_clears_stale_token_and_omits_auth_header(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")

        js_test = r"""
import assert from "node:assert";
import { pathToFileURL } from "node:url";

const store = {
  amap_origin: "http://127.0.0.1:8400/ham",
  amap_token: "STALE_CACHED_SECRET_TOKEN",
};
globalThis.localStorage = {
  getItem: (k) => (Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null),
  setItem: (k, v) => { store[k] = String(v); },
  removeItem: (k) => { delete store[k]; },
};
globalThis.location = { origin: "http://127.0.0.1:8400", search: "?kiosk=1&token=QUERY_LEAK_TOKEN" };

const fetchCalls = [];
let autoAuthFetched = false;
globalThis.fetch = async (url, opts) => {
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
globalThis.WebSocket = class FakeWebSocket {
  constructor() { wsCreated = true; }
};
globalThis.setInterval = () => 1;
globalThis.clearInterval = () => {};
globalThis.setTimeout = () => 1;
globalThis.clearTimeout = () => {};

const { RestBridge } = await import(pathToFileURL(process.argv[1]).href);

const statesReceived = [];
const connStatuses = [];
const core = {
  setBridge: () => {},
  setConn: (s) => connStatuses.push(s),
  setStates: (m) => statesReceived.push(m),
  L: { rooms: [], lights: [] },
  defaultLayout: { meta: { planRev: 0 }, rooms: [], lights: [] },
  paint: () => {},
  toast: () => {},
};

const bridge = new RestBridge(core);
await new Promise((r) => setImmediate(r));

assert.strictEqual(localStorage.getItem("amap_token"), null, "Stale amap_token must be cleared");
assert.strictEqual(bridge.token, null, "Proxy mode must not hold a bearer token");
assert.strictEqual(autoAuthFetched, false, "Proxy mode must not call autoAuth()");
assert.strictEqual(wsCreated, false, "Proxy mode must not open unauthenticated WebSocket");
assert.strictEqual(fetchCalls.length, 1, "Should fetch /api/states once");
assert.strictEqual(fetchCalls[0].url, "http://127.0.0.1:8400/ham/api/states");
assert.strictEqual(fetchCalls[0].opts.headers.Authorization, undefined, "Must not send Authorization header to proxy");
assert.strictEqual(statesReceived.length, 1, "States should be populated from proxy");
assert.ok(connStatuses.includes("live"), "Connection status should reach live");

bridge.applySettings({ token: "SHOULD_NOT_BE_STORED", origin: "http://127.0.0.1:8400/ham", bmode: "instant" });
assert.strictEqual(localStorage.getItem("amap_token"), null, "applySettings in proxy mode must not persist amap_token");
assert.strictEqual(bridge.token, null, "applySettings in proxy mode must keep token null");
"""
        rest_bridge_src = os.path.join(REPO_ROOT, "src", "amap", "rest-bridge.js")
        proc = subprocess.run(
            [node, "--input-type=module", "-e", js_test, rest_bridge_src],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, f"Node RestBridge module test failed:\n{proc.stdout}\n{proc.stderr}")

    def test_built_bundle_proxy_isolation_and_config(self):
        bundle_path = os.path.join(DECK_DIR, "amap_es56.js")
        with open(bundle_path, "r", encoding="utf-8") as f:
            bundle_src = f.read()

        for forbidden in (
            "HassBridge",
            "ApartmentMapCard",
            "apartment-map-card",
            "192.168.0.127",
            "172.20.10.5",
            "light.living_room_lr1",
            "20261112",
        ):
            self.assertNotIn(forbidden, bundle_src, f"Forbidden string {forbidden!r} found in deck/amap_es56.js")

        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")

        js_test = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const bundleCode = fs.readFileSync(process.argv[1], "utf8");

function makeClassList(initial) {
  const set = new Set((initial || "").split(/\s+/).filter(Boolean));
  return {
    add: (...cs) => cs.forEach((c) => set.add(c)),
    remove: (...cs) => cs.forEach((c) => set.delete(c)),
    toggle: (c, force) => {
      if (force === undefined) {
        if (set.has(c)) { set.delete(c); return false; }
        set.add(c); return true;
      }
      if (force) set.add(c); else set.delete(c);
      return !!force;
    },
    contains: (c) => set.has(c),
  };
}

function makeEl(tag, id, cls) {
  const children = [];
  const attrs = {};
  const el = {
    tagName: String(tag || "DIV").toUpperCase(),
    id: id || "",
    className: cls || "",
    classList: makeClassList(cls),
    style: {},
    dataset: {},
    childNodes: children,
    textContent: "",
    _innerHTML: "",
    isConnected: true,
    set innerHTML(v) { this._innerHTML = String(v); },
    get innerHTML() { return this._innerHTML; },
    get lastChild() { return children[children.length - 1] || null; },
    appendChild(c) { children.push(c); return c; },
    removeChild(c) {
      const i = children.indexOf(c);
      if (i >= 0) children.splice(i, 1);
      return c;
    },
    setAttribute(k, v) { attrs[k] = String(v); if (k === "id") this.id = String(v); },
    getAttribute(k) { return attrs[k] || null; },
    addEventListener() {},
    removeEventListener() {},
    contains() { return false; },
    click() {},
    showModal() {},
    close() {},
    querySelectorAll() { return []; },
    querySelector(sel) {
      if (bySel[sel]) return bySel[sel];
      const n = makeEl("div", sel.startsWith("#") ? sel.slice(1) : "");
      bySel[sel] = n;
      return n;
    },
  };
  return el;
}

const bySel = {};
const hermesBtn = makeEl("button", "bHermes", "hermes hide");
bySel["#bHermes"] = hermesBtn;
const host = makeEl("div", "amap-root");

const store = {
  amap_origin: "http://127.0.0.1:8400/ham",
  amap_token: "STALE_BUNDLE_TOKEN",
};
const localStorage = {
  getItem: (k) => (Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null),
  setItem: (k, v) => { store[k] = String(v); },
  removeItem: (k) => { delete store[k]; },
};

const fetchCalls = [];
const fetch = async (url, opts) => {
  fetchCalls.push({ url, opts });
  return {
    ok: true,
    status: 200,
    json: async () => [{ entity_id: "light.demo_1", state: "on", attributes: { friendly_name: "Demo 1", brightness: 128 } }],
  };
};

let wsCreated = false;
class FakeWebSocket {
  constructor() { wsCreated = true; }
}

const intervalCalls = [];
const win = {
  __AMAP_CONFIG__: {
    layout: {
      meta: { name: "Demo Apt", grid: 25, planRev: 1 },
      rooms: [{ id: "demo", name: "Demo", p: [[0, 0], [400, 0], [400, 400], [0, 400]] }],
      lights: [{ e: "light.demo_1", x: 200, y: 200, kind: "spot" }],
      furn: [],
      doors: [],
      scenes: [],
    },
    knownLights: { "light.demo_1": "Demo 1" },
    voiceUrl: "",
  },
  CSS: { escape: (s) => String(s) },
};

const document = {
  getElementById: (id) => (id === "amap-root" ? host : null),
  createElement: (t) => makeEl(t),
  createElementNS: (_ns, t) => makeEl(t),
  addEventListener: () => {},
  removeEventListener: () => {},
  activeElement: { tagName: "BODY" },
};

const sandbox = {
  window: win,
  document,
  localStorage,
  location: { origin: "http://127.0.0.1:8400", search: "?kiosk=1" },
  URLSearchParams,
  fetch,
  WebSocket: FakeWebSocket,
  setInterval: (fn, ms) => { intervalCalls.push(ms); return intervalCalls.length; },
  clearInterval: () => {},
  setTimeout: () => 1,
  clearTimeout: () => {},
};
sandbox.globalThis = sandbox;

vm.runInNewContext(bundleCode, sandbox);

setImmediate(() => {
  assert.ok(win.amap && win.amap.core && win.amap.bridge, "window.amap must be initialized");
  assert.ok(win.amapIntent, "window.amapIntent must be exposed");
  for (const fn of ["rooms", "lights", "toggle", "set", "off", "room", "scene", "allOff"]) {
    assert.strictEqual(typeof win.amapIntent[fn], "function", "amapIntent." + fn + " must be a function");
  }
  assert.strictEqual(localStorage.getItem("amap_token"), null, "Built bundle must strip stale amap_token");
  assert.strictEqual(win.amap.bridge.token, null, "Built bundle bridge must hold null token in proxy mode");
  assert.strictEqual(wsCreated, false, "Built bundle must not open WebSocket in proxy mode");
  assert.strictEqual(fetchCalls.length, 1, "Built bundle must only fetch /api/states");
  assert.strictEqual(fetchCalls[0].url, "http://127.0.0.1:8400/ham/api/states");
  assert.strictEqual(fetchCalls[0].opts.headers.Authorization, undefined, "Built bundle must omit Authorization header");
  assert.ok(!intervalCalls.includes(1500), "Hermes voice polling must be disabled when voiceUrl is unconfigured");
  assert.ok(hermesBtn.classList.contains("hide"), "Hermes button must stay hidden when voiceUrl is unconfigured");
  assert.strictEqual(win.amapIntent.rooms().length, 1, "Runtime config rooms must be loaded");
  assert.strictEqual(win.amapIntent.lights()[0].e, "light.demo_1", "Runtime config lights must be loaded");
});
"""
        proc = subprocess.run(
            [node, "-e", js_test, bundle_path],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, f"Built bundle test failed:\n{proc.stdout}\n{proc.stderr}")

    def test_amap_bundle_is_fresh(self):
        local_esbuild = os.path.join(REPO_ROOT, "node_modules", ".bin", "esbuild")
        esbuild_bin = local_esbuild if os.path.isfile(local_esbuild) else shutil.which("esbuild")
        if not esbuild_bin:
            self.skipTest("esbuild not available")

        entry = os.path.join(REPO_ROOT, "src", "amap", "index.js")
        proc = subprocess.run(
            [esbuild_bin, entry, "--bundle", "--minify", "--target=chrome56", "--format=iife"],
            capture_output=True,
            cwd=REPO_ROOT,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, f"esbuild failed:\n{proc.stderr.decode('utf-8', 'replace')}")

        with open(os.path.join(DECK_DIR, "amap_es56.js"), "rb") as f:
            committed = f.read()
        self.assertEqual(
            proc.stdout,
            committed,
            "deck/amap_es56.js is stale relative to src/amap/; run `npm run build:amap`",
        )


if __name__ == "__main__":
    unittest.main()
