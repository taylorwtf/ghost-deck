import json
import os
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_INDEX = os.path.join(REPO_ROOT, "deck", "index.html")


def _make_mock_field_payload():
    now = time.time()
    mins = 1440
    # charCode 85 ('U') -> v = 85 - 140 = -55 dBm; '.' (46) -> no sample
    strong_row = ("." * 600) + ("U" * 840)
    mid_row = ("." * 300) + ("K" * 1140)
    lte_row = ("." * 120) + ("P" * 1320)
    return {
        "mins": mins,
        "t1": now,
        "keys": [
            {
                "k": "w:aa:bb:cc:dd:ee:01",
                "kind": "wifi",
                "mhz": 2437,
                "label": "GHOST-AP-24",
                "row": strong_row,
            },
            {
                "k": "w:aa:bb:cc:dd:ee:02",
                "kind": "wifi",
                "mhz": 5180,
                "label": "GHOST-AP-5G",
                "row": mid_row,
            },
            {
                "k": "l:310-410-123",
                "kind": "lte",
                "mhz": 2620,
                "label": "LTE-B7-123",
                "row": lte_row,
            },
        ],
        "evts": [
            {"t": now - 180, "mhz": 2437},
            {"t": now - 420, "mhz": 5180},
        ],
        "watch": ["w:aa:bb:cc:dd:ee:01"],
    }


class _DeckTestHandler(BaseHTTPRequestHandler):
    index_bytes = b""
    field_payload = b"{}"

    def log_message(self, *args):
        pass

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            body = self.index_bytes
            ctype = "text/html; charset=utf-8"
        elif path == "/api/field":
            body = self.field_payload
            ctype = "application/json"
        elif path.startswith("/api/"):
            body = b"{}"
            ctype = "application/json"
        else:
            self.send_response(404)
            self.end_headers()
            return

        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


