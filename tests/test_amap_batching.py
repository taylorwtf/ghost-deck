#!/usr/bin/env python3
"""Tests for client-side service call batching, single repaint, Chrome 56 syntax, and simulation mode in amap_es56.js."""

import os
import re
import shutil
import subprocess
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AMAP_JS = os.path.join(REPO_ROOT, "deck", "amap_es56.js")


NODE_BATCH_TESTS = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[1], "utf8");
const cutIdx = src.indexOf("class ApartmentMapCard");
assert(cutIdx > 0, "Could not locate ApartmentMapCard boundary");
const code = src.slice(0, cutIdx) + "\nmodule.exports = { DEFAULT, MapCore, RestBridge, HassBridge };";

function loadEnv(storeInit) {
  const store = Object.assign({}, storeInit || {});
  const localStorage = {
    getItem: (k) => (Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null),
    setItem: (k, v) => { store[k] = String(v); },
    removeItem: (k) => { delete store[k]; },
  };
  const fetchCalls = [];
  let fetchResponder = async () => ({ ok: true, status: 200, json: async () => [] });
  const fetch = async (url, opts) => {
    fetchCalls.push({ url, opts, body: opts && opts.body ? JSON.parse(opts.body) : null });
    return fetchResponder(url, opts);
  };
  const sandbox = {
    localStorage,
    location: { origin: "http://127.0.0.1:8400", search: "?kiosk=1" },
    URLSearchParams,
    fetch,
    WebSocket: class { constructor() {} },
    setInterval: () => 1,
    clearInterval: () => {},
    setTimeout: () => 1,
    clearTimeout: () => {},
    document: {
      addEventListener: () => {},
      createElement: () => ({
        style: {},
        classList: { toggle() {}, add() {}, remove() {} },
        dataset: {},
        appendChild() {},
        querySelector() { return null; },
        querySelectorAll() { return []; },
      }),
    },
    module: { exports: null },
    console,
    Math, Date, JSON, Object, Array, Promise, Set, Map, Error, RegExp, Number, String, Boolean, parseInt, parseFloat, isNaN, encodeURIComponent,
  };
  vm.runInNewContext(code, sandbox);
  const { DEFAULT, MapCore, RestBridge } = sandbox.module.exports;

  const core = Object.create(MapCore.prototype);
  core.L = JSON.parse(JSON.stringify(DEFAULT));
  core.states = {};
  for (const l of core.L.lights) {
    core.states[l.e] = {
      entity_id: l.e,
      state: "on",
      attributes: { brightness: 200, supported_color_modes: ["brightness", "color_temp", "hs"] },
    };
  }
  core.statesLoaded = true;
  core.anims = new Map();
  core.stoppedAnims = [];
  core.stopAnim = (e) => { core.stoppedAnims.push(e); core.anims.delete(e); };
  core.toasts = [];
  core.toast = (msg, bad) => core.toasts.push({ msg, bad: !!bad });
  core.repaints = { paintEntity: 0, paintTray: 0, paintChips: 0 };
  core.paintEntity = () => { core.repaints.paintEntity++; };
  core.paintTray = () => { core.repaints.paintTray++; };
  core.paintChips = () => { core.repaints.paintChips++; };
  core.setBridge = (b) => { core.ha = b; };
  core.setConn = () => {};
  core.setStates = (m) => { core.states = m; core.statesLoaded = true; };
  core.paint = () => {};

  const bridge = Object.create(RestBridge.prototype);
  bridge.core = core;
  bridge.base = "http://127.0.0.1:8400/ham";
  bridge.token = null;
  bridge.sim = false;
  bridge.ws = null;
  bridge._pending = {};
  bridge._wsid = 100;
  core.ha = bridge;

  const buttons = {};
  core.el = (sel) => {
    if (!buttons[sel]) buttons[sel] = {};
    return buttons[sel];
  };
  core.bindHeader();

  return {
    DEFAULT,
    core,
    bridge,
    buttons,
    fetchCalls,
    setResponder: (fn) => { fetchResponder = fn; },
    totalRepaints: () => core.repaints.paintEntity + core.repaints.paintTray + core.repaints.paintChips,
  };
}

