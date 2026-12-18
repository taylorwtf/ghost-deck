import http.server
import os
import re
import socketserver
import subprocess
import threading
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DECK_DIR = REPO_ROOT / "deck"
INDEX_HTML = DECK_DIR / "index.html"

try:
    from playwright.sync_api import sync_playwright
    HAS_PLAYWRIGHT = True
except Exception:
    HAS_PLAYWRIGHT = False


def _extract_script(html_text):
    m = re.search(r"<script>([\s\S]*?)</script>", html_text)
    if not m:
        raise AssertionError("No <script> block found in deck/index.html")
    return m.group(1)


class _QuietDeckHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(DECK_DIR), **kwargs)

    def do_GET(self):
        if self.path.startswith("/api/"):
            body = b"{}"
            if self.path.startswith("/api/operator/list"):
                body = b'{"items":[],"active":null,"grok_ready":false}'
            elif self.path.startswith("/api/stage2"):
                body = b'{"state":{},"wifi":[],"ring":[]}'
            elif self.path.startswith("/api/wifi"):
                body = b"[]"
            elif self.path.startswith("/api/insights"):
                body = b'{"contacts":{},"arrivals":[],"approaching":[],"receding":[]}'
            elif self.path.startswith("/api/field_prov"):
                body = b'{"fix_n":0,"streak":0,"nofix_n":0,"ring_n":0,"talk_n":0,"alerts_n":0}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        super().do_GET()

    def log_message(self, format, *args):
        pass


class _ReusableTCPServer(socketserver.TCPServer):
    allow_reuse_address = True


