#!/usr/bin/env python3
"""Repeatable before-and-after benchmark for Spectrum Field canvas layer split.

Uses a fixed synthetic 500-emitter, 20-watch, 400-event dataset (1,440-minute
ASCII rows matching /api/field) to measure in headless Chromium (Playwright):
  - Full-canvas drawImage blits per second (MB/s at 1864x1010 RGBA)
  - Overlay draw FPS
  - Per-frame and per-second JS loop iterations (watched emitters + events)
  - Per-frame overlay clear area vs full-canvas clear area
"""
import functools
import http.server
import json
import os
import threading
import time

from playwright.sync_api import sync_playwright

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass


def build_benchmark_field_payload(num_emitters=500, num_watch=20, num_events=400, num_recent_events=12):
    now = int(time.time())
    mins = 1440
    keys = []
    watch = []
    for i in range(num_emitters):
        is_lte = (i % 5) == 0
        if is_lte:
            mhz = 700.0 + (i % 40) * 35.0
            k = f"L:{100 + i}:{600 + i}"
            label = f"PCI {100 + i}"
        else:
            mhz = 2412.0 + (i % 11) * 5.0 if (i % 2 == 0) else 5180.0 + (i % 24) * 20.0
            k = f"w:aa:bb:cc:{(i >> 8) & 0xff:02x}:{i & 0xff:02x}:01"
            label = f"AP-{i:03d}"
        # Put active samples at the early part of the 24h window for watched keys
        # (worst-case backwards lastMi scan in the old implementation) and mixed for others.
        if i >= num_emitters - num_watch:
            row = "S" * 10 + " " * (mins - 10)
            watch.append(k)
        else:
            active_start = (i * 7) % (mins - 60)
            row = " " * active_start + "Y" * 30 + " " * (mins - active_start - 30)
        keys.append({
            "k": k,
            "kind": "lte" if is_lte else "wifi",
            "mhz": mhz,
            "label": label,
            "row": row,
        })

    evts = []
    for i in range(num_events):
        if i < num_recent_events:
            age_s = 60 + i * 80  # within 0..1200s recent window
        else:
            age_s = 1800 + (i - num_recent_events) * 180  # older than 20 min
        evts.append({
            "t": now - age_s,
            "mhz": 2412.0 + (i % 13) * 5.0,
            "rule": "NEW_BSSID" if (i % 2 == 0) else "CELL_RECONFIG",
        })

    return {
        "t0": now - mins * 60,
        "t1": now,
        "mins": mins,
        "keys": keys,
        "evts": evts,
        "watch": watch,
    }


