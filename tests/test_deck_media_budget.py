#!/usr/bin/env python3
"""Tests for deck/assets/ media budget, asset integrity, and static range serving."""

import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
ASSETS_DIR = os.path.join(DECK_DIR, "assets")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402

ASSET_BUDGET_BYTES = 600 * 1024  # 600 KiB strict cap


def _mp4_top_level_boxes(path):
    boxes = []
    with open(path, "rb") as fh:
        data = fh.read()
    pos = 0
    while pos + 8 <= len(data):
        size, kind = struct.unpack(">I4s", data[pos : pos + 8])
        if size == 0:
            boxes.append(kind.decode("latin1"))
            break
        if size == 1 and pos + 16 <= len(data):
            size = struct.unpack(">Q", data[pos + 8 : pos + 16])[0]
        if size < 8:
            break
        boxes.append(kind.decode("latin1"))
        pos += size
    return boxes


class TestDeckMediaBudget(unittest.TestCase):
    def test_assets_total_size_under_budget(self):
        self.assertTrue(os.path.isdir(ASSETS_DIR), "deck/assets directory must exist")
        total = 0
        files = []
        for root, _, names in os.walk(ASSETS_DIR):
            for name in names:
                fp = os.path.join(root, name)
                sz = os.path.getsize(fp)
                total += sz
                files.append((name, sz))
        self.assertGreater(len(files), 0, "deck/assets must not be empty")
        self.assertLessEqual(
            total,
            ASSET_BUDGET_BYTES,
            f"deck/assets/ total size {total} bytes exceeds budget {ASSET_BUDGET_BYTES} bytes: {files}",
        )

    def test_referenced_default_assets_exist(self):
        with open(os.path.join(DECK_DIR, "index.html"), "r", encoding="utf-8") as fh:
            html = fh.read()
        html_refs = set(re.findall(r'/assets/([A-Za-z0-9._-]+)', html))
        self.assertIn("operator_splash.mp4", html_refs)
        self.assertIn("operator_rig.webp", html_refs)
        self.assertNotIn("operator_rig.png", html_refs)
        for name in html_refs:
            self.assertTrue(
                os.path.isfile(os.path.join(ASSETS_DIR, name)),
                f"Asset referenced in deck/index.html is missing: {name}",
            )

        with open(os.path.join(DECK_DIR, "deck_server.py"), "r", encoding="utf-8") as fh:
            server_src = fh.read()
        self.assertIn("'/assets/operator_splash.mp4'", server_src)
        self.assertIn("'/assets/operator_hud.webp'", server_src)
        self.assertTrue(os.path.isfile(os.path.join(ASSETS_DIR, "operator_hud.webp")))

    def test_splash_video_has_faststart_moov_before_mdat(self):
        mp4_path = os.path.join(ASSETS_DIR, "operator_splash.mp4")
        boxes = _mp4_top_level_boxes(mp4_path)
        self.assertIn("moov", boxes)
        self.assertIn("mdat", boxes)
        self.assertLess(
            boxes.index("moov"),
            boxes.index("mdat"),
            f"Expected moov atom before mdat for faststart, got box order: {boxes}",
        )


