import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server


class RecordingHAHandler(BaseHTTPRequestHandler):
    recorded_requests = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        RecordingHAHandler.recorded_requests.append(self.path)
        body = b"// remote map bundle should never be fetched\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/javascript")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class TestLocalOnlyMapBundle(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_map_test_")
        self.orig_map_core = deck_server.MAP_CORE
        self.orig_ha_url = deck_server.HA_URL
        self.orig_auth_token = deck_server.AUTH_TOKEN
        self.orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        os.environ.pop("DECK_KIOSK_TOKEN", None)

        self.deck_token = "test-deck-token-local-map-001"
        deck_server.AUTH_TOKEN = self.deck_token

        RecordingHAHandler.recorded_requests.clear()
        self.mock_ha = ThreadingHTTPServer(("127.0.0.1", 0), RecordingHAHandler)
        self.mock_ha_thread = threading.Thread(target=self.mock_ha.serve_forever, daemon=True)
        self.mock_ha_thread.start()

        deck_server.HA_URL = f"http://127.0.0.1:{self.mock_ha.server_port}"

        self.deck_srv = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.deck_thread = threading.Thread(target=self.deck_srv.serve_forever, daemon=True)
        self.deck_thread.start()

    def tearDown(self):
        self.deck_srv.shutdown()
        self.deck_srv.server_close()
        self.mock_ha.shutdown()
        self.mock_ha.server_close()

        deck_server.MAP_CORE = self.orig_map_core
        deck_server.HA_URL = self.orig_ha_url
        deck_server.AUTH_TOKEN = self.orig_auth_token
        if self.orig_kiosk_token is None:
            os.environ.pop("DECK_KIOSK_TOKEN", None)
        else:
            os.environ["DECK_KIOSK_TOKEN"] = self.orig_kiosk_token
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get_map_js(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.deck_srv.server_port, timeout=5)
        try:
            conn.request("GET", "/map/apartment-map.js", headers={"X-Deck-Token": self.deck_token})
            resp = conn.getresponse()
            return resp.status, dict(resp.getheaders()), resp.read()
        finally:
            conn.close()

    def test_serves_verified_local_map_core(self):
        local_bundle = os.path.join(self.tmpdir, "amap_es56.js")
        expected = b"/* local verified map bundle */\nconsole.log('ok');\n"
        with open(local_bundle, "wb") as f:
            f.write(expected)
        deck_server.MAP_CORE = local_bundle

        status, headers, body = self._get_map_js()
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "text/javascript")
        self.assertEqual(body, expected)
        self.assertEqual(len(RecordingHAHandler.recorded_requests), 0)

    def test_missing_map_core_returns_503_immediately_without_ha_fetch(self):
        missing_path = os.path.join(self.tmpdir, "secret_dir", "missing_amap.js")
        deck_server.MAP_CORE = missing_path

        t0 = time.monotonic()
        status, headers, body = self._get_map_js()
        elapsed = time.monotonic() - t0

        self.assertEqual(status, 503)
        self.assertLess(elapsed, 2.0, "Missing MAP_CORE should fail fast without network waits")
        self.assertEqual(headers.get("Content-Type"), "application/json")
        payload = json.loads(body.decode("utf-8"))
        self.assertFalse(payload["ok"])
        self.assertIn("unavailable", payload["err"].lower())
        self.assertNotIn(missing_path, body.decode("utf-8"))
        self.assertNotIn("secret_dir", body.decode("utf-8"))
        self.assertEqual(
            len(RecordingHAHandler.recorded_requests),
            0,
            "Must never attempt outbound HTTP fetch to HA_URL when MAP_CORE is missing",
        )

    def test_empty_map_core_returns_503_without_ha_fetch(self):
        empty_bundle = os.path.join(self.tmpdir, "empty.js")
        with open(empty_bundle, "wb") as f:
            f.write(b"")
        deck_server.MAP_CORE = empty_bundle

        status, _, body = self._get_map_js()
        self.assertEqual(status, 503)
        payload = json.loads(body.decode("utf-8"))
        self.assertFalse(payload["ok"])
        self.assertEqual(len(RecordingHAHandler.recorded_requests), 0)


class TestRestBridgeRetryAndStatus(unittest.TestCase):
    def _run_node(self, script):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        proc = subprocess.run(
            [node, "-e", script, os.path.join(DECK_DIR, "amap_es56.js")],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Node test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )

    def test_cold_start_502_backoff_and_auto_recovery(self):
        js = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[1], "utf8");
