#!/usr/bin/env python3
"""Tests for offline-local /map/apartment-map.js and RestBridge reconnect/poll recovery."""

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
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


class RecordingHAHandler(BaseHTTPRequestHandler):
    recorded_paths = []

    def do_GET(self):
        RecordingHAHandler.recorded_paths.append(self.path)
        body = b"// should never be fetched remotely\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/javascript")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass


class TestMapRecovery(unittest.TestCase):
    def setUp(self):
        RecordingHAHandler.recorded_paths = []
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_map_recovery_")
        self.deck_token = "test-map-recovery-token-0123456789abcdef"

        self.ha_srv = ThreadingHTTPServer(("127.0.0.1", 0), RecordingHAHandler)
        self.ha_thread = threading.Thread(target=self.ha_srv.serve_forever, daemon=True)
        self.ha_thread.start()

        self._orig_ha_url = deck_server.HA_URL
        self._orig_map_core = deck_server.MAP_CORE
        self._orig_auth_token = deck_server.AUTH_TOKEN
        deck_server.HA_URL = f"http://127.0.0.1:{self.ha_srv.server_port}"
        deck_server.AUTH_TOKEN = self.deck_token

        self.deck_srv = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.deck_thread = threading.Thread(target=self.deck_srv.serve_forever, daemon=True)
        self.deck_thread.start()

    def tearDown(self):
        self.deck_srv.shutdown()
        self.deck_srv.server_close()
        self.ha_srv.shutdown()
        self.ha_srv.server_close()
        deck_server.HA_URL = self._orig_ha_url
        deck_server.MAP_CORE = self._orig_map_core
        deck_server.AUTH_TOKEN = self._orig_auth_token
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get(self, path):
        conn = http.client.HTTPConnection("127.0.0.1", self.deck_srv.server_port, timeout=5)
        try:
            conn.request("GET", path, headers={"X-Deck-Token": self.deck_token})
            resp = conn.getresponse()
            body = resp.read()
            return resp.status, dict(resp.getheaders()), body
        finally:
            conn.close()

    def test_map_js_strictly_offline_local(self):
        # 1. Valid local MAP_CORE serves 200 without touching HA_URL.
        status, headers, body = self._get("/map/apartment-map.js")
        self.assertEqual(status, 200)
        self.assertIn("text/javascript", headers.get("Content-Type", ""))
        self.assertIn(b"class RestBridge", body)
        self.assertEqual(RecordingHAHandler.recorded_paths, [])

        # 2. Missing MAP_CORE returns HTTP 503 with valid JSON in <1s and 0 HA calls.
        missing_bundle = os.path.join(self.tmpdir, "missing_amap_es56.js")
        deck_server.MAP_CORE = missing_bundle

        t0 = time.monotonic()
        status, headers, body = self._get("/map/apartment-map.js")
        elapsed = time.monotonic() - t0

        self.assertEqual(status, 503)
        self.assertLess(elapsed, 1.0, f"Expected immediate 503, took {elapsed:.2f}s")
        self.assertIn("application/json", headers.get("Content-Type", ""))
        parsed = json.loads(body.decode("utf-8"))
        self.assertFalse(parsed.get("ok"))
        self.assertTrue(parsed.get("err"))
        self.assertNotIn(missing_bundle, body.decode("utf-8"))
        self.assertEqual(RecordingHAHandler.recorded_paths, [])

    def _run_node(self, script):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        proc = subprocess.run(
            [node, "-e", script, os.path.join(DECK_DIR, "amap_es56.js")],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Node test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )

    def test_amap_reconnects_after_boot_ha_outage(self):
        js_test = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[1], "utf8");
const start = src.indexOf("class RestBridge {");
const end = src.indexOf("class HassBridge {");
assert(start > 0 && end > start, "Could not locate RestBridge class");
const restBridgeCode = src.slice(start, end) + "\nmodule.exports = RestBridge;";

