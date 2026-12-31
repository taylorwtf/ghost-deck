import json
import os
import re
import shutil
import subprocess
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX_HTML = os.path.join(REPO_ROOT, "deck", "index.html")


def _read_index_html():
    with open(INDEX_HTML, "r", encoding="utf-8") as f:
        return f.read()


def _extract_js_block(html, start_marker, end_marker):
    start = html.find(start_marker)
    if start < 0:
        raise AssertionError(f"Start marker not found in deck/index.html: {start_marker!r}")
    end = html.find(end_marker, start)
    if end < 0:
        raise AssertionError(f"End marker not found in deck/index.html: {end_marker!r}")
    return html[start:end]


def _extract_blocks():
    html = _read_index_html()
    tm_block = _extract_js_block(html, "var TM_HISTS=null;", "var _renderCons=null")
    keydown_block = _extract_js_block(
        html,
        'document.addEventListener("keydown",function(ev){',
        'else if(ev.key==="n"){',
    ) + "});"
    runcmd_block = _extract_js_block(
        html,
        "function runCmd(c){",
        "// ================= W6 SHIFT REPORT =================",
    )
    return tm_block, keydown_block, runcmd_block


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


def _build_harness():
    tm_block, keydown_block, runcmd_block = _extract_blocks()
    return f"""
var NOW_MS = 1766000000000;
Date.now = function() {{ return NOW_MS; }};
var VIEW = "hud";
var M = {{ state: {{}}, watchdog: {{ alerts: [] }} }};
var HISTS = {{}};
var HISTS_REV = 0;
var KEYS_ENABLED = true;
var renderCalls = 0;
function render() {{ renderCalls++; }}
function setView(v) {{ VIEW = v; }}
function closeDrawer() {{}}
function palList() {{}}
function isEditableTarget() {{ return false; }}
function applyScene() {{}}
function openReport() {{}}

var domNodes = {{}};
function $(id) {{
  if (!domNodes[id]) {{
    domNodes[id] = {{
      id: id,
      style: {{ display: "" }},
      textContent: id === "tmpb" ? "PLAY" : (id === "tmv" ? "LIVE" : ""),
      value: 0,
      attrs: {{}},
      setAttribute: function(k, v) {{ this.attrs[k] = v; }},
      focus: function() {{}},
      click: function() {{ if (typeof this.onclick === "function") this.onclick.call(this); }}
    }};
  }}
  return domNodes[id];
}}
$("tmrail").style.display = "none";
$("tmpb").textContent = "PLAY";
$("tmv").textContent = "LIVE";
$("tmsl").value = 0;
$("pal").style.display = "none";

var keydownListeners = [];
var document = {{
  activeElement: null,
  addEventListener: function(type, fn) {{
    if (type === "keydown") keydownListeners.push(fn);
  }}
}};
function pressKey(key) {{
  var ev = {{
    key: key,
    ctrlKey: false,
    metaKey: false,
    altKey: false,
    target: null,
    preventDefault: function() {{}}
  }};
  for (var i = 0; i < keydownListeners.length; i++) {{
    keydownListeners[i](ev);
  }}
}}

function fetch() {{
  return new Promise(function() {{}});
}}

var nextTimerId = 1;
var activeIntervals = {{}};
var clearedIds = [];
function setInterval(fn, ms) {{
  var id = nextTimerId++;
  activeIntervals[id] = {{ fn: fn, ms: ms }};
  return id;
}}
function clearInterval(id) {{
  if (id != null) clearedIds.push(id);
  delete activeIntervals[id];
}}
function tickIntervals(count) {{
  var n = count == null ? 1 : count;
  for (var k = 0; k < n; k++) {{
    var ids = Object.keys(activeIntervals);
    for (var i = 0; i < ids.length; i++) {{
      var entry = activeIntervals[ids[i]];
      if (entry) entry.fn();
    }}
  }}
}}
function activeIntervalCount() {{
  return Object.keys(activeIntervals).length;
}}

{tm_block}
{keydown_block}
{runcmd_block}
"""