const start = src.indexOf("class RestBridge {");
const end = src.indexOf("class HassBridge {");
assert(start > 0 && end > start);
const code = src.slice(start, end) + "\nmodule.exports = RestBridge;";

const store = { amap_origin: "http://127.0.0.1:8400/ham" };
const localStorage = {
  getItem: (k) => (Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null),
  setItem: (k, v) => { store[k] = String(v); },
  removeItem: (k) => { delete store[k]; },
};

let timers = [];
let nextId = 1;
const setTimeoutMock = (fn, ms) => {
  const id = nextId++;
  timers.push({ id, fn, ms, cleared: false });
  return id;
};
const clearTimeoutMock = (id) => {
  const t = timers.find((x) => x.id === id);
  if (t) t.cleared = true;
};

let attempt = 0;
const responses = [
  { ok: false, status: 502 },
  { ok: false, status: 502 },
  { ok: false, status: 503 },
  { ok: false, status: 502 },
  { ok: false, status: 502 },
  { ok: false, status: 502 },
  { ok: true, status: 200, json: async () => [{ entity_id: "light.kitchen", state: "on", attributes: {} }] },
];
const fetchMock = async () => responses[Math.min(attempt++, responses.length - 1)];

const connEvents = [];
const authPrompts = [];
const statesEvents = [];
const core = {
  setBridge: () => {},
  setConn: (label, warn, meta) => connEvents.push({ label, warn: !!warn, meta: meta || {} }),
  promptAuth: (msg) => authPrompts.push(msg),
  setStates: (m) => statesEvents.push(m),
  L: { rooms: [], lights: [] },
  paint: () => {},
  toast: () => {},
};

const sandbox = {
  localStorage,
  location: { origin: "http://127.0.0.1:8400", search: "?kiosk=1" },
  URLSearchParams,
  fetch: fetchMock,
  WebSocket: class {},
  setInterval: () => 99,
  clearInterval: () => {},
  setTimeout: setTimeoutMock,
  clearTimeout: clearTimeoutMock,
  module: { exports: null },
};

vm.runInNewContext(code, sandbox);
const RestBridge = sandbox.module.exports;

async function flush() {
  for (let i = 0; i < 6; i++) await Promise.resolve();
}