class TestDeckAssetServingAndOperatorFallback(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_media_")
        self.assets_dir = os.path.join(self.tmpdir, "assets")
        shutil.copytree(ASSETS_DIR, self.assets_dir)
        with open(os.path.join(self.assets_dir, "sample.webm"), "wb") as fh:
            fh.write(b"\x1a\x45\xdf\xa3" + b"WEBM_TEST_PAYLOAD" * 8)

        self._orig_deck_dir = deck_server.DECK_DIR
        self._orig_token = deck_server.AUTH_TOKEN
        self.token = "media-test-token-0123456789abcdef"
        deck_server.DECK_DIR = self.tmpdir
        deck_server.AUTH_TOKEN = self.token

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        deck_server.DECK_DIR = self._orig_deck_dir
        deck_server.AUTH_TOKEN = self._orig_token
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get(self, path, headers=None):
        hdrs = {"Authorization": f"Bearer {self.token}"}
        if headers:
            hdrs.update(headers)
        req = urllib.request.Request(self.base_url + path, headers=hdrs, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read(), {k.lower(): v for k, v in resp.headers.items()}
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), {k.lower(): v for k, v in exc.headers.items()}

    def test_send_file_range_mime_etag_cache_and_206(self):
        expected_types = {
            "/assets/operator_splash.mp4": "video/mp4",
            "/assets/operator_rig.webp": "image/webp",
            "/assets/operator_hud.webp": "image/webp",
            "/assets/sample.webm": "video/webm",
        }
        for path, mime in expected_types.items():
            status, body, hdrs = self._get(path)
            self.assertEqual(status, 200, f"GET {path} failed")
            self.assertEqual(hdrs.get("content-type"), mime)
            self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
            self.assertEqual(hdrs.get("cache-control"), "public, max-age=86400")
            self.assertEqual(hdrs.get("accept-ranges"), "bytes")
            self.assertTrue(hdrs.get("etag"), f"Missing ETag on {path}")
            self.assertGreater(len(body), 0)

        # Conditional GET with matching ETag returns 304 Not Modified
        _, _, hdrs_full = self._get("/assets/operator_rig.webp")
        status_304, body_304, hdrs_304 = self._get(
            "/assets/operator_rig.webp",
            headers={"If-None-Match": hdrs_full["etag"]},
        )
        self.assertEqual(status_304, 304)
        self.assertEqual(body_304, b"")
        self.assertEqual(hdrs_304.get("etag"), hdrs_full["etag"])

        # Range request returns 206 Partial Content with accurate slice and headers
        mp4_path = os.path.join(self.assets_dir, "operator_splash.mp4")
        with open(mp4_path, "rb") as fh:
            mp4_bytes = fh.read()
        status_206, chunk, hdrs_206 = self._get(
            "/assets/operator_splash.mp4",
            headers={"Range": "bytes=0-1023"},
        )
        self.assertEqual(status_206, 206)
        self.assertEqual(hdrs_206.get("content-type"), "video/mp4")
        self.assertEqual(hdrs_206.get("x-content-type-options"), "nosniff")
        self.assertEqual(hdrs_206.get("cache-control"), "public, max-age=86400")
        self.assertTrue(hdrs_206.get("etag"))
        self.assertEqual(hdrs_206.get("content-range"), f"bytes 0-1023/{len(mp4_bytes)}")
        self.assertEqual(chunk, mp4_bytes[:1024])

    def test_operator_defaults_and_legacy_active_json_fallback(self):
        # Default list without active.json
        status, body, _ = self._get("/api/operator/list")
        self.assertEqual(status, 200)
        data = json.loads(body.decode("utf-8"))
        self.assertEqual(data["active"]["portrait"], "/assets/operator_hud.webp")
        self.assertEqual(data["active"]["video"], "/assets/operator_splash.mp4")
        by_portrait = {item["portrait"]: item for item in data["items"]}
        self.assertIn("/assets/operator_hud.webp", by_portrait)
        self.assertEqual(by_portrait["/assets/operator_hud.webp"]["video"], "/assets/operator_splash.mp4")

        # Legacy active.json pointing to removed operator_hud.png falls back to operator_hud.webp
        active_path = os.path.join(self.assets_dir, "active.json")
        with open(active_path, "w", encoding="utf-8") as fh:
            json.dump(
                {"id": "default", "name": "RECON01", "video": "/assets/operator_splash.mp4", "portrait": "/assets/operator_hud.png", "source": "local"},
                fh,
            )
        status, body, _ = self._get("/api/operator/list")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body.decode("utf-8"))["active"]["portrait"], "/assets/operator_hud.webp")

        # Legacy active.json pointing to removed operator_rig.png falls back to operator_rig.webp
        with open(active_path, "w", encoding="utf-8") as fh:
            json.dump({"id": "rig", "name": "RIG01", "video": "", "portrait": "/assets/operator_rig.png", "source": "local"}, fh)
        status, body, _ = self._get("/api/operator/list")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body.decode("utf-8"))["active"]["portrait"], "/assets/operator_rig.webp")

        # Existing Grok-generated PNG portrait is preserved untouched
        grok_png = os.path.join(self.assets_dir, "grok_1700000000.png")
        with open(grok_png, "wb") as fh:
            fh.write(b"\x89PNG\r\n\x1a\n")
        with open(active_path, "w", encoding="utf-8") as fh:
            json.dump({"id": "grok_1700000000", "name": "GROK-0000", "video": "", "portrait": "/assets/grok_1700000000.png", "source": "grok"}, fh)
        status, body, _ = self._get("/api/operator/list")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body.decode("utf-8"))["active"]["portrait"], "/assets/grok_1700000000.png")


