import http.client
import json
import os
import shutil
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


def build_synthetic_ha_states(living_lr1_on=True, living_lr1_bri=204, weather_temp=72):
    """Fixed synthetic HA state fixture: 17 mapped lights, 4 status entities, 2 persons, 220 unrelated entities."""
    states = []
    mapped_lights = [
        ("light.living_room_lr1", "Living 1", living_lr1_on, living_lr1_bri, [32, 65]),
        ("light.living_room_lr2", "Living 2", False, None, None),
        ("light.living_room_lr3", "Living 3", True, 180, [210, 40]),
        ("light.living_room_hue_lightstrip_plus_1", "Strip", True, 255, [280, 80]),
        ("light.kitchen_ki1", "Kitchen 1", True, 220, None),
        ("light.kitchen_ki2", "Kitchen 2", False, None, None),
        ("light.kitchen_ki3", "Kitchen 3", False, None, None),
        ("light.kitchen_ki4", "Kitchen 4", False, None, None),
        ("light.office_office_1", "Office 1", True, 190, [195, 35]),
        ("light.office_office_2", "Office 2", False, None, None),
        ("light.office_office_3", "Office 3", False, None, None),
        ("light.office_office_4", "Office 4", False, None, None),
        ("light.bedroom_be1", "Bed 1", False, None, None),
        ("light.bedroom_be2", "Bed 2", False, None, None),
        ("light.bedroom_be3", "Bed 3", False, None, None),
        ("light.bedroom_be4", "Bed 4", False, None, None),
        ("light.hallway_hall", "Hall", True, 77, None),
    ]
    for eid, name, on, bri, hs in mapped_lights:
        attrs = {
            "friendly_name": name,
            "supported_color_modes": ["color_temp", "hs"] if hs else ["brightness"],
            "supported_features": 44,
            "min_color_temp_kelvin": 2000,
            "max_color_temp_kelvin": 6535,
            "icon": "mdi:ceiling-light",
            "mode": "normal",
            "dynamics": "none",
            "effect_list": ["candle", "fire", "prism"],
            "extra_noise_blob": "x" * 120,
        }
        if on:
            attrs["brightness"] = bri
            if hs:
                attrs["hs_color"] = hs
                attrs["rgb_color"] = [255, 190, 110]
            else:
                attrs["color_temp_kelvin"] = 2700
        states.append({
            "entity_id": eid,
            "state": "on" if on else "off",
            "attributes": attrs,
            "last_changed": "2026-12-17T10:00:00+00:00",
            "last_updated": "2026-12-17T10:00:00+00:00",
            "context": {"id": "01JABCDEF1234567890", "parent_id": None, "user_id": None},
        })

    # Status entities read by MapCore
    states.extend([
        {
            "entity_id": "sun.sun",
            "state": "above_horizon",
            "attributes": {
                "friendly_name": "Sun",
                "elevation": 38.4,
                "azimuth": 152.1,
                "rising": True,
            },
            "last_changed": "2026-12-17T07:00:00+00:00",
        },
        {
            "entity_id": "weather.home",
            "state": "partlycloudy",
            "attributes": {
                "friendly_name": "Home Weather",
                "temperature": weather_temp,
                "temperature_unit": "°F",
                "humidity": 48,
                "wind_speed": 6.4,
                "wind_speed_unit": "mph",
                "pressure": 1015.2,
                "forecast": [{"datetime": "2026-12-18", "temperature": 70}] * 5,
            },
        },
        {
            "entity_id": "sensor.sun_next_dusk",
            "state": "2026-12-17T17:42:00-08:00",
            "attributes": {"friendly_name": "Sun Next Dusk", "device_class": "timestamp"},
        },
        {
            "entity_id": "todo.shopping_list",
            "state": "3",
            "attributes": {"friendly_name": "Shopping List", "supported_features": 15},
        },
        {
            "entity_id": "person.alex",
            "state": "home",
            "attributes": {
                "friendly_name": "Alex",
                "latitude": 37.7749,
                "longitude": -122.4194,
                "gps_accuracy": 12,
                "source": "device_tracker.phone_alex",
            },
        },
        {
            "entity_id": "person.sam",
            "state": "not_home",
            "attributes": {
                "friendly_name": "Sam",
                "latitude": 37.78,
                "longitude": -122.41,
            },
        },
    ])

    # 220 unrelated entities (sensors, binary_sensors, automations, media_players, etc.)
    domains = ("sensor", "binary_sensor", "automation", "media_player", "device_tracker", "input_boolean")
    for i in range(220):
        dom = domains[i % len(domains)]
        states.append({
            "entity_id": f"{dom}.unrelated_entity_{i:03d}",
            "state": str(i % 100),
            "attributes": {
                "friendly_name": f"Unrelated {dom} {i}",
                "unit_of_measurement": "units",
                "state_class": "measurement",
                "extra_metadata": "padding-" + ("0123456789" * 10),
            },
            "last_changed": "2026-12-17T10:00:00+00:00",
            "last_updated": "2026-12-17T10:00:00+00:00",
            "context": {"id": f"ctx-{i:04d}", "parent_id": None, "user_id": None},
        })
    return states