async function runAll() {
  // 1. All Off across 17 lit lamps -> <= 2 HTTP calls, 3 repaints, stopAnim called
  {
    const env = loadEnv();
    env.core.anims.set("light.kitchen_ki1", { timer: 1 });
    env.core.anims.set("light.hallway_hall", { timer: 2 });
    env.setResponder(async (url) => {
      if (url.endsWith("/api/states")) {
        return {
          ok: true,
          status: 200,
          json: async () => env.core.L.lights.map((l) => ({ entity_id: l.e, state: "off", attributes: {} })),
        };
      }
      return { ok: true, status: 200, json: async () => [] };
    });

    await env.buttons["#bAllOff"].onclick();

    assert.strictEqual(env.fetchCalls.length, 2, "17-lamp All Off must take exactly 2 HTTP calls (1 POST + 1 GET)");
    assert.strictEqual(env.fetchCalls[0].url, "http://127.0.0.1:8400/ham/api/services/light/turn_off");
    assert.strictEqual(env.fetchCalls[0].body.entity_id.length, 17);
    assert.strictEqual(env.fetchCalls[1].url, "http://127.0.0.1:8400/ham/api/states");
    assert.strictEqual(env.totalRepaints(), 3, "All Off must trigger exactly 3 DOM repaints");
    assert.deepStrictEqual(env.core.repaints, { paintEntity: 1, paintTray: 1, paintChips: 1 });
    assert.ok(env.core.stoppedAnims.includes("light.kitchen_ki1"));
    assert.ok(env.core.stoppedAnims.includes("light.hallway_hall"));
    assert.strictEqual(env.core.toasts[0].msg, "all off \xB7 17 lamps");
  }

  // 2. roomAction with unreachable bulb skipped + animation preempted
  {
    const env = loadEnv({ amap_bmode: "transition" });
    env.core.states["light.kitchen_ki4"].state = "unavailable";
    env.core.anims.set("light.kitchen_ki2", { timer: 3 });
    env.setResponder(async (url) => {
      if (url.endsWith("/api/states")) return { ok: true, status: 200, json: async () => [] };
      return { ok: true, status: 200, json: async () => [] };
    });

    await env.core.roomAction("kitchen", "on", 50);

    assert.strictEqual(env.fetchCalls.length, 2);
    assert.strictEqual(env.fetchCalls[0].url, "http://127.0.0.1:8400/ham/api/services/light/turn_on");
    assert.deepStrictEqual(env.fetchCalls[0].body, {
      entity_id: ["light.kitchen_ki1", "light.kitchen_ki2", "light.kitchen_ki3"],
      brightness: Math.round(50 * 2.55),
      transition: 0.4,
    });
    assert.strictEqual(env.totalRepaints(), 3);
    assert.deepStrictEqual(env.core.stoppedAnims, ["light.kitchen_ki2"]);
    assert.strictEqual(env.core.toasts[0].msg, "Kitchen \xB7 50% \xB7 3 lamps (1 unknown/unreachable, skipped)");
  }

  // 3. runScene Goodnight (1 script + 13 lamps -> 4 HTTP calls, 3 repaints)
  {
    const env = loadEnv();
    await env.core.runScene(env.DEFAULT.scenes[0]);

    assert.strictEqual(env.fetchCalls.length, 4, "Goodnight must take 4 HTTP calls (1 script + 2 light groups + 1 refresh)");
    assert.strictEqual(env.fetchCalls[0].url, "http://127.0.0.1:8400/ham/api/services/script/goodnight_fade");
    const lightCalls = env.fetchCalls.slice(1, 3);
    const offCall = lightCalls.find((c) => c.url.endsWith("/light/turn_off"));
    const onCall = lightCalls.find((c) => c.url.endsWith("/light/turn_on"));
    assert(offCall && offCall.body.entity_id.length === 12, "Goodnight should batch 12 off lamps");
    assert(onCall && onCall.body.entity_id.length === 1 && onCall.body.brightness === 20, "Goodnight should batch hallway at 8%");
    assert.strictEqual(env.fetchCalls[3].url, "http://127.0.0.1:8400/ham/api/states");
    assert.strictEqual(env.totalRepaints(), 3);
    assert.strictEqual(
      env.core.toasts[0].msg,
      "Goodnight \xB7 1 on / 12 off / Bedroom fading out over 30 min \xB7 untouched rooms left alone"
    );
  }

  // 4. runScene Movie (17 lamps -> 4 HTTP calls, 3 repaints)
  {
    const env = loadEnv();
    await env.core.runScene(env.DEFAULT.scenes[1]);

    assert.strictEqual(env.fetchCalls.length, 4, "Movie must take 4 HTTP calls (3 light groups + 1 refresh)");
    const postCalls = env.fetchCalls.slice(0, 3);
    const offCall = postCalls.find((c) => c.url.endsWith("/light/turn_off"));
    const lrCall = postCalls.find((c) => c.url.endsWith("/light/turn_on") && c.body.brightness === 51);
    const hallCall = postCalls.find((c) => c.url.endsWith("/light/turn_on") && c.body.brightness === 10);
    assert(offCall && offCall.body.entity_id.length === 12);
    assert(lrCall && lrCall.body.entity_id.length === 4);
    assert(hallCall && hallCall.body.entity_id.length === 1);
    assert.strictEqual(env.fetchCalls[3].url, "http://127.0.0.1:8400/ham/api/states");
    assert.strictEqual(env.totalRepaints(), 3);
    assert.strictEqual(env.core.toasts[0].msg, "Movie \xB7 5 on / 12 off \xB7 untouched rooms left alone");
  }

  // 5. Payload grouping (brightness, kelvin, hs_color, transition, mixed domains) + per-group error isolation
  {
    const env = loadEnv();
    env.setResponder(async (url, opts) => {
      if (url.endsWith("/switch/turn_off")) {
        return { ok: false, status: 500, json: async () => ({}) };
      }
      return { ok: true, status: 200, json: async () => [] };
    });

    const ok = await env.core.callBatch([
      { svc: "turn_on", data: { entity_id: "light.a", brightness: 100, kelvin: 2700 } },
      { svc: "turn_on", data: { entity_id: "light.b", brightness: 100, kelvin: 2700 } },
      { svc: "turn_on", data: { entity_id: "light.c", brightness: 100, hs_color: [120, 80] } },
      { svc: "turn_on", data: { entity_id: "light.d", brightness: 100, transition: 0.4 } },
      { svc: "turn_off", data: { entity_id: "switch.fan" } },
    ]);

    assert.strictEqual(ok, false, "callBatch returns false when one group fails");
    // 4 distinct groups (a+b, c, d, switch.fan) + 1 refresh = 5 calls
    assert.strictEqual(env.fetchCalls.length, 5);
    const abCall = env.fetchCalls.find((c) => c.body && Array.isArray(c.body.entity_id) && c.body.entity_id.length === 2);
    assert(abCall && abCall.body.kelvin === 2700, "Homogeneous brightness+kelvin lamps should merge");
    assert(env.core.toasts.some((t) => t.bad), "Failed group must emit an error toast");
    assert.strictEqual(env.totalRepaints(), 3, "Single repaint even with partial group failure");
  }

  // 6. Returned HA state objects skip redundant GET /api/states refresh
  {
    const env = loadEnv();
    env.setResponder(async (url, opts) => {
      const b = JSON.parse(opts.body);
      return {
        ok: true,
        status: 200,
        json: async () => b.entity_id.map((eid) => ({ entity_id: eid, state: "off", attributes: {} })),
      };
    });

    await env.buttons["#bAllOff"].onclick();

    assert.strictEqual(env.fetchCalls.length, 1, "When POST returns all updated states, skip redundant GET /api/states");
    assert.strictEqual(env.core.states["light.kitchen_ki1"].state, "off");
    assert.strictEqual(env.totalRepaints(), 3);
  }

  // 7. Simulation mode parity (0 HTTP calls, state mutated, 3 repaints)
  {
    const env = loadEnv();
    env.bridge.sim = true;

    await env.core.roomAction("kitchen", "off");
    assert.strictEqual(env.fetchCalls.length, 0);
    assert.strictEqual(env.core.states["light.kitchen_ki1"].state, "off");
    assert.strictEqual(env.totalRepaints(), 3);

    env.core.repaints = { paintEntity: 0, paintTray: 0, paintChips: 0 };
    await env.core.runScene(env.DEFAULT.scenes[0]); // Goodnight in sim mode
    assert.strictEqual(env.fetchCalls.length, 0);
    assert.strictEqual(env.core.states["light.hallway_hall"].state, "on");
    assert.strictEqual(env.core.states["light.hallway_hall"].attributes.brightness, 20);
    assert.strictEqual(env.core.states["light.living_room_lr1"].state, "off");
    assert.strictEqual(env.totalRepaints(), 3);
    assert.ok(env.core.toasts[env.core.toasts.length - 1].msg.includes("Bedroom fading out over 30 min"));

    env.core.repaints = { paintEntity: 0, paintTray: 0, paintChips: 0 };
    await env.buttons["#bAllOff"].onclick();
    assert.strictEqual(env.fetchCalls.length, 0);
    assert.strictEqual(env.core.states["light.hallway_hall"].state, "off");
    assert.strictEqual(env.totalRepaints(), 3);
  }

  console.log("ALL_AMAP_BATCH_TESTS_PASSED");
}