class TestSplashVideoUrlAndLifecycle(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(os.path.join(DECK_DIR, "index.html"), "r", encoding="utf-8") as fh:
            cls.html = fh.read()

    def _assert_es5(self, src, label):
        for pattern, feat in [
            (r"\bconst\b", "const"),
            (r"\blet\b", "let"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
        ]:
            self.assertIsNone(
                re.search(pattern, src),
                f"ES5 violation ({feat}) found in {label}",
            )

    def test_boot_vid_uses_canonical_splash_url_without_query(self):
        m = re.search(r'<video\b[^>]*\bid="bootVid"[^>]*>', self.html)
        self.assertIsNotNone(m, "Missing #bootVid video element in deck/index.html")
        tag = m.group(0)
        src_m = re.search(r'\bsrc="([^"]+)"', tag)
        self.assertIsNotNone(src_m, "Missing src attribute on #bootVid")
        self.assertEqual(src_m.group(1), "/assets/operator_splash.mp4")
        self.assertNotIn("?", src_m.group(1))

    def test_done_pauses_boot_vid_and_enter_button_keeps_lock_sfx(self):
        start = self.html.index("function done(){")
        end = self.html.index("function leave(){done();}", start)
        done_src = self.html[start:end]
        self._assert_es5(done_src, "done()")
        self.assertIn('$("bootVid")', done_src)
        self.assertIn("bv.pause()", done_src)

        eb_start = self.html.index('var eb=$("enterB");')
        eb_end = self.html.index("// Wire tactile audio detents", eb_start)
        eb_src = self.html[eb_start:eb_end]
        self._assert_es5(eb_src, "#enterB click handler")
        self.assertIn('sfx("lock")', eb_src)
        self.assertNotIn("bv.pause()", eb_src)

        node_bin = shutil.which("node")
        if node_bin:
            driver = (
                "var exiting = false, morphing = false, morphStart = 0, W = 1920, H = 1200;\n"
                "var hudL = 0, hudR = 0, hudTop = 0, hudBot = 0;\n"
                "var cv = null, bz = {className: '', parentNode: {removeChild: function(){}}};\n"
                "var paused = 0;\n"
                "var els = {bootVid: {pause: function(){ paused++; }}};\n"
                "function $(id){ return Object.prototype.hasOwnProperty.call(els, id) ? els[id] : null; }\n"
                "function setView(){}\n"
                "function syncBootLayout(){}\n"
                "function relayTick(){}\n"
                "function stopAnim(){}\n"
                "var window = {};\n"
                "function setTimeout(){}\n"
                + done_src
                + "\ndone();\n"
                "done();\n"
                "console.log(JSON.stringify({paused: paused, className: bz.className}));\n"
            )
            proc = subprocess.run(
                [node_bin, "-e", driver],
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            )
            out = json.loads(proc.stdout.strip())
            self.assertEqual(out["paused"], 1)
            self.assertEqual(out["className"], "morph")

    def test_visibilitychange_gates_boot_vid_playback(self):
        m = re.search(
            r'document\.addEventListener\("visibilitychange",function\(\)\{[^\n]+\}\);',
            self.html,
        )
        self.assertIsNotNone(m, "Missing visibilitychange listener in deck/index.html")
        vis_src = m.group(0)
        self._assert_es5(vis_src, "visibilitychange listener")
        self.assertIn('$("bootVid")', vis_src)
        self.assertIn("bv.pause()", vis_src)
        self.assertIn("bv.play()", vis_src)

        node_bin = shutil.which("node")
        if node_bin:
            driver = (
                "var listener = null;\n"
                "var document = {\n"
                "  hidden: false,\n"
                "  addEventListener: function(ev, fn){ if(ev === 'visibilitychange') listener = fn; }\n"
                "};\n"
                "var VIEW = 'hud';\n"
                "function saveCache(){}\n"
                "function stopFieldLoop(){}\n"
                "function tickClock(){}\n"
                "function renderActiveView(){}\n"
                "function refreshStaleEndpoints(){}\n"
                "function startFieldLoop(){}\n"
                "var els = {};\n"
                "function $(id){ return Object.prototype.hasOwnProperty.call(els, id) ? els[id] : null; }\n"
                + vis_src
                + "\n"
                "var counts = {pause: 0, play: 0};\n"
                "function makeVid(display){\n"
                "  return {\n"
                "    style: {display: display},\n"
                "    pause: function(){ counts.pause++; },\n"
                "    play: function(){ counts.play++; return {catch: function(){}}; }\n"
                "  };\n"
                "}\n"
                "var results = {};\n"
                # 1) Hidden pauses #bootVid
                "els = {bootVid: makeVid('block'), bootz: {parentNode: {}, className: ''}};\n"
                "document.hidden = true; listener();\n"
                "results.hidden = {pause: counts.pause, play: counts.play};\n"
                # 2) Visible with mounted, non-morph #bootz and visible #bootVid resumes playback
                "document.hidden = false; listener();\n"
                "results.visible_active = {pause: counts.pause, play: counts.play};\n"
                # 3) Visible while #bootz has class morph does NOT resume
                "els.bootz.className = 'morph'; listener();\n"
                "results.visible_morph = {pause: counts.pause, play: counts.play};\n"
                # 4) Visible when #bootVid is hidden (static/no-video operator) does NOT resume
                "els = {bootVid: makeVid('none'), bootz: {parentNode: {}, className: ''}};\n"
                "listener();\n"
                "results.visible_hidden_vid = {pause: counts.pause, play: counts.play};\n"
                # 5) Visible after #bootz is unmounted does NOT resume
                "els = {bootVid: makeVid('block'), bootz: {parentNode: null, className: ''}};\n"
                "listener();\n"
                "results.visible_unmounted = {pause: counts.pause, play: counts.play};\n"
                "console.log(JSON.stringify(results));\n"
            )
            proc = subprocess.run(
                [node_bin, "-e", driver],
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            )
            out = json.loads(proc.stdout.strip())
            self.assertEqual(out["hidden"], {"pause": 1, "play": 0})
            self.assertEqual(out["visible_active"], {"pause": 1, "play": 1})
            self.assertEqual(out["visible_morph"], {"pause": 1, "play": 1})
            self.assertEqual(out["visible_hidden_vid"], {"pause": 1, "play": 1})
            self.assertEqual(out["visible_unmounted"], {"pause": 1, "play": 1})

    def test_apply_operator_skips_reload_for_default_and_gates_play_on_visibility(self):
        start = self.html.index("function applyOperator(op){")
        end = self.html.index("function renderRoster(){", start)
        fn_src = self.html[start:end]
        self._assert_es5(fn_src, "applyOperator()")
        self.assertIn("document.hidden", fn_src)

        node_bin = shutil.which("node")
        if node_bin:
            driver = (
                "var OP_STATE = {active: null, img: null, imgReady: false};\n"
                "var document = {hidden: false};\n"
                "var els = {};\n"
                "function $(id){ return Object.prototype.hasOwnProperty.call(els, id) ? els[id] : null; }\n"
                "function Image(){ this.onload = null; this.src = ''; }\n"
                + fn_src
                + "\n"
                "function runCase(initialSrc, hidden, bootz){\n"
                "  document.hidden = hidden;\n"
                "  var src = initialSrc, setCalls = 0, loadCalls = 0, playCalls = 0;\n"
                "  els = {\n"
                "    bootVid: {\n"
                "      style: {},\n"
                "      getAttribute: function(k){ return k === 'src' ? src : null; },\n"
                "      setAttribute: function(k, v){ if(k === 'src'){ src = v; setCalls++; } },\n"
                "      load: function(){ loadCalls++; },\n"
                "      play: function(){ playCalls++; return {catch: function(){}}; },\n"
                "      pause: function(){}\n"
                "    },\n"
                "    bootOpImg: {style: {}, src: ''}\n"
                "  };\n"
                "  if (bootz) els.bootz = bootz;\n"
                "  applyOperator({name: 'RECON01', portrait: '/assets/operator_hud.webp', video: '/assets/operator_splash.mp4', source: 'local'});\n"
                "  return {setCalls: setCalls, loadCalls: loadCalls, playCalls: playCalls};\n"
                "}\n"
                "var out = {\n"
                "  matching_visible: runCase('/assets/operator_splash.mp4', false, {parentNode: {}, className: ''}),\n"
                "  matching_hidden: runCase('/assets/operator_splash.mp4', true, {parentNode: {}, className: ''}),\n"
                "  matching_morph: runCase('/assets/operator_splash.mp4', false, {parentNode: {}, className: 'morph'}),\n"
                "  matching_unmounted: runCase('/assets/operator_splash.mp4', false, null),\n"
                "  different_visible: runCase('/assets/other.mp4', false, {parentNode: {}, className: ''})\n"
                "};\n"
                "console.log(JSON.stringify(out));\n"
            )
            proc = subprocess.run(
                [node_bin, "-e", driver],
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            )
            out = json.loads(proc.stdout.strip())
            self.assertEqual(out["matching_visible"], {"setCalls": 0, "loadCalls": 0, "playCalls": 1})
            self.assertEqual(out["matching_hidden"], {"setCalls": 0, "loadCalls": 0, "playCalls": 0})
            self.assertEqual(out["matching_morph"], {"setCalls": 0, "loadCalls": 0, "playCalls": 0})
            self.assertEqual(out["matching_unmounted"], {"setCalls": 0, "loadCalls": 0, "playCalls": 0})
            self.assertEqual(out["different_visible"], {"setCalls": 1, "loadCalls": 1, "playCalls": 1})


if __name__ == "__main__":
    unittest.main()