class TestTimeMachinePlayLive(unittest.TestCase):
    def test_es5_syntax_chrome56(self):
        tm_block, _, _ = _extract_blocks()
        forbidden_patterns = [
            (r"\blet\s+", "ES6 let"),
            (r"\bconst\s+", "ES6 const"),
            (r"=>", "ES6 arrow function"),
            (r"`", "ES6 template literal"),
            (r"\bclass\s+", "ES6 class"),
            (r"\basync\s+", "ES2017 async"),
            (r"\bawait\s+", "ES2017 await"),
            (r"\?\.", "ES2020 optional chaining"),
            (r"\?\?", "ES2020 nullish coalescing"),
        ]
        for pat, desc in forbidden_patterns:
            self.assertIsNone(
                re.search(pat, tm_block),
                f"Found non-ES5 syntax ({desc}) in Time Machine code",
            )
        res = _run_node(
            "new Function(" + json.dumps(tm_block) + "); console.log(JSON.stringify({ok: true}));"
        )
        self.assertTrue(res["ok"])

    def test_tmMinAgo_returns_zero_in_live_mode(self):
        script = _build_harness() + """
var initMin = tmMinAgo();
tmSet(45);
var replayMin = tmMinAgo();
tmLive();
var afterLiveMin = tmMinAgo();
tmSet(30);
tmSet(0);
NOW_MS += 10 * 60 * 1000;
var afterSetZeroLaterMin = tmMinAgo();
console.log(JSON.stringify({
  initMin: initMin,
  replayMin: replayMin,
  afterLiveMin: afterLiveMin,
  afterSetZeroLaterMin: afterSetZeroLaterMin
}));
"""
        res = _run_node(script)
        self.assertEqual(res["initMin"], 0)
        self.assertEqual(res["replayMin"], 45)
        self.assertEqual(res["afterLiveMin"], 0)
        self.assertEqual(res["afterSetZeroLaterMin"], 0)

    def test_play_from_live_steps_smoothly_and_stops_at_1440(self):
        script = _build_harness() + """
tmLive();
$("tmpb").click();
var started = {
  play: TM.play,
  btn: $("tmpb").textContent,
  intervals: activeIntervalCount()
};
var firstTicks = [];
for (var i = 0; i < 4; i++) {
  tickIntervals(1);
  firstTicks.push({
    on: TM.on,
    play: TM.play,
    slider: $("tmsl").value,
    minAgo: tmMinAgo(),
    btn: $("tmpb").textContent
  });
}
// Advance remaining 716 ticks to reach 1440 (720 * 2 = 1440)
tickIntervals(716);
var atEnd = {
  on: TM.on,
  play: TM.play,
  iv: TM.iv,
  slider: $("tmsl").value,
  minAgo: tmMinAgo(),
  btn: $("tmpb").textContent,
  intervals: activeIntervalCount()
};
console.log(JSON.stringify({
  started: started,
  firstTicks: firstTicks,
  atEnd: atEnd
}));
"""
        res = _run_node(script)
        self.assertEqual(res["started"], {"play": True, "btn": "PAUSE", "intervals": 1})
        self.assertEqual([t["slider"] for t in res["firstTicks"]], [2, 4, 6, 8])
        self.assertEqual([t["minAgo"] for t in res["firstTicks"]], [2, 4, 6, 8])
        self.assertTrue(all(t["on"] and t["play"] and t["btn"] == "PAUSE" for t in res["firstTicks"]))
        self.assertEqual(
            res["atEnd"],
            {
                "on": True,
                "play": False,
                "iv": None,
                "slider": 1440,
                "minAgo": 1440,
                "btn": "PLAY",
                "intervals": 0,
            },
        )

    def test_active_replay_play_pause_resume(self):
        script = _build_harness() + """
tmSet(20);
$("tmpb").click();
tickIntervals(2);
var whilePlaying = {
  play: TM.play,
  slider: $("tmsl").value,
  btn: $("tmpb").textContent,
  intervals: activeIntervalCount()
};
$("tmpb").click();
var afterPause = {
  play: TM.play,
  iv: TM.iv,
  slider: $("tmsl").value,
  btn: $("tmpb").textContent,
  intervals: activeIntervalCount()
};
tickIntervals(3);
var afterPausedTicks = {
  slider: $("tmsl").value,
  btn: $("tmpb").textContent
};
$("tmpb").click();
tickIntervals(1);
var afterResume = {
  play: TM.play,
  slider: $("tmsl").value,
  btn: $("tmpb").textContent,
  intervals: activeIntervalCount()
};
console.log(JSON.stringify({
  whilePlaying: whilePlaying,
  afterPause: afterPause,
  afterPausedTicks: afterPausedTicks,
  afterResume: afterResume
}));
"""
        res = _run_node(script)
        self.assertEqual(res["whilePlaying"], {"play": True, "slider": 24, "btn": "PAUSE", "intervals": 1})
        self.assertEqual(res["afterPause"], {"play": False, "iv": None, "slider": 24, "btn": "PLAY", "intervals": 0})
        self.assertEqual(res["afterPausedTicks"], {"slider": 24, "btn": "PLAY"})
        self.assertEqual(res["afterResume"], {"play": True, "slider": 26, "btn": "PAUSE", "intervals": 1})

    def test_return_to_live_resets_play_button_and_stops_interval(self):
        script = _build_harness() + """
function runExitScenario(exitFn) {
  tmLive();
  $("tmpb").click();
  tickIntervals(3);
  var beforeExit = {
    on: TM.on,
    play: TM.play,
    slider: $("tmsl").value,
    btn: $("tmpb").textContent,
    intervals: activeIntervalCount()
  };
  exitFn();
  var afterExit = {
    on: TM.on,
    play: TM.play,
    iv: TM.iv,
    slider: $("tmsl").value,
    tmv: $("tmv").textContent,
    btn: $("tmpb").textContent,
    intervals: activeIntervalCount()
  };
  tickIntervals(5);
  var afterTicks = {
    on: TM.on,
    play: TM.play,
    slider: $("tmsl").value,
    btn: $("tmpb").textContent
  };
  return { beforeExit: beforeExit, afterExit: afterExit, afterTicks: afterTicks };
}

var results = {
  tmlvClick: runExitScenario(function() { $("tmlv").click(); }),
  hotkeyL: runExitScenario(function() { pressKey("l"); }),
  cmdLive: runExitScenario(function() { runCmd("live"); }),
  tmSetZero: runExitScenario(function() { tmSet(0); }),
  sliderZero: runExitScenario(function() { $("tmsl").value = "0"; $("tmsl").oninput.call($("tmsl")); }),
  hotkeyRightBracket: runExitScenario(function() {
    // At 6m, press ] twice -> 1m -> 0m
    pressKey("]");
    pressKey("]");
  })
};
console.log(JSON.stringify(results));
"""
        res = _run_node(script)
        for name, scenario in res.items():
            with self.subTest(exit_path=name):
                self.assertEqual(
                    scenario["beforeExit"],
                    {"on": True, "play": True, "slider": 6, "btn": "PAUSE", "intervals": 1},
                )
                self.assertEqual(
                    scenario["afterExit"],
                    {
                        "on": False,
                        "play": False,
                        "iv": None,
                        "slider": 0,
                        "tmv": "LIVE",
                        "btn": "PLAY",
                        "intervals": 0,
                    },
                )
                self.assertEqual(
                    scenario["afterTicks"],
                    {"on": False, "play": False, "slider": 0, "btn": "PLAY"},
                )

    def test_tmBtn_toggle_and_sync_across_entry_points(self):
        script = _build_harness() + """
var syncFieldCalls = 0;
function syncFieldSize() { syncFieldCalls++; }
var focusLog = [];
$("tmBtn").focus = function() { focusLog.push("tmBtn"); };
$("tmBtn").className = "tb";
syncTmBtn();

var init = {
  disp: $("tmrail").style.display,
  cls: $("tmBtn").className,
  exp: $("tmBtn").attrs["aria-expanded"],
  playPressed: $("tmpb").attrs["aria-pressed"]
};

// 1. Toggle open via #tmBtn
$("tmBtn").click();
var afterBtnOpen = {
  disp: $("tmrail").style.display,
  cls: $("tmBtn").className,
  exp: $("tmBtn").attrs["aria-expanded"],
  on: TM.on,
  syncCalls: syncFieldCalls
};

// 2. Toggle close via #tmBtn while playing
tmSet(30);
$("tmpb").click();
var whilePlayingPressed = $("tmpb").attrs["aria-pressed"];
$("tmBtn").click();
var afterBtnClose = {
  disp: $("tmrail").style.display,
  cls: $("tmBtn").className,
  exp: $("tmBtn").attrs["aria-expanded"],
  on: TM.on,
  play: TM.play,
  iv: TM.iv,
  intervals: activeIntervalCount(),
  playPressed: $("tmpb").attrs["aria-pressed"],
  tmv: $("tmv").textContent,
  slider: $("tmsl").value
};

// 3. Open via [ hotkey -> syncs #tmBtn
pressKey("[");
var afterBracketOpen = {
  disp: $("tmrail").style.display,
  cls: $("tmBtn").className,
  exp: $("tmBtn").attrs["aria-expanded"],
  on: TM.on
};

// 4. Click #tmlv -> returns to live, keeps #tmrail open & #tmBtn active
$("tmlv").click();
var afterTmlv = {
  disp: $("tmrail").style.display,
  cls: $("tmBtn").className,
  exp: $("tmBtn").attrs["aria-expanded"],
  on: TM.on,
  tmHists: TM_HISTS
};

// 5. Close via #tmClose -> hides #tmrail and restores focus to #tmBtn
tmSet(45);
$("tmpb").click();
tickIntervals(2);
focusLog = [];
$("tmClose").click();
var afterTmClose = {
  disp: $("tmrail").style.display,
  cls: $("tmBtn").className,
  exp: $("tmBtn").attrs["aria-expanded"],
  on: TM.on,
  play: TM.play,
  iv: TM.iv,
  intervals: activeIntervalCount(),
  playPressed: $("tmpb").attrs["aria-pressed"],
  tmv: $("tmv").textContent,
  slider: $("tmsl").value,
  focusLog: focusLog.slice()
};

// 6. Open via runCmd("tm60") -> syncs #tmBtn, dismiss via Escape -> restores focus to #tmBtn
runCmd("tm60");
var afterCmdOpen = {
  disp: $("tmrail").style.display,
  cls: $("tmBtn").className,
  exp: $("tmBtn").attrs["aria-expanded"]
};
$("tmpb").click();
focusLog = [];
pressKey("Escape");
var afterEscape = {
  disp: $("tmrail").style.display,
  cls: $("tmBtn").className,
  exp: $("tmBtn").attrs["aria-expanded"],
  on: TM.on,
  play: TM.play,
  iv: TM.iv,
  intervals: activeIntervalCount(),
  focusLog: focusLog.slice()
};

// 7. Escape when #tmrail is already closed must NOT steal focus to #tmBtn
focusLog = [];
$("pal").style.display = "block";
pressKey("Escape");
var afterEscapeClosed = {
  palDisp: $("pal").style.display,
  tmDisp: $("tmrail").style.display,
  focusLog: focusLog.slice()
};

console.log(JSON.stringify({
  init: init,
  afterBtnOpen: afterBtnOpen,
  whilePlayingPressed: whilePlayingPressed,
  afterBtnClose: afterBtnClose,
  afterBracketOpen: afterBracketOpen,
  afterTmlv: afterTmlv,
  afterTmClose: afterTmClose,
  afterCmdOpen: afterCmdOpen,
  afterEscape: afterEscape,
  afterEscapeClosed: afterEscapeClosed
}));
"""
        res = _run_node(script)
        self.assertEqual(res["init"], {"disp": "none", "cls": "tb", "exp": "false", "playPressed": "false"})
        self.assertEqual(res["afterBtnOpen"]["disp"], "flex")
        self.assertEqual(res["afterBtnOpen"]["cls"], "tb on")
        self.assertEqual(res["afterBtnOpen"]["exp"], "true")
        self.assertFalse(res["afterBtnOpen"]["on"])
        self.assertGreaterEqual(res["afterBtnOpen"]["syncCalls"], 1)
        self.assertEqual(res["whilePlayingPressed"], "true")
        self.assertEqual(
            res["afterBtnClose"],
            {
                "disp": "none",
                "cls": "tb",
                "exp": "false",
                "on": False,
                "play": False,
                "iv": None,
                "intervals": 0,
                "playPressed": "false",
                "tmv": "LIVE",
                "slider": 0,
            },
        )
        self.assertEqual(res["afterBracketOpen"], {"disp": "flex", "cls": "tb on", "exp": "true", "on": True})
        self.assertEqual(res["afterTmlv"], {"disp": "flex", "cls": "tb on", "exp": "true", "on": False, "tmHists": None})
        self.assertEqual(
            res["afterTmClose"],
            {
                "disp": "none",
                "cls": "tb",
                "exp": "false",
                "on": False,
                "play": False,
                "iv": None,
                "intervals": 0,
                "playPressed": "false",
                "tmv": "LIVE",
                "slider": 0,
                "focusLog": ["tmBtn"],
            },
        )
        self.assertEqual(res["afterCmdOpen"], {"disp": "flex", "cls": "tb on", "exp": "true"})
        self.assertEqual(
            res["afterEscape"],
            {
                "disp": "none",
                "cls": "tb",
                "exp": "false",
                "on": False,
                "play": False,
                "iv": None,
                "intervals": 0,
                "focusLog": ["tmBtn"],
            },
        )
        self.assertEqual(
            res["afterEscapeClosed"],
            {"palDisp": "none", "tmDisp": "none", "focusLog": []},
        )

    def test_manual_scrub_and_jumps_during_playback_continue_from_live_offset(self):
        script = _build_harness() + """
tmLive();
$("tmpb").click();
tickIntervals(3);
var beforeScrub = {
  play: TM.play,
  slider: $("tmsl").value,
  minAgo: tmMinAgo(),
  intervals: activeIntervalCount()
};

// 1. Manual slider scrub forward to 300m during active playback
$("tmsl").value = "300";
$("tmsl").oninput.call($("tmsl"));
var afterSliderScrub = {
  play: TM.play,
  slider: $("tmsl").value,
  minAgo: tmMinAgo(),
  intervals: activeIntervalCount()
};
var sliderTicks = [];
for (var i = 0; i < 3; i++) {
  tickIntervals(1);
  sliderTicks.push({
    play: TM.play,
    slider: $("tmsl").value,
    minAgo: tmMinAgo()
  });
}

// 2. Manual slider scrub backward to 20m during active playback
$("tmsl").value = "20";
$("tmsl").oninput.call($("tmsl"));
tickIntervals(1);
var afterBackScrubTick = {
  play: TM.play,
  slider: $("tmsl").value,
  minAgo: tmMinAgo()
};

// 3. [ and ] hotkeys during active playback
pressKey("[");
var afterLeftBracket = { play: TM.play, slider: $("tmsl").value, minAgo: tmMinAgo() };
tickIntervals(1);
var afterLeftBracketTick = { play: TM.play, slider: $("tmsl").value, minAgo: tmMinAgo() };

pressKey("]");
var afterRightBracket = { play: TM.play, slider: $("tmsl").value, minAgo: tmMinAgo() };
tickIntervals(1);
var afterRightBracketTick = { play: TM.play, slider: $("tmsl").value, minAgo: tmMinAgo() };

// 4. Command palette runCmd("tm60") and runCmd("tm360") during active playback
runCmd("tm60");
var afterTm60 = { play: TM.play, slider: $("tmsl").value, minAgo: tmMinAgo() };
var tm60Ticks = [];
for (var j = 0; j < 2; j++) {
  tickIntervals(1);
  tm60Ticks.push({ play: TM.play, slider: $("tmsl").value, minAgo: tmMinAgo() });
}

runCmd("tm360");
var afterTm360 = { play: TM.play, slider: $("tmsl").value, minAgo: tmMinAgo() };
var tm360Ticks = [];
for (var k = 0; k < 2; k++) {
  tickIntervals(1);
  tm360Ticks.push({ play: TM.play, slider: $("tmsl").value, minAgo: tmMinAgo() });
}

// 5. Manual slider scrub near 1440 boundary clamps and stops playback on next tick
$("tmsl").value = "1439";
$("tmsl").oninput.call($("tmsl"));
tickIntervals(1);
var afterBoundaryTick = {
  on: TM.on,
  play: TM.play,
  iv: TM.iv,
  slider: $("tmsl").value,
  minAgo: tmMinAgo(),
  btn: $("tmpb").textContent,
  intervals: activeIntervalCount()
};

console.log(JSON.stringify({
  beforeScrub: beforeScrub,
  afterSliderScrub: afterSliderScrub,
  sliderTicks: sliderTicks,
  afterBackScrubTick: afterBackScrubTick,
  afterLeftBracket: afterLeftBracket,
  afterLeftBracketTick: afterLeftBracketTick,
  afterRightBracket: afterRightBracket,
  afterRightBracketTick: afterRightBracketTick,
  afterTm60: afterTm60,
  tm60Ticks: tm60Ticks,
  afterTm360: afterTm360,
  tm360Ticks: tm360Ticks,
  afterBoundaryTick: afterBoundaryTick
}));
"""
        res = _run_node(script)
        self.assertEqual(res["beforeScrub"], {"play": True, "slider": 6, "minAgo": 6, "intervals": 1})
        self.assertEqual(res["afterSliderScrub"], {"play": True, "slider": 300, "minAgo": 300, "intervals": 1})
        self.assertEqual(
            res["sliderTicks"],
            [
                {"play": True, "slider": 302, "minAgo": 302},
                {"play": True, "slider": 304, "minAgo": 304},
                {"play": True, "slider": 306, "minAgo": 306},
            ],
        )
        self.assertEqual(res["afterBackScrubTick"], {"play": True, "slider": 22, "minAgo": 22})
        self.assertEqual(res["afterLeftBracket"], {"play": True, "slider": 27, "minAgo": 27})
        self.assertEqual(res["afterLeftBracketTick"], {"play": True, "slider": 29, "minAgo": 29})
        self.assertEqual(res["afterRightBracket"], {"play": True, "slider": 24, "minAgo": 24})
        self.assertEqual(res["afterRightBracketTick"], {"play": True, "slider": 26, "minAgo": 26})
        self.assertEqual(res["afterTm60"], {"play": True, "slider": 60, "minAgo": 60})
        self.assertEqual(
            res["tm60Ticks"],
            [
                {"play": True, "slider": 62, "minAgo": 62},
                {"play": True, "slider": 64, "minAgo": 64},
            ],
        )
        self.assertEqual(res["afterTm360"], {"play": True, "slider": 360, "minAgo": 360})
        self.assertEqual(
            res["tm360Ticks"],
            [
                {"play": True, "slider": 362, "minAgo": 362},
                {"play": True, "slider": 364, "minAgo": 364},
            ],
        )
        self.assertEqual(
            res["afterBoundaryTick"],
            {
                "on": True,
                "play": False,
                "iv": None,
                "slider": 1440,
                "minAgo": 1440,
                "btn": "PLAY",
                "intervals": 0,
            },
        )

    def test_play_starting_at_1440_clamps_and_stops_on_first_tick(self):
        script = _build_harness() + """
tmSet(1440);
$("tmpb").click();
var started = {
  play: TM.play,
  btn: $("tmpb").textContent,
  intervals: activeIntervalCount()
};
tickIntervals(1);
var afterTick = {
  on: TM.on,
  play: TM.play,
  iv: TM.iv,
  slider: $("tmsl").value,
  minAgo: tmMinAgo(),
  btn: $("tmpb").textContent,
  intervals: activeIntervalCount()
};
console.log(JSON.stringify({ started: started, afterTick: afterTick }));
"""
        res = _run_node(script)
        self.assertEqual(res["started"], {"play": True, "btn": "PAUSE", "intervals": 1})
        self.assertEqual(
            res["afterTick"],
            {
                "on": True,
                "play": False,
                "iv": None,
                "slider": 1440,
                "minAgo": 1440,
                "btn": "PLAY",
                "intervals": 0,
            },
        )


if __name__ == "__main__":
    unittest.main()
