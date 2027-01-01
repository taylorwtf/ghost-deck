import functools
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import unittest
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

try:
    from playwright.sync_api import sync_playwright
except Exception:
    sync_playwright = None


REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")
OP_MARKER = "// ================= NG12-NG15: OPERATOR RIG, GROK STUDIO & TACTILE AUDIO ================="


def _extract_operator_iife():
    with open(INDEX_HTML, "r", encoding="utf-8") as fh:
        html = fh.read()
    start = html.index(OP_MARKER)
    end = html.index("</script>", start)
    return html[start:end]


class _CachedAssetsHandler(SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def end_headers(self):
        if self.path.startswith("/assets/"):
            fp = self.translate_path(self.path)
            if os.path.isfile(fp):
                st = os.stat(fp)
                etag = '"' + hashlib.md5(f"{int(st.st_mtime)}-{st.st_size}".encode()).hexdigest() + '"'
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "public, max-age=86400")
        super().end_headers()


def _install_api_stubs(page):
    def handle_api(route):
        url = route.request.url
        if "/api/operator/" in url:
            route.fallback()
            return
        route.fulfill(status=200, content_type="application/json", body="{}")

    page.route("**/api/**", handle_api)


class TestOperatorPortraitLoadingUnit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.iife_src = _extract_operator_iife()
        cls.node_bin = shutil.which("node")

    def test_es5_syntax_and_no_timestamp_cache_busting(self):
        self.assertNotIn('"t="+Date.now()', self.iife_src)
        self.assertNotIn("'t='+Date.now()", self.iife_src)
        self.assertNotRegex(self.iife_src, r"\b(?:let|const)\s+")
        self.assertNotIn("=>", self.iife_src)
        self.assertNotIn("`", self.iife_src)

        acorn_bin = shutil.which("acorn")
        if not acorn_bin and os.path.isfile("/opt/npm-tools/node_modules/.bin/acorn"):
            acorn_bin = "/opt/npm-tools/node_modules/.bin/acorn"
        if acorn_bin:
            proc = subprocess.run(
                [acorn_bin, "--ecma5", "--silent"],
                input=self.iife_src,
                text=True,
                capture_output=True,
                timeout=10,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"Operator IIFE failed acorn --ecma5 check: {proc.stderr}",
            )

    def test_mocked_image_caching_dedup_race_guards_and_error_retry(self):
        if not self.node_bin:
            self.skipTest("node is required for mocked Image harness")

        driver = (
            "var window = {};\n"
            "var VIEW = 'hud';\n"
            "var HUD_CONS = [], HUD_HOVER = null, DRAWK = null, DW = null;\n"
            "var toasts = [], sfxLog = [], images = [], drawTexts = [], drawImages = [];\n"
            "var rafCb = null;\n"
            "var pendingList = [], pendingSelect = [], pendingGen = [];\n"
            "function toast(m){ toasts.push(String(m)); }\n"
            "function sfx(k){ sfxLog.push(String(k)); }\n"
            "function esc(s){ return String(s||''); }\n"
            "function setFieldError(el,errEl,msg){ if(errEl) errEl.textContent=msg; }\n"
            "function clearFieldError(el,errEl){ if(errEl) errEl.textContent=''; }\n"
            "function requestAnimationFrame(cb){ rafCb = cb; return 1; }\n"
            "function Image(){ this.onload=null; this.onerror=null; this.src=''; this.naturalWidth=120; this.naturalHeight=120; images.push(this); }\n"
            "var fakeCtx = {\n"
            "  clearRect:function(){}, strokeStyle:'', lineWidth:1, beginPath:function(){}, moveTo:function(){}, lineTo:function(){}, stroke:function(){},\n"
            "  fillStyle:'', font:'', textAlign:'left', save:function(){}, restore:function(){}, fillRect:function(){},\n"
            "  drawImage:function(img){ drawImages.push(img.src); },\n"
            "  fillText:function(txt){ drawTexts.push(String(txt)); }\n"
            "};\n"
            "var biSetSrcLog = [];\n"
            "var bootOpImgEl = {\n"
            "  style: {display: 'none'},\n"
            "  _src: '',\n"
            "  getAttribute: function(k){ return k === 'src' ? this._src : null; },\n"
            "  setAttribute: function(k, v){ if(k === 'src'){ this._src = String(v); biSetSrcLog.push(String(v)); } }\n"
            "};\n"
            "var els = {\n"
            "  opRoster: {innerHTML:'', querySelectorAll:function(){return [];}},\n"
            "  opGenStat: {textContent:''},\n"
            "  opPrompt: {value:'neon operative', addEventListener:function(){}},\n"
            "  opName: {value:'KESTREL'},\n"
            "  opKey: {value:''},\n"
            "  opPromptErr: {textContent:''},\n"
            "  opGoBtn: {textContent:'GENERATE WITH GROK', disabled:false, onclick:null},\n"
            "  opBtn: {onclick:null}, opDrawer: {style:{display:'none'}}, opCycleBtn: {onclick:null},\n"
            "  opCanvas: {width:276, height:316, getContext:function(){return fakeCtx;}},\n"
            "  bootOpName: {textContent:''}, bootOpTag: {textContent:''}, bootOpStat: {textContent:''},\n"
            "  opTitle: {textContent:''}, opSrc: {textContent:''},\n"
            "  bootVid: {style:{}, getAttribute:function(){return '';}, setAttribute:function(){}, pause:function(){}, load:function(){}, play:function(){}},\n"
            "  bootOpImg: bootOpImgEl\n"
            "};\n"
            "function $(id){ return Object.prototype.hasOwnProperty.call(els, id) ? els[id] : null; }\n"
            "var document = { querySelectorAll: function(){ return []; }, hidden: false };\n"
            "function fetch(url, opts){\n"
            "  if(url === '/api/operator/list'){\n"
            "    return new Promise(function(resolve, reject){ pendingList.push({resolve:resolve, reject:reject}); });\n"
            "  }\n"
            "  if(url === '/api/operator/select'){\n"
            "    return new Promise(function(resolve, reject){ pendingSelect.push({body:JSON.parse(opts.body), resolve:resolve, reject:reject}); });\n"
            "  }\n"
            "  if(url === '/api/operator/generate'){\n"
            "    return new Promise(function(resolve, reject){ pendingGen.push({resolve:resolve, reject:reject}); });\n"
            "  }\n"
            "  return Promise.reject(new Error('unexpected '+url));\n"
            "}\n"
            "function okJson(obj){ return {ok:true, status:200, json:function(){ return Promise.resolve(obj); }}; }\n"
            + self.iife_src
            + "\n"
            "var OP_A = {name:'RECON01', portrait:'/assets/operator_hud.webp', video:'', source:'local'};\n"
            "var OP_B = {name:'VANGUARD', portrait:'/assets/operator_rig.webp', video:'', source:'local'};\n"
            "var OP_C = {name:'SPECTRE', portrait:'/assets/grok_1700000001.png', video:'', source:'grok'};\n"
            "var OP_GEN = {name:'KESTREL', portrait:'/assets/grok_1700000099.png', video:'', source:'grok'};\n"
            "var OP_EMPTY = {name:'GHOST', portrait:'', video:'', source:'local'};\n"
            "function flush(){ return new Promise(function(r){ setTimeout(r, 20); }); }\n"
            "var out = {};\n"
            "// 1. Initial load: direct URL, no ?t= cache buster\n"
            "pendingList.shift().resolve(okJson({active:OP_A, items:[OP_A, OP_B, OP_C], grok_ready:true}));\n"
            "flush().then(function(){\n"
            "  out.initImgSrcs = images.map(function(im){ return im.src; });\n"
            "  out.initBiSetLog = biSetSrcLog.slice();\n"
            "  images[0].onload();\n"
            "  // 2. Open drawer with unchanged portrait -> zero new Image() and zero new bootOpImg setAttribute\n"
            "  window.openOpDrawer();\n"
            "  pendingList.shift().resolve(okJson({active:OP_A, items:[OP_A, OP_B, OP_C], grok_ready:true}));\n"
            "  return flush();\n"
            "}).then(function(){\n"
            "  out.imgCountAfterDrawerOpen = images.length;\n"
            "  out.biSetCountAfterDrawerOpen = biSetSrcLog.length;\n"
            "  // 3. Generate with Grok -> applyOperator + loadOperators(true, true) loads generated portrait ONCE\n"
            "  var imgBeforeGen = images.length;\n"
            "  var biBeforeGen = biSetSrcLog.length;\n"
            "  els.opGoBtn.onclick();\n"
            "  pendingGen.shift().resolve(okJson({ok:true, active:OP_GEN}));\n"
            "  return flush().then(function(){\n"
            "    pendingList.shift().resolve(okJson({active:OP_GEN, items:[OP_A, OP_B, OP_C, OP_GEN], grok_ready:true}));\n"
            "    return flush();\n"
            "  }).then(function(){\n"
            "    out.genNewImgSrcs = images.slice(imgBeforeGen).map(function(im){ return im.src; });\n"
            "    out.genNewBiSetLog = biSetSrcLog.slice(biBeforeGen);\n"
            "    images[images.length - 1].onload();\n"
            "  });\n"
            "}).then(function(){\n"
            "  // 4. Rapid #opCycleBtn clicks with out-of-order /api/operator/select + out-of-order Image.onload\n"
            "  els.opCycleBtn.onclick();\n"
            "  var sel1 = pendingSelect.shift();\n"
            "  els.opCycleBtn.onclick();\n"
            "  var sel2 = pendingSelect.shift();\n"
            "  // Second response arrives first (OP_B), then stale first response (OP_A) arrives late\n"
            "  sel2.resolve(okJson({ok:true, active:OP_B}));\n"
            "  return flush().then(function(){\n"
            "    var imgB = images[images.length - 1];\n"
            "    sel1.resolve(okJson({ok:true, active:OP_A}));\n"
            "    return flush().then(function(){\n"
            "      out.titleAfterStaleSelect = els.opTitle.textContent;\n"
            "      // Now trigger another switch to OP_C before OP_B finishes loading\n"
            "      els.opCycleBtn.onclick();\n"
            "      pendingSelect.shift().resolve(okJson({ok:true, active:OP_C}));\n"
            "      return flush().then(function(){\n"
            "        var imgC = images[images.length - 1];\n"
            "        // OP_C loads first, then stale OP_B onload fires late -> must be ignored\n"
            "        imgC.onload();\n"
            "        imgB.onload();\n"
            "        drawImages = []; drawTexts = [];\n"
            "        rafCb();\n"
            "        out.drawnAfterStaleOnload = drawImages.slice();\n"
            "        // Stale OP_B onerror must also be ignored\n"
            "        imgB.onerror();\n"
            "        drawImages = []; drawTexts = [];\n"
            "        rafCb();\n"
            "        out.drawnAfterStaleOnerror = drawImages.slice();\n"
            "        out.textsAfterStaleOnerror = drawTexts.slice();\n"
            "      });\n"
            "    });\n"
            "  });\n"
            "}).then(function(){\n"
            "  // 5. Current image error -> PORTRAIT UNAVAILABLE, then drawer reopen retries & recovers\n"
            "  var imgC = images[images.length - 1];\n"
            "  imgC.onerror();\n"
            "  drawImages = []; drawTexts = [];\n"
            "  rafCb();\n"
            "  out.textsOnError = drawTexts.slice();\n"
            "  out.drawnOnError = drawImages.slice();\n"
            "  var countBeforeRetry = images.length;\n"
            "  window.openOpDrawer();\n"
            "  pendingList.shift().resolve(okJson({active:OP_C, items:[OP_A, OP_B, OP_C, OP_GEN], grok_ready:true}));\n"
            "  return flush().then(function(){\n"
            "    out.retriedImgCount = images.length - countBeforeRetry;\n"
            "    images[images.length - 1].onload();\n"
            "    drawImages = []; drawTexts = [];\n"
            "    rafCb();\n"
            "    out.drawnAfterRetry = drawImages.slice();\n"
            "  });\n"
            "}).then(function(){\n"
            "  // 6. Empty portrait clears state and renders PORTRAIT UNAVAILABLE\n"
            "  window.openOpDrawer();\n"
            "  pendingList.shift().resolve(okJson({active:OP_EMPTY, items:[OP_EMPTY], grok_ready:true}));\n"
            "  return flush().then(function(){\n"
            "    drawImages = []; drawTexts = [];\n"
            "    rafCb();\n"
            "    out.biDisplayOnEmpty = bootOpImgEl.style.display;\n"
            "    out.textsOnEmpty = drawTexts.slice();\n"
            "    out.drawnOnEmpty = drawImages.slice();\n"
            "    console.log(JSON.stringify(out));\n"
            "  });\n"
            "});\n"
        )

        proc = subprocess.run(
            [self.node_bin, "-e", driver],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        out = json.loads(proc.stdout.strip())

        self.assertEqual(out["initImgSrcs"], ["/assets/operator_hud.webp"])
        self.assertEqual(out["initBiSetLog"], ["/assets/operator_hud.webp"])
        self.assertEqual(out["imgCountAfterDrawerOpen"], 1)
        self.assertEqual(out["biSetCountAfterDrawerOpen"], 1)

        self.assertEqual(out["genNewImgSrcs"], ["/assets/grok_1700000099.png"])
        self.assertEqual(out["genNewBiSetLog"], ["/assets/grok_1700000099.png"])

        self.assertEqual(out["titleAfterStaleSelect"], "OP · VANGUARD")
        self.assertEqual(out["drawnAfterStaleOnload"], ["/assets/grok_1700000001.png"])
        self.assertEqual(out["drawnAfterStaleOnerror"], ["/assets/grok_1700000001.png"])
        self.assertNotIn("PORTRAIT UNAVAILABLE", out["textsAfterStaleOnerror"])

        self.assertIn("PORTRAIT UNAVAILABLE", out["textsOnError"])
        self.assertNotIn("LOADING OPERATOR...", out["textsOnError"])
        self.assertEqual(out["drawnOnError"], [])
        self.assertEqual(out["retriedImgCount"], 1)
        self.assertEqual(out["drawnAfterRetry"], ["/assets/grok_1700000001.png"])

        self.assertEqual(out["biDisplayOnEmpty"], "none")
        self.assertIn("PORTRAIT UNAVAILABLE", out["textsOnEmpty"])
        self.assertEqual(out["drawnOnEmpty"], [])


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestOperatorPortraitLoadingBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        handler = functools.partial(_CachedAssetsHandler, directory=DECK_DIR)
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.port = cls.httpd.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}/index.html"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(headless=True)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def test_browser_caches_portraits_dedups_gen_and_shows_unavailable_on_error(self):
        ctx = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = ctx.new_page()
        errors = []
        portrait_reqs = []
        fail_grok = {"fail": False}

        page.on("pageerror", lambda err: errors.append(str(err)))
        page.on(
            "console",
            lambda msg: errors.append(msg.text)
            if msg.type == "error"
            and "/ws" not in msg.text
            and "Failed to load resource" not in msg.text
            else None,
        )
        page.on(
            "request",
            lambda req: portrait_reqs.append(req.url)
            if "/assets/" in req.url and (".webp" in req.url or ".png" in req.url)
            else None,
        )

        page.add_init_script(
            """
            (function() {
                window.__opImgLoads = [];
                window.__opCanvasTexts = [];
                window.__opDrawSrcs = [];
                var OrigImage = window.Image;
                window.Image = function() {
                    var im = new OrigImage();
                    var origDesc = Object.getOwnPropertyDescriptor(HTMLImageElement.prototype, "src");
                    if (origDesc && origDesc.set) {
                        Object.defineProperty(im, "src", {
                            configurable: true,
                            get: function() { return origDesc.get.call(this); },
                            set: function(v) {
                                window.__opImgLoads.push(String(v));
                                return origDesc.set.call(this, v);
                            }
                        });
                    }
                    return im;
                };
                var origFillText = CanvasRenderingContext2D.prototype.fillText;
                CanvasRenderingContext2D.prototype.fillText = function(txt) {
                    if (this.canvas && this.canvas.id === "opCanvas") {
                        window.__opCanvasTexts.push(String(txt));
                    }
                    return origFillText.apply(this, arguments);
                };
                var origDrawImage = CanvasRenderingContext2D.prototype.drawImage;
                CanvasRenderingContext2D.prototype.drawImage = function(img) {
                    if (this.canvas && this.canvas.id === "opCanvas" && img && img.src) {
                        window.__opDrawSrcs.push(String(img.src));
                    }
                    return origDrawImage.apply(this, arguments);
                };
            })();
            """
        )
        _install_api_stubs(page)

        op_hud = {
            "name": "RECON01",
            "portrait": "/assets/operator_hud.webp",
            "video": "",
            "source": "local",
        }
        op_gen = {
            "name": "KESTREL",
            "portrait": "/assets/operator_rig.webp",
            "video": "",
            "source": "grok",
        }
        op_broken = {
            "name": "BROKEN",
            "portrait": "/assets/grok_fail_test.png",
            "video": "",
            "source": "grok",
        }
        state = {"active": op_hud, "items": [op_hud, op_broken]}

        def handle_op_api(route):
            url = route.request.url
            if "/api/operator/list" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(
                        {"active": state["active"], "items": state["items"], "grok_ready": True}
                    ),
                )
            elif "/api/operator/generate" in url:
                state["active"] = op_gen
                if op_gen not in state["items"]:
                    state["items"].append(op_gen)
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"ok": True, "active": op_gen}),
                )
            elif "/api/operator/select" in url:
                payload = json.loads(route.request.post_data or "{}")
                for it in state["items"]:
                    if it["portrait"] == payload.get("portrait"):
                        state["active"] = it
                        break
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"ok": True, "active": state["active"]}),
                )
            else:
                route.fallback()

        page.route("**/api/operator/**", handle_op_api)
        page.route(
            "**/assets/grok_fail_test.png**",
            lambda route: route.abort() if fail_grok["fail"] else route.continue_(),
        )

        try:
            page.goto(f"{self.base_url}?boot=0", wait_until="domcontentloaded")
            page.wait_for_selector("#enterB", timeout=5000)
            page.evaluate("() => { var b = document.getElementById('bootz'); if (b && b.parentNode) b.parentNode.removeChild(b); }")
            page.wait_for_function("() => window.__opDrawSrcs.length > 0", timeout=5000)

            # Open drawer -> unchanged active portrait must not trigger another Image load.
            before_open = len(page.evaluate("() => window.__opImgLoads"))
            page.click("#opBtn")
            page.wait_for_function(
                "() => document.getElementById('opDrawer').style.display === 'block'",
                timeout=3000,
            )
            page.wait_for_timeout(200)
            self.assertEqual(len(page.evaluate("() => window.__opImgLoads")), before_open)

            # Generate with Grok -> applyOperator + loadOperators(true, true) must load generated portrait once.
            before_gen = len(page.evaluate("() => window.__opImgLoads"))
            page.fill("#opPrompt", "tactical cyber scout")
            page.click("#opGoBtn")
            page.wait_for_function(
                "() => document.getElementById('opTitle').textContent === 'OP · KESTREL'",
                timeout=3000,
            )
            page.wait_for_function(
                "() => window.__opDrawSrcs.some(function(s){ return s.indexOf('operator_rig.webp') >= 0; })",
                timeout=3000,
            )
            page.wait_for_timeout(200)
            gen_loads = page.evaluate("() => window.__opImgLoads.slice()")[before_gen:]
            self.assertEqual(gen_loads, ["/assets/operator_rig.webp"])

            # Select broken portrait -> PORTRAIT UNAVAILABLE rendered on opCanvas.
            fail_grok["fail"] = True
            page.evaluate("() => { window.__opCanvasTexts = []; }")
            page.click('#opRoster .op-card[data-idx="1"]')
            page.wait_for_function(
                "() => window.__opCanvasTexts.some(function(t){ return t.indexOf('PORTRAIT UNAVAILABLE') >= 0; })",
                timeout=3000,
            )

            # No portrait request ever contained a ?t= / &t= cache-buster.
            self.assertEqual(
                [u for u in portrait_reqs if "t=" in u],
                [],
                f"Unexpected cache-busting query param in portrait requests: {portrait_reqs}",
            )
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