const store = { amap_origin: "http://127.0.0.1:8400/ham" };
const localStorage = {
  getItem: (k) => (Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null),
  setItem: (k, v) => { store[k] = String(v); },
  removeItem: (k) => { delete store[k]; },
};

let haStatus = 502;
let fetchCount = 0;
const fetch = async (url) => {
  fetchCount++;
  if (haStatus !== 200) {
    return { ok: false, status: haStatus, json: async () => ({}) };
  }
  return {
    ok: true,
    status: 200,
    json: async () => [{ entity_id: "light.desk", state: "on", attributes: { friendly_name: "Desk" } }],
  };
};

let nextTid = 1;
const activeTimeouts = new Map();
const scheduledDelays = [];
const activeIntervals = new Map();

const sandbox = {
  localStorage,
  location: { origin: "http://127.0.0.1:8400", search: "?kiosk=1" },
  URLSearchParams,
  fetch,
  WebSocket: class FakeWS { constructor() { throw new Error("WS should not be created in proxy mode"); } },
  setTimeout: (fn, ms) => {
    const id = nextTid++;
    activeTimeouts.set(id, { fn, ms });
    scheduledDelays.push(ms);
    return id;
  },
  clearTimeout: (id) => { activeTimeouts.delete(id); },
  setInterval: (fn, ms) => {
    const id = nextTid++;
    activeIntervals.set(id, { fn, ms });
    return id;
  },
  clearInterval: (id) => { activeIntervals.delete(id); },
  module: { exports: null },
};

vm.runInNewContext(restBridgeCode, sandbox);
const RestBridge = sandbox.module.exports;

const core = {
  connLabel: "",
  connWarn: false,
  states: {},
  setBridge: () => {},
  setConn(label, warn) {
    this.connLabel = label;
    this.connWarn = !!warn;
  },
  setStates(m) { this.states = m; },
  L: { rooms: [], lights: [] },
  paint: () => {},
  toast: () => {},
};

async function flush() {
  for (let i = 0; i < 6; i++) await new Promise((r) => setImmediate(r));
}

