#!/usr/bin/env python3
"""Before-and-after benchmark for map state projection, ETag 304, and layered SVG updates.

Uses a fixed synthetic Home Assistant state fixture (17 mapped lights, 4 status entities,
2 person entities, and 220 unrelated entities) to measure:
  - Response payload bytes (initial/changed poll vs idle poll)
  - HTTP 304 Not Modified hits
  - SVG DOM node creations per poll
  - Poll-to-paint runtime in headless Chromium (Playwright)
"""
import http.client
import json
import os
import shutil
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
TESTS_DIR = os.path.join(REPO_ROOT, "tests")
for p in (DECK_DIR, TESTS_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import deck_server
from test_map_state_projection import build_synthetic_ha_states


class _FixtureHAHandler(BaseHTTPRequestHandler):
    states_payload = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        body = json.dumps(_FixtureHAHandler.states_payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _http_get(port, path, token, extra_headers=None):
    hdrs = {"X-Deck-Token": token}
    if extra_headers:
        hdrs.update(extra_headers)
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", path, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, dict(resp.getheaders()), data
    finally:
        conn.close()


def measure_network(num_idle_polls=10):
    tmpdir = tempfile.mkdtemp(prefix="ghost_deck_bench_")
    token_file = os.path.join(tmpdir, "ha_token")
    with open(token_file, "w", encoding="utf-8") as f:
        f.write("BENCH_HA_TOKEN\n")

    orig_token_file = deck_server.HA_TOKEN_FILE
    orig_ha_url = deck_server.HA_URL
    orig_auth_token = deck_server.AUTH_TOKEN
    deck_token = "bench-deck-token"
    deck_server.AUTH_TOKEN = deck_token

    _FixtureHAHandler.states_payload = build_synthetic_ha_states(living_lr1_on=True)
    mock_ha = ThreadingHTTPServer(("127.0.0.1", 0), _FixtureHAHandler)
    threading.Thread(target=mock_ha.serve_forever, daemon=True).start()

    deck_server.HA_TOKEN_FILE = token_file
    deck_server.HA_URL = f"http://127.0.0.1:{mock_ha.server_port}"

    deck_srv = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
    threading.Thread(target=deck_srv.serve_forever, daemon=True).start()

    try:
        port = deck_srv.server_port
        # BEFORE: unfiltered /ham/api/states
        st_b0, _, body_b0 = _http_get(port, "/ham/api/states", deck_token)
        assert st_b0 == 200
        before_idle_bytes = 0
        before_304_hits = 0
        for _ in range(num_idle_polls):
            st, _, b = _http_get(port, "/ham/api/states", deck_token)
            before_idle_bytes += len(b)
            if st == 304:
                before_304_hits += 1

        # AFTER: filtered /ham/api/states?scope=map with ETag
        st_a0, hdr_a0, body_a0 = _http_get(port, "/ham/api/states?scope=map", deck_token)
        assert st_a0 == 200
        etag = hdr_a0.get("ETag")
        assert etag
        after_idle_bytes = 0
        after_304_hits = 0
        for _ in range(num_idle_polls):
            st, _, b = _http_get(port, "/ham/api/states?scope=map", deck_token, {"If-None-Match": etag})
            after_idle_bytes += len(b)
            if st == 304:
                after_304_hits += 1

        # Changed poll (1 light toggled)
        _FixtureHAHandler.states_payload = build_synthetic_ha_states(living_lr1_on=False)
        st_ac, hdr_ac, body_ac = _http_get(port, "/ham/api/states?scope=map", deck_token, {"If-None-Match": etag})
        assert st_ac == 200 and hdr_ac.get("ETag") != etag

        return {
            "fixture_total_entities": len(_FixtureHAHandler.states_payload),
            "fixture_projected_entities": len(json.loads(body_a0.decode("utf-8"))),
            "before_initial_bytes": len(body_b0),
            "after_initial_bytes": len(body_a0),
            "after_changed_bytes": len(body_ac),
            "payload_reduction_pct": round((1.0 - len(body_a0) / len(body_b0)) * 100.0, 1),
            "idle_polls": num_idle_polls,
            "before_idle_total_bytes": before_idle_bytes,
            "before_304_hits": before_304_hits,
            "after_idle_total_bytes": after_idle_bytes,
            "after_304_hits": after_304_hits,
        }
    finally:
        deck_srv.shutdown()
        deck_srv.server_close()
        mock_ha.shutdown()
        mock_ha.server_close()
        deck_server.HA_TOKEN_FILE = orig_token_file
        deck_server.HA_URL = orig_ha_url
        deck_server.AUTH_TOKEN = orig_auth_token
        shutil.rmtree(tmpdir, ignore_errors=True)


def measure_dom_and_paint():
    from playwright.sync_api import sync_playwright

    with open(os.path.join(DECK_DIR, "amap_es56.js"), "r", encoding="utf-8") as f:
        amap_src = f.read()

    s1 = {x["entity_id"]: x for x in build_synthetic_ha_states(living_lr1_on=True)}
    s2 = {x["entity_id"]: x for x in build_synthetic_ha_states(living_lr1_on=False)}
    s3 = {x["entity_id"]: x for x in build_synthetic_ha_states(living_lr1_on=False, weather_temp=68)}

    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            page.set_content('<!doctype html><html><body><div id="bench-root" style="position:fixed;inset:0"></div></body></html>')
            page.add_script_tag(content=amap_src + "\nwindow.__MapCore = MapCore;")

            return page.evaluate(
                """([s1, s2, s3]) => {
                  const root = document.getElementById("bench-root");
                  const core = new window.__MapCore(root, { kiosk: true });
                  core.setStates(s1);

                  const origCreateNS = document.createElementNS.bind(document);
                  let svgCreated = 0;
                  let staticSvgCreated = 0;
                  document.createElementNS = function(ns, tag) {
                    const el = origCreateNS(ns, tag);
                    if (ns === "http://www.w3.org/2000/svg") {
                      svgCreated++;
                      if (tag === "clipPath") staticSvgCreated++;
                    }
                    return el;
                  };

                  function bench(fn, iters) {
                    let totalMs = 0;
                    let totalSvg = 0;
                    let totalStaticClips = 0;
                    for (let i = 0; i < iters; i++) {
                      svgCreated = 0;
                      staticSvgCreated = 0;
                      const t0 = performance.now();
                      fn(i);
                      totalMs += performance.now() - t0;
                      totalSvg += svgCreated;
                      totalStaticClips += staticSvgCreated;
                    }
                    return {
                      avg_ms: +(totalMs / iters).toFixed(3),
                      svg_nodes_per_poll: Math.round(totalSvg / iters),
                      static_clip_nodes_per_poll: Math.round(totalStaticClips / iters),
                    };
                  }

                  // BEFORE baseline: unconditional full paint() on every poll
                  const beforeIdle = bench(() => { core.paint(); }, 10);
                  const beforeSingleLight = bench((i) => {
                    core.states = i % 2 === 0 ? s2 : s1;
                    core.paint();
                  }, 10);

                  // Reset to s1
                  core._prevSigs = null;
                  core.setStates(s1);

                  // AFTER: unchanged setStates() (and 304 skips setStates entirely)
                  const afterIdleSetStates = bench(() => { core.setStates(s1); }, 10);

                  // AFTER: single light toggle via setStates()
                  const afterSingleLight = bench((i) => {
                    core.setStates(i % 2 === 0 ? s2 : s1);
                  }, 10);

                  // AFTER: weather-only change via setStates()
                  core.setStates(s2);
                  const afterWeatherOnly = bench((i) => {
                    core.setStates(i % 2 === 0 ? s3 : s2);
                  }, 10);

                  return {
                    before_full_paint_idle: beforeIdle,
                    before_full_paint_light_change: beforeSingleLight,
                    after_idle_setStates: afterIdleSetStates,
                    after_single_light_setStates: afterSingleLight,
                    after_weather_only_setStates: afterWeatherOnly,
                  };
                }""",
                [s1, s2, s3],
            )
        finally:
            browser.close()


def main():
    net = measure_network(num_idle_polls=10)
    dom = measure_dom_and_paint()
    report = {"network": net, "dom_and_paint": dom}
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
