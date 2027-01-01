var __defProp = Object.defineProperty;
var __getOwnPropSymbols = Object.getOwnPropertySymbols;
var __hasOwnProp = Object.prototype.hasOwnProperty;
var __propIsEnum = Object.prototype.propertyIsEnumerable;
var __defNormalProp = (obj, key, value) => key in obj ? __defProp(obj, key, { enumerable: true, configurable: true, writable: true, value }) : obj[key] = value;
var __spreadValues = (a, b) => {
  for (var prop in b || (b = {}))
    if (__hasOwnProp.call(b, prop))
      __defNormalProp(a, prop, b[prop]);
  if (__getOwnPropSymbols)
    for (var prop of __getOwnPropSymbols(b)) {
      if (__propIsEnum.call(b, prop))
        __defNormalProp(a, prop, b[prop]);
    }
  return a;
};
const SVGNS = "http://www.w3.org/2000/svg";
const $ = (s) => document.querySelector(s);
const escHtml = (v) => (v == null ? "" : String(v)).replace(/[&<>"']/g, (ch) => ({
  "&": "&amp;",
  "<": "&lt;",
  ">": "&gt;",
  '"': "&quot;",
  "'": "&#39;"
}[ch]));
const safeImageUrl = (u) => {
  if (typeof u !== "string") return null;
  const s = u.trim();
  if (!s || /[\x00-\x1f\x7f]/.test(s)) return null;
  if (/^data:image\/[a-z0-9.+-]+(?:;[a-z0-9=+-]+)*,/i.test(s)) return s;
  if (/^https?:\/\//i.test(s)) return s;
  if (/^(?:\/(?!\/)|\.\/|\.\.\/)/.test(s)) return s;
  if (!/^[a-z][a-z0-9+.-]*:/i.test(s) && !s.startsWith("//")) return s;
  return null;
};
function safeStorageGet(key) {
  try {
    return localStorage.getItem(key);
  } catch (e) {
    return null;
  }
}
function safeStorageSet(key, value) {
  try {
    localStorage.setItem(key, value);
    return true;
  } catch (e) {
    return false;
  }
}
function safeStorageRemove(key) {
  try {
    localStorage.removeItem(key);
    return true;
  } catch (e) {
    return false;
  }
}
function readFileText(file) {
  if (file && typeof file.text === "function") {
    return file.text();
  }
  return new Promise(function (resolve, reject) {
    if (typeof FileReader === "undefined") {
      reject(new Error("FileReader is not supported"));
      return;
    }
    var reader = new FileReader();
    reader.onload = function () {
      resolve(typeof reader.result === "string" ? reader.result : "");
    };
    reader.onerror = function () {
      reject(reader.error || new Error("failed to read file"));
    };
    reader.onabort = function () {
      reject(new Error("file read aborted"));
    };
    try {
      reader.readAsText(file, "utf-8");
    } catch (err) {
      reject(err);
    }
  });
}
const P = {
  bg: "#05070B",
  stage: "#0B1220",
  panel: "#0D131C",
  panel2: "#16202E",
  line: "#24303D",
  line2: "#33465C",
  txt: "#DCE6EF",
  dim: "#8FA2B4",
  faint: "#8295A8",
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
const KNOWN = {
  "light.living_room_lr1": "Living 1",
  "light.living_room_lr2": "Living 2",
  "light.living_room_lr3": "Living 3",
  "light.living_room_hue_lightstrip_plus_1": "Strip",
  "light.kitchen_ki1": "Kitchen 1",
  "light.kitchen_ki2": "Kitchen 2",
  "light.kitchen_ki3": "Kitchen 3",
  "light.kitchen_ki4": "Kitchen 4",
  "light.office_office_1": "Office 1",
  "light.office_office_2": "Office 2",
  "light.office_office_3": "Office 3",
  "light.office_office_4": "Office 4",
  "light.bedroom_be1": "Bed 1",
  "light.bedroom_be2": "Bed 2",
  "light.bedroom_be3": "Bed 3",
  "light.bedroom_be4": "Bed 4",
  "light.hallway_hall": "Hall"
};
const DEFAULT = {
  meta: { name: "Apartment", grid: 25, planRev: 20261112 },
  rooms: [
    { id: "closet", name: "Closet", p: [[250, 0], [400, 0], [400, 200], [250, 200]] },
    { id: "bathroom", name: "Bathroom", p: [[400, 0], [700, 0], [700, 250], [400, 250]] },
    { id: "kitchen", name: "Kitchen", p: [[700, 0], [1e3, 0], [1e3, 250], [700, 250]] },
    { id: "dining_room", name: "Dining Room", p: [[1e3, 0], [1350, 0], [1350, 400], [1e3, 400]] },
    { id: "hallway", name: "Hallway", p: [[400, 250], [1e3, 250], [1e3, 400], [400, 400]] },
    { id: "bedroom", name: "Bedroom", p: [[250, 200], [400, 200], [400, 400], [700, 400], [700, 800], [250, 800]] },
    { id: "living_room", name: "Living Room", p: [[700, 400], [1350, 400], [1350, 800], [700, 800]] },
    { id: "patio", name: "Enclosed Patio", p: [[0, 350], [250, 350], [250, 800], [0, 800]] }
  ],
  lights: [
    { e: "light.living_room_lr1", x: 800, y: 475, kind: "spot" },
    { e: "light.living_room_lr2", x: 1075, y: 300, kind: "spot" },
    { e: "light.living_room_lr3", x: 1250, y: 475, kind: "spot" },
    { e: "light.living_room_hue_lightstrip_plus_1", x: 1025, y: 750, kind: "linear" },
    { e: "light.kitchen_ki1", x: 775, y: 75, kind: "spot" },
    { e: "light.kitchen_ki2", x: 925, y: 75, kind: "spot" },
    { e: "light.kitchen_ki3", x: 775, y: 175, kind: "spot" },
    { e: "light.kitchen_ki4", x: 925, y: 175, kind: "spot" },
    { e: "light.office_office_1", x: 1075, y: 100, kind: "spot" },
    { e: "light.office_office_2", x: 1275, y: 100, kind: "spot" },
    { e: "light.office_office_3", x: 1025, y: 475, kind: "spot" },
    { e: "light.office_office_4", x: 1275, y: 300, kind: "spot" },
    { e: "light.bedroom_be1", x: 375, y: 500, kind: "spot" },
    { e: "light.bedroom_be2", x: 575, y: 500, kind: "spot" },
    { e: "light.bedroom_be3", x: 375, y: 700, kind: "spot" },
    { e: "light.bedroom_be4", x: 575, y: 700, kind: "spot" },
    { e: "light.hallway_hall", x: 650, y: 325, kind: "spot" }
  ],
  /* furniture glyphs: low-alpha linework so rooms read as rooms, not polygons.
     t: r=rect, c=circle, d=dashed rect. Static — never repainted per frame. */
  furn: [
    { t: "d", x: 790, y: 540, w: 390, h: 200 },
    // living rug
    { t: "r", x: 760, y: 745, w: 300, h: 45 },
    // living sofa
    { t: "r", x: 850, y: 630, w: 140, h: 70 },
    // coffee table
    { t: "r", x: 1330, y: 560, w: 18, h: 120 },
    // tv stand (east wall)
    { t: "r", x: 1200, y: 600, w: 80, h: 80 },
    // armchair
    { t: "r", x: 1040, y: 60, w: 240, h: 90 },
    // office desk
    { t: "c", x: 1160, y: 190, r: 26 },
    // office chair
    { t: "r", x: 705, y: 5, w: 290, h: 35 },
    // kitchen counter
    { t: "r", x: 780, y: 10, w: 50, h: 25 },
    // sink
    { t: "r", x: 880, y: 10, w: 50, h: 25 },
    // hob
    { t: "r", x: 955, y: 5, w: 40, h: 50 },
    // fridge
    { t: "r", x: 800, y: 110, w: 100, h: 70 },
    // kitchen table
    { t: "c", x: 770, y: 145, r: 17 },
    // chair
    { t: "c", x: 930, y: 145, r: 17 },
    // chair
    { t: "r", x: 300, y: 600, w: 200, h: 180 },
    // bed
    { t: "r", x: 315, y: 612, w: 75, h: 28 },
    // pillow
    { t: "r", x: 410, y: 612, w: 75, h: 28 },
    // pillow
    { t: "r", x: 520, y: 610, w: 50, h: 50 },
    // nightstand
    { t: "r", x: 260, y: 10, w: 18, h: 180 },
    // closet shelf W
    { t: "r", x: 378, y: 10, w: 14, h: 180 },
    // closet shelf E
    { t: "r", x: 412, y: 18, w: 138, h: 88 },
    // bath tub
    { t: "r", x: 580, y: 15, w: 60, h: 40 },
    // bath sink
    { t: "c", x: 640, y: 205, r: 19 },
    // toilet
    { t: "d", x: 450, y: 295, w: 450, h: 60 },
    // hall runner
    { t: "c", x: 60, y: 420, r: 20 },
    // patio plant
    { t: "r", x: 40, y: 600, w: 70, h: 70 },
    // patio chair
    { t: "c", x: 155, y: 640, r: 25 }
    // patio table
  ],
  /* openings: swing/slider glyphs; `side` picks which way the leaf swings. */
  doors: [
    { name: "closet_bedroom", p: [300, 200], q: [350, 200], kind: "swing", into: "closet", side: -1 },
    { name: "bathroom", p: [475, 250], q: [525, 250], kind: "swing", into: "bathroom", side: -1 },
    { name: "kitchen", p: [800, 250], q: [850, 250], kind: "swing", into: "kitchen", side: -1 },
    { name: "dining", p: [1e3, 275], q: [1e3, 325], kind: "swing", into: "dining_room", side: -1 },
    { name: "living", p: [775, 400], q: [825, 400], kind: "swing", into: "living_room", side: 1 },
    { name: "bedroom", p: [475, 400], q: [525, 400], kind: "swing", into: "bedroom", side: 1 },
    { name: "dining_living", p: [1125, 400], q: [1175, 400], kind: "swing", into: "dining_room", side: -1 },
    { name: "entrance", p: [1350, 625], q: [1350, 675], kind: "swing", into: "living_room", side: 1 },
    { name: "patio_slider", p: [250, 475], q: [250, 600], kind: "slider", into: "bedroom", side: -1 }
  ],
  /* scenes are deliberately NOT "everything on": Goodnight leaves a floor-lit path.
     script:{room:haScript} delegates that room to a Home Assistant script instead of
     setting values here — Goodnight's bedroom uses goodnight_fade (HA script: native
     30-min ramp from current brightness to off). The timer lives in HA, so a panel
     reload mid-fade does not break it. */
  scenes: [
    { name: "Goodnight", script: { bedroom: "goodnight_fade" }, rooms: { living_room: 0, hallway: 8, kitchen: 0, dining_room: 0 } },
    { name: "Movie", rooms: { living_room: 20, dining_room: 0, kitchen: 0, hallway: 4, bedroom: 0 } }
  ]
};
function validateLayout(j) {
  const isObj = (v) => Boolean(v) && typeof v === "object" && !Array.isArray(v);
  const isNum = (v) => typeof v === "number" && Number.isFinite(v);
  const isPt = (pt) => Array.isArray(pt) && pt.length === 2 && isNum(pt[0]) && isNum(pt[1]);
  if (!isObj(j)) return false;
  if (!Array.isArray(j.rooms) || !Array.isArray(j.lights)) return false;
  for (let i = 0; i < j.rooms.length; i++) {
    const r = j.rooms[i];
    if (!isObj(r) || typeof r.id !== "string" || typeof r.name !== "string") return false;
    if (!Array.isArray(r.p) || r.p.length < 3) return false;
    for (let k = 0; k < r.p.length; k++) {
      if (!isPt(r.p[k])) return false;
    }
  }
  for (let i = 0; i < j.lights.length; i++) {
    const l = j.lights[i];
    if (!isObj(l) || typeof l.e !== "string" || !isNum(l.x) || !isNum(l.y)) return false;
  }
  if (j.doors !== undefined) {
    if (!Array.isArray(j.doors)) return false;
    for (let i = 0; i < j.doors.length; i++) {
      const d = j.doors[i];
      if (!isObj(d) || !isPt(d.p) || !isPt(d.q)) return false;
      if (d.kind !== undefined && typeof d.kind !== "string") return false;
      if (d.side !== undefined && !isNum(d.side)) return false;
    }
  }
  if (j.furn !== undefined) {
    if (!Array.isArray(j.furn)) return false;
    for (let i = 0; i < j.furn.length; i++) {
      const f = j.furn[i];
      if (!isObj(f) || typeof f.t !== "string" || !isNum(f.x) || !isNum(f.y)) return false;
      if (f.t === "r" || f.t === "d") {
        if (!isNum(f.w) || !isNum(f.h)) return false;
      } else if (f.t === "c") {
        if (!isNum(f.r)) return false;
      } else {
        return false;
      }
    }
  }
  if (j.scenes !== undefined) {
    if (!Array.isArray(j.scenes)) return false;
    for (let i = 0; i < j.scenes.length; i++) {
      const sc = j.scenes[i];
      if (!isObj(sc) || typeof sc.name !== "string") return false;
      if (sc.rooms !== undefined) {
        if (!isObj(sc.rooms)) return false;
        for (const k in sc.rooms) {
          if (__hasOwnProp.call(sc.rooms, k) && !isNum(sc.rooms[k])) return false;
        }
      }
      if (sc.script !== undefined) {
        if (!isObj(sc.script)) return false;
        for (const k in sc.script) {
          if (__hasOwnProp.call(sc.script, k) && typeof sc.script[k] !== "string") return false;
        }
      }
    }
  }
  if (j.meta !== undefined) {
    if (!isObj(j.meta)) return false;
    if (j.meta.grid !== undefined && (!isNum(j.meta.grid) || j.meta.grid <= 0)) return false;
  }
  if (j.hidden !== undefined) {
    if (!Array.isArray(j.hidden)) return false;
    for (var i = 0; i < j.hidden.length; i++) {
      if (typeof j.hidden[i] !== "string") return false;
    }
  }
  return true;
}
const ico = (d, extra) => `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">${d}</svg>`;
const ICON = {
  home: ico('<path d="M3 21h18M6 21V9l6-5 6 5v12"/>'),
  power: ico('<path d="M12 3v9"/><path d="M6.6 6.6a8 8 0 1 0 10.8 0"/>'),
  edit: ico('<path d="M4 20h4L20 8l-4-4L4 16v4z"/>'),
  done: ico('<path d="M4 12.5 9.5 18 20 6.5"/>'),
  gear: ico('<circle cx="12" cy="12" r="3.2"/><path d="M12 3v2.4M12 18.6V21M21 12h-2.4M5.4 12H3M18.4 5.6l-1.7 1.7M7.3 16.7l-1.7 1.7M18.4 18.4l-1.7-1.7M7.3 7.3 5.6 5.6"/>'),
  moon: ico('<path d="M20 14.5A8.5 8.5 0 1 1 9.5 4a6.8 6.8 0 0 0 10.5 10.5z"/>'),
  film: ico('<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M8 5v14M16 5v14M3 12h18"/>'),
  undo: ico('<path d="M9 14 4 9l5-5"/><path d="M4 9h9a6 6 0 1 1 0 12H8"/>')
};
const STYLE = `
.amap{position:absolute;top:0;right:0;bottom:0;left:0;display:flex;flex-direction:column;background:${P.bg};color:${P.txt};
 font:0.8125rem/1.45 'JetBrains Mono','SF Mono',SFMono-Regular,Menlo,Consolas,monospace;letter-spacing:.02em;
 user-select:none;-webkit-user-select:none;touch-action:none;overflow:hidden}
.amap *{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
.amap svg.ic{width:15px;height:15px;display:block;flex:0 0 auto}
/* header reflow & Chrome 56 margin spacing (WCAG 1.4.10 / 2.5.8) */
.amap header{display:flex;flex-wrap:wrap;align-items:center;padding:2px 16px;min-height:56px;height:auto;flex:0 0 auto;
 background:${P.panel};border-bottom:1px solid ${P.line};z-index:6}
.amap header>*{margin:3px 10px 3px 0}
.amap header>*:last-child{margin-right:0}
.amap header>.spacer,.amap header>#sceneBtns{margin:0}
.amap #sceneBtns{display:inline-flex;flex-wrap:wrap;align-items:center;max-width:100%}
.amap #sceneBtns>button{margin:3px 10px 3px 0}
.amap .brand{display:flex;align-items:center;flex-shrink:0;color:${P.txt};font-weight:600;letter-spacing:.22em;
 text-transform:uppercase;font-size:0.6875rem}
.amap .brand>*+*{margin-left:8px}
.amap .brand svg{width:14px;height:14px;color:${P.ui};flex-shrink:0}
.amap .chips{display:flex;flex-wrap:wrap;align-items:center;color:${P.dim};font-size:0.8125rem;letter-spacing:.06em;
 text-transform:uppercase;overflow:visible;white-space:normal;min-width:0;max-width:100%;overflow-wrap:break-word;word-wrap:break-word}
.amap .chips>span{margin:2px 18px 2px 0;min-width:0;max-width:100%;overflow-wrap:break-word;word-wrap:break-word}
.amap .chips>span:last-child{margin-right:0}
.amap .chips b{color:${P.txt};font-weight:600;font-size:1rem;font-variant-numeric:tabular-nums}
.amap .chips .clk{font-size:2rem;line-height:1.1;font-weight:600;letter-spacing:.04em;color:${P.txt};
 font-variant-numeric:tabular-nums;text-transform:none}
.amap .chips .warn{color:${P.lamp}}
.amap .spacer{flex:1 1 auto;min-width:8px}
.amap button{font:inherit;letter-spacing:.1em;text-transform:uppercase;font-size:0.71875rem;color:${P.txt};
 background:transparent;border:1px solid #627394;border-color:var(--ui-border-default,#627394);border-radius:4px;padding:4px 14px;min-height:44px;height:auto;
 display:inline-flex;align-items:center;flex-shrink:0;cursor:pointer;transition:background .15s,border-color .15s,color .15s}
.amap button>*+*{margin-left:7px}
.amap button:hover{border-color:#8aa0c8;border-color:var(--ui-border-hover,#8aa0c8);background:${P.panel2}}
.amap button:active{background:#16202d}
.amap button.icon{width:44px;min-width:44px;min-height:44px;padding:0;justify-content:center;flex-shrink:0}
.amap button.scene{min-height:44px;height:auto;font-size:0.78125rem;letter-spacing:.14em;font-weight:600}
.amap button.scene>*+*{margin-left:9px}
.amap button.scene svg{width:18px;height:18px}
.amap button.solid{background:${P.ui};border-color:${P.ui};color:#04121B;font-weight:600}
.amap button.solid:hover{background:#7BD4F8;border-color:#7BD4F8}
.amap button.on{border-color:${P.ui};color:${P.ui}}
.amap button.rfmap-btn{min-height:44px;height:auto;font-size:0.75rem;letter-spacing:.14em;font-weight:600}
.amap button.rfmap-btn .rfdot{width:8px;height:8px;border-radius:50%;background:#475569;flex:0 0 auto;display:inline-block}
.amap button.rfmap-btn.on{border-color:#22d3ee;color:#67e8f9;background:rgba(34,211,238,.12);box-shadow:0 0 12px rgba(34,211,238,.22)}
.amap button.rfmap-btn.on .rfdot{background:#22d3ee;box-shadow:0 0 6px #22d3ee}
.amap #gRfmap{pointer-events:none}
.amap .rfmap-poly{pointer-events:none;transition:fill-opacity .2s,stroke-opacity .2s}
.amap .rfmap-poly.st-occupied{fill:#14b8a6;fill-opacity:.18;stroke:#2dd4bf;stroke-width:2.5;stroke-opacity:.95}
.amap .rfmap-poly.st-quiet{fill:#47695c;fill-opacity:.14;stroke:#4d7c6f;stroke-width:1.6;stroke-opacity:.85}
.amap .rfmap-poly.st-standby{fill:#94a3b8;fill-opacity:.04;stroke:#64748b;stroke-width:1.6;stroke-dasharray:6 4;stroke-opacity:.8}
.amap .rfmap-lbl{font-size:0.75rem;letter-spacing:.9px;text-transform:uppercase;pointer-events:none}
.amap .rfmap-lbl.st-occupied{fill:#5eead4;font-weight:700}
.amap .rfmap-lbl.st-quiet{fill:#6ee7b7;fill-opacity:.82}
.amap .rfmap-lbl.st-standby{fill:#8fa2b4;fill-opacity:.9}
.amap .rfmap-panel{padding:12px 14px 12px;border-bottom:1px solid ${P.line};flex:0 0 auto;background:${P.panel}}
.amap .rfmap-hd{display:flex;align-items:center;justify-content:space-between;margin-bottom:8px}
.amap .rfmap-hd-ttl{font-size:0.65625rem;letter-spacing:.18em;text-transform:uppercase;color:${P.dim};font-weight:600}
.amap .rfmap-age{font-size:0.625rem;letter-spacing:.12em;text-transform:uppercase;color:#22d3ee;font-weight:600;font-variant-numeric:tabular-nums}
.amap .rfmap-age.stale{color:${P.lamp}}
.amap .rfmap-pill{display:flex;align-items:center;padding:7px 10px;border-radius:4px;border:1px solid #334155;background:rgba(15,23,42,.55);margin-bottom:9px}
.amap .rfmap-pill.st-occupied{border-color:rgba(45,212,191,.45);background:rgba(20,184,166,.12)}
.amap .rfmap-pill.st-quiet{border-color:rgba(77,124,111,.55);background:rgba(71,105,92,.14)}
.amap .rfmap-pill.st-standby{border-style:dashed;border-color:#475569;background:rgba(148,163,184,.06)}
.amap .rfmap-pdot{width:8px;height:8px;border-radius:50%;flex:0 0 auto;margin-right:8px;background:#64748b}
.amap .rfmap-pill.st-occupied .rfmap-pdot{background:#2dd4bf;box-shadow:0 0 6px #2dd4bf}
.amap .rfmap-pill.st-quiet .rfmap-pdot{background:#6ee7b7}
.amap .rfmap-pill.st-standby .rfmap-pdot{background:#94a3b8}
.amap .rfmap-ptxt{font-size:0.71875rem;letter-spacing:.09em;text-transform:uppercase;font-weight:600;color:${P.txt};min-width:0;overflow-wrap:break-word;word-wrap:break-word}
.amap .rfmap-pill.st-occupied .rfmap-ptxt{color:#99f6e4}
.amap .rfmap-pill.st-quiet .rfmap-ptxt{color:#a7f3d0}
.amap .rfmap-pill.st-standby .rfmap-ptxt{color:#cbd5e1}
.amap .rfmap-cal{font-size:0.625rem;letter-spacing:.12em;text-transform:uppercase;color:${P.txt};font-weight:600;margin-bottom:6px;font-variant-numeric:tabular-nums}
.amap .rfmap-gates{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;font-size:0.625rem;letter-spacing:.08em;text-transform:uppercase;color:${P.dim};margin-bottom:6px}
.amap .rfmap-gate{margin:2px 6px 2px 0;white-space:nowrap}
.amap .rfmap-gate:last-child{margin-right:0}
.amap .rfmap-gate b{font-weight:700}
.amap .rfmap-gate .gs-pass{color:#34d399}
.amap .rfmap-gate .gs-ready{color:#22d3ee}
.amap .rfmap-gate .gs-pending{color:#94a3b8}
.amap .rfmap-gate .gs-blocked{color:#f59e0b}
.amap .rfmap-gate .gs-fail{color:${P.bad}}
.amap .rfmap-note{font-size:0.625rem;color:${P.faint};line-height:1.35;margin:0}
.amap button.rfmotion-btn{position:absolute;top:14px;left:14px;z-index:4;min-height:44px;height:auto;font-size:0.75rem;letter-spacing:.14em;font-weight:600;background:rgba(13,19,28,.88)}
.amap button.rfmotion-btn .rfmdot{width:8px;height:8px;border-radius:50%;background:#475569;flex:0 0 auto;display:inline-block}
.amap button.rfmotion-btn.on{border-color:#22d3ee;color:#67e8f9;background:rgba(34,211,238,.12);box-shadow:0 0 12px rgba(34,211,238,.22)}
.amap button.rfmotion-btn.on .rfmdot{background:#94a3b8}
.amap button.rfmotion-btn.on.st-still{border-color:#34d399;color:#6ee7b7;background:rgba(16,185,129,.12);box-shadow:0 0 12px rgba(16,185,129,.22)}
.amap button.rfmotion-btn.on.st-still .rfmdot{background:#34d399;box-shadow:0 0 6px #34d399}
.amap button.rfmotion-btn.on.st-motion{border-color:#f59e0b;color:#fde68a;background:rgba(245,158,11,.16);box-shadow:0 0 14px rgba(245,158,11,.30)}
.amap button.rfmotion-btn.on.st-motion .rfmdot{background:#f59e0b;box-shadow:0 0 8px #f59e0b}
.amap #gRfMotion{pointer-events:none}
.amap .rfmotion-ring-outer{pointer-events:none;transition:fill-opacity .2s,stroke-opacity .2s}
.amap .rfmotion-ring-outer.st-motion{fill:#f59e0b;fill-opacity:.18;stroke:#fbbf24;stroke-width:3;stroke-opacity:.95}
.amap .rfmotion-ring-outer.st-still{fill:#10b981;fill-opacity:.09;stroke:#34d399;stroke-width:2;stroke-opacity:.82}
.amap .rfmotion-ring-outer.st-standby{fill:#94a3b8;fill-opacity:.04;stroke:#64748b;stroke-width:1.8;stroke-dasharray:6 5;stroke-opacity:.8}
.amap .rfmotion-ring-inner{pointer-events:none}
.amap .rfmotion-ring-inner.st-motion{fill:#f59e0b;fill-opacity:.22;stroke:#fde68a;stroke-width:2;stroke-opacity:.95}
.amap .rfmotion-ring-inner.st-still{fill:#10b981;fill-opacity:.14;stroke:#6ee7b7;stroke-width:1.6;stroke-opacity:.85}
.amap .rfmotion-ring-inner.st-standby{fill:#64748b;fill-opacity:.08;stroke:#94a3b8;stroke-width:1.4;stroke-dasharray:4 4;stroke-opacity:.8}
.amap .rfmotion-dot{pointer-events:none}
.amap .rfmotion-dot.st-motion{fill:#fbbf24;stroke:#05070B;stroke-width:2}
.amap .rfmotion-dot.st-still{fill:#34d399;stroke:#05070B;stroke-width:2}
.amap .rfmotion-dot.st-standby{fill:#94a3b8;stroke:#05070B;stroke-width:2}
.amap .rfmotion-pill{fill:#080c17;fill-opacity:.92;stroke-width:1.8}
.amap .rfmotion-pill.st-motion{stroke:#f59e0b}
.amap .rfmotion-pill.st-still{stroke:#34d399}
.amap .rfmotion-pill.st-standby{stroke:#64748b;stroke-dasharray:5 3}
.amap .rfmotion-pdot.st-motion{fill:#fbbf24}
.amap .rfmotion-pdot.st-still{fill:#34d399}
.amap .rfmotion-pdot.st-standby{fill:#94a3b8}
.amap .rfmotion-state{font-size:0.8125rem;letter-spacing:.12em;text-transform:uppercase;font-weight:700;pointer-events:none}
.amap .rfmotion-state.st-motion{fill:#fde68a}
.amap .rfmotion-state.st-still{fill:#6ee7b7}
.amap .rfmotion-state.st-standby{fill:#cbd5e1}
.amap .rfmotion-metrics{font-size:0.6875rem;letter-spacing:.08em;text-transform:uppercase;fill:${P.dim};font-variant-numeric:tabular-nums;pointer-events:none}
.amap .hide{display:none!important}
.amap main{flex:1 1 auto;display:flex;min-height:0}
.amap #stage{flex:1 1 auto;position:relative;overflow:hidden;background:${P.stage}}
.amap #stage::after{content:"";position:absolute;top:0;right:0;bottom:0;left:0;pointer-events:none;
 background:radial-gradient(125% 95% at 50% 42%,transparent 62%,rgba(0,0,0,.30))}
.amap svg.map{position:absolute;top:0;right:0;bottom:0;left:0;width:100%;height:100%;display:block;cursor:grab;touch-action:none}
.amap .grid path{stroke:${P.line2};stroke-width:1;fill:none;opacity:.42}
.amap .grid path.major{stroke:${P.line2};opacity:.72}
.amap .room{stroke-width:2;fill-opacity:.09;stroke-opacity:.72;transition:fill-opacity .18s,stroke-opacity .18s;cursor:pointer}
.amap .room.lit{fill-opacity:.20;stroke-opacity:1}
.amap .room:hover{fill-opacity:.15}
.amap .room.sel{stroke:${P.ui};stroke-opacity:1;fill-opacity:.22;stroke-dasharray:6 4}
.amap .roomtex{pointer-events:none;stroke:none}
.amap .door-gap{stroke:${P.stage};stroke-width:6;stroke-linecap:butt}
.amap .door-leaf{stroke:${P.dim};stroke-width:2;stroke-linecap:round}
.amap .roomlab{fill:${P.faint};font-size:1rem;letter-spacing:3.6px;text-transform:uppercase;pointer-events:none;
 transition:fill .18s}
.amap .room.lit + .roomlab,.amap .roomlab.lit{fill:${P.txt}}
.amap .roomstat{fill:${P.faint};font-size:0.84375rem;letter-spacing:1px;pointer-events:none}
.amap .roomstat.lit{fill:${P.lamp}}
.amap #gFurn{pointer-events:none}
.amap .furn{fill:none;stroke:#3C4E63;stroke-width:1.5;opacity:.5}
.amap .furn.dash{stroke-dasharray:5 5;opacity:.35}
.amap .gi{pointer-events:none;stroke:none}
.amap .unreach .ring{stroke:${P.faint};stroke-dasharray:3 3}
.amap .unreach .core{fill:none;stroke:${P.faint};stroke-width:1.5}
.amap .lbl.off-marks{opacity:1;fill:${P.faint}}
/* day/night tone: static class swap driven by sun.sun \u2014 never an animated filter */
.amap.day #stage{background:#0E1626}
.amap.day .room{fill-opacity:.13;stroke-opacity:.85}
.amap.day .room.lit{fill-opacity:.24}
.amap.day .furn{opacity:.65;stroke:#46596E}
/* idle ambient state: one class flip, one CSS transition \u2014 no continuous animation.
   NOTE: the .room transition below must name fill-opacity/stroke-opacity too \u2014 a bare
   opacity transition would override .room's earlier transition wholesale. */
.amap aside,.amap .chips span:not(.clk),.amap #gFurn{
 transition:opacity .9s ease,color .9s ease}
.amap .roomlab,.amap .roomstat{transition:fill .9s ease}
.amap .room{transition:fill-opacity .18s,stroke-opacity .18s,opacity .9s ease}
.amap.idle #gFurn{opacity:.25}
.amap.idle aside .nm,.amap.idle aside .sub,.amap.idle aside h2,.amap.idle #hint,
.amap.idle .chips span:not(.clk),.amap.idle .chips span:not(.clk) b{color:${P.faint}}
.amap.idle aside .sw,.amap.idle aside .lvl{opacity:.45}
.amap.idle .roomlab,.amap.idle .roomstat,.amap.idle .room.lit + .roomlab,.amap.idle .roomlab.lit,.amap.idle .roomstat.lit{fill:${P.faint}}
/* Hermes voice surface: one dot tells the whole state at a glance. The pulse runs
   only while a session is live (a 9px compositor blip, not a repaint storm). */
.amap .hermes{display:flex;align-items:center;flex-shrink:0;min-height:44px;background:transparent;border:1px solid #627394;border-color:var(--ui-border-default,#627394);
  border-radius:8px;color:#9FB2C8;font:inherit;font-size:0.78125rem;letter-spacing:.14em;cursor:pointer}
.amap .hermes>*+*{margin-left:8px}
.amap .hermes:hover{border-color:#8aa0c8;border-color:var(--ui-border-hover,#8aa0c8)}
.amap .hermes .hdot{width:9px;height:9px;border-radius:50%;background:#3C4E63;flex:none;transition:background .2s,box-shadow .2s}
.amap .hermes .hico{width:20px;height:20px;display:inline-flex;align-items:center;justify-content:center;font-size:0.9375rem}
.amap .hermes .hico img{width:20px;height:20px;object-fit:contain}
.amap .hermes.st-listening .hdot{background:#FFC85E;box-shadow:0 0 10px #FFC85E;animation:amapvp 1s ease-in-out infinite}
.amap .hermes.st-transcribing .hdot,.amap .hermes.st-thinking .hdot{background:#FFC85E;box-shadow:0 0 6px #FFC85E}
.amap .hermes.st-speaking .hdot{background:#E8E2D6;box-shadow:0 0 8px #E8E2D6}
.amap .hermes.st-offline{color:${P.faint};border-style:dashed}
.amap .hermes.st-offline .hdot,.amap .hermes.st-offline .hico{opacity:.55}
@keyframes amapvp{0%,100%{opacity:1}50%{opacity:.45}}
.amap .halo{pointer-events:none}
.amap .pulse{pointer-events:none}
.amap .ring{fill:none;stroke:${P.off};stroke-width:2;transition:stroke .18s,stroke-width .18s,transform .12s}
.amap .core{stroke:none;fill:${P.off};transition:fill .18s}
.amap .arc{fill:none;stroke:${P.lamp};stroke-width:2.5;stroke-linecap:round;pointer-events:none}
.amap g.lit .ring{stroke:${P.lamp}}
.amap g.lit .core{fill:${P.lamp}}
.amap g.lamp{cursor:pointer}
.amap g.lamp:hover .ring,.amap g.lamp.sel .ring{stroke:${P.ui};stroke-width:2.5}
.amap g.lamp.press .ring{transform:scale(1.18);stroke-width:3}
.amap .lbl{fill:${P.txt};font-size:0.6875rem;letter-spacing:.6px;pointer-events:none;opacity:0;transition:opacity .15s;
 paint-order:stroke;stroke:${P.stage};stroke-width:4px}
.amap g.lamp:hover .lbl,.amap g.lamp.sel .lbl,.amap.edit .lbl{opacity:1}
.amap .vtx-hit{cursor:move;fill:transparent;stroke:none}
.amap .vtx{fill:${P.stage};stroke:${P.ui};stroke-width:1.5;vector-effect:non-scaling-stroke;cursor:move}
.amap .vtx:hover,.amap .vtx-group:hover .vtx{fill:${P.ui}}
.amap .vtx.shared{fill:${P.ui};stroke:${P.stage}}
.amap .vtx.shared:hover,.amap .vtx-group:hover .vtx.shared{fill:#9BE0FF}
.amap .guide{stroke:${P.ui};stroke-width:1;stroke-dasharray:4 4;opacity:.85;pointer-events:none}
.amap .coord{fill:${P.ui};font-size:0.6875rem;pointer-events:none}
.amap aside{width:20rem;flex:0 0 20rem;max-width:40%;background:${P.panel};border-left:1px solid ${P.line};
 display:flex;flex-direction:column;min-height:0;overflow:hidden}
.amap aside h2{font-size:0.625rem;letter-spacing:.16em;text-transform:uppercase;color:${P.faint};
 margin:0;padding:14px 14px 6px}
.amap #tray{overflow-y:auto;flex:1 9999 auto;min-height:120px;touch-action:pan-y}
.amap.edit #tray{min-height:270px}
.amap .tray-tools{display:flex;flex-wrap:wrap;align-items:center;padding:6px 14px;border-bottom:1px solid #0E141D}
.amap .tray-tools>button{margin:3px 6px 3px 0}
.amap .item{position:relative;display:flex;align-items:center;padding:8px 14px;min-height:52px;height:auto;cursor:pointer;
 border-bottom:1px solid #0E141D;transition:background .12s}
.amap .item>*+*:not(.lvl){margin-left:10px}
.amap .item:hover{background:${P.panel2}}
.amap .item .lvl{position:absolute;left:0;bottom:0;height:3px;opacity:.85;transition:width .25s}
.amap .item .drag-grip{display:inline-flex;align-items:center;justify-content:center;flex:0 0 auto;width:44px;height:44px;min-width:44px;min-height:44px;border:1px solid ${P.line2};border-radius:4px;background:${P.bg};color:${P.dim};font-size:1rem;line-height:1;letter-spacing:-2px;cursor:grab;touch-action:none;user-select:none;-webkit-user-select:none;transition:border-color .15s,color .15s}
.amap .item .drag-grip:hover{color:${P.txt};border-color:#8aa0c8;border-color:var(--ui-border-hover,#8aa0c8)}
.amap .item .drag-grip:active{cursor:grabbing}
.amap .sw{width:9px;height:9px;border-radius:50%;flex:0 0 auto;background:${P.off}}
.amap .sw.on{background:${P.lamp};box-shadow:0 0 9px ${P.lamp}}
.amap .item .nm{flex:1 1 auto;min-width:0;overflow:hidden;text-overflow:clip;white-space:normal;word-wrap:break-word;overflow-wrap:break-word;line-height:1.25;color:${P.txt}}
.amap .item .sub{flex:0 0 auto;white-space:nowrap;color:${P.faint};font-variant-numeric:tabular-nums}
.amap .item input{flex:1;min-width:0;min-height:44px;padding:4px 8px;background:${P.bg};color:${P.txt};border:1px solid #627394;border-color:var(--ui-border-default,#627394);border-radius:3px;font:inherit}
.amap .item input:hover{border-color:#8aa0c8;border-color:var(--ui-border-hover,#8aa0c8)}
.amap #hint{padding:10px 14px;color:${P.faint};font-size:0.65625rem;letter-spacing:.04em;border-top:1px solid ${P.line};
 flex:0 1 auto;min-height:0;max-height:120px;overflow-y:auto;touch-action:pan-y;line-height:1.5}
.amap #sheet{position:absolute;left:0;right:0;bottom:0;background:rgba(10,14,21,.98);
 border-top:1px solid ${P.line2};transform:translateY(100%);visibility:hidden;pointer-events:none;
 transition:transform .2s cubic-bezier(.2,.7,.2,1),visibility 0s linear .2s;
 box-sizing:border-box;padding:18px 20px 22px;z-index:9;max-height:96%;overflow-y:auto}
.amap #sheet.show{transform:translateY(0);visibility:visible;pointer-events:auto;
 transition:transform .2s cubic-bezier(.2,.7,.2,1),visibility 0s linear 0s}
.amap #sheet .hd{display:flex;align-items:baseline;margin:0 0 12px 0;flex-wrap:wrap;min-width:0;max-width:100%}
.amap #sheet .hd>*{margin:0 12px 4px 0}
.amap #sheet .hd>*,.amap #sheet .hd b,.amap #sheet .hd span{min-width:0;max-width:100%;box-sizing:border-box;overflow-wrap:break-word;word-wrap:break-word;word-break:break-word}
.amap #sheet .hd b{font-size:0.9375rem;letter-spacing:.14em;text-transform:uppercase;font-weight:600}
.amap #sheet .hd span{color:${P.dim};font-size:0.6875rem;letter-spacing:.08em;text-transform:uppercase}
.amap #sheet .sheet-lamps{color:${P.faint};font-size:0.65625rem;margin-top:14px;letter-spacing:.06em;max-width:100%;box-sizing:border-box;overflow-wrap:break-word;word-wrap:break-word;word-break:break-word;line-height:1.4}
.amap .bar{position:relative;display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;box-sizing:border-box;padding:8px 14px;min-height:62px;height:auto;background:${P.panel2};border:1px solid #627394;border-color:var(--ui-border-default,#627394);border-radius:4px;
 overflow:hidden;cursor:pointer;touch-action:none}
.amap .bar:hover{border-color:#8aa0c8;border-color:var(--ui-border-hover,#8aa0c8)}
.amap .bar .fill{position:absolute;left:0;top:0;bottom:0;z-index:0;background:linear-gradient(90deg,#4A3A1B,${P.lamp});opacity:.85}
.amap .bar .pct{position:relative;flex:0 0 auto;margin:2px 0 2px auto;white-space:nowrap;z-index:2;pointer-events:none;background:#05070B;border-radius:3px;padding:2px 6px;font-size:1.25rem;line-height:1.2;font-weight:600;
 font-variant-numeric:tabular-nums;color:${P.txt}}
.amap .bar .cap{position:relative;flex:0 1 auto;min-width:0;max-width:100%;margin:2px 8px 2px 0;white-space:normal;word-wrap:break-word;overflow-wrap:break-word;z-index:2;pointer-events:none;background:#05070B;border-radius:3px;padding:2px 6px;font-size:0.59375rem;line-height:1.2;letter-spacing:.16em;text-transform:uppercase;color:${P.txt}}
.amap .row{display:flex;margin:12px -8px -8px 0;flex-wrap:wrap}
.amap .row>*{margin:0 8px 8px 0}
.amap .row button{flex:1 1 0;justify-content:center}
.amap .bar.hue,.amap .bar.sat{background:transparent}
.amap .bar .bg{position:absolute;left:0;right:0;top:0;bottom:0;z-index:0}
.amap .bar.hue .bg{background:linear-gradient(90deg,#FF3B30,#FF9500,#FFE000,#3ED44F,#00CFE8,#2F7BFF,#B14BFF,#FF2D9B,#FF3B30)}
.amap .bar .thumb{position:absolute;top:0;bottom:0;z-index:1;width:3px;margin-left:-2px;background:${P.txt};
 box-shadow:0 0 0 1px rgba(0,0,0,.6),0 0 10px rgba(0,0,0,.45);pointer-events:none}
.amap .swatches{display:flex;margin:10px -7px -7px 0;flex-wrap:wrap}
.amap .swatches>*{margin:0 7px 7px 0}
.amap .swatch{flex:1 0 auto;width:auto;min-width:3.5rem;max-width:100%;min-height:46px;height:auto;border-radius:4px;border:1px solid #627394;border-color:var(--ui-border-default,#627394);cursor:pointer;
 display:flex;align-items:flex-end;justify-content:center;padding:5px 8px 6px;font-size:0.5625rem;letter-spacing:.1em;
 text-transform:uppercase;color:#05080C;font-weight:600}
.amap .swatch:hover{border-color:#8aa0c8;border-color:var(--ui-border-hover,#8aa0c8)}
.amap .swatch.w{color:${P.txt};box-shadow:inset 0 0 0 1px ${P.line2}}
.amap .swatch.sel{outline:2px solid ${P.txt};outline-offset:2px}
.amap .animsec{margin-top:14px;border-top:1px solid ${P.line};padding-top:12px}
.amap .animsec .ac{font-size:0.59375rem;letter-spacing:.16em;text-transform:uppercase;color:${P.dim}}
.amap .achips{display:flex;margin:9px -6px -6px 0;flex-wrap:wrap}
.amap .achips>*{margin:0 6px 6px 0}
.amap .achip{flex:1 0 auto;width:auto;min-width:4.5rem;max-width:100%;min-height:44px;height:auto;padding:6px 10px;border:1px solid #627394;border-color:var(--ui-border-default,#627394);border-radius:4px;
 display:flex;align-items:center;justify-content:center;font-size:0.5625rem;letter-spacing:.08em;text-transform:uppercase;
 font-weight:600;color:#F4F8FC;text-shadow:0 1px 3px rgba(0,0,0,.75);cursor:pointer}
.amap .achip:hover{border-color:#8aa0c8;border-color:var(--ui-border-hover,#8aa0c8)}
.amap .achip.sel{outline:2px solid ${P.txt};outline-offset:2px}
.amap .achip.stop{background:${P.panel2};color:${P.bad};min-width:4rem;flex:0 0 auto;padding:6px 14px}
.amap #sheet button:disabled,.amap #sheet .is-disabled{opacity:.42;cursor:not-allowed}
.amap #sheet button:disabled:hover{border-color:#627394;border-color:var(--ui-border-default,#627394);background:transparent}
.amap #sheet .bar.is-disabled:hover,.amap #sheet .swatch.is-disabled:hover,.amap #sheet .achip.is-disabled:hover{border-color:#627394;border-color:var(--ui-border-default,#627394)}
.amap #toast{position:absolute;top:16px;left:50%;margin-right:-50%;transform:translateX(-50%) translateY(-6px);max-width:calc(100% - 24px);max-height:calc(100% - 32px);overflow-y:auto;box-sizing:border-box;word-wrap:break-word;overflow-wrap:break-word;text-align:center;background:rgba(17,26,38,.96);
 border:1px solid #627394;border-color:var(--ui-border-default,#627394);color:${P.txt};padding:9px 16px;border-radius:4px;font-size:0.6875rem;letter-spacing:.08em;
 text-transform:uppercase;opacity:0;transition:opacity .2s,transform .2s;pointer-events:none;z-index:20}
.amap #toast.show{opacity:1;transform:translateX(-50%) translateY(0)}
.amap #toast.bad{border-color:${P.bad};color:${P.bad}}
.amap dialog{background:${P.panel};color:${P.txt};border:1px solid #627394;border-color:var(--ui-border-default,#627394);border-radius:6px;padding:20px;
 min-width:min(520px,92vw);font-family:inherit}
.amap dialog::backdrop{background:rgba(3,5,8,.7)}
.amap dialog b{letter-spacing:.16em;text-transform:uppercase;font-size:0.75rem}
.amap dialog label{display:block;color:${P.faint};font-size:0.625rem;letter-spacing:.14em;text-transform:uppercase;margin:14px 0 5px}
.amap dialog input,.amap dialog select,.amap dialog textarea{width:100%;background:${P.bg};color:${P.txt};
 border:1px solid #627394;border-color:var(--ui-border-default,#627394);border-radius:4px;padding:9px;font:inherit;min-height:38px;touch-action:auto}
.amap dialog input:hover,.amap dialog select:hover,.amap dialog textarea:hover{border-color:#8aa0c8;border-color:var(--ui-border-hover,#8aa0c8)}
.amap .trow{display:flex;margin-top:16px}
.amap .trow>*+*{margin-left:8px}
.amap .trow button{flex:1;justify-content:center}
.amap button:focus,.amap input:focus,.amap select:focus,.amap textarea:focus,.amap .hermes:focus,.amap .bar:focus,.amap .swatch:focus,.amap .achip:focus,.amap .item:focus,.amap g.lamp:focus,.amap polygon.room:focus,.amap #tray:focus,.amap #hint:focus{outline:2px solid #2dccd3;outline-color:var(--ui-border-active,#2dccd3);outline-offset:2px}
.amap #tray:focus,.amap #hint:focus{outline-offset:-2px}
.amap .item:focus{outline-offset:-2px}
.amap input:focus,.amap select:focus,.amap textarea:focus,.amap .item input:focus,.amap dialog input:focus,.amap dialog select:focus,.amap dialog textarea:focus{border-color:#2dccd3;border-color:var(--ui-border-active,#2dccd3)}
.amap button.solid:focus{box-shadow:0 0 0 2px #05070B}
@media (max-width:1100px){
 .amap aside{display:none}
 .amap.edit aside{display:flex;width:17.5rem;flex:0 0 17.5rem;max-width:42%}
}
@media (max-width:1100px), (max-height:700px){
 .amap #sheet{position:fixed;left:0;right:0;bottom:0;max-height:calc(100vh - 16px);z-index:15;touch-action:pan-y}
}
@media (max-width:720px){
 .amap{overflow-y:auto;overflow-x:hidden;touch-action:pan-y}
 .amap header{padding:6px 10px}
 .amap header>*{margin:3px 8px 3px 0}
 .amap header>.spacer{display:none}
 .amap header>#sceneBtns{margin:0}
 .amap #sceneBtns>button{margin:3px 8px 3px 0}
 .amap .chips{flex:1 0 100%;width:100%;font-size:0.75rem}
 .amap .chips>span{margin:2px 12px 2px 0}
 .amap .chips b{font-size:0.875rem}
 .amap .chips .clk{font-size:1.25rem}
 .amap button{padding:4px 10px}
 .amap button.icon{padding:0}
 .amap button.scene,.amap .hermes{font-size:0.71875rem;letter-spacing:.1em}
 .amap main{flex:1 0 auto;min-height:260px}
 .amap #stage{min-height:260px}
 .amap.edit main{flex-direction:column}
 .amap.edit #stage{flex:1 0 260px;min-height:260px}
 .amap.edit aside{display:flex;width:100%;max-width:100%;flex:0 1 auto;max-height:80vh;border-left:0;border-top:1px solid ${P.line};min-height:0}
 .amap #toast{position:fixed;top:auto;bottom:16px;max-width:calc(100% - 24px);max-height:calc(100vh - 32px);transform:translateX(-50%) translateY(6px)}
}
@media (max-height:480px){
 .amap.edit #tray{min-height:120px}
 .amap.edit #hint{max-height:72px}
}
@media (prefers-reduced-motion: reduce){
 .amap,.amap *,.amap *::before,.amap *::after{animation:none !important;transition:none !important}
}
`;
const SKELETON = `
<header>
  <div class="brand"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round"><path d="M3 21V7l9-4 9 4v14"/><path d="M9 21v-6h6v6"/></svg><span class="ttl"></span></div>
  <div class="chips" id="chips"></div>
  <button id="bHermes" class="hermes" title="Hermes voice \u2014 hold the Windows key on this panel to speak">
    <span class="hdot"></span><span class="hico"></span><span class="htx">HERMES</span></button>
  <div class="spacer"></div>
  <button id="bUndo" class="icon hide" title="Undo (Cmd/Ctrl+Z)">${ICON.undo}</button>
  <span id="sceneBtns"></span>
  <button id="bRfmap" class="rfmap-btn" type="button" aria-pressed="false" title="Toggle RF room occupancy overlay"><span class="rfdot"></span><span>RF MAP</span></button>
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
      <g id="gGrid" class="grid"></g><g id="gRooms"></g><g id="gRfmap" class="rfmap-layer" display="none"></g><g id="gRfMotion" class="rfmotion-layer" display="none"></g><g id="gFurn"></g><g id="gDoors"></g><g id="gHalo"></g><g id="gLamps"></g>
      <g id="gGuides"></g><g id="gEdit"></g>
    </svg>
    <button id="bRfMotion" class="rfmotion-btn" type="button" aria-pressed="false" title="Toggle stationary RF motion lab overlay"><span class="rfmdot"></span><span>RF MOTION</span></button>
    <div id="toast"></div>
    <div id="sheet" role="dialog" aria-modal="true" aria-hidden="true" tabindex="-1"></div>
  </div>
  <aside id="aside">
    <section id="rfmapPanel" class="rfmap-panel hide" aria-live="polite"></section>
    <h2 id="trayTitle">Lights</h2>
    <div id="tray"></div>
    <div id="hint" tabindex="0"></div>
  </aside>
</main>
<dialog id="dlgSettings">
  <b>Connection</b>
  <div id="connState" style="color:${P.dim};font-size:0.6875rem;margin:10px 0 2px"></div>
  <label>Access token (blank = reuse the HA browser session)</label>
  <input id="tok" type="password" placeholder="long-lived access token" autocomplete="off" autocapitalize="none">
  <label>Origin (blank = same server as this page)</label>
  <input id="origin" placeholder="same origin (e.g. /ham)" autocapitalize="none">
  <label>Voice relay URL (blank = disabled)</label>
  <input id="voiceUrl" placeholder="http://127.0.0.1:8321" autocapitalize="none">
  <label>Brightness mode</label>
  <select id="bmode"><option value="instant">Set brightness immediately</option><option value="transition">Fade over 0.4 s</option></select>
  <div class="trow"><button id="saveSettings" class="solid">Save</button><button id="closeSettings">Close</button></div>
</dialog>
<dialog id="dlgImport">
  <b>Import layout</b>
  <label>Paste layout JSON, or load a file</label>
  <input id="fileIn" type="file" accept=".json,application/json">
  <textarea id="jsonIn" rows="8" style="font-size:0.6875rem"></textarea>
  <div class="trow"><button id="doImport" class="solid">Import</button><button id="closeImport">Cancel</button></div>
</dialog>`;
const HINT_LIVE = "Tap a lamp to toggle. Drag up or down on a lamp for brightness. Tap a room for room controls. Right-click or long-press a lamp for full control.";
const HINT_EDIT = "Solid handle = corner shared by several rooms (moves them all, walls stay square). Drag a lamp to reposition it, or drag a lamp out of the side list onto the map. Cmd/Ctrl+Z undoes; Esc or Done exits.";
function hsToRgb(h, s, v) {
  h = (h % 360 + 360) % 360;
  s /= 100;
  v /= 100;
  const c = v * s, x = c * (1 - Math.abs(h / 60 % 2 - 1)), m = v - c;
  const seg = [[c, x, 0], [x, c, 0], [0, c, x], [0, x, c], [x, 0, c], [c, 0, x]][Math.floor(h / 60) % 6];
  return seg.map((q) => Math.round((q + m) * 255));
}
function rgbToHs(r, g, b) {
  const M = Math.max(r, g, b), m = Math.min(r, g, b), d = M - m;
  let h = 0;
  if (d) h = M === r ? 60 * ((g - b) / d % 6) : M === g ? 60 * ((b - r) / d + 2) : 60 * ((r - g) / d + 4);
  return [(h + 360) % 360, M ? d / M * 100 : 0];
}
function hex(c) {
  return "#" + c.map((v) => Math.max(0, Math.min(255, v)).toString(16).padStart(2, "0")).join("");
}
function hsHex(h, s, v) {
  return hex(hsToRgb(h, s, v));
}
const SWATCHES = [
  { n: "White", h: 0, s: 0 },
  { n: "Warm", h: 28, s: 72 },
  { n: "Candle", h: 33, s: 88 },
  { n: "Red", h: 0, s: 100 },
  { n: "Coral", h: 14, s: 92 },
  { n: "Amber", h: 38, s: 100 },
  { n: "Lime", h: 78, s: 82 },
  { n: "Green", h: 132, s: 85 },
  { n: "Teal", h: 176, s: 85 },
  { n: "Sky", h: 200, s: 85 },
  { n: "Blue", h: 225, s: 92 },
  { n: "Violet", h: 266, s: 80 },
  { n: "Magenta", h: 305, s: 88 },
  { n: "Pink", h: 332, s: 62 }
];
function hueLerp(a, b, f) {
  let d = (b - a) % 360;
  if (d > 180) d -= 360;
  if (d < -180) d += 360;
  return a + d * f;
}
function kfHue(p, pts) {
  const n = pts.length, u = p * n, i = Math.floor(u) % n;
  return hueLerp(pts[i], pts[(i + 1) % n], u - Math.floor(u));
}
function noise1(i) {
  const x = Math.sin(i * 127.1 + 311.7) * 43758.5453;
  return x - Math.floor(x);
}
const ANIMS = [
  {
    id: "aurora",
    n: "Aurora Drift",
    color: true,
    tick: 4,
    per: 64,
    g: ["#1E5B3A", "#244F8F"],
    fn: (p) => ({ h: kfHue(p, [135, 175, 205, 265, 215, 160]), s: 82, b: 65 })
  },
  {
    id: "ember",
    n: "Ember Hearth",
    color: true,
    tick: 0.6,
    per: 60,
    g: ["#6E2418", "#8F6A20"],
    fn: (p, k) => ({ h: 6 + 30 * noise1(k), s: 88 + 10 * noise1(k * 3), b: 45 + 40 * noise1(k * 2 + 7) })
  },
  {
    id: "neon",
    n: "Neon Pulse",
    color: true,
    tick: 1,
    per: 12,
    g: ["#8F1A52", "#0E6E80"],
    fn: (p) => ({ h: 360 * p, s: 100, b: 100 })
  },
  {
    id: "sunset",
    n: "Sunset Bleed",
    color: true,
    tick: 6,
    per: 96,
    g: ["#8F5518", "#6E2880"],
    fn: (p) => ({ h: kfHue(p, [20, 350, 300, 350]), s: 88, b: 60 })
  },
  {
    id: "current",
    n: "Deep Current",
    color: true,
    tick: 5,
    per: 75,
    g: ["#0E6070", "#243C8F"],
    fn: (p) => ({ h: kfHue(p, [172, 196, 238, 258, 210, 180]), s: 72, b: 55 })
  },
  {
    id: "lava",
    n: "Lava Glow",
    color: true,
    tick: 3,
    per: 36,
    g: ["#6E1208", "#8F5210"],
    fn: (p) => ({ h: 4 + 16 * (0.5 + 0.5 * Math.sin(2 * Math.PI * p)), s: 95, b: 60 + 25 * Math.sin(2 * Math.PI * p) })
  },
  {
    id: "candle",
    n: "Candlelight",
    color: false,
    tick: 0.5,
    per: 60,
    g: ["#2A2117", "#6E5220"],
    fn: (p, k) => ({ h: null, b: 30 + 34 * noise1(k) + 26 * noise1(k * 7 + 5) })
  },
  {
    id: "breathe",
    n: "Breathing",
    color: false,
    tick: 1.5,
    per: 12,
    g: ["#1B2530", "#3E5568"],
    fn: (p) => ({ h: null, b: 15 + 80 * (0.5 - 0.5 * Math.cos(2 * Math.PI * p)) })
  },
  {
    id: "star",
    n: "Starfield",
    color: false,
    tick: 2,
    per: 40,
    g: ["#161D28", "#2F3F55"],
    fn: (p, k) => ({ h: null, b: Math.max(25, Math.min(95, 45 + 32 * Math.sin(2 * Math.PI * p * 3) + 15 * noise1(k))) })
  },
  {
    id: "wake",
    n: "Sunrise Wake",
    color: false,
    tick: 4,
    per: 180,
    g: ["#231A10", "#8A6B28"],
    fn: (p) => ({ h: null, b: 4 + 96 * (p < 0.78 ? p / 0.78 : 1 - (p - 0.78) / 0.22) })
  }
];
function polySignedArea(pts) {
  if (!pts || pts.length < 3) return 0;
  var sum = 0;
  var i, j;
  for (i = 0, j = pts.length - 1; i < pts.length; j = i++) {
    sum += pts[j][0] * pts[i][1] - pts[i][0] * pts[j][1];
  }
  return sum * 0.5;
}
function segOrient(ax, ay, bx, by, cx, cy) {
  return (bx - ax) * (cy - ay) - (by - ay) * (cx - ax);
}
function onSegment(ax, ay, bx, by, px, py) {
  var eps = 1e-9;
  return px >= Math.min(ax, bx) - eps && px <= Math.max(ax, bx) + eps &&
         py >= Math.min(ay, by) - eps && py <= Math.max(ay, by) + eps;
}
function segmentsIntersect(a, b, c, d) {
  var eps = 1e-9;
  var o1 = segOrient(a[0], a[1], b[0], b[1], c[0], c[1]);
  var o2 = segOrient(a[0], a[1], b[0], b[1], d[0], d[1]);
  var o3 = segOrient(c[0], c[1], d[0], d[1], a[0], a[1]);
  var o4 = segOrient(c[0], c[1], d[0], d[1], b[0], b[1]);
  if (((o1 > eps && o2 < -eps) || (o1 < -eps && o2 > eps)) &&
      ((o3 > eps && o4 < -eps) || (o3 < -eps && o4 > eps))) {
    return true;
  }
  if (Math.abs(o1) <= eps && onSegment(a[0], a[1], b[0], b[1], c[0], c[1])) return true;
  if (Math.abs(o2) <= eps && onSegment(a[0], a[1], b[0], b[1], d[0], d[1])) return true;
  if (Math.abs(o3) <= eps && onSegment(c[0], c[1], d[0], d[1], a[0], a[1])) return true;
  if (Math.abs(o4) <= eps && onSegment(c[0], c[1], d[0], d[1], b[0], b[1])) return true;
  return false;
}
function isSimplePolygon(pts) {
  if (!pts || pts.length < 3) return false;
  var n = pts.length;
  var i, j, a, b, c, d, dx1, dy1, dx2, dy2, cross, dot;
  for (i = 0; i < n; i++) {
    a = pts[i];
    b = pts[(i + 1) % n];
    dx1 = b[0] - a[0];
    dy1 = b[1] - a[1];
    if (dx1 * dx1 + dy1 * dy1 < 1e-12) return false;
    c = pts[(i + 2) % n];
    dx2 = c[0] - b[0];
    dy2 = c[1] - b[1];
    cross = dx1 * dy2 - dy1 * dx2;
    dot = dx1 * dx2 + dy1 * dy2;
    if (Math.abs(cross) <= 1e-9 && dot < 0) return false;
  }
  for (i = 0; i < n; i++) {
    a = pts[i];
    b = pts[(i + 1) % n];
    for (j = i + 2; j < n; j++) {
      if (i === 0 && j === n - 1) continue;
      c = pts[j];
      d = pts[(j + 1) % n];
      if (segmentsIntersect(a, b, c, d)) return false;
    }
  }
  return true;
}
function isValidCandidatePolygon(origPts, candPts) {
  var origArea = polySignedArea(origPts);
  var candArea = polySignedArea(candPts);
  if (Math.abs(candArea) < 1e-6) return false;
  if (Math.abs(origArea) >= 1e-6 && (origArea > 0) !== (candArea > 0)) return false;
  return isSimplePolygon(candPts);
}
class MapCore {
  static _storageGet(key) {
    if (typeof safeStorageGet === "function") return safeStorageGet(key);
    try {
      return localStorage.getItem(key);
    } catch (e) {
      return null;
    }
  }
  constructor(root, opts) {
    opts = opts || {};
    this.kiosk = !!opts.kiosk;
    this.EDIT = false;
    this.states = {};
    this._prevSigs = null;
    this._roomEls = {};
    this._lampEls = {};
    this._trayEls = null;
    this._chipEls = Object.create(null);
    this.L = JSON.parse(JSON.stringify(DEFAULT));
    this.ha = null;
    this.anims = /* @__PURE__ */ new Map();
    this._animsPending = true;
    this._deferredAnims = {};
    this.root = root;
    this.undoStack = [];
    this.VB = { x: -25, y: -25, w: 1400, h: 850 };
    this.BASE = { x: -25, y: -25, w: 1400, h: 850 };
    this._destroyed = false;
    this._clockTimer = null;
    this._idleTimer = null;
    this._keyBound = false;
    this._onKeyDown = null;
    this._sheetOpener = null;
    this._stageScrollBound = false;
    this._onStageScroll = null;
    this._cancelTrayDrag = null;
    this._cancelCanvasDrag = null;
    this._voiceTimer = null;
    this._voiceWatchdog = null;
    this._voiceVisBound = false;
    this._onVoiceVis = null;
    this._voiceGen = 0;
    this._voicePollGen = 0;
    this._voiceInited = false;
    this._rfmapOn = false;
    this._rfmapTimer = null;
    this._rfmapPollGen = 0;
    this._rfmapInFlight = false;
    this._rfmapData = null;
    this._rfmapErr = "";
    this._rfMotionOn = false;
    this._rfMotionTimer = null;
    this._rfMotionPollGen = 0;
    this._rfMotionInFlight = false;
    this._rfMotionData = null;
    this._rfMotionErr = "";
    this.sheetE = null;
    this.sheetRoom = null;
    this.sheetMode = null;
    this._draggingBar = null;
    this.build();
    this.paint();
  }
  static normalizeVoiceUrl(raw) {
    if (typeof raw !== "string") return "";
    const s = raw.trim().replace(/\/+$/, "");
    if (!s || /[\x00-\x1f\x7f\s]/.test(s)) return "";
    if (!/^https?:\/\/[^/\s]+/i.test(s)) return "";
    return s;
  }
  /* ---------- DOM ---------- */
  build() {
    const st = document.createElement("style");
    st.textContent = STYLE;
    this.root.appendChild(st);
    const box = document.createElement("div");
    box.className = "amap";
    box.innerHTML = SKELETON;
    this.root.appendChild(box);
    this.wrap = box;
    this.el = (s) => box.querySelector(s);
    this.svg = this.el("#svg");
    this.gGrid = this.el("#gGrid");
    this.gRooms = this.el("#gRooms");
    this.gRfmap = this.el("#gRfmap");
    this.gRfMotion = this.el("#gRfMotion");
    this.gDoors = this.el("#gDoors");
    this.gHalo = this.el("#gHalo");
    this.gLamps = this.el("#gLamps");
    this.gGuides = this.el("#gGuides");
    this.gEdit = this.el("#gEdit");
    this.gFurn = this.el("#gFurn");
    this.gDefs = this.el("#gDefs");
    this.gDefs.appendChild(this.el0("pattern", { id: "floorDither", width: 6, height: 6, patternUnits: "userSpaceOnUse" }));
    const pd = this.gDefs.lastChild;
    pd.appendChild(this.el0("circle", { cx: 1, cy: 1, r: 0.5, fill: "#FFFFFF", opacity: 0.05 }));
    pd.appendChild(this.el0("circle", { cx: 4, cy: 4, r: 0.4, fill: "#FFFFFF", opacity: 0.04 }));
    this.el(".ttl").textContent = this.L.meta && this.L.meta.name || "Home";
    this.el("#hint").textContent = HINT_LIVE;
    if (this.kiosk) {
      this.el("#bEdit").classList.add("hide");
      this.el("#bAllOff").classList.add("hide");
    }
    this.applyVB();
    this.bindHeader();
    this.bindPointer();
    this.bindDialogs();
    this.bindTray();
    this._bindStageScrollGuard();
    this.clock();
    this.lastAct = Date.now();
    this.wrap.addEventListener("pointerdown", () => this.wake(), true);
    this._bindResize();
    this._startTimers();
  }
  _startTimers() {
    if (!this._clockTimer) {
      this._clockTimer = setInterval(() => this.clock(), 1e4);
    }
    if (!this._idleTimer) {
      this._idleTimer = setInterval(() => {
        if (this.wrap) this.wrap.classList.toggle("idle", Date.now() - this.lastAct > 5 * 60 * 1e3);
      }, 3e4);
    }
  }
  destroy() {
    this._destroyed = true;
    if (this._cancelTrayDrag) {
      this._cancelTrayDrag();
    }
    if (this._cancelCanvasDrag) {
      this._cancelCanvasDrag();
    }
    this.voiceDestroy();
    this._rfmapDestroy();
    this._rfMotionDestroy();
    if (this.anims) {
      this.anims.forEach((j) => {
        if (j && j.timer) clearInterval(j.timer);
      });
      this.anims.clear();
    }
    this._animsPending = true;
    this._deferredAnims = {};
    if (this._clockTimer) {
      clearInterval(this._clockTimer);
      this._clockTimer = null;
    }
    if (this._idleTimer) {
      clearInterval(this._idleTimer);
      this._idleTimer = null;
    }
    if (this._keyBound && this._onKeyDown && typeof document !== "undefined" && document.removeEventListener) {
      document.removeEventListener("keydown", this._onKeyDown);
    }
    this._keyBound = false;
    this._onKeyDown = null;
    if (this._resizeBound && this._onResize && typeof window !== "undefined" && window.removeEventListener) {
      window.removeEventListener("resize", this._onResize);
    }
    this._resizeBound = false;
    this._onResize = null;
    if (this._rootFontObserver && typeof this._rootFontObserver.disconnect === "function") {
      this._rootFontObserver.disconnect();
    }
    this._rootFontObserver = null;
    if (this._stageScrollBound && this._onStageScroll) {
      var stg = this.el ? this.el("#stage") : null;
      if (stg && stg.removeEventListener) {
        stg.removeEventListener("scroll", this._onStageScroll);
      }
    }
    this._stageScrollBound = false;
    this._onStageScroll = null;
  }
  rebind() {
    this._destroyed = false;
    this._startTimers();
    this._bindKeydown();
    this._bindResize();
    this._bindStageScrollGuard();
    if (this._voiceInited) {
      this.voiceInit();
    }
    if (this.statesLoaded && this._animsPending) {
      this.restoreAnims();
    }
  }
  _bindStageScrollGuard() {
    if (this._stageScrollBound) return;
    var stage = this.el ? this.el("#stage") : null;
    if (!stage || !stage.addEventListener) return;
    this._stageScrollBound = true;
    var self = this;
    this._onStageScroll = function() {
      var sheet = self.el ? self.el("#sheet") : null;
      if (!sheet || !sheet.classList.contains("show")) {
        if (stage.scrollTop !== 0) stage.scrollTop = 0;
        if (stage.scrollLeft !== 0) stage.scrollLeft = 0;
      }
    };
    stage.addEventListener("scroll", this._onStageScroll);
  }
  _bindResize() {
    if (this._resizeBound || typeof window === "undefined" || !window.addEventListener) return;
    this._resizeBound = true;
    var self = this;
    this._onResize = function() {
      if (self._destroyed) return;
      self.layoutRoomLabels();
      self.layoutLampLabels();
      if (self.EDIT) {
        self.syncEditVertexScale();
      }
    };
    window.addEventListener("resize", this._onResize);
    if (!this._rootFontObserver && typeof MutationObserver === "function" &&
        typeof document !== "undefined" && document.documentElement) {
      try {
        this._rootFontObserver = new MutationObserver(function() {
          if (self._destroyed) return;
          if (self._lastRoomLabelScale !== self.rootTextScale()) {
            self.layoutRoomLabels();
            self.layoutLampLabels();
          }
        });
        this._rootFontObserver.observe(document.documentElement, {
          attributes: true,
          attributeFilter: ["style", "class"]
        });
      } catch (e) {
        this._rootFontObserver = null;
      }
    }
  }
  wake() {
    this.lastAct = Date.now();
    this.wrap.classList.remove("idle");
  }
  setDay(on) {
    this.day = !!on;
    if (this.wrap) this.wrap.classList.toggle("day", this.day);
  }
  setBridge(bridge) {
    this.ha = bridge;
    this.el("#bGear").classList.toggle("hide", !(bridge && bridge.canSettings));
    this.setConn(bridge ? bridge.label : "no backend");
  }
  setConn(t, warn) {
    this.connLabel = t;
    this.connWarn = !!warn;
    this.paintChips();
  }
  /* ---------- voice surface (hermes bridge, via the panel-local status relay) ---------- */
  voiceInit() {
    this._voiceInited = true;
    this._voiceGen = (this._voiceGen || 0) + 1;
    this.voiceUrl = MapCore.normalizeVoiceUrl(MapCore._storageGet("amap_voice"));
    this._vReply = "";
    this._vState = "offline";
    this._vRendered = null;
    if (this._voiceTimer) {
      clearTimeout(this._voiceTimer);
      this._voiceTimer = null;
    }
    if (this._voiceWatchdog) {
      clearTimeout(this._voiceWatchdog);
    }
    this._voiceWatchdog = null;
    this._voicePolling = false;
    this._voicePollGen = (this._voicePollGen || 0) + 1;
    this._voiceFails = 0;
    if (this._destroyed) return;
    const b = this.el("#bHermes");
    if (!b) return;
    const hico = b.querySelector(".hico");
    const safeArt = safeImageUrl(MapCore._storageGet("amap_icon"));
    hico.textContent = "";
    if (safeArt) {
      const img = document.createElement("img");
      img.src = safeArt;
      img.alt = "";
      hico.appendChild(img);
    } else {
      hico.textContent = "\u25C7";
    }
    if (!this.voiceUrl) {
      if (this._voiceVisBound && this._onVoiceVis && typeof document !== "undefined" && document.removeEventListener) {
        document.removeEventListener("visibilitychange", this._onVoiceVis);
      }
      this._voiceVisBound = false;
      this._onVoiceVis = null;
      this.voiceState(b, "offline", null);
      b.onclick = () => {
        this.toast("Voice relay URL not configured (set it in Connection settings)", true);
      };
      return;
    }
    b.onclick = () => {
      if (this._destroyed || !this.voiceUrl) return;
      this._voiceFails = 0;
      const gen = this._voiceGen;
      const done = () => {
        if (this._destroyed || gen !== this._voiceGen || !this.voiceUrl) return;
        this._voiceFails = 0;
        this.voicePoll();
      };
      fetch(
        this.voiceUrl + "/hold",
        { method: "POST", body: JSON.stringify({ on: this._vState !== "listening" }) }
      ).then(done, done);
    };
    if (!this._voiceVisBound && typeof document !== "undefined" && document.addEventListener) {
      this._voiceVisBound = true;
      this._onVoiceVis = () => {
        if (this._destroyed || !this.voiceUrl) return;
        if (typeof document !== "undefined" && document.hidden) {
          if (this._voiceTimer) {
            clearTimeout(this._voiceTimer);
            this._voiceTimer = null;
          }
          if (this._voiceWatchdog) {
            clearTimeout(this._voiceWatchdog);
            this._voiceWatchdog = null;
          }
          this._voicePolling = false;
          this._voicePollGen = (this._voicePollGen || 0) + 1;
        } else if (this.voiceUrl) {
          this.voicePoll();
        }
      };
      document.addEventListener("visibilitychange", this._onVoiceVis);
    }
    this.voiceSchedule(1500);
  }
  voiceDestroy() {
    this._voiceGen = (this._voiceGen || 0) + 1;
    this._voicePollGen = (this._voicePollGen || 0) + 1;
    if (this._voiceTimer) {
      clearTimeout(this._voiceTimer);
      this._voiceTimer = null;
    }
    if (this._voiceWatchdog) {
      clearTimeout(this._voiceWatchdog);
      this._voiceWatchdog = null;
    }
    if (this._voiceVisBound && this._onVoiceVis && typeof document !== "undefined" && document.removeEventListener) {
      document.removeEventListener("visibilitychange", this._onVoiceVis);
    }
    this._voiceVisBound = false;
    this._onVoiceVis = null;
    this._voicePolling = false;
  }
  voiceSchedule(delay) {
    if (this._voiceTimer) {
      clearTimeout(this._voiceTimer);
      this._voiceTimer = null;
    }
    if (this._destroyed || !this.voiceUrl) return;
    if (typeof document !== "undefined" && document.hidden) return;
    this._voiceTimer = setTimeout(() => {
      this._voiceTimer = null;
      this.voicePoll();
    }, delay);
  }
  voicePoll() {
    if (this._destroyed || !this.voiceUrl) return;
    if (typeof document !== "undefined" && document.hidden) return;
    if (this._voicePolling) return;
    const b = this.el("#bHermes");
    if (!b) return;
    if (this._voiceTimer) {
      clearTimeout(this._voiceTimer);
      this._voiceTimer = null;
    }
    if (this._voiceWatchdog) {
      clearTimeout(this._voiceWatchdog);
      this._voiceWatchdog = null;
    }
    this._voicePolling = true;
    this._voicePollGen = (this._voicePollGen || 0) + 1;
    const pollGen = this._voicePollGen;
    const gen = this._voiceGen;
    this._voiceWatchdog = setTimeout(() => {
      if (this._destroyed || pollGen !== this._voicePollGen || gen !== this._voiceGen || !this.voiceUrl) return;
      this._voiceWatchdog = null;
      this._voicePolling = false;
      this._voicePollGen = (this._voicePollGen || 0) + 1;
      this._voiceFails = (this._voiceFails || 0) + 1;
      this.voiceState(b, "offline", null);
      const delay = Math.min(60000, 1500 * Math.pow(2, Math.min(this._voiceFails, 6)));
      this.voiceSchedule(delay);
    }, 5000);
    fetch(this.voiceUrl + "/status")
      .then((r) => {
        if (this._destroyed || pollGen !== this._voicePollGen || gen !== this._voiceGen || !this.voiceUrl) return null;
        if (!r || !r.ok) throw new Error("voice HTTP " + (r ? r.status : 0));
        return r.json();
      })
      .then((st) => {
        if (this._destroyed || pollGen !== this._voicePollGen || gen !== this._voiceGen || !this.voiceUrl) {
          if (pollGen === this._voicePollGen && gen === this._voiceGen) {
            if (this._voiceWatchdog) {
              clearTimeout(this._voiceWatchdog);
              this._voiceWatchdog = null;
            }
            this._voicePolling = false;
          }
          return;
        }
        if (this._voiceWatchdog) {
          clearTimeout(this._voiceWatchdog);
          this._voiceWatchdog = null;
        }
        this._voicePolling = false;
        this._voiceFails = 0;
        this.voiceState(b, st && st.state, st && st.reply);
        this.voiceSchedule(1500);
      })
      .catch(() => {
        if (this._destroyed || pollGen !== this._voicePollGen || gen !== this._voiceGen || !this.voiceUrl) {
          if (pollGen === this._voicePollGen && gen === this._voiceGen) {
            if (this._voiceWatchdog) {
              clearTimeout(this._voiceWatchdog);
              this._voiceWatchdog = null;
            }
            this._voicePolling = false;
          }
          return;
        }
        if (this._voiceWatchdog) {
          clearTimeout(this._voiceWatchdog);
          this._voiceWatchdog = null;
        }
        this._voicePolling = false;
        this._voiceFails = (this._voiceFails || 0) + 1;
        this.voiceState(b, "offline", null);
        const delay = Math.min(60000, 1500 * Math.pow(2, Math.min(this._voiceFails, 6)));
        this.voiceSchedule(delay);
      });
  }
  voiceState(b, st, reply) {
    const labels = {
      idle: "HERMES",
      listening: "LISTENING",
      transcribing: "HEARING",
      thinking: "THINKING",
      speaking: "SPEAKING",
      offline: "OFFLINE"
    };
    const next = (typeof st === "string" && Object.prototype.hasOwnProperty.call(labels, st)) ? st : "offline";
    this._vState = next;
    if (next !== this._vRendered) {
      this._vRendered = next;
      b.classList.remove("st-idle", "st-listening", "st-transcribing", "st-thinking", "st-speaking", "st-offline");
      b.classList.add("st-" + next);
      const htx = b.querySelector(".htx");
      if (htx) {
        htx.textContent = labels[next];
      }
    }
    if (reply && reply !== this._vReply) {
      this._vReply = reply;
      this.toast("HERMES: " + reply);
    }
  }
  clock() {
    var d = /* @__PURE__ */ new Date();
    var next = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    if (next === this.clockText) return;
    this.clockText = next;
    this.paintChips();
  }
  /* ---------- state ---------- */
  _stateSig(id, s) {
    if (!s) return "";
    const a = s.attributes || {};
    if (id === "sun.sun" || id === "sensor.sun_next_dusk" || id === "todo.shopping_list" || id.startsWith("person.")) {
      return String(s.state || "");
    }
    if (id === "weather.home") {
      return [
        s.state || "",
        a.temperature != null ? a.temperature : "",
        a.temperature_unit || "",
        a.humidity != null ? a.humidity : "",
        a.wind_speed != null ? a.wind_speed : "",
        a.wind_speed_unit || ""
      ].join("|");
    }
    if (id.startsWith("light.") || id.startsWith("switch.")) {
      return JSON.stringify([
        s.state || "",
        a.friendly_name || "",
        a.brightness != null ? a.brightness : null,
        a.color_temp_kelvin != null ? a.color_temp_kelvin : null,
        a.color_temp != null ? a.color_temp : null,
        a.supported_color_modes || null,
        a.hs_color || null,
        a.rgb_color || null,
        a.hs || null,
        a.reachable !== undefined ? a.reachable : null,
        a.available !== undefined ? a.available : null,
        a.suggested_area || "",
        a.area_id || ""
      ]);
    }
    return null;
  }
  _syncStateSig(id) {
    if (!this._prevSigs || !id) return;
    const sig = this._stateSig(id, this.states[id]);
    if (sig !== null) this._prevSigs[id] = sig;
  }
  setStates(states) {
    const prevSigs = this._prevSigs;
    const firstLoad = !prevSigs;
    const nextSigs = {};
    const keys = Object.keys(states || {});
    for (let i = 0; i < keys.length; i++) {
      const id = keys[i];
      const sig = this._stateSig(id, states[id]);
      if (sig !== null) nextSigs[id] = sig;
    }
    let lightsChanged = firstLoad;
    let chipsChanged = firstLoad;
    let sunChanged = firstLoad;
    if (!firstLoad) {
      const allKeys = {};
      const prevKeys = Object.keys(prevSigs);
      for (let i = 0; i < prevKeys.length; i++) allKeys[prevKeys[i]] = true;
      const nextKeys = Object.keys(nextSigs);
      for (let i = 0; i < nextKeys.length; i++) allKeys[nextKeys[i]] = true;
      const union = Object.keys(allKeys);
      for (let i = 0; i < union.length; i++) {
        const id = union[i];
        if (prevSigs[id] === nextSigs[id]) continue;
        if (id === "sun.sun") sunChanged = true;
        else if (id.startsWith("light.") || id.startsWith("switch.")) lightsChanged = true;
        else chipsChanged = true;
      }
    }
    this.states = states;
    this.statesLoaded = true;
    this._prevSigs = nextSigs;
    if (lightsChanged) {
      this.mergeEntities();
    }
    if (sunChanged) {
      const sun = this.states["sun.sun"];
      if (sun) this.setDay(sun.state === "above_horizon");
    }
    if (this._animsPending) this.restoreAnims();
    if (!firstLoad && !lightsChanged && !chipsChanged) return;
    if (lightsChanged) {
      this.paintRoomsDynamic();
      this.paintLamps();
      this.paintTray();
      this.paintChips();
      this.syncSheet();
    } else if (chipsChanged) {
      this.paintChips();
    }
  }
  /* a lamp the backend has never reported cannot be commanded — mass actions skip it
     (positions stay on the map so nothing is lost if the entity comes back) */
  live(e) {
    return !this.statesLoaded || !!this.states[e];
  }
  nameFor(e) {
    const s = this.states[e];
    return s && s.attributes && s.attributes.friendly_name || KNOWN[e] || e.split(".").pop();
  }
  colorCapable(e) {
    return this.canColor(e) || this.canTemp(e);
  }
  isOn(e) {
    const s = this.states[e];
    return s ? s.state === "on" : false;
  }
  /* a lamp HA itself says it cannot reach is NOT "off" — showing it off is a lie the user
     discovers by tapping and watching nothing happen. Marked separately everywhere. */
  unreachable(e) {
    const s = this.states[e];
    if (!s) return false;
    if (s.state === "unavailable" || s.state === "unknown") return true;
    const a = s.attributes;
    return !!(a && (a.reachable === false || a.available === false));
  }
  isLit(e) {
    return this.isOn(e) && !this.unreachable(e);
  }
  brightness(e) {
    const a = this.states[e] && this.states[e].attributes;
    return a && a.brightness ? Math.round(a.brightness / 2.55) : 0;
  }
  kelvin(e) {
    var a = this.states[e] && this.states[e].attributes;
    if (!a) return null;
    var k = a.color_temp_kelvin;
    if (typeof k === "number" && isFinite(k) && k > 0) {
      var rk = Math.round(k);
      if (isFinite(rk) && rk > 0) return rk;
    }
    var m = a.color_temp;
    if (typeof m === "number" && isFinite(m) && m > 0) {
      var rm = Math.round(1e6 / m);
      if (isFinite(rm) && rm > 0) return rm;
    }
    return null;
  }
  /* Capability gates. supported_color_modes is the only honest test: a Hue White reports
     ["brightness"], and sending it kelvin or hs_color is a silent no-op at the bulb. */
  modes(e) {
    const a = this.states[e] && this.states[e].attributes;
    return a && a.supported_color_modes || [];
  }
  canDim(e) {
    if (typeof e !== "string" || e.split(".")[0] !== "light") return false;
    const ms = this.modes(e);
    if (ms.length) return ms.some((m) => m !== "onoff" && m !== "unknown");
    const a = this.states[e] && this.states[e].attributes;
    return !!(a && a.brightness != null);
  }
  visualBrightness(e) {
    if (!this.isLit(e)) return 0;
    return this.canDim(e) ? this.brightness(e) : 100;
  }
  roomBrightnessStats(lights) {
    var litCount = 0;
    var dimCount = 0;
    var dimLitCount = 0;
    var dimSum = 0;
    var bounceSum = 0;
    var i, l;
    if (lights && lights.length) {
      for (i = 0; i < lights.length; i++) {
        l = lights[i];
        if (!l) continue;
        var dim = this.canDim(l.e);
        if (dim) dimCount++;
        if (this.isLit(l.e)) {
          litCount++;
          bounceSum += this.visualBrightness(l.e);
          if (dim) {
            dimLitCount++;
            dimSum += this.brightness(l.e);
          }
        }
      }
    }
    return {
      litCount: litCount,
      dimCount: dimCount,
      dimLitCount: dimLitCount,
      dimAvg: dimLitCount ? Math.round(dimSum / dimLitCount) : 0,
      bounceAvg: litCount ? bounceSum / litCount / 100 : 0
    };
  }
  canTemp(e) {
    return this.modes(e).some((m) => m === "color_temp" || /(^|_)temp/.test(m));
  }
  canColor(e) {
    return this.modes(e).some((m) => /^(hs|xy|rgb)/.test(m));
  }
  hsOf(e) {
    const a = this.states[e] && this.states[e].attributes;
    if (!a) return null;
    if (a.hs_color) return [a.hs_color[0], a.hs_color[1]];
    if (a.rgb_color) return rgbToHs(a.rgb_color[0], a.rgb_color[1], a.rgb_color[2]);
    if (a.hs) return [a.hs[0], a.hs[1]];
    return null;
  }
  lampHex(e) {
    if (!this.canColor(e)) return null;
    const c = this.hsOf(e);
    if (!c) return null;
    return hsHex(c[0], Math.max(28, c[1]), Math.max(40, this.brightness(e)));
  }
  roomLights(id) {
    return this.L.lights.filter((l) => {
      const r = this.roomAt(l.x, l.y);
      return r && r.id === id;
    });
  }
  pushUndo() {
    this.undoStack.push(JSON.stringify(this.L));
    if (this.undoStack.length > 30) this.undoStack.shift();
    this.el("#bUndo").classList.remove("hide");
  }
  undo() {
    if (!this.EDIT || this.kiosk) return;
    var hadPushedDrag = !!(this.act && this.act.pushed);
    if (this._cancelTrayDrag) {
      if (this._cancelTrayDrag()) {
        hadPushedDrag = true;
      }
    }
    if (this._cancelCanvasDrag) {
      this._cancelCanvasDrag();
    }
    if (hadPushedDrag) return;
    if (!this.undoStack.length) return this.toast("nothing to undo");
    var active = typeof document !== "undefined" ? document.activeElement : null;
    var bUndo = this.el ? this.el("#bUndo") : null;
    var bDone = this.el ? this.el("#bDone") : null;
    var tray = this.el ? this.el("#tray") : null;
    var wasHeaderUndo = !!(active && bUndo && active === bUndo);
    var wasTrayUndo = !!(active && active.id === "undoTray");
    var wasInTray = !!(active && tray && tray.contains && tray.contains(active));
    var hadFocus = !!(active && active !== document.body && active !== document.documentElement);
    this.L = JSON.parse(this.undoStack.pop());
    this.pruneUnmappedAnims();
    if (!this.undoStack.length) this.el("#bUndo").classList.add("hide");
    if (this.EDIT) this.el("#hint").textContent = HINT_EDIT;
    this.gGuides.innerHTML = "";
    this.save();
    this.paint();
    if (wasHeaderUndo) {
      if (!this.undoStack.length) this._focusEl(bDone);
    } else if (wasTrayUndo) {
      if (!this._focusEl(this.el ? this.el("#undoTray") : null)) this._focusEl(bDone);
    } else if (wasInTray) {
      if (!this._focusEl(this.el ? this.el("#addRoom") : null)) this._focusEl(bDone);
    } else if (hadFocus && !this._isFocusableControl(active)) {
      this._focusEl(bDone);
    }
  }
  save() {
    if (this.ha && this.ha.saveLayout) {
      Promise.resolve(this.ha.saveLayout(this.L)).then((res) => {
        if (res && res.target === "superseded") return;
        if (res && res.target === "local") {
          this.toast("layout saved locally");
        } else {
          this.toast("layout saved to Home Assistant");
        }
      }).catch((e) => this.toast("save failed: " + (e && e.message ? e.message : e), true));
    } else {
      try {
        localStorage.setItem("amap_layout", JSON.stringify(this.L));
      } catch (e) {
        this.toast("save failed: " + (e && e.message ? e.message : e), true);
      }
    }
  }
  /* ---------- services ---------- */
  async call(svc, data) {
    if (data.entity_id && (this.anims.has(data.entity_id) || (this._deferredAnims && Object.prototype.hasOwnProperty.call(this._deferredAnims, data.entity_id)))) this.stopAnim(data.entity_id);
    return this._svc(svc, data);
  }
  async _svc(svc, data, opts) {
    const dom = data.entity_id.split(".")[0];
    if (!this.ha || !this.ha.connected) {
      const reason = this.ha && this.ha.lastError ? this.ha.lastError : "Home Assistant offline";
      this.toast(this.nameFor(data.entity_id) + ": " + reason, true);
      return false;
    }
    try {
      await this.ha.callService(dom, svc, data);
      if (this.ha.refresh && !(opts && opts.skipRefresh)) await this.ha.refresh(data.entity_id);
      this.paintEntity(data.entity_id);
      this.paintChips();
      return true;
    } catch (e) {
      this.toast(this.nameFor(data.entity_id) + ": " + (e.message || e), true);
      return false;
    }
  }
  normalizePct(pct) {
    const raw = typeof pct === "number" ? pct : typeof pct === "string" && pct.trim() !== "" ? +pct : NaN;
    return Number.isFinite(raw) ? Math.max(0, Math.min(100, raw)) : 100;
  }
  async turnOn(e, pct, kelvinV, colorV) {
    var p = this.normalizePct(pct);
    if (p <= 0) return this.call("turn_off", { entity_id: e });
    var dom = typeof e === "string" ? e.split(".")[0] : "";
    if (dom !== "light") return this.call("turn_on", { entity_id: e });
    var d = { entity_id: e };
    if (this.canDim(e)) {
      d.brightness = Math.max(1, Math.round(p * 2.55));
    }
    if (typeof kelvinV === "number" && isFinite(kelvinV) && kelvinV > 0 && this.canTemp(e)) {
      d.kelvin = kelvinV;
    } else if (Array.isArray(colorV) && colorV.length === 2 && typeof colorV[0] === "number" && isFinite(colorV[0]) && typeof colorV[1] === "number" && isFinite(colorV[1]) && this.canColor(e)) {
      d.hs_color = [Math.round(colorV[0]), Math.round(Math.max(0, Math.min(100, colorV[1])))];
    }
    if ((d.brightness != null || d.kelvin != null || d.hs_color != null) && MapCore._storageGet("amap_bmode") === "transition") {
      d.transition = 0.4;
    }
    return this.call("turn_on", d);
  }
  /* Paint the two bars + swatch selection from sheetH/sheetS. Kept separate from
     pickHs because opening a sheet must never send a command. */
  paintHs() {
    const barH = this.el("#barH"), barS = this.el("#barS");
    if (barH) {
      const t = barH.querySelector(".thumb");
      if (t) t.style.left = (this.sheetH / 3.6).toFixed(2) + "%";
      const p = barH.querySelector(".pct");
      if (p) p.textContent = Math.round(this.sheetH) + "\xB0";
    }
    if (barS) {
      const t = barS.querySelector(".thumb");
      if (t) t.style.left = this.sheetS.toFixed(1) + "%";
      const p = barS.querySelector(".pct");
      if (p) p.textContent = Math.round(this.sheetS) + "%";
      const bg = barS.querySelector(".bg");
      if (bg) bg.style.background = "linear-gradient(90deg,#FFFFFF," + hsHex(this.sheetH, 100, 100) + ")";
    }
    var sh = this.el("#sheet");
    if (sh) {
      var swatches = sh.querySelectorAll(".swatch");
      var isHs = this.sheetMode === "hs";
      var targetH = Math.round(this.sheetH);
      var targetS = Math.round(this.sheetS);
      for (var i = 0; i < swatches.length; i++) {
        var sw = swatches[i];
        sw.classList.toggle("sel", isHs && +sw.dataset.hue === targetH && +sw.dataset.sat === targetS);
      }
    }
  }
  /* One colour command, from either bar or a swatch. Picking a colour on an off lamp
     turns it on: a slider that does nothing until you also press On reads as broken. */
  pickHs(e, h, sv) {
    if (this.unreachable(e)) return this.toast(this.nameFor(e) + " is unreachable at the bridge \u2014 not sending", true);
    if (!this.canColor(e)) return this.toast(this.nameFor(e) + " has no colour control", true);
    this.sheetH = (h % 360 + 360) % 360;
    this.sheetS = Math.max(0, Math.min(100, sv));
    this.sheetK = null;
    this.sheetMode = "hs";
    this.paintHs();
    if (!this.isOn(e)) return this.turnOn(e, this.brightness(e) || 100, null, [this.sheetH, this.sheetS]);
    return this.call("turn_on", { entity_id: e, hs_color: [Math.round(this.sheetH), Math.round(this.sheetS)] });
  }
  toggle(e) {
    if (this.unreachable(e)) return this.toast(this.nameFor(e) + " is unreachable at the bridge \u2014 not sending", true);
    return this.isOn(e) ? this.call("turn_off", { entity_id: e }) : this.turnOn(e, 100);
  }
  async roomAction(roomId, what, pct) {
    const r = this.L.rooms.find((x) => x.id === roomId);
    if (!r) return;
    if (!this.ha || !this.ha.connected) {
      const reason = this.ha && this.ha.lastError ? this.ha.lastError : "Home Assistant offline";
      return this.toast(r.name + ": " + reason, true);
    }
    const all = this.roomLights(roomId).map((l) => l.e);
    const list = all.filter((e) => this.live(e) && !this.unreachable(e));
    const skipped = all.length - list.length;
    if (!list.length) return this.toast("no controllable lamps in " + r.name, true);
    const p = what === "off" ? 0 : this.normalizePct(pct);
    const isOff = what === "off" || p <= 0;
    for (const e of list) {
      if (isOff) await this.call("turn_off", { entity_id: e });
      else await this.turnOn(e, p);
    }
    this.toast(r.name + " \xB7 " + (isOff ? "off" : p + "%") + " \xB7 " + list.length + " lamps" + (skipped ? " (" + skipped + " unknown/unreachable, skipped)" : ""));
  }
  async runScene(sc) {
    const rooms = sc.rooms || {};
    const scripts = sc.script || {};
    let on = 0, off = 0, skip = 0;
    const fading = [];
    for (const id in scripts) {
      const r = this.L.rooms.find((x) => x.id === id);
      try {
        await this.ha.callService("script", scripts[id], {});
        fading.push(r ? r.name : id);
      } catch (e) {
        this.toast("script " + scripts[id] + " failed: " + e.message, true);
      }
    }
    for (const id in rooms) {
      const pct = rooms[id];
      for (const l of this.roomLights(id)) {
        if (!this.live(l.e) || this.unreachable(l.e)) {
          skip++;
          continue;
        }
        if (!pct) {
          off++;
          await this.call("turn_off", { entity_id: l.e });
        } else {
          on++;
          await this.turnOn(l.e, pct);
        }
      }
    }
    this.toast(sc.name + " \xB7 " + on + " on / " + off + " off" + (skip ? " / " + skip + " unreachable skipped" : "") + (fading.length ? " / " + fading.join(",") + " fading out over 30 min" : "") + " \xB7 untouched rooms left alone");
  }
  /* ---------- animation engine ----------
       One job per entity; starting another replaces it; any user command preempts (see call()).
       The engine talks to _svc directly so it does not preempt itself, counts consecutive
       send failures, and stops after 3 rather than toasting at every tick. Unreachable lamps
       abort the job (the bulb is not answering; hammering it is the noise the v4 rules ban).
  
       Phase is keyed to EPOCH time plus a per-lamp offset — never to a per-job start time:
       the deck kiosk reloads the page every ~60 s and the wall panel reloads too, so jobs
       persist to localStorage and re-assert on boot landing mid-trajectory with zero seam
       (the same property the colorfade daemon ships). Offsets are golden-ratio sequenced
       per preset so a room of lamps on one preset never pulses in lockstep. */
  startAnim(e, id, off, silent) {
    if (this._destroyed) return;
    var pr = ANIMS.find(function(a) { return a.id === id; });
    if (!pr) return;
    if (!this.ha || !this.ha.connected) {
      if (!silent) {
        var reason = this.ha && this.ha.lastError ? this.ha.lastError : "Home Assistant offline";
        this.toast(this.nameFor(e) + ": " + reason, true);
      }
      return;
    }
    if (!this.live(e) || this.unreachable(e)) {
      if (!silent) this.toast(this.nameFor(e) + " is unreachable \u2014 not animating", true);
      return;
    }
    if (!this.canDim(e)) {
      if (!silent) this.toast(this.nameFor(e) + " does not support dimming \u2014 not animating", true);
      return;
    }
    if (this.anims.has(e)) this.stopAnim(e);
    if (this._deferredAnims && Object.prototype.hasOwnProperty.call(this._deferredAnims, e)) {
      delete this._deferredAnims[e];
    }
    if (off == null) {
      var n = 0;
      this.anims.forEach(function(j2) {
        if (j2.pr.id === id) n++;
      });
      off = +(n * 0.6180339887 % 1).toFixed(4);
    }
    var self = this;
    var j = { pr: pr, off: +off, bad: 0, busy: false };
    j.timer = setInterval(function() { self.stepAnim(e); }, Math.max(300, pr.tick * 1e3));
    this.anims.set(e, j);
    this.persistAnims();
    this.stepAnim(e);
    if (!silent) this.toast(this.nameFor(e) + " \xB7 " + pr.n + " \xB7 " + pr.tick + "s cadence \xB7 " + pr.per + "s loop");
    this.refreshAnimChips();
  }
  async stepAnim(e) {
    const j = this.anims.get(e);
    if (!j || j.busy) return;
    if (this._destroyed || (typeof document !== "undefined" && document.hidden) || !this.ha || !this.ha.connected) return;
    if (this.unreachable(e)) return this.stopAnim(e, this.nameFor(e) + " lost link \u2014 " + j.pr.n + " stopped", true);
    j.busy = true;
    const t = Date.now() / 1e3 + j.off * j.pr.per;
    const p = t % j.pr.per / j.pr.per, k = Math.floor(t / j.pr.tick);
    const v = j.pr.fn(p, k);
    const d = {
      entity_id: e,
      brightness: Math.max(1, Math.min(255, Math.round(Math.max(2, Math.min(100, v.b)) * 2.55))),
      transition: +(j.pr.tick * 1.07).toFixed(2)
    };
    if (v.h != null && this.canColor(e))
      d.hs_color = [Math.round((v.h % 360 + 360) % 360), Math.round(Math.max(0, Math.min(100, v.s)))];
    const ok = await this._svc("turn_on", d, { skipRefresh: true });
    const jj = this.anims.get(e);
    if (!jj || jj !== j) return;
    jj.busy = false;
    if (this._destroyed || !this.ha || !this.ha.connected) return;
    jj.bad = ok ? 0 : jj.bad + 1;
    if (jj.bad >= 3) this.stopAnim(e, this.nameFor(e) + ": 3 commands failed \u2014 " + j.pr.n + " stopped", true);
  }
  stopAnim(e, msg, bad) {
    var j = this.anims ? this.anims.get(e) : null;
    var hadDeferred = !!(this._deferredAnims && Object.prototype.hasOwnProperty.call(this._deferredAnims, e));
    if (!j && !hadDeferred) return;
    if (j) {
      clearInterval(j.timer);
      this.anims.delete(e);
    }
    if (hadDeferred) {
      delete this._deferredAnims[e];
      if (!Object.keys(this._deferredAnims).length) this._animsPending = false;
    }
    this.persistAnims();
    if (msg) this.toast(msg, bad);
    this.refreshAnimChips();
  }
  pruneUnmappedAnims() {
    if (!this.L || !Array.isArray(this.L.lights)) return;
    var mapped = Object.create(null);
    var i;
    for (i = 0; i < this.L.lights.length; i++) {
      if (this.L.lights[i] && typeof this.L.lights[i].e === "string") {
        mapped[this.L.lights[i].e] = true;
      }
    }
    var stale = [];
    if (this.anims) {
      this.anims.forEach(function(j, e) {
        if (!mapped[e]) stale.push(e);
      });
    }
    if (this._deferredAnims && typeof this._deferredAnims === "object") {
      var defKeys = Object.keys(this._deferredAnims);
      for (i = 0; i < defKeys.length; i++) {
        var de = defKeys[i];
        if (!mapped[de] && stale.indexOf(de) === -1) stale.push(de);
      }
    }
    for (i = 0; i < stale.length; i++) {
      this.stopAnim(stale[i]);
    }
  }
  /* Jobs are per-client browser timers, so they are stored per client (localStorage),
     never in the shared layout store — two screens both animating the same lamp is one
     lamp physically; whoever starts last owns it. An entry whose bulb is offline at load
     time is kept, not deleted: the deck reload heartbeat retries it automatically. */
  persistAnims() {
    try {
      var o = {};
      var def = this._deferredAnims;
      if (def && typeof def === "object") {
        var defKeys = Object.keys(def);
        for (var i = 0; i < defKeys.length; i++) {
          var de = defKeys[i];
          if (def[de]) o[de] = def[de];
        }
      }
      if (this.anims) {
        this.anims.forEach(function(j, e) {
          o[e] = { id: j.pr.id, off: j.off };
        });
      }
      if (Object.keys(o).length) localStorage.setItem("amap_anims", JSON.stringify(o));
      else localStorage.removeItem("amap_anims");
    } catch (e) {
    }
  }
  restoreAnims() {
    if (this._destroyed || !this.ha || !this.ha.connected) return;
    var o = null;
    try {
      o = JSON.parse(localStorage.getItem("amap_anims") || "null");
    } catch (e) {
    }
    if (!o || typeof o !== "object") {
      this._deferredAnims = {};
      this._animsPending = false;
      return;
    }
    var hiddenList = this.L && Array.isArray(this.L.hidden) ? this.L.hidden : [];
    var mapped = null;
    if (this.L && Array.isArray(this.L.lights)) {
      mapped = Object.create(null);
      for (var li = 0; li < this.L.lights.length; li++) {
        if (this.L.lights[li] && typeof this.L.lights[li].e === "string") {
          mapped[this.L.lights[li].e] = true;
        }
      }
    }
    var n = 0;
    var left = {};
    var keys = Object.keys(o);
    for (var i = 0; i < keys.length; i++) {
      var e = keys[i];
      if (!o[e] || this.anims.has(e)) continue;
      if (hiddenList.indexOf(e) !== -1) continue;
      if (mapped && !mapped[e]) continue;
      this.startAnim(e, o[e].id, o[e].off, true);
      if (this.anims.has(e)) {
        n++;
      } else {
        var dom = typeof e === "string" ? e.split(".")[0] : "";
        var hasPreset = false;
        for (var ai = 0; ai < ANIMS.length; ai++) {
          if (ANIMS[ai].id === o[e].id) {
            hasPreset = true;
            break;
          }
        }
        var knownNonDim = this.statesLoaded && this.states[e] && (!this.unreachable(e) || this.modes(e).length > 0) && !this.canDim(e);
        if (dom === "light" && hasPreset && !knownNonDim) {
          left[e] = o[e];
        }
      }
    }
    this._deferredAnims = left;
    this._animsPending = Object.keys(left).length > 0;
    this.persistAnims();
    if (n) this.toast("resumed " + n + " animation" + (n > 1 ? "s" : "") + " from this browser session");
  }
  animSectionHtml(e) {
    if (!this.canDim(e)) return "";
    const allow = ANIMS.filter((a) => !a.color || this.canColor(e));
    return `<div class="animsec"><div class="ac">Animation</div><div class="achips">` + allow.map((a) => `<div class="achip${this.anims.has(e) && this.anims.get(e).pr.id === a.id ? " sel" : ""}" tabindex="0" data-anim="${a.id}" style="background:linear-gradient(90deg,${a.g[0]},${a.g[1]})">${a.n}</div>`).join("") + `<div class="achip stop${this.anims.has(e) ? "" : " hide"}" tabindex="0" data-anim="stop">Stop</div></div></div>`;
  }
  refreshAnimChips() {
    const s = this.el("#sheet");
    if (!s || !s.classList.contains("show") || !this.sheetE) return;
    const j = this.anims.get(this.sheetE);
    s.querySelectorAll(".achip").forEach((c) => c.classList.toggle("sel", !!j && c.dataset.anim === j.pr.id));
    const st = s.querySelector(".achip.stop");
    if (st) st.classList.toggle("hide", !j);
  }
  /* ---------- geometry ---------- */
  centroid(p) {
    let x = 0, y = 0;
    p.forEach((q) => {
      x += q[0];
      y += q[1];
    });
    return { x: x / p.length, y: y / p.length };
  }
  pointInRoom(p, x, y) {
    let inside = false;
    for (let i = 0, j = p.length - 1; i < p.length; j = i++) {
      const xi = p[i][0], yi = p[i][1], xj = p[j][0], yj = p[j][1];
      if (yi > y !== yj > y && x < (xj - xi) * (y - yi) / (yj - yi) + xi) inside = !inside;
    }
    return inside;
  }
  roomAt(x, y) {
    return this.L.rooms.find((r) => this.pointInRoom(r.p, x, y));
  }
  roomFor(e) {
    const l = this.L.lights.find((l2) => l2.e === e);
    return l ? this.roomAt(l.x, l.y) : null;
  }
  grid() {
    return this.L.meta && this.L.meta.grid || 25;
  }
  gridPx() {
    return this.grid();
  }
  /* corner coordinates shared by two or more rooms collapse into one draggable node,
     keyed by "x,y", listing every {room, i} that owns it */
  nodes() {
    const m = /* @__PURE__ */ new Map();
    this.L.rooms.forEach((r) => r.p.forEach((p, i) => {
      const k = p[0] + "," + p[1];
      if (!m.has(k)) m.set(k, { x: p[0], y: p[1], refs: [], key: k });
      m.get(k).refs.push({ room: r.id, i });
    }));
    return m;
  }
  isRect(p) {
    if (p.length !== 4) return false;
    const xs = p.map((q) => q[0]).sort((a, b) => a - b), ys = p.map((q) => q[1]).sort((a, b) => a - b);
    return xs[0] === xs[1] && xs[2] === xs[3] && ys[0] === ys[1] && ys[2] === ys[3];
  }
  /* ---------- layout persistence ---------- */
  /* ---------- rendering ---------- */
  el0(t, a) {
    const n = document.createElementNS(SVGNS, t);
    for (const k in a) n.setAttribute(k, a[k]);
    return n;
  }
  paint() {
    this.paintStatic();
    this.paintDynamic();
  }
  paintStatic() {
    this.paintGrid();
    this.paintRoomsStatic();
    this.paintFurn();
    this.paintDoors();
    this.paintScenes();
  }
  paintDynamic() {
    this.paintRoomsDynamic();
    this.paintLamps();
    this.paintTray();
    this.paintChips();
    this.syncSheet();
  }
  roomColor(r) {
    return r && __hasOwnProp.call(P.rooms, r.id) ? P.rooms[r.id] : "#3E5468";
  }
  /* brightness-weighted RGB mean of what a room's lamps actually emit — drives the GI
     bounce fill and nothing else. Cheap: called once per room per paint. */
  roomBlend(rid) {
    var w = 0, R = 0, G = 0, B = 0;
    var ls = this.roomLights(rid);
    var i;
    for (i = 0; i < ls.length; i++) {
      var l = ls[i];
      if (!this.isLit(l.e)) continue;
      var b = Math.max(10, this.visualBrightness(l.e)) / 100;
      var hxv = this.lampHex(l.e) || P.lamp;
      var rr = parseInt(hxv.slice(1, 3), 16), gg = parseInt(hxv.slice(3, 5), 16), bb = parseInt(hxv.slice(5, 7), 16);
      R += rr * b;
      G += gg * b;
      B += bb * b;
      w += b;
    }
    if (!w) return null;
    return hex([Math.round(R / w), Math.round(G / w), Math.round(B / w)]);
  }
  paintGrid() {
    const g = this.gGrid;
    g.innerHTML = "";
    if (!this.EDIT) return;
    const step = this.grid(), big = step * 4, W = 1500, H = 940, d = [];
    for (let x = -100; x <= W; x += step) d.push(`M${x},-100V${H}`);
    const dm = [];
    for (let x = -100; x <= W; x += big) dm.push(`M${x},-100V${H}`);
    for (let y = -100; y <= H; y += step) d.push(`M-100,${y}H${W}`);
    for (let y = -100; y <= H; y += big) dm.push(`M-100,${y}H${W}`);
    g.appendChild(this.el0("path", { d: d.join("") }));
    g.appendChild(this.el0("path", { class: "major", d: dm.join("") }));
  }
  /* Openings are drawn after the rooms so the gap masks the shared wall stroke,
     then a leaf shows the swing. No arcs: an arc needs a sweep flag we cannot
     verify without eyes on the render, and the leaf alone is a valid plan glyph. */
  paintDoors() {
    const g = this.gDoors;
    if (!g) return;
    g.innerHTML = "";
    (this.L.doors || []).forEach((d) => {
      const p = d.p, q = d.q;
      g.appendChild(this.el0("line", { x1: p[0], y1: p[1], x2: q[0], y2: q[1], class: "door-gap" }));
      if (d.kind === "slider") {
        const dx = q[0] - p[0], dy = q[1] - p[1], L = Math.hypot(dx, dy) || 1;
        const nx = -dy / L * 9, ny = dx / L * 9, mx = (p[0] + q[0]) / 2, my = (p[1] + q[1]) / 2;
        g.appendChild(this.el0("line", { x1: p[0], y1: p[1], x2: mx + nx, y2: my + ny, class: "door-leaf" }));
        g.appendChild(this.el0("line", { x1: mx - nx, y1: my - ny, x2: q[0], y2: q[1], class: "door-leaf" }));
      } else {
        const s = d.side || 1;
        const ux = q[0] - p[0], uy = q[1] - p[1];
        g.appendChild(this.el0("line", { x1: p[0], y1: p[1], x2: p[0] - uy * s, y2: p[1] + ux * s, class: "door-leaf" }));
      }
    });
  }
  paintRooms() {
    this.paintRoomsStatic();
    this.paintRoomsDynamic();
  }
  paintRoomsStatic() {
    const g = this.gRooms;
    g.innerHTML = "";
    this._roomEls = {};
    Array.from(this.gDefs.childNodes).forEach((n) => {
      if (n.id && n.id.startsWith("clip-")) this.gDefs.removeChild(n);
    });
    this.L.rooms.forEach((r) => {
      const cp = this.el0("clipPath", { id: "clip-" + r.id });
      cp.appendChild(this.el0("polygon", { points: r.p.map((p) => p.join(",")).join(" ") }));
      this.gDefs.appendChild(cp);
    });
    this.L.rooms.forEach((r) => {
      const pts = r.p.map((p) => p.join(",")).join(" ");
      const poly = this.el0("polygon", {
        points: pts,
        class: "room" + (this.EDIT && this.selected === r.id ? " sel" : ""),
        fill: this.roomColor(r),
        stroke: this.roomColor(r),
        "data-room": r.id,
        tabindex: "0"
      });
      g.appendChild(poly);
      g.appendChild(this.el0("polygon", { points: pts, class: "roomtex", fill: "url(#floorDither)" }));
      const gi = this.el0("polygon", {
        points: pts,
        class: "gi",
        display: "none"
      });
      g.appendChild(gi);
      const c = this.centroid(r.p);
      const scale = this.rootTextScale();
      const t = this.el0("text", { x: c.x, y: c.y - 6 * scale, class: "roomlab", "text-anchor": "middle" });
      t.textContent = r.name;
      const s = this.el0("text", { x: c.x, y: c.y + 18 * scale, class: "roomstat", "text-anchor": "middle" });
      g.appendChild(t);
      g.appendChild(s);
      this._roomEls[r.id] = {
        poly,
        gi,
        lab: t,
        stat: s,
        centroid: c,
        maxW: this.roomLabelMaxWidth(r.p, c)
      };
    });
    this.layoutRoomLabels();
    this.paintEditVertices();
    if (this._rfmapOn) {
      this._rfmapRenderSvg();
    }
    if (this._rfMotionOn) {
      this._rfMotionRenderSvg();
    }
  }
  rootTextScale() {
    var px = 16;
    if (typeof window !== "undefined" && typeof document !== "undefined" &&
        document.documentElement && typeof window.getComputedStyle === "function") {
      try {
        var cs = window.getComputedStyle(document.documentElement);
        var parsed = cs ? parseFloat(cs.fontSize) : NaN;
        if (isFinite(parsed) && parsed > 0) {
          px = parsed;
        }
      } catch (e) {}
    }
    return px / 16;
  }
  roomLabelMaxWidth(p, c) {
    var pad = 12;
    var minFloor = 24;
    if (!p || !p.length || !c) return minFloor;
    var xs = [];
    var i, j, xi, yi, xj, yj, xInt;
    var y = c.y;
    for (i = 0, j = p.length - 1; i < p.length; j = i++) {
      xi = p[i][0];
      yi = p[i][1];
      xj = p[j][0];
      yj = p[j][1];
      if ((yi > y) !== (yj > y)) {
        xInt = xi + (y - yi) * (xj - xi) / (yj - yi);
        if (isFinite(xInt)) xs.push(xInt);
      }
    }
    xs.sort(function(a, b) { return a - b; });
    var leftX = null;
    var rightX = null;
    for (i = 0; i + 1 < xs.length; i += 2) {
      if (xs[i] <= c.x && c.x <= xs[i + 1]) {
        leftX = xs[i];
        rightX = xs[i + 1];
        break;
      }
    }
    if (leftX === null || rightX === null) {
      var minX = Infinity;
      var maxX = -Infinity;
      for (i = 0; i < p.length; i++) {
        if (p[i][0] < minX) minX = p[i][0];
        if (p[i][0] > maxX) maxX = p[i][0];
      }
      if (isFinite(minX) && isFinite(maxX)) {
        leftX = minX;
        rightX = maxX;
      } else {
        return minFloor;
      }
    }
    var halfLeft = c.x - leftX;
    var halfRight = rightX - c.x;
    var halfSpan = halfLeft < halfRight ? halfLeft : halfRight;
    var avail = halfSpan > 0 ? 2 * halfSpan - 2 * pad : (rightX - leftX) - 2 * pad;
    if (!isFinite(avail) || avail < minFloor) return minFloor;
    return avail;
  }
  _fitRoomLabelEl(el, maxW) {
    if (!el) return;
    if (el.getAttribute("textLength") !== null) el.removeAttribute("textLength");
    if (el.getAttribute("lengthAdjust") !== null) el.removeAttribute("lengthAdjust");
    if (!el.textContent || !isFinite(maxW) || maxW <= 0) return;
    var width = 0;
    if (typeof el.getComputedTextLength === "function") {
      try {
        var len = el.getComputedTextLength();
        if (isFinite(len) && len > width) width = len;
      } catch (e) {}
    }
    if (typeof el.getBBox === "function") {
      try {
        var box = el.getBBox();
        if (box && isFinite(box.width) && box.width > width) width = box.width;
      } catch (e) {}
    }
    if (width > maxW) {
      el.setAttribute("textLength", String(Math.round(maxW * 100) / 100));
      el.setAttribute("lengthAdjust", "spacingAndGlyphs");
    }
  }
  _layoutRoomLabelPair(els, scale) {
    if (!els || !els.lab || !els.stat || !els.centroid) return;
    var c = els.centroid;
    var labY = c.y - 6 * scale;
    var statY = c.y + 18 * scale;
    els.lab.setAttribute("y", String(labY));
    els.stat.setAttribute("y", String(statY));
    this._fitRoomLabelEl(els.lab, els.maxW);
    this._fitRoomLabelEl(els.stat, els.maxW);
    if (els.lab.textContent && els.stat.textContent &&
        typeof els.lab.getBBox === "function" && typeof els.stat.getBBox === "function") {
      try {
        var labBox = els.lab.getBBox();
        var statBox = els.stat.getBBox();
        if (labBox && statBox && isFinite(labBox.y) && isFinite(labBox.height) &&
            isFinite(statBox.y) && isFinite(statBox.height) &&
            labBox.height > 0 && statBox.height > 0) {
          var minGap = 2 * scale;
          var overlap = (labBox.y + labBox.height + minGap) - statBox.y;
          if (overlap > 0) {
            var shift = overlap / 2;
            els.lab.setAttribute("y", String(labY - shift));
            els.stat.setAttribute("y", String(statY + shift));
          }
        }
      } catch (e) {}
    }
  }
  layoutRoomLabels() {
    if (!this._roomEls || !this.L || !this.L.rooms) return;
    var scale = this.rootTextScale();
    this._lastRoomLabelScale = scale;
    var i, r, els;
    for (i = 0; i < this.L.rooms.length; i++) {
      r = this.L.rooms[i];
      els = this._roomEls[r.id];
      if (!els) continue;
      this._layoutRoomLabelPair(els, scale);
    }
    if (this._rfmapOn) {
      this._rfmapRenderSvg();
    }
    if (this._rfMotionOn) {
      this._rfMotionRenderSvg();
    }
  }
  svgUnitPerPx() {
    var svg = this.svg;
    var ctm = svg && typeof svg.getScreenCTM === "function" ? svg.getScreenCTM() : null;
    if (ctm) {
      var sx = Math.sqrt(ctm.a * ctm.a + ctm.b * ctm.b);
      var sy = Math.sqrt(ctm.c * ctm.c + ctm.d * ctm.d);
      var scale = sx > 0 && sy > 0 ? Math.min(sx, sy) : (sx || sy);
      if (isFinite(scale) && scale > 0) {
        return 1 / scale;
      }
    }
    var vbW = this.VB && isFinite(this.VB.w) && this.VB.w > 0 ? this.VB.w : 1400;
    var vbH = this.VB && isFinite(this.VB.h) && this.VB.h > 0 ? this.VB.h : 850;
    var rect = svg && typeof svg.getBoundingClientRect === "function" ? svg.getBoundingClientRect() : null;
    var w = rect && isFinite(rect.width) && rect.width > 0 ? rect.width : (svg && isFinite(svg.clientWidth) ? svg.clientWidth : 0);
    var h = rect && isFinite(rect.height) && rect.height > 0 ? rect.height : (svg && isFinite(svg.clientHeight) ? svg.clientHeight : 0);
    if (w > 0 && h > 0) {
      return Math.max(vbW / w, vbH / h);
    }
    if (w > 0) return vbW / w;
    if (h > 0) return vbH / h;
    return 1;
  }
  paintEditVertices() {
    var ge = this.gEdit;
    if (!ge) return;
    if (!this.EDIT) {
      ge.innerHTML = "";
      this._vtxUnitPerPx = null;
      return;
    }
    ge.innerHTML = "";
    var upp = this.svgUnitPerPx();
    this._vtxUnitPerPx = upp;
    var visSize = Math.max(12, 10 * upp);
    var visHalf = visSize / 2;
    var visRx = visSize / 6;
    var hitSize = Math.max(visSize, 36 * upp);
    var hitHalf = hitSize / 2;
    var self = this;
    this.nodes().forEach(function(n) {
      var grp = self.el0("g", {
        class: "vtx-group",
        "data-node": n.key,
        "data-x": n.x,
        "data-y": n.y
      });
      grp.appendChild(self.el0("rect", {
        x: n.x - hitHalf,
        y: n.y - hitHalf,
        width: hitSize,
        height: hitSize,
        fill: "transparent",
        stroke: "none",
        class: "vtx-hit",
        "data-node": n.key
      }));
      grp.appendChild(self.el0("rect", {
        x: n.x - visHalf,
        y: n.y - visHalf,
        width: visSize,
        height: visSize,
        rx: visRx,
        class: "vtx" + (n.refs.length > 1 ? " shared" : ""),
        "data-node": n.key
      }));
      ge.appendChild(grp);
    });
  }
  syncEditVertexScale() {
    if (!this.EDIT || !this.gEdit) return;
    var upp = this.svgUnitPerPx();
    if (this._vtxUnitPerPx && Math.abs(upp - this._vtxUnitPerPx) <= 1e-4 * Math.max(1, upp)) {
      return;
    }
    this._vtxUnitPerPx = upp;
    var visSize = Math.max(12, 10 * upp);
    var visHalf = visSize / 2;
    var visRx = visSize / 6;
    var hitSize = Math.max(visSize, 36 * upp);
    var hitHalf = hitSize / 2;
    var groups = this.gEdit.querySelectorAll ? this.gEdit.querySelectorAll("g.vtx-group") : [];
    var i, grp, cx, cy, hit, vis;
    for (i = 0; i < groups.length; i++) {
      grp = groups[i];
      cx = parseFloat(grp.getAttribute("data-x"));
      cy = parseFloat(grp.getAttribute("data-y"));
      if (!isFinite(cx) || !isFinite(cy)) continue;
      hit = grp.querySelector("rect.vtx-hit");
      if (hit) {
        hit.setAttribute("x", cx - hitHalf);
        hit.setAttribute("y", cy - hitHalf);
        hit.setAttribute("width", hitSize);
        hit.setAttribute("height", hitSize);
      }
      vis = grp.querySelector("rect.vtx");
      if (vis) {
        vis.setAttribute("x", cx - visHalf);
        vis.setAttribute("y", cy - visHalf);
        vis.setAttribute("width", visSize);
        vis.setAttribute("height", visSize);
        vis.setAttribute("rx", visRx);
      }
    }
  }
  paintRoomsDynamic() {
    if (!this._roomEls) this._roomEls = {};
    var i, j, r, els;
    for (i = 0; i < this.L.rooms.length; i++) {
      if (!this._roomEls[this.L.rooms[i].id]) {
        this.paintRoomsStatic();
        break;
      }
    }
    for (i = 0; i < this.L.rooms.length; i++) {
      r = this.L.rooms[i];
      els = this._roomEls[r.id];
      if (!els) continue;
      var tot = this.roomLights(r.id);
      var stats = this.roomBrightnessStats(tot);
      var unreachCount = 0;
      for (j = 0; j < tot.length; j++) {
        if (this.unreachable(tot[j].e)) unreachCount++;
      }
      var cls = "room" + (stats.litCount ? " lit" : "") + (this.EDIT && this.selected === r.id ? " sel" : "");
      if (els.poly.getAttribute("class") !== cls) els.poly.setAttribute("class", cls);
      var gi = stats.litCount ? this.roomBlend(r.id) : null;
      if (gi) {
        var op = (0.05 + 0.1 * stats.bounceAvg).toFixed(3);
        if (els.gi.getAttribute("fill") !== gi) els.gi.setAttribute("fill", gi);
        if (els.gi.getAttribute("opacity") !== op) els.gi.setAttribute("opacity", op);
        if (els.gi.getAttribute("display") !== null) els.gi.removeAttribute("display");
      } else {
        if (els.gi.getAttribute("display") !== "none") els.gi.setAttribute("display", "none");
      }
      var labCls = "roomlab" + (stats.litCount ? " lit" : "");
      if (els.lab.getAttribute("class") !== labCls) els.lab.setAttribute("class", labCls);
      var statCls = "roomstat" + (stats.litCount ? " lit" : "");
      if (els.stat.getAttribute("class") !== statCls) els.stat.setAttribute("class", statCls);
      var statTxt;
      if (this.EDIT) {
        statTxt = tot.length + " lamps";
      } else if (stats.litCount) {
        statTxt = stats.litCount + "/" + tot.length + " \xB7 " + (stats.dimLitCount ? stats.dimAvg + "%" : "on");
      } else if (unreachCount && unreachCount === tot.length) {
        statTxt = tot.length + " no link";
      } else {
        statTxt = "0/" + tot.length;
      }
      if (els.stat.textContent !== statTxt) {
        els.stat.textContent = statTxt;
        this._layoutRoomLabelPair(els, this.rootTextScale());
      }
    }
    if (this._lastRoomLabelScale !== this.rootTextScale()) {
      this.layoutRoomLabels();
    }
  }
  paintFurn() {
    const g = this.gFurn;
    if (!g) return;
    g.innerHTML = "";
    if (this.EDIT) return;
    (this.L.furn || []).forEach((f) => {
      let n = null;
      if (f.t === "r") n = this.el0("rect", { x: f.x, y: f.y, width: f.w, height: f.h, rx: 3, class: "furn" });
      else if (f.t === "c") n = this.el0("circle", { cx: f.x, cy: f.y, r: f.r, class: "furn" });
      else if (f.t === "d") n = this.el0("rect", { x: f.x, y: f.y, width: f.w, height: f.h, rx: 3, class: "furn dash" });
      if (n) g.appendChild(n);
    });
  }
  _prefersReducedMotion() {
    if (typeof window === "undefined" || typeof window.matchMedia !== "function") return false;
    try {
      var mq = window.matchMedia("(prefers-reduced-motion: reduce)");
      return !!(mq && mq.matches);
    } catch (e) {
      return false;
    }
  }
  paintLamps() {
    const gh = this.gHalo, gl = this.gLamps, defs = this.gDefs;
    if (!this._onPrev) this._onPrev = {};
    if (!this._lampEls) this._lampEls = {};
    const setAttr = (el, name, val) => {
      const s = String(val);
      if (el.getAttribute(name) !== s) el.setAttribute(name, s);
    };
    const setOptAttr = (el, name, val) => {
      if (val == null || val === "") {
        if (el.getAttribute(name) !== null) el.removeAttribute(name);
      } else {
        const s = String(val);
        if (el.getAttribute(name) !== s) el.setAttribute(name, s);
      }
    };
    const detach = (el) => {
      if (el && el.parentNode) el.parentNode.removeChild(el);
    };
    const makeHalos = (kind, gid) => {
      const tag = kind === "linear" ? "ellipse" : "circle";
      const haloOuter = this.el0(tag, { class: "halo", fill: "url(#" + gid + ")", display: "none" });
      const haloInner = this.el0(tag, { class: "halo", display: "none" });
      gh.appendChild(haloOuter);
      gh.appendChild(haloInner);
      return { haloOuter, haloInner };
    };
    const seen = {};
    this.L.lights.forEach((l) => {
      seen[l.e] = true;
      var on = this.isOn(l.e);
      var ur = this.unreachable(l.e);
      var dim = this.canDim(l.e);
      var b = this.visualBrightness(l.e) / 100;
      const c = on ? this.lampHex(l.e) : null;
      const col = c || P.lamp;
      const room = this.roomAt(l.x, l.y);
      const clipVal = room ? "url(#clip-" + room.id + ")" : null;
      const kind = l.kind === "linear" ? "linear" : "spot";
      const gid = "glow-" + l.e;
      let entry = this._lampEls[l.e];
      if (entry && (entry.g.parentNode !== gl || entry.haloOuter.parentNode !== gh || entry.haloInner.parentNode !== gh || entry.grad.parentNode !== defs)) {
        detach(entry.g);
        detach(entry.haloOuter);
        detach(entry.haloInner);
        detach(entry.grad);
        entry = null;
      }
      if (!entry) {
        const grad = this.el0("radialGradient", { id: gid });
        const s0 = this.el0("stop", { offset: "0%", "stop-color": col, "stop-opacity": (0.26 + 0.3 * b).toFixed(3) });
        const s1 = this.el0("stop", { offset: "55%", "stop-color": col, "stop-opacity": (0.1 + 0.13 * b).toFixed(3) });
        const s2 = this.el0("stop", { offset: "100%", "stop-color": col, "stop-opacity": "0" });
        grad.appendChild(s0);
        grad.appendChild(s1);
        grad.appendChild(s2);
        defs.appendChild(grad);
        const halos = makeHalos(kind, gid);
        const g = this.el0("g", { class: "lamp", "data-light": l.e, tabindex: "0" });
        const hit = this.el0("circle", { cx: l.x, cy: l.y, r: 30, fill: "transparent", stroke: "none" });
        const ringWrap = this.el0("g", { transform: `translate(${l.x} ${l.y})` });
        const ring = this.el0("circle", { cx: 0, cy: 0, r: 13, class: "ring" });
        ringWrap.appendChild(ring);
        const arc = this.el0("circle", { cx: l.x, cy: l.y, r: 19, class: "arc", display: "none" });
        const core = this.el0("circle", { cx: l.x, cy: l.y, r: 3.5, class: "core" });
        const lbl = this.el0("text", { x: l.x, y: l.y + 36, class: "lbl", "text-anchor": "middle" });
        g.appendChild(hit);
        g.appendChild(ringWrap);
        g.appendChild(arc);
        g.appendChild(core);
        g.appendChild(lbl);
        gl.appendChild(g);
        entry = {
          kind,
          grad,
          s0,
          s1,
          s2,
          haloOuter: halos.haloOuter,
          haloInner: halos.haloInner,
          g,
          hit,
          ringWrap,
          ring,
          arc,
          core,
          lbl
        };
        this._lampEls[l.e] = entry;
      } else if (entry.kind !== kind) {
        detach(entry.haloOuter);
        detach(entry.haloInner);
        const halos = makeHalos(kind, gid);
        entry.haloOuter = halos.haloOuter;
        entry.haloInner = halos.haloInner;
        entry.kind = kind;
      }
      if (on && !ur) {
        setAttr(entry.s0, "stop-color", col);
        setAttr(entry.s0, "stop-opacity", (0.26 + 0.3 * b).toFixed(3));
        setAttr(entry.s1, "stop-color", col);
        setAttr(entry.s1, "stop-opacity", (0.1 + 0.13 * b).toFixed(3));
        setAttr(entry.s2, "stop-color", col);
        setAttr(entry.haloOuter, "cx", l.x);
        setAttr(entry.haloOuter, "cy", l.y);
        setAttr(entry.haloInner, "cx", l.x);
        setAttr(entry.haloInner, "cy", l.y);
        setAttr(entry.haloInner, "fill", col);
        setOptAttr(entry.haloOuter, "clip-path", clipVal);
        setOptAttr(entry.haloInner, "clip-path", clipVal);
        if (kind === "linear") {
          setAttr(entry.haloOuter, "rx", (120 + 200 * b).toFixed(1));
          setAttr(entry.haloOuter, "ry", (45 + 70 * b).toFixed(1));
          setAttr(entry.haloInner, "rx", (34 + 34 * b).toFixed(1));
          setAttr(entry.haloInner, "ry", (13 + 8 * b).toFixed(1));
          setAttr(entry.haloInner, "opacity", (0.14 + 0.14 * b).toFixed(3));
        } else {
          setAttr(entry.haloOuter, "r", (60 + 190 * b).toFixed(1));
          setAttr(entry.haloInner, "r", (15 + 11 * b).toFixed(1));
          setAttr(entry.haloInner, "opacity", (0.16 + 0.16 * b).toFixed(3));
        }
        setOptAttr(entry.haloOuter, "display", null);
        setOptAttr(entry.haloInner, "display", null);
      } else {
        setAttr(entry.haloOuter, "display", "none");
        setAttr(entry.haloInner, "display", "none");
      }
      if (this.statesLoaded) {
        var hasPrev = Object.prototype.hasOwnProperty.call(this._onPrev, l.e);
        if (!hasPrev) {
          this._onPrev[l.e] = ur ? false : !!on;
        } else if (!!this._onPrev[l.e] !== !!on && !ur) {
          this._onPrev[l.e] = !!on;
          if (!this._prefersReducedMotion()) {
            var pc = this.el0("circle", {
              cx: l.x,
              cy: l.y,
              r: 12,
              class: "pulse",
              fill: "none",
              stroke: on ? col : P.off,
              "stroke-width": 3,
              "stroke-opacity": 0
            });
            var ar = this.el0("animate", { attributeName: "r", from: 12, to: 44, dur: "0.55s", begin: "indefinite", fill: "freeze" });
            var ao = this.el0("animate", {
              attributeName: "stroke-opacity",
              from: on ? "0.7" : "0.5",
              to: "0",
              dur: "0.55s",
              begin: "indefinite",
              fill: "freeze"
            });
            pc.appendChild(ar);
            pc.appendChild(ao);
            gh.appendChild(pc);
            try {
              ar.beginElement();
              ao.beginElement();
            } catch (e) {
            }
            setTimeout((function (node) {
              return function () {
                if (node.parentNode) node.parentNode.removeChild(node);
              };
            })(pc), 600);
          }
        } else if (ur) {
          this._onPrev[l.e] = false;
        }
      }
      const cls = "lamp" + (on && !ur ? " lit" : "") + (c && !ur ? " colour" : "") + (ur ? " unreach" : "") + (this.sheetE === l.e ? " sel" : "") + (entry.g.classList.contains("press") ? " press" : "");
      setAttr(entry.g, "class", cls);
      setAttr(entry.hit, "cx", l.x);
      setAttr(entry.hit, "cy", l.y);
      setAttr(entry.ringWrap, "transform", `translate(${l.x} ${l.y})`);
      setOptAttr(entry.ring, "style", c && !ur ? "stroke:" + c : null);
      if (on && !ur) {
        const C = 2 * Math.PI * 19, dash = (b * C).toFixed(1);
        setAttr(entry.arc, "cx", l.x);
        setAttr(entry.arc, "cy", l.y);
        setAttr(entry.arc, "transform", `rotate(-90 ${l.x} ${l.y})`);
        setAttr(entry.arc, "stroke-dasharray", dash + " " + C.toFixed(1));
        setOptAttr(entry.arc, "style", c ? "stroke:" + c : null);
        setOptAttr(entry.arc, "display", null);
      } else {
        setAttr(entry.arc, "display", "none");
      }
      setAttr(entry.core, "cx", l.x);
      setAttr(entry.core, "cy", l.y);
      setAttr(entry.core, "r", on && !ur ? 5 : 3.5);
      setOptAttr(entry.core, "style", c && !ur ? "fill:" + c : null);
      setAttr(entry.lbl, "x", l.x);
      setAttr(entry.lbl, "y", l.y + 36);
      setAttr(entry.lbl, "class", "lbl" + (ur ? " off-marks" : ""));
      var txt = this.nameFor(l.e) + (ur ? " \xB7 no link" : on ? (dim ? " " + this.brightness(l.e) + "%" : " on") : "");
      if (entry.lbl.textContent !== txt) entry.lbl.textContent = txt;
    });
    const cachedKeys = Object.keys(this._lampEls);
    for (let i = 0; i < cachedKeys.length; i++) {
      const id = cachedKeys[i];
      if (!seen[id]) {
        const stale = this._lampEls[id];
        detach(stale.g);
        detach(stale.haloOuter);
        detach(stale.haloInner);
        detach(stale.grad);
        delete this._lampEls[id];
        delete this._onPrev[id];
      }
    }
    this.layoutLampLabels();
  }
  _lampLabelMaxWidth(light, lights, base) {
    var padEdge = 4;
    var minFloor = 48;
    var vbW = base && isFinite(base.w) && base.w > 0 ? base.w : 1400;
    var maxW = vbW - 2 * padEdge;
    if (!light || !isFinite(light.x) || !isFinite(light.y)) {
      return maxW < minFloor ? minFloor : maxW;
    }
    var minDx = Infinity;
    var i, other, dx, dy;
    if (lights && lights.length) {
      for (i = 0; i < lights.length; i++) {
        other = lights[i];
        if (!other || other === light || other.e === light.e) continue;
        if (!isFinite(other.x) || !isFinite(other.y)) continue;
        dy = Math.abs(other.y - light.y);
        if (dy > 110) continue;
        dx = Math.abs(other.x - light.x);
        if (dx > 1 && dx < minDx) {
          minDx = dx;
        }
      }
    }
    if (isFinite(minDx)) {
      var neighborCap = minDx - 12;
      if (neighborCap < maxW) maxW = neighborCap;
    }
    if (!isFinite(maxW) || maxW < minFloor) return minFloor;
    return maxW;
  }
  _fitLampLabelEl(el, maxW) {
    if (!el) return;
    if (el.getAttribute("textLength") !== null) el.removeAttribute("textLength");
    if (el.getAttribute("lengthAdjust") !== null) el.removeAttribute("lengthAdjust");
    if (!el.textContent || !isFinite(maxW) || maxW <= 0) return;
    var width = 0;
    if (typeof el.getComputedTextLength === "function") {
      try {
        var len = el.getComputedTextLength();
        if (isFinite(len) && len > width) width = len;
      } catch (e) {}
    }
    if (typeof el.getBBox === "function") {
      try {
        var box = el.getBBox();
        if (box && isFinite(box.width) && box.width > width) width = box.width;
      } catch (e) {}
    }
    if (width > maxW) {
      el.setAttribute("textLength", String(Math.round(maxW * 100) / 100));
      el.setAttribute("lengthAdjust", "spacingAndGlyphs");
    }
  }
  _lampRectOverlapArea(a, b, pad) {
    var p = isFinite(pad) && pad > 0 ? pad : 0;
    var ix = Math.min(a.x + a.w, b.x + b.w + p) - Math.max(a.x, b.x - p);
    if (ix <= 0) return 0;
    var iy = Math.min(a.y + a.h, b.y + b.h + p) - Math.max(a.y, b.y - p);
    if (iy <= 0) return 0;
    return ix * iy;
  }
  layoutLampLabels() {
    if (!this._lampEls || !this.L || !Array.isArray(this.L.lights)) return;
    var scale = this.rootTextScale();
    this._lastLampLabelScale = scale;
    var base = this.BASE && isFinite(this.BASE.x) && isFinite(this.BASE.y) &&
      isFinite(this.BASE.w) && isFinite(this.BASE.h)
      ? this.BASE
      : { x: -25, y: -25, w: 1400, h: 850 };
    var padEdge = 4;
    var minX = base.x + padEdge;
    var maxX = base.x + base.w - padEdge;
    var minY = base.y + padEdge;
    var maxY = base.y + base.h - padEdge;
    var pad = Math.max(5, 3 * scale);
    var obstacles = [];
    var i, r, rels, rb;
    if (this._roomEls && Array.isArray(this.L.rooms)) {
      for (i = 0; i < this.L.rooms.length; i++) {
        r = this.L.rooms[i];
        rels = r ? this._roomEls[r.id] : null;
        if (!rels) continue;
        if (rels.lab && rels.lab.textContent && typeof rels.lab.getBBox === "function") {
          try {
            rb = rels.lab.getBBox();
            if (rb && isFinite(rb.x) && isFinite(rb.y) && isFinite(rb.width) &&
                isFinite(rb.height) && rb.width > 0 && rb.height > 0) {
              obstacles.push({ x: rb.x, y: rb.y, w: rb.width, h: rb.height });
            }
          } catch (e) {}
        }
        if (rels.stat && rels.stat.textContent && typeof rels.stat.getBBox === "function") {
          try {
            rb = rels.stat.getBBox();
            if (rb && isFinite(rb.x) && isFinite(rb.y) && isFinite(rb.width) &&
                isFinite(rb.height) && rb.width > 0 && rb.height > 0) {
              obstacles.push({ x: rb.x, y: rb.y, w: rb.width, h: rb.height });
            }
          } catch (e) {}
        }
      }
    }
    var lights = this.L.lights;
    var j, k, l, entry, lbl, maxW, belowY, aboveY, midY, cands, cand;
    var cx, cy, anchor, box, rect, dxClamp, dyClamp, overlap, outPenalty, score;
    var bestScore, bestPos, bestBox;
    for (i = 0; i < lights.length; i++) {
      l = lights[i];
      if (!l || !l.e) continue;
      entry = this._lampEls[l.e];
      lbl = entry ? entry.lbl : null;
      if (!lbl) continue;
      if (lbl.getAttribute("textLength") !== null) lbl.removeAttribute("textLength");
      if (lbl.getAttribute("lengthAdjust") !== null) lbl.removeAttribute("lengthAdjust");
      if (typeof lbl.getBBox !== "function") {
        lbl.setAttribute("x", String(l.x));
        lbl.setAttribute("y", String(l.y + 36));
        lbl.setAttribute("text-anchor", "middle");
        continue;
      }
      maxW = this._lampLabelMaxWidth(l, lights, base);
      lbl.setAttribute("x", String(l.x));
      lbl.setAttribute("y", String(l.y + 36));
      lbl.setAttribute("text-anchor", "middle");
      this._fitLampLabelEl(lbl, maxW);
      belowY = l.y + 22 + 14 * scale;
      aboveY = l.y - 22 - 4 * scale;
      midY = l.y + 4 * scale;
      cands = [
        { x: l.x, y: belowY, a: "middle" },
        { x: l.x, y: aboveY, a: "middle" },
        { x: l.x - 24, y: midY, a: "end" },
        { x: l.x + 24, y: midY, a: "start" },
        { x: l.x, y: belowY + 18 * scale, a: "middle" },
        { x: l.x, y: aboveY - 18 * scale, a: "middle" },
        { x: l.x - 24, y: aboveY, a: "end" },
        { x: l.x + 24, y: aboveY, a: "start" },
        { x: l.x - 24, y: belowY, a: "end" },
        { x: l.x + 24, y: belowY, a: "start" },
        { x: l.x, y: belowY + 36 * scale, a: "middle" },
        { x: l.x, y: aboveY - 36 * scale, a: "middle" }
      ];
      bestScore = Infinity;
      bestPos = null;
      bestBox = null;
      for (j = 0; j < cands.length; j++) {
        cand = cands[j];
        cx = cand.x;
        cy = cand.y;
        anchor = cand.a;
        lbl.setAttribute("x", String(cx));
        lbl.setAttribute("y", String(cy));
        lbl.setAttribute("text-anchor", anchor);
        box = null;
        try {
          box = lbl.getBBox();
        } catch (e) {
          box = null;
        }
        if (!box || !isFinite(box.x) || !isFinite(box.y) ||
            !isFinite(box.width) || !isFinite(box.height) ||
            box.width <= 0 || box.height <= 0) {
          bestPos = { x: l.x, y: l.y + 36, a: "middle" };
          bestBox = null;
          break;
        }
        dxClamp = 0;
        dyClamp = 0;
        if (box.x < minX) dxClamp = minX - box.x;
        else if (box.x + box.width > maxX) dxClamp = maxX - (box.x + box.width);
        if (box.y < minY) dyClamp = minY - box.y;
        else if (box.y + box.height > maxY) dyClamp = maxY - (box.y + box.height);
        if (dxClamp !== 0 || dyClamp !== 0) {
          cx = Math.round((cx + dxClamp) * 100) / 100;
          cy = Math.round((cy + dyClamp) * 100) / 100;
          lbl.setAttribute("x", String(cx));
          lbl.setAttribute("y", String(cy));
          try {
            box = lbl.getBBox();
          } catch (e) {}
        }
        rect = { x: box.x, y: box.y, w: box.width, h: box.height };
        overlap = 0;
        for (k = 0; k < obstacles.length; k++) {
          overlap += this._lampRectOverlapArea(rect, obstacles[k], pad);
        }
        outPenalty = 0;
        if (rect.x < minX) outPenalty += (minX - rect.x) * rect.h;
        if (rect.x + rect.w > maxX) outPenalty += (rect.x + rect.w - maxX) * rect.h;
        if (rect.y < minY) outPenalty += (minY - rect.y) * rect.w;
        if (rect.y + rect.h > maxY) outPenalty += (rect.y + rect.h - maxY) * rect.w;
        score = overlap + outPenalty * 10;
        if (score < bestScore) {
          bestScore = score;
          bestPos = { x: cx, y: cy, a: anchor };
          bestBox = rect;
        }
        if (score === 0) break;
      }
      if (bestPos) {
        lbl.setAttribute("x", String(bestPos.x));
        lbl.setAttribute("y", String(bestPos.y));
        lbl.setAttribute("text-anchor", bestPos.a);
      } else {
        lbl.setAttribute("x", String(l.x));
        lbl.setAttribute("y", String(l.y + 36));
        lbl.setAttribute("text-anchor", "middle");
      }
      if (bestBox) {
        obstacles.push(bestBox);
      }
    }
  }
  paintEntity(e) {
    if (typeof e === "string" && (e.indexOf("light.") === 0 || e.indexOf("switch.") === 0)) {
      var found = false;
      var lights = this.L && Array.isArray(this.L.lights) ? this.L.lights : [];
      var i;
      for (i = 0; i < lights.length; i++) {
        if (lights[i] && lights[i].e === e) {
          found = true;
          break;
        }
      }
      if (!found && this.L && Array.isArray(this.L.hidden)) {
        for (i = 0; i < this.L.hidden.length; i++) {
          if (this.L.hidden[i] === e) {
            found = true;
            break;
          }
        }
      }
      if (!found) this.mergeEntities();
    }
    this._syncStateSig(e);
    this.paintRoomsDynamic();
    this.paintLamps();
    if (!this.EDIT) this.paintTray();
    this.syncSheet();
  }
  paintTray() {
    if (this.EDIT) return this.buildTrayEdit();
    var tray = this.el("#tray");
    if (!tray) return;
    var titleEl = this.el("#trayTitle");
    if (titleEl && titleEl.textContent !== "Lights") titleEl.textContent = "Lights";
    var cache = this._trayEls;
    if (!cache || !cache.live) {
      tray.innerHTML = "";
      cache = {
        headers: Object.create(null),
        items: Object.create(null),
        live: true
      };
      this._trayEls = cache;
    }
    var groups = Object.create(null);
    var groupOrder = [];
    var lights = this.L.lights;
    var i, j, k, l;
    for (i = 0; i < lights.length; i++) {
      l = lights[i];
      var r = this.roomAt(l.x, l.y);
      k = r ? r.name : "Unplaced";
      if (!groups[k]) {
        groups[k] = [];
        groupOrder.push(k);
      }
      groups[k].push(l);
    }
    var seenHeaders = Object.create(null);
    var seenItems = Object.create(null);
    var desired = [];
    for (i = 0; i < groupOrder.length; i++) {
      k = groupOrder[i];
      var grp = groups[k];
      var glit = 0;
      for (j = 0; j < grp.length; j++) {
        if (this.isLit(grp[j].e)) glit++;
      }
      seenHeaders[k] = true;
      var hText = k + " \xB7 " + glit + "/" + grp.length;
      var hEntry = cache.headers[k];
      if (!hEntry) {
        var hEl = document.createElement("h2");
        hEl.textContent = hText;
        hEntry = { el: hEl, text: hText };
        cache.headers[k] = hEntry;
      } else if (hEntry.text !== hText) {
        hEntry.el.textContent = hText;
        hEntry.text = hText;
      }
      desired.push(hEntry.el);
      for (j = 0; j < grp.length; j++) {
        l = grp[j];
        var lid = l.e;
        var ur = this.unreachable(lid);
        var on = this.isOn(lid) && !ur;
        var dim = this.canDim(lid);
        var b = on ? this.visualBrightness(lid) : 0;
        var c = on ? this.lampHex(lid) : null;
        var col = c || P.lamp;
        var swCls = on ? "sw on" : "sw";
        var swBg = on ? col : "";
        var swShadow = on ? "0 0 9px " + col : "";
        var nmText = this.nameFor(lid);
        var subColor = ur ? P.lamp : "";
        var subText = ur ? "no link" : on ? (dim ? this.brightness(lid) + "%" : "on") : "off";
        seenItems[lid] = true;
        var item = cache.items[lid];
        if (!item) {
          var d = document.createElement("div");
          d.className = "item";
          d.dataset.light = lid;
          if (d.setAttribute) d.setAttribute("tabindex", "0");
          var sw = document.createElement("span");
          sw.className = swCls;
          if (swBg) sw.style.background = swBg;
          if (swShadow) sw.style.boxShadow = swShadow;
          var nm = document.createElement("span");
          nm.className = "nm";
          nm.textContent = nmText;
          nm.title = nmText;
          var sub = document.createElement("span");
          sub.className = "sub";
          if (subColor) sub.style.color = subColor;
          sub.textContent = subText;
          d.appendChild(sw);
          d.appendChild(nm);
          d.appendChild(sub);
          var lvl = null;
          var lvlWidth = "";
          var lvlBg = "";
          if (on) {
            lvl = document.createElement("span");
            lvl.className = "lvl";
            lvlWidth = b + "%";
            lvlBg = col;
            lvl.style.width = lvlWidth;
            lvl.style.background = lvlBg;
            d.appendChild(lvl);
          }
          item = {
            el: d,
            sw: sw,
            nm: nm,
            sub: sub,
            lvl: lvl,
            swCls: swCls,
            swBg: swBg,
            swShadow: swShadow,
            nmText: nmText,
            subColor: subColor,
            subText: subText,
            lvlWidth: lvlWidth,
            lvlBg: lvlBg
          };
          cache.items[lid] = item;
        } else {
          if (item.swCls !== swCls) {
            item.sw.className = swCls;
            item.swCls = swCls;
          }
          if (item.swBg !== swBg) {
            item.sw.style.background = swBg;
            item.swBg = swBg;
          }
          if (item.swShadow !== swShadow) {
            item.sw.style.boxShadow = swShadow;
            item.swShadow = swShadow;
          }
          if (item.nmText !== nmText) {
            item.nm.textContent = nmText;
            item.nm.title = nmText;
            item.nmText = nmText;
          }
          if (item.subColor !== subColor) {
            item.sub.style.color = subColor;
            item.subColor = subColor;
          }
          if (item.subText !== subText) {
            item.sub.textContent = subText;
            item.subText = subText;
          }
          if (on) {
            var nextLvlWidth = b + "%";
            var nextLvlBg = col;
            if (!item.lvl) {
              item.lvl = document.createElement("span");
              item.lvl.className = "lvl";
              item.lvlWidth = "";
              item.lvlBg = "";
            }
            if (item.lvlWidth !== nextLvlWidth) {
              item.lvl.style.width = nextLvlWidth;
              item.lvlWidth = nextLvlWidth;
            }
            if (item.lvlBg !== nextLvlBg) {
              item.lvl.style.background = nextLvlBg;
              item.lvlBg = nextLvlBg;
            }
            if (item.lvl.parentNode !== item.el) {
              item.el.appendChild(item.lvl);
            }
          } else if (item.lvl && item.lvl.parentNode === item.el) {
            item.el.removeChild(item.lvl);
          }
        }
        desired.push(item.el);
      }
    }
    var hKeys = Object.keys(cache.headers);
    for (i = 0; i < hKeys.length; i++) {
      k = hKeys[i];
      if (!seenHeaders[k]) {
        if (cache.headers[k].el.parentNode === tray) tray.removeChild(cache.headers[k].el);
        delete cache.headers[k];
      }
    }
    var iKeys = Object.keys(cache.items);
    for (i = 0; i < iKeys.length; i++) {
      k = iKeys[i];
      if (!seenItems[k]) {
        if (cache.items[k].el.parentNode === tray) tray.removeChild(cache.items[k].el);
        delete cache.items[k];
      }
    }
    var cursor = tray.firstChild;
    for (i = 0; i < desired.length; i++) {
      var node = desired[i];
      if (cursor === node) {
        cursor = cursor.nextSibling;
      } else {
        tray.insertBefore(node, cursor);
      }
    }
    while (cursor) {
      var next = cursor.nextSibling;
      tray.removeChild(cursor);
      cursor = next;
    }
  }
  paintScenes() {
    const box = this.el("#sceneBtns");
    box.innerHTML = "";
    (this.L.scenes || []).forEach((sc) => {
      const b = document.createElement("button");
      b.className = "scene";
      b.innerHTML = sc.name === "Goodnight" ? ICON.moon : ICON.film;
      const lbl = document.createElement("span");
      lbl.textContent = sc.name == null ? "" : String(sc.name);
      b.appendChild(lbl);
      b.onclick = () => this.runScene(sc);
      box.appendChild(b);
    });
  }
  hmOf(eid) {
    const s = this.states[eid];
    if (!s || !/^\d{4}-/.test(s.state)) return "";
    const d = new Date(s.state);
    if (isNaN(d)) return "";
    return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  }
  paintChips() {
    var chips = this.el("#chips");
    if (!chips) return;
    if (!this._chipEls) this._chipEls = Object.create(null);
    var cache = this._chipEls;
    var desired = [];
    var fillChip = function(sp, parts) {
      sp.textContent = "";
      for (var pi = 0; pi < parts.length; pi++) {
        var p = parts[pi];
        if (typeof p === "string") {
          sp.appendChild(document.createTextNode(p));
        } else if (p && p.b != null) {
          var b = document.createElement("b");
          b.textContent = String(p.b);
          sp.appendChild(b);
        }
      }
    };
    var syncSlot = function(key, active, cls, parts) {
      var entry = cache[key];
      if (!active) {
        if (entry) {
          if (entry.el.parentNode === chips) chips.removeChild(entry.el);
          delete cache[key];
        }
        return;
      }
      var sig = JSON.stringify([cls, parts]);
      if (!entry) {
        var sp = document.createElement("span");
        if (cls) sp.className = cls;
        fillChip(sp, parts);
        entry = { el: sp, sig: sig, cls: cls };
        cache[key] = entry;
      } else if (entry.sig !== sig) {
        if (entry.cls !== cls) {
          entry.el.className = cls;
          entry.cls = cls;
        }
        fillChip(entry.el, parts);
        entry.sig = sig;
      }
      desired.push(entry.el);
    };
    syncSlot("clk", true, "clk", [this.clockText || ""]);
    var finiteNum = function(v) {
      if (typeof v === "number") return isFinite(v) ? v : null;
      if (typeof v === "string") {
        var trimmed = v.trim();
        if (!trimmed) return null;
        var n = Number(trimmed);
        return isFinite(n) ? n : null;
      }
      return null;
    };
    var w = this.states["weather.home"];
    var wState = w && typeof w.state === "string" ? w.state.trim() : "";
    var wStateLower = wState.toLowerCase();
    if (wState && wStateLower !== "unknown" && wStateLower.indexOf("unavailable") !== 0) {
      var a = w.attributes || {};
      var wTemp = finiteNum(a.temperature);
      var wHum = finiteNum(a.humidity);
      var wWind = finiteNum(a.wind_speed);
      var wParts = [wState];
      if (wTemp !== null) wParts.push(" ", { b: Math.round(wTemp) + (a.temperature_unit || "") });
      if (wHum !== null) wParts.push(" \xB7 hm ", { b: Math.round(wHum) + "%" });
      if (wWind !== null) wParts.push(" \xB7 wind ", { b: Math.round(wWind) + (a.wind_speed_unit || "") });
      syncSlot("weather", true, "", wParts);
    } else {
      syncSlot("weather", false, "", null);
    }
    var dusk = this.hmOf("sensor.sun_next_dusk");
    syncSlot("dusk", !!dusk, "", dusk ? ["dusk ", { b: dusk }] : null);
    var list = this.states["todo.shopping_list"];
    var listOn = !!(list && /^\d+$/.test(list.state) && list.state !== "0");
    syncSlot("list", listOn, "", listOn ? ["list ", { b: list.state }] : null);
    var stateKeys = Object.keys(this.states);
    var home = 0;
    var i;
    for (i = 0; i < stateKeys.length; i++) {
      var sk = stateKeys[i];
      if (sk.indexOf("person.") === 0 && this.states[sk].state === "home") home++;
    }
    syncSlot("home", home > 0, "", home > 0 ? [{ b: home }, " home"] : null);
    var lights = this.L.lights;
    var on = 0;
    var ur = 0;
    for (i = 0; i < lights.length; i++) {
      var eid = lights[i].e;
      if (this.unreachable(eid)) ur++;
      else if (this.isOn(eid)) on++;
    }
    syncSlot("lights", true, "", [{ b: on }, "/" + lights.length + " lights"]);
    syncSlot("unreach", ur > 0, "warn", ur > 0 ? [ur + " no link"] : null);
    syncSlot("conn", !!this.connWarn, "warn", this.connWarn ? [this.connLabel == null ? "" : String(this.connLabel)] : null);
    var cursor = chips.firstChild;
    for (i = 0; i < desired.length; i++) {
      var node = desired[i];
      if (cursor === node) {
        cursor = cursor.nextSibling;
      } else {
        chips.insertBefore(node, cursor);
      }
    }
    while (cursor) {
      var next = cursor.nextSibling;
      chips.removeChild(cursor);
      cursor = next;
    }
  }
  setHint(boldText, boldColor, restText) {
    const hint = this.el("#hint");
    hint.textContent = "";
    const b = document.createElement("b");
    b.style.color = boldColor;
    b.textContent = boldText == null ? "" : String(boldText);
    hint.appendChild(b);
    hint.appendChild(document.createTextNode(restText == null ? "" : String(restText)));
  }
  toast(t, bad) {
    const e = this.el("#toast");
    e.textContent = t;
    e.className = "show" + (bad ? " bad" : "");
    clearTimeout(this._toastT);
    this._toastT = setTimeout(() => e.className = bad ? "bad" : "", bad ? 5200 : 2600);
  }
  /* ---------- pointer (screen-space thresholds; world-unit thresholds ate taps) ---------- */
  toWorld(ev) {
    const pt = this.svg.createSVGPoint();
    pt.x = ev.clientX;
    pt.y = ev.clientY;
    const p = pt.matrixTransform(this.svg.getScreenCTM().inverse());
    return { x: p.x, y: p.y };
  }
  pxToUnit() {
    var svg = this.svg;
    if (!svg) return 1;
    var cw = svg.clientWidth;
    var ch = svg.clientHeight;
    if (typeof cw !== "number" || !isFinite(cw) || cw <= 0 ||
        typeof ch !== "number" || !isFinite(ch) || ch <= 0) {
      if (typeof svg.getBoundingClientRect === "function") {
        var rect = svg.getBoundingClientRect();
        if (rect) {
          if (typeof cw !== "number" || !isFinite(cw) || cw <= 0) cw = rect.width;
          if (typeof ch !== "number" || !isFinite(ch) || ch <= 0) ch = rect.height;
        }
      }
    }
    var base = this.BASE;
    var baseW = base && typeof base.w === "number" && isFinite(base.w) && base.w > 0 ? base.w : 1400;
    var baseH = base && typeof base.h === "number" && isFinite(base.h) && base.h > 0 ? base.h : 850;
    var vb = this.VB;
    var vbW = vb && typeof vb.w === "number" && isFinite(vb.w) && vb.w > 0 ? vb.w : baseW;
    var vbH = vb && typeof vb.h === "number" && isFinite(vb.h) && vb.h > 0 ? vb.h : baseH;
    var cwOk = typeof cw === "number" && isFinite(cw) && cw > 0;
    var chOk = typeof ch === "number" && isFinite(ch) && ch > 0;
    var sc;
    if (cwOk && chOk) {
      sc = Math.max(vbW / cw, vbH / ch);
    } else if (cwOk) {
      sc = vbW / cw;
    } else if (chOk) {
      sc = vbH / ch;
    } else {
      return 1;
    }
    if (typeof sc !== "number" || !isFinite(sc) || sc <= 0) return 1;
    return sc;
  }
  nearestVertex(ev, maxPx) {
    var ctm = this.svg && typeof this.svg.getScreenCTM === "function" ? this.svg.getScreenCTM() : null;
    if (!ctm || !ev || !isFinite(ev.clientX) || !isFinite(ev.clientY)) return null;
    var best = null;
    var bestDist = maxPx;
    this.nodes().forEach(function(n) {
      var sx = ctm.a * n.x + ctm.c * n.y + ctm.e;
      var sy = ctm.b * n.x + ctm.d * n.y + ctm.f;
      var dx = ev.clientX - sx;
      var dy = ev.clientY - sy;
      var dist = Math.sqrt(dx * dx + dy * dy);
      if (dist <= bestDist) {
        bestDist = dist;
        best = { node: n, dist: dist };
      }
    });
    return best;
  }
  nearestLampHit(ev) {
    var ctm = this.svg && typeof this.svg.getScreenCTM === "function" ? this.svg.getScreenCTM() : null;
    if (!ctm || !ev || !isFinite(ev.clientX) || !isFinite(ev.clientY)) return null;
    var upp = this.svgUnitPerPx();
    var maxPx = 30 / upp;
    var lights = this.L && this.L.lights ? this.L.lights : [];
    var best = null;
    var bestDist = maxPx;
    var i, l, entry, sx, sy, dx, dy, dist;
    for (i = 0; i < lights.length; i++) {
      l = lights[i];
      entry = this._lampEls ? this._lampEls[l.e] : null;
      if (!entry || !entry.g) continue;
      sx = ctm.a * l.x + ctm.c * l.y + ctm.e;
      sy = ctm.b * l.x + ctm.d * l.y + ctm.f;
      dx = ev.clientX - sx;
      dy = ev.clientY - sy;
      dist = Math.sqrt(dx * dx + dy * dy);
      if (dist <= bestDist) {
        bestDist = dist;
        best = { el: entry.g, light: l, dist: dist };
      }
    }
    return best;
  }
  bindPointer() {
    const svg = this.svg;
    svg.addEventListener("contextmenu", (ev) => {
      const lamp = ev.target.closest("g[data-light]");
      if (!lamp) return;
      ev.preventDefault();
      this.openLightSheet(lamp.dataset.light);
    });
    var svgSelf = this;
    svg.addEventListener("keydown", function(ev) {
      if (svgSelf._destroyed) return;
      var key = ev && typeof ev.key === "string" ? ev.key : "";
      var isActivate = key === "Enter" || key === " " || key === "Spacebar" || (!key && ev && (ev.keyCode === 13 || ev.keyCode === 32));
      if (!isActivate) return;
      var target = ev && ev.target ? ev.target : null;
      var lamp = target && target.closest ? target.closest("g.lamp[data-light]") : null;
      if (lamp) {
        if (ev.preventDefault) ev.preventDefault();
        var lid = lamp.getAttribute ? lamp.getAttribute("data-light") : (lamp.dataset ? lamp.dataset.light : null);
        if (lid) svgSelf.openLightSheet(lid);
        return;
      }
      var room = target && target.closest ? target.closest("polygon.room[data-room]") : null;
      if (room) {
        if (ev.preventDefault) ev.preventDefault();
        var rid = room.getAttribute ? room.getAttribute("data-room") : (room.dataset ? room.dataset.room : null);
        if (!rid) return;
        if (svgSelf.EDIT) {
          svgSelf.selected = rid;
          svgSelf.paint();
          var nextRoom = svgSelf._roomEls && svgSelf._roomEls[rid] ? svgSelf._roomEls[rid].poly : null;
          svgSelf._focusEl(nextRoom);
        } else {
          svgSelf.openRoomSheet(rid);
        }
      }
    });
    svg.addEventListener("pointerdown", (ev) => {
      if (ev.button === 2) return;
      var vtxEl = this.EDIT && ev.target && ev.target.closest ? ev.target.closest(".vtx-group, rect.vtx, .vtx-hit") : null;
      var directVtx = this.EDIT && ev.target && ev.target.closest ? ev.target.closest("rect.vtx") : null;
      var lamp = ev.target && ev.target.closest ? ev.target.closest("g[data-light]") : null;
      var chosenNode = null;
      if (this.EDIT && (vtxEl || lamp)) {
        var upp = this.svgUnitPerPx();
        var hitHalfPx = Math.max(18, Math.max(12, 10 * upp) / (2 * upp));
        var touchRadiusPx = hitHalfPx * Math.SQRT2;
        var vtxHit = this.nearestVertex(ev, touchRadiusPx);
        if (vtxEl) {
          var vtxKey = vtxEl.getAttribute ? vtxEl.getAttribute("data-node") : (vtxEl.dataset ? vtxEl.dataset.node : null);
          var fallbackNode = vtxKey ? this.nodes().get(vtxKey) : null;
          if (!directVtx) {
            var lampHit = this.nearestLampHit(ev);
            if (lampHit && (!vtxHit || lampHit.dist <= vtxHit.dist)) {
              lamp = lampHit.el;
            } else {
              chosenNode = vtxHit ? vtxHit.node : fallbackNode;
            }
          } else {
            chosenNode = vtxHit ? vtxHit.node : fallbackNode;
          }
        } else if (lamp && vtxHit) {
          var ctm = this.svg && typeof this.svg.getScreenCTM === "function" ? this.svg.getScreenCTM() : null;
          var lampId = lamp.getAttribute ? lamp.getAttribute("data-light") : (lamp.dataset ? lamp.dataset.light : null);
          var lampObj = null;
          var li;
          if (lampId && this.L && this.L.lights) {
            for (li = 0; li < this.L.lights.length; li++) {
              if (this.L.lights[li].e === lampId) {
                lampObj = this.L.lights[li];
                break;
              }
            }
          }
          if (ctm && lampObj && isFinite(ev.clientX) && isFinite(ev.clientY)) {
            var lsx = ctm.a * lampObj.x + ctm.c * lampObj.y + ctm.e;
            var lsy = ctm.b * lampObj.x + ctm.d * lampObj.y + ctm.f;
            var lampDist = Math.sqrt((ev.clientX - lsx) * (ev.clientX - lsx) + (ev.clientY - lsy) * (ev.clientY - lsy));
            if (vtxHit.dist < lampDist) {
              chosenNode = vtxHit.node;
            }
          }
        }
      }
      if (chosenNode) {
        var refs = [];
        if (chosenNode.refs) {
          for (var ri = 0; ri < chosenNode.refs.length; ri++) {
            refs.push({ room: chosenNode.refs[ri].room, i: chosenNode.refs[ri].i });
          }
        }
        this.act = {
          kind: "vtx",
          pointerId: ev.pointerId,
          refs: refs,
          sx: ev.clientX,
          sy: ev.clientY,
          armed: false,
          moved: false
        };
        this.cap(svg, ev);
        return;
      }
      const room = ev.target.closest("polygon.room");
      this.act = {
        kind: lamp ? "lamp" : room ? "room" : "bg",
        pointerId: ev.pointerId,
        e: lamp ? lamp.dataset.light : null,
        room: room ? room.dataset.room : null,
        sx: ev.clientX,
        sy: ev.clientY,
        t0: Date.now(),
        armed: false,
        moved: false
      };
      if (lamp) {
        lamp.classList.add("press");
        this.act.b0 = this.isOn(this.act.e) ? (this.brightness(this.act.e) || 100) : 0;
        if (ev.pointerType !== "mouse") this.act.hold = setTimeout(() => {
          if (this.act && !this.act.moved) {
            const e = this.act.e;
            this.act = null;
            this.openLightSheet(e);
          }
        }, 480);
      }
      this.cap(svg, ev);
    });
    svg.addEventListener("pointermove", (ev) => {
      const a = this.act;
      if (!a || ev.pointerId !== a.pointerId) return;
      const dx = ev.clientX - a.sx, dy = ev.clientY - a.sy;
      if (!a.armed) {
        if (Math.hypot(dx, dy) < 8) return;
        a.armed = true;
        a.moved = true;
        if (a.hold) {
          clearTimeout(a.hold);
          a.hold = null;
        }
        if (a.kind === "vtx") {
        } else if (a.kind === "lamp" && this.EDIT) a.mode = "move";
        else if (a.kind === "lamp" && Math.abs(dy) > Math.abs(dx) && this.live(a.e) && !this.unreachable(a.e) && this.canDim(a.e)) {
          a.mode = "bright";
          this.startRing(a.e, a.b0);
        } else a.mode = "pan";
        a.vx = this.VB.x;
        a.vy = this.VB.y;
      }
      if (a.kind === "vtx") {
        if (!this.EDIT || this._destroyed) {
          cancel();
          return;
        }
        this.dragVertex(a, this.toWorld(ev));
        return;
      }
      if (a.mode === "move") {
        if (!this.EDIT || this._destroyed) {
          cancel();
          return;
        }
        const l = this.L.lights.find((x) => x.e === a.e);
        if (!l) return;
        const w = this.toWorld(ev), g = this.grid();
        if (!a.pushed) {
          this.pushUndo();
          a.pushed = true;
        }
        l.x = Math.round(w.x / g) * g;
        l.y = Math.round(w.y / g) * g;
        this.paintLamps();
        const r = this.roomAt(l.x, l.y);
        this.setHint(this.nameFor(a.e), P.ui, ` ${l.x}, ${l.y} \xB7 ` + (r ? r.name : "outside every room \u2014 will show as unplaced"));
        return;
      }
      if (a.mode === "bright") {
        const pct = Math.max(0, Math.min(100, Math.round(a.b0 - dy * 0.28 * this.pxToUnit())));
        this.setRing(a.e, pct);
      } else if (a.mode === "pan") {
        const sc = this.pxToUnit();
        this.VB.x = a.vx - dx * sc;
        this.VB.y = a.vy - dy * sc;
        this.applyVB();
      }
    });
    var self = this;
    var clearPress = function() {
      if (self._destroyed || !self.wrap) return;
      var pressed = self.wrap.querySelectorAll("g.lamp.press");
      for (var i = 0; i < pressed.length; i++) {
        pressed[i].classList.remove("press");
      }
    };
    var releaseCapture = function(pointerId) {
      if (pointerId == null || typeof svg.releasePointerCapture !== "function") return;
      try {
        if (typeof svg.hasPointerCapture !== "function" || svg.hasPointerCapture(pointerId)) {
          svg.releasePointerCapture(pointerId);
        }
      } catch (e) {
      }
    };
    var finish = function(ev) {
      var a = self.act;
      if (!a) {
        clearPress();
        return;
      }
      if (ev && ev.pointerId !== a.pointerId) return;
      self.act = null;
      clearPress();
      if (a.hold) clearTimeout(a.hold);
      releaseCapture(a.pointerId);
      if (a.kind === "vtx") {
        if (!self._destroyed) {
          if (self.gGuides) self.gGuides.innerHTML = "";
          var vtxHint = self.el("#hint");
          if (vtxHint) vtxHint.textContent = self.EDIT ? HINT_EDIT : HINT_LIVE;
          if (a.pushed && self.EDIT) {
            self.save();
            self.paint();
          }
        }
        return;
      }
      if (a.mode === "bright") {
        if (!self._destroyed) {
          self.endRing(a.e);
        } else {
          self.ringOn = false;
          self.ringPct = null;
        }
        return;
      }
      if (a.mode === "move") {
        if (!self._destroyed) {
          var moveHint = self.el("#hint");
          if (moveHint) moveHint.textContent = self.EDIT ? HINT_EDIT : HINT_LIVE;
          if (a.pushed && self.EDIT) {
            self.save();
            self.paint();
          }
        }
        return;
      }
      if (self._destroyed) return;
      if (a.moved) return;
      if (Date.now() - a.t0 > 700) return;
      if (a.kind === "lamp") {
        if (self.EDIT) self.openLightSheet(a.e);
        else self.toggle(a.e);
      } else if (a.kind === "room") {
        if (self.EDIT) {
          self.selected = a.room;
          self.paint();
        } else self.openRoomSheet(a.room);
      } else if (!self.EDIT) self.closeSheet();
      else {
        self.selected = null;
        self.paint();
      }
    };
    var cancel = function(ev) {
      var a = self.act;
      if (!a) {
        clearPress();
        return;
      }
      if (ev && ev.pointerId !== a.pointerId) return;
      self.act = null;
      if (a.hold) clearTimeout(a.hold);
      clearPress();
      releaseCapture(a.pointerId);
      if (a.mode === "bright") {
        if (!self._destroyed) {
          self.cancelRing();
        } else {
          self.ringOn = false;
          self.ringPct = null;
        }
        return;
      }
      if (a.kind === "vtx") {
        if (!self._destroyed && self.gGuides) {
          self.gGuides.innerHTML = "";
        }
      }
      if (a.pushed) {
        if (self.undoStack.length) {
          self.L = JSON.parse(self.undoStack.pop());
        }
        if (!self._destroyed) {
          var bUndo = self.el("#bUndo");
          if (bUndo) {
            if (!self.undoStack.length || !self.EDIT) bUndo.classList.add("hide");
            else bUndo.classList.remove("hide");
          }
          self.paint();
        }
      }
      if (a.kind === "vtx" || a.mode === "move") {
        if (!self._destroyed) {
          var hint = self.el("#hint");
          if (hint) hint.textContent = self.EDIT ? HINT_EDIT : HINT_LIVE;
        }
      }
    };
    this._cancelCanvasDrag = cancel;
    svg.addEventListener("pointerup", finish);
    svg.addEventListener("pointercancel", cancel);
    svg.addEventListener("wheel", (ev) => {
      ev.preventDefault();
      if (!Number.isFinite(ev.deltaY) || ev.deltaY === 0) return;
      const prevW = this.VB.w;
      if (!Number.isFinite(prevW) || prevW <= 0) return;
      const k = ev.deltaY > 0 ? 1.12 : 0.89;
      const nextW = Math.max(320, Math.min(3200, prevW * k));
      if (nextW === prevW) return;
      const scale = nextW / prevW;
      const w = this.toWorld(ev);
      this.VB.w = nextW;
      this.VB.h = nextW * this.BASE.h / this.BASE.w;
      this.VB.x = w.x - (w.x - this.VB.x) * scale;
      this.VB.y = w.y - (w.y - this.VB.y) * scale;
      this.applyVB();
    }, { passive: false });
    svg.addEventListener("dblclick", () => this.homeVB());
  }
  cap(node, ev) {
    try {
      node.setPointerCapture(ev.pointerId);
    } catch (e) {
    }
  }
  clampVB() {
    var base = this.BASE || { x: -25, y: -25, w: 1400, h: 850 };
    var bw = typeof base.w === "number" && isFinite(base.w) && base.w > 0 ? base.w : 1400;
    var bh = typeof base.h === "number" && isFinite(base.h) && base.h > 0 ? base.h : 850;
    var bx = typeof base.x === "number" && isFinite(base.x) ? base.x : -25;
    var by = typeof base.y === "number" && isFinite(base.y) ? base.y : -25;
    if (!this.VB) {
      this.VB = { x: bx, y: by, w: bw, h: bh };
    }
    if (typeof this.VB.w !== "number" || !isFinite(this.VB.w) || this.VB.w <= 0) {
      this.VB.w = bw;
    }
    if (typeof this.VB.h !== "number" || !isFinite(this.VB.h) || this.VB.h <= 0) {
      this.VB.h = this.VB.w * bh / bw;
    }
    if (typeof this.VB.x !== "number" || !isFinite(this.VB.x)) {
      this.VB.x = bx;
    }
    if (typeof this.VB.y !== "number" || !isFinite(this.VB.y)) {
      this.VB.y = by;
    }
    var marginX = Math.min(200, bw * 0.25);
    var marginY = Math.min(150, bh * 0.25);
    var minX = bx + marginX - this.VB.w;
    var maxX = bx + bw - marginX;
    var minY = by + marginY - this.VB.h;
    var maxY = by + bh - marginY;
    if (minX > maxX) {
      this.VB.x = bx + (bw - this.VB.w) * 0.5;
    } else if (this.VB.x < minX) {
      this.VB.x = minX;
    } else if (this.VB.x > maxX) {
      this.VB.x = maxX;
    }
    if (minY > maxY) {
      this.VB.y = by + (bh - this.VB.h) * 0.5;
    } else if (this.VB.y < minY) {
      this.VB.y = minY;
    } else if (this.VB.y > maxY) {
      this.VB.y = maxY;
    }
  }
  applyVB() {
    this.clampVB();
    this.svg.setAttribute("viewBox", this.VB.x + " " + this.VB.y + " " + this.VB.w + " " + this.VB.h);
    if (this.EDIT) {
      this.syncEditVertexScale();
    }
  }
  homeVB() {
    this.VB = Object.assign({}, this.BASE);
    this.applyVB();
  }
  /* One handle per corner coordinate. Dragging it moves every room that owns that corner,
     keeps each room's walls parallel and its corners at 90°, and refuses to let a room
     flip inside out. Per-vertex handles (v2) stacked four invisible targets on one pixel
     and the winner was whichever room was drawn last — that is what looked like random snapping. */
  dragVertex(a, w) {
    if (!a.refs || !a.refs.length) return;
    var g = this.grid(), tol = g * 0.5;
    var touched = {};
    var i, j, k;
    for (i = 0; i < a.refs.length; i++) {
      touched[a.refs[i].room] = true;
    }
    var x = Math.round(w.x / g) * g, y = Math.round(w.y / g) * g;
    var guides = [];
    var bx = null, by = null;
    for (i = 0; i < this.L.rooms.length; i++) {
      var o = this.L.rooms[i];
      if (touched[o.id]) continue;
      for (j = 0; j < o.p.length; j++) {
        var pt = o.p[j];
        if (bx === null || Math.abs(pt[0] - w.x) < Math.abs(bx - w.x)) bx = pt[0];
        if (by === null || Math.abs(pt[1] - w.y) < Math.abs(by - w.y)) by = pt[1];
      }
    }
    if (bx !== null && Math.abs(bx - w.x) < tol) {
      x = bx;
      guides.push([bx, -100, bx, 940]);
    }
    if (by !== null && Math.abs(by - w.y) < tol) {
      y = by;
      guides.push([-100, by, 1400, by]);
    }
    var lim = this.refLimits(a.refs, touched, g);
    x = Math.max(lim.x0, Math.min(lim.x1, x));
    y = Math.max(lim.y0, Math.min(lim.y1, y));
    var anyRect = false;
    var changed = false;
    var candByRoom = {};
    var candList = [];
    for (i = 0; i < a.refs.length; i++) {
      var ref = a.refs[i];
      var room = null;
      for (j = 0; j < this.L.rooms.length; j++) {
        if (this.L.rooms[j].id === ref.room) {
          room = this.L.rooms[j];
          break;
        }
      }
      if (!room || !room.p || !room.p[ref.i]) continue;
      var entry = candByRoom[room.id];
      if (!entry) {
        var cloned = [];
        for (j = 0; j < room.p.length; j++) {
          cloned.push([room.p[j][0], room.p[j][1]]);
        }
        entry = { room: room, cand: cloned, wasRect: this.isRect(room.p) };
        candByRoom[room.id] = entry;
        candList.push(entry);
      }
      var wasRect = entry.wasRect;
      var old = [entry.cand[ref.i][0], entry.cand[ref.i][1]];
      anyRect = anyRect || wasRect;
      entry.cand[ref.i] = [x, y];
      if (wasRect) {
        for (j = 0; j < entry.cand.length; j++) {
          if (j === ref.i) continue;
          var p = entry.cand[j];
          var np = [p[0], p[1]];
          if (Math.abs(p[0] - old[0]) < 1) np[0] = x;
          if (Math.abs(p[1] - old[1]) < 1) np[1] = y;
          entry.cand[j] = np;
        }
      }
    }
    for (i = 0; i < candList.length; i++) {
      var cEntry = candList[i];
      if (!isValidCandidatePolygon(cEntry.room.p, cEntry.cand)) return;
      for (k = 0; k < cEntry.cand.length; k++) {
        if (cEntry.cand[k][0] !== cEntry.room.p[k][0] || cEntry.cand[k][1] !== cEntry.room.p[k][1]) {
          changed = true;
          break;
        }
      }
    }
    if (!changed) return;
    if (!a.pushed) {
      this.pushUndo();
      a.pushed = true;
    }
    for (i = 0; i < candList.length; i++) {
      candList[i].room.p = candList[i].cand;
    }
    var gg = this.gGuides;
    gg.innerHTML = "";
    for (i = 0; i < guides.length; i++) {
      var v = guides[i];
      gg.appendChild(this.el0("line", { x1: v[0], y1: v[1], x2: v[2], y2: v[3], class: "guide" }));
    }
    var ct = this.el0("text", { x: x, y: y - 14, class: "coord", "text-anchor": "middle" });
    ct.textContent = x + ", " + y;
    gg.appendChild(ct);
    this.paint();
    this.setHint(x + ", " + y, P.ui, " \xB7 grid " + g + " \xB7 " + (a.refs.length > 1 ? a.refs.length + " rooms share this corner" : "1 room") + (anyRect ? " \xB7 rectangle locked" : " \xB7 freeform"));
  }
  refLimits(refs, touched, g) {
    var x0 = -100, x1 = 1400, y0 = -100, y1 = 940;
    var curX = null, curY = null;
    var i, j, k;
    for (i = 0; i < this.L.rooms.length; i++) {
      var r = this.L.rooms[i];
      var isTouched = touched && (typeof touched.has === "function" ? touched.has(r.id) : !!touched[r.id]);
      if (!isTouched) continue;
      for (j = 0; j < refs.length; j++) {
        var ref = refs[j];
        if (ref.room !== r.id) continue;
        var p = r.p[ref.i];
        if (!p) continue;
        if (curX === null) curX = p[0];
        if (curY === null) curY = p[1];
        var maxLowerX = null, minHigherX = null;
        var maxLowerY = null, minHigherY = null;
        for (k = 0; k < r.p.length; k++) {
          if (k === ref.i) continue;
          var qx = r.p[k][0];
          var qy = r.p[k][1];
          if (qx < p[0] - 1) {
            if (maxLowerX === null || qx > maxLowerX) maxLowerX = qx;
          } else if (qx > p[0] + 1) {
            if (minHigherX === null || qx < minHigherX) minHigherX = qx;
          }
          if (qy < p[1] - 1) {
            if (maxLowerY === null || qy > maxLowerY) maxLowerY = qy;
          } else if (qy > p[1] + 1) {
            if (minHigherY === null || qy < minHigherY) minHigherY = qy;
          }
        }
        if (maxLowerX !== null) x0 = Math.max(x0, maxLowerX + g);
        if (minHigherX !== null) x1 = Math.min(x1, minHigherX - g);
        if (maxLowerY !== null) y0 = Math.max(y0, maxLowerY + g);
        if (minHigherY !== null) y1 = Math.min(y1, minHigherY - g);
      }
    }
    if (x0 > x1 && curX !== null) {
      x0 = curX;
      x1 = curX;
    }
    if (y0 > y1 && curY !== null) {
      y0 = curY;
      y1 = curY;
    }
    return { x0: x0, x1: x1, y0: y0, y1: y1 };
  }
  /* ---------- brightness ring ---------- */
  startRing(e) {
    this.ringOn = true;
  }
  setRing(e, pct) {
    var lights = this.L && this.L.lights ? this.L.lights : [];
    var l = null;
    for (var i = 0; i < lights.length; i++) {
      if (lights[i] && lights[i].e === e) {
        l = lights[i];
        break;
      }
    }
    if (!l) {
      this.cancelRing();
      return;
    }
    this.ringPct = pct;
    var g = this.gLamps.querySelector('[data-light="' + window.CSS.escape(e) + '"]');
    if (!g) return;
    var arc = g.querySelector(".dragarc");
    if (!arc) {
      arc = this.el0("circle", { class: "dragarc arc", cx: l.x, cy: l.y, r: 26 });
      g.appendChild(arc);
    }
    var C = 2 * Math.PI * 26;
    arc.setAttribute("stroke-dasharray", (pct / 100 * C).toFixed(1) + " " + C.toFixed(1));
    arc.setAttribute("transform", "rotate(-90 " + l.x + " " + l.y + ")");
    this.setHint(this.nameFor(e) + " " + pct + "%", P.lamp, " \xB7 release to apply");
  }
  clearRing() {
    this.ringOn = false;
    this.ringPct = null;
    var dragArcs = this.gLamps.querySelectorAll(".dragarc");
    for (var i = 0; i < dragArcs.length; i++) {
      if (dragArcs[i].parentNode) dragArcs[i].parentNode.removeChild(dragArcs[i]);
    }
    this.paintLamps();
    var hint = this.el("#hint");
    if (hint) hint.textContent = this.EDIT ? HINT_EDIT : HINT_LIVE;
  }
  cancelRing() {
    this.clearRing();
  }
  endRing(e) {
    var pct = this.ringPct;
    this.clearRing();
    if (pct == null || this.unreachable(e)) return;
    if (pct <= 0) this.call("turn_off", { entity_id: e });
    else this.turnOn(e, pct);
  }
  /* ---------- sheets ---------- */
  _isFocusableControl(el) {
    if (!el || typeof el.focus !== "function") return false;
    var connected = typeof el.isConnected === "boolean"
      ? el.isConnected
      : (typeof document !== "undefined" && document.body && document.body.contains ? document.body.contains(el) : true);
    if (!connected) return false;
    if (el.disabled) return false;
    if (el.getAttribute && el.getAttribute("aria-disabled") === "true") return false;
    if (el.classList && (el.classList.contains("hide") || el.classList.contains("is-disabled"))) return false;
    if (el.getAttribute && el.getAttribute("tabindex") === "-1") return false;
    return true;
  }
  _focusEl(el) {
    if (!this._isFocusableControl(el)) return false;
    try {
      el.focus({ preventScroll: true });
    } catch (err) {
      try {
        el.focus();
      } catch (err2) {
        return false;
      }
    }
    return typeof document === "undefined" || document.activeElement === el;
  }
  _getSheetFocusables(s) {
    var out = [];
    if (!s || !s.querySelectorAll) return out;
    var nodes = s.querySelectorAll(".bar, button, .swatch, .achip, input, select, textarea, [tabindex]");
    var i;
    for (i = 0; i < nodes.length; i++) {
      var node = nodes[i];
      if (!node) continue;
      if (node.tagName === "INPUT" && String(node.type || "").toLowerCase() === "hidden") continue;
      var ti = node.getAttribute ? node.getAttribute("tabindex") : null;
      if (ti !== null && ti !== "" && parseInt(ti, 10) < 0) continue;
      if (this._isFocusableControl(node)) out.push(node);
    }
    return out;
  }
  _focusFirstInSheet(s) {
    var nodes = this._getSheetFocusables(s);
    var i;
    for (i = 0; i < nodes.length; i++) {
      if (this._focusEl(nodes[i])) return true;
    }
    if (s && typeof s.focus === "function") {
      try {
        s.focus({ preventScroll: true });
      } catch (err) {
        try {
          s.focus();
        } catch (err2) {
          return false;
        }
      }
      return typeof document === "undefined" || document.activeElement === s;
    }
    return false;
  }
  _trapSheetTab(ev, s) {
    if (!s || !s.classList || !s.classList.contains("show")) return false;
    if (ev && ev.preventDefault) ev.preventDefault();
    var list = this._getSheetFocusables(s);
    if (!list.length) {
      if (typeof s.focus === "function") {
        try {
          s.focus({ preventScroll: true });
        } catch (err) {
          try {
            s.focus();
          } catch (err2) {}
        }
      }
      return true;
    }
    var cur = typeof document !== "undefined" ? document.activeElement : null;
    var idx = -1;
    var i;
    for (i = 0; i < list.length; i++) {
      if (list[i] === cur) {
        idx = i;
        break;
      }
    }
    var shift = !!(ev && ev.shiftKey);
    var nextIdx;
    if (idx === -1) {
      nextIdx = shift ? (list.length - 1) : 0;
    } else if (shift) {
      nextIdx = idx <= 0 ? (list.length - 1) : (idx - 1);
    } else {
      nextIdx = idx >= list.length - 1 ? 0 : (idx + 1);
    }
    this._focusEl(list[nextIdx]);
    return true;
  }
  _recordSheetOpener(s) {
    if (typeof document === "undefined") return;
    var active = document.activeElement;
    if (s && s.contains && active && s.contains(active)) return;
    if (active && active !== document.body && active !== document.documentElement) {
      this._sheetOpener = active;
    } else {
      this._sheetOpener = null;
    }
  }
  resolveSheetMode(kVal, col, seed) {
    if (kVal && !seed) return "kelvin";
    if (col && seed) return "hs";
    if (kVal) return "kelvin";
    return null;
  }
  syncLightSheetDisabled(e) {
    var s = this.el ? this.el("#sheet") : null;
    if (!s || !s.querySelectorAll) return;
    var ur = this.unreachable(e);
    if (ur) this._draggingBar = null;
    var btns = s.querySelectorAll("[data-act]");
    var i;
    for (i = 0; i < btns.length; i++) {
      var btn = btns[i];
      var isClose = btn.dataset && btn.dataset.act === "close";
      if (isClose) {
        btn.disabled = false;
        btn.removeAttribute("aria-disabled");
        if (btn.classList) btn.classList.remove("is-disabled");
      } else {
        btn.disabled = ur;
        if (ur) {
          btn.setAttribute("aria-disabled", "true");
          if (btn.classList) btn.classList.add("is-disabled");
        } else {
          btn.removeAttribute("aria-disabled");
          if (btn.classList) btn.classList.remove("is-disabled");
        }
      }
    }
    var controls = s.querySelectorAll(".bar, .swatch, .achip");
    for (i = 0; i < controls.length; i++) {
      var ctrl = controls[i];
      var isStop = ctrl.classList && ctrl.classList.contains("achip") && ctrl.dataset && ctrl.dataset.anim === "stop";
      if (ur && !isStop) {
        ctrl.setAttribute("aria-disabled", "true");
        if (ctrl.classList) ctrl.classList.add("is-disabled");
      } else {
        ctrl.removeAttribute("aria-disabled");
        if (ctrl.classList) ctrl.classList.remove("is-disabled");
      }
    }
  }
  openLightSheet(e) {
    var s = this.el("#sheet");
    this._recordSheetOpener(s);
    this.sheetRoom = null;
    this._draggingBar = null;
    this.sheetE = e;
    this.sheetK = this.canTemp(e) ? this.kelvin(e) : null;
    var seed = this.hsOf(e);
    this.sheetH = seed ? seed[0] : 200;
    this.sheetS = seed ? seed[1] : 0;
    var self = this;
    var dim = this.canDim(e);
    var ur = this.unreachable(e), lit = this.isLit(e), b = this.brightness(e) || 100;
    var status = ur ? "no link" : lit ? (dim ? "on " + b + "%" : "on") : "off";
    var col = this.canColor(e);
    this.sheetMode = this.resolveSheetMode(this.sheetK, col, seed);
    var kPct = this.sheetK ? Math.max(0, Math.min(100, (this.sheetK - 2e3) / 4535 * 100)) : 60;
    var barBHtml = dim ? `<div class="bar" id="barB" tabindex="0"><div class="cap">Brightness</div><div class="fill" style="width:${lit ? b : 0}%"></div><div class="pct">${lit ? b + "%" : "\u2014"}</div></div>` : "";
    var pctBtnsHtml = dim ? `<button data-act="25">25%</button><button data-act="50">50%</button><button data-act="100">100%</button>` : "";
    s.innerHTML = `<div class="hd"><b id="sheetTitle">${escHtml(this.nameFor(e))}</b><span>${escHtml(this.roomFor(e) ? this.roomFor(e).name : "unplaced")} \xB7 ${status}</span></div>
      ${barBHtml}
      ${this.canTemp(e) ? `<div class="bar" id="barK" style="min-height:2.875rem;margin-top:10px" tabindex="0"><div class="cap">Warm \u21C4 Cool</div><div class="fill" style="width:${kPct}%;background:linear-gradient(90deg,#FF9D4A,#E6F0FF)"></div><div class="pct" style="font-size:0.9375rem">${this.sheetK ? this.sheetK + "K" : "\u2014"}</div></div>` : ""}
      ${col ? `<div class="bar hue" id="barH" style="min-height:3.375rem;margin-top:10px" tabindex="0"><div class="bg"></div><div class="cap">Hue</div><div class="thumb" style="left:${(this.sheetH / 3.6).toFixed(2)}%"></div><div class="pct" style="font-size:0.9375rem">${Math.round(this.sheetH)}\xB0</div></div>
      <div class="bar sat" id="barS" style="min-height:2.875rem;margin-top:8px" tabindex="0"><div class="bg" style="background:linear-gradient(90deg,#FFFFFF,${hsHex(this.sheetH, 100, 100)})"></div><div class="cap">Saturation</div><div class="thumb" style="left:${this.sheetS.toFixed(1)}%"></div><div class="pct" style="font-size:0.9375rem">${Math.round(this.sheetS)}%</div></div>
      <div class="swatches">${SWATCHES.map((w) => `<div class="swatch${w.s ? "" : " w"}" tabindex="0" data-hue="${w.h}" data-sat="${w.s}" style="background:${w.s ? hsHex(w.h, w.s, 100) : "transparent"}">${w.n}</div>`).join("")}</div>` : ""}
      <div class="row">
        <button data-act="on">On</button><button data-act="off">Off</button>
        ${pctBtnsHtml}
        <button data-act="close">Close</button></div>
      ${this.animSectionHtml(e)}`;
    s.setAttribute("aria-labelledby", "sheetTitle");
    s.setAttribute("aria-hidden", "false");
    s.classList.add("show");
    if (dim) {
      this.bindBar("#barB", lit ? b : 0, function(v) {
        if (self.unreachable(e)) return;
        if (v <= 0) self.call("turn_off", { entity_id: e });
        else {
          var kv = self.sheetMode === "kelvin" ? self.sheetK : null;
          var cv = self.sheetMode === "hs" && col ? [self.sheetH, self.sheetS] : null;
          self.turnOn(e, v, kv, cv);
        }
      });
    }
    if (this.canTemp(e)) this.bindBar("#barK", kPct, function(v) {
      if (self.unreachable(e)) return;
      self.sheetK = Math.round(2e3 + 4535 * v / 100);
      self.sheetS = 0;
      self.sheetMode = "kelvin";
      if (self.isLit(e)) self.call("turn_on", { entity_id: e, kelvin: self.sheetK });
    });
    if (col) {
      this.bindBar("#barH", this.sheetH / 3.6, function(v) {
        if (self.unreachable(e)) return;
        self.pickHs(e, v * 3.6, self.sheetS);
      }, null, function(v) { return Math.round(v * 3.6) + "\xB0"; });
      this.bindBar("#barS", this.sheetS, function(v) {
        if (self.unreachable(e)) return;
        self.pickHs(e, self.sheetH, v);
      }, null, function(v) { return Math.round(v) + "%"; });
      var swatches = s.querySelectorAll(".swatch");
      for (var si = 0; si < swatches.length; si++) {
        (function(w) {
          var activateSwatch = function() {
            if (!s.classList.contains("show") || self.unreachable(e) || w.getAttribute("aria-disabled") === "true") return;
            self.pickHs(e, +w.dataset.hue, +w.dataset.sat);
          };
          w.onclick = activateSwatch;
          w.onkeydown = function(ev) {
            var key = ev && typeof ev.key === "string" ? ev.key : "";
            var isActivate = key === "Enter" || key === " " || key === "Spacebar" || (!key && ev && (ev.keyCode === 13 || ev.keyCode === 32));
            if (!isActivate) return;
            if (ev.preventDefault) ev.preventDefault();
            activateSwatch();
          };
        })(swatches[si]);
      }
      this.paintHs();
    }
    this.bindSheetButtons("light", e);
    var chips = s.querySelectorAll(".achip");
    for (var ci = 0; ci < chips.length; ci++) {
      (function(c) {
        var activateChip = function() {
          if (!s.classList.contains("show")) return;
          var id = c.dataset.anim;
          if (id === "stop") {
            var wasFocused = typeof document !== "undefined" && document.activeElement === c;
            self.stopAnim(e, self.nameFor(e) + " \xB7 animation stopped");
            if (wasFocused && c.classList && c.classList.contains("hide")) {
              self._focusFirstInSheet(s);
            }
          } else {
            if (self.unreachable(e) || c.getAttribute("aria-disabled") === "true") return;
            self.startAnim(e, id);
          }
        };
        c.onclick = activateChip;
        c.onkeydown = function(ev) {
          var key = ev && typeof ev.key === "string" ? ev.key : "";
          var isActivate = key === "Enter" || key === " " || key === "Spacebar" || (!key && ev && (ev.keyCode === 13 || ev.keyCode === 32));
          if (!isActivate) return;
          if (ev.preventDefault) ev.preventDefault();
          activateChip();
        };
      })(chips[ci]);
    }
    this.syncLightSheetDisabled(e);
    this.paintLamps();
    this._focusFirstInSheet(s);
  }
  openRoomSheet(roomId) {
    var self = this;
    var r = null;
    var ri;
    for (ri = 0; ri < this.L.rooms.length; ri++) {
      if (this.L.rooms[ri] && this.L.rooms[ri].id === roomId) {
        r = this.L.rooms[ri];
        break;
      }
    }
    if (!r) return;
    this.sheetE = null;
    this.sheetMode = null;
    this._draggingBar = null;
    this.sheetRoom = roomId;
    var ls = this.roomLights(roomId);
    var stats = this.roomBrightnessStats(ls);
    var hasDim = !ls.length || stats.dimCount > 0;
    var avg = stats.dimAvg;
    var s = this.el("#sheet");
    this._recordSheetOpener(s);
    var barRHtml = hasDim
      ? '<div class="bar" id="barR" tabindex="0"><div class="cap">All lamps to level</div><div class="fill" style="width:' + avg + '%"></div><div class="pct" id="pR">' + (avg ? avg + "%" : "\u2014") + "</div></div>"
      : "";
    var pctBtnsHtml = hasDim
      ? '<button data-act="25">25%</button><button data-act="50">50%</button><button data-act="100">100%</button>'
      : "";
    var names = [];
    var ni;
    for (ni = 0; ni < ls.length; ni++) {
      names.push(escHtml(this.nameFor(ls[ni].e)));
    }
    var footerTxt = names.length ? names.join(" \xB7 ") : "no lamps placed here yet";
    s.innerHTML = '<div class="hd"><b id="sheetTitle">' + escHtml(r.name) + "</b><span>" + stats.litCount + "/" + ls.length + " on</span></div>" +
      barRHtml +
      '<div class="row">' +
        '<button data-act="on">All on</button><button data-act="off">All off</button>' +
        pctBtnsHtml +
        '<button data-act="close">Close</button></div>' +
      '<div class="sheet-lamps">' +
        footerTxt + "</div>";
    s.setAttribute("aria-labelledby", "sheetTitle");
    s.setAttribute("aria-hidden", "false");
    s.classList.add("show");
    if (hasDim) {
      this.bindBar(
        "#barR",
        avg,
        function(v) {
          var p = self.el("#pR");
          if (p) p.textContent = v + "%";
        },
        function(v) {
          self.roomAction(roomId, v <= 0 ? "off" : "on", v);
        }
      );
    }
    this.bindSheetButtons("room", roomId);
    this.paintLamps();
    this._focusFirstInSheet(s);
  }
  bindSheetButtons(kind, id) {
    var self = this;
    var sheet = this.el("#sheet");
    if (!sheet) return;
    var btns = sheet.querySelectorAll("[data-act]");
    for (var i = 0; i < btns.length; i++) {
      (function(b) {
        b.disabled = false;
        b.removeAttribute("tabindex");
        b.onclick = function() {
          var a = b.dataset.act;
          if (a === "close") return self.closeSheet(true);
          var s = self.el("#sheet");
          if (!s || !s.classList.contains("show")) return;
          if (kind === "light") {
            if (b.disabled || b.getAttribute("aria-disabled") === "true" || self.unreachable(id)) return;
            var kv = self.sheetMode === "kelvin" ? self.sheetK : null;
            var col = self.sheetMode === "hs" && self.canColor(id) ? [self.sheetH, self.sheetS] : null;
            if (a === "off") self.call("turn_off", { entity_id: id });
            else self.turnOn(id, a === "on" ? self.brightness(id) || 100 : +a, kv, col);
          } else {
            if (a === "off") self.roomAction(id, "off");
            else {
              var pct = a === "on" ? 100 : +a;
              self.roomAction(id, "on", Number.isFinite(pct) ? pct : 100);
            }
          }
        };
      })(btns[i]);
    }
  }
  syncSheet() {
    var s = this.el ? this.el("#sheet") : null;
    if (!s || !s.classList || !s.classList.contains("show")) return;
    if (this.sheetE) {
      var e = this.sheetE;
      var lights = this.L && this.L.lights ? this.L.lights : [];
      var hasLight = false;
      var li;
      for (li = 0; li < lights.length; li++) {
        if (lights[li] && lights[li].e === e) {
          hasLight = true;
          break;
        }
      }
      if (!hasLight) {
        this.closeSheet();
        return;
      }
      var dim = this.canDim(e);
      var ur = this.unreachable(e);
      var lit = this.isLit(e);
      var b = this.brightness(e) || 100;
      var status = ur ? "no link" : lit ? (dim ? "on " + b + "%" : "on") : "off";
      var room = this.roomFor(e);
      var hdB = s.querySelector(".hd b");
      if (hdB) hdB.textContent = this.nameFor(e);
      var hdSpan = s.querySelector(".hd span");
      if (hdSpan) hdSpan.textContent = (room ? room.name : "unplaced") + " \xB7 " + status;
      if (this._draggingBar !== "#barB") {
        var barB = s.querySelector("#barB");
        if (barB) {
          var fillB = barB.querySelector(".fill");
          var pctB = barB.querySelector(".pct");
          if (fillB) fillB.style.width = (lit ? b : 0) + "%";
          if (pctB) pctB.textContent = lit ? b + "%" : "\u2014";
        }
      }
      var kVal = this.canTemp(e) ? this.kelvin(e) : null;
      var col = this.canColor(e);
      var seed = this.hsOf(e);
      if (this._draggingBar !== "#barK") {
        this.sheetK = kVal;
        var barK = s.querySelector("#barK");
        if (barK) {
          var kPct = kVal ? Math.max(0, Math.min(100, (kVal - 2e3) / 4535 * 100)) : 60;
          var fillK = barK.querySelector(".fill");
          var pctK = barK.querySelector(".pct");
          if (fillK) fillK.style.width = kPct + "%";
          if (pctK) pctK.textContent = kVal ? kVal + "K" : "\u2014";
        }
      }
      if (this._draggingBar !== "#barK" && this._draggingBar !== "#barH" && this._draggingBar !== "#barS") {
        this.sheetMode = this.resolveSheetMode(kVal, col, seed);
      }
      if (col && this._draggingBar !== "#barH" && this._draggingBar !== "#barS") {
        if (seed) {
          this.sheetH = seed[0];
          this.sheetS = seed[1];
        } else {
          this.sheetH = 200;
          this.sheetS = 0;
        }
        this.paintHs();
      }
      this.refreshAnimChips();
      this.syncLightSheetDisabled(e);
      return;
    }
    if (this.sheetRoom) {
      var rooms = this.L && this.L.rooms ? this.L.rooms : [];
      var r = null;
      var ri;
      for (ri = 0; ri < rooms.length; ri++) {
        if (rooms[ri] && rooms[ri].id === this.sheetRoom) {
          r = rooms[ri];
          break;
        }
      }
      if (!r) {
        this.closeSheet();
        return;
      }
      var ls = this.roomLights(this.sheetRoom);
      var stats = this.roomBrightnessStats(ls);
      var litCount = stats.litCount;
      var avg = stats.dimAvg;
      var rHdB = s.querySelector(".hd b");
      if (rHdB) rHdB.textContent = r.name;
      var rHdSpan = s.querySelector(".hd span");
      if (rHdSpan) rHdSpan.textContent = litCount + "/" + ls.length + " on";
      if (this._draggingBar !== "#barR") {
        var barR = s.querySelector("#barR");
        if (barR) {
          var fillR = barR.querySelector(".fill");
          if (fillR) fillR.style.width = avg + "%";
        }
        var pR = s.querySelector("#pR");
        if (pR) pR.textContent = avg ? avg + "%" : "\u2014";
      }
    }
  }
  closeSheet() {
    var forceRestore = arguments.length > 0 && !!arguments[0];
    var s = this.el ? this.el("#sheet") : null;
    var stage = this.el ? this.el("#stage") : null;
    var active = typeof document !== "undefined" ? document.activeElement : null;
    var wasOpen = !!(s && s.classList && s.classList.contains("show"));
    var wasInsideSheet = !!(s && active && s.contains && s.contains(active));
    var shouldRestoreFocus = wasInsideSheet || (!!forceRestore && wasOpen);
    if (s) {
      if (s.classList) s.classList.remove("show");
      if (s.setAttribute) s.setAttribute("aria-hidden", "true");
      if (s.querySelectorAll) {
        var actBtns = s.querySelectorAll("[data-act]");
        for (var i = 0; i < actBtns.length; i++) {
          actBtns[i].disabled = true;
          actBtns[i].setAttribute("tabindex", "-1");
        }
        var interactive = s.querySelectorAll("button, input, select, textarea, a[href], [tabindex], .bar, .swatch, .achip");
        for (var j = 0; j < interactive.length; j++) {
          interactive[j].setAttribute("tabindex", "-1");
        }
      }
    }
    this.sheetE = null;
    this.sheetRoom = null;
    this.sheetMode = null;
    this._draggingBar = null;
    if (shouldRestoreFocus) {
      if (wasInsideSheet && active && typeof active.blur === "function") active.blur();
      var target = this._sheetOpener;
      var canFocusTarget = false;
      if (target && target !== s && (!s || !s.contains || !s.contains(target)) && typeof target.focus === "function") {
        var connected = typeof target.isConnected === "boolean"
          ? target.isConnected
          : (typeof document !== "undefined" && document.body && document.body.contains ? document.body.contains(target) : true);
        if (connected && !target.disabled && (!target.classList || !target.classList.contains("hide"))) {
          canFocusTarget = true;
        }
      }
      var fallback = this.el ? this.el("#bHome") : null;
      var focusEl = canFocusTarget ? target : fallback;
      if (focusEl && typeof focusEl.focus === "function") {
        try { focusEl.focus({ preventScroll: true }); } catch (err) {
          try { focusEl.focus(); } catch (err2) {}
        }
      }
    }
    this._sheetOpener = null;
    if (stage) {
      stage.scrollTop = 0;
      stage.scrollLeft = 0;
    }
    this.paintLamps();
  }
  bindBar(sel, start, cb, cbUp, fmt) {
    var self = this;
    const bar = this.el(sel);
    if (!bar) return;
    let last = start, fired = 0;
    const fill = bar.querySelector(".fill"), pctEl = bar.querySelector(".pct");
    const thumb = bar.querySelector(".thumb");
    var isBarDisabled = function() {
      var sheet = self.el ? self.el("#sheet") : null;
      if (sheet && sheet.classList && !sheet.classList.contains("show")) return true;
      return bar.getAttribute("aria-disabled") === "true" || (bar.classList && bar.classList.contains("is-disabled"));
    };
    var currentVal = function() {
      var raw = thumb ? thumb.style.left : (fill ? fill.style.width : "");
      var parsed = parseFloat(raw);
      return isFinite(parsed) ? parsed : last;
    };
    var applyVal = function(rawVal) {
      var v = Math.max(0, Math.min(100, Math.round(rawVal)));
      last = v;
      if (thumb) thumb.style.left = v + "%";
      else if (fill) fill.style.width = v + "%";
      if (pctEl && sel !== "#barR" && pctEl.id !== "pR")
        pctEl.textContent = fmt ? fmt(v) : sel === "#barK" ? Math.round(2e3 + 4535 * v / 100) + "K" : v + "%";
      return v;
    };
    const set = (ev) => {
      if (isBarDisabled()) return;
      const r = bar.getBoundingClientRect();
      const v = applyVal((ev.clientX - r.left) / r.width * 100);
      const now = Date.now();
      if (now - fired > 200) {
        fired = now;
        cb(v);
      }
    };
    bar.addEventListener("keydown", function(ev) {
      var key = ev && typeof ev.key === "string" ? ev.key : "";
      var next = null;
      var cur = currentVal();
      if (key === "ArrowLeft" || key === "ArrowDown") next = cur - 5;
      else if (key === "ArrowRight" || key === "ArrowUp") next = cur + 5;
      else if (key === "PageDown") next = cur - 10;
      else if (key === "PageUp") next = cur + 10;
      else if (key === "Home") next = 0;
      else if (key === "End") next = 100;
      else return;
      if (ev.preventDefault) ev.preventDefault();
      if (isBarDisabled()) return;
      var v = applyVal(next);
      fired = Date.now();
      cb(v);
      if (cbUp) cbUp(v);
    });
    bar.addEventListener("pointerdown", function(ev) {
      if (isBarDisabled()) return;
      self._draggingBar = sel;
      self.cap(bar, ev);
      set(ev);
    });
    bar.addEventListener("pointermove", function(ev) {
      if (isBarDisabled()) {
        if (self._draggingBar === sel) self._draggingBar = null;
        return;
      }
      if (ev.buttons) set(ev);
    });
    bar.addEventListener("pointerup", function() {
      var wasDragging = self._draggingBar === sel;
      if (wasDragging) self._draggingBar = null;
      if (!wasDragging || isBarDisabled()) return;
      (cbUp || cb)(last);
    });
    bar.addEventListener("pointercancel", function() {
      if (self._draggingBar === sel) self._draggingBar = null;
    });
  }
  /* ---------- header ---------- */
  setEdit(on) {
    var active = typeof document !== "undefined" ? document.activeElement : null;
    var bEdit = this.el ? this.el("#bEdit") : null;
    var bDone = this.el ? this.el("#bDone") : null;
    var bUndo = this.el ? this.el("#bUndo") : null;
    var tray = this.el ? this.el("#tray") : null;
    var hadFocus = !!(active && active !== document.body && active !== document.documentElement);
    var shouldMoveFocus = on
      ? (active === bEdit)
      : (active === bDone || active === bUndo || (tray && tray.contains && tray.contains(active)));
    this.EDIT = on;
    if (!on && this._cancelTrayDrag) {
      this._cancelTrayDrag();
    }
    if (this._cancelCanvasDrag) {
      this._cancelCanvasDrag();
    }
    this.selected = null;
    this.wrap.classList.toggle("edit", on);
    this.el("#bEdit").classList.toggle("hide", on);
    this.el("#bDone").classList.toggle("hide", !on);
    this.el("#bUndo").classList.toggle("hide", on ? !this.undoStack.length : true);
    this.el("#hint").textContent = on ? HINT_EDIT : HINT_LIVE;
    this.gGuides.innerHTML = "";
    this.closeSheet();
    this.paint();
    if (shouldMoveFocus || (hadFocus && !this._isFocusableControl(active))) {
      this._focusEl(on ? bDone : bEdit);
    }
    this.toast(on ? "edit mode" : "editing done");
  }
  async allOff(requireConfirm) {
    if (!this.ha || !this.ha.connected) {
      var reason = this.ha && this.ha.lastError ? this.ha.lastError : "Home Assistant offline";
      return this.toast("all off: " + reason, true);
    }
    var lights = this.L && Array.isArray(this.L.lights) ? this.L.lights : [];
    var onList = [];
    var animList = [];
    var ur = 0;
    var i;
    for (i = 0; i < lights.length; i++) {
      var l = lights[i];
      if (!l || !l.e) continue;
      if (this.unreachable(l.e)) {
        ur++;
      } else if (this.isOn(l.e)) {
        onList.push(l);
      }
      var hasAnim = !!(this.anims && this.anims.has(l.e));
      var hasDef = !!(this._deferredAnims && Object.prototype.hasOwnProperty.call(this._deferredAnims, l.e));
      if (hasAnim || hasDef) {
        animList.push(l);
      }
    }
    if (!onList.length && !animList.length) {
      return this.toast("every reachable mapped lamp is already off" + (ur ? " (" + ur + " unreachable)" : ""));
    }
    if (requireConfirm) {
      var promptMsg = onList.length
        ? "Turn off all " + onList.length + " mapped lamps?"
        : "Stop " + animList.length + " active animation" + (animList.length > 1 ? "s" : "") + "?";
      if (!confirm(promptMsg)) return;
    }
    for (i = 0; i < onList.length; i++) {
      await this.call("turn_off", { entity_id: onList[i].e });
    }
    for (i = 0; i < animList.length; i++) {
      this.stopAnim(animList[i].e);
    }
    if (onList.length) {
      this.toast("all off \xB7 " + onList.length + " lamps" + (ur ? " \xB7 " + ur + " unreachable skipped" : ""));
    } else {
      this.toast("all off \xB7 stopped " + animList.length + " animation" + (animList.length > 1 ? "s" : "") + (ur ? " \xB7 " + ur + " unreachable skipped" : ""));
    }
  }
  _rfmapClearTimer() {
    if (this._rfmapTimer !== null) {
      clearTimeout(this._rfmapTimer);
      this._rfmapTimer = null;
    }
  }
  _rfmapDestroy() {
    this._rfmapOn = false;
    this._rfmapPollGen += 1;
    this._rfmapInFlight = false;
    this._rfmapClearTimer();
  }
  toggleRfmap(forceState) {
    var next = typeof forceState === "boolean" ? forceState : !this._rfmapOn;
    this._rfmapOn = next;
    var btn = this.el ? this.el("#bRfmap") : null;
    var panel = this.el ? this.el("#rfmapPanel") : null;
    if (btn) {
      if (next) {
        btn.classList.add("on");
        btn.setAttribute("aria-pressed", "true");
      } else {
        btn.classList.remove("on");
        btn.setAttribute("aria-pressed", "false");
      }
    }
    if (!next) {
      this._rfmapPollGen += 1;
      this._rfmapInFlight = false;
      this._rfmapClearTimer();
      if (panel) panel.classList.add("hide");
      if (this.gRfmap) {
        this.gRfmap.setAttribute("display", "none");
        this.gRfmap.innerHTML = "";
      }
      return;
    }
    if (panel) panel.classList.remove("hide");
    if (this.gRfmap) this.gRfmap.removeAttribute("display");
    this._rfmapRender();
    this._rfmapPoll();
  }
  _rfmapSchedule() {
    var self = this;
    this._rfmapClearTimer();
    if (!this._rfmapOn || this._destroyed) return;
    this._rfmapTimer = setTimeout(function () {
      self._rfmapTimer = null;
      self._rfmapPoll();
    }, 4000);
  }
  _rfmapPoll() {
    var self = this;
    if (!this._rfmapOn || this._destroyed) return;
    if (this._rfmapInFlight) return;
    if (typeof fetch !== "function") {
      this._rfmapErr = "fetch unavailable";
      this._rfmapRender();
      return;
    }
    this._rfmapInFlight = true;
    this._rfmapPollGen += 1;
    var gen = this._rfmapPollGen;
    fetch("/api/rfmap", { cache: "no-store", credentials: "same-origin" })
      .then(function (resp) {
        if (!resp || !resp.ok) {
          throw new Error("HTTP " + (resp ? resp.status : "error"));
        }
        return resp.json();
      })
      .then(function (data) {
        if (self._destroyed || !self._rfmapOn || gen !== self._rfmapPollGen) return;
        self._rfmapInFlight = false;
        self._rfmapErr = "";
        self._rfmapData = data && typeof data === "object" ? data : null;
        self._rfmapRender();
        self._rfmapSchedule();
      })
      .catch(function (err) {
        if (self._destroyed || !self._rfmapOn || gen !== self._rfmapPollGen) return;
        self._rfmapInFlight = false;
        self._rfmapErr = err && err.message ? String(err.message) : "poll failed";
        self._rfmapRender();
        self._rfmapSchedule();
      });
  }
  _rfmapRoomName(roomId) {
    var i;
    if (this.L && Array.isArray(this.L.rooms)) {
      for (i = 0; i < this.L.rooms.length; i++) {
        if (this.L.rooms[i] && this.L.rooms[i].id === roomId) {
          return this.L.rooms[i].name || roomId;
        }
      }
    }
    return String(roomId || "").replace(/_/g, " ");
  }
  _rfmapRender() {
    if (!this._rfmapOn) return;
    this._rfmapRenderSidebar();
    this._rfmapRenderSvg();
  }
  _rfmapRenderSidebar() {
    var panel = this.el ? this.el("#rfmapPanel") : null;
    if (!panel) return;
    while (panel.firstChild) {
      panel.removeChild(panel.firstChild);
    }
    var d = this._rfmapData;
    var overall = d && typeof d.overall_state === "string" ? d.overall_state.toUpperCase() : "STANDBY";
    if (overall !== "OCCUPIED" && overall !== "QUIET") overall = "STANDBY";
    var reason = d && typeof d.reason === "string" && d.reason ? d.reason : (this._rfmapErr ? "POLL_ERROR" : "LOADING");
    var calRooms = d && typeof d.calibrated_rooms === "number" && isFinite(d.calibrated_rooms) ? d.calibrated_rooms : 0;
    var totRooms = d && typeof d.total_rooms === "number" && isFinite(d.total_rooms) && d.total_rooms > 0 ? d.total_rooms : 8;
    var ageVal = d && typeof d.sample_age_s === "number" && isFinite(d.sample_age_s) ? d.sample_age_s : null;

    var hd = document.createElement("div");
    hd.className = "rfmap-hd";
    var ttl = document.createElement("span");
    ttl.className = "rfmap-hd-ttl";
    ttl.textContent = "RF OCCUPANCY";
    var ageEl = document.createElement("span");
    var ageText = "NO DATA";
    var ageStale = false;
    if (reason === "STALE_RF_INPUT") {
      ageText = ageVal !== null ? "STALE " + ageVal.toFixed(1) + "s" : "STALE";
      ageStale = true;
    } else if (ageVal !== null) {
      ageText = "AGE " + ageVal.toFixed(1) + "s";
    } else if (this._rfmapErr) {
      ageText = "ERR";
      ageStale = true;
    }
    ageEl.className = "rfmap-age" + (ageStale ? " stale" : "");
    ageEl.textContent = ageText;
    hd.appendChild(ttl);
    hd.appendChild(ageEl);
    panel.appendChild(hd);

    var pill = document.createElement("div");
    var stCls = overall === "OCCUPIED" ? "st-occupied" : (overall === "QUIET" ? "st-quiet" : "st-standby");
    pill.className = "rfmap-pill " + stCls;
    var dot = document.createElement("span");
    dot.className = "rfmap-pdot";
    var ptxt = document.createElement("span");
    ptxt.className = "rfmap-ptxt";
    if (overall === "OCCUPIED") {
      var actName = d && d.active_room ? this._rfmapRoomName(d.active_room).toUpperCase() : "";
      ptxt.textContent = actName ? "OCCUPIED \xB7 " + actName : "OCCUPIED";
    } else if (overall === "QUIET") {
      ptxt.textContent = "QUIET";
    } else {
      ptxt.textContent = "STANDBY (" + reason + ")";
    }
    pill.appendChild(dot);
    pill.appendChild(ptxt);
    panel.appendChild(pill);

    var cal = document.createElement("div");
    cal.className = "rfmap-cal";
    cal.textContent = calRooms + "/" + totRooms + " ROOMS CALIBRATED";
    panel.appendChild(cal);

    var gatesRow = document.createElement("div");
    gatesRow.className = "rfmap-gates";
    var gatesList = d && Array.isArray(d.gates) && d.gates.length ? d.gates : [
      { gate: 1, status: "PENDING" },
      { gate: 2, status: "PENDING" },
      { gate: 3, status: "PENDING" },
      { gate: 4, status: "BLOCKED" }
    ];
    var i, gItem, gSpan, gStrong, gStat, gCls;
    for (i = 0; i < gatesList.length; i++) {
      gItem = gatesList[i];
      if (!gItem) continue;
      gStat = String(gItem.status || "PENDING").toUpperCase();
      gCls = "gs-pending";
      if (gStat === "PASS") gCls = "gs-pass";
      else if (gStat === "READY") gCls = "gs-ready";
      else if (gStat === "BLOCKED") gCls = "gs-blocked";
      else if (gStat === "FAIL") gCls = "gs-fail";
      gSpan = document.createElement("span");
      gSpan.className = "rfmap-gate";
      gSpan.appendChild(document.createTextNode("G" + String(gItem.gate || (i + 1)) + " "));
      gStrong = document.createElement("b");
      gStrong.className = gCls;
      gStrong.textContent = gStat;
      gSpan.appendChild(gStrong);
      gatesRow.appendChild(gSpan);
    }
    panel.appendChild(gatesRow);

    var note = document.createElement("p");
    note.className = "rfmap-note";
    note.textContent = this._rfmapErr
      ? "RFMap poll error (" + this._rfmapErr + ") \u2014 STANDBY"
      : "Uncalibrated rooms stay in STANDBY";
    panel.appendChild(note);
  }
  _rfmapRenderSvg() {
    var g = this.gRfmap;
    if (!g || !this._rfmapOn || !this.L || !Array.isArray(this.L.rooms)) return;
    g.innerHTML = "";
    g.removeAttribute("display");
    var byId = {};
    var i, item;
    if (this._rfmapData && Array.isArray(this._rfmapData.rooms)) {
      for (i = 0; i < this._rfmapData.rooms.length; i++) {
        item = this._rfmapData.rooms[i];
        if (item && typeof item.room_id === "string") {
          byId[item.room_id] = item;
        }
      }
    }
    var scale = this.rootTextScale();
    var r, els, rf, rState, stCls, pts, j, poly, statY, lblY, txt, prob, vc, rReason, lbl;
    for (i = 0; i < this.L.rooms.length; i++) {
      r = this.L.rooms[i];
      if (!r || !Array.isArray(r.p)) continue;
      rf = byId[r.id] || null;
      rState = rf && typeof rf.state === "string" ? rf.state.toUpperCase() : "STANDBY";
      if (rState !== "OCCUPIED" && rState !== "QUIET") rState = "STANDBY";
      stCls = rState === "OCCUPIED" ? "st-occupied" : (rState === "QUIET" ? "st-quiet" : "st-standby");

      pts = [];
      for (j = 0; j < r.p.length; j++) {
        pts.push(r.p[j][0] + "," + r.p[j][1]);
      }
      poly = this.el0("polygon", {
        points: pts.join(" "),
        class: "rfmap-poly " + stCls,
        "data-rf-room": r.id,
        "data-rf-state": rState
      });
      g.appendChild(poly);

      els = this._roomEls ? this._roomEls[r.id] : null;
      var c = els && els.centroid ? els.centroid : this.centroid(r.p);
      var maxW = els && els.maxW ? els.maxW : this.roomLabelMaxWidth(r.p, c);
      statY = els && els.stat ? parseFloat(els.stat.getAttribute("y")) : NaN;
      if (!isFinite(statY)) statY = c.y + 18 * scale;
      lblY = statY + 18 * scale;

      prob = rf && typeof rf.probability === "number" && isFinite(rf.probability) ? rf.probability : null;
      vc = rf && typeof rf.volume_confidence === "number" && isFinite(rf.volume_confidence) ? rf.volume_confidence : null;
      rReason = rf && typeof rf.reason === "string" && rf.reason ? rf.reason : "UNCALIBRATED";

      if (rState === "OCCUPIED" && prob !== null) {
        txt = "OCCUPIED \xB7 " + Math.round(prob * 100) + "%";
        if (vc !== null) txt += " \xB7 3D " + vc.toFixed(2);
      } else if (rState === "QUIET" && prob !== null) {
        txt = "QUIET \xB7 " + Math.round(prob * 100) + "%";
        if (vc !== null) txt += " \xB7 3D " + vc.toFixed(2);
      } else {
        txt = "STANDBY \xB7 " + rReason;
      }

      lbl = this.el0("text", {
        x: c.x,
        y: lblY,
        class: "rfmap-lbl " + stCls,
        "text-anchor": "middle",
        "data-rf-label": r.id
      });
      lbl.textContent = txt;
      g.appendChild(lbl);
      this._fitRoomLabelEl(lbl, maxW);
    }
  }
  _rfMotionClearTimer() {
    if (this._rfMotionTimer !== null) {
      clearTimeout(this._rfMotionTimer);
      this._rfMotionTimer = null;
    }
  }
  _rfMotionDestroy() {
    this._rfMotionOn = false;
    this._rfMotionPollGen += 1;
    this._rfMotionInFlight = false;
    this._rfMotionClearTimer();
  }
  _rfMotionStateNorm() {
    var d = this._rfMotionData;
    var st = d && typeof d.state === "string" ? d.state.toUpperCase() : "STANDBY";
    if (st !== "MOTION" && st !== "STILL") st = "STANDBY";
    return st;
  }
  _rfMotionSyncButton(st) {
    var btn = this.el ? this.el("#bRfMotion") : null;
    if (!btn) return;
    btn.classList.remove("st-motion");
    btn.classList.remove("st-still");
    btn.classList.remove("st-standby");
    if (this._rfMotionOn) {
      btn.classList.add("on");
      btn.setAttribute("aria-pressed", "true");
      if (st === "MOTION") btn.classList.add("st-motion");
      else if (st === "STILL") btn.classList.add("st-still");
      else btn.classList.add("st-standby");
    } else {
      btn.classList.remove("on");
      btn.setAttribute("aria-pressed", "false");
    }
  }
  toggleRfMotion(forceState) {
    var next = typeof forceState === "boolean" ? forceState : !this._rfMotionOn;
    this._rfMotionOn = next;
    if (!next) {
      this._rfMotionPollGen += 1;
      this._rfMotionInFlight = false;
      this._rfMotionClearTimer();
      this._rfMotionSyncButton("STANDBY");
      if (this.gRfMotion) {
        this.gRfMotion.setAttribute("display", "none");
        this.gRfMotion.innerHTML = "";
      }
      return;
    }
    this._rfMotionSyncButton(this._rfMotionStateNorm());
    if (this.gRfMotion) this.gRfMotion.removeAttribute("display");
    this._rfMotionRenderSvg();
    this._rfMotionPoll();
  }
  _rfMotionSchedule() {
    var self = this;
    this._rfMotionClearTimer();
    if (!this._rfMotionOn || this._destroyed) return;
    this._rfMotionTimer = setTimeout(function () {
      self._rfMotionTimer = null;
      self._rfMotionPoll();
    }, 2000);
  }
  _rfMotionPoll() {
    var self = this;
    if (!this._rfMotionOn || this._destroyed) return;
    if (this._rfMotionInFlight) return;
    if (typeof fetch !== "function") {
      this._rfMotionErr = "fetch unavailable";
      this._rfMotionData = null;
      this._rfMotionRenderSvg();
      return;
    }
    this._rfMotionInFlight = true;
    this._rfMotionPollGen += 1;
    var gen = this._rfMotionPollGen;
    fetch("/api/lab/wifi_motion", { cache: "no-store", credentials: "same-origin" })
      .then(function (resp) {
        if (!resp || !resp.ok) {
          throw new Error("HTTP " + (resp ? resp.status : "error"));
        }
        return resp.json();
      })
      .then(function (data) {
        if (self._destroyed || !self._rfMotionOn || gen !== self._rfMotionPollGen) return;
        self._rfMotionInFlight = false;
        self._rfMotionErr = "";
        self._rfMotionData = data && typeof data === "object" ? data : null;
        self._rfMotionRenderSvg();
        self._rfMotionSchedule();
      })
      .catch(function (err) {
        if (self._destroyed || !self._rfMotionOn || gen !== self._rfMotionPollGen) return;
        self._rfMotionInFlight = false;
        self._rfMotionErr = err && err.message ? String(err.message) : "poll failed";
        self._rfMotionData = null;
        self._rfMotionRenderSvg();
        self._rfMotionSchedule();
      });
  }
  _rfMotionRenderSvg() {
    var g = this.gRfMotion;
    if (!g || !this._rfMotionOn) return;
    g.innerHTML = "";
    g.removeAttribute("display");

    var d = this._rfMotionData;
    var st = this._rfMotionStateNorm();
    var stCls = st === "MOTION" ? "st-motion" : (st === "STILL" ? "st-still" : "st-standby");
    this._rfMotionSyncButton(st);

    var ax = 850;
    var ay = 550;
    var outerR = st === "MOTION" ? 96 : (st === "STILL" ? 72 : 64);
    var innerR = st === "MOTION" ? 38 : 28;

    var outerRing = this.el0("circle", {
      cx: ax,
      cy: ay,
      r: outerR,
      class: "rfmotion-ring-outer " + stCls,
      "data-rf-motion-ring": "outer",
      "data-rf-motion-state": st
    });
    var innerRing = this.el0("circle", {
      cx: ax,
      cy: ay,
      r: innerR,
      class: "rfmotion-ring-inner " + stCls,
      "data-rf-motion-ring": "inner"
    });
    var dot = this.el0("circle", {
      cx: ax,
      cy: ay,
      r: 6,
      class: "rfmotion-dot " + stCls,
      "data-rf-motion-anchor": "tablet"
    });
    g.appendChild(outerRing);
    g.appendChild(innerRing);
    g.appendChild(dot);

    var varVal = d && typeof d.variance === "number" && isFinite(d.variance) ? d.variance : null;
    var zVal = d && typeof d.z_score === "number" && isFinite(d.z_score) ? d.z_score : null;
    var reason = d && typeof d.reason === "string" && d.reason ? d.reason : (this._rfMotionErr ? "POLL_ERROR" : "LOADING");
    var metricText;
    if (st === "MOTION" || st === "STILL") {
      metricText = "VAR " + (varVal !== null ? varVal.toFixed(2) : "--") + " \xB7 Z " + (zVal !== null ? zVal.toFixed(2) : "--");
    } else {
      metricText = reason.length > 22 ? reason.slice(0, 22) : reason;
    }

    var badgeW = 200;
    var badgeH = 44;
    var bx = ax - 116;
    var by = ay + innerR + 12;

    var badgeG = this.el0("g", {
      class: "rfmotion-badge " + stCls,
      "data-rf-motion-badge": "1",
      "data-rf-motion-state": st
    });
    var pill = this.el0("rect", {
      x: bx,
      y: by,
      width: badgeW,
      height: badgeH,
      rx: 6,
      ry: 6,
      class: "rfmotion-pill " + stCls
    });
    var pdot = this.el0("circle", {
      cx: bx + 16,
      cy: by + 16,
      r: 4.5,
      class: "rfmotion-pdot " + stCls
    });
    var stateLbl = this.el0("text", {
      x: bx + 28,
      y: by + 20,
      class: "rfmotion-state " + stCls,
      "data-rf-motion-label": "state"
    });
    stateLbl.textContent = "RF " + st;

    var metricsLbl = this.el0("text", {
      x: bx + 28,
      y: by + 36,
      class: "rfmotion-metrics",
      "data-rf-motion-label": "metrics"
    });
    metricsLbl.textContent = metricText;

    badgeG.appendChild(pill);
    badgeG.appendChild(pdot);
    badgeG.appendChild(stateLbl);
    badgeG.appendChild(metricsLbl);
    g.appendChild(badgeG);
  }
  bindHeader() {
    var self = this;
    this.el("#bHome").onclick = () => this.homeVB();
    this.el("#bAllOff").onclick = () => this.allOff(true);
    this.el("#bEdit").onclick = () => this.setEdit(true);
    this.el("#bDone").onclick = () => this.setEdit(false);
    this.el("#bUndo").onclick = () => this.undo();
    var bRfmap = this.el("#bRfmap");
    if (bRfmap) {
      bRfmap.onclick = function () {
        self.toggleRfmap();
      };
    }
    var bRfMotion = this.el("#bRfMotion");
    if (bRfMotion) {
      bRfMotion.onclick = function () {
        self.toggleRfMotion();
      };
    }
    this.el("#bGear").onclick = () => {
      if (!this.ha || !this.ha.settings) return;
      const s = this.ha.settings();
      this.el("#tok").value = s.token || "";
      this.el("#origin").value = s.origin || "";
      if (this.el("#voiceUrl")) this.el("#voiceUrl").value = s.voiceUrl || "";
      this.el("#bmode").value = s.bmode || "instant";
      this.el("#connState").textContent = s.status;
      this.el("#dlgSettings").showModal();
    };
    this._bindKeydown();
  }
  _bindKeydown() {
    if (this._keyBound || typeof document === "undefined" || !document.addEventListener) return;
    this._keyBound = true;
    const isEditable = (node) => {
      if (!node) return false;
      const tag = typeof node.tagName === "string" ? node.tagName.toUpperCase() : "";
      if (["INPUT", "TEXTAREA", "SELECT"].indexOf(tag) >= 0) return true;
      return !!node.isContentEditable;
    };
    this._onKeyDown = (ev) => {
      if (!this.root || !this.root.isConnected) return;
      const dlgSettings = this.el ? this.el("#dlgSettings") : null;
      const dlgImport = this.el ? this.el("#dlgImport") : null;
      if ((dlgSettings && dlgSettings.open) || (dlgImport && dlgImport.open)) return;
      const key = ev && typeof ev.key === "string" ? ev.key : "";
      var isTab = (key === "Tab" || (ev && ev.keyCode === 9)) && !ev.ctrlKey && !ev.metaKey && !ev.altKey;
      var sheet = this.el ? this.el("#sheet") : null;
      if (isTab && sheet && sheet.classList && sheet.classList.contains("show")) {
        if (this._trapSheetTab(ev, sheet)) return;
      }
      const target = ev && ev.target ? ev.target : null;
      const active = document.activeElement || null;
      if (isEditable(target) || isEditable(active)) return;
      if (!key) return;
      if ((ev.metaKey || ev.ctrlKey) && key.toLowerCase() === "z") {
        if (this.EDIT && !this.kiosk) {
          if (ev.preventDefault) ev.preventDefault();
          this.undo();
        }
        return;
      }
      if (key === "Escape") {
        if (this.EDIT) this.setEdit(false);
        else this.closeSheet(true);
      }
      if ((key === "Delete" || key === "Backspace") && this.EDIT && this.selected) {
        this.pushUndo();
        this.L.rooms = this.L.rooms.filter((r) => r.id !== this.selected);
        this.selected = null;
        this.save();
        this.paint();
        if (!this._isFocusableControl(document.activeElement)) {
          var firstRoom = this.svg ? this.svg.querySelector("polygon.room[data-room]") : null;
          if (!this._focusEl(firstRoom) && !this._focusEl(this.el ? this.el("#addRoom") : null)) {
            this._focusEl(this.el ? this.el("#bDone") : null);
          }
        }
      }
    };
    document.addEventListener("keydown", this._onKeyDown);
  }
  bindDialogs() {
    this.el("#closeImport").onclick = () => this.el("#dlgImport").close();
    this.el("#doImport").onclick = () => {
      try {
        const j = JSON.parse(this.el("#jsonIn").value);
        if (!validateLayout(j)) throw new Error("invalid layout");
        const prevL = this.L;
        const prevUndo = this.undoStack.slice();
        const undoWasHidden = this.el("#bUndo").classList.contains("hide");
        this.pushUndo();
        this.L = j;
        try {
          this.mergeEntities();
          this.paint();
        } catch (renderErr) {
          this.L = prevL;
          this.undoStack = prevUndo;
          if (undoWasHidden) this.el("#bUndo").classList.add("hide");
          else this.el("#bUndo").classList.remove("hide");
          try {
            this.paint();
          } catch (e2) {
          }
          throw renderErr;
        }
        this.pruneUnmappedAnims();
        this.save();
        this.el("#dlgImport").close();
        this.toast("layout imported");
      } catch (e) {
        this.toast("invalid layout JSON", true);
      }
    };
    this.el("#fileIn").onchange = async (ev) => {
      const input = ev && ev.target;
      const f = input && input.files && input.files[0];
      if (!f) return;
      try {
        this.el("#jsonIn").value = await readFileText(f);
      } catch (e) {
        this.toast("failed to read layout file", true);
      } finally {
        try {
          input.value = "";
        } catch (e) {
        }
      }
    };
    this.el("#closeSettings").onclick = () => this.el("#dlgSettings").close();
    this.el("#saveSettings").onclick = () => {
      if (!this.ha || !this.ha.applySettings) return;
      const voiceInput = this.el("#voiceUrl");
      this.ha.applySettings({
        token: this.el("#tok").value.trim(),
        origin: this.el("#origin").value.trim(),
        voiceUrl: voiceInput ? voiceInput.value.trim() : "",
        bmode: this.el("#bmode").value
      });
      this.el("#dlgSettings").close();
    };
  }
  bindTray() {
    var self = this;
    var tray = this.el("#tray");
    tray.addEventListener("click", (ev) => {
      const it = ev.target.closest(".item[data-light]");
      if (it && !this.EDIT) this.openLightSheet(it.dataset.light);
    });
    tray.addEventListener("keydown", function(ev) {
      if (self.EDIT) return;
      var key = ev && typeof ev.key === "string" ? ev.key : "";
      var isActivate = key === "Enter" || key === " " || key === "Spacebar" || (!key && ev && (ev.keyCode === 13 || ev.keyCode === 32));
      if (!isActivate) return;
      var it = ev && ev.target && ev.target.closest ? ev.target.closest(".item[data-light]") : null;
      if (!it) return;
      if (ev.preventDefault) ev.preventDefault();
      self.openLightSheet(it.dataset.light);
    });
    this.el("#tray").addEventListener("pointerdown", (ev) => {
      if (!this.EDIT || this._destroyed) return;
      const it = ev.target.closest(".item[data-light]");
      if (!it || ["BUTTON", "INPUT"].includes(ev.target.tagName)) return;
      const l = this.L.lights.find((x) => x.e === it.dataset.light);
      if (!l) return;
      if (this._cancelTrayDrag) {
        this._cancelTrayDrag();
      }
      const pointerId = ev.pointerId;
      const startX = l.x;
      const startY = l.y;
      let prevUndo = null;
      let pushed = false;
      let active = true;
      const restoreHint = () => {
        if (!this._destroyed && this.EDIT) {
          const hint = this.el("#hint");
          if (hint) hint.textContent = HINT_EDIT;
        }
      };
      const cleanup = (rollback) => {
        if (!active) return false;
        active = false;
        const shouldRollback = rollback !== false;
        var revertedPushed = false;
        if (typeof document !== "undefined" && document.removeEventListener) {
          document.removeEventListener("pointermove", move);
          document.removeEventListener("pointerup", up);
          document.removeEventListener("pointercancel", cancel);
        }
        if (this._cancelTrayDrag === cleanup) {
          this._cancelTrayDrag = null;
        }
        if (shouldRollback && pushed) {
          revertedPushed = true;
          l.x = startX;
          l.y = startY;
          if (prevUndo) {
            this.undoStack = prevUndo;
          }
          if (!this._destroyed) {
            const bUndo = this.el("#bUndo");
            if (bUndo) {
              bUndo.classList.toggle("hide", !this.EDIT || !this.undoStack.length);
            }
            this.paintLamps();
          }
        }
        restoreHint();
        return revertedPushed;
      };
      const move = (m) => {
        if (!active || m.pointerId !== pointerId) return;
        if (!this.EDIT || this._destroyed) {
          cleanup();
          return;
        }
        const t = document.elementFromPoint(m.clientX, m.clientY);
        if (t && t.closest("#svg")) {
          if (!pushed) {
            prevUndo = this.undoStack.slice();
            this.pushUndo();
            pushed = true;
          }
          const w = this.toWorld(m);
          l.x = Math.round(w.x / this.grid()) * this.grid();
          l.y = Math.round(w.y / this.grid()) * this.grid();
          this.paintLamps();
          const r = this.roomAt(l.x, l.y);
          this.setHint(this.nameFor(l.e), P.ui, ` ${l.x}, ${l.y} \xB7 ` + (r ? r.name : "outside every room \u2014 will show as unplaced"));
        }
      };
      const cancel = (c) => {
        if (!active) return;
        if (c && c.pointerId !== pointerId) return;
        cleanup();
      };
      const up = (u) => {
        if (!active) return;
        if (u && u.pointerId !== pointerId) return;
        const canCommit = this.EDIT && !this._destroyed;
        cleanup(!canCommit);
        if (canCommit && pushed) {
          this.save();
          this.paint();
        }
      };
      this._cancelTrayDrag = cleanup;
      document.addEventListener("pointermove", move);
      document.addEventListener("pointerup", up);
      document.addEventListener("pointercancel", cancel);
    });
  }
  /* ---------- edit tray ---------- */
  buildTrayEdit() {
    this._trayEls = null;
    const tray = this.el("#tray");
    this.el("#trayTitle").textContent = "Rooms";
    tray.innerHTML = "";
    const row = document.createElement("div");
    row.className = "tray-tools";
    row.innerHTML = `<button class="mini" id="addRoom">+ Room</button><button id="undoTray">Undo</button><button id="exp">Export</button><button id="imp">Import</button><button id="reset">Reset</button>`;
    tray.appendChild(row);
    this.L.rooms.forEach((r) => {
      const d = document.createElement("div");
      d.className = "item";
      const sw = document.createElement("span");
      sw.className = "sw";
      sw.style.background = this.roomColor(r);
      const inp = document.createElement("input");
      inp.value = r.name == null ? "" : String(r.name);
      inp.addEventListener("change", (ev) => {
        r.name = ev.target.value;
        this.save();
        this.paint();
      });
      const del = document.createElement("button");
      del.className = "icon";
      del.setAttribute("data-del", r.id == null ? "" : String(r.id));
      del.title = "Delete room";
      del.textContent = "\u2715";
      del.addEventListener("click", () => {
        var delBtns = tray && typeof tray.querySelectorAll === "function" ? tray.querySelectorAll("button[data-del]") : [];
        var delIdx = 0;
        var di;
        for (di = 0; di < delBtns.length; di++) {
          if (delBtns[di] === del) {
            delIdx = di;
            break;
          }
        }
        this.pushUndo();
        if (this.selected === r.id) this.selected = null;
        this.L.rooms = this.L.rooms.filter((x) => x.id !== r.id);
        this.save();
        this.paint();
        var nextDels = tray && typeof tray.querySelectorAll === "function" ? tray.querySelectorAll("button[data-del]") : [];
        var nextTarget = nextDels.length ? nextDels[Math.min(delIdx, nextDels.length - 1)] : null;
        if (!nextTarget && tray && typeof tray.querySelector === "function") nextTarget = tray.querySelector("button[data-rm]");
        if (!this._focusEl(nextTarget) && !this._focusEl(this.el ? this.el("#addRoom") : null)) {
          this._focusEl(this.el ? this.el("#bDone") : null);
        }
      });
      d.appendChild(sw);
      d.appendChild(inp);
      d.appendChild(del);
      tray.appendChild(d);
    });
    const groups = {};
    this.L.lights.forEach((l) => {
      const r = this.roomAt(l.x, l.y);
      const k = r ? r.name : "Unplaced";
      (groups[k] = groups[k] || []).push(l);
    });
    const order = Object.keys(groups).sort((a, b) => a === "Unplaced" ? -1 : b === "Unplaced" ? 1 : a.localeCompare(b));
    const h0 = document.createElement("h2");
    h0.textContent = "Lamps \xB7 drag grip onto the map to move";
    tray.appendChild(h0);
    order.forEach((k) => {
      const h = document.createElement("h2");
      h.textContent = k;
      h.style.color = k === "Unplaced" ? P.lamp : P.faint;
      tray.appendChild(h);
      groups[k].forEach((l) => {
        const d = document.createElement("div");
        d.className = "item";
        d.dataset.light = l.e;
        const lampName = this.nameFor(l.e);
        const grip = document.createElement("span");
        grip.className = "drag-grip";
        grip.textContent = "\u22EE\u22EE";
        grip.title = "Drag " + lampName + " onto the map";
        grip.setAttribute("aria-label", "Drag " + lampName + " onto the map");
        const sw = document.createElement("span");
        sw.className = "sw" + (this.isLit(l.e) ? " on" : "");
        const nm = document.createElement("span");
        nm.className = "nm";
        nm.textContent = lampName;
        const rm = document.createElement("button");
        rm.className = "icon";
        rm.setAttribute("data-rm", l.e == null ? "" : String(l.e));
        rm.title = "Remove from map";
        rm.textContent = "\u2715";
        rm.onclick = () => {
          var rmBtns = tray && typeof tray.querySelectorAll === "function" ? tray.querySelectorAll("button[data-rm]") : [];
          var rmIdx = 0;
          var ri;
          for (ri = 0; ri < rmBtns.length; ri++) {
            if (rmBtns[ri] === rm) {
              rmIdx = ri;
              break;
            }
          }
          this.pushUndo();
          this.L.lights = this.L.lights.filter((x) => x.e !== l.e);
          if (!Array.isArray(this.L.hidden)) this.L.hidden = [];
          if (typeof l.e === "string" && this.L.hidden.indexOf(l.e) === -1) this.L.hidden.push(l.e);
          this.stopAnim(l.e);
          this.save();
          this.paint();
          var nextRms = tray && typeof tray.querySelectorAll === "function" ? tray.querySelectorAll("button[data-rm]") : [];
          var nextTarget = nextRms.length ? nextRms[Math.min(rmIdx, nextRms.length - 1)] : null;
          if (!nextTarget && tray && typeof tray.querySelectorAll === "function") {
            var remDels = tray.querySelectorAll("button[data-del]");
            nextTarget = remDels.length ? remDels[remDels.length - 1] : null;
          }
          if (!this._focusEl(nextTarget) && !this._focusEl(this.el ? this.el("#addRoom") : null)) {
            this._focusEl(this.el ? this.el("#bDone") : null);
          }
        };
        d.appendChild(grip);
        d.appendChild(sw);
        d.appendChild(nm);
        d.appendChild(rm);
        tray.appendChild(d);
      });
    });
    this.el("#addRoom").onclick = () => {
      this.pushUndo();
      const g = this.grid(), x0 = 600, y0 = 300, w = 8 * g, h = 6 * g, id = "room" + Date.now().toString(36);
      this.L.rooms.push({ id, name: "New room", p: [[x0, y0], [x0 + w, y0], [x0 + w, y0 + h], [x0, y0 + h]] });
      this.selected = id;
      this.save();
      this.paint();
    };
    this.el("#undoTray").onclick = () => this.undo();
    this.el("#exp").onclick = () => this.exportJSON();
    this.el("#imp").onclick = () => this.el("#dlgImport").showModal();
    this.el("#reset").onclick = () => {
      if (confirm("Reset rooms and lamp positions to the default plan?")) {
        this.pushUndo();
        this.L = JSON.parse(JSON.stringify(DEFAULT));
        this.mergeEntities();
        this.pruneUnmappedAnims();
        this.save();
        this.paint();
      }
    };
  }
  exportJSON() {
    const blob = new Blob([JSON.stringify(this.L, null, 1)], { type: "application/json" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = "apartment-layout.json";
    a.click();
    this.toast("layout exported");
  }
  /* ---------- unknown entities ---------- */
  mergeEntities() {
    const known = new Set(this.L.lights.map((l) => l.e));
    const hidden = new Set(Array.isArray(this.L.hidden) ? this.L.hidden : []);
    Object.keys(this.states).forEach((id) => {
      if (known.has(id) || hidden.has(id) || !(id.startsWith("light.") || id.startsWith("switch."))) return;
      const s = this.states[id];
      var a = (s && s.attributes) || {};
      const area = (a.suggested_area || a.area_id || "").toLowerCase().replace(/\s+/g, "_");
      const inRoom = this.L.rooms.find((r) => r.id === area);
      const p = inRoom ? this.centroid(inRoom.p) : { x: 600, y: 410 };
      this.L.lights.push({ e: id, x: p.x + 50, y: p.y + 50 });
      KNOWN[id] = a.friendly_name || id.split(".").pop();
    });
  }
}
class RestBridge {
  constructor(core) {
    this.core = core;
    this.canSettings = true;
    this.connected = false;
    this.failCount = 0;
    this.lastErrorStatus = null;
    this.lastError = null;
    this.label = "offline";
    this.ws = null;
    this.wsRetry = 0;
    this._wsGen = 0;
    this._wsTimer = null;
    this._wsAuthed = false;
    this._wsAuthFailed = false;
    this._wsCallTimers = [];
    this._destroyed = false;
    this.token = null;
    this.base = "";
    this._pending = {};
    this._wsid = 100;
    this._etag = null;
    this._stateGen = 0;
    this._entityGen = {};
    this._globalGen = 0;
    this._polling = false;
    this._pollTimer = null;
    this._pollWatchdog = null;
    this._pollReqGen = 0;
    this._visBound = false;
    this._layoutPulled = false;
    this._pullingLayout = false;
    this._layoutGen = 0;
    this._saveT = null;
    this._saveResolve = null;
    this.init();
  }
  static _storageGet(key) {
    if (typeof safeStorageGet === "function") return safeStorageGet(key);
    try {
      return localStorage.getItem(key);
    } catch (e) {
      return null;
    }
  }
  static _storageSet(key, value) {
    if (typeof safeStorageSet === "function") return safeStorageSet(key, value);
    try {
      localStorage.setItem(key, value);
      return true;
    } catch (e) {
      return false;
    }
  }
  static _storageRemove(key) {
    if (typeof safeStorageRemove === "function") return safeStorageRemove(key);
    try {
      localStorage.removeItem(key);
      return true;
    } catch (e) {
      return false;
    }
  }
  static tokenFromSession() {
    try {
      const j = JSON.parse(localStorage.getItem("hassTokens") || "null");
      if (j && j.access_token) return j.access_token;
    } catch (e) {
    }
    return null;
  }
  isProxyBase() {
    return this.base === location.origin + "/ham";
  }
  init() {
    var defaultOrigin = typeof window !== "undefined" && window && window.__AMAP_DEFAULT_ORIGIN ? window.__AMAP_DEFAULT_ORIGIN : location.origin;
    this.base = (RestBridge._storageGet("amap_origin") || defaultOrigin).replace(/\/$/, "");
    RestBridge._storageRemove("amap_token");
    this.token = this.isProxyBase() ? null : RestBridge.tokenFromSession();
    this.core.setBridge(this);
    if (!this._visBound && typeof document !== "undefined" && document.addEventListener) {
      this._visBound = true;
      this._onVis = () => {
        if (typeof document !== "undefined" && document.hidden) {
          this.clearPollTimer();
          this.clearPollWatchdog();
          this._pollReqGen = (this._pollReqGen || 0) + 1;
          this._polling = false;
          this.closeWS(new Error("document hidden"));
        } else {
          if (this.connected && !this.isProxyBase() && this.token && !this._wsAuthFailed) {
            this.wsConnect();
          }
          this.poll();
        }
      };
      document.addEventListener("visibilitychange", this._onVis);
    }
    if (this.isProxyBase() || this.token) this.connect();
    else this.autoAuth();
  }
  clearPollTimer() {
    if (this._pollTimer) {
      clearTimeout(this._pollTimer);
      this._pollTimer = null;
    }
  }
  clearPollWatchdog() {
    if (this._pollWatchdog) {
      clearTimeout(this._pollWatchdog);
      this._pollWatchdog = null;
    }
  }
  clearWsTimer() {
    if (this._wsTimer) {
      clearTimeout(this._wsTimer);
      this._wsTimer = null;
    }
  }
  _flushWsCallTimers() {
    const list = this._wsCallTimers;
    if (!list || !list.length) return;
    this._wsCallTimers = [];
    for (let i = 0; i < list.length; i++) {
      const entry = list[i];
      if (!entry) continue;
      if (entry.timer) clearTimeout(entry.timer);
      if (typeof entry.send === "function") entry.send();
    }
  }
  _rejectPendingWS(err) {
    const pending = this._pending;
    this._pending = {};
    if (pending) {
      const keys = Object.keys(pending);
      for (let i = 0; i < keys.length; i++) {
        const p = pending[keys[i]];
        if (!p) continue;
        if (p.timer) clearTimeout(p.timer);
        if (typeof p.reject === "function") p.reject(err);
      }
    }
    const callTimers = this._wsCallTimers;
    this._wsCallTimers = [];
    if (callTimers && callTimers.length) {
      for (let i = 0; i < callTimers.length; i++) {
        const entry = callTimers[i];
        if (!entry) continue;
        if (entry.timer) clearTimeout(entry.timer);
        if (typeof entry.reject === "function") entry.reject(err);
      }
    }
  }
  closeWS(reason) {
    this._wsGen = (this._wsGen || 0) + 1;
    this.clearWsTimer();
    this._wsAuthed = false;
    const ws = this.ws;
    this.ws = null;
    if (ws) {
      try {
        if (typeof ws.close === "function") ws.close();
      } catch (e) {
      }
    }
    this._rejectPendingWS(reason || new Error("websocket closed"));
  }
  cancelPendingSave() {
    if (this._saveT) {
      clearTimeout(this._saveT);
      this._saveT = null;
    }
    if (this._saveResolve) {
      var prevResolve = this._saveResolve;
      this._saveResolve = null;
      prevResolve({ target: "superseded" });
    }
  }
  destroy() {
    this._destroyed = true;
    this.clearPollTimer();
    this.clearPollWatchdog();
    this._pollReqGen = (this._pollReqGen || 0) + 1;
    this._polling = false;
    this.cancelPendingSave();
    if (this._visBound && this._onVis && typeof document !== "undefined" && document.removeEventListener) {
      document.removeEventListener("visibilitychange", this._onVis);
    }
    this._visBound = false;
    this._onVis = null;
    this.closeWS(new Error("bridge destroyed"));
  }
  schedulePoll(delay) {
    this.clearPollTimer();
    if (this._destroyed) return;
    if (typeof document !== "undefined" && document.hidden) return;
    this._pollTimer = setTimeout(() => {
      this._pollTimer = null;
      this.poll();
    }, delay);
  }
  backoffDelay() {
    const exp = Math.min(Math.max(0, (this.failCount || 1) - 1), 6);
    return Math.min(30000, 2000 * Math.pow(2, exp));
  }
  classifyError(err) {
    const status = err && typeof err.status === "number" ? err.status : 0;
    const upstreamStatus = err && typeof err.upstreamStatus === "number" ? err.upstreamStatus : 0;
    if (status === 401 || status === 403) {
      return { status, label: "auth failed (HTTP " + status + ")" };
    }
    if (status === 502 && (upstreamStatus === 401 || upstreamStatus === 403)) {
      return { status, label: "Home Assistant auth failed (HTTP " + upstreamStatus + ")" };
    }
    if (status === 503) {
      return { status, label: "HA token unavailable (HTTP 503)" };
    }
    if (status === 502) {
      return { status, label: "Home Assistant offline (HTTP 502)" };
    }
    if (status > 0) {
      return { status, label: "Home Assistant offline (HTTP " + status + ")" };
    }
    return { status: 0, label: "Home Assistant offline" };
  }
  _onStatesSuccess(st, recovered) {
    this.failCount = 0;
    this.lastErrorStatus = null;
    this.lastError = null;
    this.connected = true;
    if (recovered) {
      this.core.setConn("live", false);
    }
    if (st !== null) {
      const map = {};
      st.forEach((s) => map[s.entity_id] = s);
      this.core.setStates(map);
    }
    this.schedulePoll(20000);
    if (!this.ws || this.ws.readyState > 1) this.wsConnect();
    var wsReady = !!(this.ws && this.ws.readyState === 1 && this._wsAuthed);
    if (!this._layoutPulled && !this._pullingLayout && (recovered || wsReady)) this.pullLayout();
  }
  _onPollFailure(err) {
    this.connected = false;
    this._etag = null;
    this.failCount = (this.failCount || 0) + 1;
    const info = this.classifyError(err);
    this.lastErrorStatus = info.status;
    this.lastError = info.label;
    this.core.setConn(info.label, true);
    this.schedulePoll(this.backoffDelay());
  }
  /* No token in this browser and no HA login: pull the shared dashboard credential from the
     same origin instead of asking a human to paste one. Relative path follows the server when
     its IP moves; no-store means a rotated credential lands on the next load. */
  autoAuth() {
    this.core.setConn("connecting\u2026");
    fetch("amap.session", { cache: "no-store" }).then((r) => {
      if (!r.ok) {
        const err = new Error("credential HTTP " + r.status);
        err.status = r.status;
        throw err;
      }
      return r.text();
    }).then((t) => {
      const tok = (t || "").trim();
      if (!tok) throw new Error("credential empty");
      this.token = tok;
      RestBridge._storageSet("amap_token", tok);
      return this.connect();
    }).catch((e) => {
      this.connected = false;
      this.failCount = (this.failCount || 0) + 1;
      this.lastErrorStatus = e && typeof e.status === "number" ? e.status : 0;
      this.lastError = "not connected (" + (e && e.message ? e.message : e) + ")";
      this.core.setConn(this.lastError, true);
    });
  }
  async _makeHttpError(path, r) {
    const err = new Error(path.split("/").slice(-1)[0] + " HTTP " + r.status);
    err.status = r.status;
    if (r && typeof r.json === "function") {
      try {
        const body = await r.json();
        if (body && typeof body.upstream_status === "number") {
          err.upstreamStatus = body.upstream_status;
        }
        if (body && typeof body.err === "string" && body.err) {
          err.detail = body.err;
        }
      } catch (e) {}
    }
    return err;
  }
  async api(path, opts) {
    const headers = { "Content-Type": "application/json" };
    if (this.token && !this.isProxyBase()) {
      headers.Authorization = "Bearer " + this.token;
    }
    const r = await fetch(this.base + path, Object.assign(
      { headers },
      opts || {}
    ));
    if (!r.ok) {
      throw await this._makeHttpError(path, r);
    }
    return r.json();
  }
  statesPath() {
    return this.isProxyBase() ? "/api/states?scope=map" : "/api/states";
  }
  _invalidateEtag(eid) {
    this._etag = null;
    this._stateGen = (this._stateGen || 0) + 1;
    if (eid) {
      if (!this._entityGen) this._entityGen = {};
      this._entityGen[eid] = this._stateGen;
    } else {
      this._globalGen = this._stateGen;
    }
  }
  _mergePolledStates(st, pollGen) {
    var entityGen = this._entityGen || {};
    var current = this.core && this.core.states ? this.core.states : {};
    var hasOwn = Object.prototype.hasOwnProperty;
    var merged = [];
    var seen = {};
    var i;
    for (i = 0; i < st.length; i++) {
      var item = st[i];
      if (!item || !item.entity_id) continue;
      var id = item.entity_id;
      seen[id] = true;
      if (hasOwn.call(entityGen, id) && entityGen[id] > pollGen && hasOwn.call(current, id)) {
        merged.push(current[id]);
      } else {
        merged.push(item);
      }
    }
    var mutatedIds = Object.keys(entityGen);
    for (i = 0; i < mutatedIds.length; i++) {
      var mid = mutatedIds[i];
      if (entityGen[mid] > pollGen && !hasOwn.call(seen, mid) && hasOwn.call(current, mid)) {
        merged.push(current[mid]);
      }
    }
    return merged;
  }
  _statesArrayToMap(st) {
    var map = {};
    var i;
    if (st && st.length) {
      for (i = 0; i < st.length; i++) {
        map[st[i].entity_id] = st[i];
      }
    }
    return map;
  }
  fetchStates(useEtag, reqGen) {
    var self = this;
    var genAtStart = this._stateGen || 0;
    var checkReqGen = typeof reqGen === "number";
    var headers = { "Content-Type": "application/json" };
    if (this.token && !this.isProxyBase()) {
      headers.Authorization = "Bearer " + this.token;
    }
    if (useEtag && this._etag) {
      headers["If-None-Match"] = this._etag;
    }
    var path = this.statesPath();
    return fetch(this.base + path, { headers: headers }).then(function(r) {
      if (self._destroyed || (checkReqGen && self._pollReqGen !== reqGen)) {
        return null;
      }
      var et = null;
      if (r.headers && typeof r.headers.get === "function") {
        et = r.headers.get("ETag") || r.headers.get("etag");
      }
      if (r.status === 304) {
        if ((self._stateGen || 0) === genAtStart) {
          if (et) self._etag = et;
        } else {
          self._etag = null;
        }
        return null;
      }
      if (!r.ok) {
        return self._makeHttpError(path, r).then(function(err) {
          throw err;
        });
      }
      return r.json().then(function(data) {
        if (self._destroyed || (checkReqGen && self._pollReqGen !== reqGen)) {
          return null;
        }
        if ((self._stateGen || 0) === genAtStart) {
          if (et) self._etag = et;
        } else {
          self._etag = null;
        }
        return data;
      });
    });
  }
  async connect() {
    if (this._destroyed) return;
    var self = this;
    this.clearPollTimer();
    this.clearPollWatchdog();
    this.closeWS(new Error("reconnecting"));
    this.wsRetry = 0;
    this._wsAuthFailed = false;
    this.core.setConn("connecting\u2026");
    this._etag = null;
    this._entityGen = {};
    this._globalGen = 0;
    this._polling = true;
    this._pollReqGen = (this._pollReqGen || 0) + 1;
    var reqGen = this._pollReqGen;
    this._pollWatchdog = setTimeout(function() {
      if (self._destroyed || self._pollReqGen !== reqGen) return;
      self._pollWatchdog = null;
      self._pollReqGen = (self._pollReqGen || 0) + 1;
      self._polling = false;
      if (!self.isProxyBase() && !self.autoTried) {
        self.autoTried = true;
        self.autoAuth();
        return;
      }
      self._onPollFailure(new Error("states request timeout"));
    }, 10000);
    try {
      const st = await this.fetchStates(false, reqGen);
      if (this._destroyed || this._pollReqGen !== reqGen) return;
      this.clearPollWatchdog();
      this._polling = false;
      this._onStatesSuccess(st, true);
    } catch (e) {
      if (this._destroyed || this._pollReqGen !== reqGen) return;
      this.clearPollWatchdog();
      this._polling = false;
      if (!this.isProxyBase() && !this.autoTried) {
        this.autoTried = true;
        return this.autoAuth();
      }
      this._onPollFailure(e);
    }
  }
  _onWsAuthed(ws) {
    this.wsRetry = 0;
    this._wsAuthed = true;
    this._wsAuthFailed = false;
    try {
      ws.send(JSON.stringify({ id: 1, type: "subscribe_events", event_type: "state_changed" }));
    } catch (e) {
    }
    if (this.connected) this.core.setConn("live", false);
    this._flushWsCallTimers();
    if (this.connected && !this._layoutPulled && !this._pullingLayout) {
      this.pullLayout();
    }
  }
  wsConnect() {
    if (this._destroyed || this._wsAuthFailed) return;
    if (this.isProxyBase() || !this.token) return;
    if (typeof document !== "undefined" && document.hidden) return;
    if (this.ws && (this.ws.readyState === 0 || this.ws.readyState === 1)) return;
    this.clearWsTimer();
    const gen = (this._wsGen || 0) + 1;
    this._wsGen = gen;
    this._wsAuthed = false;
    try {
      const tk = encodeURIComponent(this.token);
      const u = this.base.replace(/^http/, "ws") + "/api/websocket?access_token=" + tk;
      const ws = new WebSocket(u);
      this.ws = ws;
      const isStale = () => this._destroyed || this.ws !== ws || this._wsGen !== gen;
      ws.onopen = () => {
        if (isStale()) return;
        try {
          ws.send(JSON.stringify({ type: "auth", access_token: this.token }));
        } catch (e) {
        }
      };
      ws.onmessage = (ev) => {
        if (isStale()) return;
        let m;
        try {
          m = JSON.parse(ev && ev.data);
        } catch (e) {
          return;
        }
        if (!m || typeof m !== "object") return;
        if (m.type === "auth_ok") {
          this._onWsAuthed(ws);
        } else if (m.type === "auth_invalid") {
          this._wsAuthFailed = true;
          this._wsAuthed = false;
          const msg = m.message && typeof m.message === "string" ? m.message : "websocket auth failed";
          this.closeWS(new Error(msg));
          if (this.connected) {
            this.core.setConn("Home Assistant auth failed (websocket)", true);
          }
        } else if (m.type === "event") {
          const s = m.event && (m.event.data ? m.event.data.new_state : m.event.new_state);
          if (!s || typeof s.entity_id !== "string" || !s.entity_id) return;
          this.core.states[s.entity_id] = s;
          this._invalidateEtag(s.entity_id);
          if (s.entity_id === "sun.sun" && typeof this.core.setDay === "function") {
            this.core.setDay(s.state === "above_horizon");
          }
          if (s.entity_id.indexOf("light.") === 0 || s.entity_id.indexOf("switch.") === 0) {
            if (typeof this.core.paintEntity === "function") this.core.paintEntity(s.entity_id);
          }
          if (typeof this.core.paintChips === "function") this.core.paintChips();
        } else if (m.type === "result") {
          const p = this._pending && this._pending[m.id];
          if (!p) return;
          delete this._pending[m.id];
          if (p.timer) clearTimeout(p.timer);
          if (m.success) p.resolve(m.result);
          else p.reject(new Error(m.error && m.error.message || "ws command failed"));
        } else if (m.type === "auth_not_required") {
          this._onWsAuthed(ws);
        }
      };
      ws.onclose = () => {
        if (isStale()) return;
        this.ws = null;
        this._wsAuthed = false;
        this._rejectPendingWS(new Error("websocket closed"));
        if (this._wsAuthFailed) return;
        if (typeof document !== "undefined" && document.hidden) return;
        if (this.isProxyBase() || !this.token) return;
        const n = this.wsRetry++;
        if (n === 3 && this.connected) this.core.setConn("live (websocket down, polling)", true);
        const dl = Math.min(3e4, 800 * Math.pow(2, Math.min(n, 6))) + Math.random() * 900;
        this.clearWsTimer();
        this._wsTimer = setTimeout(() => {
          this._wsTimer = null;
          if (this._wsGen === gen && !this._destroyed && !this._wsAuthFailed) {
            this.wsConnect();
          }
        }, dl);
      };
      ws.onerror = () => {
        if (isStale()) return;
      };
    } catch (e) {
      this.ws = null;
      this._wsAuthed = false;
      if (this.connected) this.core.setConn("live (websocket unavailable)", true);
    }
  }
  poll() {
    if (this._destroyed) return Promise.resolve();
    if (typeof document !== "undefined" && document.hidden) return Promise.resolve();
    if (this._polling) return Promise.resolve();
    var self = this;
    this.clearPollTimer();
    this.clearPollWatchdog();
    this._polling = true;
    this._pollReqGen = (this._pollReqGen || 0) + 1;
    var reqGen = this._pollReqGen;
    var wasConnected = this.connected;
    var pollGen = this._stateGen || 0;
    this._pollWatchdog = setTimeout(function() {
      if (self._destroyed || self._pollReqGen !== reqGen) return;
      self._pollWatchdog = null;
      self._pollReqGen = (self._pollReqGen || 0) + 1;
      self._polling = false;
      self._onPollFailure(new Error("states request timeout"));
    }, 10000);
    return this.fetchStates(wasConnected, reqGen).then(function(st) {
      if (self._destroyed || self._pollReqGen !== reqGen) return;
      self.clearPollWatchdog();
      self._polling = false;
      if ((self._stateGen || 0) !== pollGen) {
        self._etag = null;
        if (st !== null && Array.isArray(st) && (self._globalGen || 0) <= pollGen) {
          self._onStatesSuccess(self._mergePolledStates(st, pollGen), !wasConnected);
          return;
        }
        self._onStatesSuccess(null, !wasConnected);
        return;
      }
      self._entityGen = {};
      self._onStatesSuccess(st, !wasConnected);
    }, function(e) {
      if (self._destroyed || self._pollReqGen !== reqGen) return;
      self.clearPollWatchdog();
      self._polling = false;
      self._onPollFailure(e);
    });
  }
  refresh(eid) {
    var self = this;
    return this.api("/api/states/" + eid).then(function(s) {
      self.core.states[eid] = s;
      self._invalidateEtag(eid);
    }).catch(function() {
      self._invalidateEtag();
      return self.fetchStates(false).then(function(st) {
        if (st !== null) {
          self.core.setStates(self._statesArrayToMap(st));
        }
      });
    });
  }
  callService(dom, svc, data) {
    return this.api("/api/services/" + dom + "/" + svc, { method: "POST", body: JSON.stringify(data) });
  }
  /* ---------- server-side layout store ----------
     HA exposes no generic key/value store an integration may write, so the plan lives in a
     hidden storage-mode Lovelace dashboard (url_path "amap-layout", sidebar off, admin only)
     whose single markdown card carries the JSON. Durable across reboots and browser profile
     wipes, and every device reads the same plan. localStorage stays the offline cache. */
  static get LAYOUT_PATH() {
    return "amap-layout";
  }
  static get STORE_MARK() {
    return "amap-layout-store";
  }
  static unpack(cfg) {
    for (const v of cfg && cfg.views || [])
      for (const c of v && v.cards || []) {
        if (!c || typeof c.content !== "string" || c.content.indexOf("__kind") < 0) continue;
        try {
          const j = JSON.parse(c.content);
          if (j && j.__kind === RestBridge.STORE_MARK && validateLayout(j.layout) && j.layout.rooms.length > 0) return j;
        } catch (e) {
        }
      }
    return null;
  }
  callWS(type, extra) {
    return new Promise((resolve, reject) => {
      if (this._destroyed) return reject(new Error("bridge destroyed"));
      if (this._wsAuthFailed) return reject(new Error("websocket auth failed"));
      if (this.isProxyBase() || !this.token) return reject(new Error("websocket unavailable"));
      const send = () => {
        if (this._destroyed) return reject(new Error("bridge destroyed"));
        if (this._wsAuthFailed) return reject(new Error("websocket auth failed"));
        const ws = this.ws;
        if (!ws || ws.readyState !== 1 || !this._wsAuthed) {
          return reject(new Error("websocket not connected"));
        }
        const id = ++this._wsid;
        const timer = setTimeout(() => {
          const p = this._pending && this._pending[id];
          if (p) {
            delete this._pending[id];
            p.reject(new Error(type + " timed out"));
          }
        }, 9e3);
        if (!this._pending) this._pending = {};
        this._pending[id] = { resolve, reject, timer };
        try {
          ws.send(JSON.stringify(Object.assign({ id, type }, extra || {})));
        } catch (e) {
          delete this._pending[id];
          clearTimeout(timer);
          reject(e);
        }
      };
      if (this.ws && this.ws.readyState === 1 && this._wsAuthed) {
        send();
      } else {
        this.wsConnect();
        if (!this._wsCallTimers) this._wsCallTimers = [];
        const entry = { timer: null, send, reject };
        entry.timer = setTimeout(() => {
          const idx = this._wsCallTimers ? this._wsCallTimers.indexOf(entry) : -1;
          if (idx >= 0) this._wsCallTimers.splice(idx, 1);
          send();
        }, 1200);
        this._wsCallTimers.push(entry);
      }
    });
  }
  stamp() {
    RestBridge._storageSet("amap_layout_at", String(Date.now()));
  }
  _persistSyncedLayout(layout, successMessage, gen) {
    var self = this;
    var p;
    try {
      p = Promise.resolve(this.saveLayout(layout));
    } catch (syncErr) {
      p = Promise.reject(syncErr);
    }
    return p.then(function(res) {
      if (self._destroyed || (self._layoutGen || 0) !== gen) return res;
      if (res && res.target === "superseded") return res;
      if (successMessage && res && res.target === "ha" && self.core && self.core.toast) {
        self.core.toast(successMessage);
      }
      return res;
    }).catch(function(e) {
      if (self._destroyed || (self._layoutGen || 0) !== gen) return;
      if (self.core && self.core.toast) {
        self.core.toast("save failed: " + (e && e.message ? e.message : e), true);
      }
    });
  }
  async pullLayout() {
    if (this._destroyed || !this.connected || this._layoutPulled || this._pullingLayout) return;
    if (this._wsAuthFailed || this.isProxyBase() || !this.token) return;
    if (typeof document !== "undefined" && document.hidden) return;
    var gen = this._layoutGen || 0;
    this._pullingLayout = true;
    let cfg;
    try {
      cfg = await this.callWS("lovelace/config", { url_path: RestBridge.LAYOUT_PATH });
    } catch (e) {
      if (this._destroyed || (this._layoutGen || 0) !== gen) return;
      this._layoutErr = e.message;
      this._pullingLayout = false;
      return;
    }
    if (this._destroyed || (this._layoutGen || 0) !== gen) return;
    this._layoutPulled = true;
    this._pullingLayout = false;
    const j = RestBridge.unpack(cfg);
    const core = this.core;
    if (!j) {
      this._persistSyncedLayout(core.L, null, gen);
      return;
    }
    const storeAt = Date.parse(j.at || "") || 0;
    const localAt = parseInt(RestBridge._storageGet("amap_layout_at") || "0", 10);
    var savedLayoutRaw = localAt > storeAt + 5e3 ? RestBridge._storageGet("amap_layout") : null;
    if (savedLayoutRaw) {
      try {
        const l = JSON.parse(savedLayoutRaw);
        if (validateLayout(l) && l.rooms.length > 0) {
          core.L = l;
          if (typeof core.mergeEntities === "function") core.mergeEntities();
          if (typeof core.pruneUnmappedAnims === "function") core.pruneUnmappedAnims();
          core.paint();
          this._persistSyncedLayout(core.L, "layout newer on this panel \u2014 pushed to Home Assistant", gen);
          return;
        }
      } catch (e) {
      }
    }
    const srev = j.layout.meta && j.layout.meta.planRev || 0;
    const frev = DEFAULT.meta && DEFAULT.meta.planRev || 0;
    if (srev < frev) {
      try {
        localStorage.setItem("amap_layout_prev", JSON.stringify(j.layout));
      } catch (e) {
      }
      core.L = JSON.parse(JSON.stringify(DEFAULT));
      if (typeof core.mergeEntities === "function") core.mergeEntities();
      if (typeof core.pruneUnmappedAnims === "function") core.pruneUnmappedAnims();
      core.toast("new floor plan shipped (" + frev + "); previous layout kept as backup", true);
      core.paint();
      this._persistSyncedLayout(core.L, null, gen);
      return;
    }
    core.L = j.layout;
    if (typeof core.mergeEntities === "function") core.mergeEntities();
    if (typeof core.pruneUnmappedAnims === "function") core.pruneUnmappedAnims();
    try {
      localStorage.setItem("amap_layout", JSON.stringify(core.L));
      localStorage.setItem("amap_layout_at", String(storeAt || Date.now()));
    } catch (e) {
    }
    core.paint();
  }
  saveLayout(L) {
    try {
      localStorage.setItem("amap_layout", JSON.stringify(L));
      this.stamp();
    } catch (e) {
      return Promise.reject(e);
    }
    this.cancelPendingSave();
    if (this.isProxyBase() || !this.token) {
      return Promise.resolve({ target: "local" });
    }
    return new Promise((resolve, reject) => {
      this._saveResolve = resolve;
      this._saveT = setTimeout(() => {
        this._saveT = null;
        this._saveResolve = null;
        const body = JSON.stringify({ __kind: RestBridge.STORE_MARK, at: (/* @__PURE__ */ new Date()).toISOString(), layout: L });
        this.callWS("lovelace/config/save", {
          url_path: RestBridge.LAYOUT_PATH,
          config: { views: [{ title: "internal", cards: [{ type: "markdown", content: body }] }] }
        }).then(() => resolve({ target: "ha" })).catch(reject);
      }, 1200);
    });
  }
  static normalizeVoiceUrl(raw) {
    if (typeof raw !== "string") return "";
    const s = raw.trim().replace(/\/+$/, "");
    if (!s || /[\x00-\x1f\x7f\s]/.test(s)) return "";
    if (!/^https?:\/\/[^/\s]+/i.test(s)) return "";
    return s;
  }
  settings() {
    return {
      token: RestBridge._storageGet("amap_token") || "",
      origin: RestBridge._storageGet("amap_origin") || "",
      voiceUrl: RestBridge.normalizeVoiceUrl(RestBridge._storageGet("amap_voice") || ""),
      bmode: RestBridge._storageGet("amap_bmode") || "instant",
      status: `${this.base} \xB7 ${this.connected ? "connected, " + Object.keys(this.core.states).filter((k) => k.startsWith("light.")).length + " lights" : "not connected"}`
    };
  }
  applySettings(s) {
    if (s.token) RestBridge._storageSet("amap_token", s.token);
    else RestBridge._storageRemove("amap_token");
    if (s.origin) RestBridge._storageSet("amap_origin", s.origin);
    else RestBridge._storageRemove("amap_origin");
    if (Object.prototype.hasOwnProperty.call(s, "voiceUrl")) {
      const rawVoice = typeof s.voiceUrl === "string" ? s.voiceUrl.trim() : "";
      if (!rawVoice) {
        RestBridge._storageRemove("amap_voice");
      } else {
        const cleanVoice = RestBridge.normalizeVoiceUrl(rawVoice);
        if (cleanVoice) {
          RestBridge._storageSet("amap_voice", cleanVoice);
        } else if (this.core && this.core.toast) {
          this.core.toast("voice URL must start with http:// or https://", true);
        }
      }
    }
    RestBridge._storageSet("amap_bmode", s.bmode || "instant");
    var prevBase = this.base;
    var prevToken = this.token;
    var nextToken = s.token || RestBridge.tokenFromSession();
    var nextBase = (s.origin || location.origin).replace(/\/$/, "");
    var originChanged = nextBase !== prevBase;
    var tokenChanged = nextToken !== prevToken;
    if (originChanged || tokenChanged) {
      this.cancelPendingSave();
      this._layoutGen = (this._layoutGen || 0) + 1;
      this._layoutPulled = false;
      this._pullingLayout = false;
      if (originChanged) {
        try {
          localStorage.removeItem("amap_layout_at");
        } catch (e) {
        }
      }
    }
    this.closeWS(new Error("settings changed"));
    this.wsRetry = 0;
    this._wsAuthFailed = false;
    this.token = nextToken;
    this.base = nextBase;
    this.connect();
    if (this.core && typeof this.core.voiceInit === "function") {
      this.core.voiceInit();
    }
  }
}
class HassBridge {
  constructor(core, card) {
    this.core = core;
    this.card = card;
    this.connected = true;
    this.canSettings = false;
    this.label = "live";
  }
  callService(dom, svc, data) {
    return this.card.hass.callService(dom, svc, data);
  }
  refresh() {
    return Promise.resolve();
  }
  async saveLayout(L) {
    const urlPath = this.card.urlPath;
    const conf = await this.card.hass.callWS({ type: "lovelace/config", url_path: urlPath });
    let cards = [];
    const view0 = conf && conf.views && conf.views[0];
    if (view0) {
      if (view0.cards) {
        cards = view0.cards;
      } else if (Array.isArray(view0.sections)) {
        for (let i = 0; i < view0.sections.length; i++) {
          const sec = view0.sections[i];
          if (sec && Array.isArray(sec.cards)) {
            cards = cards.concat(sec.cards);
          }
        }
      }
    }
    const c = cards.find((x) => x && typeof x.type === "string" && x.type.indexOf("apartment-map-card") >= 0);
    if (!c) throw new Error("card not found in dashboard '" + urlPath + "'");
    c.layout = L;
    await this.card.hass.callWS({ type: "lovelace/config/save", url_path: urlPath, config: conf });
    this.card._layoutWritten = true;
  }
}
class ApartmentMapCard extends HTMLElement {
  setConfig(config) {
    this._config = config || {};
    this.style.display = "block";
    this.style.position = "relative";
    this.style.height = "100%";
    this.style.minHeight = "620px";
    this.urlPath = this._config.dashboard || history.state && history.state.view || "lovelace";
    if (!this.core) {
      this.core = new MapCore(this, { kiosk: !!this._config.kiosk });
      this.core.setBridge(new HassBridge(this.core, this));
    }
    if (this._config.layout && !this._layoutWritten) {
      this.core.L = this._config.layout;
      if (this.core.statesLoaded && typeof this.core.mergeEntities === "function") {
        this.core.mergeEntities();
      }
      if (typeof this.core.pruneUnmappedAnims === "function") {
        this.core.pruneUnmappedAnims();
      }
    }
    if (this._hass) this._push();
  }
  set hass(h) {
    this._hass = h;
    if (this.core) this._push();
  }
  get hass() {
    return this._hass;
  }
  _push() {
    const map = {};
    for (const id in this._hass.states) map[id] = this._hass.states[id];
    this.core.setStates(map);
  }
  getCardSize() {
    return 10;
  }
  connectedCallback() {
    if (this.core && this.core._destroyed && typeof this.core.rebind === "function") {
      this.core.rebind();
    }
  }
  disconnectedCallback() {
    if (this.core && typeof this.core.destroy === "function") {
      this.core.destroy();
    }
  }
}
const TAG = "apartment-map-card";
if (!customElements.get(TAG)) customElements.define(TAG, ApartmentMapCard);
(function standalone() {
  const host = document.getElementById("amap-root");
  if (!host) return;
  const q = new URLSearchParams(location.search);
  const core = new MapCore(host, { kiosk: q.get("kiosk") === "1" });
  if (q.get("layout") === "reset") {
    try {
      localStorage.removeItem("amap_layout");
    } catch (e) {
    }
  }
  try {
    const j = JSON.parse(localStorage.getItem("amap_layout") || "null");
    if (validateLayout(j) && j.rooms.length > 0) {
      core.L = j;
      if (!core.L.scenes || !core.L.scenes.length) core.L.scenes = JSON.parse(JSON.stringify(DEFAULT.scenes));
    }
  } catch (e) {
  }
  try {
    core.paint();
  } catch (e) {
    try {
      localStorage.removeItem("amap_layout");
    } catch (rmErr) {
    }
    core.L = JSON.parse(JSON.stringify(DEFAULT));
    core.paint();
    core.toast("saved layout invalid \u2014 restored default floor plan", true);
  }
  core.voiceInit();
  window.amap = { core, bridge: new RestBridge(core) };
  window.amapIntent = {
    rooms: () => core.L.rooms.map((r) => ({ id: r.id, name: r.name, lamps: core.roomLights(r.id).length })),
    lights: () => core.L.lights.map((l) => ({
      e: l.e,
      name: core.nameFor(l.e),
      on: core.isOn(l.e),
      unreachable: core.unreachable(l.e)
    })),
    toggle: (e) => core.toggle(e),
    set: (e, pct) => core.turnOn(e, pct),
    off: (e) => core.call("turn_off", { entity_id: e }),
    room: (id, pct) => core.roomAction(id, pct > 0 ? "on" : "off", pct || 0),
    scene: (name) => {
      const sc = (core.L.scenes || []).find((s) => s.name.toLowerCase() === String(name).toLowerCase());
      if (sc) core.runScene(sc);
      else core.toast("no scene named " + name, true);
    },
    allOff: () => core.allOff()
  };
  if (q.get("edit") === "1" && !core.kiosk) core.setEdit(true);
})();