(async () => {
  const bridge = new RestBridge(core);
  await flush();

  // Initial boot failed with 502: sim=true, warn=true, 1 backoff timer scheduled.
  assert.strictEqual(bridge.sim, true);
  assert.strictEqual(core.connWarn, true);
  assert.strictEqual(activeTimeouts.size, 1, "Exactly one reconnect timer should be pending");
  assert.strictEqual(activeIntervals.size, 0, "No poll interval should run while offline");
  assert(scheduledDelays[0] >= 2000 && scheduledDelays[0] <= 2500, "First delay should be ~2s, got " + scheduledDelays[0]);

  // Fire 4 more failed reconnect attempts to verify bounded exponential backoff <= 30s and no timer leaks.
  for (let attempt = 1; attempt <= 4; attempt++) {
    assert.strictEqual(activeTimeouts.size, 1);
    const [[tid, entry]] = Array.from(activeTimeouts.entries());
    activeTimeouts.delete(tid);
    entry.fn();
    await flush();
    assert.strictEqual(bridge.sim, true);
    assert.strictEqual(core.connWarn, true, "Warning state must stay active during outage");
    assert.strictEqual(activeTimeouts.size, 1, "At most one reconnect timer may exist");
    const lastDelay = scheduledDelays[scheduledDelays.length - 1];
    assert(lastDelay <= 30000, "Backoff must cap at 30000ms, got " + lastDelay);
  }
  assert(scheduledDelays[1] >= 4000, "Second backoff should grow to >=4s, got " + scheduledDelays[1]);
  assert(scheduledDelays[4] === 30000, "Fifth backoff should hit 30s cap, got " + scheduledDelays[4]);

  // Now HA recovers to HTTP 200; fire the pending reconnect timer.
  haStatus = 200;
  const [[tid, entry]] = Array.from(activeTimeouts.entries());
  activeTimeouts.delete(tid);
  entry.fn();
  await flush();

  assert.strictEqual(bridge.sim, false, "Bridge must exit simulation mode on recovery");
  assert.strictEqual(bridge._reconnectAttempts, 0, "Retry counter must reset");
  assert.strictEqual(bridge._reconnectTimer, null, "Pending reconnect timer must be cleared");
  const pendingReconnects = Array.from(activeTimeouts.values()).filter((t) => t.ms >= 2000);
  assert.strictEqual(pendingReconnects.length, 0, "No reconnect timers should remain");
  assert.strictEqual(core.connWarn, false, "Warning status must clear");
  assert.strictEqual(core.connLabel, "live");
  assert.strictEqual(core.states["light.desk"].state, "on");
  assert.strictEqual(activeIntervals.size, 1, "Single 20s poll interval must start");
  const [[, pollEntry]] = Array.from(activeIntervals.entries());
  assert.strictEqual(pollEntry.ms, 20000);
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
        self._run_node(js_test)

    def test_poll_failure_updates_status_and_recovers(self):
        js_test = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[1], "utf8");
const restBridgeCode = src.slice(src.indexOf("class RestBridge {"), src.indexOf("class HassBridge {")) + "\nmodule.exports = RestBridge;";

const store = { amap_origin: "http://127.0.0.1:8400/ham" };
const localStorage = {
  getItem: (k) => (Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null),
  setItem: (k, v) => { store[k] = String(v); },
  removeItem: (k) => { delete store[k]; },
};

let haStatus = 200;
let lampState = "on";
const fetch = async () => {
  if (haStatus !== 200) {
    return { ok: false, status: haStatus, json: async () => ({}) };
  }
  return {
    ok: true,
    status: 200,
    json: async () => [{ entity_id: "light.desk", state: lampState, attributes: {} }],
  };
};

const sandbox = {
  localStorage,
  location: { origin: "http://127.0.0.1:8400", search: "?kiosk=1" },
  URLSearchParams,
  fetch,
  WebSocket: class {},
  setTimeout: () => 1,
  clearTimeout: () => {},
  setInterval: () => 1,
  clearInterval: () => {},
  module: { exports: null },
};

vm.runInNewContext(restBridgeCode, sandbox);
const RestBridge = sandbox.module.exports;

const connEvents = [];
const core = {
  connLabel: "",
  connWarn: false,
  states: {},
  setBridge: () => {},
  setConn(label, warn) {
    this.connLabel = label;
    this.connWarn = !!warn;
    connEvents.push({ label, warn: !!warn });
  },
  setStates(m) { this.states = m; },
  L: { rooms: [], lights: [] },
  paint: () => {},
  toast: () => {},
};

async function flush() {
  for (let i = 0; i < 6; i++) await new Promise((r) => setImmediate(r));
}

(async () => {
  const bridge = new RestBridge(core);
  await flush();
  assert.strictEqual(bridge.sim, false);
  assert.strictEqual(core.connLabel, "live");
  assert.strictEqual(core.connWarn, false);

  // Inject transient 502 during poll().
  haStatus = 502;
  await bridge.poll();
  assert.strictEqual(bridge.sim, false, "Poll error must not latch sim=true");
  assert.strictEqual(bridge._pollFailures, 1);
  assert.strictEqual(core.connWarn, true);
  assert(core.connLabel.includes("502"), "Warning label should include HTTP 502, got " + core.connLabel);

  await bridge.poll();
  assert.strictEqual(bridge._pollFailures, 2);
  assert.strictEqual(core.connWarn, true);

  // Recover on next poll().
  haStatus = 200;
  lampState = "off";
  await bridge.poll();
  assert.strictEqual(bridge._pollFailures, 0);
  assert.strictEqual(core.connWarn, false);
  assert.strictEqual(core.connLabel, "live");
  assert.strictEqual(core.states["light.desk"].state, "off");
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
        self._run_node(js_test)

    def test_apply_settings_and_auto_auth_reconnect(self):
        js_test = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[1], "utf8");
const restBridgeCode = src.slice(src.indexOf("class RestBridge {"), src.indexOf("class HassBridge {")) + "\nmodule.exports = RestBridge;";

const store = {};
const localStorage = {
  getItem: (k) => (Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null),
  setItem: (k, v) => { store[k] = String(v); },
  removeItem: (k) => { delete store[k]; },
};

let sessionStatus = 503;
let statesStatus = 502;
const fetch = async (url) => {
  if (String(url).includes("amap.session")) {
    return {
      ok: sessionStatus === 200,
      status: sessionStatus,
      text: async () => (sessionStatus === 200 ? "fresh-token" : ""),
    };
  }
  if (statesStatus !== 200) {
    return { ok: false, status: statesStatus, json: async () => ({}) };
  }
  return {
    ok: true,
    status: 200,
    json: async () => [{ entity_id: "light.hall", state: "on", attributes: {} }],
  };
};

let nextTid = 1;
const activeTimeouts = new Map();
const clearedTimeouts = [];
const activeIntervals = new Map();

const sandbox = {
  localStorage,
  location: { origin: "http://127.0.0.1:8400", search: "" },
  URLSearchParams,
  fetch,
  WebSocket: class {
    constructor() { this.readyState = 1; }
    send() {}
  },
  setTimeout: (fn, ms) => {
    const id = nextTid++;
    activeTimeouts.set(id, { fn, ms });
    return id;
  },
  clearTimeout: (id) => {
    clearedTimeouts.push(id);
    activeTimeouts.delete(id);
  },
  setInterval: (fn, ms) => {
    const id = nextTid++;
    activeIntervals.set(id, { fn, ms });
    return id;
  },
  clearInterval: (id) => { activeIntervals.delete(id); },
  module: { exports: null },
};

vm.runInNewContext(restBridgeCode, sandbox);
const RestBridge = sandbox.module.exports;

const core = {
  connLabel: "",
  connWarn: false,
  states: {},
  setBridge: () => {},
  setConn(label, warn) {
    this.connLabel = label;
    this.connWarn = !!warn;
  },
  setStates(m) { this.states = m; },
  L: { rooms: [], lights: [] },
  paint: () => {},
  toast: () => {},
};

async function flush() {
  for (let i = 0; i < 6; i++) await new Promise((r) => setImmediate(r));
}

(async () => {
  // No token & not proxy -> autoAuth() runs and fails with 503, scheduling reconnect.
  const bridge = new RestBridge(core);
  await flush();
  assert.strictEqual(bridge.sim, true);
  assert.strictEqual(core.connWarn, true);
  assert.strictEqual(activeTimeouts.size, 1, "autoAuth failure must schedule reconnect");
  const pendingId = Array.from(activeTimeouts.keys())[0];
  assert.strictEqual(bridge._reconnectAttempts, 1);

  // Manual reconfiguration via applySettings() cancels pending timer and resets backoff.
  statesStatus = 200;
  bridge.applySettings({ origin: "http://127.0.0.1:8400/ham", token: "", bmode: "instant" });
  assert(clearedTimeouts.includes(pendingId), "applySettings must cancel pending reconnect timer");
  assert.strictEqual(bridge._reconnectAttempts, 0, "applySettings must reset backoff attempts");

  await flush();
  assert.strictEqual(bridge.sim, false);
  assert.strictEqual(core.connWarn, false);
  assert.strictEqual(core.connLabel, "live");
  assert.strictEqual(activeIntervals.size, 1);
  assert.strictEqual(bridge._reconnectTimer, null);
  const pendingReconnects = Array.from(activeTimeouts.values()).filter((t) => t.ms >= 2000);
  assert.strictEqual(pendingReconnects.length, 0);
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
        self._run_node(js_test)


if __name__ == "__main__":
    unittest.main()