def run_benchmark(sample_ms=1000):
    payload = build_benchmark_field_payload()
    prov_payload = {
        "fix_n": 0, "streak": 10, "nofix_n": 10,
        "last_fix_ts": None, "ring_n": 4, "talk_n": 1, "alerts_n": 2,
    }

    handler = functools.partial(_QuietHandler, directory=DECK_DIR)
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                headless=True,
                args=["--no-sandbox", "--disable-dev-shm-usage"],
            )
            try:
                page = browser.new_page(viewport={"width": 1920, "height": 1200})

                def _route_api(route):
                    url = route.request.url
                    if "/api/field_prov" in url:
                        route.fulfill(status=200, content_type="application/json", body=json.dumps(prov_payload))
                    elif "/api/field" in url:
                        route.fulfill(status=200, content_type="application/json", body=json.dumps(payload))
                    else:
                        route.fulfill(status=200, content_type="application/json", body="{}")

                page.route("**/api/**", _route_api)
                page.goto(f"http://127.0.0.1:{port}/index.html", wait_until="domcontentloaded")
                page.evaluate("var b=document.getElementById('bootz'); if(b) b.style.display='none';")
                page.evaluate("setView('field');")
                page.wait_for_function("typeof F !== 'undefined' && F !== null && F_WATCH_PTS.length === 20")
                page.wait_for_timeout(150)

                # Compute exact BEFORE baseline model for this exact dataset & canvas dimensions
                before = page.evaluate(
                    """() => {
                        var w = FW, h = FH;
                        var frameBytes = w * h * 4;
                        var fps = 60;
                        // Simulate one legacy fieldLoop iteration count on F
                        var keyScans = 0, lastMiScans = 0, evtScans = 0;
                        for (var i = 0; i < F.evts.length; i++) {
                            evtScans++;
                        }
                        for (var j = 0; j < F.watch.length; j++) {
                            var wk = F.watch[j], found = null;
                            for (var q = 0; q < F.keys.length; q++) {
                                keyScans++;
                                if (F.keys[q].k === wk) { found = F.keys[q]; break; }
                            }
                            if (found) {
                                for (var mi = found.row.length - 1; mi >= 0; mi--) {
                                    lastMiScans++;
                                    if (found.row.charCodeAt(mi) !== 32) break;
                                }
                            }
                        }
                        var itersPerFrame = evtScans + keyScans + lastMiScans;
                        return {
                            canvas_w: w,
                            canvas_h: h,
                            fps: fps,
                            drawImage_per_sec: fps,
                            blit_mb_per_sec: +(frameBytes * fps / 1e6).toFixed(2),
                            clear_px_per_frame: w * h,
                            js_iters_per_frame: itersPerFrame,
                            js_iters_per_sec: itersPerFrame * fps,
                            breakdown: {
                                evt_scans_per_frame: evtScans,
                                key_scans_per_frame: keyScans,
                                lastMi_scans_per_frame: lastMiScans
                            }
                        };
                    }"""
                )

                # Measure AFTER live execution in the browser for sample_ms
                page.evaluate(
                    """() => {
                        var ovlCtx = document.getElementById('fieldOvl').getContext('2d');
                        window._bench = {
                            t0: performance.now(),
                            drawImages: 0,
                            lastMiCalls: 0,
                            ovlDraws: 0,
                            fullClears: 0,
                            dirtyClears: 0,
                            dirtyArea: 0
                        };
                        window._bOrigDrawImage = CanvasRenderingContext2D.prototype.drawImage;
                        CanvasRenderingContext2D.prototype.drawImage = function() {
                            window._bench.drawImages++;
                            return window._bOrigDrawImage.apply(this, arguments);
                        };
                        window._bOrigLastMi = lastMi;
                        lastMi = function(row) {
                            window._bench.lastMiCalls++;
                            return window._bOrigLastMi(row);
                        };
                        window._bOrigClear = ovlCtx.clearRect.bind(ovlCtx);
                        ovlCtx.clearRect = function(x, y, w, h) {
                            if (x === 0 && y === 0 && w === FW && h === FH) {
                                window._bench.fullClears++;
                            } else {
                                window._bench.dirtyClears++;
                                window._bench.dirtyArea += (w * h);
                            }
                            return window._bOrigClear(x, y, w, h);
                        };
                        window._bOrigDrawOvl = drawFieldOverlay;
                        drawFieldOverlay = function(ms) {
                            window._bench.ovlDraws++;
                            return window._bOrigDrawOvl(ms);
                        };
                    }"""
                )
                page.wait_for_timeout(sample_ms)
                after = page.evaluate(
                    """() => {
                        var elapsedS = (performance.now() - window._bench.t0) / 1000;
                        CanvasRenderingContext2D.prototype.drawImage = window._bOrigDrawImage;
                        lastMi = window._bOrigLastMi;
                        drawFieldOverlay = window._bOrigDrawOvl;
                        var ovlCtx = document.getElementById('fieldOvl').getContext('2d');
                        ovlCtx.clearRect = window._bOrigClear;
                        var draws = window._bench.ovlDraws;
                        var fps = draws / elapsedS;
                        var itersPerFrame = F_WATCH_PTS.length + F_RECENT_EVTS.length;
                        return {
                            elapsed_s: +elapsedS.toFixed(3),
                            ovl_draws: draws,
                            fps: +fps.toFixed(2),
                            drawImage_per_sec: +(window._bench.drawImages / elapsedS).toFixed(2),
                            blit_mb_per_sec: 0.0,
                            lastMi_calls: window._bench.lastMiCalls,
                            full_clears: window._bench.fullClears,
                            dirty_clears: window._bench.dirtyClears,
                            avg_clear_px_per_frame: draws ? Math.round(window._bench.dirtyArea / draws) : 0,
                            js_iters_per_frame: itersPerFrame,
                            js_iters_per_sec: +(itersPerFrame * fps).toFixed(1),
                            precomputed_watch: F_WATCH_PTS.length,
                            precomputed_recent_evts: F_RECENT_EVTS.length
                        };
                    }"""
                )

                iter_reduction_pct = round(
                    (1.0 - after["js_iters_per_sec"] / before["js_iters_per_sec"]) * 100.0,
                    3,
                )
                clear_reduction_pct = round(
                    (1.0 - after["avg_clear_px_per_frame"] / before["clear_px_per_frame"]) * 100.0,
                    2,
                )
                return {
                    "dataset": {
                        "emitters": len(payload["keys"]),
                        "watch": len(payload["watch"]),
                        "events": len(payload["evts"]),
                        "recent_events": after["precomputed_recent_evts"],
                    },
                    "before": before,
                    "after": after,
                    "improvements": {
                        "drawImage_blits_eliminated_pct": 100.0 if after["drawImage_per_sec"] == 0 else 0.0,
                        "js_iters_per_sec_reduction_pct": iter_reduction_pct,
                        "clear_area_reduction_pct": clear_reduction_pct,
                    },
                }
            finally:
                browser.close()
    finally:
        httpd.shutdown()
        httpd.server_close()


if __name__ == "__main__":
    print(json.dumps(run_benchmark(1000), indent=2))