(async () => {
  const bridge = new RestBridge(core);
  await flush();

  // First 6 attempts fail with 5xx -> verify bounded exponential backoff: 3s, 6s, 12s, 24s, 30s, 30s
  const expectedDelays = [3000, 6000, 12000, 24000, 30000, 30000];
  for (let i = 0; i < expectedDelays.length; i++) {
    assert.strictEqual(bridge.sim, true, `Attempt ${i}: sim should be true while backend unavailable`);
    const last = connEvents[connEvents.length - 1];
    assert.strictEqual(last.warn, true);
    assert.ok(last.label.includes("backend unavailable"), `Expected 'backend unavailable', got: ${last.label}`);
    assert.ok(!last.label.includes("auth failed"), `Must not mislabel 5xx as auth failed: ${last.label}`);
    assert.strictEqual(authPrompts.length, 0, "Must not prompt auth on 5xx");
    const active = timers.filter((t) => !t.cleared);
    assert.strictEqual(active.length, 1, "Expected 1 active retry timer");
    assert.strictEqual(active[0].ms, expectedDelays[i], `Expected backoff ${expectedDelays[i]}ms, got ${active[0].ms}ms`);
    const fn = active[0].fn;
    active[0].cleared = true;
    fn();
    await flush();
  }

  // 7th attempt succeeds (HTTP 200) -> recovers to live and clears sim
  assert.strictEqual(bridge.sim, false, "sim must be cleared upon live fetch");
  assert.strictEqual(bridge.connState, "live");
  assert.strictEqual(bridge.retryAttempt, 0, "retryAttempt must reset after recovery");
  assert.strictEqual(statesEvents.length, 1);
  assert.ok(statesEvents[0]["light.kitchen"], "Live states must be applied");
  const last = connEvents[connEvents.length - 1];
  assert.strictEqual(last.label, "live");
  assert.strictEqual(last.warn, false);
  assert.strictEqual(last.meta.sim, false);
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
        self._run_node(js)

    def test_cold_start_network_error_labels_offline_and_retries(self):
        js = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[1], "utf8");
const code = src.slice(src.indexOf("class RestBridge {"), src.indexOf("class HassBridge {")) + "\nmodule.exports = RestBridge;";

const store = { amap_origin: "http://127.0.0.1:8400/ham" };
const localStorage = {
  getItem: (k) => (Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null),
  setItem: (k, v) => { store[k] = String(v); },
  removeItem: (k) => { delete store[k]; },
};

let timers = [];
let nextId = 1;
let failFirst = true;
const fetchMock = async () => {
  if (failFirst) {
    failFirst = false;
    throw new TypeError("Failed to fetch");
  }
  return { ok: true, status: 200, json: async () => [{ entity_id: "light.hall", state: "off", attributes: {} }] };
};

const connEvents = [];
const core = {
  setBridge: () => {},
  setConn: (label, warn, meta) => connEvents.push({ label, warn: !!warn, meta: meta || {} }),
  setStates: () => {},
  L: { rooms: [], lights: [] },
  paint: () => {},
  toast: () => {},
};

const sandbox = {
  localStorage,
  location: { origin: "http://127.0.0.1:8400", search: "?kiosk=1" },
  URLSearchParams,
  fetch: fetchMock,
  WebSocket: class {},
  setInterval: () => 1,
  clearInterval: () => {},
  setTimeout: (fn, ms) => { const id = nextId++; timers.push({ id, fn, ms, cleared: false }); return id; },
  clearTimeout: (id) => { const t = timers.find((x) => x.id === id); if (t) t.cleared = true; },
  module: { exports: null },
};

vm.runInNewContext(code, sandbox);
const RestBridge = sandbox.module.exports;

async function flush() {
  for (let i = 0; i < 6; i++) await Promise.resolve();
}

(async () => {
  const bridge = new RestBridge(core);
  await flush();

  const last = connEvents[connEvents.length - 1];
  assert.strictEqual(bridge.sim, true);
  assert.ok(last.label.includes("offline"), `Expected 'offline' label, got: ${last.label}`);
  assert.ok(!last.label.includes("auth failed"), `Must not label network failure as auth failed: ${last.label}`);
  assert.strictEqual(last.meta.kind, "offline");
  assert.strictEqual(timers.filter((t) => !t.cleared).length, 1);

  const backoffTimer = timers[0];
  // Manual retryNow cancels timer and recovers immediately
  bridge.retryNow();
  await flush();
  assert.strictEqual(backoffTimer.cleared, true, "retryNow must clear pending backoff timer");
  assert.strictEqual(bridge._retryTimer, null, "bridge._retryTimer must be null after recovery");
  assert.strictEqual(bridge.sim, false);
  assert.strictEqual(bridge.connState, "live");
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
        self._run_node(js)

    def test_http_401_and_403_stop_retrying_and_prompt_auth(self):
        js = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[1], "utf8");
const code = src.slice(src.indexOf("class RestBridge {"), src.indexOf("class HassBridge {")) + "\nmodule.exports = RestBridge;";

async function flush() {
  for (let i = 0; i < 6; i++) await Promise.resolve();
}

(async () => {
  for (const statusCode of [401, 403]) {
    const store = { amap_origin: "http://127.0.0.1:8400/ham" };
    const localStorage = {
      getItem: (k) => (Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null),
      setItem: (k, v) => { store[k] = String(v); },
      removeItem: (k) => { delete store[k]; },
    };
    const timers = [];
    const connEvents = [];
    const authPrompts = [];
    const core = {
      setBridge: () => {},
      setConn: (label, warn, meta) => connEvents.push({ label, warn: !!warn, meta: meta || {} }),
      promptAuth: (msg) => authPrompts.push(msg),
      setStates: () => {},
      L: { rooms: [], lights: [] },
      paint: () => {},
      toast: () => {},
    };
    const sandbox = {
      localStorage,
      location: { origin: "http://127.0.0.1:8400", search: "?kiosk=1" },
      URLSearchParams,
      fetch: async () => ({ ok: false, status: statusCode }),
      WebSocket: class {},
      setInterval: () => 1,
      clearInterval: () => {},
      setTimeout: (fn, ms) => { timers.push({ fn, ms }); return timers.length; },
      clearTimeout: () => {},
      module: { exports: null },
    };
    vm.runInNewContext(code, sandbox);
    const RestBridge = sandbox.module.exports;
    const bridge = new RestBridge(core);
    await flush();

    assert.strictEqual(timers.length, 0, `HTTP ${statusCode} must NOT schedule retry timers`);
    assert.strictEqual(bridge.connState, "auth_failed");
    const last = connEvents[connEvents.length - 1];
    assert.ok(last.label.includes("auth failed"), `Expected 'auth failed' for HTTP ${statusCode}, got: ${last.label}`);
    assert.strictEqual(authPrompts.length, 1, `HTTP ${statusCode} must invoke promptAuth`);
  }
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
        self._run_node(js)

    def test_mid_session_poll_failure_transitions_away_from_live_and_recovers(self):
        js = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[1], "utf8");
const code = src.slice(src.indexOf("class RestBridge {"), src.indexOf("class HassBridge {")) + "\nmodule.exports = RestBridge;";

const store = { amap_origin: "http://127.0.0.1:8400/ham" };
const localStorage = {
  getItem: (k) => (Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null),
  setItem: (k, v) => { store[k] = String(v); },
  removeItem: (k) => { delete store[k]; },
};

let mode = "ok";
const fetchMock = async () => {
  if (mode === "ok") {
    return { ok: true, status: 200, json: async () => [{ entity_id: "light.living", state: "on", attributes: {} }] };
  }
  if (mode === "502") {
    return { ok: false, status: 502 };
  }
  if (mode === "401") {
    return { ok: false, status: 401 };
  }
  throw new TypeError("network down");
};

const connEvents = [];
const authPrompts = [];
let intervalCleared = false;
const core = {
  setBridge: () => {},
  setConn: (label, warn, meta) => connEvents.push({ label, warn: !!warn, meta: meta || {} }),
  promptAuth: (msg) => authPrompts.push(msg),
  setStates: () => {},
  L: { rooms: [], lights: [] },
  paint: () => {},
  toast: () => {},
};

const sandbox = {
  localStorage,
  location: { origin: "http://127.0.0.1:8400", search: "?kiosk=1" },
  URLSearchParams,
  fetch: fetchMock,
  WebSocket: class {},
  setInterval: () => 42,
  clearInterval: (id) => { if (id === 42) intervalCleared = true; },
  setTimeout: () => 1,
  clearTimeout: () => {},
  module: { exports: null },
};

vm.runInNewContext(code, sandbox);
const RestBridge = sandbox.module.exports;

async function flush() {
  for (let i = 0; i < 6; i++) await Promise.resolve();
}

(async () => {
  const bridge = new RestBridge(core);
  await flush();
  assert.strictEqual(bridge.connState, "live");
  assert.strictEqual(bridge.sim, false);

  // Simulate 1st mid-session poll failure (502)
  mode = "502";
  await bridge.poll();
  assert.strictEqual(bridge.pollFailures, 1);
  assert.strictEqual(bridge.connState, "stale");
  assert.strictEqual(bridge.sim, false, "Mid-session outage must keep real stale states, not sim");
  let last = connEvents[connEvents.length - 1];
  assert.strictEqual(last.warn, true);
  assert.ok(last.label.includes("stale"), `Expected stale label, got: ${last.label}`);
  assert.ok(last.label.includes("backend unavailable"), `Expected backend unavailable, got: ${last.label}`);
  assert.ok(last.label.includes("ago"), `Expected age in label, got: ${last.label}`);

  // Simulate 2nd consecutive poll failure (network offline)
  mode = "offline";
  await bridge.poll();
  assert.strictEqual(bridge.pollFailures, 2);
  assert.strictEqual(bridge.connState, "reconnecting");
  last = connEvents[connEvents.length - 1];
  assert.strictEqual(last.warn, true);
  assert.ok(last.label.includes("reconnecting"), `Expected reconnecting label, got: ${last.label}`);
  assert.ok(last.label.includes("offline"), `Expected offline label, got: ${last.label}`);

  // Manual retryNow recovers immediately when backend returns 200
  mode = "ok";
  await bridge.retryNow();
  assert.strictEqual(bridge.pollFailures, 0);
  assert.strictEqual(bridge.connState, "live");
  last = connEvents[connEvents.length - 1];
  assert.strictEqual(last.label, "live");
  assert.strictEqual(last.warn, false);

  // Mid-session 401 stops polling and surfaces auth prompt
  mode = "401";
  await bridge.poll();
  assert.strictEqual(bridge.connState, "auth_failed");
  assert.strictEqual(intervalCleared, true, "Polling interval must stop on HTTP 401");
  assert.strictEqual(authPrompts.length, 1);
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
        self._run_node(js)


if __name__ == "__main__":
    unittest.main()
