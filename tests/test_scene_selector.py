"""Regression tests for #sceneRow click delegation, applyScene validation, and saved scene recovery."""

import json
import os
import re
import shutil
import subprocess
import unittest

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


def _build_harness(initial_storage=None, initial_snd=False):
    scene_block = _extract_scene_block()
    storage_json = json.dumps(initial_storage or {})
    snd_js = "true" if initial_snd else "false"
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

var bodyClasses = {{}};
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

    def test_startup_preserves_valid_and_unset_localstorage_scene(self):
        for valid in ("patrol", "hunt", "sleep"):
            with self.subTest(valid=valid):
                script = _build_harness({"deck_scene": valid}) + """
console.log(JSON.stringify(snapshot()));
"""
                res = _run_node(script)
                self.assertEqual(res["SCENE"], valid)
                self.assertEqual(res["stored"], valid)
                self.assertEqual(res["setCalls"], [])

        script = _build_harness({}) + """
console.log(JSON.stringify(snapshot()));
"""
        res = _run_node(script)
        self.assertEqual(res["SCENE"], "patrol")
        self.assertIsNone(res["stored"])
        self.assertEqual(res["setCalls"], [])


if __name__ == "__main__":
    unittest.main()
