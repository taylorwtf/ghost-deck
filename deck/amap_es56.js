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
const P = {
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
.amap{position:absolute;inset:0;display:flex;flex-direction:column;background:${P.bg};color:${P.txt};
 font:13px/1.45 ui-monospace,"SF Mono",SFMono-Regular,Menlo,monospace;letter-spacing:.02em;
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
.amap .conn-pill{display:inline-flex;align-items:center;flex:0 0 auto;padding:3px 7px;border-radius:4px;
 border:1px solid ${P.line};background:${P.bg};color:${P.dim};font-size:10.5px;font-weight:600;
 letter-spacing:.08em;text-transform:uppercase;white-space:nowrap}
.amap .conn-pill .cdot{width:7px;height:7px;border-radius:50%;background:${P.faint};margin-right:5px;flex:none}
.amap .conn-pill.live{color:${P.good};border-color:rgba(94,192,138,.35)}
.amap .conn-pill.live .cdot{background:${P.good};box-shadow:0 0 6px ${P.good}}
.amap .conn-pill.warn{color:${P.lamp};border-color:rgba(242,179,61,.45);background:rgba(242,179,61,.08)}
.amap .conn-pill.warn .cdot{background:${P.lamp}}
.amap .conn-pill.bad{color:${P.bad};border-color:rgba(226,85,79,.5);background:rgba(226,85,79,.1)}
.amap .conn-pill.bad .cdot{background:${P.bad}}
.amap .conn-banner{display:flex;align-items:center;padding:6px 16px;flex:0 0 auto;
 background:#101722;border-bottom:1px solid ${P.line};z-index:5;font-size:11.5px;letter-spacing:.08em;
 text-transform:uppercase;white-space:nowrap}
.amap .conn-banner>*+*{margin-left:10px}
.amap .conn-banner.bad{background:rgba(226,85,79,.10);border-bottom-color:rgba(226,85,79,.45)}
.amap .conn-banner.warn{background:rgba(242,179,61,.08);border-bottom-color:rgba(242,179,61,.4)}
.amap .conn-banner .cdot{width:8px;height:8px;border-radius:50%;background:${P.lamp};flex:none}
.amap .conn-banner.bad .cdot{background:${P.bad}}
.amap .conn-banner .ctext{color:${P.lamp};font-weight:600}
.amap .conn-banner.bad .ctext{color:#FF9A96}
.amap .conn-banner .cspacer{flex:1 1 auto}
.amap .sim-badge{display:inline-flex;align-items:center;padding:3px 9px;border-radius:4px;
 border:1px solid ${P.bad};background:rgba(226,85,79,.22);color:#FFB2AE;font-size:11px;font-weight:700;
 letter-spacing:.12em;text-transform:uppercase}
.amap button.retry-btn{height:28px;padding:0 12px;font-size:11px;letter-spacing:.08em;
 border-color:${P.lamp};color:${P.lamp};background:rgba(242,179,61,.1)}
.amap button.retry-btn:hover{background:rgba(242,179,61,.2);border-color:${P.lamp}}
.amap .spacer{flex:1 1 auto;min-width:8px}
.amap button{font:inherit;letter-spacing:.1em;text-transform:uppercase;font-size:11.5px;color:${P.txt};
 background:transparent;border:1px solid ${P.line};border-radius:4px;padding:0 14px;height:44px;
 display:inline-flex;align-items:center;gap:7px;cursor:pointer;transition:background .15s,border-color .15s,color .15s}
.amap button:hover{border-color:${P.line2};background:${P.panel2}}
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
/* day/night tone: static class swap driven by sun.sun \u2014 never an animated filter */
.amap.day #stage{background:#0E1626}
.amap.day .room{fill-opacity:.13;stroke-opacity:.85}
.amap.day .room.lit{fill-opacity:.24}
.amap.day .furn{opacity:.65;stroke:#46596E}
/* idle ambient state: one class flip, one CSS transition \u2014 no continuous animation.
   NOTE: the .room transition below must name fill-opacity/stroke-opacity too \u2014 a bare
   opacity transition would override .room's earlier transition wholesale. */
.amap aside,.amap .chips span:not(.clk),.amap .roomlab,.amap .roomstat,.amap #gFurn{
 transition:opacity .9s ease}
.amap .room{transition:fill-opacity .18s,stroke-opacity .18s,opacity .9s ease}
.amap.idle aside,.amap.idle .chips span:not(.clk),.amap.idle .roomlab,.amap.idle .roomstat,
.amap.idle #gFurn{opacity:.25}
/* Hermes voice surface: one dot tells the whole state at a glance. The pulse runs
   only while a session is live (a 9px compositor blip, not a repaint storm). */
.amap .hermes{display:flex;align-items:center;gap:8px;background:transparent;border:1px solid #2A3A4E;
  border-radius:8px;color:#9FB2C8;font:inherit;font-size:12.5px;letter-spacing:.14em;cursor:pointer}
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
.amap #hint{padding:10px 14px;color:${P.faint};font-size:10.5px;letter-spacing:.04em;border-top:1px solid ${P.line};
 flex:0 0 auto;line-height:1.5}
.amap #sheet{position:absolute;left:0;right:0;bottom:0;background:rgba(10,14,21,.94);backdrop-filter:blur(14px);
 border-top:1px solid ${P.line2};transform:translateY(100%);transition:transform .2s cubic-bezier(.2,.7,.2,1);
 padding:18px 20px 22px;z-index:9;max-height:96%;overflow-y:auto}
.amap #sheet.show{transform:translateY(0)}
.amap #sheet .hd{display:flex;align-items:baseline;gap:12px;margin-bottom:16px;flex-wrap:wrap}
.amap #sheet .hd b{font-size:15px;letter-spacing:.14em;text-transform:uppercase;font-weight:600}
.amap #sheet .hd span{color:${P.dim};font-size:11px;letter-spacing:.08em;text-transform:uppercase}
.amap .bar{position:relative;height:62px;background:${P.panel2};border:1px solid ${P.line};border-radius:4px;
 overflow:hidden;cursor:pointer;touch-action:none}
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
.amap .swatch{flex:1 1 0;min-width:54px;height:46px;border-radius:4px;border:1px solid ${P.line};cursor:pointer;
 display:flex;align-items:flex-end;justify-content:center;padding:5px 0 6px;font-size:9px;letter-spacing:.1em;
 text-transform:uppercase;color:#05080C;font-weight:600}
.amap .swatch.w{color:${P.txt};box-shadow:inset 0 0 0 1px ${P.line2}}
.amap .swatch.sel{outline:2px solid ${P.txt};outline-offset:2px}
.amap .animsec{margin-top:14px;border-top:1px solid ${P.line};padding-top:12px}
.amap .animsec .ac{font-size:9.5px;letter-spacing:.16em;text-transform:uppercase;color:${P.dim}}
.amap .achips{display:flex;gap:6px;margin-top:9px;flex-wrap:wrap}
.amap .achip{flex:1 1 calc(20% - 5px);min-width:70px;height:34px;border:1px solid ${P.line2};border-radius:4px;
 display:flex;align-items:center;justify-content:center;font-size:9px;letter-spacing:.08em;text-transform:uppercase;
 font-weight:600;color:#F4F8FC;text-shadow:0 1px 3px rgba(0,0,0,.75);cursor:pointer}
.amap .achip.sel{outline:2px solid ${P.txt};outline-offset:2px}
.amap .achip.stop{background:${P.panel2};color:${P.bad};min-width:60px;flex:0 0 auto;padding:0 14px}
.amap #toast{position:absolute;top:16px;left:50%;transform:translateX(-50%) translateY(-6px);background:rgba(17,26,38,.96);
 border:1px solid ${P.line2};color:${P.txt};padding:9px 16px;border-radius:4px;font-size:11px;letter-spacing:.08em;
 text-transform:uppercase;opacity:0;transition:opacity .2s,transform .2s;pointer-events:none;z-index:20}
.amap #toast.show{opacity:1;transform:translateX(-50%) translateY(0)}
.amap #toast.bad{border-color:${P.bad};color:${P.bad}}
.amap dialog{background:${P.panel};color:${P.txt};border:1px solid ${P.line2};border-radius:6px;padding:20px;
 min-width:min(520px,92vw);font-family:inherit}
.amap dialog::backdrop{background:rgba(3,5,8,.7)}
.amap dialog b{letter-spacing:.16em;text-transform:uppercase;font-size:12px}
.amap dialog label{display:block;color:${P.faint};font-size:10px;letter-spacing:.14em;text-transform:uppercase;margin:14px 0 5px}
.amap dialog input,.amap dialog select,.amap dialog textarea{width:100%;background:${P.bg};color:${P.txt};
 border:1px solid ${P.line};border-radius:4px;padding:9px;font:inherit;min-height:38px;touch-action:auto}
.amap .trow{display:flex;gap:8px;margin-top:16px}
.amap .trow button{flex:1;justify-content:center}
@media (max-width:1100px){.amap aside{display:none}}
`;
const SKELETON = `
<header>
  <div class="brand"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round"><path d="M3 21V7l9-4 9 4v14"/><path d="M9 21v-6h6v6"/></svg><span class="ttl"></span></div>
  <div class="chips" id="chips"></div>
  <span class="conn-pill" id="connBadge"><span class="cdot"></span><span id="connPillText"></span></span>
  <button id="bHermes" class="hermes" title="Hermes voice \u2014 hold the Windows key on this panel to speak">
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
<div class="conn-banner hide" id="connBanner">
  <span class="cdot"></span>
  <span class="ctext" id="connText"></span>
  <span class="sim-badge hide" id="simBadge" title="Backend disconnected \u2014 displayed states are simulated locally">SIMULATED</span>
  <span class="cspacer"></span>
  <button id="bRetry" class="retry-btn hide" title="Retry backend connection now">Retry now</button>
</div>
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
  <input id="origin" placeholder="http://192.168.0.127:8123" autocapitalize="none">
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
class MapCore {
  constructor(root, opts) {
    opts = opts || {};
    this.kiosk = !!opts.kiosk;
    this.EDIT = false;
    this.states = {};
    this.L = JSON.parse(JSON.stringify(DEFAULT));
    this.ha = null;
    this.anims = /* @__PURE__ */ new Map();
    this._animsPending = true;
    this.root = root;
    this.undoStack = [];
    this.VB = { x: -25, y: -25, w: 1400, h: 850 };
    this.BASE = { x: -25, y: -25, w: 1400, h: 850 };
    this.build();
    this.paint();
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
    this.clock();
    setInterval(() => this.clock(), 1e4);
    this.lastAct = Date.now();
    this.wrap.addEventListener("pointerdown", () => this.wake(), true);
    setInterval(() => {
      this.wrap.classList.toggle("idle", Date.now() - this.lastAct > 5 * 60 * 1e3);
    }, 3e4);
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
    this.setConn(bridge ? bridge.label : "no backend", false, {
      state: bridge && bridge.connState || (bridge && bridge.sim ? "offline" : "live"),
      sim: !!(bridge && bridge.sim)
    });
  }
  setConn(t, warn, meta) {
    this.connLabel = t;
    this.connWarn = !!warn;
    this.connMeta = meta || {};
    this.updateConnBar();
    this.paintChips();
  }
  updateConnBar() {
    const badge = this.el("#connBadge");
    const pillTxt = this.el("#connPillText");
    const banner = this.el("#connBanner");
    const txt = this.el("#connText");
    const sim = this.el("#simBadge");
    const retry = this.el("#bRetry");
    if (!badge || !txt) return;
    const meta = this.connMeta || {};
    const isSim = meta.sim !== undefined ? !!meta.sim : !!(this.ha && this.ha.sim);
    const state = meta.state || (this.connWarn ? "warn" : (this.connLabel === "live" ? "live" : "connecting"));
    const isBad = state === "auth_failed" || meta.kind === "offline";
    const isLive = state === "live" && !this.connWarn && !isSim;
    const shortLabel = isLive ? "LIVE"
      : state === "auth_failed" ? "AUTH"
      : state === "stale" ? "STALE"
      : state === "reconnecting" ? "RETRY"
      : state === "offline" ? "OFFLINE"
      : "CONN";
    if (pillTxt) pillTxt.textContent = shortLabel;
    txt.textContent = this.connLabel || "";
    badge.classList.remove("live", "warn", "bad");
    if (isLive) badge.classList.add("live");
    else if (isBad) badge.classList.add("bad");
    else if (this.connWarn || isSim || state === "stale" || state === "reconnecting") badge.classList.add("warn");
    if (banner) {
      const showBanner = !isLive && (this.connWarn || isSim || state === "stale" || state === "reconnecting" || state === "auth_failed");
      banner.classList.toggle("hide", !showBanner);
      banner.classList.remove("warn", "bad");
      if (showBanner) banner.classList.add(isBad ? "bad" : "warn");
    }
    if (sim) sim.classList.toggle("hide", !isSim);
    if (retry) {
      const canRetry = !!(this.ha && typeof this.ha.retryNow === "function") &&
        (!!meta.canRetry || this.connWarn || isSim || state === "stale" || state === "reconnecting" || state === "auth_failed");
      retry.classList.toggle("hide", !canRetry);
    }
  }
  promptAuth(reason) {
    this.toast(reason || "Authentication failed \u2014 check credentials", true);
    if (!this.ha || !this.ha.canSettings || this.kiosk) return;
    const dlg = this.el("#dlgSettings");
    if (!dlg) return;
    if (this.ha.settings) {
      const s = this.ha.settings();
      this.el("#tok").value = s.token || "";
      this.el("#origin").value = s.origin || "";
      this.el("#bmode").value = s.bmode || "instant";
      this.el("#connState").textContent = reason || s.status;
    }
    try {
      if (!dlg.open) dlg.showModal();
    } catch (e) {
    }
  }
  /* ---------- voice surface (hermes bridge, via the panel-local status relay) ---------- */
  voiceInit() {
    this.voiceUrl = localStorage.getItem("amap_voice") || "http://172.20.10.5:8321";
    this._vReply = "";
    this._vState = "offline";
    const b = this.el("#bHermes");
    if (!b) return;
    const art = localStorage.getItem("amap_icon");
    b.querySelector(".hico").innerHTML = art ? '<img src="' + art + '" alt="">' : "\u25C7";
    b.onclick = () => fetch(
      this.voiceUrl + "/hold",
      { method: "POST", body: JSON.stringify({ on: this._vState !== "listening" }) }
    ).catch(() => {
    });
    setInterval(() => this.voicePoll(), 1500);
  }
  voicePoll() {
    const b = this.el("#bHermes");
    if (!b) return;
    fetch(this.voiceUrl + "/status").then((r) => r.json()).then((st) => this.voiceState(b, st.state, st.reply)).catch(() => this.voiceState(b, "offline", null));
  }
  voiceState(b, st, reply) {
    this._vState = st || "offline";
    b.classList.remove("st-idle", "st-listening", "st-transcribing", "st-thinking", "st-speaking", "st-offline");
    b.classList.add("st-" + this._vState);
    b.querySelector(".htx").textContent = {
      idle: "HERMES",
      listening: "LISTENING",
      transcribing: "HEARING",
      thinking: "THINKING",
      speaking: "SPEAKING",
      offline: "OFFLINE"
    }[this._vState] || "HERMES";
    if (reply && reply !== this._vReply) {
      this._vReply = reply;
      this.toast("HERMES: " + reply);
    }
  }
  clock() {
    const d = /* @__PURE__ */ new Date();
    this.clockText = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    if (this.ha && typeof this.ha.refreshConnLabel === "function") this.ha.refreshConnLabel();
    this.paintChips();
  }
  /* ---------- state ---------- */
  setStates(states) {
    this.states = states;
    this.statesLoaded = true;
    this.mergeEntities();
    const sun = this.states["sun.sun"];
    if (sun) this.setDay(sun.state === "above_horizon");
    if (this._animsPending) this.restoreAnims();
    this.paint();
  }
  /* a lamp the backend has never reported cannot be commanded — mass actions skip it
     (positions stay on the map so nothing is lost if the entity comes back) */
  live(e) {
    return !this.statesLoaded || !!this.states[e];
  }
  nameFor(e) {
    const s = this.states[e];
    return s && s.attributes.friendly_name || KNOWN[e] || e.split(".").pop();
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
    return !!(a && a.reachable === false);
  }
  brightness(e) {
    const a = this.states[e] && this.states[e].attributes;
    return a && a.brightness ? Math.round(a.brightness / 2.55) : 0;
  }
  kelvin(e) {
    const a = this.states[e] && this.states[e].attributes;
    return a && (a.color_temp_kelvin || a.color_temp) || null;
  }
  /* Capability gates. supported_color_modes is the only honest test: a Hue White reports
     ["brightness"], and sending it kelvin or hs_color is a silent no-op at the bulb. */
  modes(e) {
    const a = this.states[e] && this.states[e].attributes;
    return a && a.supported_color_modes || [];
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
    if (!this.undoStack.length) return this.toast("nothing to undo");
    this.L = JSON.parse(this.undoStack.pop());
    if (!this.undoStack.length) this.el("#bUndo").classList.add("hide");
    if (this.EDIT) this.el("#hint").textContent = HINT_EDIT;
    this.gGuides.innerHTML = "";
    this.save();
    this.paint();
  }
  save() {
    if (this.ha && this.ha.saveLayout) {
      Promise.resolve(this.ha.saveLayout(this.L)).then(() => this.toast("layout saved to Home Assistant")).catch((e) => this.toast("save failed: " + e.message, true));
    } else {
      localStorage.setItem("amap_layout", JSON.stringify(this.L));
    }
  }
  /* ---------- services ---------- */
  async call(svc, data) {
    if (data.entity_id && this.anims.has(data.entity_id)) this.stopAnim(data.entity_id);
    return this._svc(svc, data);
  }
  async _svc(svc, data) {
    const dom = data.entity_id.split(".")[0];
    if (!this.ha || this.ha.sim) {
      const s = this.states[data.entity_id] || (this.states[data.entity_id] = { entity_id: data.entity_id, state: "off", attributes: {} });
      if (svc === "turn_on") {
        s.state = "on";
        s.attributes.brightness = data.brightness == null ? s.attributes.brightness || 200 : data.brightness;
      }
      if (svc === "turn_on" && data.hs_color) s.attributes.hs_color = data.hs_color;
      if (svc === "turn_off") {
        s.state = "off";
        delete s.attributes.brightness;
      }
      this.paintEntity(data.entity_id);
      this.paintTray();
      this.paintChips();
      return true;
    }
    try {
      await this.ha.callService(dom, svc, data);
      if (this.ha.refresh) await this.ha.refresh(data.entity_id);
      this.paintEntity(data.entity_id);
      this.paintTray();
      this.paintChips();
      return true;
    } catch (e) {
      this.toast(this.nameFor(data.entity_id) + ": " + (e.message || e), true);
      return false;
    }
  }
  async turnOn(e, pct, kelvinV, colorV) {
    if (pct <= 0) return this.call("turn_off", { entity_id: e });
    const d = { entity_id: e, brightness: Math.max(1, Math.round(pct * 2.55)) };
    if (kelvinV && this.canTemp(e)) d.kelvin = kelvinV;
    if (colorV && this.canColor(e)) d.hs_color = [Math.round(colorV[0]), Math.round(Math.max(0, Math.min(100, colorV[1])))];
    if (localStorage.getItem("amap_bmode") === "transition") d.transition = 0.4;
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
    const sh = this.el("#sheet");
    if (sh) sh.querySelectorAll(".swatch").forEach((b) => b.classList.toggle(
      "sel",
      +b.dataset.hue === Math.round(this.sheetH) && +b.dataset.sat === Math.round(this.sheetS)
    ));
  }
  /* One colour command, from either bar or a swatch. Picking a colour on an off lamp
     turns it on: a slider that does nothing until you also press On reads as broken. */
  pickHs(e, h, sv) {
    if (!this.canColor(e)) return this.toast(this.nameFor(e) + " has no colour control", true);
    this.sheetH = (h % 360 + 360) % 360;
    this.sheetS = Math.max(0, Math.min(100, sv));
    this.sheetK = null;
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
    const all = this.roomLights(roomId).map((l) => l.e);
    const list = all.filter((e) => this.live(e) && !this.unreachable(e));
    const skipped = all.length - list.length;
    if (!list.length) return this.toast("no controllable lamps in " + r.name, true);
    for (const e of list) {
      if (what === "off") await this.call("turn_off", { entity_id: e });
      else await this.turnOn(e, pct);
    }
    this.toast(r.name + " \xB7 " + (what === "off" ? "off" : pct + "%") + " \xB7 " + list.length + " lamps" + (skipped ? " (" + skipped + " unknown/unreachable, skipped)" : ""));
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
    const pr = ANIMS.find((a) => a.id === id);
    if (!pr) return;
    if (!this.live(e) || this.unreachable(e)) {
      if (!silent) this.toast(this.nameFor(e) + " is unreachable \u2014 not animating", true);
      return;
    }
    if (this.anims.has(e)) this.stopAnim(e);
    if (off == null) {
      let n = 0;
      this.anims.forEach((j2) => {
        if (j2.pr.id === id) n++;
      });
      off = +(n * 0.6180339887 % 1).toFixed(4);
    }
    const j = { pr, off: +off, bad: 0, busy: false };
    j.timer = setInterval(() => this.stepAnim(e), Math.max(300, pr.tick * 1e3));
    this.anims.set(e, j);
    this.persistAnims();
    this.stepAnim(e);
    if (!silent) this.toast(this.nameFor(e) + " \xB7 " + pr.n + " \xB7 " + pr.tick + "s cadence \xB7 " + pr.per + "s loop");
    this.refreshAnimChips();
  }
  async stepAnim(e) {
    const j = this.anims.get(e);
    if (!j || j.busy) return;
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
    const ok = await this._svc("turn_on", d);
    const jj = this.anims.get(e);
    if (!jj) return;
    jj.busy = false;
    jj.bad = ok ? 0 : jj.bad + 1;
    if (jj.bad >= 3) this.stopAnim(e, this.nameFor(e) + ": 3 commands failed \u2014 " + j.pr.n + " stopped", true);
  }
  stopAnim(e, msg, bad) {
    const j = this.anims.get(e);
    if (!j) return;
    clearInterval(j.timer);
    this.anims.delete(e);
    this.persistAnims();
    if (msg) this.toast(msg, bad);
    this.refreshAnimChips();
  }
  /* Jobs are per-client browser timers, so they are stored per client (localStorage),
     never in the shared layout store — two screens both animating the same lamp is one
     lamp physically; whoever starts last owns it. An entry whose bulb is offline at load
     time is kept, not deleted: the deck reload heartbeat retries it automatically. */
  persistAnims() {
    try {
      const o = {};
      this.anims.forEach((j, e) => o[e] = { id: j.pr.id, off: j.off });
      if (Object.keys(o).length) localStorage.setItem("amap_anims", JSON.stringify(o));
      else localStorage.removeItem("amap_anims");
    } catch (e) {
    }
  }
  restoreAnims() {
    this._animsPending = false;
    let o = null;
    try {
      o = JSON.parse(localStorage.getItem("amap_anims") || "null");
    } catch (e) {
    }
    if (!o || typeof o !== "object") return;
    let n = 0;
    const left = {};
    for (const e in o) {
      if (!o[e] || this.anims.has(e)) continue;
      this.startAnim(e, o[e].id, o[e].off, true);
      if (this.anims.has(e)) n++;
      else left[e] = o[e];
    }
    if (Object.keys(left).length) {
      try {
        const cur = JSON.parse(localStorage.getItem("amap_anims") || "{}");
        for (const e in left) if (!(e in cur)) cur[e] = left[e];
        localStorage.setItem("amap_anims", JSON.stringify(cur));
      } catch (e) {
      }
    }
    if (n) this.toast("resumed " + n + " animation" + (n > 1 ? "s" : "") + " from this browser session");
  }
  animSectionHtml(e) {
    const allow = ANIMS.filter((a) => !a.color || this.canColor(e));
    return `<div class="animsec"><div class="ac">Animation</div><div class="achips">` + allow.map((a) => `<div class="achip${this.anims.has(e) && this.anims.get(e).pr.id === a.id ? " sel" : ""}" data-anim="${a.id}" style="background:linear-gradient(90deg,${a.g[0]},${a.g[1]})">${a.n}</div>`).join("") + `<div class="achip stop${this.anims.has(e) ? "" : " hide"}" data-anim="stop">Stop</div></div></div>`;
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
    this.paintGrid();
    this.paintRooms();
    this.paintFurn();
    this.paintDoors();
    this.paintLamps();
    this.paintTray();
    this.paintScenes();
    this.paintChips();
  }
  roomColor(r) {
    return P.rooms[r.id] || "#3E5468";
  }
  /* brightness-weighted RGB mean of what a room's lamps actually emit — drives the GI
     bounce fill and nothing else. Cheap: called once per room per paint. */
  roomBlend(rid) {
    let w = 0, R = 0, G = 0, B = 0;
    for (const l of this.roomLights(rid)) {
      if (!this.isOn(l.e)) continue;
      const b = Math.max(10, this.brightness(l.e)) / 100;
      const hxv = this.lampHex(l.e) || P.lamp;
      const rr = parseInt(hxv.slice(1, 3), 16), gg = parseInt(hxv.slice(3, 5), 16), bb = parseInt(hxv.slice(5, 7), 16);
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
    const g = this.gRooms;
    g.innerHTML = "";
    Array.from(this.gDefs.childNodes).forEach((n) => {
      if (n.id.startsWith("clip-")) this.gDefs.removeChild(n);
    });
    this.L.rooms.forEach((r) => {
      const cp = this.el0("clipPath", { id: "clip-" + r.id });
      cp.appendChild(this.el0("polygon", { points: r.p.map((p) => p.join(",")).join(" ") }));
      this.gDefs.appendChild(cp);
    });
    this.L.rooms.forEach((r) => {
      const tot = this.roomLights(r.id), lit = tot.filter((l) => this.isOn(l.e));
      const unreach = tot.filter((l) => this.unreachable(l.e));
      const pts = r.p.map((p) => p.join(",")).join(" ");
      g.appendChild(this.el0("polygon", {
        points: pts,
        class: "room" + (lit.length ? " lit" : "") + (this.EDIT && this.selected === r.id ? " sel" : ""),
        fill: this.roomColor(r),
        stroke: this.roomColor(r),
        "data-room": r.id
      }));
      g.appendChild(this.el0("polygon", { points: pts, class: "roomtex", fill: "url(#floorDither)" }));
      const gi = lit.length ? this.roomBlend(r.id) : null;
      if (gi) {
        const avgB = lit.reduce((a, l) => a + this.brightness(l.e), 0) / lit.length / 100;
        g.appendChild(this.el0("polygon", {
          points: pts,
          class: "gi",
          fill: gi,
          opacity: (0.05 + 0.1 * avgB).toFixed(3)
        }));
      }
      const c = this.centroid(r.p);
      const avg = lit.length ? Math.round(lit.reduce((a, l) => a + this.brightness(l.e), 0) / lit.length) : 0;
      const t = this.el0("text", { x: c.x, y: c.y - 6, class: "roomlab" + (lit.length ? " lit" : ""), "text-anchor": "middle" });
      t.textContent = r.name;
      const s = this.el0("text", { x: c.x, y: c.y + 18, class: "roomstat" + (lit.length ? " lit" : ""), "text-anchor": "middle" });
      s.textContent = this.EDIT ? tot.length + " lamps" : lit.length ? lit.length + "/" + tot.length + " \xB7 " + avg + "%" : unreach.length && unreach.length === tot.length ? tot.length + " no link" : "0/" + tot.length;
      g.appendChild(t);
      g.appendChild(s);
    });
    if (this.EDIT) {
      const ge = this.gEdit;
      ge.innerHTML = "";
      this.nodes().forEach((n) => ge.appendChild(this.el0("rect", {
        x: n.x - 6,
        y: n.y - 6,
        width: 12,
        height: 12,
        rx: 2,
        class: "vtx" + (n.refs.length > 1 ? " shared" : ""),
        "data-node": n.key
      })));
    } else {
      this.gEdit.innerHTML = "";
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
  paintLamps() {
    const gh = this.gHalo, gl = this.gLamps;
    gh.innerHTML = "";
    gl.innerHTML = "";
    const defs = this.gDefs;
    Array.from(defs.childNodes).forEach((n) => {
      if (n.id.startsWith("glow-")) defs.removeChild(n);
    });
    if (!this._onPrev) this._onPrev = {};
    this.L.lights.forEach((l) => {
      const on = this.isOn(l.e), b = this.brightness(l.e) / 100;
      const ur = this.unreachable(l.e);
      const c = on ? this.lampHex(l.e) : null;
      const col = c || P.lamp;
      const room = this.roomAt(l.x, l.y);
      const clip = room ? { "clip-path": "url(#clip-" + room.id + ")" } : {};
      if (on && !ur) {
        const gid = "glow-" + l.e;
        const grad = this.el0("radialGradient", { id: gid });
        grad.appendChild(this.el0("stop", { offset: "0%", "stop-color": col, "stop-opacity": (0.26 + 0.3 * b).toFixed(3) }));
        grad.appendChild(this.el0("stop", { offset: "55%", "stop-color": col, "stop-opacity": (0.1 + 0.13 * b).toFixed(3) }));
        grad.appendChild(this.el0("stop", { offset: "100%", "stop-color": col, "stop-opacity": "0" }));
        defs.appendChild(grad);
        if (l.kind === "linear") {
          gh.appendChild(this.el0("ellipse", __spreadValues({
            cx: l.x,
            cy: l.y,
            rx: (120 + 200 * b).toFixed(1),
            ry: (45 + 70 * b).toFixed(1),
            class: "halo",
            fill: "url(#" + gid + ")"
          }, clip)));
          gh.appendChild(this.el0("ellipse", __spreadValues({
            cx: l.x,
            cy: l.y,
            rx: (34 + 34 * b).toFixed(1),
            ry: (13 + 8 * b).toFixed(1),
            class: "halo",
            fill: col,
            opacity: (0.14 + 0.14 * b).toFixed(3)
          }, clip)));
        } else {
          gh.appendChild(this.el0("circle", __spreadValues({
            cx: l.x,
            cy: l.y,
            r: (60 + 190 * b).toFixed(1),
            class: "halo",
            fill: "url(#" + gid + ")"
          }, clip)));
          gh.appendChild(this.el0("circle", __spreadValues({
            cx: l.x,
            cy: l.y,
            r: (15 + 11 * b).toFixed(1),
            class: "halo",
            fill: col,
            opacity: (0.16 + 0.16 * b).toFixed(3)
          }, clip)));
        }
      }
      if (!!this._onPrev[l.e] !== !!on && !ur) {
        this._onPrev[l.e] = on;
        const pc = this.el0("circle", {
          cx: l.x,
          cy: l.y,
          r: 12,
          class: "pulse",
          fill: "none",
          stroke: on ? col : P.off,
          "stroke-width": 3,
          "stroke-opacity": 0
        });
        const ar = this.el0("animate", { attributeName: "r", from: 12, to: 44, dur: "0.55s", begin: "indefinite", fill: "freeze" });
        const ao = this.el0("animate", {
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
      } else if (ur) {
        this._onPrev[l.e] = false;
      }
      const g = this.el0("g", { class: "lamp" + (on && !ur ? " lit" : "") + (c ? " colour" : "") + (ur ? " unreach" : "") + (this.sheetE === l.e ? " sel" : ""), "data-light": l.e });
      g.appendChild(this.el0("circle", { cx: l.x, cy: l.y, r: 30, fill: "transparent", stroke: "none" }));
      g.appendChild(this.el0("circle", __spreadValues({ cx: l.x, cy: l.y, r: 13, class: "ring" }, c && !ur ? { style: "stroke:" + c } : {})));
      if (on && !ur) {
        const C = 2 * Math.PI * 19, dash = (b * C).toFixed(1);
        g.appendChild(this.el0("circle", __spreadValues({
          cx: l.x,
          cy: l.y,
          r: 19,
          class: "arc",
          transform: `rotate(-90 ${l.x} ${l.y})`,
          "stroke-dasharray": dash + " " + C.toFixed(1)
        }, c ? { style: "stroke:" + c } : {})));
      }
      g.appendChild(this.el0("circle", __spreadValues({ cx: l.x, cy: l.y, r: on && !ur ? 5 : 3.5, class: "core" }, c && !ur ? { style: "fill:" + c } : {})));
      const t = this.el0("text", { x: l.x, y: l.y + 36, class: "lbl" + (ur ? " off-marks" : ""), "text-anchor": "middle" });
      t.textContent = this.nameFor(l.e) + (ur ? " \xB7 no link" : on ? " " + this.brightness(l.e) + "%" : "");
      g.appendChild(t);
      gl.appendChild(g);
    });
  }
  paintEntity(e) {
    this.paintLamps();
    this.paintRooms();
  }
  paintTray() {
    if (this.EDIT) return this.buildTrayEdit();
    const tray = this.el("#tray");
    tray.innerHTML = "";
    this.el("#trayTitle").textContent = "Lights";
    const groups = {};
    this.L.lights.forEach((l) => {
      const r = this.roomAt(l.x, l.y);
      const k = r ? r.name : "Unplaced";
      (groups[k] = groups[k] || []).push(l);
    });
    Object.keys(groups).forEach((k) => {
      const grp = groups[k];
      const glit = grp.filter((l) => this.isOn(l.e)).length;
      const h = document.createElement("h2");
      h.textContent = k + (this.EDIT ? "" : " \xB7 " + glit + "/" + grp.length);
      tray.appendChild(h);
      grp.forEach((l) => {
        const ur = this.unreachable(l.e), on = this.isOn(l.e) && !ur, b = this.brightness(l.e), c = on ? this.lampHex(l.e) : null;
        const d = document.createElement("div");
        d.className = "item";
        d.dataset.light = l.e;
        d.innerHTML = `<span class="sw ${on ? "on" : ""}"${on ? ` style="background:${c || P.lamp};box-shadow:0 0 9px ${c || P.lamp}"` : ""}></span><span class="nm">${this.nameFor(l.e)}</span><span class="sub" style="${ur ? "color:" + P.lamp : ""}">${ur ? "no link" : on ? b + "%" : "off"}</span>` + (on ? `<span class="lvl" style="width:${b}%;background:${c || P.lamp}"></span>` : "");
        tray.appendChild(d);
      });
    });
  }
  paintScenes() {
    const box = this.el("#sceneBtns");
    box.innerHTML = "";
    (this.L.scenes || []).forEach((sc) => {
      const b = document.createElement("button");
      b.className = "scene";
      b.innerHTML = (sc.name === "Goodnight" ? ICON.moon : ICON.film) + "<span>" + sc.name + "</span>";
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
    if (!this.el("#chips")) return;
    const out = [];
    out.push(`<span class="clk">${this.clockText || ""}</span>`);
    const w = this.states["weather.home"];
    if (w && w.state && !w.state.startsWith("unavailable")) {
      const a = w.attributes || {};
      const bits = [`${w.state} <b>${Math.round(a.temperature)}${a.temperature_unit || ""}</b>`];
      if (a.humidity != null) bits.push(`hm <b>${Math.round(a.humidity)}%</b>`);
      if (a.wind_speed != null) bits.push(`wind <b>${Math.round(a.wind_speed)}${a.wind_speed_unit || ""}</b>`);
      out.push(`<span>${bits.join(" \xB7 ")}</span>`);
    }
    const dusk = this.hmOf("sensor.sun_next_dusk");
    if (dusk) out.push(`<span>dusk <b>${dusk}</b></span>`);
    const list = this.states["todo.shopping_list"];
    if (list && /^\d+$/.test(list.state) && list.state !== "0")
      out.push(`<span>list <b>${list.state}</b></span>`);
    const home = Object.keys(this.states).filter((k) => k.startsWith("person.")).filter((k) => this.states[k].state === "home").length;
    if (home) out.push(`<span><b>${home}</b> home</span>`);
    const on = this.L.lights.filter((l) => this.isOn(l.e) && !this.unreachable(l.e)).length;
    out.push(`<span><b>${on}</b>/${this.L.lights.length} lights</span>`);
    const ur = this.L.lights.filter((l) => this.unreachable(l.e)).length;
    if (ur) out.push(`<span class="warn">${ur} no link</span>`);
    this.el("#chips").innerHTML = out.join("");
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
    return this.VB.w / this.svg.clientWidth;
  }
  bindPointer() {
    const svg = this.svg;
    svg.addEventListener("contextmenu", (ev) => {
      const lamp = ev.target.closest("g[data-light]");
      if (!lamp) return;
      ev.preventDefault();
      this.openLightSheet(lamp.dataset.light);
    });
    svg.addEventListener("pointerdown", (ev) => {
      if (ev.button === 2) return;
      const vtx = ev.target.closest("rect.vtx");
      if (vtx) {
        const n = this.nodes().get(vtx.dataset.node);
        this.act = { kind: "vtx", refs: n ? n.refs.map((r) => ({ room: r.room, i: r.i })) : [] };
        this.cap(svg, ev);
        return;
      }
      const lamp = ev.target.closest("g[data-light]");
      const room = ev.target.closest("polygon.room");
      this.act = {
        kind: lamp ? "lamp" : room ? "room" : "bg",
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
        this.act.b0 = this.brightness(lamp.dataset.light) || 100;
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
      if (!a) return;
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
        else if (a.kind === "lamp" && Math.abs(dy) > 10 && Math.abs(dy) > Math.abs(dx)) {
          a.mode = "bright";
          this.startRing(a.e, a.b0);
        } else a.mode = "pan";
        a.vx = this.VB.x;
        a.vy = this.VB.y;
      }
      if (a.kind === "vtx") {
        this.dragVertex(a, this.toWorld(ev));
        return;
      }
      if (a.mode === "move") {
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
        this.el("#hint").innerHTML = `<b style="color:${P.ui}">${this.nameFor(a.e)}</b> ${l.x}, ${l.y} \xB7 ` + (r ? r.name : "outside every room \u2014 will show as unplaced");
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
    const finish = (ev) => {
      const a = this.act;
      this.act = null;
      this.wrap.querySelectorAll("g.lamp.press").forEach((x) => x.classList.remove("press"));
      if (a && a.hold) clearTimeout(a.hold);
      if (!a) return;
      if (a.kind === "vtx") {
        this.gGuides.innerHTML = "";
        this.el("#hint").textContent = HINT_EDIT;
        if (a.pushed) {
          this.save();
          this.paint();
        }
        return;
      }
      if (a.mode === "bright") {
        this.endRing(a.e);
        return;
      }
      if (a.mode === "move") {
        this.el("#hint").textContent = HINT_EDIT;
        if (a.pushed) {
          this.save();
          this.paint();
        }
        return;
      }
      if (a.moved) return;
      if (Date.now() - a.t0 > 700) return;
      if (a.kind === "lamp") {
        if (this.EDIT) this.openLightSheet(a.e);
        else this.toggle(a.e);
      } else if (a.kind === "room") {
        if (this.EDIT) {
          this.selected = a.room;
          this.paint();
        } else this.openRoomSheet(a.room);
      } else if (!this.EDIT) this.closeSheet();
      else {
        this.selected = null;
        this.paint();
      }
    };
    svg.addEventListener("pointerup", finish);
    svg.addEventListener("pointercancel", finish);
    svg.addEventListener("wheel", (ev) => {
      ev.preventDefault();
      const w = this.toWorld(ev), k = ev.deltaY > 0 ? 1.12 : 0.89;
      this.VB.w = Math.max(320, Math.min(3200, this.VB.w * k));
      this.VB.h = this.VB.w * this.BASE.h / this.BASE.w;
      this.VB.x = w.x - (w.x - this.VB.x) * k;
      this.VB.y = w.y - (w.y - this.VB.y) * k;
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
  applyVB() {
    this.svg.setAttribute("viewBox", `${this.VB.x} ${this.VB.y} ${this.VB.w} ${this.VB.h}`);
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
    if (!a.pushed) {
      this.pushUndo();
      a.pushed = true;
    }
    const g = this.grid(), tol = g * 0.5;
    const touched = new Set(a.refs.map((r) => r.room));
    let x = Math.round(w.x / g) * g, y = Math.round(w.y / g) * g;
    const guides = [];
    let bx = null, by = null;
    this.L.rooms.forEach((o) => {
      if (touched.has(o.id)) return;
      o.p.forEach((p) => {
        if (bx === null || Math.abs(p[0] - w.x) < Math.abs(bx - w.x)) bx = p[0];
        if (by === null || Math.abs(p[1] - w.y) < Math.abs(by - w.y)) by = p[1];
      });
    });
    if (bx !== null && Math.abs(bx - w.x) < tol) {
      x = bx;
      guides.push([bx, -100, bx, 940]);
    }
    if (by !== null && Math.abs(by - w.y) < tol) {
      y = by;
      guides.push([-100, by, 1400, by]);
    }
    const lim = this.refLimits(a.refs, touched, g);
    x = Math.max(lim.x0, Math.min(lim.x1, x));
    y = Math.max(lim.y0, Math.min(lim.y1, y));
    let anyRect = false;
    a.refs.forEach((ref) => {
      const room = this.L.rooms.find((r) => r.id === ref.room);
      if (!room) return;
      const wasRect = this.isRect(room.p), old = room.p[ref.i];
      anyRect = anyRect || wasRect;
      room.p[ref.i] = [x, y];
      if (wasRect) {
        room.p.forEach((p, i) => {
          if (i === ref.i) return;
          const np = [p[0], p[1]];
          if (Math.abs(p[0] - old[0]) < 1) np[0] = x;
          if (Math.abs(p[1] - old[1]) < 1) np[1] = y;
          room.p[i] = np;
        });
      }
    });
    const gg = this.gGuides;
    gg.innerHTML = "";
    guides.forEach((v) => gg.appendChild(this.el0("line", { x1: v[0], y1: v[1], x2: v[2], y2: v[3], class: "guide" })));
    const ct = this.el0("text", { x, y: y - 14, class: "coord", "text-anchor": "middle" });
    ct.textContent = x + ", " + y;
    gg.appendChild(ct);
    this.paint();
    this.el("#hint").innerHTML = `<b style="color:${P.ui}">${x}, ${y}</b> \xB7 grid ${g} \xB7 ` + (a.refs.length > 1 ? a.refs.length + " rooms share this corner" : "1 room") + (anyRect ? " \xB7 rectangle locked" : " \xB7 freeform");
  }
  refLimits(refs, touched, g) {
    let x0 = -100, x1 = 1400, y0 = -100, y1 = 940;
    this.L.rooms.forEach((r) => {
      if (!touched.has(r.id)) return;
      refs.filter((ref) => ref.room === r.id).forEach((ref) => {
        const p = r.p[ref.i];
        if (!p) return;
        const xs = r.p.filter((q, i) => i !== ref.i).map((q) => q[0]).filter((v) => Math.abs(v - p[0]) > 1);
        const ys = r.p.filter((q, i) => i !== ref.i).map((q) => q[1]).filter((v) => Math.abs(v - p[1]) > 1);
        if (xs.length) {
          const lo = Math.min(...xs), hi = Math.max(...xs);
          if (p[0] <= lo) x1 = Math.min(x1, hi - g);
          else x0 = Math.max(x0, lo + g);
        }
        if (ys.length) {
          const lo = Math.min(...ys), hi = Math.max(...ys);
          if (p[1] <= lo) y1 = Math.min(y1, hi - g);
          else y0 = Math.max(y0, lo + g);
        }
      });
    });
    return { x0, x1, y0, y1 };
  }
  /* ---------- brightness ring ---------- */
  startRing(e) {
    this.ringOn = true;
  }
  setRing(e, pct) {
    this.ringPct = pct;
    const g = this.gLamps.querySelector(`[data-light="${window.CSS.escape(e)}"]`);
    if (!g) return;
    let arc = g.querySelector(".dragarc");
    const l = this.L.lights.find((x) => x.e === e);
    if (!arc) {
      arc = this.el0("circle", { class: "dragarc arc", cx: l.x, cy: l.y, r: 26 });
      g.appendChild(arc);
    }
    const C = 2 * Math.PI * 26;
    arc.setAttribute("stroke-dasharray", (pct / 100 * C).toFixed(1) + " " + C.toFixed(1));
    arc.setAttribute("transform", `rotate(-90 ${l.x} ${l.y})`);
    this.el("#hint").innerHTML = `<b style="color:${P.lamp}">${this.nameFor(e)} ${pct}%</b> \xB7 release to apply`;
  }
  endRing(e) {
    const pct = this.ringPct;
    this.ringOn = false;
    this.ringPct = null;
    this.paint();
    this.el("#hint").textContent = this.EDIT ? HINT_EDIT : HINT_LIVE;
    if (pct == null) return;
    if (pct <= 0) this.call("turn_off", { entity_id: e });
    else this.turnOn(e, pct);
  }
  /* ---------- sheets ---------- */
  openLightSheet(e) {
    this.sheetE = e;
    this.sheetK = this.canTemp(e) ? this.kelvin(e) : null;
    const seed = this.hsOf(e);
    this.sheetH = seed ? seed[0] : 200;
    this.sheetS = seed ? seed[1] : 0;
    const s = this.el("#sheet"), on = this.isOn(e), b = this.brightness(e) || 100;
    const col = this.canColor(e);
    s.innerHTML = `<div class="hd"><b>${this.nameFor(e)}</b><span>${this.roomFor(e) ? this.roomFor(e).name : "unplaced"} \xB7 ${on ? "on " + b + "%" : "off"}</span></div>
      <div class="bar" id="barB"><div class="cap">Brightness</div><div class="fill" style="width:${on ? b : 0}%"></div><div class="pct">${on ? b + "%" : "\u2014"}</div></div>
      ${this.canTemp(e) ? `<div class="bar" id="barK" style="height:46px;margin-top:10px"><div class="cap">Warm \u21C4 Cool</div><div class="fill" style="width:${this.sheetK ? (this.sheetK - 2e3) / 4535 * 100 : 60}%;background:linear-gradient(90deg,#FF9D4A,#E6F0FF)"></div><div class="pct" style="font-size:15px">${this.sheetK ? this.sheetK + "K" : "\u2014"}</div></div>` : ""}
      ${col ? `<div class="bar hue" id="barH" style="height:54px;margin-top:10px"><div class="bg"></div><div class="cap">Hue</div><div class="thumb" style="left:${(this.sheetH / 3.6).toFixed(2)}%"></div><div class="pct" style="font-size:15px">${Math.round(this.sheetH)}\xB0</div></div>
      <div class="bar sat" id="barS" style="height:38px;margin-top:8px"><div class="bg" style="background:linear-gradient(90deg,#FFFFFF,${hsHex(this.sheetH, 100, 100)})"></div><div class="cap">Saturation</div><div class="thumb" style="left:${this.sheetS.toFixed(1)}%"></div><div class="pct" style="font-size:15px">${Math.round(this.sheetS)}%</div></div>
      <div class="swatches">${SWATCHES.map((w) => `<div class="swatch${w.s ? "" : " w"}" data-hue="${w.h}" data-sat="${w.s}" style="background:${w.s ? hsHex(w.h, w.s, 100) : "transparent"}">${w.n}</div>`).join("")}</div>` : ""}
      <div class="row">
        <button data-act="on">On</button><button data-act="off">Off</button>
        <button data-act="25">25%</button><button data-act="50">50%</button><button data-act="100">100%</button>
        <button data-act="close">Close</button></div>
      ${this.animSectionHtml(e)}`;
    s.classList.add("show");
    this.bindBar("#barB", on ? b : 0, (v) => {
      if (v <= 0) this.call("turn_off", { entity_id: e });
      else this.turnOn(e, v, this.sheetK, col ? [this.sheetH, this.sheetS] : null);
    });
    if (this.canTemp(e)) this.bindBar("#barK", this.sheetK ? (this.sheetK - 2e3) / 4535 * 100 : 60, (v) => {
      this.sheetK = Math.round(2e3 + 4535 * v / 100);
      this.sheetS = 0;
      if (this.isOn(e)) this.call("turn_on", { entity_id: e, kelvin: this.sheetK });
    });
    if (col) {
      this.bindBar("#barH", this.sheetH / 3.6, (v) => this.pickHs(e, v * 3.6, this.sheetS), null, (v) => Math.round(v * 3.6) + "\xB0");
      this.bindBar("#barS", this.sheetS, (v) => this.pickHs(e, this.sheetH, v), null, (v) => Math.round(v) + "%");
      s.querySelectorAll(".swatch").forEach((w) => w.onclick = () => this.pickHs(e, +w.dataset.hue, +w.dataset.sat));
      this.paintHs();
    }
    this.bindSheetButtons("light", e);
    s.querySelectorAll(".achip").forEach((c) => c.onclick = () => {
      const id = c.dataset.anim;
      if (id === "stop") this.stopAnim(e, this.nameFor(e) + " \xB7 animation stopped");
      else this.startAnim(e, id);
    });
    this.paintLamps();
  }
  openRoomSheet(roomId) {
    const r = this.L.rooms.find((x) => x.id === roomId);
    if (!r) return;
    const ls = this.roomLights(roomId), lit = ls.filter((l) => this.isOn(l.e));
    const avg = lit.length ? Math.round(lit.reduce((a, l) => a + this.brightness(l.e), 0) / lit.length) : 0;
    const s = this.el("#sheet");
    s.innerHTML = `<div class="hd"><b>${r.name}</b><span>${lit.length}/${ls.length} on</span></div>
      <div class="bar" id="barR"><div class="cap">All lamps to level</div><div class="fill" style="width:${avg}%"></div><div class="pct" id="pR">${avg ? avg + "%" : "\u2014"}</div></div>
      <div class="row">
        <button data-act="on">All on</button><button data-act="off">All off</button>
        <button data-act="25">25%</button><button data-act="50">50%</button><button data-act="100">100%</button>
        <button data-act="close">Close</button></div>
      <div style="color:${P.faint};font-size:10.5px;margin-top:14px;letter-spacing:.06em">
        ${ls.map((l) => this.nameFor(l.e)).join(" \xB7 ") || "no lamps placed here yet"}</div>`;
    s.classList.add("show");
    this.bindBar(
      "#barR",
      avg,
      (v) => {
        const p = this.el("#pR");
        if (p) p.textContent = v + "%";
      },
      (v) => this.roomAction(roomId, v <= 0 ? "off" : "on", v)
    );
    this.bindSheetButtons("room", roomId);
  }
  bindSheetButtons(kind, id) {
    this.el("#sheet").querySelectorAll("[data-act]").forEach((b) => {
      b.onclick = () => {
        const a = b.dataset.act;
        if (a === "close") return this.closeSheet();
        if (kind === "light") {
          const col = this.canColor(id) ? [this.sheetH, this.sheetS] : null;
          if (a === "off") this.call("turn_off", { entity_id: id });
          else this.turnOn(id, a === "on" ? this.brightness(id) || 100 : +a, this.sheetK, col);
        } else {
          if (a === "off") this.roomAction(id, "off");
          else this.roomAction(id, "on", +a);
        }
      };
    });
  }
  closeSheet() {
    this.el("#sheet").classList.remove("show");
    this.sheetE = null;
    this.paintLamps();
  }
  bindBar(sel, start, cb, cbUp, fmt) {
    const bar = this.el(sel);
    if (!bar) return;
    let last = start, fired = 0;
    const fill = bar.querySelector(".fill"), pctEl = bar.querySelector(".pct");
    const thumb = bar.querySelector(".thumb");
    const set = (ev) => {
      const r = bar.getBoundingClientRect();
      const v = Math.max(0, Math.min(100, Math.round((ev.clientX - r.left) / r.width * 100)));
      last = v;
      if (thumb) thumb.style.left = v + "%";
      else if (fill) fill.style.width = v + "%";
      if (pctEl && sel !== "#barR" && pctEl.id !== "pR")
        pctEl.textContent = fmt ? fmt(v) : sel === "#barK" ? Math.round(2e3 + 4535 * v / 100) + "K" : v + "%";
      const now = Date.now();
      if (now - fired > 200) {
        fired = now;
        cb(v);
      }
    };
    bar.addEventListener("pointerdown", (ev) => {
      this.cap(bar, ev);
      set(ev);
    });
    bar.addEventListener("pointermove", (ev) => {
      if (ev.buttons) set(ev);
    });
    bar.addEventListener("pointerup", () => (cbUp || cb)(last));
  }
  /* ---------- header ---------- */
  setEdit(on) {
    this.EDIT = on;
    this.selected = null;
    this.wrap.classList.toggle("edit", on);
    this.el("#bEdit").classList.toggle("hide", on);
    this.el("#bDone").classList.toggle("hide", !on);
    this.el("#bUndo").classList.toggle("hide", on ? !this.undoStack.length : true);
    this.el("#hint").textContent = on ? HINT_EDIT : HINT_LIVE;
    this.gGuides.innerHTML = "";
    this.closeSheet();
    this.paint();
    this.toast(on ? "edit mode" : "editing done");
  }
  bindHeader() {
    this.el("#bHome").onclick = () => this.homeVB();
    this.el("#bAllOff").onclick = async () => {
      const onList = this.L.lights.filter((l) => this.isOn(l.e) && !this.unreachable(l.e));
      const ur = this.L.lights.filter((l) => this.unreachable(l.e)).length;
      if (!onList.length) return this.toast("every reachable mapped lamp is already off" + (ur ? " (" + ur + " unreachable)" : ""));
      for (const l of onList) await this.call("turn_off", { entity_id: l.e });
      this.toast("all off \xB7 " + onList.length + " lamps" + (ur ? " \xB7 " + ur + " unreachable skipped" : ""));
    };
    this.el("#bEdit").onclick = () => this.setEdit(true);
    this.el("#bDone").onclick = () => this.setEdit(false);
    this.el("#bUndo").onclick = () => this.undo();
    const retryBtn = this.el("#bRetry");
    if (retryBtn) {
      retryBtn.onclick = () => {
        if (this.ha && typeof this.ha.retryNow === "function") this.ha.retryNow();
      };
    }
    this.el("#bGear").onclick = () => {
      if (!this.ha || !this.ha.settings) return;
      const s = this.ha.settings();
      this.el("#tok").value = s.token || "";
      this.el("#origin").value = s.origin || "";
      this.el("#bmode").value = s.bmode || "instant";
      this.el("#connState").textContent = s.status;
      this.el("#dlgSettings").showModal();
    };
    document.addEventListener("keydown", (ev) => {
      if (!this.root.isConnected || !this.wrap.contains(document.activeElement) && ["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement.tagName)) return;
      if ((ev.metaKey || ev.ctrlKey) && ev.key.toLowerCase() === "z") {
        ev.preventDefault();
        this.undo();
        return;
      }
      if (ev.key === "Escape") {
        if (this.EDIT) this.setEdit(false);
        else this.closeSheet();
      }
      if ((ev.key === "Delete" || ev.key === "Backspace") && this.EDIT && this.selected) {
        this.pushUndo();
        this.L.rooms = this.L.rooms.filter((r) => r.id !== this.selected);
        this.selected = null;
        this.save();
        this.paint();
      }
    });
  }
  bindDialogs() {
    this.el("#closeImport").onclick = () => this.el("#dlgImport").close();
    this.el("#doImport").onclick = () => {
      try {
        const j = JSON.parse(this.el("#jsonIn").value);
        if (!j.rooms || !j.lights) throw 0;
        this.pushUndo();
        this.L = j;
        this.save();
        this.paint();
        this.el("#dlgImport").close();
        this.toast("layout imported");
      } catch (e) {
        this.toast("invalid layout JSON", true);
      }
    };
    this.el("#fileIn").onchange = async (ev) => {
      const f = ev.target.files[0];
      if (f) this.el("#jsonIn").value = await f.text();
    };
    this.el("#closeSettings").onclick = () => this.el("#dlgSettings").close();
    this.el("#saveSettings").onclick = () => {
      if (!this.ha || !this.ha.applySettings) return;
      this.ha.applySettings({
        token: this.el("#tok").value.trim(),
        origin: this.el("#origin").value.trim(),
        bmode: this.el("#bmode").value
      });
      this.el("#dlgSettings").close();
    };
  }
  bindTray() {
    this.el("#tray").addEventListener("click", (ev) => {
      const it = ev.target.closest(".item[data-light]");
      if (it && !this.EDIT) this.openLightSheet(it.dataset.light);
    });
    this.el("#tray").addEventListener("pointerdown", (ev) => {
      if (!this.EDIT) return;
      const it = ev.target.closest(".item[data-light]");
      if (!it || ["BUTTON", "INPUT"].includes(ev.target.tagName)) return;
      const l = this.L.lights.find((x) => x.e === it.dataset.light);
      let pushed = false;
      const move = (m) => {
        const t = document.elementFromPoint(m.clientX, m.clientY);
        if (t && t.closest("#svg")) {
          if (!pushed) {
            this.pushUndo();
            pushed = true;
          }
          const w = this.toWorld(m);
          l.x = Math.round(w.x / this.grid()) * this.grid();
          l.y = Math.round(w.y / this.grid()) * this.grid();
          this.paintLamps();
          const r = this.roomAt(l.x, l.y);
          this.el("#hint").innerHTML = `<b style="color:${P.ui}">${this.nameFor(l.e)}</b> ${l.x}, ${l.y} \xB7 ` + (r ? r.name : "outside every room \u2014 will show as unplaced");
        }
      };
      const up = () => {
        document.removeEventListener("pointermove", move);
        document.removeEventListener("pointerup", up);
        this.el("#hint").textContent = HINT_EDIT;
        if (pushed) {
          this.save();
          this.paint();
        }
      };
      document.addEventListener("pointermove", move);
      document.addEventListener("pointerup", up);
    });
  }
  /* ---------- edit tray ---------- */
  buildTrayEdit() {
    const tray = this.el("#tray");
    this.el("#trayTitle").textContent = "Rooms";
    tray.innerHTML = "";
    const row = document.createElement("div");
    row.className = "item";
    row.style.gap = "6px";
    row.style.height = "auto";
    row.style.padding = "10px 14px";
    row.style.flexWrap = "wrap";
    row.innerHTML = `<button class="mini" id="addRoom">+ Room</button><button id="undoTray">Undo</button><button id="exp">Export</button><button id="imp">Import</button><button id="reset">Reset</button>`;
    tray.appendChild(row);
    this.L.rooms.forEach((r) => {
      const d = document.createElement("div");
      d.className = "item";
      d.innerHTML = `<span class="sw" style="background:${this.roomColor(r)}"></span>
        <input style="flex:1;min-height:28px;padding:4px 6px;background:${P.bg};color:${P.txt};border:1px solid ${P.line};border-radius:3px;font:inherit" value="${r.name.replace(/"/g, "&quot;")}">
        <button data-del="${r.id}" title="Delete room">\u2715</button>`;
      d.querySelector("input").addEventListener("change", (ev) => {
        r.name = ev.target.value;
        this.save();
        this.paint();
      });
      d.querySelector("[data-del]").addEventListener("click", () => {
        this.pushUndo();
        this.L.rooms = this.L.rooms.filter((x) => x.id !== r.id);
        this.save();
        this.paint();
      });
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
    h0.textContent = "Lamps \xB7 drag onto the map to move";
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
        d.innerHTML = `<span class="sw ${this.isOn(l.e) ? "on" : ""}"></span><span class="nm">${this.nameFor(l.e)}</span><button data-rm="${l.e}" title="Remove from map">\u2715</button>`;
        d.querySelector("[data-rm]").onclick = () => {
          this.pushUndo();
          this.L.lights = this.L.lights.filter((x) => x.e !== l.e);
          this.save();
          this.paint();
        };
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
    Object.keys(this.states).forEach((id) => {
      if (known.has(id) || !(id.startsWith("light.") || id.startsWith("switch."))) return;
      const s = this.states[id];
      const area = (s.attributes.suggested_area || s.attributes.area_id || "").toLowerCase().replace(/\s+/g, "_");
      const inRoom = this.L.rooms.find((r) => r.id === area);
      const p = inRoom ? this.centroid(inRoom.p) : { x: 600, y: 410 };
      this.L.lights.push({ e: id, x: p.x + 50, y: p.y + 50 });
      KNOWN[id] = s.attributes.friendly_name || id.split(".").pop();
    });
    this.L.lights = this.L.lights.filter((l) => {
      const s = this.states[l.e];
      return !s || s.attributes.available !== false;
    });
  }
}
class RestBridge {
  constructor(core) {
    this.core = core;
    this.canSettings = true;
    this.sim = true;
    this.label = "offline";
    this.connState = "connecting";
    this.ws = null;
    this.wsRetry = 0;
    this.token = null;
    this.base = "";
    this._pending = {};
    this._wsid = 100;
    this.retryAttempt = 0;
    this._retryTimer = null;
    this.pollFailures = 0;
    this.lastSuccessAt = 0;
    this._lastErrInfo = null;
    this._connectSeq = 0;
    this.init();
  }
  static get RETRY_BASE_MS() {
    return 3e3;
  }
  static get RETRY_MAX_MS() {
    return 3e4;
  }
  static classifyError(err) {
    const status = err && typeof err.status === "number" ? err.status : 0;
    if (status === 401 || status === 403) {
      return { kind: "auth", label: "auth failed", retryable: false, status };
    }
    if (status >= 500 && status < 600) {
      return { kind: "backend", label: "backend unavailable", retryable: true, status };
    }
    if (status > 0) {
      return { kind: "http", label: "backend unavailable", retryable: true, status };
    }
    return { kind: "offline", label: "offline", retryable: true, status: 0 };
  }
  static formatAge(ts) {
    if (!ts) return "";
    const sec = Math.max(0, Math.round((Date.now() - ts) / 1e3));
    if (sec < 60) return sec + "s ago";
    const min = Math.floor(sec / 60);
    if (min < 60) return min + "m ago";
    const hr = Math.floor(min / 60);
    return hr + "h ago";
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
  _clearRetryTimer() {
    if (this._retryTimer) {
      clearTimeout(this._retryTimer);
      this._retryTimer = null;
    }
  }
  _nextRetryDelay() {
    const exp = Math.min(this.retryAttempt, 10);
    const delay = Math.min(RestBridge.RETRY_MAX_MS, RestBridge.RETRY_BASE_MS * Math.pow(2, exp));
    this.retryAttempt++;
    return delay;
  }
  _scheduleReconnect(info, fn) {
    this._clearRetryTimer();
    const delayMs = this._nextRetryDelay();
    const secs = Math.max(1, Math.round(delayMs / 1e3));
    this.connState = "reconnecting";
    this._lastErrInfo = info;
    this.core.setConn(info.label + " \xB7 retry in " + secs + "s", true, {
      state: "reconnecting",
      sim: this.sim,
      canRetry: true,
      retryMs: delayMs,
      kind: info.kind
    });
    this._retryTimer = setTimeout(() => {
      this._retryTimer = null;
      fn();
    }, delayMs);
  }
  init() {
    this.base = (localStorage.getItem("amap_origin") || location.origin).replace(/\/$/, "");
    try {
      localStorage.removeItem("amap_token");
    } catch (e) {
    }
    this.token = this.isProxyBase() ? null : RestBridge.tokenFromSession();
    this.core.setBridge(this);
    if (this.isProxyBase() || this.token) this.connect();
    else this.autoAuth();
  }
  /* No token in this browser and no HA login: pull the shared dashboard credential from the
     same origin instead of asking a human to paste one. Relative path follows the server when
     its IP moves; no-store means a rotated credential lands on the next load. */
  autoAuth() {
    this._clearRetryTimer();
    this.connState = "connecting";
    this.core.setConn("connecting\u2026", false, { state: "connecting", sim: this.sim, canRetry: false });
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
      localStorage.setItem("amap_token", tok);
      return this.connect();
    }).catch((e) => {
      this.sim = true;
      const info = RestBridge.classifyError(e);
      if (info.kind === "auth") {
        this._clearRetryTimer();
        this.connState = "auth_failed";
        this.core.setConn("auth failed (" + e.message + ")", true, {
          state: "auth_failed",
          sim: true,
          canRetry: true,
          authFailed: true
        });
        if (this.core && typeof this.core.promptAuth === "function") {
          this.core.promptAuth("Authentication failed (" + e.message + ")");
        }
        return;
      }
      if (info.kind === "backend" || info.kind === "offline") {
        this._scheduleReconnect(info, () => this.autoAuth());
        return;
      }
      this.connState = "offline";
      this.core.setConn("not connected (" + e.message + ")", true, {
        state: "offline",
        sim: true,
        canRetry: true,
        kind: info.kind
      });
    });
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
      const err = new Error(path.split("/").slice(-1)[0] + " HTTP " + r.status);
      err.status = r.status;
      throw err;
    }
    return r.json();
  }
  async connect() {
    this._clearRetryTimer();
    const seq = ++this._connectSeq;
    const isRetry = this.retryAttempt > 0;
    this.connState = isRetry ? "reconnecting" : "connecting";
    this.core.setConn(isRetry ? "reconnecting\u2026" : "connecting\u2026", isRetry, {
      state: this.connState,
      sim: this.sim,
      canRetry: false
    });
    try {
      const st = await this.api("/api/states");
      if (seq !== this._connectSeq) return;
      const map = {};
      st.forEach((s) => map[s.entity_id] = s);
      this.sim = false;
      this.retryAttempt = 0;
      this.pollFailures = 0;
      this.lastSuccessAt = Date.now();
      this._lastErrInfo = null;
      this.connState = "live";
      this.core.setConn("live", false, { state: "live", sim: false, canRetry: false });
      this.core.setStates(map);
      clearInterval(this._poll);
      this._poll = setInterval(() => this.poll(), 2e4);
      this.wsConnect();
      this.pullLayout();
    } catch (e) {
      if (seq !== this._connectSeq) return;
      const info = RestBridge.classifyError(e);
      if (!this.isProxyBase() && !this.autoTried && (info.kind === "auth" || !this.token)) {
        this.autoTried = true;
        return this.autoAuth();
      }
      this.sim = true;
      if (info.kind === "auth") {
        this._clearRetryTimer();
        clearInterval(this._poll);
        this._poll = null;
        this.connState = "auth_failed";
        this._lastErrInfo = info;
        this.core.setConn("auth failed (" + e.message + ")", true, {
          state: "auth_failed",
          sim: true,
          canRetry: true,
          authFailed: true,
          kind: "auth"
        });
        if (this.core && typeof this.core.promptAuth === "function") {
          this.core.promptAuth("Authentication failed (" + e.message + ")");
        }
        return;
      }
      this._scheduleReconnect(info, () => this.connect());
    }
  }
  retryNow() {
    this._clearRetryTimer();
    this.retryAttempt = 0;
    if (this.sim || !this._poll) {
      return this.connect();
    }
    this.connState = "reconnecting";
    this.core.setConn("reconnecting\u2026", true, {
      state: "reconnecting",
      sim: false,
      canRetry: false
    });
    return this.poll();
  }
  refreshConnLabel() {
    if (this.sim || !this.lastSuccessAt) return;
    if (this.connState !== "stale" && this.connState !== "reconnecting") return;
    if (!this._lastErrInfo) return;
    const age = RestBridge.formatAge(this.lastSuccessAt);
    const prefix = this.connState === "stale" ? "stale" : "reconnecting";
    const label = prefix + " \xB7 " + this._lastErrInfo.label + (age ? " \xB7 " + age : "");
    this.core.setConn(label, true, {
      state: this.connState,
      sim: false,
      canRetry: true,
      kind: this._lastErrInfo.kind,
      pollFailures: this.pollFailures,
      lastSuccessAt: this.lastSuccessAt
    });
  }
  wsConnect() {
    if (this.isProxyBase() || !this.token) return;
    if (this.ws && (this.ws.readyState === 0 || this.ws.readyState === 1)) return;
    try {
      const tk = encodeURIComponent(this.token);
      const u = this.base.replace(/^http/, "ws") + "/api/websocket?access_token=" + tk;
      const ws = new WebSocket(u);
      this.ws = ws;
      ws.onopen = () => ws.send(JSON.stringify({ type: "auth", access_token: this.token }));
      ws.onmessage = (ev) => {
        const m = JSON.parse(ev.data);
        if (m.type === "auth_ok") {
          this.wsRetry = 0;
          this.pollFailures = 0;
          this.lastSuccessAt = Date.now();
          this.connState = "live";
          ws.send(JSON.stringify({ id: 1, type: "subscribe_events", event_type: "state_changed" }));
          this.core.setConn("live", false, { state: "live", sim: false, canRetry: false });
          this.core.connWarn = false;
        } else if (m.type === "event") {
          const s = m.event.new_state;
          if (!s) return;
          this.lastSuccessAt = Date.now();
          this.pollFailures = 0;
          this.core.states[s.entity_id] = s;
          if (s.entity_id === "sun.sun") this.core.setDay(s.state === "above_horizon");
          if (s.entity_id.startsWith("light.") || s.entity_id.startsWith("switch.")) this.core.paintEntity(s.entity_id);
          else this.core.paintChips();
        } else if (m.type === "result") {
          const p = this._pending[m.id];
          if (!p) return;
          delete this._pending[m.id];
          if (m.success) p.resolve(m.result);
          else p.reject(new Error(m.error && m.error.message || "ws command failed"));
        } else if (m.type === "auth_not_required") this.wsRetry = 0;
      };
      ws.onclose = () => {
        this.ws = null;
        const n = this.wsRetry++;
        if (n === 3) this.core.setConn("live (websocket down, polling)", true, { state: "live", sim: this.sim, canRetry: false });
        const dl = Math.min(3e4, 800 * 2 ** Math.min(n, 6)) + Math.random() * 900;
        setTimeout(() => this.wsConnect(), dl);
      };
      ws.onerror = () => {
      };
    } catch (e) {
      this.core.setConn("live (websocket unavailable)", true, { state: "live", sim: this.sim, canRetry: false });
    }
  }
  async poll() {
    if (this.sim) return;
    try {
      const st = await this.api("/api/states");
      const map = {};
      st.forEach((s) => map[s.entity_id] = s);
      const wasDegraded = this.connState !== "live" || this.pollFailures > 0;
      this.pollFailures = 0;
      this.lastSuccessAt = Date.now();
      this._lastErrInfo = null;
      this.connState = "live";
      if (wasDegraded) {
        this.core.setConn("live", false, { state: "live", sim: false, canRetry: false });
      }
      this.core.setStates(map);
      if (!this.ws || this.ws.readyState > 1) this.wsConnect();
    } catch (e) {
      const info = RestBridge.classifyError(e);
      this.pollFailures++;
      this._lastErrInfo = info;
      if (info.kind === "auth") {
        clearInterval(this._poll);
        this._poll = null;
        this._clearRetryTimer();
        this.connState = "auth_failed";
        this.core.setConn("auth failed (" + e.message + ")", true, {
          state: "auth_failed",
          sim: this.sim,
          canRetry: true,
          authFailed: true,
          kind: "auth"
        });
        if (this.core && typeof this.core.promptAuth === "function") {
          this.core.promptAuth("Authentication failed (" + e.message + ")");
        }
        return;
      }
      this.connState = this.pollFailures >= 2 ? "reconnecting" : "stale";
      const age = RestBridge.formatAge(this.lastSuccessAt);
      const prefix = this.connState === "stale" ? "stale" : "reconnecting";
      const label = prefix + " \xB7 " + info.label + (age ? " \xB7 " + age : "");
      this.core.setConn(label, true, {
        state: this.connState,
        sim: false,
        canRetry: true,
        kind: info.kind,
        pollFailures: this.pollFailures,
        lastSuccessAt: this.lastSuccessAt
      });
    }
  }
  async refresh(eid) {
    try {
      const s = await this.api("/api/states/" + eid);
      this.core.states[eid] = s;
    } catch (e) {
      const st = await this.api("/api/states");
      this.core.states = {};
      st.forEach((s) => this.core.states[s.entity_id] = s);
    }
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
          if (j && j.__kind === RestBridge.STORE_MARK && j.layout && j.layout.rooms) return j;
        } catch (e) {
        }
      }
    return null;
  }
  callWS(type, extra) {
    return new Promise((resolve, reject) => {
      const send = () => {
        const ws = this.ws;
        if (!ws || ws.readyState !== 1) return reject(new Error("websocket not connected"));
        const id = ++this._wsid;
        this._pending[id] = { resolve, reject };
        setTimeout(() => {
          const p = this._pending[id];
          if (p) {
            delete this._pending[id];
            p.reject(new Error(type + " timed out"));
          }
        }, 9e3);
        ws.send(JSON.stringify(Object.assign({ id, type }, extra || {})));
      };
      if (this.ws && this.ws.readyState === 1) send();
      else {
        this.wsConnect();
        setTimeout(send, 1200);
      }
    });
  }
  stamp() {
    localStorage.setItem("amap_layout_at", String(Date.now()));
  }
  async pullLayout() {
    if (this.sim || this._pullTried) return;
    this._pullTried = true;
    let cfg;
    try {
      cfg = await this.callWS("lovelace/config", { url_path: RestBridge.LAYOUT_PATH });
    } catch (e) {
      this._layoutErr = e.message;
      return;
    }
    const j = RestBridge.unpack(cfg);
    const core = this.core;
    if (!j) {
      this.saveLayout(core.L);
      return;
    }
    const storeAt = Date.parse(j.at || "") || 0;
    const localAt = parseInt(localStorage.getItem("amap_layout_at") || "0", 10);
    if (localAt > storeAt + 5e3 && localStorage.getItem("amap_layout")) {
      try {
        const l = JSON.parse(localStorage.getItem("amap_layout"));
        if (l && l.rooms && l.lights) {
          core.L = l;
          core.paint();
          this.saveLayout(core.L);
          core.toast("layout newer on this panel \u2014 pushed to Home Assistant");
          return;
        }
      } catch (e) {
      }
    }
    const srev = j.layout.meta && j.layout.meta.planRev || 0;
    const frev = DEFAULT.meta && DEFAULT.meta.planRev || 0;
    if (srev === frev) {
      core.L = j.layout;
      core.paint();
      return;
    }
    if (srev < frev) {
      localStorage.setItem("amap_layout_prev", JSON.stringify(j.layout));
      core.L = JSON.parse(JSON.stringify(DEFAULT));
      core.toast("new floor plan shipped (" + frev + "); previous layout kept as backup", true);
      core.paint();
      this.saveLayout(core.L);
      return;
    }
    core.L = j.layout;
    core.paint();
  }
  saveLayout(L) {
    localStorage.setItem("amap_layout", JSON.stringify(L));
    if (this._saveT) clearTimeout(this._saveT);
    return new Promise((resolve, reject) => {
      this._saveT = setTimeout(() => {
        const body = JSON.stringify({ __kind: RestBridge.STORE_MARK, at: (/* @__PURE__ */ new Date()).toISOString(), layout: L });
        this.callWS("lovelace/config/save", {
          url_path: RestBridge.LAYOUT_PATH,
          config: { views: [{ title: "internal", cards: [{ type: "markdown", content: body }] }] }
        }).then(resolve).catch(reject);
      }, 1200);
    });
  }
  settings() {
    return {
      token: localStorage.getItem("amap_token") || "",
      origin: localStorage.getItem("amap_origin") || "",
      bmode: localStorage.getItem("amap_bmode") || "instant",
      status: `${this.base} \xB7 ${!this.sim ? "connected, " + Object.keys(this.core.states).filter((k) => k.startsWith("light.")).length + " lights" : "not connected"}`
    };
  }
  applySettings(s) {
    this._clearRetryTimer();
    this.retryAttempt = 0;
    this.autoTried = false;
    if (s.token) localStorage.setItem("amap_token", s.token);
    else localStorage.removeItem("amap_token");
    if (s.origin) localStorage.setItem("amap_origin", s.origin);
    else localStorage.removeItem("amap_origin");
    localStorage.setItem("amap_bmode", s.bmode || "instant");
    this.token = s.token || RestBridge.tokenFromSession();
    this.base = (s.origin || location.origin).replace(/\/$/, "");
    this.connect();
  }
}
class HassBridge {
  constructor(core, card) {
    this.core = core;
    this.card = card;
    this.sim = false;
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
    const cards = conf.views && conf.views[0] && (conf.views[0].cards || (conf.views[0].sections || []).flatMap((s) => s.cards || [])) || [];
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
    if (this._config.layout && !this.core._layoutWritten) this.core.L = this._config.layout;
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
}
const TAG = "apartment-map-card";
if (!customElements.get(TAG)) customElements.define(TAG, ApartmentMapCard);
(function standalone() {
  const host = document.getElementById("amap-root");
  if (!host) return;
  const q = new URLSearchParams(location.search);
  const core = new MapCore(host, { kiosk: q.get("kiosk") === "1" });
  if (q.get("layout") === "reset") localStorage.removeItem("amap_layout");
  try {
    const j = JSON.parse(localStorage.getItem("amap_layout") || "null");
    if (j && j.rooms && j.lights && j.rooms.length) {
      core.L = j;
      if (!core.L.scenes || !core.L.scenes.length) core.L.scenes = JSON.parse(JSON.stringify(DEFAULT.scenes));
    }
  } catch (e) {
  }
  core.paint();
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
    allOff: () => core.wrap.querySelector("#bAllOff").click()
  };
  if (q.get("edit") === "1" && !core.kiosk) core.setEdit(true);
})();