class SyntheticHAHandler(BaseHTTPRequestHandler):
    states_payload = []
    recorded_requests = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        SyntheticHAHandler.recorded_requests.append({
            "method": "GET",
            "path": self.path,
            "authorization": self.headers.get("Authorization"),
        })
        body = json.dumps(SyntheticHAHandler.states_payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class TestMapStateProjectionServer(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_proj_")
        self.token_file = os.path.join(self.tmpdir, "ha_token")
        with open(self.token_file, "w", encoding="utf-8") as f:
            f.write("TEST_HA_TOKEN_PROJ\n")

        self.orig_token_file = deck_server.HA_TOKEN_FILE
        self.orig_ha_url = deck_server.HA_URL
        self.orig_auth_token = deck_server.AUTH_TOKEN
        self.deck_token = "test-deck-token-projection"
        deck_server.AUTH_TOKEN = self.deck_token

        SyntheticHAHandler.states_payload = build_synthetic_ha_states()
        SyntheticHAHandler.recorded_requests.clear()

        self.mock_ha = ThreadingHTTPServer(("127.0.0.1", 0), SyntheticHAHandler)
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
        deck_server.HA_TOKEN_FILE = self.orig_token_file
        deck_server.HA_URL = self.orig_ha_url
        deck_server.AUTH_TOKEN = self.orig_auth_token
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get(self, path, headers=None, auth=True):
        hdrs = dict(headers or {})
        if auth:
            hdrs.setdefault("X-Deck-Token", self.deck_token)
        conn = http.client.HTTPConnection("127.0.0.1", self.deck_srv.server_port, timeout=5)
        try:
            conn.request("GET", path, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, dict(resp.getheaders()), data
        finally:
            conn.close()

    def test_scope_map_filters_entities_attributes_and_supports_etag_304(self):
        status, headers, body = self._get("/ham/api/states?scope=map")
        self.assertEqual(status, 200)
        etag = headers.get("ETag")
        self.assertTrue(etag, "ETag header must be present on scope=map response")
        # Upstream should be called on /api/states without scope=map
        self.assertEqual(SyntheticHAHandler.recorded_requests[-1]["path"], "/api/states")

        items = json.loads(body.decode("utf-8"))
        eids = [x["entity_id"] for x in items]
        # Must be deterministically sorted and contain only 17 lights + 4 status + 2 persons = 23 entities
        self.assertEqual(eids, sorted(eids))
        self.assertEqual(len(items), 23)
        self.assertIn("sun.sun", eids)
        self.assertIn("weather.home", eids)
        self.assertIn("sensor.sun_next_dusk", eids)
        self.assertIn("todo.shopping_list", eids)
        self.assertIn("person.alex", eids)
        self.assertIn("light.living_room_lr1", eids)
        for eid in eids:
            self.assertFalse(eid.startswith("automation."), f"Unexpected entity {eid}")
            self.assertFalse(eid.startswith("binary_sensor."), f"Unexpected entity {eid}")
            self.assertFalse(eid.startswith("media_player."), f"Unexpected entity {eid}")

        # Verify only projected top-level keys and allowed attributes remain
        by_id = {x["entity_id"]: x for x in items}
        for item in items:
            self.assertEqual(set(item.keys()), {"entity_id", "state", "attributes"})
            for attr_key in item["attributes"].keys():
                self.assertIn(attr_key, deck_server.MAP_STATE_ATTRS)

        self.assertNotIn("extra_noise_blob", by_id["light.living_room_lr1"]["attributes"])
        self.assertNotIn("effect_list", by_id["light.living_room_lr1"]["attributes"])
        self.assertEqual(by_id["light.living_room_lr1"]["attributes"]["brightness"], 204)
        self.assertEqual(by_id["light.living_room_lr1"]["attributes"]["hs_color"], [32, 65])
        self.assertNotIn("forecast", by_id["weather.home"]["attributes"])
        self.assertEqual(by_id["weather.home"]["attributes"]["temperature"], 72)
        self.assertNotIn("latitude", by_id["person.alex"]["attributes"])

        # Conditional request with matching ETag returns 304 and empty body
        status304, headers304, body304 = self._get(
            "/ham/api/states?scope=map",
            headers={"If-None-Match": etag},
        )
        self.assertEqual(status304, 304)
        self.assertEqual(body304, b"")
        self.assertEqual(headers304.get("ETag"), etag)

        # Weak ETag prefix also matches per RFC 9110
        status304w, _, body304w = self._get(
            "/ham/api/states?scope=map",
            headers={"If-None-Match": f"W/{etag}"},
        )
        self.assertEqual(status304w, 304)
        self.assertEqual(body304w, b"")

        # Changing an unrelated entity must NOT change the ETag
        SyntheticHAHandler.states_payload[-1]["state"] = "99999"
        status_still_304, _, body_still_304 = self._get(
            "/ham/api/states?scope=map",
            headers={"If-None-Match": etag},
        )
        self.assertEqual(status_still_304, 304)
        self.assertEqual(body_still_304, b"")

        # Changing a mapped light MUST change ETag and return 200
        SyntheticHAHandler.states_payload = build_synthetic_ha_states(living_lr1_on=False)
        status200, headers200, body200 = self._get(
            "/ham/api/states?scope=map",
            headers={"If-None-Match": etag},
        )
        self.assertEqual(status200, 200)
        new_etag = headers200.get("ETag")
        self.assertTrue(new_etag)
        self.assertNotEqual(new_etag, etag)
        updated = {x["entity_id"]: x for x in json.loads(body200.decode("utf-8"))}
        self.assertEqual(updated["light.living_room_lr1"]["state"], "off")

    def test_unfiltered_states_endpoint_remains_backward_compatible(self):
        status, headers, body = self._get("/ham/api/states")
        self.assertEqual(status, 200)
        self.assertNotIn("ETag", headers)
        items = json.loads(body.decode("utf-8"))
        self.assertEqual(len(items), len(SyntheticHAHandler.states_payload))
        by_id = {x["entity_id"]: x for x in items}
        self.assertIn("automation.unrelated_entity_002", by_id)
        self.assertIn("extra_noise_blob", by_id["light.living_room_lr1"]["attributes"])
        self.assertIn("forecast", by_id["weather.home"]["attributes"])

    def test_scope_map_requires_deck_auth(self):
        status, _, _ = self._get("/ham/api/states?scope=map", auth=False)
        self.assertEqual(status, 401)

    def test_project_map_states_filters_invalid_weather_metrics_and_keeps_valid_zeros(self):
        invalid_cases = [
            {
                "entity_id": "weather.home",
                "state": "unknown",
                "attributes": {
                    "friendly_name": "Home Weather",
                    "temperature": None,
                    "temperature_unit": "°F",
                    "humidity": "",
                    "wind_speed": "unknown",
                    "wind_speed_unit": "mph",
                },
            },
            {
                "entity_id": "weather.home",
                "state": "unavailable",
                "attributes": {
                    "temperature": True,
                    "humidity": False,
                    "wind_speed": "   ",
                },
            },
            {
                "entity_id": "weather.home",
                "state": "cloudy",
                "attributes": {
                    "temperature": float("nan"),
                    "humidity": float("inf"),
                    "wind_speed": float("-inf"),
                },
            },
            {
                "entity_id": "weather.home",
                "state": "cloudy",
                "attributes": {
                    "temperature": "NaN",
                    "humidity": "Infinity",
                    "wind_speed": ["5"],
                },
            },
        ]
        for raw in invalid_cases:
            projected = deck_server.project_map_states([raw])
            self.assertEqual(len(projected), 1)
            attrs = projected[0]["attributes"]
            self.assertNotIn("temperature", attrs, f"Expected temperature dropped for {raw}")
            self.assertNotIn("humidity", attrs, f"Expected humidity dropped for {raw}")
            self.assertNotIn("wind_speed", attrs, f"Expected wind_speed dropped for {raw}")

        # Legitimate zeros and finite numbers must be preserved
        zero_raw = {
            "entity_id": "weather.home",
            "state": "clear",
            "attributes": {
                "temperature": 0,
                "temperature_unit": "°F",
                "humidity": 0.0,
                "wind_speed": 0,
                "wind_speed_unit": "mph",
            },
        }
        projected_zero = deck_server.project_map_states([zero_raw])
        self.assertEqual(projected_zero[0]["attributes"]["temperature"], 0)
        self.assertEqual(projected_zero[0]["attributes"]["humidity"], 0.0)
        self.assertEqual(projected_zero[0]["attributes"]["wind_speed"], 0)

        # Negative floats and numeric strings must also be preserved
        valid_raw = {
            "entity_id": "weather.home",
            "state": "snowy",
            "attributes": {
                "temperature": -4.2,
                "humidity": "55",
                "wind_speed": 12.5,
            },
        }
        projected_valid = deck_server.project_map_states([valid_raw])
        self.assertEqual(projected_valid[0]["attributes"]["temperature"], -4.2)
        self.assertEqual(projected_valid[0]["attributes"]["humidity"], "55")
        self.assertEqual(projected_valid[0]["attributes"]["wind_speed"], 12.5)


class TestClientRestBridgeAndLayeredSvg(unittest.TestCase):
    def test_rest_bridge_visibility_inflight_etag_and_304(self):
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

const store = { amap_origin: "http://127.0.0.1:8400/ham" };
const localStorage = {
  getItem: (k) => (Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null),
  setItem: (k, v) => { store[k] = String(v); },
  removeItem: (k) => { delete store[k]; },
};

const listeners = {};
const doc = {
  hidden: false,
  addEventListener: (ev, fn) => { (listeners[ev] = listeners[ev] || []).push(fn); },
};

let fetchCalls = [];
let nextResponse = null;
let holdResolve = null;

const fetch = (url, opts) => {
  fetchCalls.push({ url, opts });
  if (typeof nextResponse === "function") {
    return nextResponse(url, opts);
  }
  return Promise.resolve(nextResponse);
};

const sandbox = {
  localStorage,
  document: doc,
  location: { origin: "http://127.0.0.1:8400", search: "?kiosk=1" },
  URLSearchParams,
  fetch,
  WebSocket: class {},
  setInterval: () => 1,
  clearInterval: () => {},
  setTimeout: () => 1,
  clearTimeout: () => {},
  module: { exports: null },
};

vm.runInNewContext(restBridgeCode, sandbox);
const RestBridge = sandbox.module.exports;

const statesReceived = [];
const core = {
  setBridge: () => {},
  setConn: () => {},
  setStates: (m) => statesReceived.push(m),
  L: { rooms: [], lights: [] },
  paint: () => {},
  toast: () => {},
};

function makeHeaders(map) {
  return { get: (k) => map[k] || map[k.toLowerCase()] || null };
}

(async () => {
  // 1. Initial connect fetches /api/states?scope=map and stores ETag
  nextResponse = {
    ok: true,
    status: 200,
    headers: makeHeaders({ ETag: '"etag-1"' }),
    json: async () => [{ entity_id: "light.kitchen_ki1", state: "on", attributes: { brightness: 200 } }],
  };
  const bridge = new RestBridge(core);
  await new Promise((r) => setImmediate(r));
  assert.strictEqual(fetchCalls.length, 1);
  assert.strictEqual(fetchCalls[0].url, "http://127.0.0.1:8400/ham/api/states?scope=map");
  assert.strictEqual(fetchCalls[0].opts.headers["If-None-Match"], undefined);
  assert.strictEqual(statesReceived.length, 1);

  // 2. Idle poll sends If-None-Match and skips setStates on 304
  nextResponse = {
    ok: false,
    status: 304,
    headers: makeHeaders({ ETag: '"etag-1"' }),
    json: async () => { throw new Error("should not parse json on 304"); },
  };
  await bridge.poll();
  assert.strictEqual(fetchCalls.length, 2);
  assert.strictEqual(fetchCalls[1].opts.headers["If-None-Match"], '"etag-1"');
  assert.strictEqual(statesReceived.length, 1, "304 must skip setStates()");

  // 3. Poll while document.hidden === true skips network request
  doc.hidden = true;
  await bridge.poll();
  assert.strictEqual(fetchCalls.length, 2, "Hidden document must skip poll fetch");

  // 4. Returning to visible via visibilitychange triggers one immediate poll
  nextResponse = {
    ok: true,
    status: 200,
    headers: makeHeaders({ ETag: '"etag-2"' }),
    json: async () => [{ entity_id: "light.kitchen_ki1", state: "off", attributes: {} }],
  };
  doc.hidden = false;
  assert.ok(listeners.visibilitychange && listeners.visibilitychange.length === 1);
  listeners.visibilitychange[0]();
  await new Promise((r) => setImmediate(r));
  assert.strictEqual(fetchCalls.length, 3, "visibilitychange to visible must trigger immediate poll");
  assert.strictEqual(fetchCalls[2].opts.headers["If-None-Match"], '"etag-1"');
  assert.strictEqual(statesReceived.length, 2);

  // 5. In-flight guard blocks overlapping poll() calls
  nextResponse = () => new Promise((resolve) => {
    holdResolve = () => resolve({
      ok: false,
      status: 304,
      headers: makeHeaders({ ETag: '"etag-2"' }),
    });
  });
  const p1 = bridge.poll();
  const p2 = bridge.poll();
  assert.strictEqual(fetchCalls.length, 4, "Second overlapping poll must be skipped");
  holdResolve();
  await Promise.all([p1, p2]);
  assert.strictEqual(bridge._polling, false, "In-flight flag must clear after poll completes");
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
        proc = subprocess.run(
            [node, "-e", js_test, os.path.join(DECK_DIR, "amap_es56.js")],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, f"RestBridge test failed:\n{proc.stdout}\n{proc.stderr}")

    def test_rest_bridge_refresh_invalidates_etag_and_reconciles_a_b_a_revert(self):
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

const store = { amap_origin: "http://127.0.0.1:8400/ham" };
const localStorage = {
  getItem: (k) => (Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null),
  setItem: (k, v) => { store[k] = String(v); },
  removeItem: (k) => { delete store[k]; },
};
const doc = { hidden: false, addEventListener: () => {} };

const fetchCalls = [];
let fetchHandler = null;
const fetch = (url, opts) => {
  fetchCalls.push({ url, opts });
  return Promise.resolve(fetchHandler(url, opts));
};

const sandbox = {
  localStorage,
  document: doc,
  location: { origin: "http://127.0.0.1:8400", search: "?kiosk=1" },
  URLSearchParams,
  fetch,
  WebSocket: class {},
  setTimeout: () => 1,
  clearTimeout: () => {},
  module: { exports: null },
};

vm.runInNewContext(restBridgeCode, sandbox);
const RestBridge = sandbox.module.exports;

const setStatesCalls = [];
const core = {
  states: {},
  setBridge: () => {},
  setConn: () => {},
  setStates: (m) => {
    core.states = m;
    setStatesCalls.push(m);
  },
  L: { rooms: [], lights: [] },
  paint: () => {},
  toast: () => {},
};

function makeHeaders(map) {
  return { get: (k) => map[k] || map[k.toLowerCase()] || null };
}

(async () => {
  const stateA = [{ entity_id: "light.kitchen_ki1", state: "off", attributes: {} }];
  const stateB = { entity_id: "light.kitchen_ki1", state: "on", attributes: { brightness: 200 } };

  // 1. Initial connect caches etag-A with state A
  fetchHandler = () => ({
    ok: true,
    status: 200,
    headers: makeHeaders({ ETag: '"etag-A"' }),
    json: async () => stateA,
  });
  const bridge = new RestBridge(core);
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));
  assert.strictEqual(bridge._etag, '"etag-A"');
  assert.strictEqual(core.states["light.kitchen_ki1"].state, "off");
  assert.strictEqual(setStatesCalls.length, 1);

  // 2. Single-entity refresh moves entity to state B and clears _etag
  fetchHandler = (url) => {
    assert.strictEqual(url, "http://127.0.0.1:8400/ham/api/states/light.kitchen_ki1");
    return {
      ok: true,
      status: 200,
      headers: makeHeaders({}),
      json: async () => stateB,
    };
  };
  await bridge.refresh("light.kitchen_ki1");
  assert.strictEqual(core.states["light.kitchen_ki1"].state, "on");
  assert.strictEqual(bridge._etag, null, "refresh(eid) must clear cached _etag");

  // 3. External switch reverts server back to state A (same etag-A); next poll must omit If-None-Match and reconcile
  fetchHandler = (url, opts) => {
    assert.strictEqual(url, "http://127.0.0.1:8400/ham/api/states?scope=map");
    assert.strictEqual(opts.headers["If-None-Match"], undefined, "Poll after refresh(eid) must omit If-None-Match");
    return {
      ok: true,
      status: 200,
      headers: makeHeaders({ ETag: '"etag-A"' }),
      json: async () => stateA,
    };
  };
  await bridge.poll();
  assert.strictEqual(core.states["light.kitchen_ki1"].state, "off", "Poll must reconcile reverted state A");
  assert.strictEqual(bridge._etag, '"etag-A"', "Poll must re-cache ETag after reconciliation");
  assert.strictEqual(setStatesCalls.length, 2);

  // 4. Subsequent idle poll without local mutations uses If-None-Match and skips setStates on 304
  fetchHandler = (url, opts) => {
    assert.strictEqual(opts.headers["If-None-Match"], '"etag-A"');
    return {
      ok: false,
      status: 304,
      headers: makeHeaders({ ETag: '"etag-A"' }),
      json: async () => { throw new Error("should not parse json on 304"); },
    };
  };
  await bridge.poll();
  assert.strictEqual(setStatesCalls.length, 2, "Idle 304 poll must skip setStates()");
  assert.strictEqual(bridge._etag, '"etag-A"');
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
        proc = subprocess.run(
            [node, "-e", js_test, os.path.join(DECK_DIR, "amap_es56.js")],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, f"A->B->A refresh revert test failed:\n{proc.stdout}\n{proc.stderr}")

    def test_rest_bridge_refresh_502_fallback_uses_fetch_states_and_set_states(self):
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

const store = { amap_origin: "http://127.0.0.1:8400/ham" };
const localStorage = {
  getItem: (k) => (Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null),
  setItem: (k, v) => { store[k] = String(v); },
  removeItem: (k) => { delete store[k]; },
};
const doc = { hidden: false, addEventListener: () => {} };

const fetchCalls = [];
let fetchHandler = null;
const fetch = (url, opts) => {
  fetchCalls.push({ url, opts });
  return Promise.resolve(fetchHandler(url, opts));
};

const sandbox = {
  localStorage,
  document: doc,
  location: { origin: "http://127.0.0.1:8400", search: "?kiosk=1" },
  URLSearchParams,
  fetch,
  WebSocket: class {},
  setTimeout: () => 1,
  clearTimeout: () => {},
  module: { exports: null },
};

vm.runInNewContext(restBridgeCode, sandbox);
const RestBridge = sandbox.module.exports;

const events = [];
const core = {
  states: {},
  _prevSigs: null,
  day: true,
  setBridge: () => {},
  setConn: () => {},
  setStates: (m) => {
    core.states = m;
    core._prevSigs = Object.keys(m);
    events.push({ type: "setStates", keys: Object.keys(m).sort(), sun: m["sun.sun"] && m["sun.sun"].state });
    core.mergeEntities();
    if (m["sun.sun"]) core.setDay(m["sun.sun"].state === "above_horizon");
    core.paintLamps();
    core.paintRoomsDynamic();
    core.paintTray();
    core.paintChips();
  },
  mergeEntities: () => events.push({ type: "mergeEntities" }),
  setDay: (d) => { core.day = d; events.push({ type: "setDay", day: d }); },
  paintLamps: () => events.push({ type: "paintLamps" }),
  paintRoomsDynamic: () => events.push({ type: "paintRoomsDynamic" }),
  paintTray: () => events.push({ type: "paintTray" }),
  paintChips: () => events.push({ type: "paintChips" }),
  L: { rooms: [], lights: [] },
};

function makeHeaders(map) {
  return { get: (k) => map[k] || map[k.toLowerCase()] || null };
}

(async () => {
  // 1. Initial connect caches etag-1
  fetchHandler = () => ({
    ok: true,
    status: 200,
    headers: makeHeaders({ ETag: '"etag-1"' }),
    json: async () => [
      { entity_id: "light.kitchen_ki1", state: "off", attributes: {} },
      { entity_id: "sun.sun", state: "above_horizon", attributes: {} },
    ],
  });
  const bridge = new RestBridge(core);
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));
  assert.strictEqual(bridge._etag, '"etag-1"');
  events.length = 0;

  // 2. Single-entity refresh fails with HTTP 502; fallback fetches /api/states?scope=map without If-None-Match
  fetchHandler = (url, opts) => {
    if (url.endsWith("/api/states/light.kitchen_ki1")) {
      return {
        ok: false,
        status: 502,
        headers: makeHeaders({}),
        json: async () => ({ err: "bad gateway", upstream_status: 502 }),
      };
    }
    assert.strictEqual(url, "http://127.0.0.1:8400/ham/api/states?scope=map");
    assert.strictEqual(opts.headers["If-None-Match"], undefined, "Fallback fetchStates(false) must omit If-None-Match");
    return {
      ok: true,
      status: 200,
      headers: makeHeaders({ ETag: '"etag-fallback"' }),
      json: async () => [
        { entity_id: "light.kitchen_ki1", state: "on", attributes: { brightness: 180 } },
        { entity_id: "light.new_lamp", state: "on", attributes: { friendly_name: "New Lamp" } },
        { entity_id: "sun.sun", state: "below_horizon", attributes: {} },
      ],
    };
  };

  await bridge.refresh("light.kitchen_ki1");
  assert.strictEqual(bridge._etag, '"etag-fallback"', "Fallback must capture response ETag");
  assert.strictEqual(core.states["light.kitchen_ki1"].state, "on");
  assert.strictEqual(core.states["light.new_lamp"].state, "on");
  assert.strictEqual(core.day, false, "setStates() must update sun.sun day/night state");
  assert.deepStrictEqual(
    events.map((e) => e.type),
    ["setStates", "mergeEntities", "setDay", "paintLamps", "paintRoomsDynamic", "paintTray", "paintChips"],
    "Fallback must invoke core.setStates(map) so all state pipelines run"
  );

  // 3. Subsequent idle poll uses the fallback ETag
  fetchHandler = (url, opts) => {
    assert.strictEqual(opts.headers["If-None-Match"], '"etag-fallback"');
    return {
      ok: false,
      status: 304,
      headers: makeHeaders({ ETag: '"etag-fallback"' }),
    };
  };
  await bridge.poll();
  assert.strictEqual(bridge._etag, '"etag-fallback"');
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
        proc = subprocess.run(
            [node, "-e", js_test, os.path.join(DECK_DIR, "amap_es56.js")],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, f"502 refresh fallback test failed:\n{proc.stdout}\n{proc.stderr}")

    def test_rest_bridge_ws_etag_invalidation_and_inflight_poll_race(self):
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
  amap_origin: "http://127.0.0.1:8123",
  hassTokens: JSON.stringify({ access_token: "direct-tok" }),
};
const localStorage = {
  getItem: (k) => (Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null),
  setItem: (k, v) => { store[k] = String(v); },
  removeItem: (k) => { delete store[k]; },
};
const doc = { hidden: false, addEventListener: () => {} };

let lastWs = null;
class FakeWebSocket {
  constructor(url) {
    this.url = url;
    this.readyState = 1;
    this.sent = [];
    lastWs = this;
  }
  send(msg) {
    this.sent.push(msg);
  }
}

const fetchCalls = [];
let fetchHandler = null;
const fetch = (url, opts) => {
  fetchCalls.push({ url, opts });
  return Promise.resolve(fetchHandler(url, opts));
};

const sandbox = {
  localStorage,
  document: doc,
  location: { origin: "http://127.0.0.1:8400", search: "?kiosk=1" },
  URLSearchParams,
  fetch,
  WebSocket: FakeWebSocket,
  setTimeout: () => 1,
  clearTimeout: () => {},
  module: { exports: null },
};

vm.runInNewContext(restBridgeCode, sandbox);
const RestBridge = sandbox.module.exports;

const setStatesCalls = [];
const paintEntityCalls = [];
const core = {
  states: {},
  setBridge: () => {},
  setConn: () => {},
  setStates: (m) => {
    core.states = m;
    setStatesCalls.push(m);
  },
  paintEntity: (eid) => paintEntityCalls.push(eid),
  paintChips: () => {},
  setDay: () => {},
  L: { rooms: [], lights: [] },
  paint: () => {},
  toast: () => {},
};

function makeHeaders(map) {
  return { get: (k) => map[k] || map[k.toLowerCase()] || null };
}

(async () => {
  const stateA = [{ entity_id: "light.kitchen_ki1", state: "off", attributes: {} }];

  // 1. Direct-mode connect caches etag-A and opens WebSocket
  fetchHandler = () => ({
    ok: true,
    status: 200,
    headers: makeHeaders({ ETag: '"etag-A"' }),
    json: async () => stateA,
  });
  const bridge = new RestBridge(core);
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));
  assert.strictEqual(bridge._etag, '"etag-A"');
  assert.ok(lastWs, "Direct mode must open WebSocket");

  // 2. WebSocket state_changed updates core.states and resets _etag to null
  lastWs.onmessage({
    data: JSON.stringify({
      type: "event",
      event: {
        new_state: { entity_id: "light.kitchen_ki1", state: "on", attributes: { brightness: 255 } },
      },
    }),
  });
  assert.strictEqual(core.states["light.kitchen_ki1"].state, "on");
  assert.strictEqual(bridge._etag, null, "WebSocket state_changed must clear _etag");
  assert.deepStrictEqual(paintEntityCalls, ["light.kitchen_ki1"]);

  // 3. Subsequent poll omits If-None-Match and reconciles missed revert back to state A
  fetchHandler = (url, opts) => {
    assert.strictEqual(opts.headers["If-None-Match"], undefined, "Poll after WS event must omit If-None-Match");
    return {
      ok: true,
      status: 200,
      headers: makeHeaders({ ETag: '"etag-A"' }),
      json: async () => stateA,
    };
  };
  await bridge.poll();
  assert.strictEqual(core.states["light.kitchen_ki1"].state, "off");
  assert.strictEqual(bridge._etag, '"etag-A"');
  assert.strictEqual(setStatesCalls.length, 2);

  // 4. In-flight poll returning 304 after refresh(eid) must NOT re-pin stale ETag
  let resolveInflight304 = null;
  fetchHandler = (url, opts) => {
    if (url.endsWith("/api/states/light.kitchen_ki1")) {
      return {
        ok: true,
        status: 200,
        headers: makeHeaders({}),
        json: async () => ({ entity_id: "light.kitchen_ki1", state: "on", attributes: { brightness: 150 } }),
      };
    }
    assert.strictEqual(opts.headers["If-None-Match"], '"etag-A"');
    return new Promise((resolve) => {
      resolveInflight304 = () => resolve({
        ok: false,
        status: 304,
        headers: makeHeaders({ ETag: '"etag-A"' }),
      });
    });
  };
  const pollPromise304 = bridge.poll();
  await bridge.refresh("light.kitchen_ki1");
  assert.strictEqual(core.states["light.kitchen_ki1"].state, "on");
  assert.strictEqual(bridge._etag, null);
  resolveInflight304();
  await pollPromise304;
  assert.strictEqual(bridge._etag, null, "In-flight 304 poll must not re-pin pre-mutation ETag");
  assert.strictEqual(core.states["light.kitchen_ki1"].state, "on");

  // Next poll omits If-None-Match and reconciles
  fetchHandler = (url, opts) => {
    assert.strictEqual(opts.headers["If-None-Match"], undefined);
    return {
      ok: true,
      status: 200,
      headers: makeHeaders({ ETag: '"etag-A"' }),
      json: async () => stateA,
    };
  };
  await bridge.poll();
  assert.strictEqual(core.states["light.kitchen_ki1"].state, "off");
  assert.strictEqual(bridge._etag, '"etag-A"');

  // 5. In-flight poll returning 200 after WS event must NOT re-pin older ETag or overwrite newer WS state
  let resolveInflight200 = null;
  fetchHandler = () => new Promise((resolve) => {
    resolveInflight200 = () => resolve({
      ok: true,
      status: 200,
      headers: makeHeaders({ ETag: '"etag-old"' }),
      json: async () => stateA,
    });
  });
  const pollPromise200 = bridge.poll();
  lastWs.onmessage({
    data: JSON.stringify({
      type: "event",
      event: {
        new_state: { entity_id: "light.kitchen_ki1", state: "on", attributes: { brightness: 220 } },
      },
    }),
  });
  assert.strictEqual(bridge._etag, null);
  resolveInflight200();
  await pollPromise200;
  assert.strictEqual(bridge._etag, null, "In-flight 200 poll must not re-pin pre-mutation ETag");
  assert.strictEqual(core.states["light.kitchen_ki1"].state, "on", "In-flight 200 poll must not clobber newer WS state");
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
        proc = subprocess.run(
            [node, "-e", js_test, os.path.join(DECK_DIR, "amap_es56.js")],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, f"WS ETag invalidation / in-flight race test failed:\n{proc.stdout}\n{proc.stderr}")

    def test_rest_bridge_overlapping_200_poll_merges_non_mutated_entities(self):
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

// Verify added/modified RestBridge helpers use strict Chrome 56 ES5 syntax
const invStart = restBridgeCode.indexOf("_invalidateEtag(");
const fetchStart = restBridgeCode.indexOf("fetchStates(");
const pollStart = restBridgeCode.indexOf("  poll() {");
const svcStart = restBridgeCode.indexOf("  callService(");
assert(invStart > 0 && fetchStart > invStart && pollStart > 0 && svcStart > pollStart);
const es5Blocks = [
  restBridgeCode.slice(invStart, fetchStart),
  restBridgeCode.slice(pollStart, svcStart),
];
for (const block of es5Blocks) {
  assert(!/\b(let|const)\b/.test(block), "RestBridge helpers must not use let/const");
  assert(!/=>/.test(block), "RestBridge helpers must not use arrow functions");
  assert(!block.includes("`"), "RestBridge helpers must not use template literals");
  assert(!block.includes("..."), "RestBridge helpers must not use spread");
  assert(!block.includes("?."), "RestBridge helpers must not use optional chaining");
  assert(!block.includes("??"), "RestBridge helpers must not use nullish coalescing");
  assert(!block.includes(".finally("), "RestBridge helpers must not use .finally()");
}

const store = {
  amap_origin: "http://127.0.0.1:8123",
  hassTokens: JSON.stringify({ access_token: "direct-tok" }),
};
const localStorage = {
  getItem: (k) => (Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null),
  setItem: (k, v) => { store[k] = String(v); },
  removeItem: (k) => { delete store[k]; },
};
const doc = { hidden: false, addEventListener: () => {} };

let lastWs = null;
class FakeWebSocket {
  constructor(url) {
    this.url = url;
    this.readyState = 1;
    this.sent = [];
    lastWs = this;
  }
  send(msg) {
    this.sent.push(msg);
  }
}

let fetchHandler = null;
const fetch = (url, opts) => Promise.resolve(fetchHandler(url, opts));

const sandbox = {
  localStorage,
  document: doc,
  location: { origin: "http://127.0.0.1:8400", search: "?kiosk=1" },
  URLSearchParams,
  fetch,
  WebSocket: FakeWebSocket,
  setTimeout: () => 1,
  clearTimeout: () => {},
  module: { exports: null },
};

vm.runInNewContext(restBridgeCode, sandbox);
const RestBridge = sandbox.module.exports;

const core = {
  states: {},
  setBridge: () => {},
  setConn: () => {},
  setStates: (m) => { core.states = m; },
  paintEntity: () => {},
  paintChips: () => {},
  setDay: () => {},
  L: { rooms: [], lights: [] },
  paint: () => {},
  toast: () => {},
};

function makeHeaders(map) {
  return { get: (k) => map[k] || map[k.toLowerCase()] || null };
}

(async () => {
  // 1. Initial connect populates states and caches etag-1
  fetchHandler = () => ({
    ok: true,
    status: 200,
    headers: makeHeaders({ ETag: '"etag-1"' }),
    json: async () => [
      { entity_id: "light.kitchen_ki1", state: "off", attributes: {} },
      { entity_id: "light.bedroom_be1", state: "off", attributes: {} },
      { entity_id: "weather.home", state: "cloudy", attributes: { temperature: 68 } },
    ],
  });
  const bridge = new RestBridge(core);
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));
  assert.strictEqual(bridge._etag, '"etag-1"');
  assert.ok(lastWs, "Direct mode must open WebSocket");

  // 2. Overlapping refresh(eid) during in-flight HTTP 200 poll preserves mutated entity,
  //    clears _etag, and applies unrelated entities (weather.home, light.bedroom_be1)
  let resolvePoll1 = null;
  fetchHandler = (url) => {
    if (url.endsWith("/api/states/light.kitchen_ki1")) {
      return {
        ok: true,
        status: 200,
        headers: makeHeaders({}),
        json: async () => ({
          entity_id: "light.kitchen_ki1",
          state: "on",
          attributes: { brightness: 150 },
        }),
      };
    }
    return new Promise((resolve) => {
      resolvePoll1 = () => resolve({
        ok: true,
        status: 200,
        headers: makeHeaders({ ETag: '"etag-2"' }),
        json: async () => [
          { entity_id: "light.kitchen_ki1", state: "off", attributes: {} },
          { entity_id: "light.bedroom_be1", state: "on", attributes: { brightness: 200 } },
          { entity_id: "weather.home", state: "sunny", attributes: { temperature: 74 } },
        ],
      });
    });
  };

  const poll1 = bridge.poll();
  await bridge.refresh("light.kitchen_ki1");
  assert.strictEqual(bridge._etag, null);
  assert.strictEqual(core.states["light.kitchen_ki1"].state, "on");

  resolvePoll1();
  await poll1;
  assert.strictEqual(bridge._etag, null, "Overlapping 200 poll must not re-pin pre-mutation ETag");
  assert.strictEqual(core.states["light.kitchen_ki1"].state, "on", "Mutated entity must be preserved");
  assert.strictEqual(core.states["light.kitchen_ki1"].attributes.brightness, 150);
  assert.strictEqual(core.states["light.bedroom_be1"].state, "on", "Unrelated light must update from 200 poll");
  assert.strictEqual(core.states["light.bedroom_be1"].attributes.brightness, 200);
  assert.strictEqual(core.states["weather.home"].state, "sunny", "Unrelated weather must update from 200 poll");
  assert.strictEqual(core.states["weather.home"].attributes.temperature, 74);

  // Clean follow-up poll omits If-None-Match, reconciles, and clears _entityGen
  fetchHandler = (url, opts) => {
    assert.strictEqual(opts.headers["If-None-Match"], undefined);
    return {
      ok: true,
      status: 200,
      headers: makeHeaders({ ETag: '"etag-2b"' }),
      json: async () => [
        { entity_id: "light.kitchen_ki1", state: "off", attributes: {} },
        { entity_id: "light.bedroom_be1", state: "on", attributes: { brightness: 200 } },
        { entity_id: "weather.home", state: "sunny", attributes: { temperature: 74 } },
      ],
    };
  };
  await bridge.poll();
  assert.strictEqual(bridge._etag, '"etag-2b"');
  assert.strictEqual(core.states["light.kitchen_ki1"].state, "off");
  assert.strictEqual(Object.keys(bridge._entityGen).length, 0, "Clean poll must clear _entityGen");

  // 3. Overlapping WebSocket state_changed during in-flight HTTP 200 poll preserves WS entities
  //    (including an entity absent from the server 200 array) while updating unrelated entities
  let resolvePoll2 = null;
  fetchHandler = () => new Promise((resolve) => {
    resolvePoll2 = () => resolve({
      ok: true,
      status: 200,
      headers: makeHeaders({ ETag: '"etag-3"' }),
      json: async () => [
        { entity_id: "light.kitchen_ki1", state: "off", attributes: {} },
        { entity_id: "light.bedroom_be1", state: "off", attributes: {} },
        { entity_id: "weather.home", state: "rainy", attributes: { temperature: 62 } },
      ],
    });
  });

  const poll2 = bridge.poll();
  lastWs.onmessage({
    data: JSON.stringify({
      type: "event",
      event: {
        new_state: { entity_id: "light.kitchen_ki1", state: "on", attributes: { brightness: 220 } },
      },
    }),
  });
  lastWs.onmessage({
    data: JSON.stringify({
      type: "event",
      event: {
        new_state: { entity_id: "light.hallway_h1", state: "on", attributes: { brightness: 100 } },
      },
    }),
  });
  assert.strictEqual(bridge._etag, null);

  resolvePoll2();
  await poll2;
  assert.strictEqual(bridge._etag, null, "Overlapping 200 poll after WS must keep _etag null");
  assert.strictEqual(core.states["light.kitchen_ki1"].state, "on", "WS-mutated entity must be preserved");
  assert.strictEqual(core.states["light.hallway_h1"].state, "on", "WS-mutated entity absent from 200 array must be appended");
  assert.strictEqual(core.states["light.bedroom_be1"].state, "off", "Unrelated light must update from 200 poll");
  assert.strictEqual(core.states["weather.home"].state, "rainy", "Unrelated weather must update from 200 poll");
  assert.strictEqual(core.states["weather.home"].attributes.temperature, 62);

  // 4. Overlapping refresh(eid) catch fallback triggers global invalidation so older poll discards its snapshot
  let resolvePoll3 = null;
  let statesCallNum = 0;
  fetchHandler = (url) => {
    if (url.endsWith("/api/states/light.kitchen_ki1")) {
      return {
        ok: false,
        status: 502,
        headers: makeHeaders({}),
        json: async () => ({ err: "bad gateway", upstream_status: 502 }),
      };
    }
    statesCallNum += 1;
    if (statesCallNum === 1) {
      return new Promise((resolve) => {
        resolvePoll3 = () => resolve({
          ok: true,
          status: 200,
          headers: makeHeaders({ ETag: '"etag-stale-poll"' }),
          json: async () => [
            { entity_id: "light.kitchen_ki1", state: "off", attributes: {} },
            { entity_id: "weather.home", state: "stale_old", attributes: { temperature: 50 } },
          ],
        });
      });
    }
    return {
      ok: true,
      status: 200,
      headers: makeHeaders({ ETag: '"etag-fallback"' }),
      json: async () => [
        { entity_id: "light.kitchen_ki1", state: "on", attributes: { brightness: 180 } },
        { entity_id: "weather.home", state: "fresh_fallback", attributes: { temperature: 71 } },
      ],
    };
  };

  const poll3 = bridge.poll();
  await bridge.refresh("light.kitchen_ki1");
  assert.strictEqual(core.states["weather.home"].state, "fresh_fallback");
  resolvePoll3();
  await poll3;
  assert.strictEqual(bridge._etag, null, "Older poll finishing after global fallback must keep _etag null");
  assert.strictEqual(core.states["weather.home"].state, "fresh_fallback", "Older poll must discard snapshot when _globalGen > pollGen");
  assert.strictEqual(core.states["light.kitchen_ki1"].state, "on");
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
        proc = subprocess.run(
            [node, "-e", js_test, os.path.join(DECK_DIR, "amap_es56.js")],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, f"Overlapping 200 poll per-entity merge test failed:\n{proc.stdout}\n{proc.stderr}")

    def test_map_core_diffing_and_static_svg_layers_in_chromium(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("playwright not available")

        amap_path = os.path.join(DECK_DIR, "amap_es56.js")
        with open(amap_path, "r", encoding="utf-8") as f:
            amap_src = f.read()

        # Convert synthetic fixture to dict keyed by entity_id
        s1_list = build_synthetic_ha_states(living_lr1_on=True, living_lr1_bri=204, weather_temp=72)
        s1_map = {x["entity_id"]: x for x in s1_list}

        s2_list = build_synthetic_ha_states(living_lr1_on=False, living_lr1_bri=204, weather_temp=72)
        s2_map = {x["entity_id"]: x for x in s2_list}

        s3_list = build_synthetic_ha_states(living_lr1_on=False, living_lr1_bri=204, weather_temp=68)
        s3_map = {x["entity_id"]: x for x in s3_list}

        with sync_playwright() as p:
            browser = p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 800})
                page.route(
                    "http://127.0.0.1/test-map",
                    lambda route: route.fulfill(
                        status=200,
                        content_type="text/html",
                        body='<!doctype html><html><body><div id="test-root" style="position:fixed;inset:0"></div></body></html>',
                    ),
                )
                page.goto("http://127.0.0.1/test-map")
                # Inject amap_es56.js without #amap-root so standalone() does not auto-boot RestBridge
                page.add_script_tag(content=amap_src + "\nwindow.__MapCore = MapCore;")

                result = page.evaluate(
                    """async ([s1, s2, s3]) => {
                      const root = document.getElementById("test-root");
                      const core = new window.__MapCore(root, { kiosk: false });
                      core.setStates(s1);

                      // Snapshot references to static elements
                      const furnFirst = core.gFurn.firstChild;
                      const doorsFirst = core.gDoors.firstChild;
                      const sceneFirst = core.el("#sceneBtns").firstChild;
                      const clipIds = Array.from(core.gDefs.querySelectorAll("clipPath")).map(n => n.id);
                      const clipFirst = core.gDefs.querySelector("clipPath");
                      const roomPoly = core.gRooms.querySelector('polygon.room[data-room="living_room"]');

                      // Helper to count DOM mutations on key containers
                      function measure(fn) {
                        const counts = { svg: 0, furn: 0, doors: 0, scenes: 0, clips: 0, tray: 0, chips: 0 };
                        const obs = [];
                        function watch(el, key, opts) {
                          const mo = new MutationObserver((recs) => { counts[key] += recs.length; });
                          mo.observe(el, opts || { childList: true, subtree: true, attributes: true, characterData: true });
                          obs.push(mo);
                        }
                        watch(core.svg, "svg");
                        watch(core.gFurn, "furn");
                        watch(core.gDoors, "doors");
                        watch(core.el("#sceneBtns"), "scenes");
                        watch(core.gDefs, "clips", { childList: true });
                        watch(core.el("#tray"), "tray");
                        watch(core.el("#chips"), "chips");
                        fn();
                        obs.forEach((mo) => {
                          const recs = mo.takeRecords();
                          // Flush synchronous records
                        });
                        // Disconnect after flushing via a microtask-safe direct takeRecords
                        return counts;
                      }

                      // Better synchronous mutation recorder:
                      function runObserved(fn) {
                        const counts = { svg: 0, furn: 0, doors: 0, scenes: 0, defsClips: 0, tray: 0, chips: 0 };
                        const watchers = [
                          [core.svg, "svg", { childList: true, subtree: true, attributes: true, characterData: true }],
                          [core.gFurn, "furn", { childList: true, subtree: true, attributes: true }],
                          [core.gDoors, "doors", { childList: true, subtree: true, attributes: true }],
                          [core.el("#sceneBtns"), "scenes", { childList: true, subtree: true, attributes: true }],
                          [core.gDefs, "defsClips", { childList: true }],
                          [core.el("#tray"), "tray", { childList: true, subtree: true, attributes: true }],
                          [core.el("#chips"), "chips", { childList: true, subtree: true, attributes: true }],
                        ].map(([el, key, opts]) => {
                          const mo = new MutationObserver(() => {});
                          mo.observe(el, opts);
                          return { mo, key };
                        });
                        fn();
                        for (const w of watchers) {
                          const recs = w.mo.takeRecords();
                          if (w.key === "defsClips") {
                            for (const r of recs) {
                              for (const n of Array.from(r.addedNodes).concat(Array.from(r.removedNodes))) {
                                if (n.id && n.id.startsWith("clip-")) counts.defsClips++;
                              }
                            }
                          } else {
                            counts[w.key] += recs.length;
                          }
                          w.mo.disconnect();
                        }
                        return counts;
                      }

                      // 1. Unchanged setStates() -> zero mutations everywhere
                      const unchanged = runObserved(() => core.setStates(JSON.parse(JSON.stringify(s1))));

                      // 2. Single light change -> updates lamps/roomstat/tray/chips, zero static rebuilds
                      const singleLight = runObserved(() => core.setStates(s2));
                      const staticPreserved = {
                        furnSame: core.gFurn.firstChild === furnFirst,
                        doorsSame: core.gDoors.firstChild === doorsFirst,
                        sceneSame: core.el("#sceneBtns").firstChild === sceneFirst,
                        clipSame: core.gDefs.querySelector("clipPath") === clipFirst,
                        roomPolySame: core.gRooms.querySelector('polygon.room[data-room="living_room"]') === roomPoly,
                        clipCount: core.gDefs.querySelectorAll("clipPath").length,
                      };

                      // 3. Weather-only change -> updates chips only, zero SVG or tray mutations
                      const weatherOnly = runObserved(() => core.setStates(s3));

                      // 4. Offline zero-mock toggle guard + edit mode + undo
                      const beforeToggle = core.isOn("light.living_room_lr1");
                      const toggleOkOffline = await core.toggle("light.living_room_lr1");
                      const afterToggle = core.isOn("light.living_room_lr1");
                      core.setEdit(true);
                      const editHasVtx = core.gEdit.querySelectorAll("rect.vtx").length > 0;
                      core.pushUndo();
                      const origRoomCount = core.L.rooms.length;
                      core.L.rooms.pop();
                      core.paint();
                      const afterPopCount = core.L.rooms.length;
                      core.undo();
                      const afterUndoCount = core.L.rooms.length;
                      core.setEdit(false);

                      return {
                        unchanged,
                        singleLight,
                        staticPreserved,
                        weatherOnly,
                        beforeToggle,
                        toggleOkOffline,
                        afterToggle,
                        editHasVtx,
                        origRoomCount,
                        afterPopCount,
                        afterUndoCount,
                      };
                    }""",
                    [s1_map, s2_map, s3_map],
                )

                # 1. Unchanged setStates: 0 mutations everywhere
                for k, v in result["unchanged"].items():
                    self.assertEqual(v, 0, f"Expected 0 mutations for {k} on unchanged setStates, got {v}")

                # 2. Single light change: dynamic updated, static untouched
                self.assertGreater(result["singleLight"]["svg"], 0)
                self.assertGreater(result["singleLight"]["tray"], 0)
                self.assertGreater(result["singleLight"]["chips"], 0)
                self.assertEqual(result["singleLight"]["furn"], 0)
                self.assertEqual(result["singleLight"]["doors"], 0)
                self.assertEqual(result["singleLight"]["scenes"], 0)
                self.assertEqual(result["singleLight"]["defsClips"], 0)
                self.assertTrue(result["staticPreserved"]["furnSame"])
                self.assertTrue(result["staticPreserved"]["doorsSame"])
                self.assertTrue(result["staticPreserved"]["sceneSame"])
                self.assertTrue(result["staticPreserved"]["clipSame"])
                self.assertTrue(result["staticPreserved"]["roomPolySame"])
                self.assertEqual(result["staticPreserved"]["clipCount"], 8)

                # 3. Weather-only change: chips updated, 0 SVG and 0 tray mutations
                self.assertEqual(result["weatherOnly"]["svg"], 0)
                self.assertEqual(result["weatherOnly"]["tray"], 0)
                self.assertGreater(result["weatherOnly"]["chips"], 0)

                # 4. Offline zero-mock toggle guard, edit mode, undo
                self.assertFalse(result["beforeToggle"])
                self.assertFalse(result["toggleOkOffline"])
                self.assertFalse(result["afterToggle"])
                self.assertTrue(result["editHasVtx"])
                self.assertEqual(result["afterPopCount"], result["origRoomCount"] - 1)
                self.assertEqual(result["afterUndoCount"], result["origRoomCount"])
            finally:
                browser.close()

    def test_paint_lamps_in_place_diffing_pulses_dragarc_and_edge_cases(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("playwright not available")

        amap_path = os.path.join(DECK_DIR, "amap_es56.js")
        with open(amap_path, "r", encoding="utf-8") as f:
            amap_src = f.read()

        s1_map = {x["entity_id"]: x for x in build_synthetic_ha_states(living_lr1_on=True, living_lr1_bri=204)}

        with sync_playwright() as p:
            browser = p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 800})
                page.route(
                    "http://127.0.0.1/test-lamps",
                    lambda route: route.fulfill(
                        status=200,
                        content_type="text/html",
                        body='<!doctype html><html><body><div id="test-root" style="position:fixed;inset:0"></div></body></html>',
                    ),
                )
                page.goto("http://127.0.0.1/test-lamps")
                page.add_script_tag(content=amap_src + "\nwindow.__MapCore = MapCore;")

                res = page.evaluate(
                    """async (s1) => {
                      const root = document.getElementById("test-root");
                      const core = new window.__MapCore(root, { kiosk: false });
                      core.setStates(s1);

                      // Wait for any initial on-transition pulses to finish cleaning up
                      await new Promise((r) => setTimeout(r, 650));

                      const lr1Id = "light.living_room_lr1";
                      const ki1Id = "light.kitchen_ki1";
                      const lr1Group = core.gLamps.querySelector(`[data-light="${lr1Id}"]`);
                      const ki1Group = core.gLamps.querySelector(`[data-light="${ki1Id}"]`);
                      const lr1Grad = core.gDefs.querySelector(`[id="glow-${lr1Id}"]`);

                      const origCreateNS = document.createElementNS.bind(document);
                      let svgCreated = 0;
                      document.createElementNS = function(ns, tag) {
                        const el = origCreateNS(ns, tag);
                        if (ns === "http://www.w3.org/2000/svg") svgCreated++;
                        return el;
                      };

                      function countDetachments(fn) {
                        let detachedLamps = 0;
                        const mo = new MutationObserver(() => {});
                        mo.observe(core.gLamps, { childList: true });
                        svgCreated = 0;
                        fn();
                        const recs = mo.takeRecords();
                        mo.disconnect();
                        for (const r of recs) {
                          for (const n of Array.from(r.removedNodes)) {
                            if (n.tagName === "g" && n.classList && n.classList.contains("lamp")) {
                              detachedLamps++;
                            }
                          }
                        }
                        return { detachedLamps, svgCreated };
                      }

                      // 1. paintEntity brightness change -> 0 SVG created, 0 g.lamp detached
                      core.states[lr1Id].attributes.brightness = 128;
                      const paintEntityStats = countDetachments(() => core.paintEntity(lr1Id));
                      const lr1SameAfterPaintEntity = core.gLamps.querySelector(`[data-light="${lr1Id}"]`) === lr1Group;
                      const lr1GradSame = core.gDefs.querySelector(`[id="glow-${lr1Id}"]`) === lr1Grad;
                      const lr1LabelAfterBri = lr1Group.querySelector("text.lbl").textContent;

                      // 2. openLightSheet / closeSheet -> 0 SVG created, 0 g.lamp detached, .sel toggled
                      const openSheetStats = countDetachments(() => core.openLightSheet(lr1Id));
                      const hasSelWhenOpen = lr1Group.classList.contains("sel");
                      const closeSheetStats = countDetachments(() => core.closeSheet());
                      const hasSelWhenClosed = lr1Group.classList.contains("sel");

                      // 3. Edit-mode drag frames -> 0 SVG created, 0 g.lamp detached, clip-path removed outside rooms
                      const lr1Light = core.L.lights.find((x) => x.e === lr1Id);
                      const origX = lr1Light.x, origY = lr1Light.y;
                      const hadClipInside = core._lampEls[lr1Id].haloOuter.getAttribute("clip-path");
                      const dragInsideStats = countDetachments(() => {
                        lr1Light.x = origX + 25;
                        lr1Light.y = origY + 25;
                        core.paintLamps();
                      });
                      const dragOutsideStats = countDetachments(() => {
                        lr1Light.x = -50;
                        lr1Light.y = -50;
                        core.paintLamps();
                      });
                      const clipOutside = core._lampEls[lr1Id].haloOuter.getAttribute("clip-path");
                      // Restore position
                      lr1Light.x = origX;
                      lr1Light.y = origY;
                      core.paintLamps();
                      const clipRestored = core._lampEls[lr1Id].haloOuter.getAttribute("clip-path");

                      // 4. SMIL pulse survival across unrelated paintEntity and automatic cleanup after 600ms
                      core.states[lr1Id].state = "off";
                      core.paintEntity(lr1Id);
                      const pulseEl = core.gHalo.querySelector("circle.pulse");
                      const pulseConnectedBeforeUnrelated = !!(pulseEl && pulseEl.isConnected);
                      core.states[ki1Id].attributes.brightness = 150;
                      core.paintEntity(ki1Id);
                      const pulseConnectedAfterUnrelated = !!(pulseEl && pulseEl.isConnected);
                      await new Promise((r) => setTimeout(r, 650));
                      const pulseConnectedAfterTimer = !!(pulseEl && pulseEl.isConnected);
                      const remainingPulses = core.gHalo.querySelectorAll("circle.pulse").length;

                      // 5. .dragarc created by setRing and removed by endRing without detaching g.lamp
                      core.startRing(ki1Id);
                      core.setRing(ki1Id, 60);
                      const dragArcCountDuring = core.gLamps.querySelectorAll(".dragarc").length;
                      const endRingStats = countDetachments(() => core.endRing(ki1Id));
                      const dragArcCountAfter = core.gLamps.querySelectorAll(".dragarc").length;
                      const ki1SameAfterEndRing = core.gLamps.querySelector(`[data-light="${ki1Id}"]`) === ki1Group;

                      // 6. l.kind change between spot and linear replaces halo shapes cleanly
                      const origKind = lr1Light.kind;
                      const haloTagBefore = core._lampEls[lr1Id].haloOuter.tagName.toLowerCase();
                      lr1Light.kind = "linear";
                      core.paintLamps();
                      const haloTagLinear = core._lampEls[lr1Id].haloOuter.tagName.toLowerCase();
                      const haloCountAfterLinear = core.gHalo.querySelectorAll(".halo").length;
                      lr1Light.kind = origKind;
                      core.paintLamps();
                      const haloTagRestored = core._lampEls[lr1Id].haloOuter.tagName.toLowerCase();
                      const haloCountAfterRestore = core.gHalo.querySelectorAll(".halo").length;

                      // 7. Non-element children in gDefs must never cause TypeError
                      const commentNode = document.createComment("defs-comment");
                      const textNode = document.createTextNode("   ");
                      core.gDefs.appendChild(commentNode);
                      core.gDefs.appendChild(textNode);
                      let defsError = null;
                      try {
                        core.paintLamps();
                      } catch (err) {
                        defsError = String(err);
                      }
                      const nonElemPreserved = commentNode.isConnected && textNode.isConnected;

                      // 8. Light removal and undo/layout reset reconcile SVG nodes and gradients
                      core.setEdit(true);
                      const origLightCount = core.L.lights.length;
                      core.pushUndo();
                      core.L.lights = core.L.lights.filter((x) => x.e !== ki1Id);
                      core.paintLamps();
                      const removedLampPresent = !!core.gLamps.querySelector(`[data-light="${ki1Id}"]`);
                      const removedGradPresent = !!core.gDefs.querySelector(`[id="glow-${ki1Id}"]`);
                      const removedCachePresent = Object.prototype.hasOwnProperty.call(core._lampEls, ki1Id);
                      const haloCountAfterRemove = core.gHalo.querySelectorAll(".halo").length;
                      core.undo();
                      const restoredLampPresent = !!core.gLamps.querySelector(`[data-light="${ki1Id}"]`);
                      const restoredGradPresent = !!core.gDefs.querySelector(`[id="glow-${ki1Id}"]`);
                      const restoredLightCount = core.L.lights.length;
                      core.setEdit(false);

                      return {
                        paintEntityStats,
                        lr1SameAfterPaintEntity,
                        lr1GradSame,
                        lr1LabelAfterBri,
                        openSheetStats,
                        hasSelWhenOpen,
                        closeSheetStats,
                        hasSelWhenClosed,
                        hadClipInside,
                        dragInsideStats,
                        dragOutsideStats,
                        clipOutside,
                        clipRestored,
                        pulseConnectedBeforeUnrelated,
                        pulseConnectedAfterUnrelated,
                        pulseConnectedAfterTimer,
                        remainingPulses,
                        dragArcCountDuring,
                        endRingStats,
                        dragArcCountAfter,
                        ki1SameAfterEndRing,
                        haloTagBefore,
                        haloTagLinear,
                        haloCountAfterLinear,
                        haloTagRestored,
                        haloCountAfterRestore,
                        defsError,
                        nonElemPreserved,
                        origLightCount,
                        removedLampPresent,
                        removedGradPresent,
                        removedCachePresent,
                        haloCountAfterRemove,
                        restoredLampPresent,
                        restoredGradPresent,
                        restoredLightCount,
                      };
                    }""",
                    s1_map,
                )

                # 1. paintEntity
                self.assertEqual(res["paintEntityStats"]["detachedLamps"], 0)
                self.assertEqual(res["paintEntityStats"]["svgCreated"], 0)
                self.assertTrue(res["lr1SameAfterPaintEntity"])
                self.assertTrue(res["lr1GradSame"])
                self.assertIn("50%", res["lr1LabelAfterBri"])

                # 2. openLightSheet / closeSheet
                self.assertEqual(res["openSheetStats"]["detachedLamps"], 0)
                self.assertEqual(res["openSheetStats"]["svgCreated"], 0)
                self.assertTrue(res["hasSelWhenOpen"])
                self.assertEqual(res["closeSheetStats"]["detachedLamps"], 0)
                self.assertEqual(res["closeSheetStats"]["svgCreated"], 0)
                self.assertFalse(res["hasSelWhenClosed"])

                # 3. Edit-mode drag frames & clip-path outside rooms
                self.assertEqual(res["dragInsideStats"]["detachedLamps"], 0)
                self.assertEqual(res["dragInsideStats"]["svgCreated"], 0)
                self.assertEqual(res["dragOutsideStats"]["detachedLamps"], 0)
                self.assertEqual(res["dragOutsideStats"]["svgCreated"], 0)
                self.assertTrue(res["hadClipInside"] and res["hadClipInside"].startswith("url(#clip-"))
                self.assertIsNone(res["clipOutside"])
                self.assertEqual(res["clipRestored"], res["hadClipInside"])

                # 4. SMIL pulse survival and cleanup
                self.assertTrue(res["pulseConnectedBeforeUnrelated"])
                self.assertTrue(res["pulseConnectedAfterUnrelated"])
                self.assertFalse(res["pulseConnectedAfterTimer"])
                self.assertEqual(res["remainingPulses"], 0)

                # 5. .dragarc lifecycle
                self.assertEqual(res["dragArcCountDuring"], 1)
                self.assertEqual(res["endRingStats"]["detachedLamps"], 0)
                self.assertEqual(res["dragArcCountAfter"], 0)
                self.assertTrue(res["ki1SameAfterEndRing"])

                # 6. l.kind switch (spot <-> linear)
                self.assertEqual(res["haloTagBefore"], "circle")
                self.assertEqual(res["haloTagLinear"], "ellipse")
                self.assertEqual(res["haloTagRestored"], "circle")
                self.assertEqual(res["haloCountAfterLinear"], res["origLightCount"] * 2)
                self.assertEqual(res["haloCountAfterRestore"], res["origLightCount"] * 2)

                # 7. Non-element children in gDefs
                self.assertIsNone(res["defsError"])
                self.assertTrue(res["nonElemPreserved"])

                # 8. Light removal & undo
                self.assertFalse(res["removedLampPresent"])
                self.assertFalse(res["removedGradPresent"])
                self.assertFalse(res["removedCachePresent"])
                self.assertEqual(res["haloCountAfterRemove"], (res["origLightCount"] - 1) * 2)
                self.assertTrue(res["restoredLampPresent"])
                self.assertTrue(res["restoredGradPresent"])
                self.assertEqual(res["restoredLightCount"], res["origLightCount"])
            finally:
                browser.close()

    def test_paint_tray_and_chips_in_place_reconciliation(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("playwright not available")

        amap_path = os.path.join(DECK_DIR, "amap_es56.js")
        with open(amap_path, "r", encoding="utf-8") as f:
            amap_src = f.read()

        s1_map = {x["entity_id"]: x for x in build_synthetic_ha_states(living_lr1_on=True, living_lr1_bri=204, weather_temp=72)}
        s2_map = {x["entity_id"]: x for x in build_synthetic_ha_states(living_lr1_on=False, living_lr1_bri=204, weather_temp=72)}
        s3_map = {x["entity_id"]: x for x in build_synthetic_ha_states(living_lr1_on=True, living_lr1_bri=128, weather_temp=68)}

        with sync_playwright() as p:
            browser = p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
            try:
                # Use shorter viewport so #tray overflows and can scroll
                page = browser.new_page(viewport={"width": 1280, "height": 420})
                page.route(
                    "http://127.0.0.1/test-tray-chips",
                    lambda route: route.fulfill(
                        status=200,
                        content_type="text/html",
                        body='<!doctype html><html><body><div id="test-root" style="position:fixed;inset:0"></div></body></html>',
                    ),
                )
                page.goto("http://127.0.0.1/test-tray-chips")
                page.add_script_tag(content=amap_src + "\nwindow.__MapCore = MapCore;")

                res = page.evaluate(
                    """async ([s1, s2, s3]) => {
                      const root = document.getElementById("test-root");
                      const core = new window.__MapCore(root, { kiosk: false });
                      core.setStates(s1);

                      const tray = core.el("#tray");
                      const chips = core.el("#chips");
                      const lr1Id = "light.living_room_lr1";
                      const ki1Id = "light.kitchen_ki1";
                      const hallId = "light.hallway_hall";

                      // Ensure #tray overflows and set a non-zero scrollTop
                      const trayOverflow = tray.scrollHeight > tray.clientHeight;
                      tray.scrollTop = 120;
                      const initialScrollTop = tray.scrollTop;

                      // Snapshot initial #tray and #chips DOM node identities
                      const origTrayHeaders = Array.from(tray.querySelectorAll("h2"));
                      const origTrayItems = {};
                      tray.querySelectorAll(".item[data-light]").forEach((el) => {
                        origTrayItems[el.dataset.light] = el;
                      });
                      const origChips = Array.from(chips.children);
                      const clkSpan = origChips[0];
                      const weatherSpan = origChips[1];
                      const duskSpan = origChips[2];
                      const listSpan = origChips[3];
                      const homeSpan = origChips[4];
                      const lightsSpan = origChips[5];

                      function allTrayIdentitiesSame() {
                        const curHeaders = Array.from(tray.querySelectorAll("h2"));
                        if (curHeaders.length !== origTrayHeaders.length) return false;
                        for (let i = 0; i < origTrayHeaders.length; i++) {
                          if (curHeaders[i] !== origTrayHeaders[i]) return false;
                        }
                        for (const id of Object.keys(origTrayItems)) {
                          if (tray.querySelector(`.item[data-light="${id}"]`) !== origTrayItems[id]) return false;
                        }
                        return true;
                      }

                      function baseChipsIdentitiesSame() {
                        const cur = Array.from(chips.children);
                        return (
                          cur[0] === clkSpan &&
                          cur[1] === weatherSpan &&
                          cur[2] === duskSpan &&
                          cur[3] === listSpan &&
                          cur[4] === homeSpan &&
                          cur[5] === lightsSpan
                        );
                      }

                      // 1. Repeated setStates: off -> on(128) + weather change
                      core.setStates(s2);
                      const lr1Item = origTrayItems[lr1Id];
                      const afterOff = {
                        traySame: allTrayIdentitiesSame(),
                        chipsSame: baseChipsIdentitiesSame(),
                        scrollTop: tray.scrollTop,
                        hasLvl: !!lr1Item.querySelector(".lvl"),
                        subText: lr1Item.querySelector(".sub").textContent,
                        swOn: lr1Item.querySelector(".sw").classList.contains("on"),
                        livingHeader: origTrayHeaders[0].textContent,
                      };

                      core.setStates(s3);
                      const afterOnBri = {
                        traySame: allTrayIdentitiesSame(),
                        chipsSame: baseChipsIdentitiesSame(),
                        scrollTop: tray.scrollTop,
                        hasLvl: !!lr1Item.querySelector(".lvl"),
                        lvlWidth: lr1Item.querySelector(".lvl") ? lr1Item.querySelector(".lvl").style.width : null,
                        subText: lr1Item.querySelector(".sub").textContent,
                        swOn: lr1Item.querySelector(".sw").classList.contains("on"),
                        weatherText: weatherSpan.textContent,
                      };

                      // 2. Repeated _svc call keeps tray & chip identities and scrollTop
                      core.ha = {
                        connected: true,
                        callService: async () => {},
                        refresh: async (eid) => {
                          core.states[eid].attributes.brightness = 100;
                        },
                      };
                      const svcOk = await core._svc("turn_on", { entity_id: lr1Id, brightness: 100 });
                      const afterSvc = {
                        svcOk,
                        traySame: allTrayIdentitiesSame(),
                        chipsSame: baseChipsIdentitiesSame(),
                        scrollTop: tray.scrollTop,
                        subText: lr1Item.querySelector(".sub").textContent,
                      };

                      // 3. clock() skips redundant repaints within the same minute, updates in place on rollover
                      let paintChipsCalls = 0;
                      const origPaintChips = core.paintChips.bind(core);
                      core.paintChips = function() {
                        paintChipsCalls++;
                        return origPaintChips();
                      };
                      const moChips = new MutationObserver(() => {});
                      moChips.observe(chips, { childList: true, subtree: true, attributes: true, characterData: true });
                      core.clock();
                      core.clock();
                      const sameMinuteMutations = moChips.takeRecords().length;
                      const sameMinuteCalls = paintChipsCalls;

                      // Force minute rollover
                      const moWeather = new MutationObserver(() => {});
                      moWeather.observe(weatherSpan, { childList: true, subtree: true, attributes: true, characterData: true });
                      core.clockText = "99:99";
                      core.clock();
                      const rolloverCalls = paintChipsCalls;
                      const rolloverWeatherMutations = moWeather.takeRecords().length;
                      moChips.disconnect();
                      moWeather.disconnect();
                      core.paintChips = origPaintChips;
                      const afterClock = {
                        sameMinuteCalls,
                        sameMinuteMutations,
                        rolloverCalls,
                        rolloverWeatherMutations,
                        clkSame: chips.children[0] === clkSpan,
                        clkUpdated: clkSpan.textContent !== "99:99" && clkSpan.textContent.length > 0,
                        chipsSame: baseChipsIdentitiesSame(),
                        scrollTop: tray.scrollTop,
                      };

                      // 4. Unreachable warning toggle + connection warning toggle
                      const sUnreach = JSON.parse(JSON.stringify(s3));
                      sUnreach[ki1Id].state = "unavailable";
                      core.setStates(sUnreach);
                      const ki1Item = origTrayItems[ki1Id];
                      const warnChipsWhenUnreach = Array.from(chips.querySelectorAll("span.warn")).map((n) => n.textContent);
                      const unreachCheck = {
                        traySame: allTrayIdentitiesSame(),
                        baseChipsSame: baseChipsIdentitiesSame(),
                        scrollTop: tray.scrollTop,
                        ki1SubText: ki1Item.querySelector(".sub").textContent,
                        ki1SubColorSet: ki1Item.querySelector(".sub").style.color !== "",
                        ki1HasLvl: !!ki1Item.querySelector(".lvl"),
                        warnChipsWhenUnreach,
                      };

                      core.setConn("offline", true);
                      const warnChipsWithConn = Array.from(chips.querySelectorAll("span.warn")).map((n) => n.textContent);
                      const baseSameWithConn = baseChipsIdentitiesSame();
                      core.setConn("live", false);
                      const warnChipsAfterConnClear = Array.from(chips.querySelectorAll("span.warn")).map((n) => n.textContent);

                      // Recover kitchen light
                      core.setStates(s3);
                      const recoverCheck = {
                        traySame: allTrayIdentitiesSame(),
                        baseChipsSame: baseChipsIdentitiesSame(),
                        ki1SubText: ki1Item.querySelector(".sub").textContent,
                        ki1SubColorCleared: ki1Item.querySelector(".sub").style.color === "",
                        ki1HasLvl: !!ki1Item.querySelector(".lvl"),
                        warnCount: chips.querySelectorAll("span.warn").length,
                      };

                      // 5. Light regrouping (move Hall into Living Room) & room rename
                      const hallItem = origTrayItems[hallId];
                      const hallLight = core.L.lights.find((x) => x.e === hallId);
                      const lr1Light = core.L.lights.find((x) => x.e === lr1Id);
                      const origHallX = hallLight.x, origHallY = hallLight.y;
                      hallLight.x = lr1Light.x;
                      hallLight.y = lr1Light.y;
                      core.paintTray();
                      const headersAfterRegroup = Array.from(tray.querySelectorAll("h2")).map((h) => h.textContent);
                      const hallIdentityPreserved = tray.querySelector(`.item[data-light="${hallId}"]`) === hallItem;
                      const livingRoomObj = core.L.rooms.find((r) => r.id === "living_room");
                      const origLivingName = livingRoomObj.name;
                      livingRoomObj.name = "Lounge";
                      core.paintTray();
                      const headersAfterRename = Array.from(tray.querySelectorAll("h2")).map((h) => h.textContent);
                      const lr1IdentityAfterRename = tray.querySelector(`.item[data-light="${lr1Id}"]`) === lr1Item;
                      const orphanLivingHeaders = headersAfterRename.filter((t) => t.startsWith(origLivingName + " "));

                      // Restore hall position and room name
                      livingRoomObj.name = origLivingName;
                      hallLight.x = origHallX;
                      hallLight.y = origHallY;
                      core.paintTray();

                      // 6. Edit mode round trip resets live cache and restores live tray cleanly
                      core.setEdit(true);
                      const editState = {
                        title: core.el("#trayTitle").textContent,
                        hasAddRoom: !!tray.querySelector("#addRoom"),
                        cacheCleared: core._trayEls === null,
                      };
                      core.setEdit(false);
                      const postEditLr1 = tray.querySelector(`.item[data-light="${lr1Id}"]`);
                      core.paintTray();
                      const postEditState = {
                        title: core.el("#trayTitle").textContent,
                        hasAddRoom: !!tray.querySelector("#addRoom"),
                        hasInputs: tray.querySelectorAll("input").length > 0,
                        itemCount: tray.querySelectorAll(".item[data-light]").length,
                        postEditIdentityStable: tray.querySelector(`.item[data-light="${lr1Id}"]`) === postEditLr1,
                      };

                      return {
                        trayOverflow,
                        initialScrollTop,
                        afterOff,
                        afterOnBri,
                        afterSvc,
                        afterClock,
                        unreachCheck,
                        warnChipsWithConn,
                        baseSameWithConn,
                        warnChipsAfterConnClear,
                        recoverCheck,
                        headersAfterRegroup,
                        hallIdentityPreserved,
                        headersAfterRename,
                        lr1IdentityAfterRename,
                        orphanLivingHeaders,
                        editState,
                        postEditState,
                        expectedLightCount: core.L.lights.length,
                      };
                    }""",
                    [s1_map, s2_map, s3_map],
                )

                self.assertTrue(res["trayOverflow"], "Test setup requires scrollable #tray")
                self.assertGreater(res["initialScrollTop"], 0)

                # 1. setStates off -> on/bri
                self.assertTrue(res["afterOff"]["traySame"])
                self.assertTrue(res["afterOff"]["chipsSame"])
                self.assertEqual(res["afterOff"]["scrollTop"], res["initialScrollTop"])
                self.assertFalse(res["afterOff"]["hasLvl"])
                self.assertEqual(res["afterOff"]["subText"], "off")
                self.assertFalse(res["afterOff"]["swOn"])
                self.assertIn("2/4", res["afterOff"]["livingHeader"])

                self.assertTrue(res["afterOnBri"]["traySame"])
                self.assertTrue(res["afterOnBri"]["chipsSame"])
                self.assertEqual(res["afterOnBri"]["scrollTop"], res["initialScrollTop"])
                self.assertTrue(res["afterOnBri"]["hasLvl"])
                self.assertEqual(res["afterOnBri"]["lvlWidth"], "50%")
                self.assertEqual(res["afterOnBri"]["subText"], "50%")
                self.assertTrue(res["afterOnBri"]["swOn"])
                self.assertIn("68", res["afterOnBri"]["weatherText"])

                # 2. _svc
                self.assertTrue(res["afterSvc"]["svcOk"])
                self.assertTrue(res["afterSvc"]["traySame"])
                self.assertTrue(res["afterSvc"]["chipsSame"])
                self.assertEqual(res["afterSvc"]["scrollTop"], res["initialScrollTop"])
                self.assertEqual(res["afterSvc"]["subText"], "39%")

                # 3. clock
                self.assertEqual(res["afterClock"]["sameMinuteCalls"], 0)
                self.assertEqual(res["afterClock"]["sameMinuteMutations"], 0)
                self.assertEqual(res["afterClock"]["rolloverCalls"], 1)
                self.assertEqual(res["afterClock"]["rolloverWeatherMutations"], 0)
                self.assertTrue(res["afterClock"]["clkSame"])
                self.assertTrue(res["afterClock"]["clkUpdated"])
                self.assertTrue(res["afterClock"]["chipsSame"])
                self.assertEqual(res["afterClock"]["scrollTop"], res["initialScrollTop"])

                # 4. unreachable & connection warnings
                self.assertTrue(res["unreachCheck"]["traySame"])
                self.assertTrue(res["unreachCheck"]["baseChipsSame"])
                self.assertEqual(res["unreachCheck"]["scrollTop"], res["initialScrollTop"])
                self.assertEqual(res["unreachCheck"]["ki1SubText"], "no link")
                self.assertTrue(res["unreachCheck"]["ki1SubColorSet"])
                self.assertFalse(res["unreachCheck"]["ki1HasLvl"])
                self.assertEqual(res["unreachCheck"]["warnChipsWhenUnreach"], ["1 no link"])

                self.assertEqual(res["warnChipsWithConn"], ["1 no link", "offline"])
                self.assertTrue(res["baseSameWithConn"])
                self.assertEqual(res["warnChipsAfterConnClear"], ["1 no link"])

                self.assertTrue(res["recoverCheck"]["traySame"])
                self.assertTrue(res["recoverCheck"]["baseChipsSame"])
                self.assertEqual(res["recoverCheck"]["ki1SubText"], "86%")
                self.assertTrue(res["recoverCheck"]["ki1SubColorCleared"])
                self.assertTrue(res["recoverCheck"]["ki1HasLvl"])
                self.assertEqual(res["recoverCheck"]["warnCount"], 0)

                # 5. light regrouping & room rename
                self.assertTrue(res["hallIdentityPreserved"])
                self.assertFalse(any(h.startswith("Hallway ") for h in res["headersAfterRegroup"]))
                self.assertTrue(any("4/5" in h for h in res["headersAfterRegroup"]))
                self.assertTrue(res["lr1IdentityAfterRename"])
                self.assertEqual(res["orphanLivingHeaders"], [])
                self.assertTrue(any(h.startswith("Lounge ") for h in res["headersAfterRename"]))

                # 6. edit mode round trip
                self.assertEqual(res["editState"]["title"], "Rooms")
                self.assertTrue(res["editState"]["hasAddRoom"])
                self.assertTrue(res["editState"]["cacheCleared"])
                self.assertEqual(res["postEditState"]["title"], "Lights")
                self.assertFalse(res["postEditState"]["hasAddRoom"])
                self.assertFalse(res["postEditState"]["hasInputs"])
                self.assertEqual(res["postEditState"]["itemCount"], res["expectedLightCount"])
                self.assertTrue(res["postEditState"]["postEditIdentityStable"])
            finally:
                browser.close()

    def test_paint_chips_validates_weather_state_and_metrics_in_chromium(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("playwright not available")

        amap_path = os.path.join(DECK_DIR, "amap_es56.js")
        with open(amap_path, "r", encoding="utf-8") as f:
            amap_src = f.read()

        base_map = {x["entity_id"]: x for x in build_synthetic_ha_states()}

        with sync_playwright() as p:
            browser = p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 800})
                page.route(
                    "http://127.0.0.1/test-weather-chips",
                    lambda route: route.fulfill(
                        status=200,
                        content_type="text/html",
                        body='<!doctype html><html><body><div id="test-root" style="position:fixed;inset:0"></div></body></html>',
                    ),
                )
                page.goto("http://127.0.0.1/test-weather-chips")
                page.add_script_tag(content=amap_src + "\nwindow.__MapCore = MapCore;")

                res = page.evaluate(
                    """(baseStates) => {
                      const root = document.getElementById("test-root");
                      const core = new window.__MapCore(root, { kiosk: false });

                      function runCase(weatherObj) {
                        const st = JSON.parse(JSON.stringify(baseStates));
                        st["weather.home"] = weatherObj;
                        core.setStates(st);
                        const hasWeather = !!(core._chipEls && core._chipEls.weather);
                        const weatherText = hasWeather ? core._chipEls.weather.el.textContent : null;
                        const allChipsText = core.el("#chips").textContent;
                        return { hasWeather, weatherText, allChipsText };
                      }

                      const results = {
                        unknownNull: runCase({
                          entity_id: "weather.home",
                          state: "unknown",
                          attributes: { temperature: null, temperature_unit: "°F", humidity: null, wind_speed: null, wind_speed_unit: "mph" },
                        }),
                        unknownMissing: runCase({
                          entity_id: "weather.home",
                          state: "unknown",
                          attributes: { temperature_unit: "°F" },
                        }),
                        unavailable: runCase({
                          entity_id: "weather.home",
                          state: "unavailable",
                          attributes: { temperature: 72, temperature_unit: "°F" },
                        }),
                        emptyState: runCase({
                          entity_id: "weather.home",
                          state: "   ",
                          attributes: { temperature: 72, temperature_unit: "°F" },
                        }),
                        invalidMetrics: runCase({
                          entity_id: "weather.home",
                          state: "cloudy",
                          attributes: { temperature: null, temperature_unit: "°F", humidity: "", wind_speed: "bad", wind_speed_unit: "mph" },
                        }),
                        boolAndBlankMetrics: runCase({
                          entity_id: "weather.home",
                          state: "cloudy",
                          attributes: { temperature: true, temperature_unit: "°F", humidity: false, wind_speed: "   ", wind_speed_unit: "mph" },
                        }),
                        partialValid: runCase({
                          entity_id: "weather.home",
                          state: "cloudy",
                          attributes: { temperature: null, temperature_unit: "°F", humidity: 48, wind_speed: undefined, wind_speed_unit: "mph" },
                        }),
                        validZeros: runCase({
                          entity_id: "weather.home",
                          state: "clear",
                          attributes: { temperature: 0, temperature_unit: "°F", humidity: 0.0, wind_speed: 0, wind_speed_unit: "mph" },
                        }),
                        recovered: runCase({
                          entity_id: "weather.home",
                          state: "partlycloudy",
                          attributes: { temperature: 72, temperature_unit: "°F", humidity: 48, wind_speed: 6.4, wind_speed_unit: "mph" },
                        }),
                      };

                      // Direct non-finite JS values (e.g. from in-memory/WS mutation)
                      const stInf = JSON.parse(JSON.stringify(baseStates));
                      stInf["weather.home"] = {
                        entity_id: "weather.home",
                        state: "cloudy",
                        attributes: { temperature: NaN, temperature_unit: "°F", humidity: Infinity, wind_speed: -Infinity, wind_speed_unit: "mph" },
                      };
                      core.setStates(stInf);
                      results.nonFiniteJs = {
                        hasWeather: !!(core._chipEls && core._chipEls.weather),
                        weatherText: core._chipEls && core._chipEls.weather ? core._chipEls.weather.el.textContent : null,
                      };

                      return results;
                    }""",
                    base_map,
                )

                for key in ("unknownNull", "unknownMissing", "unavailable", "emptyState"):
                    self.assertFalse(res[key]["hasWeather"], f"Weather chip must be hidden for {key}: {res[key]}")
                    self.assertNotIn("NaN", res[key]["allChipsText"])
                    self.assertNotIn("0°F", res[key]["allChipsText"])
                    self.assertNotIn("unknown", res[key]["allChipsText"])

                self.assertTrue(res["invalidMetrics"]["hasWeather"])
                self.assertEqual(res["invalidMetrics"]["weatherText"], "cloudy")

                self.assertTrue(res["boolAndBlankMetrics"]["hasWeather"])
                self.assertEqual(res["boolAndBlankMetrics"]["weatherText"], "cloudy")

                self.assertTrue(res["nonFiniteJs"]["hasWeather"])
                self.assertEqual(res["nonFiniteJs"]["weatherText"], "cloudy")

                self.assertTrue(res["partialValid"]["hasWeather"])
                self.assertEqual(res["partialValid"]["weatherText"], "cloudy \u00b7 hm 48%")

                self.assertTrue(res["validZeros"]["hasWeather"])
                self.assertEqual(res["validZeros"]["weatherText"], "clear 0°F \u00b7 hm 0% \u00b7 wind 0mph")

                self.assertTrue(res["recovered"]["hasWeather"])
                self.assertEqual(res["recovered"]["weatherText"], "partlycloudy 72°F \u00b7 hm 48% \u00b7 wind 6mph")
            finally:
                browser.close()

    def test_rest_bridge_ws_paint_entity_merges_lights_and_repaints_live_tray(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")

        js_test = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[1], "utf8");
const end = src.indexOf("class HassBridge {");
assert(end > 0, "Could not locate HassBridge class");
const bundleCode = src.slice(0, end) + "\nmodule.exports = { MapCore, RestBridge };";

function makeNode(tag) {
  const node = {
    tagName: String(tag || "div").toUpperCase(),
    className: "",
    textContent: "",
    title: "",
    style: {},
    dataset: {},
    attributes: {},
    setAttribute(name, value) {
      this.attributes[name] = String(value);
    },
    getAttribute(name) {
      return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null;
    },
    children: [],
    parentNode: null,
    get firstChild() {
      return this.children.length ? this.children[0] : null;
    },
    get nextSibling() {
      if (!this.parentNode) return null;
      const idx = this.parentNode.children.indexOf(this);
      return idx >= 0 && idx + 1 < this.parentNode.children.length ? this.parentNode.children[idx + 1] : null;
    },
    appendChild(child) {
      if (child.parentNode) child.parentNode.removeChild(child);
      child.parentNode = this;
      this.children.push(child);
      return child;
    },
    insertBefore(child, ref) {
      if (child.parentNode) child.parentNode.removeChild(child);
      child.parentNode = this;
      if (!ref) {
        this.children.push(child);
        return child;
      }
      const idx = this.children.indexOf(ref);
      if (idx < 0) this.children.push(child);
      else this.children.splice(idx, 0, child);
      return child;
    },
    removeChild(child) {
      const idx = this.children.indexOf(child);
      if (idx >= 0) {
        this.children.splice(idx, 1);
        child.parentNode = null;
      }
      return child;
    },
  };
  Object.defineProperty(node, "innerHTML", {
    get() { return ""; },
    set(v) {
      if (v === "") {
        for (let i = 0; i < this.children.length; i++) this.children[i].parentNode = null;
        this.children = [];
      }
    },
  });
  return node;
}

const store = {
  amap_origin: "http://127.0.0.1:8123",
  hassTokens: JSON.stringify({ access_token: "direct-tok" }),
};
const localStorage = {
  getItem: (k) => (Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null),
  setItem: (k, v) => { store[k] = String(v); },
  removeItem: (k) => { delete store[k]; },
};
const doc = {
  hidden: false,
  addEventListener: () => {},
  createElement: (tag) => makeNode(tag),
  querySelector: () => null,
};

let lastWs = null;
class FakeWebSocket {
  constructor(url) {
    this.url = url;
    this.readyState = 1;
    this.sent = [];
    lastWs = this;
  }
  send(msg) {
    this.sent.push(msg);
  }
}

let fetchHandler = null;
const fetch = (url, opts) => Promise.resolve(fetchHandler(url, opts));

const sandbox = {
  localStorage,
  document: doc,
  location: { origin: "http://127.0.0.1:8400", search: "?kiosk=1" },
  URLSearchParams,
  fetch,
  WebSocket: FakeWebSocket,
  setTimeout: () => 1,
  clearTimeout: () => {},
  Set,
  Map,
  Object,
  Array,
  Math,
  Number,
  String,
  Boolean,
  JSON,
  RegExp,
  Date,
  isFinite,
  module: { exports: null },
};

vm.runInNewContext(bundleCode, sandbox);
const { MapCore, RestBridge } = sandbox.module.exports;

const core = Object.create(MapCore.prototype);
const trayEl = makeNode("div");
const trayTitleEl = makeNode("div");
const els = { "#tray": trayEl, "#trayTitle": trayTitleEl };
core.el = (sel) => els[sel] || null;
core.L = {
  rooms: [{ id: "living_room", name: "Living", p: [[0, 0], [400, 0], [400, 300], [0, 300]] }],
  lights: [{ e: "light.living_lr1", x: 100, y: 100 }],
  hidden: ["light.secret_hidden"],
};
core.states = {};
core.statesLoaded = false;
core._prevSigs = null;
core._animsPending = false;
core.anims = new Map();
core.EDIT = false;
core._trayEls = null;
core.setBridge = (b) => { core.ha = b; };
core.setConn = () => {};
core.setDay = () => {};
core.paintLamps = () => {};
core.paintRoomsDynamic = () => {};
core.paintChips = () => {};
core.syncSheet = () => {};
core.toast = () => {};

let mergeCalls = 0;
const origMergeEntities = MapCore.prototype.mergeEntities;
core.mergeEntities = function() {
  mergeCalls += 1;
  return origMergeEntities.call(this);
};

let buildTrayEditCalls = 0;
core.buildTrayEdit = function() {
  buildTrayEditCalls += 1;
  trayEl.innerHTML = "";
  const sentinel = makeNode("div");
  sentinel.className = "rebuilt-edit-tray";
  trayEl.appendChild(sentinel);
};

function makeHeaders(map) {
  return { get: (k) => map[k] || map[k.toLowerCase()] || null };
}

function getTraySummary() {
  const headers = [];
  const items = {};
  for (let i = 0; i < trayEl.children.length; i++) {
    const ch = trayEl.children[i];
    if (ch.tagName === "H2") {
      headers.push(ch.textContent);
    } else if (ch.className === "item") {
      const sub = ch.children.find((c) => c.className === "sub");
      const nm = ch.children.find((c) => c.className === "nm");
      items[ch.dataset.light] = {
        node: ch,
        name: nm ? nm.textContent : "",
        sub: sub ? sub.textContent : "",
      };
    }
  }
  return { headers, items };
}

(async () => {
  const initialStates = [
    {
      entity_id: "light.living_lr1",
      state: "off",
      attributes: { friendly_name: "Living Lamp", supported_color_modes: ["brightness"] },
    },
  ];
  fetchHandler = () => ({
    ok: true,
    status: 200,
    headers: makeHeaders({ ETag: '"etag-1"' }),
    json: async () => initialStates,
  });

  const bridge = new RestBridge(core);
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));
  assert.ok(lastWs, "RestBridge must open WebSocket in direct mode");

  let tray = getTraySummary();
  assert.deepStrictEqual(tray.headers, ["Living \u00b7 0/1"]);
  assert.strictEqual(tray.items["light.living_lr1"].sub, "off");
  const origHeaderNode = trayEl.children[0];
  const origLr1Node = tray.items["light.living_lr1"].node;

  // 1. WebSocket state_changed for known light updates live #tray in place without calling mergeEntities
  mergeCalls = 0;
  lastWs.onmessage({
    data: JSON.stringify({
      type: "event",
      event: {
        data: {
          new_state: {
            entity_id: "light.living_lr1",
            state: "on",
            attributes: { friendly_name: "Living Lamp", brightness: 255, supported_color_modes: ["brightness"] },
          },
        },
      },
    }),
  });
  tray = getTraySummary();
  assert.strictEqual(mergeCalls, 0, "Known light WS event must not call mergeEntities");
  assert.deepStrictEqual(tray.headers, ["Living \u00b7 1/1"]);
  assert.strictEqual(tray.items["light.living_lr1"].sub, "100%");
  assert.strictEqual(trayEl.children[0], origHeaderNode, "Header DOM node should update in place");
  assert.strictEqual(tray.items["light.living_lr1"].node, origLr1Node, "Item DOM node should update in place");

  // 2. WebSocket state_changed for brand-new light.* and switch.* merges them and survives follow-up REST poll
  const brandNewLight = {
    entity_id: "light.brand_new_lamp",
    state: "on",
    attributes: {
      friendly_name: "Brand New Lamp",
      brightness: 128,
      supported_color_modes: ["brightness"],
      suggested_area: "living_room",
    },
  };
  const brandNewSwitch = {
    entity_id: "switch.desk_fan",
    state: "on",
    attributes: {
      friendly_name: "Desk Fan",
      area_id: "living_room",
    },
  };
  lastWs.onmessage({
    data: JSON.stringify({
      type: "event",
      event: { data: { new_state: brandNewLight } },
    }),
  });
  assert.strictEqual(mergeCalls, 1, "Unknown light WS event must trigger mergeEntities");
  assert.ok(core.L.lights.some((l) => l.e === "light.brand_new_lamp"), "New light must be merged into L.lights");
  tray = getTraySummary();
  assert.deepStrictEqual(tray.headers, ["Living \u00b7 2/2"]);
  assert.strictEqual(tray.items["light.brand_new_lamp"].name, "Brand New Lamp");
  assert.strictEqual(tray.items["light.brand_new_lamp"].sub, "50%");

  lastWs.onmessage({
    data: JSON.stringify({
      type: "event",
      event: { data: { new_state: brandNewSwitch } },
    }),
  });
  assert.strictEqual(mergeCalls, 2, "Unknown switch WS event must trigger mergeEntities");
  assert.ok(core.L.lights.some((l) => l.e === "switch.desk_fan"), "New switch must be merged into L.lights");
  tray = getTraySummary();
  assert.deepStrictEqual(tray.headers, ["Living \u00b7 3/3"]);
  assert.ok(tray.items["switch.desk_fan"], "New switch must appear in #tray");

  // Follow-up REST poll with identical states (matching _prevSigs) keeps merged entities in L.lights and #tray
  const statesAfterWs = [
    {
      entity_id: "light.living_lr1",
      state: "on",
      attributes: { friendly_name: "Living Lamp", brightness: 255, supported_color_modes: ["brightness"] },
    },
    brandNewLight,
    brandNewSwitch,
  ];
  fetchHandler = () => ({
    ok: true,
    status: 200,
    headers: makeHeaders({ ETag: '"etag-2"' }),
    json: async () => statesAfterWs,
  });
  await bridge.poll();
  assert.ok(core.L.lights.some((l) => l.e === "light.brand_new_lamp"));
  assert.ok(core.L.lights.some((l) => l.e === "switch.desk_fan"));
  tray = getTraySummary();
  assert.deepStrictEqual(tray.headers, ["Living \u00b7 3/3"]);
  assert.ok(tray.items["light.brand_new_lamp"]);
  assert.ok(tray.items["switch.desk_fan"]);

  // 3. Hidden entity WS event must stay excluded from L.lights and #tray
  mergeCalls = 0;
  lastWs.onmessage({
    data: JSON.stringify({
      type: "event",
      event: {
        data: {
          new_state: {
            entity_id: "light.secret_hidden",
            state: "on",
            attributes: { friendly_name: "Hidden Lamp", suggested_area: "living_room" },
          },
        },
      },
    }),
  });
  assert.strictEqual(mergeCalls, 0, "Hidden entity WS event must not call mergeEntities");
  assert.strictEqual(core.L.lights.some((l) => l.e === "light.secret_hidden"), false, "Hidden entity must not enter L.lights");
  tray = getTraySummary();
  assert.strictEqual(tray.items["light.secret_hidden"], undefined, "Hidden entity must not appear in #tray");

  // 4. In EDIT mode, WS events must NOT repaint or rebuild #tray
  core.EDIT = true;
  core._trayEls = null;
  trayEl.innerHTML = "";
  const focusedInput = makeNode("input");
  focusedInput.className = "room-name-input";
  trayEl.appendChild(focusedInput);
  buildTrayEditCalls = 0;

  lastWs.onmessage({
    data: JSON.stringify({
      type: "event",
      event: {
        data: {
          new_state: {
            entity_id: "light.living_lr1",
            state: "off",
            attributes: { friendly_name: "Living Lamp", supported_color_modes: ["brightness"] },
          },
        },
      },
    }),
  });
  assert.strictEqual(core.states["light.living_lr1"].state, "off");
  assert.strictEqual(buildTrayEditCalls, 0, "WS event in EDIT mode must not call buildTrayEdit");
  assert.strictEqual(trayEl.children.length, 1);
  assert.strictEqual(trayEl.children[0], focusedInput, "Edit tray input must remain untouched");

  // Exiting EDIT mode repaints live tray with updated state
  core.EDIT = false;
  core.paintTray();
  tray = getTraySummary();
  assert.deepStrictEqual(tray.headers, ["Living \u00b7 2/3"]);
  assert.strictEqual(tray.items["light.living_lr1"].sub, "off");

  // 5. _svc paints tray exactly once in live mode and skips paintTray in EDIT mode
  let paintTrayCalls = 0;
  const origPaintTray = MapCore.prototype.paintTray;
  core.paintTray = function() {
    paintTrayCalls += 1;
    return origPaintTray.call(this);
  };
  core.ha = {
    connected: true,
    callService: async () => {},
    refresh: async (eid) => {
      core.states[eid] = {
        entity_id: eid,
        state: "on",
        attributes: { friendly_name: "Living Lamp", brightness: 204, supported_color_modes: ["brightness"] },
      };
    },
  };
  const okLive = await core._svc("turn_on", { entity_id: "light.living_lr1" });
  assert.strictEqual(okLive, true);
  assert.strictEqual(paintTrayCalls, 1, "_svc must paint live #tray exactly once");

  core.EDIT = true;
  paintTrayCalls = 0;
  buildTrayEditCalls = 0;
  const okEdit = await core._svc("turn_off", { entity_id: "light.living_lr1" });
  assert.strictEqual(okEdit, true);
  assert.strictEqual(paintTrayCalls, 0, "_svc in EDIT mode must not call paintTray");
  assert.strictEqual(buildTrayEditCalls, 0, "_svc in EDIT mode must not call buildTrayEdit");
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
        proc = subprocess.run(
            [node, "-e", js_test, os.path.join(DECK_DIR, "amap_es56.js")],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, f"WS paintEntity integration test failed:\n{proc.stdout}\n{proc.stderr}")

    def test_set_states_preserves_edit_tray_and_focus(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")

        js_test = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[1], "utf8");
const end = src.indexOf("class HassBridge {");
assert(end > 0, "Could not locate HassBridge class");
const bundleCode = src.slice(0, end) + "\nmodule.exports = { MapCore };";

const bodyNode = { tagName: "BODY", children: [], parentNode: null };
const doc = {
  body: bodyNode,
  documentElement: { tagName: "HTML" },
  activeElement: bodyNode,
  hidden: false,
  addEventListener: () => {},
  querySelector: () => null,
};

function makeClassList() {
  const set = new Set();
  return {
    add: (c) => set.add(c),
    remove: (c) => set.delete(c),
    contains: (c) => set.has(c),
    toggle: (c, force) => {
      if (force === undefined) {
        if (set.has(c)) { set.delete(c); return false; }
        set.add(c); return true;
      }
      if (force) set.add(c); else set.delete(c);
      return !!force;
    },
  };
}

function makeNode(tag) {
  const node = {
    tagName: String(tag || "div").toUpperCase(),
    className: "",
    classList: makeClassList(),
    textContent: "",
    title: "",
    value: "",
    style: {},
    dataset: {},
    attributes: {},
    setAttribute(name, value) {
      this.attributes[name] = String(value);
    },
    getAttribute(name) {
      return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null;
    },
    focus() {
      doc.activeElement = this;
    },
    contains(target) {
      let cur = target;
      while (cur) {
        if (cur === this) return true;
        cur = cur.parentNode || null;
      }
      return false;
    },
    children: [],
    parentNode: null,
    get firstChild() {
      return this.children.length ? this.children[0] : null;
    },
    get nextSibling() {
      if (!this.parentNode) return null;
      const idx = this.parentNode.children.indexOf(this);
      return idx >= 0 && idx + 1 < this.parentNode.children.length ? this.parentNode.children[idx + 1] : null;
    },
    appendChild(child) {
      if (child.parentNode) child.parentNode.removeChild(child);
      child.parentNode = this;
      this.children.push(child);
      return child;
    },
    insertBefore(child, ref) {
      if (child.parentNode) child.parentNode.removeChild(child);
      child.parentNode = this;
      if (!ref) {
        this.children.push(child);
        return child;
      }
      const idx = this.children.indexOf(ref);
      if (idx < 0) this.children.push(child);
      else this.children.splice(idx, 0, child);
      return child;
    },
    removeChild(child) {
      const idx = this.children.indexOf(child);
      if (idx >= 0) {
        this.children.splice(idx, 1);
        child.parentNode = null;
      }
      return child;
    },
  };
  Object.defineProperty(node, "innerHTML", {
    get() { return ""; },
    set(v) {
      if (v === "") {
        if (this.contains(doc.activeElement)) doc.activeElement = doc.body;
        for (let i = 0; i < this.children.length; i++) this.children[i].parentNode = null;
        this.children = [];
      }
    },
  });
  return node;
}

doc.createElement = (tag) => makeNode(tag);

const sandbox = {
  document: doc,
  Set,
  Map,
  Object,
  Array,
  Math,
  Number,
  String,
  Boolean,
  JSON,
  RegExp,
  Date,
  isFinite,
  module: { exports: null },
};

vm.runInNewContext(bundleCode, sandbox);
const { MapCore } = sandbox.module.exports;

const core = Object.create(MapCore.prototype);
const trayEl = makeNode("div");
const trayTitleEl = makeNode("div");
const bEdit = makeNode("button");
const bDone = makeNode("button");
const bUndo = makeNode("button");
const hintEl = makeNode("div");
const els = {
  "#tray": trayEl,
  "#trayTitle": trayTitleEl,
  "#bEdit": bEdit,
  "#bDone": bDone,
  "#bUndo": bUndo,
  "#hint": hintEl,
};
core.el = (sel) => els[sel] || null;
core.wrap = makeNode("div");
core.gGuides = makeNode("g");
core.undoStack = [];
core.L = {
  rooms: [{ id: "living_room", name: "Living", p: [[0, 0], [400, 0], [400, 300], [0, 300]] }],
  lights: [{ e: "light.living_lr1", x: 100, y: 100 }],
  hidden: [],
};
core.states = {};
core.statesLoaded = false;
core._prevSigs = null;
core._animsPending = false;
core.anims = new Map();
core.EDIT = false;
core._trayEls = null;
core.setDay = () => {};
core.paintStatic = () => {};
core.closeSheet = () => {};
core.toast = () => {};
core._isFocusableControl = () => true;
core._focusEl = (el) => { if (el && el.focus) el.focus(); };

let paintLampsCalls = 0;
let paintRoomsDynamicCalls = 0;
let paintChipsCalls = 0;
let syncSheetCalls = 0;
let paintTrayCalls = 0;
let buildTrayEditCalls = 0;

core.paintLamps = () => { paintLampsCalls += 1; };
core.paintRoomsDynamic = () => { paintRoomsDynamicCalls += 1; };
core.paintChips = () => { paintChipsCalls += 1; };
core.syncSheet = () => { syncSheetCalls += 1; };

const origPaintTray = MapCore.prototype.paintTray;
core.paintTray = function() {
  paintTrayCalls += 1;
  return origPaintTray.call(this);
};
core.buildTrayEdit = function() {
  buildTrayEditCalls += 1;
  trayEl.innerHTML = "";
  const input = makeNode("input");
  input.className = "room-name-input";
  input.value = core.L.rooms[0].name;
  trayEl.appendChild(input);
};

function getTraySummary() {
  const headers = [];
  const items = {};
  for (let i = 0; i < trayEl.children.length; i++) {
    const ch = trayEl.children[i];
    if (ch.tagName === "H2") {
      headers.push(ch.textContent);
    } else if (ch.className === "item") {
      const sub = ch.children.find((c) => c.className === "sub");
      const nm = ch.children.find((c) => c.className === "nm");
      items[ch.dataset.light] = {
        node: ch,
        name: nm ? nm.textContent : "",
        sub: sub ? sub.textContent : "",
      };
    }
  }
  return { headers, items };
}

// 1. Initial live setStates populates #tray
core.setStates({
  "light.living_lr1": {
    entity_id: "light.living_lr1",
    state: "off",
    attributes: { friendly_name: "Living Lamp", supported_color_modes: ["brightness"] },
  },
});
assert.strictEqual(paintTrayCalls, 1, "Initial live setStates must call paintTray");
let tray = getTraySummary();
assert.deepStrictEqual(tray.headers, ["Living \u00b7 0/1"]);
assert.strictEqual(tray.items["light.living_lr1"].sub, "off");

// 2. Enter edit mode, type an unsaved room name, and focus the input
core.setEdit(true);
assert.strictEqual(core.EDIT, true);
assert.strictEqual(buildTrayEditCalls, 1, "setEdit(true) should build the edit tray");
const roomInput = trayEl.children[0];
assert.ok(roomInput && roomInput.tagName === "INPUT", "Edit tray should contain room input");
roomInput.value = "Unsaved Lounge Name";
roomInput.focus();
assert.strictEqual(doc.activeElement, roomInput);

// 3. setStates in edit mode with changed light.*, switch.*, and newly discovered entities
paintLampsCalls = 0;
paintRoomsDynamicCalls = 0;
paintChipsCalls = 0;
syncSheetCalls = 0;
paintTrayCalls = 0;
buildTrayEditCalls = 0;

core.setStates({
  "light.living_lr1": {
    entity_id: "light.living_lr1",
    state: "on",
    attributes: { friendly_name: "Living Lamp", brightness: 255, supported_color_modes: ["brightness"] },
  },
  "light.new_edit_lamp": {
    entity_id: "light.new_edit_lamp",
    state: "on",
    attributes: { friendly_name: "New Edit Lamp", brightness: 128, supported_color_modes: ["brightness"], suggested_area: "living_room" },
  },
  "switch.edit_fan": {
    entity_id: "switch.edit_fan",
    state: "on",
    attributes: { friendly_name: "Edit Fan", area_id: "living_room" },
  },
});

assert.strictEqual(paintTrayCalls, 0, "setStates in EDIT mode must not call paintTray");
assert.strictEqual(buildTrayEditCalls, 0, "setStates in EDIT mode must not rebuild edit tray");
assert.strictEqual(trayEl.children.length, 1, "Edit tray children must remain intact");
assert.strictEqual(trayEl.children[0], roomInput, "Room input node must not be replaced");
assert.strictEqual(roomInput.value, "Unsaved Lounge Name", "Unsaved input value must survive setStates");
assert.strictEqual(doc.activeElement, roomInput, "Input focus must survive setStates");

assert.strictEqual(paintLampsCalls, 1, "paintLamps must still run during EDIT mode setStates");
assert.strictEqual(paintRoomsDynamicCalls, 1, "paintRoomsDynamic must still run during EDIT mode setStates");
assert.strictEqual(paintChipsCalls, 1, "paintChips must still run during EDIT mode setStates");
assert.strictEqual(syncSheetCalls, 1, "syncSheet must still run during EDIT mode setStates");
assert.ok(core.L.lights.some((l) => l.e === "light.new_edit_lamp"), "Newly discovered light must merge into L.lights");
assert.ok(core.L.lights.some((l) => l.e === "switch.edit_fan"), "Newly discovered switch must merge into L.lights");

// 4. Exiting edit mode via setEdit(false) repaints live tray with all updated states and merged entities
paintTrayCalls = 0;
core.setEdit(false);
assert.strictEqual(core.EDIT, false);
assert.strictEqual(paintTrayCalls, 1, "setEdit(false) must repaint the live tray via paint()");
tray = getTraySummary();
assert.deepStrictEqual(tray.headers, ["Living \u00b7 3/3"]);
assert.strictEqual(tray.items["light.living_lr1"].sub, "100%");
assert.strictEqual(tray.items["light.new_edit_lamp"].sub, "50%");
assert.ok(tray.items["switch.edit_fan"], "Merged switch must appear in live tray after setEdit(false)");

// 5. Live-mode setStates still calls paintTray and updates live tray
paintTrayCalls = 0;
core.setStates({
  "light.living_lr1": {
    entity_id: "light.living_lr1",
    state: "off",
    attributes: { friendly_name: "Living Lamp", supported_color_modes: ["brightness"] },
  },
  "light.new_edit_lamp": {
    entity_id: "light.new_edit_lamp",
    state: "on",
    attributes: { friendly_name: "New Edit Lamp", brightness: 128, supported_color_modes: ["brightness"], suggested_area: "living_room" },
  },
  "switch.edit_fan": {
    entity_id: "switch.edit_fan",
    state: "off",
    attributes: { friendly_name: "Edit Fan", area_id: "living_room" },
  },
});
assert.strictEqual(paintTrayCalls, 1, "Live-mode setStates must still call paintTray");
tray = getTraySummary();
assert.deepStrictEqual(tray.headers, ["Living \u00b7 1/3"]);
assert.strictEqual(tray.items["light.living_lr1"].sub, "off");
"""
        proc = subprocess.run(
            [node, "-e", js_test, os.path.join(DECK_DIR, "amap_es56.js")],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, f"setStates edit-mode tray test failed:\n{proc.stdout}\n{proc.stderr}")

    def test_cold_boot_lamp_seeding_and_reduced_motion_guards(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("playwright not available")

        amap_path = os.path.join(DECK_DIR, "amap_es56.js")
        with open(amap_path, "r", encoding="utf-8") as f:
            amap_src = f.read()

        map_html_path = os.path.join(DECK_DIR, "map_es56.html")
        with open(map_html_path, "r", encoding="utf-8") as f:
            map_html = f.read()
        self.assertIn("@media (prefers-reduced-motion: reduce)", map_html)

        base_states = {x["entity_id"]: x for x in build_synthetic_ha_states(living_lr1_on=True, living_lr1_bri=204)}
        base_states["light.bedroom_be1"] = {
            "entity_id": "light.bedroom_be1",
            "state": "unavailable",
            "attributes": {"friendly_name": "Bed 1"},
        }

        with sync_playwright() as p:
            browser = p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
            try:
                # 1. Standard motion: zero pulses on cold boot & new lamp discovery, active pulses on genuine toggles
                ctx_norm = browser.new_context(viewport={"width": 1280, "height": 800}, reduced_motion="no-preference")
                page_norm = ctx_norm.new_page()
                page_norm.route(
                    "http://127.0.0.1/test-pulse-norm",
                    lambda route: route.fulfill(
                        status=200,
                        content_type="text/html",
                        body='<!doctype html><html><body><div id="test-root" style="position:fixed;top:0;right:0;bottom:0;left:0"></div></body></html>',
                    ),
                )
                page_norm.goto("http://127.0.0.1/test-pulse-norm")
                page_norm.add_script_tag(content=amap_src + "\nwindow.__MapCore = MapCore;")

                norm = page_norm.evaluate(
                    """(initialStates) => {
                      let beginCalls = 0;
                      if (typeof SVGAnimateElement !== "undefined" && SVGAnimateElement.prototype.beginElement) {
                        const origBegin = SVGAnimateElement.prototype.beginElement;
                        SVGAnimateElement.prototype.beginElement = function() {
                          beginCalls++;
                          return origBegin.apply(this, arguments);
                        };
                      }
                      const root = document.getElementById("test-root");
                      const core = new window.__MapCore(root, { kiosk: false });
                      const preHydrationPrevKeys = Object.keys(core._onPrev || {}).length;
                      const preHydrationPulses = core.gHalo.querySelectorAll("circle.pulse").length;

                      const s1 = JSON.parse(JSON.stringify(initialStates));
                      core.setStates(s1);
                      const coldBootPulses = core.gHalo.querySelectorAll("circle.pulse").length;
                      const coldBootBeginCalls = beginCalls;
                      const seededLr1 = core._onPrev["light.living_room_lr1"];
                      const seededLr2 = core._onPrev["light.living_room_lr2"];
                      const seededBe1 = core._onPrev["light.bedroom_be1"];

                      // Newly discovered lit lamp after hydration must seed without pulsing
                      const s2 = JSON.parse(JSON.stringify(s1));
                      s2["light.new_bonus_lamp"] = {
                        entity_id: "light.new_bonus_lamp",
                        state: "on",
                        attributes: { friendly_name: "Bonus", brightness: 200 },
                      };
                      core.setStates(s2);
                      const newLampPulses = core.gHalo.querySelectorAll("circle.pulse").length;
                      const newLampBeginCalls = beginCalls;
                      const seededBonus = core._onPrev["light.new_bonus_lamp"];

                      // Genuine toggle: on -> off
                      core.states["light.living_room_lr1"].state = "off";
                      core.paintEntity("light.living_room_lr1");
                      const afterOffPulses = core.gHalo.querySelectorAll("circle.pulse").length;
                      const afterOffBeginCalls = beginCalls;

                      // Genuine toggle: off -> on
                      core.states["light.living_room_lr2"].state = "on";
                      core.states["light.living_room_lr2"].attributes.brightness = 180;
                      core.paintEntity("light.living_room_lr2");
                      const afterOnPulses = core.gHalo.querySelectorAll("circle.pulse").length;
                      const afterOnBeginCalls = beginCalls;

                      // Unreachable lamp recovers in on state -> single pulse
                      core.states["light.bedroom_be1"].state = "on";
                      core.states["light.bedroom_be1"].attributes.brightness = 160;
                      core.paintEntity("light.bedroom_be1");
                      const afterRecoverPulses = core.gHalo.querySelectorAll("circle.pulse").length;
                      const afterRecoverBeginCalls = beginCalls;

                      return {
                        preHydrationPrevKeys,
                        preHydrationPulses,
                        coldBootPulses,
                        coldBootBeginCalls,
                        seededLr1,
                        seededLr2,
                        seededBe1,
                        newLampPulses,
                        newLampBeginCalls,
                        seededBonus,
                        afterOffPulses,
                        afterOffBeginCalls,
                        afterOnPulses,
                        afterOnBeginCalls,
                        afterRecoverPulses,
                        afterRecoverBeginCalls,
                      };
                    }""",
                    base_states,
                )
                ctx_norm.close()

                self.assertEqual(norm["preHydrationPrevKeys"], 0)
                self.assertEqual(norm["preHydrationPulses"], 0)
                self.assertEqual(norm["coldBootPulses"], 0)
                self.assertEqual(norm["coldBootBeginCalls"], 0)
                self.assertIs(norm["seededLr1"], True)
                self.assertIs(norm["seededLr2"], False)
                self.assertIs(norm["seededBe1"], False)
                self.assertEqual(norm["newLampPulses"], 0)
                self.assertEqual(norm["newLampBeginCalls"], 0)
                self.assertIs(norm["seededBonus"], True)
                self.assertEqual(norm["afterOffPulses"], 1)
                self.assertEqual(norm["afterOffBeginCalls"], 2)
                self.assertEqual(norm["afterOnPulses"], 2)
                self.assertEqual(norm["afterOnBeginCalls"], 4)
                self.assertEqual(norm["afterRecoverPulses"], 3)
                self.assertEqual(norm["afterRecoverBeginCalls"], 6)

                # 2. Reduced motion: zero pulses on boot & toggles, disabled CSS animations & transitions, static cues intact
                ctx_red = browser.new_context(viewport={"width": 1280, "height": 800}, reduced_motion="reduce")
                page_red = ctx_red.new_page()
                page_red.route(
                    "http://127.0.0.1/test-pulse-reduced",
                    lambda route: route.fulfill(
                        status=200,
                        content_type="text/html",
                        body='<!doctype html><html><body><div id="test-root" style="position:fixed;top:0;right:0;bottom:0;left:0"></div></body></html>',
                    ),
                )
                page_red.goto("http://127.0.0.1/test-pulse-reduced")
                page_red.add_script_tag(content=amap_src + "\nwindow.__MapCore = MapCore;")

                red = page_red.evaluate(
                    """(initialStates) => {
                      let beginCalls = 0;
                      if (typeof SVGAnimateElement !== "undefined" && SVGAnimateElement.prototype.beginElement) {
                        const origBegin = SVGAnimateElement.prototype.beginElement;
                        SVGAnimateElement.prototype.beginElement = function() {
                          beginCalls++;
                          return origBegin.apply(this, arguments);
                        };
                      }
                      const root = document.getElementById("test-root");
                      const core = new window.__MapCore(root, { kiosk: false });
                      const s1 = JSON.parse(JSON.stringify(initialStates));
                      core.setStates(s1);
                      const coldBootPulses = core.gHalo.querySelectorAll("circle.pulse").length;

                      // Runtime toggles under reduced motion: no pulses, state still updates
                      core.states["light.living_room_lr1"].state = "off";
                      core.paintEntity("light.living_room_lr1");
                      core.states["light.living_room_lr2"].state = "on";
                      core.states["light.living_room_lr2"].attributes.brightness = 200;
                      core.paintEntity("light.living_room_lr2");
                      const togglePulses = core.gHalo.querySelectorAll("circle.pulse").length;
                      const lr1Lit = core.gLamps.querySelector('[data-light="light.living_room_lr1"]').classList.contains("lit");
                      const lr2Lit = core.gLamps.querySelector('[data-light="light.living_room_lr2"]').classList.contains("lit");
                      const prevLr1 = core._onPrev["light.living_room_lr1"];
                      const prevLr2 = core._onPrev["light.living_room_lr2"];

                      // Hermes listening dot: animation disabled, static gold cue intact
                      const hermesBtn = root.querySelector(".amap .hermes");
                      hermesBtn.classList.add("st-listening");
                      const hdotStyle = getComputedStyle(hermesBtn.querySelector(".hdot"));

                      // CSS transitions disabled across .amap descendants
                      const asideDur = getComputedStyle(root.querySelector(".amap aside")).transitionDuration;
                      const roomDur = getComputedStyle(root.querySelector(".amap .room")).transitionDuration;
                      const furnDur = getComputedStyle(root.querySelector(".amap #gFurn")).transitionDuration;
                      const sheetEl = root.querySelector(".amap #sheet");
                      const sheetDur = getComputedStyle(sheetEl).transitionDuration;

                      // Sheet toggles cleanly without transitionend dependency
                      core.openLightSheet("light.living_room_lr2");
                      const sheetShown = sheetEl.classList.contains("show") && getComputedStyle(sheetEl).visibility === "visible";
                      core.closeSheet();
                      const sheetHidden = !sheetEl.classList.contains("show") && getComputedStyle(sheetEl).visibility === "hidden";

                      return {
                        coldBootPulses,
                        togglePulses,
                        beginCalls,
                        lr1Lit,
                        lr2Lit,
                        prevLr1,
                        prevLr2,
                        hdotAnimName: hdotStyle.animationName,
                        hdotBg: hdotStyle.backgroundColor,
                        hdotShadow: hdotStyle.boxShadow,
                        asideDur,
                        roomDur,
                        furnDur,
                        sheetDur,
                        sheetShown,
                        sheetHidden,
                      };
                    }""",
                    base_states,
                )
                ctx_red.close()

                self.assertEqual(red["coldBootPulses"], 0)
                self.assertEqual(red["togglePulses"], 0)
                self.assertEqual(red["beginCalls"], 0)
                self.assertFalse(red["lr1Lit"])
                self.assertTrue(red["lr2Lit"])
                self.assertIs(red["prevLr1"], False)
                self.assertIs(red["prevLr2"], True)
                self.assertEqual(red["hdotAnimName"], "none")
                self.assertEqual(red["hdotBg"], "rgb(255, 200, 94)")
                self.assertNotEqual(red["hdotShadow"], "none")
                self.assertEqual(red["asideDur"], "0s")
                self.assertEqual(red["roomDur"], "0s")
                self.assertEqual(red["furnDur"], "0s")
                self.assertEqual(red["sheetDur"], "0s")
                self.assertTrue(red["sheetShown"])
                self.assertTrue(red["sheetHidden"])
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
