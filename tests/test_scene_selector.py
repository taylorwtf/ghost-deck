"""Regression tests for #sceneRow click delegation, applyScene validation, and saved scene recovery."""

import functools
import json
import os
import re
import shutil
import subprocess
import threading
import unittest
from http.server import ThreadingHTTPServer

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

from tests.test_responsive_boot_and_field import (
    DECK_DIR,
    _QuietHandler,
    _install_api_stubs,
)

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX_HTML = os.path.join(REPO_ROOT, "deck", "index.html")


def _read_index_html():
    with open(INDEX_HTML, "r", encoding="utf-8") as fh:
        return fh.read()


def _extract_js_block(html, start_marker, end_marker):
    start = html.find(start_marker)
    if start < 0:
        raise AssertionError(f"Start marker not found in deck/index.html: {start_marker!r}")
    end = html.find(end_marker, start)
    if end < 0:
        raise AssertionError(f"End marker not found in deck/index.html: {end_marker!r}")
    return html[start:end]


def _extract_scene_block():
    html = _read_index_html()
    return _extract_js_block(
        html,
        "// ================= W5 SCENES =================",
        "// ================= W6 SHIFT REPORT =================",
    )


def _run_node(script_body):
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node not installed")
    proc = subprocess.run(
        [node, "-e", script_body],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"Node script failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return json.loads(proc.stdout.strip())


def _build_harness(initial_storage=None, initial_snd=False, initial_body_classes=None):
    scene_block = _extract_scene_block()
    storage_json = json.dumps(initial_storage or {})
    snd_js = "true" if initial_snd else "false"
    body_classes_json = json.dumps({c: True for c in (initial_body_classes or [])})
    return f"""
var _store = {storage_json};
var _setCalls = [];
var localStorage = {{
  getItem: function(k) {{
    return Object.prototype.hasOwnProperty.call(_store, k) ? _store[k] : null;
  }},
  setItem: function(k, v) {{
    _store[k] = String(v);
    _setCalls.push([k, String(v)]);
  }}
}};

var VIEW = "act";
var SND = {snd_js};
var viewCalls = [];
var sndClicks = 0;
function setView(v) {{ VIEW = v; viewCalls.push(v); }}
function openReport() {{}}
function tmSet() {{}}
function tmLive() {{}}

var bodyClasses = {body_classes_json};
var document = {{
  body: {{
    classList: {{
      toggle: function(name, force) {{
        if (force) bodyClasses[name] = true;
        else delete bodyClasses[name];
      }},
      contains: function(name) {{ return !!bodyClasses[name]; }}
    }}
  }}
}};

function makeEl(id, attrs, parentNode) {{
  return {{
    id: id || "",
    attrs: attrs || {{}},
    parentNode: parentNode || null,
    textContent: "",
    getAttribute: function(k) {{
      return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null;
    }}
  }};
}}

function makeTextNode(parentNode) {{
  return {{
    nodeType: 3,
    parentNode: parentNode || null
  }};
}}

var sceneRow = makeEl("sceneRow", {{}}, null);
var scenePrefixSpan = makeEl("", {{}}, sceneRow);
var scenePrefixText = makeTextNode(scenePrefixSpan);
var btnPatrol = makeEl("", {{"data-s": "patrol"}}, sceneRow);
var btnPatrolText = makeTextNode(btnPatrol);
var btnHunt = makeEl("", {{"data-s": "hunt"}}, sceneRow);
var btnHuntText = makeTextNode(btnHunt);
var btnSleep = makeEl("", {{"data-s": "sleep"}}, sceneRow);
var btnSleepText = makeTextNode(btnSleep);
var btnEmpty = makeEl("", {{"data-s": ""}}, sceneRow);
var btnBogus = makeEl("", {{"data-s": "bogus"}}, sceneRow);
var sceneLbl = makeEl("sceneLbl", {{}}, sceneRow);
var sceneLblText = makeTextNode(sceneLbl);

var sndBtn = {{
  click: function() {{
    sndClicks++;
    SND = !SND;
  }}
}};
var nightBtn = {{ click: function() {{}} }};

var domNodes = {{
  sceneRow: sceneRow,
  sceneLbl: sceneLbl,
  sndBtn: sndBtn,
  nightBtn: nightBtn
}};
function $(id) {{
  return domNodes[id] || null;
}}

{scene_block}

function snapshot() {{
  return {{
    SCENE: SCENE,
    stored: localStorage.getItem("deck_scene"),
    setCalls: _setCalls.slice(),
    label: sceneLbl.textContent,
    sleepClass: document.body.classList.contains("sleep"),
    nightClass: document.body.classList.contains("night"),
    VIEW: VIEW,
    viewCalls: viewCalls.slice(),
    SND: SND,
    sndClicks: sndClicks
  }};
}}
"""


class TestSceneSelectorEs5Guardrails(unittest.TestCase):
    def test_scene_block_is_es5_and_cleans_up_unused_map(self):
        snippet = _extract_scene_block()

        self.assertIn("isValidScene", snippet)
        self.assertIn("syncSceneDom", snippet)
        self.assertNotIn('var m={"data-s":"patrol"}', snippet)

        for pattern, label in (
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
            (r"\b(?:let|const)\b", "let/const"),
            (r"=>", "arrow function"),
        ):
            self.assertIsNone(
                re.search(pattern, snippet),
                f"Forbidden post-ES5 syntax in W5 SCENES ({label})",
            )

    def test_sleep_css_targets_infinite_animations_not_static_pulse(self):
        html = _read_index_html()
        self.assertNotIn("body.sleep .pulse{animation:none}", html)
        self.assertIn(
            "body.sleep #light.alert,body.sleep #bootOpImg,body.sleep #bootz .bootbar i.scan{animation:none}",
            html,
        )


class TestSceneSelectorBehavior(unittest.TestCase):
    def test_off_target_clicks_in_scene_row_are_ignored(self):
        script = _build_harness({"deck_scene": "hunt"}, initial_snd=True) + """
sceneLbl.textContent = " // HUNT";
sceneRow.onclick({ target: sceneRow });
sceneRow.onclick({ target: scenePrefixSpan });
sceneRow.onclick({ target: scenePrefixText });
sceneRow.onclick({ target: sceneLbl });
sceneRow.onclick({ target: sceneLblText });
sceneRow.onclick({ target: btnEmpty });
sceneRow.onclick({ target: btnBogus });
sceneRow.onclick({ target: makeTextNode(null) });
console.log(JSON.stringify(snapshot()));
"""
        res = _run_node(script)
        self.assertEqual(res["SCENE"], "hunt")
        self.assertEqual(res["stored"], "hunt")
        self.assertEqual(res["setCalls"], [])
        self.assertEqual(res["label"], " // HUNT")
        self.assertFalse(res["sleepClass"])
        self.assertEqual(res["VIEW"], "act")
        self.assertEqual(res["viewCalls"], [])
        self.assertTrue(res["SND"])
        self.assertEqual(res["sndClicks"], 0)

    def test_valid_scene_button_and_text_node_clicks_update_state(self):
        script = _build_harness({}, initial_snd=False) + """
var results = {};
sceneRow.onclick({ target: btnPatrol });
results.patrol = snapshot();

sceneRow.onclick({ target: btnHuntText });
results.hunt = snapshot();

sceneRow.onclick({ target: btnSleepText });
results.sleep = snapshot();

sceneRow.onclick({ target: btnPatrolText });
results.patrolAgain = snapshot();

console.log(JSON.stringify(results));
"""
        res = _run_node(script)

        self.assertEqual(res["patrol"]["SCENE"], "patrol")
        self.assertEqual(res["patrol"]["stored"], "patrol")
        self.assertEqual(res["patrol"]["label"], " // PATROL")
        self.assertFalse(res["patrol"]["sleepClass"])
        self.assertEqual(res["patrol"]["VIEW"], "hud")
        self.assertTrue(res["patrol"]["SND"])
        self.assertEqual(res["patrol"]["sndClicks"], 1)

        self.assertEqual(res["hunt"]["SCENE"], "hunt")
        self.assertEqual(res["hunt"]["stored"], "hunt")
        self.assertEqual(res["hunt"]["label"], " // HUNT")
        self.assertFalse(res["hunt"]["sleepClass"])
        self.assertEqual(res["hunt"]["VIEW"], "graph")
        self.assertTrue(res["hunt"]["SND"])
        self.assertEqual(res["hunt"]["sndClicks"], 1)

        self.assertEqual(res["sleep"]["SCENE"], "sleep")
        self.assertEqual(res["sleep"]["stored"], "sleep")
        self.assertEqual(res["sleep"]["label"], " // SLEEP")
        self.assertTrue(res["sleep"]["sleepClass"])
        self.assertEqual(res["sleep"]["VIEW"], "hud")
        self.assertFalse(res["sleep"]["SND"])
        self.assertEqual(res["sleep"]["sndClicks"], 2)

        self.assertEqual(res["patrolAgain"]["SCENE"], "patrol")
        self.assertEqual(res["patrolAgain"]["stored"], "patrol")
        self.assertEqual(res["patrolAgain"]["label"], " // PATROL")
        self.assertFalse(res["patrolAgain"]["sleepClass"])
        self.assertEqual(res["patrolAgain"]["VIEW"], "hud")
        self.assertTrue(res["patrolAgain"]["SND"])
        self.assertEqual(res["patrolAgain"]["sndClicks"], 3)

    def test_runcmd_scene_shortcuts_work(self):
        script = _build_harness({}, initial_snd=False) + """
var results = {};
runCmd("sh");
results.sh = snapshot();
runCmd("ss");
results.ss = snapshot();
runCmd("sp");
results.sp = snapshot();
console.log(JSON.stringify(results));
"""
        res = _run_node(script)
        self.assertEqual(res["sh"]["SCENE"], "hunt")
        self.assertEqual(res["sh"]["VIEW"], "graph")
        self.assertEqual(res["ss"]["SCENE"], "sleep")
        self.assertTrue(res["ss"]["sleepClass"])
        self.assertEqual(res["sp"]["SCENE"], "patrol")
        self.assertFalse(res["sp"]["sleepClass"])

    def test_apply_scene_rejects_invalid_inputs_without_side_effects(self):
        script = _build_harness({"deck_scene": "sleep"}, initial_snd=False) + """
document.body.classList.toggle("sleep", true);
sceneLbl.textContent = " // SLEEP";
var badInputs = [null, undefined, "", "null", "PATROL", "invalid", "toString", 42, {}];
for (var i = 0; i < badInputs.length; i++) {
  applyScene(badInputs[i]);
}
console.log(JSON.stringify(snapshot()));
"""
        res = _run_node(script)
        self.assertEqual(res["SCENE"], "sleep")
        self.assertEqual(res["stored"], "sleep")
        self.assertEqual(res["setCalls"], [])
        self.assertEqual(res["label"], " // SLEEP")
        self.assertTrue(res["sleepClass"])
        self.assertEqual(res["VIEW"], "act")
        self.assertEqual(res["viewCalls"], [])
        self.assertFalse(res["SND"])
        self.assertEqual(res["sndClicks"], 0)

    def test_startup_recovers_from_corrupted_localstorage_scene(self):
        for corrupted in ("null", "", "unknown", "toString"):
            with self.subTest(corrupted=corrupted):
                script = _build_harness({"deck_scene": corrupted}) + """
console.log(JSON.stringify(snapshot()));
"""
                res = _run_node(script)
                self.assertEqual(res["SCENE"], "patrol")
                self.assertEqual(res["stored"], "patrol")
                self.assertEqual(res["setCalls"], [["deck_scene", "patrol"]])
                self.assertEqual(res["label"], " // PATROL")
                self.assertFalse(res["sleepClass"])
                self.assertEqual(res["sndClicks"], 0)

    def test_startup_preserves_valid_and_unset_localstorage_scene(self):
        for valid in ("patrol", "hunt", "sleep"):
            with self.subTest(valid=valid):
                script = _build_harness(
                    {"deck_scene": valid}, initial_body_classes=["night"]
                ) + """
console.log(JSON.stringify(snapshot()));
"""
                res = _run_node(script)
                self.assertEqual(res["SCENE"], valid)
                self.assertEqual(res["stored"], valid)
                self.assertEqual(res["setCalls"], [])
                self.assertEqual(res["label"], " // " + valid.upper())
                self.assertEqual(res["sleepClass"], valid == "sleep")
                self.assertTrue(res["nightClass"])
                self.assertEqual(res["sndClicks"], 0)

        script = _build_harness({}, initial_body_classes=["night"]) + """
console.log(JSON.stringify(snapshot()));
"""
        res = _run_node(script)
        self.assertEqual(res["SCENE"], "patrol")
        self.assertIsNone(res["stored"])
        self.assertEqual(res["setCalls"], [])
        self.assertEqual(res["label"], " // PATROL")
        self.assertFalse(res["sleepClass"])
        self.assertTrue(res["nightClass"])
        self.assertEqual(res["sndClicks"], 0)


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestSleepSceneQuietingBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        handler = functools.partial(_QuietHandler, directory=DECK_DIR)
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.port = cls.httpd.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}/index.html"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

        cls.pw = sync_playwright().start()
        launch_kwargs = {
            "headless": True,
            "args": ["--no-sandbox", "--disable-dev-shm-usage"],
        }
        if os.path.exists("/usr/bin/google-chrome"):
            launch_kwargs["executable_path"] = "/usr/bin/google-chrome"
        cls.browser = cls.pw.chromium.launch(**launch_kwargs)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def _open_page(self, init_script=None, boot_param="0"):
        ctx = self.browser.new_context(viewport={"width": 1280, "height": 800})
        if init_script:
            ctx.add_init_script(init_script)
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        _install_api_stubs(page)
        url = f"{self.base_url}?boot={boot_param}" if boot_param is not None else self.base_url
        page.goto(url, wait_until="domcontentloaded")
        page.wait_for_selector("#main", timeout=10000)
        page.wait_for_timeout(250)
        return ctx, page, errors

    def test_sleep_css_quiets_infinite_animations_and_patrol_restores_alert_pulse(self):
        ctx, page, errors = self._open_page(boot_param=None)
        try:
            res = page.evaluate(
                """() => {
                    var light = document.getElementById('light');
                    light.classList.add('alert');
                    var bar = document.querySelector('#bootz .bootbar i');
                    if (bar) bar.classList.add('scan');

                    applyScene('patrol');
                    var patrol = {
                        light: getComputedStyle(light).animationName,
                        bootOpImg: getComputedStyle(document.getElementById('bootOpImg')).animationName,
                        bootScan: bar ? getComputedStyle(bar).animationName : null
                    };

                    applyScene('sleep');
                    var sleep = {
                        light: getComputedStyle(light).animationName,
                        bootOpImg: getComputedStyle(document.getElementById('bootOpImg')).animationName,
                        bootScan: bar ? getComputedStyle(bar).animationName : null
                    };

                    applyScene('patrol');
                    var restored = {
                        light: getComputedStyle(light).animationName
                    };
                    return { patrol: patrol, sleep: sleep, restored: restored };
                }"""
            )
            self.assertEqual(res["patrol"]["light"], "pulse")
            self.assertEqual(res["patrol"]["bootOpImg"], "opBreath")
            self.assertEqual(res["patrol"]["bootScan"], "bootscan")

            self.assertEqual(res["sleep"]["light"], "none")
            self.assertEqual(res["sleep"]["bootOpImg"], "none")
            self.assertEqual(res["sleep"]["bootScan"], "none")

            self.assertEqual(res["restored"]["light"], "pulse")
            self.assertEqual(errors, [])
        finally:
            ctx.close()

    def test_reload_hydrates_sleep_scene_and_preserves_night_mode(self):
        ctx, page, errors = self._open_page(
            init_script="localStorage.setItem('deck_scene', 'sleep');",
            boot_param="0",
        )
        try:
            first = page.evaluate(
                """() => ({
                    scene: SCENE,
                    stored: localStorage.getItem('deck_scene'),
                    hasSleep: document.body.classList.contains('sleep'),
                    hasNight: document.body.classList.contains('night'),
                    label: document.getElementById('sceneLbl').textContent
                })"""
            )
            self.assertEqual(first["scene"], "sleep")
            self.assertEqual(first["stored"], "sleep")
            self.assertTrue(first["hasSleep"])
            self.assertFalse(first["hasNight"])
            self.assertEqual(first["label"], " // SLEEP")

            # Reload and verify sleep hydration persists across reloads.
            page.reload(wait_until="domcontentloaded")
            page.wait_for_selector("#main", timeout=10000)
            page.wait_for_timeout(200)

            after_reload = page.evaluate(
                """() => {
                    var bz = document.getElementById('bootz');
                    if (bz) bz.style.display = 'none';
                    return {
                        scene: SCENE,
                        hasSleep: document.body.classList.contains('sleep'),
                        label: document.getElementById('sceneLbl').textContent
                    };
                }"""
            )
            self.assertEqual(after_reload["scene"], "sleep")
            self.assertTrue(after_reload["hasSleep"])
            self.assertEqual(after_reload["label"], " // SLEEP")

            # Toggle night mode and verify syncSceneDom preserves body.night.
            page.click("#nightBtn")
            with_night = page.evaluate(
                """() => {
                    syncSceneDom(SCENE);
                    return {
                        hasSleep: document.body.classList.contains('sleep'),
                        hasNight: document.body.classList.contains('night')
                    };
                }"""
            )
            self.assertTrue(with_night["hasSleep"])
            self.assertTrue(with_night["hasNight"])
            self.assertEqual(errors, [])
        finally:
            ctx.close()

    def test_sleep_pauses_canvas_loops_updates_on_telemetry_and_resumes_in_patrol(self):
        ctx, page, errors = self._open_page(boot_param="0")
        try:
            # Instrument canvas 2D draw activity on #hudScopeC and #opCanvas.
            page.evaluate(
                """() => {
                    window.__drawCounts = { hud: 0, op: 0 };
                    var hudC = document.getElementById('hudScopeC');
                    var opC = document.getElementById('opCanvas');
                    var hudCtx = hudC.getContext('2d');
                    var opCtx = opC.getContext('2d');
                    var origHudFill = hudCtx.fillRect.bind(hudCtx);
                    hudCtx.fillRect = function() {
                        window.__drawCounts.hud++;
                        return origHudFill.apply(this, arguments);
                    };
                    var origOpClear = opCtx.clearRect.bind(opCtx);
                    opCtx.clearRect = function() {
                        window.__drawCounts.op++;
                        return origOpClear.apply(this, arguments);
                    };
                }"""
            )

            # Switch to SLEEP and let the single static frame settle.
            page.evaluate('() => applyScene("sleep")')
            page.wait_for_timeout(120)

            # Measure a 500 ms idle window in SLEEP: zero unprompted redraws.
            page.evaluate(
                """() => {
                    window.__drawCounts.hud = 0;
                    window.__drawCounts.op = 0;
                    window.__hudFrmStart = HUD_FRM;
                }"""
            )
            page.wait_for_timeout(520)
            idle = page.evaluate(
                """() => ({
                    hudDraws: window.__drawCounts.hud,
                    opDraws: window.__drawCounts.op,
                    hudFrames: HUD_FRM - window.__hudFrmStart,
                    hudRaf: HUD_RAF
                })"""
            )
            self.assertEqual(idle["hudFrames"], 0)
            self.assertEqual(idle["hudDraws"], 0)
            self.assertEqual(idle["opDraws"], 0)
            self.assertEqual(idle["hudRaf"], 0)

            # Push a real telemetry update in SLEEP: both canvases should redraw once and stop.
            page.evaluate(
                """() => {
                    window.__drawCounts.hud = 0;
                    window.__drawCounts.op = 0;
                    window.__hudFrmStart = HUD_FRM;
                    updateHudScope([
                        { id: 'SLEEP-AP', skey: 'wifi:aa:bb:cc:dd:ee:01', type: 'WIFI BSS', mhz: 2437, sig: -48 }
                    ]);
                }"""
            )
            page.wait_for_timeout(220)
            after_telem = page.evaluate(
                """() => ({
                    hudFrames: HUD_FRM - window.__hudFrmStart,
                    hudDraws: window.__drawCounts.hud,
                    opDraws: window.__drawCounts.op,
                    hudRaf: HUD_RAF,
                    scopeMeta: document.getElementById('scopeMeta').textContent,
                    opPeak: document.getElementById('opPeak').textContent
                })"""
            )
            self.assertEqual(after_telem["hudFrames"], 1)
            self.assertGreater(after_telem["hudDraws"], 0)
            self.assertEqual(after_telem["opDraws"], 1)
            self.assertEqual(after_telem["hudRaf"], 0)
            self.assertIn("-48 dBm", after_telem["scopeMeta"])
            self.assertEqual(after_telem["opPeak"], "-48 dBm")

            # Switch back to PATROL: continuous rAF rendering resumes cleanly without duplicate loops.
            page.evaluate(
                """() => {
                    window.__drawCounts.hud = 0;
                    window.__drawCounts.op = 0;
                    window.__hudFrmStart = HUD_FRM;
                    applyScene('patrol');
                }"""
            )
            page.wait_for_timeout(350)
            resumed = page.evaluate(
                """() => ({
                    hudFrames: HUD_FRM - window.__hudFrmStart,
                    opDraws: window.__drawCounts.op,
                    hudRaf: HUD_RAF
                })"""
            )
            self.assertGreaterEqual(resumed["hudFrames"], 5)
            self.assertGreaterEqual(resumed["opDraws"], 5)
            self.assertLess(resumed["hudFrames"], 40)
            self.assertLess(resumed["opDraws"], 40)
            self.assertGreater(resumed["hudRaf"], 0)
            self.assertEqual(errors, [])
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
