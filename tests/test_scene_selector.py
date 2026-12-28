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
    boot_scene = _extract_js_block(
        html,
        "// ================= SCENE BOOTSTRAP =================",
        "// ================= END SCENE BOOTSTRAP =================",
    )
    w5_scene = _extract_js_block(
        html,
        "// ================= W5 SCENES =================",
        "// ================= W6 SHIFT REPORT =================",
    )
    return boot_scene + "\n" + w5_scene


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

    def test_startup_sleep_mutes_when_sound_is_on_and_preserves_manual_unmute(self):
        script = _build_harness({"deck_scene": "sleep"}, initial_snd=True) + """
var results = {};
results.startup = snapshot();
sndBtn.click();
results.unmuted = snapshot();
syncSceneDom(SCENE);
results.afterSync = snapshot();
console.log(JSON.stringify(results));
"""
        res = _run_node(script)
        self.assertEqual(res["startup"]["SCENE"], "sleep")
        self.assertTrue(res["startup"]["sleepClass"])
        self.assertFalse(res["startup"]["SND"])
        self.assertEqual(res["startup"]["sndClicks"], 1)

        self.assertTrue(res["unmuted"]["SND"])
        self.assertEqual(res["unmuted"]["sndClicks"], 2)

        self.assertTrue(res["afterSync"]["SND"])
        self.assertEqual(res["afterSync"]["sndClicks"], 2)

        for non_sleep in ("patrol", "hunt"):
            with self.subTest(scene=non_sleep):
                script = _build_harness(
                    {"deck_scene": non_sleep}, initial_snd=True
                ) + """
console.log(JSON.stringify(snapshot()));
"""
                res_ns = _run_node(script)
                self.assertEqual(res_ns["SCENE"], non_sleep)
                self.assertTrue(res_ns["SND"])
                self.assertEqual(res_ns["sndClicks"], 0)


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
                    IS_CACHED = false;
                    lastMsg = Date.now();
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

    def test_sleep_reload_mutes_audio_and_preserves_manual_unmute(self):
        ctx, page, errors = self._open_page(
            init_script="localStorage.setItem('deck_scene', 'sleep');",
            boot_param="0",
        )
        try:
            first = page.evaluate(
                """() => {
                    var btn = document.getElementById('sndBtn');
                    return {
                        scene: SCENE,
                        snd: SND,
                        text: btn ? btn.textContent : null,
                        hasOn: btn ? btn.classList.contains('on') : null
                    };
                }"""
            )
            self.assertEqual(first["scene"], "sleep")
            self.assertFalse(first["snd"])
            self.assertEqual(first["text"], "MUTE")
            self.assertFalse(first["hasOn"])

            page.reload(wait_until="domcontentloaded")
            page.wait_for_selector("#main", timeout=10000)
            page.wait_for_timeout(200)

            reloaded = page.evaluate(
                """() => {
                    var bz = document.getElementById('bootz');
                    if (bz) bz.style.display = 'none';
                    var btn = document.getElementById('sndBtn');
                    return {
                        scene: SCENE,
                        snd: SND,
                        text: btn ? btn.textContent : null,
                        hasOn: btn ? btn.classList.contains('on') : null
                    };
                }"""
            )
            self.assertEqual(reloaded["scene"], "sleep")
            self.assertFalse(reloaded["snd"])
            self.assertEqual(reloaded["text"], "MUTE")
            self.assertFalse(reloaded["hasOn"])

            # Manual unmute during SLEEP must persist across syncSceneDom(SCENE).
            page.click("#sndBtn")
            after_unmute = page.evaluate(
                """() => {
                    syncSceneDom(SCENE);
                    var btn = document.getElementById('sndBtn');
                    return {
                        scene: SCENE,
                        snd: SND,
                        text: btn ? btn.textContent : null,
                        hasOn: btn ? btn.classList.contains('on') : null
                    };
                }"""
            )
            self.assertEqual(after_unmute["scene"], "sleep")
            self.assertTrue(after_unmute["snd"])
            self.assertEqual(after_unmute["text"], "SND")
            self.assertTrue(after_unmute["hasOn"])
            self.assertEqual(errors, [])
        finally:
            ctx.close()

    def test_sleep_time_machine_pause_and_drawer_open_trigger_one_shot_redraws(self):
        ctx, page, errors = self._open_page(boot_param="0")
        try:
            page.evaluate(
                """() => {
                    window.__drawCounts = { hud: 0, op: 0 };
                    window.__hudTexts = [];
                    var hudC = document.getElementById('hudScopeC');
                    var opC = document.getElementById('opCanvas');
                    var hudCtx = hudC.getContext('2d');
                    var opCtx = opC.getContext('2d');
                    var origHudFill = hudCtx.fillRect.bind(hudCtx);
                    hudCtx.fillRect = function() {
                        window.__drawCounts.hud++;
                        return origHudFill.apply(this, arguments);
                    };
                    var origHudText = hudCtx.fillText.bind(hudCtx);
                    hudCtx.fillText = function(txt) {
                        window.__hudTexts.push(String(txt));
                        return origHudText.apply(this, arguments);
                    };
                    var origOpClear = opCtx.clearRect.bind(opCtx);
                    opCtx.clearRect = function() {
                        window.__drawCounts.op++;
                        return origOpClear.apply(this, arguments);
                    };

                    IS_CACHED = false;
                    lastMsg = Date.now();
                    updateHudScope([
                        { id: 'CORP-AP-01', skey: 'wifi:aa:bb:cc:dd:ee:01', type: 'WIFI BSS', mhz: 2437, sig: -48 }
                    ]);
                    tickClock();
                    applyScene('sleep');
                }"""
            )
            page.wait_for_timeout(150)

            # Enter Time Machine replay and start playback so clicking #tmpb takes the pause branch.
            page.evaluate(
                """() => {
                    tmSet(10);
                    document.getElementById('tmpb').click();
                }"""
            )
            page.wait_for_timeout(120)

            page.evaluate(
                """() => {
                    window.__drawCounts.hud = 0;
                    window.__drawCounts.op = 0;
                    window.__hudTexts = [];
                    window.__hudFrmStart = HUD_FRM;
                    document.getElementById('tmpb').click();
                }"""
            )
            page.wait_for_timeout(160)
            paused = page.evaluate(
                """() => ({
                    tmPlay: TM.play,
                    hudFrames: HUD_FRM - window.__hudFrmStart,
                    hudDraws: window.__drawCounts.hud,
                    opDraws: window.__drawCounts.op,
                    hudRaf: HUD_RAF,
                    hudTexts: window.__hudTexts.slice(),
                    opState: document.getElementById('opState').textContent
                })"""
            )
            self.assertFalse(paused["tmPlay"])
            self.assertEqual(paused["hudFrames"], 1)
            self.assertGreater(paused["hudDraws"], 0)
            self.assertEqual(paused["opDraws"], 1)
            self.assertEqual(paused["hudRaf"], 0)
            self.assertIn("PAUSED", paused["hudTexts"])
            self.assertEqual(paused["opState"], "PAUSED")

            # Confirm zero idle redraws after Time Machine pause.
            page.evaluate(
                """() => {
                    window.__drawCounts.hud = 0;
                    window.__drawCounts.op = 0;
                    window.__hudFrmStart = HUD_FRM;
                }"""
            )
            page.wait_for_timeout(350)
            idle_after_pause = page.evaluate(
                """() => ({
                    hudFrames: HUD_FRM - window.__hudFrmStart,
                    opDraws: window.__drawCounts.op
                })"""
            )
            self.assertEqual(idle_after_pause["hudFrames"], 0)
            self.assertEqual(idle_after_pause["opDraws"], 0)

            # Return to LIVE, keep telemetry fresh, and open contact drawer in SLEEP.
            page.evaluate(
                """() => {
                    tmLive();
                    IS_CACHED = false;
                    lastMsg = Date.now();
                    updateHudScope([
                        { id: 'CORP-AP-01', skey: 'wifi:aa:bb:cc:dd:ee:01', type: 'WIFI BSS', mhz: 2437, sig: -48 }
                    ]);
                    tickClock();
                }"""
            )
            page.wait_for_timeout(150)

            page.evaluate(
                """() => {
                    window.__drawCounts.op = 0;
                    openDrawer('wifi:aa:bb:cc:dd:ee:01');
                }"""
            )
            page.wait_for_function(
                "() => document.getElementById('drawer').style.display === 'block'",
                timeout=5000,
            )
            page.wait_for_timeout(150)
            opened = page.evaluate(
                """() => ({
                    opDraws: window.__drawCounts.op,
                    opState: document.getElementById('opState').textContent,
                    opFocus: document.getElementById('opFocus').textContent
                })"""
            )
            self.assertEqual(opened["opDraws"], 1)
            self.assertEqual(opened["opState"], "TARGET LOCK")
            self.assertEqual(opened["opFocus"], "CORP-AP-01")
            self.assertEqual(errors, [])
        finally:
            ctx.close()

    def test_sleep_disconnect_and_staleness_boundary_trigger_one_shot_redraws(self):
        ws_stub_init = """
        window.__wsInstances = [];
        window.WebSocket = function(url) {
            this.url = url;
            this.readyState = 1;
            this.close = function() { this.readyState = 3; };
            window.__wsInstances.push(this);
        };
        """
        ctx, page, errors = self._open_page(init_script=ws_stub_init, boot_param="0")
        try:
            page.evaluate(
                """() => {
                    window.__drawCounts = { hud: 0, op: 0 };
                    window.__hudTexts = [];
                    var hudC = document.getElementById('hudScopeC');
                    var opC = document.getElementById('opCanvas');
                    var hudCtx = hudC.getContext('2d');
                    var opCtx = opC.getContext('2d');
                    var origHudFill = hudCtx.fillRect.bind(hudCtx);
                    hudCtx.fillRect = function() {
                        window.__drawCounts.hud++;
                        return origHudFill.apply(this, arguments);
                    };
                    var origHudText = hudCtx.fillText.bind(hudCtx);
                    hudCtx.fillText = function(txt) {
                        window.__hudTexts.push(String(txt));
                        return origHudText.apply(this, arguments);
                    };
                    var origOpClear = opCtx.clearRect.bind(opCtx);
                    opCtx.clearRect = function() {
                        window.__drawCounts.op++;
                        return origOpClear.apply(this, arguments);
                    };

                    IS_CACHED = false;
                    lastMsg = Date.now();
                    updateHudScope([
                        { id: 'CORP-AP-01', skey: 'wifi:aa:bb:cc:dd:ee:01', type: 'WIFI BSS', mhz: 2437, sig: -48 }
                    ]);
                    tickClock();
                    applyScene('sleep');
                }"""
            )
            page.wait_for_timeout(150)

            # 1) WebSocket close sets lastMsg = 0 and triggers one-shot STALE redraws.
            page.evaluate(
                """() => {
                    window.__drawCounts.hud = 0;
                    window.__drawCounts.op = 0;
                    window.__hudTexts = [];
                    window.__hudFrmStart = HUD_FRM;
                    var sock = window.__wsInstances[window.__wsInstances.length - 1];
                    if (sock && typeof sock.onclose === 'function') sock.onclose();
                }"""
            )
            page.wait_for_timeout(160)
            after_close = page.evaluate(
                """() => ({
                    lastMsg: lastMsg,
                    hudFrames: HUD_FRM - window.__hudFrmStart,
                    opDraws: window.__drawCounts.op,
                    hudRaf: HUD_RAF,
                    hudTexts: window.__hudTexts.slice(),
                    opState: document.getElementById('opState').textContent
                })"""
            )
            self.assertEqual(after_close["lastMsg"], 0)
            self.assertEqual(after_close["hudFrames"], 1)
            self.assertEqual(after_close["opDraws"], 1)
            self.assertEqual(after_close["hudRaf"], 0)
            self.assertIn("STALE", after_close["hudTexts"])
            self.assertEqual(after_close["opState"], "STALE")

            # Crossing a 1s tickClock interval while steady-stale produces zero idle redraws.
            page.evaluate(
                """() => {
                    window.__drawCounts.hud = 0;
                    window.__drawCounts.op = 0;
                    window.__hudFrmStart = HUD_FRM;
                }"""
            )
            page.wait_for_timeout(1150)
            steady_stale_after_close = page.evaluate(
                """() => ({
                    hudFrames: HUD_FRM - window.__hudFrmStart,
                    opDraws: window.__drawCounts.op
                })"""
            )
            self.assertEqual(steady_stale_after_close["hudFrames"], 0)
            self.assertEqual(steady_stale_after_close["opDraws"], 0)

            # 2) Restore fresh telemetry, verify no redraw while fresh, then cross 20s staleness edge.
            page.evaluate(
                """() => {
                    IS_CACHED = false;
                    lastMsg = Date.now();
                    updateHudScope([
                        { id: 'CORP-AP-01', skey: 'wifi:aa:bb:cc:dd:ee:01', type: 'WIFI BSS', mhz: 2437, sig: -48 }
                    ]);
                    tickClock();
                }"""
            )
            page.wait_for_timeout(150)

            page.evaluate(
                """() => {
                    window.__drawCounts.hud = 0;
                    window.__drawCounts.op = 0;
                    window.__hudFrmStart = HUD_FRM;
                    tickClock();
                }"""
            )
            page.wait_for_timeout(120)
            while_fresh = page.evaluate(
                """() => ({
                    hudFrames: HUD_FRM - window.__hudFrmStart,
                    opDraws: window.__drawCounts.op,
                    opState: document.getElementById('opState').textContent
                })"""
            )
            self.assertEqual(while_fresh["hudFrames"], 0)
            self.assertEqual(while_fresh["opDraws"], 0)
            self.assertEqual(while_fresh["opState"], "TRACKING 1")

            page.evaluate(
                """() => {
                    window.__drawCounts.hud = 0;
                    window.__drawCounts.op = 0;
                    window.__hudTexts = [];
                    window.__hudFrmStart = HUD_FRM;
                    lastMsg = Date.now() - 25000;
                    tickClock();
                }"""
            )
            page.wait_for_timeout(160)
            at_stale_edge = page.evaluate(
                """() => ({
                    hudFrames: HUD_FRM - window.__hudFrmStart,
                    opDraws: window.__drawCounts.op,
                    hudRaf: HUD_RAF,
                    hudTexts: window.__hudTexts.slice(),
                    opState: document.getElementById('opState').textContent
                })"""
            )
            self.assertEqual(at_stale_edge["hudFrames"], 1)
            self.assertEqual(at_stale_edge["opDraws"], 1)
            self.assertEqual(at_stale_edge["hudRaf"], 0)
            self.assertIn("STALE", at_stale_edge["hudTexts"])
            self.assertEqual(at_stale_edge["opState"], "STALE")

            # Subsequent tickClock calls and 1s interval ticks while steady-stale produce zero redraws.
            page.evaluate(
                """() => {
                    window.__drawCounts.hud = 0;
                    window.__drawCounts.op = 0;
                    window.__hudFrmStart = HUD_FRM;
                    tickClock();
                }"""
            )
            page.wait_for_timeout(1150)
            steady_stale = page.evaluate(
                """() => ({
                    hudFrames: HUD_FRM - window.__hudFrmStart,
                    opDraws: window.__drawCounts.op
                })"""
            )
            self.assertEqual(steady_stale["hudFrames"], 0)
            self.assertEqual(steady_stale["opDraws"], 0)

            # 3) WebSocket heartbeat after a 25s stall recovers HUD scope from STALE to 10s in one frame,
            #    returns HUD_RAF to 0, and a subsequent fresh heartbeat schedules zero HUD redraws.
            page.evaluate(
                """() => {
                    if (!ws) connect();
                    window.__drawCounts.hud = 0;
                    window.__drawCounts.op = 0;
                    window.__hudTexts = [];
                    window.__hudFrmStart = HUD_FRM;
                    var sock = window.__wsInstances[window.__wsInstances.length - 1];
                    if (sock && typeof sock.onmessage === 'function') {
                        sock.onmessage({ data: '{"hb":true}' });
                    }
                }"""
            )
            page.wait_for_timeout(160)
            after_hb_recover = page.evaluate(
                """() => ({
                    hudFrames: HUD_FRM - window.__hudFrmStart,
                    opDraws: window.__drawCounts.op,
                    hudRaf: HUD_RAF,
                    wfDirty: HUD_WF_DIRTY,
                    sleepDirty: HUD_SLEEP_DIRTY,
                    hudTexts: window.__hudTexts.slice(),
                    opState: document.getElementById('opState').textContent
                })"""
            )
            self.assertEqual(after_hb_recover["hudFrames"], 1)
            self.assertGreaterEqual(after_hb_recover["opDraws"], 1)
            self.assertEqual(after_hb_recover["hudRaf"], 0)
            self.assertFalse(after_hb_recover["wfDirty"])
            self.assertFalse(after_hb_recover["sleepDirty"])
            self.assertIn("10s", after_hb_recover["hudTexts"])
            self.assertNotIn("STALE", after_hb_recover["hudTexts"])
            self.assertEqual(after_hb_recover["opState"], "TRACKING 1")

            # Subsequent healthy heartbeat while fresh schedules zero HUD redraws.
            page.evaluate(
                """() => {
                    window.__drawCounts.hud = 0;
                    window.__hudTexts = [];
                    window.__hudFrmStart = HUD_FRM;
                    var sock = window.__wsInstances[window.__wsInstances.length - 1];
                    if (sock && typeof sock.onmessage === 'function') {
                        sock.onmessage({ data: '{"hb":true}' });
                    }
                }"""
            )
            page.wait_for_timeout(160)
            after_fresh_hb = page.evaluate(
                """() => ({
                    hudFrames: HUD_FRM - window.__hudFrmStart,
                    hudRaf: HUD_RAF
                })"""
            )
            self.assertEqual(after_fresh_hb["hudFrames"], 0)
            self.assertEqual(after_fresh_hb["hudRaf"], 0)

            # Cached boot snapshots stay stale on heartbeat until full telemetry arrives.
            page.evaluate(
                """() => {
                    IS_CACHED = true;
                    _sleepWasStale = true;
                    lastMsg = 0;
                    window.__hudFrmStart = HUD_FRM;
                    var sock = window.__wsInstances[window.__wsInstances.length - 1];
                    if (sock && typeof sock.onmessage === 'function') {
                        sock.onmessage({ data: '{"hb":true}' });
                    }
                }"""
            )
            page.wait_for_timeout(160)
            after_cached_hb = page.evaluate(
                """() => ({
                    hudFrames: HUD_FRM - window.__hudFrmStart,
                    hudRaf: HUD_RAF,
                    wasStale: _sleepWasStale
                })"""
            )
            self.assertEqual(after_cached_hb["hudFrames"], 0)
            self.assertEqual(after_cached_hb["hudRaf"], 0)
            self.assertTrue(after_cached_hb["wasStale"])
            page.evaluate("() => { IS_CACHED = false; }")

            # Fresh telemetry resets _sleepWasStale so a later 20s timeout re-triggers once.
            page.evaluate(
                """() => {
                    lastMsg = Date.now() - 25000;
                    tickClock();
                    lastMsg = Date.now();
                    tickClock();
                    window.__drawCounts.hud = 0;
                    window.__drawCounts.op = 0;
                    window.__hudFrmStart = HUD_FRM;
                    lastMsg = Date.now() - 25000;
                    tickClock();
                }"""
            )
            page.wait_for_timeout(160)
            rearmed = page.evaluate(
                """() => ({
                    hudFrames: HUD_FRM - window.__hudFrmStart,
                    opDraws: window.__drawCounts.op,
                    hudRaf: HUD_RAF
                })"""
            )
            self.assertEqual(rearmed["hudFrames"], 1)
            self.assertEqual(rearmed["opDraws"], 1)
            self.assertEqual(rearmed["hudRaf"], 0)
            self.assertEqual(errors, [])
        finally:
            ctx.close()

    def test_live_link_header_and_ribbon_refresh_on_stall_close_and_heartbeat(self):
        ws_stub_init = """
        window.__wsInstances = [];
        window.WebSocket = function(url) {
            this.url = url;
            this.readyState = 1;
            this.close = function() { this.readyState = 3; };
            window.__wsInstances.push(this);
        };
        var _origFetch = window.fetch;
        window.fetch = function(url) {
            var u = String(url || '');
            if (u.indexOf('/api/acks') >= 0 || u.indexOf('/api/hist') >= 0 ||
                u.indexOf('/api/insights') >= 0 || u.indexOf('/api/meta') >= 0 ||
                u.indexOf('/api/hists') >= 0) {
                return Promise.reject(new Error('stubbed in test'));
            }
            return _origFetch.apply(this, arguments);
        };
        """
        ctx, page, errors = self._open_page(init_script=ws_stub_init, boot_param="0")
        try:
            read_chrome_js = """() => {
                var items = document.querySelectorAll('#ribbon .rb-item');
                var linkCls = null, linkVal = null;
                for (var i = 0; i < items.length; i++) {
                    var k = items[i].querySelector('.rb-k');
                    if (k && k.textContent === 'LINK') {
                        linkCls = items[i].className;
                        var v = items[i].querySelector('.rb-v');
                        linkVal = v ? v.textContent : null;
                    }
                }
                return {
                    sub: document.getElementById('sub').textContent,
                    light: document.getElementById('light').className,
                    linkCls: linkCls,
                    linkVal: linkVal,
                    histLen: hist.length,
                    dirtyAny: !!(DIRTY.hud || DIRTY.wifi || DIRTY.lte || DIRTY.alr || DIRTY.fx),
                    isCached: IS_CACHED,
                    hudFrm: HUD_FRM
                };
            }"""

            # Deliver an initial live snapshot so M, #sub, #light, and #ribbon are populated.
            page.evaluate(
                """() => {
                    _LAST_FETCH.hist = Date.now();
                    _LAST_FETCH.ins = Date.now();
                    _LAST_FETCH.fm = Date.now();
                    var nowS = Date.now() / 1000;
                    var sock = window.__wsInstances[window.__wsInstances.length - 1];
                    sock.onmessage({
                        data: JSON.stringify({
                            state: { lte: 'DIAG_LIVE_VIA_USB', wifi: 'SCANNING', wifi_networks: 1, lte_diag_bytes: 4096, lte_cells: [] },
                            wifi: [{ bssid: 'aa:bb:cc:dd:ee:01', ssid: 'CORP-AP-01', mhz: 2437, chan: 6, rssi: -48, first: nowS - 60, last: nowS - 2 }],
                            watchdog: { alerts: [] },
                            phy: { last_rssi: -62, vals: [-62] },
                            ring: []
                        })
                    });
                    tickClock();
                }"""
            )
            page.wait_for_timeout(150)
            initial = page.evaluate(read_chrome_js)
            self.assertTrue(initial["sub"].startswith("CONTACTS LIVE"))
            self.assertEqual(initial["light"], "")
            self.assertEqual(initial["linkVal"], "WS LIVE")
            self.assertEqual(initial["linkCls"], "rb-item st-live")

            # 1) Crossing the 20s staleness boundary in tickClock() updates header & ribbon even on wifi view.
            page.evaluate(
                """() => {
                    setView('wifi');
                    lastMsg = Date.now() - 25000;
                    tickClock();
                }"""
            )
            page.wait_for_timeout(120)
            after_tick_stale = page.evaluate(read_chrome_js)
            self.assertTrue(after_tick_stale["sub"].startswith("LINK DOWN"))
            self.assertEqual(after_tick_stale["light"], "alert")
            self.assertEqual(after_tick_stale["linkVal"], "WS DOWN")
            self.assertEqual(after_tick_stale["linkCls"], "rb-item st-sb")

            # 2) Heartbeat recovery after 25s stall clears LINK DOWN, #light, and sets LINK to WS LIVE
            #    without incrementing hist or setting DIRTY flags.
            page.evaluate(
                """() => {
                    setView('hud');
                    DIRTY.hud = DIRTY.wifi = DIRTY.lte = DIRTY.alr = DIRTY.fx = false;
                    window.__histBefore = hist.length;
                    var sock = window.__wsInstances[window.__wsInstances.length - 1];
                    sock.onmessage({ data: '{"hb":true}' });
                }"""
            )
            page.wait_for_timeout(150)
            after_hb = page.evaluate(read_chrome_js)
            hist_before = page.evaluate("() => window.__histBefore")
            self.assertTrue(after_hb["sub"].startswith("CONTACTS LIVE"))
            self.assertEqual(after_hb["light"], "")
            self.assertEqual(after_hb["linkVal"], "WS LIVE")
            self.assertEqual(after_hb["linkCls"], "rb-item st-live")
            self.assertEqual(after_hb["histLen"], hist_before)
            self.assertFalse(after_hb["dirtyAny"])

            # 3) In sleep scene, a subsequent healthy heartbeat schedules zero HUD scope redraws.
            page.evaluate(
                """() => {
                    applyScene('sleep');
                }"""
            )
            page.wait_for_timeout(150)
            page.evaluate(
                """() => {
                    window.__hudFrmBefore = HUD_FRM;
                    var sock = window.__wsInstances[window.__wsInstances.length - 1];
                    sock.onmessage({ data: '{"hb":true}' });
                }"""
            )
            page.wait_for_timeout(150)
            after_fresh_hb = page.evaluate("() => ({ frames: HUD_FRM - window.__hudFrmBefore, raf: HUD_RAF })")
            self.assertEqual(after_fresh_hb["frames"], 0)
            self.assertEqual(after_fresh_hb["raf"], 0)

            # 4) sock.onclose immediately sets LINK DOWN, alert, and WS DOWN.
            page.evaluate(
                """() => {
                    var sock = window.__wsInstances[window.__wsInstances.length - 1];
                    sock.onclose();
                }"""
            )
            page.wait_for_timeout(120)
            after_close = page.evaluate(read_chrome_js)
            self.assertTrue(after_close["sub"].startswith("LINK DOWN"))
            self.assertEqual(after_close["light"], "alert")
            self.assertEqual(after_close["linkVal"], "WS DOWN")
            self.assertEqual(after_close["linkCls"], "rb-item st-sb")

            # 5) Cold boot with IS_CACHED=true stays on CACHED ... SYNC and WS DOWN on heartbeat.
            page.evaluate(
                """() => {
                    if (!ws) connect();
                    IS_CACHED = true;
                    CACHE_TS = Date.now() - 8000;
                    _sleepWasStale = true;
                    lastMsg = 0;
                    render();
                    var sock = window.__wsInstances[window.__wsInstances.length - 1];
                    sock.onmessage({ data: '{"hb":true}' });
                }"""
            )
            page.wait_for_timeout(150)
            after_cached_hb = page.evaluate(read_chrome_js)
            self.assertTrue(after_cached_hb["sub"].startswith("CACHED "))
            self.assertIn("SYNC", after_cached_hb["sub"])
            self.assertEqual(after_cached_hb["light"], "")
            self.assertEqual(after_cached_hb["linkVal"], "WS DOWN")
            self.assertEqual(after_cached_hb["linkCls"], "rb-item st-sb")
            self.assertTrue(after_cached_hb["isCached"])
            self.assertEqual(errors, [])
        finally:
            ctx.close()

    def test_sleep_startup_cached_alert_plays_zero_oscillators(self):
        def build_init_script(scene_name):
            return f"""
            window.__audioLog = {{ contexts: 0, oscStarts: 0 }};
            function FakeAudioContext() {{
                window.__audioLog.contexts++;
                this.state = "running";
                this.currentTime = 0;
                this.destination = {{}};
                this.resume = function() {{}};
                this.createGain = function() {{
                    return {{
                        gain: {{
                            value: 0,
                            setValueAtTime: function() {{}},
                            exponentialRampToValueAtTime: function() {{}}
                        }},
                        connect: function() {{}}
                    }};
                }};
                this.createOscillator = function() {{
                    return {{
                        type: "",
                        frequency: {{
                            value: 0,
                            setValueAtTime: function() {{}},
                            exponentialRampToValueAtTime: function() {{}}
                        }},
                        connect: function() {{}},
                        start: function() {{ window.__audioLog.oscStarts++; }},
                        stop: function() {{}}
                    }};
                }};
            }}
            window.AudioContext = FakeAudioContext;
            window.webkitAudioContext = FakeAudioContext;

            var alertTs = new Date(Date.now() - 30000).toISOString();
            window.__cachedAlertKey = alertTs + "|EVIL_TWIN";
            localStorage.setItem("deck_scene", {json.dumps(scene_name)});
            localStorage.setItem("deck_swr_v1", JSON.stringify({{
                ts: Date.now() - 10000,
                M: {{
                    ts: Date.now() / 1000,
                    wifi: [],
                    lte: [],
                    state: {{}},
                    watchdog: {{
                        alerts: [{{
                            ts: alertTs,
                            rule: "EVIL_TWIN",
                            sev: "HIGH",
                            detail: "cached evil twin test alert"
                        }}]
                    }}
                }},
                OCC: {{}},
                PRES: 0,
                WATCH: {{}}
            }}));
            """

        # SLEEP reload with a 30-second-old cached EVIL_TWIN alert must not start any oscillators.
        ctx, page, errors = self._open_page(
            init_script=build_init_script("sleep"),
            boot_param="0",
        )
        try:
            sleep_res = page.evaluate(
                """() => {
                    var btn = document.getElementById('sndBtn');
                    return {
                        oscStarts: window.__audioLog.oscStarts,
                        contexts: window.__audioLog.contexts,
                        scene: SCENE,
                        snd: SND,
                        isCached: IS_CACHED,
                        alertKnown: !!ALKNOWN[window.__cachedAlertKey],
                        btnText: btn ? btn.textContent : null,
                        btnHasOn: btn ? btn.classList.contains('on') : null,
                        hasSleepClass: document.body.classList.contains('sleep')
                    };
                }"""
            )
            self.assertEqual(sleep_res["oscStarts"], 0)
            self.assertEqual(sleep_res["contexts"], 0)
            self.assertEqual(sleep_res["scene"], "sleep")
            self.assertFalse(sleep_res["snd"])
            self.assertTrue(sleep_res["isCached"])
            self.assertTrue(sleep_res["alertKnown"])
            self.assertEqual(sleep_res["btnText"], "MUTE")
            self.assertFalse(sleep_res["btnHasOn"])
            self.assertTrue(sleep_res["hasSleepClass"])
            self.assertEqual(errors, [])
        finally:
            ctx.close()

        # Control check: PATROL reload with the same cached EVIL_TWIN alert starts 3 oscillators.
        ctx, page, errors = self._open_page(
            init_script=build_init_script("patrol"),
            boot_param="0",
        )
        try:
            patrol_res = page.evaluate(
                """() => {
                    var btn = document.getElementById('sndBtn');
                    return {
                        oscStarts: window.__audioLog.oscStarts,
                        scene: SCENE,
                        snd: SND,
                        isCached: IS_CACHED,
                        alertKnown: !!ALKNOWN[window.__cachedAlertKey],
                        btnText: btn ? btn.textContent : null
                    };
                }"""
            )
            self.assertGreaterEqual(patrol_res["oscStarts"], 3)
            self.assertEqual(patrol_res["scene"], "patrol")
            self.assertTrue(patrol_res["snd"])
            self.assertTrue(patrol_res["isCached"])
            self.assertTrue(patrol_res["alertKnown"])
            self.assertEqual(patrol_res["btnText"], "SND")
            self.assertEqual(errors, [])
        finally:
            ctx.close()

    def test_sleep_gates_boot_canvas_video_and_preserves_420ms_morph(self):
        ctx = self.browser.new_context(viewport={"width": 1920, "height": 1200})
        ctx.add_init_script(
            """
            localStorage.setItem('deck_scene', 'sleep');
            window.__bootFrames = 0;
            var origClear = CanvasRenderingContext2D.prototype.clearRect;
            CanvasRenderingContext2D.prototype.clearRect = function() {
                if (this.canvas && this.canvas.id === 'bootCanvas') {
                    window.__bootFrames++;
                }
                return origClear.apply(this, arguments);
            };
            """
        )
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        _install_api_stubs(page)
        try:
            page.goto(self.base_url, wait_until="domcontentloaded")
            page.wait_for_selector("#bootz", timeout=10000)
            page.wait_for_timeout(400)
            page.evaluate("if (typeof pauseLiveLink === 'function') pauseLiveLink();")

            hydrated = page.evaluate(
                """() => {
                    var bv = document.getElementById('bootVid');
                    var bi = document.getElementById('bootOpImg');
                    var bs = document.getElementById('bootOpStat');
                    return {
                        scene: SCENE,
                        bootFrames: window.__bootFrames,
                        bootRaf: BOOT_RAF,
                        vidPaused: bv ? bv.paused : null,
                        vidTime: bv ? bv.currentTime : null,
                        vidDisplay: bv ? bv.style.display : null,
                        imgDisplay: bi ? bi.style.display : null,
                        statText: bs ? bs.textContent : ''
                    };
                }"""
            )
            self.assertEqual(hydrated["scene"], "sleep")
            self.assertGreaterEqual(hydrated["bootFrames"], 1)
            self.assertLessEqual(hydrated["bootFrames"], 3)
            self.assertEqual(hydrated["bootRaf"], 0)
            self.assertTrue(hydrated["vidPaused"])
            self.assertEqual(hydrated["vidTime"], 0)
            self.assertEqual(hydrated["vidDisplay"], "none")
            self.assertEqual(hydrated["imgDisplay"], "block")
            self.assertIn("STATIC LOCK", hydrated["statText"])

            # Idle window in SLEEP: 0 bootCanvas callbacks per second.
            page.evaluate("window.__bootFrames = 0;")
            page.wait_for_timeout(600)
            idle = page.evaluate(
                """() => {
                    var bv = document.getElementById('bootVid');
                    return {
                        bootFrames: window.__bootFrames,
                        bootRaf: BOOT_RAF,
                        vidPaused: bv ? bv.paused : null,
                        vidTime: bv ? bv.currentTime : null
                    };
                }"""
            )
            self.assertEqual(idle["bootFrames"], 0)
            self.assertEqual(idle["bootRaf"], 0)
            self.assertTrue(idle["vidPaused"])
            self.assertEqual(idle["vidTime"], 0)

            # Switching to patrol while #bootz is mounted resumes bootCanvas; switching back to sleep stops it.
            page.evaluate("window.__bootFrames = 0; applyScene('patrol');")
            page.wait_for_timeout(250)
            patrol_boot = page.evaluate("() => ({ bootFrames: window.__bootFrames, bootRaf: BOOT_RAF })")
            self.assertGreaterEqual(patrol_boot["bootFrames"], 3)
            self.assertGreater(patrol_boot["bootRaf"], 0)

            page.evaluate("applyScene('sleep');")
            page.wait_for_timeout(120)
            page.evaluate("window.__bootFrames = 0;")
            page.wait_for_timeout(400)
            reslept = page.evaluate(
                """() => {
                    var bv = document.getElementById('bootVid');
                    return {
                        bootFrames: window.__bootFrames,
                        bootRaf: BOOT_RAF,
                        vidPaused: bv ? bv.paused : null
                    };
                }"""
            )
            self.assertEqual(reslept["bootFrames"], 0)
            self.assertEqual(reslept["bootRaf"], 0)
            self.assertTrue(reslept["vidPaused"])

            # Dismissing boot splash in SLEEP runs the 420ms morph and stops BOOT_RAF cleanly.
            page.evaluate("window.__bootFrames = 0;")
            page.locator("#enterB").click()
            page.wait_for_selector("#bootz.morph", timeout=3000)
            page.wait_for_function("() => !document.getElementById('bootz')", timeout=3000)
            after_morph = page.evaluate("() => ({ bootFrames: window.__bootFrames, bootRaf: BOOT_RAF, view: VIEW })")
            self.assertGreaterEqual(after_morph["bootFrames"], 3)
            self.assertEqual(after_morph["bootRaf"], 0)
            self.assertEqual(after_morph["view"], "hud")
            self.assertEqual(errors, [])
        finally:
            ctx.close()

    def test_sleep_gates_field_loop_and_redraws_once_on_interactions(self):
        ctx = self.browser.new_context(viewport={"width": 1920, "height": 1200})
        ctx.add_init_script("localStorage.setItem('deck_scene', 'sleep');")
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        _install_api_stubs(page)
        try:
            page.goto(self.base_url, wait_until="domcontentloaded")
            page.wait_for_selector("#enterB", timeout=10000)
            page.locator("#enterB").click()
            page.wait_for_function("() => !document.getElementById('bootz')", timeout=3000)

            # Pause live polling and instrument fieldLoop rAF callbacks.
            page.evaluate(
                """() => {
                    if (typeof pauseLiveLink === 'function') pauseLiveLink();
                    window.__fieldRuns = 0;
                    var origRaf = window.requestAnimationFrame;
                    window.requestAnimationFrame = function(cb) {
                        if (cb === fieldLoop) {
                            return origRaf.call(window, function(ts) {
                                window.__fieldRuns++;
                                return cb(ts);
                            });
                        }
                        return origRaf.apply(window, arguments);
                    };
                }"""
            )

            # Switch to FIELD tab in SLEEP mode: renders once, then 0 idle callbacks/sec.
            page.evaluate("setView('field');")
            page.wait_for_function("() => !!FIMG && window.__fieldRuns >= 1", timeout=5000)
            page.wait_for_timeout(120)
            page.evaluate("window.__fieldRuns = 0;")
            page.wait_for_timeout(600)
            idle = page.evaluate("() => ({ runs: window.__fieldRuns, fraf: FRAF, scene: SCENE, view: VIEW })")
            self.assertEqual(idle["scene"], "sleep")
            self.assertEqual(idle["view"], "field")
            self.assertEqual(idle["runs"], 0)
            self.assertEqual(idle["fraf"], 0)

            # Toggling a #fbar .tb filter triggers exactly 1 redraw, then returns to 0 idle callbacks.
            page.evaluate("window.__fieldRuns = 0;")
            page.locator('#fbar .tb[data-l="evt"]').click()
            page.wait_for_timeout(150)
            after_toggle = page.evaluate("() => ({ runs: window.__fieldRuns, fraf: FRAF })")
            self.assertEqual(after_toggle["runs"], 1)
            self.assertEqual(after_toggle["fraf"], 0)

            # Scrubbing Time Machine triggers exactly 1 redraw, then returns to 0 idle callbacks.
            page.evaluate("window.__fieldRuns = 0; tmSet(60);")
            page.wait_for_timeout(150)
            after_tm = page.evaluate("() => ({ runs: window.__fieldRuns, fraf: FRAF })")
            self.assertEqual(after_tm["runs"], 1)
            self.assertEqual(after_tm["fraf"], 0)

            # Resizing viewport triggers exactly 1 redraw, then returns to 0 idle callbacks.
            page.evaluate("window.__fieldRuns = 0;")
            page.set_viewport_size({"width": 1600, "height": 1000})
            page.wait_for_timeout(350)
            after_resize = page.evaluate("() => ({ runs: window.__fieldRuns, fraf: FRAF })")
            self.assertEqual(after_resize["runs"], 1)
            self.assertEqual(after_resize["fraf"], 0)

            # Leaving SLEEP via applyScene('patrol') resumes continuous fieldLoop when on FIELD tab.
            page.evaluate("tmLive(); applyScene('patrol'); setView('field'); window.__fieldRuns = 0;")
            page.wait_for_timeout(350)
            resumed = page.evaluate("() => ({ runs: window.__fieldRuns, fraf: FRAF, scene: SCENE })")
            self.assertEqual(resumed["scene"], "patrol")
            self.assertGreaterEqual(resumed["runs"], 5)
            self.assertGreater(resumed["fraf"], 0)
            self.assertEqual(errors, [])
        finally:
            ctx.close()



if __name__ == "__main__":
    unittest.main()
