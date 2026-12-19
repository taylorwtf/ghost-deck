import { DEFAULT_ORIGIN_PLACEHOLDER } from "./config.js";

export const SVGNS = "http://www.w3.org/2000/svg";

export const escHtml = (v) =>
  (v == null ? "" : String(v)).replace(/[&<>"']/g, (ch) => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;"
  }[ch]));

export const safeImageUrl = (u) => {
  if (typeof u !== "string") return null;
  const s = u.trim();
  if (!s || /[\x00-\x1f\x7f]/.test(s)) return null;
  if (/^data:image\/[a-z0-9.+-]+(?:;[a-z0-9=+-]+)*,/i.test(s)) return s;
  if (/^https?:\/\//i.test(s)) return s;
  if (/^(?:\/(?!\/)|\.\/|\.\.\/)/.test(s)) return s;
  if (!/^[a-z][a-z0-9+.-]*:/i.test(s) && !s.startsWith("//")) return s;
  return null;
};

export const P = {
  bg: "#05070B",
  stage: "#0B1220",
  panel: "#0D131C",
  panel2: "#16202E",
  line: "#24303D",
  line2: "#33465C",
  txt: "#DCE6EF",
  dim: "#8FA2B4",
  faint: "#6E8093",
  ui: "#56C7F5",
  lamp: "#F2B33D",
  off: "#5E7488",
  bad: "#E2554F",
  good: "#5EC08A",
  rooms: {
    living_room: "#4E7FA8",
    kitchen: "#9A7B4F",
    bedroom: "#7E62A8",
    hallway: "#A8624F",
    dining_room: "#4F9A7B",
    bathroom: "#3E8E9A",
    closet: "#6B7B8C",
    patio: "#5C7A52"
  }
};

const ico = (d) =>
  `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">${d}</svg>`;

export const ICON = {
  home: ico('<path d="M3 21h18M6 21V9l6-5 6 5v12"/>'),
  power: ico('<path d="M12 3v9"/><path d="M6.6 6.6a8 8 0 1 0 10.8 0"/>'),
  edit: ico('<path d="M4 20h4L20 8l-4-4L4 16v4z"/>'),
  done: ico('<path d="M4 12.5 9.5 18 20 6.5"/>'),
  gear: ico('<circle cx="12" cy="12" r="3.2"/><path d="M12 3v2.4M12 18.6V21M21 12h-2.4M5.4 12H3M18.4 5.6l-1.7 1.7M7.3 16.7l-1.7 1.7M18.4 18.4l-1.7-1.7M7.3 7.3 5.6 5.6"/>'),
  moon: ico('<path d="M20 14.5A8.5 8.5 0 1 1 9.5 4a6.8 6.8 0 0 0 10.5 10.5z"/>'),
  film: ico('<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M8 5v14M16 5v14M3 12h18"/>'),
  undo: ico('<path d="M9 14 4 9l5-5"/><path d="M4 9h9a6 6 0 1 1 0 12H8"/>')
};

export const STYLE = `
.amap{position:absolute;inset:0;display:flex;flex-direction:column;background:${P.bg};color:${P.txt};
 font:13px/1.45 'JetBrains Mono','SF Mono',SFMono-Regular,Menlo,Consolas,monospace;letter-spacing:.02em;
 user-select:none;-webkit-user-select:none;touch-action:none;overflow:hidden}
.amap *{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
.amap svg.ic{width:15px;height:15px;display:block;flex:0 0 auto}
.amap header{display:flex;align-items:center;gap:10px;padding:0 16px;height:56px;flex:0 0 auto;
 background:${P.panel};border-bottom:1px solid ${P.line};z-index:6}
.amap .brand{display:flex;align-items:center;gap:8px;color:${P.txt};font-weight:600;letter-spacing:.22em;
 text-transform:uppercase;font-size:11px}
.amap .brand svg{width:14px;height:14px;color:${P.ui}}
.amap .chips{display:flex;align-items:center;gap:18px;color:${P.dim};font-size:13px;letter-spacing:.06em;
 text-transform:uppercase;overflow:hidden;white-space:nowrap}
.amap .chips b{color:${P.txt};font-weight:600;font-size:16px;font-variant-numeric:tabular-nums}
.amap .chips .clk{font-size:32px;font-weight:600;letter-spacing:.04em;color:${P.txt};
 font-variant-numeric:tabular-nums;text-transform:none}
.amap .chips .warn{color:${P.lamp}}
.amap .spacer{flex:1 1 auto;min-width:8px}
.amap button{font:inherit;letter-spacing:.1em;text-transform:uppercase;font-size:11.5px;color:${P.txt};
 background:transparent;border:1px solid #627394;border-color:var(--ui-border-default,#627394);border-radius:4px;padding:0 14px;height:44px;
 display:inline-flex;align-items:center;gap:7px;cursor:pointer;transition:background .15s,border-color .15s,color .15s}
.amap button:hover{border-color:#8aa0c8;border-color:var(--ui-border-hover,#8aa0c8);background:${P.panel2}}
.amap button:active{background:#16202d}
.amap button.icon{width:44px;padding:0;justify-content:center}
.amap button.scene{height:44px;font-size:12.5px;letter-spacing:.14em;font-weight:600;gap:9px}
.amap button.scene svg{width:18px;height:18px}
.amap button.solid{background:${P.ui};border-color:${P.ui};color:#04121B;font-weight:600}
.amap button.solid:hover{background:#7BD4F8;border-color:#7BD4F8}
.amap button.on{border-color:${P.ui};color:${P.ui}}
.amap .hide{display:none!important}
.amap main{flex:1 1 auto;display:flex;min-height:0}
.amap #stage{flex:1 1 auto;position:relative;overflow:hidden;background:${P.stage}}
.amap #stage::after{content:"";position:absolute;inset:0;pointer-events:none;
 background:radial-gradient(125% 95% at 50% 42%,transparent 62%,rgba(0,0,0,.30))}
.amap svg.map{position:absolute;inset:0;width:100%;height:100%;display:block;cursor:grab;touch-action:none}
.amap .grid path{stroke:${P.line2};stroke-width:1;fill:none;opacity:.42}
.amap .grid path.major{stroke:${P.line2};opacity:.72}
.amap .room{stroke-width:2;fill-opacity:.09;stroke-opacity:.72;transition:fill-opacity .18s,stroke-opacity .18s;cursor:pointer}
.amap .room.lit{fill-opacity:.20;stroke-opacity:1}
.amap .room:hover{fill-opacity:.15}
.amap .room.sel{stroke:${P.ui};stroke-opacity:1;fill-opacity:.22;stroke-dasharray:6 4}
.amap .roomtex{pointer-events:none;stroke:none}
.amap .door-gap{stroke:${P.stage};stroke-width:6;stroke-linecap:butt}
.amap .door-leaf{stroke:${P.dim};stroke-width:2;stroke-linecap:round}
.amap .roomlab{fill:${P.faint};font-size:16px;letter-spacing:3.6px;text-transform:uppercase;pointer-events:none;
 transition:fill .18s}
.amap .room.lit + .roomlab,.amap .roomlab.lit{fill:${P.txt}}
.amap .roomstat{fill:${P.faint};font-size:13.5px;letter-spacing:1px;pointer-events:none}
.amap .roomstat.lit{fill:${P.lamp}}
.amap #gFurn{pointer-events:none}
.amap .furn{fill:none;stroke:#3C4E63;stroke-width:1.5;opacity:.5}
.amap .furn.dash{stroke-dasharray:5 5;opacity:.35}
.amap .gi{pointer-events:none;stroke:none}
.amap .unreach .ring{stroke:${P.faint};stroke-dasharray:3 3}
.amap .unreach .core{fill:none;stroke:${P.faint};stroke-width:1.5}
.amap .lbl.off-marks{opacity:1;fill:${P.faint}}
.amap.day #stage{background:#0E1626}
.amap.day .room{fill-opacity:.13;stroke-opacity:.85}
.amap.day .room.lit{fill-opacity:.24}
.amap.day .furn{opacity:.65;stroke:#46596E}
.amap aside,.amap .chips span:not(.clk),.amap .roomlab,.amap .roomstat,.amap #gFurn{
 transition:opacity .9s ease}
.amap .room{transition:fill-opacity .18s,stroke-opacity .18s,opacity .9s ease}
.amap.idle aside,.amap.idle .chips span:not(.clk),.amap.idle .roomlab,.amap.idle .roomstat,
.amap.idle #gFurn{opacity:.25}
.amap .hermes{display:flex;align-items:center;gap:8px;background:transparent;border:1px solid #627394;border-color:var(--ui-border-default,#627394);
  border-radius:8px;color:#9FB2C8;font:inherit;font-size:12.5px;letter-spacing:.14em;cursor:pointer}
.amap .hermes:hover{border-color:#8aa0c8;border-color:var(--ui-border-hover,#8aa0c8)}
.amap .hermes .hdot{width:9px;height:9px;border-radius:50%;background:#3C4E63;flex:none;transition:background .2s,box-shadow .2s}
.amap .hermes .hico{width:20px;height:20px;display:inline-grid;place-items:center;font-size:15px}
.amap .hermes .hico img{width:20px;height:20px;object-fit:contain}
.amap .hermes.st-listening .hdot{background:#FFC85E;box-shadow:0 0 10px #FFC85E;animation:amapvp 1s ease-in-out infinite}
.amap .hermes.st-transcribing .hdot,.amap .hermes.st-thinking .hdot{background:#FFC85E;box-shadow:0 0 6px #FFC85E}
.amap .hermes.st-speaking .hdot{background:#E8E2D6;box-shadow:0 0 8px #E8E2D6}
.amap .hermes.st-offline{opacity:.45}
@keyframes amapvp{0%,100%{opacity:1}50%{opacity:.45}}
.amap .halo{pointer-events:none}
.amap .pulse{pointer-events:none}
.amap .ring{fill:none;stroke:${P.off};stroke-width:2;transition:stroke .18s,stroke-width .18s,transform .12s;
 transform-box:fill-box;transform-origin:center}
.amap .core{stroke:none;fill:${P.off};transition:fill .18s}
.amap .arc{fill:none;stroke:${P.lamp};stroke-width:2.5;stroke-linecap:round;pointer-events:none}
.amap g.lit .ring{stroke:${P.lamp}}
.amap g.lit .core{fill:${P.lamp}}
.amap g.lamp{cursor:pointer}
.amap g.lamp:hover .ring,.amap g.lamp.sel .ring{stroke:${P.ui};stroke-width:2.5}
.amap g.lamp.press .ring{transform:scale(1.18);stroke-width:3}
.amap .lbl{fill:${P.txt};font-size:11px;letter-spacing:.6px;pointer-events:none;opacity:0;transition:opacity .15s;
 paint-order:stroke;stroke:${P.stage};stroke-width:4px}
.amap g.lamp:hover .lbl,.amap g.lamp.sel .lbl,.amap.edit .lbl{opacity:1}
.amap .vtx{fill:${P.stage};stroke:${P.ui};stroke-width:1.5;cursor:move}
.amap .vtx:hover{fill:${P.ui}}
.amap .vtx.shared{fill:${P.ui};stroke:${P.stage}}
.amap .vtx.shared:hover{fill:#9BE0FF}
.amap .guide{stroke:${P.ui};stroke-width:1;stroke-dasharray:4 4;opacity:.85;pointer-events:none}
.amap .coord{fill:${P.ui};font-size:11px;pointer-events:none}
.amap aside{width:320px;flex:0 0 320px;background:${P.panel};border-left:1px solid ${P.line};
 display:flex;flex-direction:column;min-height:0}
.amap aside h2{font-size:10px;letter-spacing:.16em;text-transform:uppercase;color:${P.faint};
 margin:0;padding:14px 14px 6px}
.amap #tray{overflow-y:auto;flex:1 1 auto;touch-action:pan-y}
.amap .item{position:relative;display:flex;align-items:center;gap:10px;padding:0 14px;height:52px;cursor:pointer;
 border-bottom:1px solid #0E141D;transition:background .12s}
.amap .item:hover{background:${P.panel2}}
.amap .item .lvl{position:absolute;left:0;bottom:0;height:3px;opacity:.85;transition:width .25s}
.amap .sw{width:9px;height:9px;border-radius:50%;flex:0 0 auto;background:${P.off}}
.amap .sw.on{background:${P.lamp};box-shadow:0 0 9px ${P.lamp}}
.amap .item .nm{flex:1 1 auto;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:${P.txt}}
.amap .item .sub{color:${P.faint};font-variant-numeric:tabular-nums}
.amap .item input{flex:1;min-height:28px;padding:4px 6px;background:${P.bg};color:${P.txt};border:1px solid #627394;border-color:var(--ui-border-default,#627394);border-radius:3px;font:inherit}
.amap .item input:hover{border-color:#8aa0c8;border-color:var(--ui-border-hover,#8aa0c8)}
.amap #hint{padding:10px 14px;color:${P.faint};font-size:10.5px;letter-spacing:.04em;border-top:1px solid ${P.line};
 flex:0 0 auto;line-height:1.5}
.amap #sheet{position:absolute;left:0;right:0;bottom:0;background:rgba(10,14,21,.94);backdrop-filter:blur(14px);
 border-top:1px solid ${P.line2};transform:translateY(100%);transition:transform .2s cubic-bezier(.2,.7,.2,1);
 padding:18px 20px 22px;z-index:9;max-height:96%;overflow-y:auto}
.amap #sheet.show{transform:translateY(0)}
.amap #sheet .hd{display:flex;align-items:baseline;gap:12px;margin-bottom:16px;flex-wrap:wrap}
.amap #sheet .hd b{font-size:15px;letter-spacing:.14em;text-transform:uppercase;font-weight:600}
.amap #sheet .hd span{color:${P.dim};font-size:11px;letter-spacing:.08em;text-transform:uppercase}
.amap .bar{position:relative;height:62px;background:${P.panel2};border:1px solid #627394;border-color:var(--ui-border-default,#627394);border-radius:4px;
 overflow:hidden;cursor:pointer;touch-action:none}
.amap .bar:hover{border-color:#8aa0c8;border-color:var(--ui-border-hover,#8aa0c8)}
.amap .bar .fill{position:absolute;left:0;top:0;bottom:0;background:linear-gradient(90deg,#4A3A1B,${P.lamp});opacity:.85}
.amap .bar .pct{position:absolute;right:14px;top:50%;transform:translateY(-50%);font-size:20px;font-weight:600;
 font-variant-numeric:tabular-nums;text-shadow:0 1px 4px #000}
.amap .bar .cap{position:absolute;left:14px;top:10px;font-size:9.5px;letter-spacing:.16em;text-transform:uppercase;color:${P.dim}}
.amap .row{display:flex;gap:8px;margin-top:12px;flex-wrap:wrap}
.amap .row button{flex:1 1 0;justify-content:center}
.amap .bar.hue,.amap .bar.sat{background:transparent}
.amap .bar .bg{position:absolute;left:0;right:0;top:0;bottom:0}
.amap .bar.hue .bg{background:linear-gradient(90deg,#FF3B30,#FF9500,#FFE000,#3ED44F,#00CFE8,#2F7BFF,#B14BFF,#FF2D9B,#FF3B30)}
.amap .bar .thumb{position:absolute;top:0;bottom:0;width:3px;margin-left:-2px;background:${P.txt};
 box-shadow:0 0 0 1px rgba(0,0,0,.6),0 0 10px rgba(0,0,0,.45);pointer-events:none}
.amap .swatches{display:flex;gap:7px;margin-top:10px;flex-wrap:wrap}
.amap .swatch{flex:1 1 0;min-width:54px;height:46px;border-radius:4px;border:1px solid #627394;border-color:var(--ui-border-default,#627394);cursor:pointer;
 display:flex;align-items:flex-end;justify-content:center;padding:5px 0 6px;font-size:9px;letter-spacing:.1em;
 text-transform:uppercase;color:#05080C;font-weight:600}
.amap .swatch:hover{border-color:#8aa0c8;border-color:var(--ui-border-hover,#8aa0c8)}
.amap .swatch.w{color:${P.txt};box-shadow:inset 0 0 0 1px ${P.line2}}
.amap .swatch.sel{outline:2px solid ${P.txt};outline-offset:2px}
.amap .animsec{margin-top:14px;border-top:1px solid ${P.line};padding-top:12px}
.amap .animsec .ac{font-size:9.5px;letter-spacing:.16em;text-transform:uppercase;color:${P.dim}}
.amap .achips{display:flex;gap:6px;margin-top:9px;flex-wrap:wrap}
.amap .achip{flex:1 1 calc(20% - 5px);min-width:70px;height:34px;border:1px solid #627394;border-color:var(--ui-border-default,#627394);border-radius:4px;
 display:flex;align-items:center;justify-content:center;font-size:9px;letter-spacing:.08em;text-transform:uppercase;
 font-weight:600;color:#F4F8FC;text-shadow:0 1px 3px rgba(0,0,0,.75);cursor:pointer}
.amap .achip:hover{border-color:#8aa0c8;border-color:var(--ui-border-hover,#8aa0c8)}
.amap .achip.sel{outline:2px solid ${P.txt};outline-offset:2px}
.amap .achip.stop{background:${P.panel2};color:${P.bad};min-width:60px;flex:0 0 auto;padding:0 14px}
.amap #toast{position:absolute;top:16px;left:50%;transform:translateX(-50%) translateY(-6px);background:rgba(17,26,38,.96);
 border:1px solid #627394;border-color:var(--ui-border-default,#627394);color:${P.txt};padding:9px 16px;border-radius:4px;font-size:11px;letter-spacing:.08em;
 text-transform:uppercase;opacity:0;transition:opacity .2s,transform .2s;pointer-events:none;z-index:20}
.amap #toast.show{opacity:1;transform:translateX(-50%) translateY(0)}
.amap #toast.bad{border-color:${P.bad};color:${P.bad}}
.amap dialog{background:${P.panel};color:${P.txt};border:1px solid #627394;border-color:var(--ui-border-default,#627394);border-radius:6px;padding:20px;
 min-width:min(520px,92vw);font-family:inherit}
.amap dialog::backdrop{background:rgba(3,5,8,.7)}
.amap dialog b{letter-spacing:.16em;text-transform:uppercase;font-size:12px}
.amap dialog label{display:block;color:${P.faint};font-size:10px;letter-spacing:.14em;text-transform:uppercase;margin:14px 0 5px}
.amap dialog input,.amap dialog select,.amap dialog textarea{width:100%;background:${P.bg};color:${P.txt};
 border:1px solid #627394;border-color:var(--ui-border-default,#627394);border-radius:4px;padding:9px;font:inherit;min-height:38px;touch-action:auto}
.amap dialog input:hover,.amap dialog select:hover,.amap dialog textarea:hover{border-color:#8aa0c8;border-color:var(--ui-border-hover,#8aa0c8)}
.amap .trow{display:flex;gap:8px;margin-top:16px}
.amap .trow button{flex:1;justify-content:center}
.amap button:focus,.amap input:focus,.amap select:focus,.amap textarea:focus,.amap .hermes:focus,.amap .bar:focus,.amap .swatch:focus,.amap .achip:focus,.amap #tray:focus{outline:2px solid #2dccd3;outline-color:var(--ui-border-active,#2dccd3);outline-offset:2px}
.amap #tray:focus{outline-offset:-2px}
.amap input:focus,.amap select:focus,.amap textarea:focus,.amap .item input:focus,.amap dialog input:focus,.amap dialog select:focus,.amap dialog textarea:focus{border-color:#2dccd3;border-color:var(--ui-border-active,#2dccd3)}
.amap button.solid:focus{box-shadow:0 0 0 2px #05070B}
@media (max-width:1100px){.amap aside{display:none}}
`;

function escAttr(s) {
  return String(s).replace(/&/g, "&amp;").replace(/"/g, "&quot;").replace(/</g, "&lt;");
}

export function buildSkeleton(originPlaceholder) {
  const placeholder = escAttr(originPlaceholder || DEFAULT_ORIGIN_PLACEHOLDER);
  return `
<header>
  <div class="brand"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round"><path d="M3 21V7l9-4 9 4v14"/><path d="M9 21v-6h6v6"/></svg><span class="ttl"></span></div>
  <div class="chips" id="chips"></div>
  <button id="bHermes" class="hermes hide" title="Hermes voice \u2014 hold the Windows key on this panel to speak">
    <span class="hdot"></span><span class="hico"></span><span class="htx">HERMES</span></button>
  <div class="spacer"></div>
  <button id="bUndo" class="icon hide" title="Undo (Cmd/Ctrl+Z)">${ICON.undo}</button>
  <span id="sceneBtns" style="display:contents"></span>
  <button id="bAllOff" title="Turn every mapped light off">${ICON.power}<span>All off</span></button>
  <button id="bEdit" title="Edit rooms and lamp positions">${ICON.edit}<span>Edit</span></button>
  <button id="bDone" class="solid hide" title="Finish editing (Esc)">${ICON.done}<span>Done</span></button>
  <button id="bGear" class="icon hide" title="Connection">${ICON.gear}</button>
  <button id="bHome" class="icon" title="Reset view">${ICON.home}</button>
</header>
<main>
  <div id="stage">
    <svg class="map" id="svg" viewBox="-25 -25 1400 850" preserveAspectRatio="xMidYMid meet">
      <defs id="gDefs"></defs>
      <g id="gGrid" class="grid"></g><g id="gRooms"></g><g id="gFurn"></g><g id="gDoors"></g><g id="gHalo"></g><g id="gLamps"></g>
      <g id="gGuides"></g><g id="gEdit"></g>
    </svg>
    <div id="toast"></div>
    <div id="sheet"></div>
  </div>
  <aside id="aside">
    <h2 id="trayTitle">Lights</h2>
    <div id="tray"></div>
    <div id="hint"></div>
  </aside>
</main>
<dialog id="dlgSettings">
  <b>Connection</b>
  <div id="connState" style="color:${P.dim};font-size:11px;margin:10px 0 2px"></div>
  <label>Access token (blank = reuse the HA browser session)</label>
  <input id="tok" type="password" placeholder="long-lived access token" autocomplete="off" autocapitalize="none">
  <label>Origin (blank = same server as this page)</label>
  <input id="origin" placeholder="${placeholder}" autocapitalize="none">
  <label>Brightness mode</label>
  <select id="bmode"><option value="instant">Set brightness immediately</option><option value="transition">Fade over 0.4 s</option></select>
  <div class="trow"><button id="saveSettings" class="solid">Save</button><button id="closeSettings">Close</button></div>
</dialog>
<dialog id="dlgImport">
  <b>Import layout</b>
  <label>Paste layout JSON, or load a file</label>
  <input id="fileIn" type="file" accept=".json,application/json">
  <textarea id="jsonIn" rows="8" style="font-size:11px"></textarea>
  <div class="trow"><button id="doImport" class="solid">Import</button><button id="closeImport">Cancel</button></div>
</dialog>`;
}

export const HINT_LIVE =
  "Tap a lamp to toggle. Drag up or down on a lamp for brightness. Tap a room for room controls. Right-click or long-press a lamp for full control.";
export const HINT_EDIT =
  "Solid handle = corner shared by several rooms (moves them all, walls stay square). Drag a lamp to reposition it, or drag a lamp out of the side list onto the map. Cmd/Ctrl+Z undoes; Esc or Done exits.";