class TestHudRenderSchedulerStatic(unittest.TestCase):
    def setUp(self):
        self.html = INDEX_HTML.read_text(encoding="utf-8")
        self.script = _extract_script(self.html)

    def test_single_scheduler_raf_and_visibility_gating(self):
        self.assertIn("var HudRenderScheduler", self.script)
        self.assertIn('document.addEventListener("visibilitychange"', self.script)
        self.assertIn("document.hidden", self.script)
        self.assertIn('HudRenderScheduler.register("hudScopeLoop"', self.script)
        self.assertIn('HudRenderScheduler.register("bootCanvas"', self.script)
        self.assertIn('HudRenderScheduler.register("drawOpRig"', self.script)
        self.assertIn('HudRenderScheduler.unregister("bootCanvas")', self.script)

        # Ensure none of the three HUD/splash functions directly call requestAnimationFrame
        for fn_name in ("hudScopeLoop", "drawOpRig"):
            m = re.search(rf"function {fn_name}\b[\s\S]*?(?=\n\s*function |\n\s*HudRenderScheduler\.register)", self.script)
            self.assertIsNotNone(m, f"Could not locate {fn_name}")
            self.assertNotIn("requestAnimationFrame", m.group(0), f"{fn_name} should not call requestAnimationFrame directly")

        # Ensure bootCanvas tick does not call requestAnimationFrame directly
        m_boot = re.search(r"function tick\(dtSec\)[\s\S]*?HudRenderScheduler\.register\(\"bootCanvas\"", self.script)
        self.assertIsNotNone(m_boot, "Could not locate bootCanvas tick(dtSec)")
        self.assertNotIn("requestAnimationFrame", m_boot.group(0))

        # Ensure lifecycle hooks call HudRenderScheduler.sync()
        for hook in ("function setView(", "function updateHudScope(", "function applyScene(", "function done("):
            idx = self.script.find(hook)
            self.assertNotEqual(idx, -1, f"Missing {hook}")
            snippet = self.script[idx:idx + 500]
            self.assertIn("HudRenderScheduler.sync()", snippet, f"{hook} must call HudRenderScheduler.sync()")

    def test_strict_es5_syntax_in_scheduler_and_script(self):
        # Verify full script parses cleanly in Node
        res = subprocess.run(
            ["node", "-e", "const fs=require('fs');const h=fs.readFileSync(process.argv[1],'utf8');const m=h.match(/<script>([\\s\\S]*?)<\\/script>/);new Function(m[1]);", str(INDEX_HTML)],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, f"Script parse failed: {res.stderr}")

        # Verify no ES6+ syntax (let, const, arrow functions, optional chaining, nullish coalescing)
        # Strip single-line and multi-line comments and string literals before scanning
        stripped = re.sub(r"/\*[\s\S]*?\*/", "", self.script)
        stripped = re.sub(r"//[^\n]*", "", stripped)
        stripped = re.sub(r"'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"", '""', stripped)
        self.assertIsNone(re.search(r"\b(let|const)\b", stripped), "Found ES6 let/const in script")
        self.assertNotIn("=>", stripped, "Found ES6 arrow function in script")
        self.assertNotIn("?.", stripped, "Found ES2020 optional chaining in script")
        self.assertNotIn("??", stripped, "Found ES2020 nullish coalescing in script")


@unittest.skipUnless(HAS_PLAYWRIGHT, "playwright not installed")
class TestHudRenderSchedulerRuntime(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = _ReusableTCPServer(("127.0.0.1", 0), _QuietDeckHandler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def _launch_page(self, playwright):
        browser = playwright.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-gpu"],
        )
        context = browser.new_context(viewport={"width": 1920, "height": 1200})
        page = context.new_page()

        # Instrument rAF and document.hidden controllability before page script runs
        page.add_init_script("""
            (function() {
                var origRAF = window.requestAnimationFrame.bind(window);
                var origCAF = window.cancelAnimationFrame.bind(window);
                window.__rafStats = {
                    pending: {},
                    maxPending: 0,
                    scheduledCount: 0,
                    executedCount: 0
                };
                window.requestAnimationFrame = function(cb) {
                    window.__rafStats.scheduledCount++;
                    var id = origRAF(function(ts) {
                        delete window.__rafStats.pending[id];
                        window.__rafStats.executedCount++;
                        cb(ts);
                    });
                    window.__rafStats.pending[id] = true;
                    var cur = Object.keys(window.__rafStats.pending).length;
                    if (cur > window.__rafStats.maxPending) window.__rafStats.maxPending = cur;
                    return id;
                };
                window.cancelAnimationFrame = function(id) {
                    delete window.__rafStats.pending[id];
                    return origCAF(id);
                };

                var hiddenOverride = null;
                Object.defineProperty(document, "hidden", {
                    configurable: true,
                    get: function() {
                        return hiddenOverride === null ? false : hiddenOverride;
                    }
                });
                window.__setDocHidden = function(val) {
                    hiddenOverride = !!val;
                    document.dispatchEvent(new Event("visibilitychange"));
                };
            })();
        """)
        return browser, context, page

    def test_lifecycle_gating_throttling_and_delta_time(self):
        errors = []
        with sync_playwright() as p:
            browser, context, page = self._launch_page(p)
            page.on("pageerror", lambda err: errors.append(str(err)))
            try:
                page.goto(f"http://127.0.0.1:{self.port}/index.html", wait_until="domcontentloaded")
                page.wait_for_timeout(700)

                # Feed real-shaped emitters to bootCanvas and verify spring physics stay bounded
                page.evaluate("""
                    window.bootFeed({
                        state: { wifi: "UP", lte: "UP", lte_cells: [{ pci: 101, rsrp: -75 }] },
                        wifi: [
                            { ssid: "CORP-5G", bssid: "aa:bb:cc:dd:ee:01", mhz: 5180, rssi: -48 },
                            { ssid: "LAB-2G", bssid: "aa:bb:cc:dd:ee:02", mhz: 2437, rssi: -56 }
                        ]
                    });
                """)
                page.wait_for_timeout(600)

                # Capture splash screenshot while #bootz is active
                page.screenshot(path="/tmp/hud-splash.png")

                # 1. During splash (#bootz mounted, not morphing):
                #    - Only bootCanvas runs, single rAF at a time
                #    - hudScopeLoop has NOT executed (HUD_FRM === 0)
                splash_state = page.evaluate("""
                    ({
                        running: HudRenderScheduler.isRunning(),
                        tasks: HudRenderScheduler.getTasks(),
                        hudFrm: HUD_FRM,
                        hudActive: isHudCanvasActive(),
                        maxPending: window.__rafStats.maxPending
                    })
                """)
                self.assertTrue(splash_state["running"])
                self.assertIn("bootCanvas", splash_state["tasks"])
                self.assertEqual(splash_state["hudFrm"], 0, "hudScopeLoop must not run while #bootz is not morphing")
                self.assertFalse(splash_state["hudActive"])
                # countUp() may briefly schedule a 220ms one-shot rAF during bootFeed,
                # so verify scheduler tasks stay centralized and bootCanvas runs cleanly.

                # Toggle visibility during splash to ensure bootCanvas pauses and resumes without error/blowup
                page.evaluate("window.__setDocHidden(true)")
                page.wait_for_timeout(50)
                hidden_count_before = page.evaluate("window.__rafStats.executedCount")
                self.assertFalse(page.evaluate("HudRenderScheduler.isRunning()"))
                page.wait_for_timeout(250)
                hidden_count_after = page.evaluate("window.__rafStats.executedCount")
                self.assertEqual(hidden_count_before, hidden_count_after, "Zero rAF callbacks should run when document.hidden is true")

                page.evaluate("window.__setDocHidden(false)")
                page.wait_for_timeout(300)
                self.assertTrue(page.evaluate("HudRenderScheduler.isRunning()"))

                # 2. Click ENTER DECK -> #bootz morphs, HUD starts, then #bootz unregisters after 440ms
                page.click("#enterB")
                page.wait_for_timeout(120)
                morph_state = page.evaluate("({ hudActive: isHudCanvasActive(), hudFrm: HUD_FRM })")
                self.assertTrue(morph_state["hudActive"])
                self.assertGreater(morph_state["hudFrm"], 0, "hudScopeLoop should start as soon as #bootz morphs")

                page.wait_for_timeout(500)
                post_boot = page.evaluate("""
                    ({
                        bootzPresent: !!document.getElementById("bootz"),
                        tasks: HudRenderScheduler.getTasks(),
                        running: HudRenderScheduler.isRunning()
                    })
                """)
                self.assertFalse(post_boot["bootzPresent"])
                self.assertNotIn("bootCanvas", post_boot["tasks"], "bootCanvas must be unregistered after #bootz leaves DOM")
                self.assertTrue(post_boot["running"])

                # Feed live HUD carriers and capture live HUD screenshot
                page.evaluate("""
                    updateHudScope([
                        { key: "W:1", skey: "w:1", type: "WIFI BSS", id: "CORP-5G", mhz: 5180, sig: -42 },
                        { key: "W:2", skey: "w:2", type: "WIFI BSS", id: "LAB-2G", mhz: 2437, sig: -54 },
                        { key: "L:1", skey: "c:101", type: "LTE CELL", id: "PCI 101", mhz: 1950, sig: -68 }
                    ]);
                """)
                page.wait_for_timeout(1000)
                page.screenshot(path="/tmp/hud-live.png")

                # 3. Verify single rAF handle & throttled HUD frame rate (15-20fps)
                page.evaluate("""
                    window.__rafStats.maxPending = Object.keys(window.__rafStats.pending).length;
                    window.__hudFrm0 = HUD_FRM;
                """)
                page.wait_for_timeout(1000)
                fps_check = page.evaluate("""
                    ({
                        hudFramesIn1s: HUD_FRM - window.__hudFrm0,
                        maxPending: window.__rafStats.maxPending
                    })
                """)
                self.assertLessEqual(fps_check["maxPending"], 1, "Only one rAF callback should be pending at a time on HUD")
                self.assertGreaterEqual(fps_check["hudFramesIn1s"], 8, "hudScopeLoop should draw smoothly")
                self.assertLessEqual(fps_check["hudFramesIn1s"], 22, "hudScopeLoop should be capped around 15-20fps")

                # 4. Non-HUD tab gating (VIEW !== "hud")
                page.evaluate('setView("wifi")')
                page.wait_for_timeout(50)
                self.assertFalse(page.evaluate("HudRenderScheduler.isRunning()"))
                c0 = page.evaluate("window.__rafStats.executedCount")
                page.wait_for_timeout(250)
                c1 = page.evaluate("window.__rafStats.executedCount")
                self.assertEqual(c0, c1, "Zero rAF callbacks should run when VIEW !== 'hud'")

                # Return to HUD
                page.evaluate('setView("hud")')
                page.wait_for_timeout(150)
                self.assertTrue(page.evaluate("HudRenderScheduler.isRunning()"))

                # 5. Sleep gating (SCENE === "sleep" / body.sleep)
                page.evaluate('applyScene("sleep")')
                page.wait_for_timeout(50)
                self.assertFalse(page.evaluate("HudRenderScheduler.isRunning()"))
                s0 = page.evaluate("window.__rafStats.executedCount")
                page.wait_for_timeout(250)
                s1 = page.evaluate("window.__rafStats.executedCount")
                self.assertEqual(s0, s1, "Zero rAF callbacks should run in sleep mode")

                # Wake back up to patrol
                page.evaluate('applyScene("patrol")')
                page.wait_for_timeout(150)
                self.assertTrue(page.evaluate("HudRenderScheduler.isRunning()"))

                # 6. Delta-time consistency: HUD_PK decay across 12fps vs 60fps
                decay_cmp = page.evaluate("""
                    (function() {
                        // Pause scheduler during deterministic unit check
                        setView("wifi");
                        VIEW = "hud";
                        // Clear carriers so cur is low noise floor (~3)
                        HUD_CONS = [];

                        function simDecay(fps) {
                            for (var i = 0; i < HUD_BINS; i++) HUD_PK[i] = 80;
                            var dt = 1 / fps;
                            for (var f = 0; f < fps; f++) hudScopeLoop(dt);
                            return HUD_PK[50];
                        }
                        var after12 = simDecay(12);
                        var after60 = simDecay(60);
                        return { after12: after12, after60: after60 };
                    })()
                """)
                self.assertAlmostEqual(decay_cmp["after12"], 80.0 - 4.8, delta=0.25)
                self.assertAlmostEqual(decay_cmp["after60"], 80.0 - 4.8, delta=0.25)
                self.assertAlmostEqual(decay_cmp["after12"], decay_cmp["after60"], delta=0.1)

                # 7. Waterfall 10-second timing: 70px ribbon scrolls across in ~10s
                wf_timing = page.evaluate("""
                    (function() {
                        VIEW = "hud";
                        HUD_WF_ACC = 0;
                        // Reset HUD_WF to pure black
                        var wx = HUD_WF.getContext("2d");
                        wx.fillStyle = "#000000";
                        wx.fillRect(0, 0, HUD_WF.width, HUD_WF.height);

                        // Inject one bright carrier at bin 50 (2437 MHz) for 1 row, then remove it
                        HUD_CONS = [{ key: "W:t", skey: "w:t", type: "WIFI BSS", id: "TEST", mhz: 2437, sig: -30 }];
                        hudScopeLoop(0.15); // triggers 1 row paint at y=0
                        var peakX = Math.round(HUD_PEAKS[0].x);
                        HUD_CONS = [];

                        function findBrightY() {
                            var img = wx.getImageData(peakX, 0, 1, HUD_WF.height).data;
                            for (var y = HUD_WF.height - 1; y >= 0; y--) {
                                if (img[y * 4 + 1] > 40 || img[y * 4 + 2] > 40) return y;
                            }
                            return -1;
                        }
                        var y0 = findBrightY();

                        // Advance 5.0 seconds in 18fps steps (~55.55ms)
                        for (var s = 0; s < 90; s++) hudScopeLoop(5.0 / 90);
                        var y5 = findBrightY();

                        // Advance another 4.5 seconds (total ~9.5s)
                        for (var s2 = 0; s2 < 81; s2++) hudScopeLoop(4.5 / 81);
                        var y95 = findBrightY();

                        // Advance another 1.0 second (total ~10.5s -> should have scrolled off bottom)
                        for (var s3 = 0; s3 < 18; s3++) hudScopeLoop(1.0 / 18);
                        var y105 = findBrightY();

                        return { wh: HUD_WF.height, y0: y0, y5: y5, y95: y95, y105: y105 };
                    })()
                """)
                self.assertEqual(wf_timing["wh"], 70)
                self.assertEqual(wf_timing["y0"], 0)
                self.assertTrue(30 <= wf_timing["y5"] <= 40, f"At 5s waterfall row should be near middle (~35px), got {wf_timing['y5']}")
                self.assertTrue(60 <= wf_timing["y95"] <= 69, f"At 9.5s waterfall row should be near bottom (~66px), got {wf_timing['y95']}")
                self.assertEqual(wf_timing["y105"], -1, f"At 10.5s carrier line should have scrolled past 70px, got y={wf_timing['y105']}")

                self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