RAF_INSTRUMENT_SCRIPT = """
(function() {
  var origRAF = window.requestAnimationFrame.bind(window);
  var origCAF = window.cancelAnimationFrame.bind(window);
  var pendingField = {};
  var stats = {
    pendingCount: 0,
    maxPendingField: 0,
    fieldScheduled: 0,
    fieldExecuted: 0,
    fieldCancelled: 0
  };
  window.__fieldRafStats = stats;
  window.requestAnimationFrame = function(cb) {
    var isField = cb && cb.name === "fieldLoop";
    if (!isField) {
      return origRAF(cb);
    }
    var id = origRAF(function(ts) {
      if (pendingField[id]) {
        delete pendingField[id];
        stats.pendingCount = Object.keys(pendingField).length;
      }
      stats.fieldExecuted += 1;
      return cb(ts);
    });
    pendingField[id] = true;
    stats.fieldScheduled += 1;
    stats.pendingCount = Object.keys(pendingField).length;
    if (stats.pendingCount > stats.maxPendingField) {
      stats.maxPendingField = stats.pendingCount;
    }
    return id;
  };
  window.cancelAnimationFrame = function(id) {
    if (pendingField[id]) {
      delete pendingField[id];
      stats.pendingCount = Object.keys(pendingField).length;
      stats.fieldCancelled += 1;
    }
    return origCAF(id);
  };
})();
"""


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestFieldLoopTimeMachineScrub(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(DECK_INDEX, "rb") as f:
            _DeckTestHandler.index_bytes = f.read()
        _DeckTestHandler.field_payload = json.dumps(
            _make_mock_field_payload()
        ).encode("utf-8")
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _DeckTestHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_tm_scrub_and_playback_keep_single_field_loop(self):
        url = f"http://127.0.0.1:{self.port}/"
        screenshot_path = os.environ.get("FIELD_SCREENSHOT_PATH", "")

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            page.add_init_script(RAF_INSTRUMENT_SCRIPT)
            page.goto(url, wait_until="domcontentloaded")

            # Dismiss boot splash screen so Field view and Time Machine rail are visible.
            page.evaluate('var eb = document.getElementById("enterB"); if (eb) eb.click();')
            page.wait_for_timeout(450)

            # Enter Field view and wait for FIMG and the initial fieldLoop frame.
            page.evaluate('setView("field")')
            page.wait_for_function(
                'VIEW === "field" && typeof FIMG !== "undefined" && !!FIMG && window.__fieldRafStats.fieldExecuted >= 2',
                timeout=5000,
            )

            # Perform 15 tmSet scrub updates (matching the regression scenario).
            for i in range(1, 16):
                mins = i * 40
                page.evaluate(f"tmSet({mins})")
                page.wait_for_timeout(20)

            # Also exercise #tmsl slider input directly.
            page.evaluate(
                """() => {
                    var sl = document.getElementById("tmsl");
                    sl.value = "360";
                    sl.oninput();
                }"""
            )
            page.wait_for_timeout(120)

            # Verify the cyan Time Machine overlay line renders at the expected Y coordinate.
            cyan_360 = page.evaluate(
                """() => {
                    var ty = fY(Math.max(0, Math.min(F.mins, F.mins - (F.t1 - TM.t) / 60)));
                    var c = document.getElementById("field");
                    var x = c.getContext("2d");
                    var px = x.getImageData(100, Math.floor(ty) + 1, 1, 1).data;
                    return {ty: ty, r: px[0], g: px[1], b: px[2], a: px[3]};
                }"""
            )
            self.assertGreater(cyan_360["g"], 150, f"Expected cyan overlay at 360m, got {cyan_360}")
            self.assertGreater(cyan_360["b"], 150, f"Expected cyan overlay at 360m, got {cyan_360}")

            # Capture optional screenshot while Time Machine overlay is visible in Field view.
            if screenshot_path:
                page.screenshot(path=screenshot_path)

            # Exercise #tmpb playback for ~900ms (3+ 250ms ticks) then pause.
            page.evaluate('document.getElementById("tmpb").click()')
            page.wait_for_timeout(900)
            page.evaluate('document.getElementById("tmpb").click()')

            # Confirm the overlay moved to a deeper timestamp during playback.
            cyan_after_play = page.evaluate(
                """() => {
                    var ty = fY(Math.max(0, Math.min(F.mins, F.mins - (F.t1 - TM.t) / 60)));
                    var c = document.getElementById("field");
                    var x = c.getContext("2d");
                    var px = x.getImageData(100, Math.floor(ty) + 1, 1, 1).data;
                    return {ty: ty, r: px[0], g: px[1], b: px[2], a: px[3]};
                }"""
            )
            self.assertGreater(
                cyan_after_play["g"],
                150,
                f"Expected cyan overlay after playback, got {cyan_after_play}",
            )
            self.assertGreater(
                cyan_after_play["b"],
                150,
                f"Expected cyan overlay after playback, got {cyan_after_play}",
            )
            self.assertNotAlmostEqual(
                cyan_360["ty"],
                cyan_after_play["ty"],
                places=1,
                msg="Expected Time Machine overlay Y position to advance during playback",
            )

            # Even if fieldLoop() is invoked directly while active, FRAF guard prevents stacking.
            page.evaluate("fieldLoop(); fieldLoop();")
            page.wait_for_timeout(80)

            stats = page.evaluate("window.__fieldRafStats")
            self.assertEqual(
                stats["maxPendingField"],
                1,
                f"Expected at most 1 pending fieldLoop rAF handle, got stats={stats}",
            )
            self.assertEqual(
                stats["pendingCount"],
                1,
                f"Expected exactly 1 active fieldLoop rAF handle in Field view, got stats={stats}",
            )

            # Switching away from Field view must clear FRAF and stop the loop cleanly.
            page.evaluate('setView("hud")')
            page.wait_for_timeout(120)
            after_leave = page.evaluate(
                "({fraf: FRAF, pending: window.__fieldRafStats.pendingCount})"
            )
            self.assertEqual(after_leave["fraf"], 0)
            self.assertEqual(after_leave["pending"], 0)

            # Returning to live clears TM.on cleanly.
            page.evaluate("tmLive()")
            tm_on = page.evaluate("TM.on")
            self.assertFalse(tm_on)

            browser.close()


if __name__ == "__main__":
    unittest.main()