runAll().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""


class TestAmapBatching(unittest.TestCase):
    def test_chrome56_syntax_guard(self):
        """Ensure deck/amap_es56.js avoids forbidden post-Chrome-56 syntax and APIs."""
        with open(AMAP_JS, "r", encoding="utf-8") as f:
            src = f.read()

        forbidden_patterns = [
            (r"\?\.", "optional chaining (?.)"),
            (r"\?\?", "nullish coalescing (??)"),
            (r"\bPromise\.allSettled\b", "Promise.allSettled"),
            (r"\bObject\.fromEntries\b", "Object.fromEntries"),
            (r"\.flat\s*\(", "Array.prototype.flat"),
        ]
        for pattern, label in forbidden_patterns:
            m = re.search(pattern, src)
            self.assertIsNone(m, f"Forbidden post-Chrome-56 feature {label} found in amap_es56.js")

        node = shutil.which("node")
        if node:
            proc = subprocess.run([node, "--check", AMAP_JS], capture_output=True, text=True, timeout=10)
            self.assertEqual(proc.returncode, 0, f"node --check failed:\n{proc.stderr}")

    def test_client_batching_grouping_repaints_and_sim_mode(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        proc = subprocess.run(
            [node, "-e", NODE_BATCH_TESTS, AMAP_JS],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Node amap batching test failed:\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}",
        )
        self.assertIn("ALL_AMAP_BATCH_TESTS_PASSED", proc.stdout)


if __name__ == "__main__":
    unittest.main()
