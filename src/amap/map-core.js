import { ANIMS, SWATCHES, hex, hsHex, rgbToHs } from "./animations.js";
import { normalizeConfig } from "./config.js";
import { HINT_EDIT, HINT_LIVE, ICON, P, STYLE, SVGNS, buildSkeleton, escHtml, safeImageUrl } from "./theme.js";

export class MapCore {
  constructor(root, opts) {
    opts = opts || {};
    this.kiosk = !!opts.kiosk;
    this.config = normalizeConfig(opts.config);
    this.defaultLayout = this.config.layout;
    this.knownLights = Object.assign({}, this.config.knownLights);
    this.voiceUrl = this.config.voiceUrl;
    this.EDIT = false;
    this.states = {};
    this._prevSigs = null;
    this._roomEls = {};
    this.L = JSON.parse(JSON.stringify(this.defaultLayout));
    this.ha = null;
    this.anims = new Map();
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
    box.innerHTML = buildSkeleton(this.config.originPlaceholder);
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
    this.gDefs.appendChild(
      this.el0("pattern", { id: "floorDither", width: 6, height: 6, patternUnits: "userSpaceOnUse" })
    );
    const pd = this.gDefs.lastChild;
    pd.appendChild(this.el0("circle", { cx: 1, cy: 1, r: 0.5, fill: "#FFFFFF", opacity: 0.05 }));
    pd.appendChild(this.el0("circle", { cx: 4, cy: 4, r: 0.4, fill: "#FFFFFF", opacity: 0.04 }));
    this.el(".ttl").textContent = (this.L.meta && this.L.meta.name) || "Home";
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
    this.setConn(bridge ? bridge.label : "no backend");
  }

  setConn(t, warn) {
    this.connLabel = t;
    this.connWarn = !!warn;
    this.paintChips();
  }

  /* ---------- voice surface (optional hermes bridge; disabled unless configured) ---------- */
  voiceInit() {
    const stored = (localStorage.getItem("amap_voice") || "").trim();
    this.voiceUrl = stored || this.voiceUrl || "";
    this._vReply = "";
    this._vState = "offline";
    this._vRendered = null;
    if (this._voiceTimer) {
      clearTimeout(this._voiceTimer);
      this._voiceTimer = null;
    }
    this._voicePolling = false;
    this._voiceFails = 0;
    const b = this.el("#bHermes");
    if (!b) return;
    const hico = b.querySelector(".hico");
    if (hico) {
      const safeArt = safeImageUrl(localStorage.getItem("amap_icon"));
      hico.textContent = "";
      if (safeArt) {
        const img = document.createElement("img");
        img.src = safeArt;
        img.alt = "";
        hico.appendChild(img);
      } else {
        hico.textContent = "\u25C7";
      }
    }
    if (!this.voiceUrl) {
      b.classList.add("hide");
      return;
    }
    if (b.classList.contains("hide")) {
      b.classList.remove("hide");
    }
    b.onclick = () => {
      this._voiceFails = 0;
      const done = () => {
        this._voiceFails = 0;
        this.voicePoll();
      };
      fetch(this.voiceUrl + "/hold", {
        method: "POST",
        body: JSON.stringify({ on: this._vState !== "listening" })
      }).then(done, done);
    };
    if (!this._voiceVisBound && typeof document !== "undefined" && document.addEventListener) {
      this._voiceVisBound = true;
      this._onVoiceVis = () => {
        if (typeof document !== "undefined" && document.hidden) {
          if (this._voiceTimer) {
            clearTimeout(this._voiceTimer);
            this._voiceTimer = null;
          }
        } else {
          this.voicePoll();
        }
      };
      document.addEventListener("visibilitychange", this._onVoiceVis);
    }
    this.voiceSchedule(1500);
  }

  voiceSchedule(delay) {
    if (this._voiceTimer) {
      clearTimeout(this._voiceTimer);
      this._voiceTimer = null;
    }
    if (!this.voiceUrl) return;
    if (typeof document !== "undefined" && document.hidden) return;
    this._voiceTimer = setTimeout(() => {
      this._voiceTimer = null;
      this.voicePoll();
    }, delay);
  }

  voicePoll() {
    if (!this.voiceUrl) return;
    if (typeof document !== "undefined" && document.hidden) return;
    if (this._voicePolling) return;
    const b = this.el("#bHermes");
    if (!b) return;
    if (this._voiceTimer) {
      clearTimeout(this._voiceTimer);
      this._voiceTimer = null;
    }
    this._voicePolling = true;
    fetch(this.voiceUrl + "/status")
      .then((r) => {
        if (!r || !r.ok) throw new Error("voice HTTP " + (r ? r.status : 0));
        return r.json();
      })
      .then((st) => {
        this._voicePolling = false;
        this._voiceFails = 0;
        this.voiceState(b, st && st.state, st && st.reply);
        this.voiceSchedule(1500);
      })
      .catch(() => {
        this._voicePolling = false;
        this._voiceFails = (this._voiceFails || 0) + 1;
        this.voiceState(b, "offline", null);
        const delay = Math.min(60000, 1500 * Math.pow(2, Math.min(this._voiceFails, 6)));
        this.voiceSchedule(delay);
      });
  }

  voiceState(b, st, reply) {
    const next = st || "offline";
    this._vState = next;
    if (next !== this._vRendered) {
      this._vRendered = next;
      b.classList.remove("st-idle", "st-listening", "st-transcribing", "st-thinking", "st-speaking", "st-offline");
      b.classList.add("st-" + next);
      const htx = b.querySelector(".htx");
      if (htx) {
        htx.textContent =
          {
            idle: "HERMES",
            listening: "LISTENING",
            transcribing: "HEARING",
            thinking: "THINKING",
            speaking: "SPEAKING",
            offline: "OFFLINE"
          }[next] || "HERMES";
      }
    }
    if (reply && reply !== this._vReply) {
      this._vReply = reply;
      this.toast("HERMES: " + reply);
    }
  }

  clock() {
    const d = new Date();
    this.clockText = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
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
      this.paintLamps();
      this.paintRoomsDynamic();
      this.paintTray();
      this.paintChips();
    } else if (chipsChanged) {
      this.paintChips();
    }
  }

  live(e) {
    return !this.statesLoaded || !!this.states[e];
  }

  nameFor(e) {
    const s = this.states[e];
    return (s && s.attributes.friendly_name) || this.knownLights[e] || e.split(".").pop();
  }

  colorCapable(e) {
    return this.canColor(e) || this.canTemp(e);
  }

  isOn(e) {
    const s = this.states[e];
    return s ? s.state === "on" : false;
  }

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
    return (a && (a.color_temp_kelvin || a.color_temp)) || null;
  }

  modes(e) {
    const a = this.states[e] && this.states[e].attributes;
    return (a && a.supported_color_modes) || [];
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
      Promise.resolve(this.ha.saveLayout(this.L))
        .then(() => this.toast("layout saved to Home Assistant"))
        .catch((e) => this.toast("save failed: " + e.message, true));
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
      const s =
        this.states[data.entity_id] ||
        (this.states[data.entity_id] = { entity_id: data.entity_id, state: "off", attributes: {} });
      if (svc === "turn_on") {
        s.state = "on";
        s.attributes.brightness = Number.isFinite(data.brightness) ? data.brightness : s.attributes.brightness || 200;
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

  normalizePct(pct) {
    const raw = typeof pct === "number" ? pct : typeof pct === "string" && pct.trim() !== "" ? +pct : NaN;
    return Number.isFinite(raw) ? Math.max(0, Math.min(100, raw)) : 100;
  }

  async turnOn(e, pct, kelvinV, colorV) {
    const p = this.normalizePct(pct);
    if (p <= 0) return this.call("turn_off", { entity_id: e });
    const d = { entity_id: e, brightness: Math.max(1, Math.round(p * 2.55)) };
    if (kelvinV && this.canTemp(e)) d.kelvin = kelvinV;
    if (colorV && this.canColor(e)) {
      d.hs_color = [Math.round(colorV[0]), Math.round(Math.max(0, Math.min(100, colorV[1])))];
    }
    if (localStorage.getItem("amap_bmode") === "transition") d.transition = 0.4;
    return this.call("turn_on", d);
  }

  paintHs() {
    const barH = this.el("#barH");
    const barS = this.el("#barS");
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
    if (sh) {
      sh.querySelectorAll(".swatch").forEach((b) =>
        b.classList.toggle(
          "sel",
          +b.dataset.hue === Math.round(this.sheetH) && +b.dataset.sat === Math.round(this.sheetS)
        )
      );
    }
  }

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
    if (this.unreachable(e)) {
      return this.toast(this.nameFor(e) + " is unreachable at the bridge \u2014 not sending", true);
    }
    return this.isOn(e) ? this.call("turn_off", { entity_id: e }) : this.turnOn(e, 100);
  }

  async roomAction(roomId, what, pct) {
    const r = this.L.rooms.find((x) => x.id === roomId);
    if (!r) return;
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
    this.toast(
      r.name +
        " \xB7 " +
        (isOff ? "off" : p + "%") +
        " \xB7 " +
        list.length +
        " lamps" +
        (skipped ? " (" + skipped + " unknown/unreachable, skipped)" : "")
    );
  }

  async runScene(sc) {
    const rooms = sc.rooms || {};
    const scripts = sc.script || {};
    let on = 0;
    let off = 0;
    let skip = 0;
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
    this.toast(
      sc.name +
        " \xB7 " +
        on +
        " on / " +
        off +
        " off" +
        (skip ? " / " + skip + " unreachable skipped" : "") +
        (fading.length ? " / " + fading.join(",") + " fading out over 30 min" : "") +
        " \xB7 untouched rooms left alone"
    );
  }

  /* ---------- animation engine ---------- */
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
      off = +((n * 0.6180339887) % 1).toFixed(4);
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
    if (this.unreachable(e)) {
      return this.stopAnim(e, this.nameFor(e) + " lost link \u2014 " + j.pr.n + " stopped", true);
    }
    j.busy = true;
    const t = Date.now() / 1e3 + j.off * j.pr.per;
    const p = (t % j.pr.per) / j.pr.per;
    const k = Math.floor(t / j.pr.tick);
    const v = j.pr.fn(p, k);
    const d = {
      entity_id: e,
      brightness: Math.max(1, Math.min(255, Math.round(Math.max(2, Math.min(100, v.b)) * 2.55))),
      transition: +(j.pr.tick * 1.07).toFixed(2)
    };
    if (v.h != null && this.canColor(e)) {
      d.hs_color = [Math.round((v.h % 360 + 360) % 360), Math.round(Math.max(0, Math.min(100, v.s)))];
    }
    const ok = await this._svc("turn_on", d);
    const jj = this.anims.get(e);
    if (!jj) return;
    jj.busy = false;
    jj.bad = ok ? 0 : jj.bad + 1;
    if (jj.bad >= 3) {
      this.stopAnim(e, this.nameFor(e) + ": 3 commands failed \u2014 " + j.pr.n + " stopped", true);
    }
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

  persistAnims() {
    try {
      const o = {};
      this.anims.forEach((j, e) => (o[e] = { id: j.pr.id, off: j.off }));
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
    return (
      `<div class="animsec"><div class="ac">Animation</div><div class="achips">` +
      allow
        .map(
          (a) =>
            `<div class="achip${
              this.anims.has(e) && this.anims.get(e).pr.id === a.id ? " sel" : ""
            }" data-anim="${a.id}" style="background:linear-gradient(90deg,${a.g[0]},${a.g[1]})">${a.n}</div>`
        )
        .join("") +
      `<div class="achip stop${this.anims.has(e) ? "" : " hide"}" data-anim="stop">Stop</div></div></div>`
    );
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
    let x = 0;
    let y = 0;
    p.forEach((q) => {
      x += q[0];
      y += q[1];
    });
    return { x: x / p.length, y: y / p.length };
  }

  pointInRoom(p, x, y) {
    let inside = false;
    for (let i = 0, j = p.length - 1; i < p.length; j = i++) {
      const xi = p[i][0];
      const yi = p[i][1];
      const xj = p[j][0];
      const yj = p[j][1];
      if (yi > y !== yj > y && x < ((xj - xi) * (y - yi)) / (yj - yi) + xi) inside = !inside;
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
    return (this.L.meta && this.L.meta.grid) || 25;
  }

  gridPx() {
    return this.grid();
  }

  nodes() {
    const m = new Map();
    this.L.rooms.forEach((r) =>
      r.p.forEach((p, i) => {
        const k = p[0] + "," + p[1];
        if (!m.has(k)) m.set(k, { x: p[0], y: p[1], refs: [], key: k });
        m.get(k).refs.push({ room: r.id, i });
      })
    );
    return m;
  }

  isRect(p) {
    if (p.length !== 4) return false;
    const xs = p.map((q) => q[0]).sort((a, b) => a - b);
    const ys = p.map((q) => q[1]).sort((a, b) => a - b);
    return xs[0] === xs[1] && xs[2] === xs[3] && ys[0] === ys[1] && ys[2] === ys[3];
  }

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
  }

  roomColor(r) {
    return r && Object.prototype.hasOwnProperty.call(P.rooms, r.id) ? P.rooms[r.id] : "#3E5468";
  }

  roomBlend(rid) {
    let w = 0;
    let R = 0;
    let G = 0;
    let B = 0;
    for (const l of this.roomLights(rid)) {
      if (!this.isOn(l.e)) continue;
      const b = Math.max(10, this.brightness(l.e)) / 100;
      const hxv = this.lampHex(l.e) || P.lamp;
      const rr = parseInt(hxv.slice(1, 3), 16);
      const gg = parseInt(hxv.slice(3, 5), 16);
      const bb = parseInt(hxv.slice(5, 7), 16);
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
    const step = this.grid();
    const big = step * 4;
    const W = 1500;
    const H = 940;
    const d = [];
    for (let x = -100; x <= W; x += step) d.push(`M${x},-100V${H}`);
    const dm = [];
    for (let x = -100; x <= W; x += big) dm.push(`M${x},-100V${H}`);
    for (let y = -100; y <= H; y += step) d.push(`M-100,${y}H${W}`);
    for (let y = -100; y <= H; y += big) dm.push(`M-100,${y}H${W}`);
    g.appendChild(this.el0("path", { d: d.join("") }));
    g.appendChild(this.el0("path", { class: "major", d: dm.join("") }));
  }

  paintDoors() {
    const g = this.gDoors;
    if (!g) return;
    g.innerHTML = "";
    (this.L.doors || []).forEach((d) => {
      const p = d.p;
      const q = d.q;
      g.appendChild(this.el0("line", { x1: p[0], y1: p[1], x2: q[0], y2: q[1], class: "door-gap" }));
      if (d.kind === "slider") {
        const dx = q[0] - p[0];
        const dy = q[1] - p[1];
        const L = Math.hypot(dx, dy) || 1;
        const nx = (-dy / L) * 9;
        const ny = (dx / L) * 9;
        const mx = (p[0] + q[0]) / 2;
        const my = (p[1] + q[1]) / 2;
        g.appendChild(this.el0("line", { x1: p[0], y1: p[1], x2: mx + nx, y2: my + ny, class: "door-leaf" }));
        g.appendChild(this.el0("line", { x1: mx - nx, y1: my - ny, x2: q[0], y2: q[1], class: "door-leaf" }));
      } else {
        const s = d.side || 1;
        const ux = q[0] - p[0];
        const uy = q[1] - p[1];
        g.appendChild(
          this.el0("line", { x1: p[0], y1: p[1], x2: p[0] - uy * s, y2: p[1] + ux * s, class: "door-leaf" })
        );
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
        "data-room": r.id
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
      const t = this.el0("text", {
        x: c.x,
        y: c.y - 6,
        class: "roomlab",
        "text-anchor": "middle"
      });
      t.textContent = r.name;
      const s = this.el0("text", {
        x: c.x,
        y: c.y + 18,
        class: "roomstat",
        "text-anchor": "middle"
      });
      g.appendChild(t);
      g.appendChild(s);
      this._roomEls[r.id] = { poly, gi, lab: t, stat: s };
    });
    if (this.EDIT) {
      const ge = this.gEdit;
      ge.innerHTML = "";
      this.nodes().forEach((n) =>
        ge.appendChild(
          this.el0("rect", {
            x: n.x - 6,
            y: n.y - 6,
            width: 12,
            height: 12,
            rx: 2,
            class: "vtx" + (n.refs.length > 1 ? " shared" : ""),
            "data-node": n.key
          })
        )
      );
    } else {
      this.gEdit.innerHTML = "";
    }
  }

  paintRoomsDynamic() {
    if (!this._roomEls) this._roomEls = {};
    for (let i = 0; i < this.L.rooms.length; i++) {
      if (!this._roomEls[this.L.rooms[i].id]) {
        this.paintRoomsStatic();
        break;
      }
    }
    this.L.rooms.forEach((r) => {
      const els = this._roomEls[r.id];
      if (!els) return;
      const tot = this.roomLights(r.id);
      const lit = tot.filter((l) => this.isOn(l.e));
      const unreach = tot.filter((l) => this.unreachable(l.e));
      const cls = "room" + (lit.length ? " lit" : "") + (this.EDIT && this.selected === r.id ? " sel" : "");
      if (els.poly.getAttribute("class") !== cls) els.poly.setAttribute("class", cls);
      const gi = lit.length ? this.roomBlend(r.id) : null;
      if (gi) {
        const avgB = lit.reduce((a, l) => a + this.brightness(l.e), 0) / lit.length / 100;
        const op = (0.05 + 0.1 * avgB).toFixed(3);
        if (els.gi.getAttribute("fill") !== gi) els.gi.setAttribute("fill", gi);
        if (els.gi.getAttribute("opacity") !== op) els.gi.setAttribute("opacity", op);
        if (els.gi.getAttribute("display") !== null) els.gi.removeAttribute("display");
      } else {
        if (els.gi.getAttribute("display") !== "none") els.gi.setAttribute("display", "none");
      }
      const avg = lit.length ? Math.round(lit.reduce((a, l) => a + this.brightness(l.e), 0) / lit.length) : 0;
      const labCls = "roomlab" + (lit.length ? " lit" : "");
      if (els.lab.getAttribute("class") !== labCls) els.lab.setAttribute("class", labCls);
      const statCls = "roomstat" + (lit.length ? " lit" : "");
      if (els.stat.getAttribute("class") !== statCls) els.stat.setAttribute("class", statCls);
      const statTxt = this.EDIT
        ? tot.length + " lamps"
        : lit.length
          ? lit.length + "/" + tot.length + " \xB7 " + avg + "%"
          : unreach.length && unreach.length === tot.length
            ? tot.length + " no link"
            : "0/" + tot.length;
      if (els.stat.textContent !== statTxt) els.stat.textContent = statTxt;
    });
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
    const gh = this.gHalo;
    const gl = this.gLamps;
    gh.innerHTML = "";
    gl.innerHTML = "";
    const defs = this.gDefs;
    Array.from(defs.childNodes).forEach((n) => {
      if (n.id && n.id.startsWith("glow-")) defs.removeChild(n);
    });
    if (!this._onPrev) this._onPrev = {};
    this.L.lights.forEach((l) => {
      const on = this.isOn(l.e);
      const b = this.brightness(l.e) / 100;
      const ur = this.unreachable(l.e);
      const c = on ? this.lampHex(l.e) : null;
      const col = c || P.lamp;
      const room = this.roomAt(l.x, l.y);
      const clip = room ? { "clip-path": "url(#clip-" + room.id + ")" } : {};
      if (on && !ur) {
        const gid = "glow-" + l.e;
        const grad = this.el0("radialGradient", { id: gid });
        grad.appendChild(
          this.el0("stop", { offset: "0%", "stop-color": col, "stop-opacity": (0.26 + 0.3 * b).toFixed(3) })
        );
        grad.appendChild(
          this.el0("stop", { offset: "55%", "stop-color": col, "stop-opacity": (0.1 + 0.13 * b).toFixed(3) })
        );
        grad.appendChild(this.el0("stop", { offset: "100%", "stop-color": col, "stop-opacity": "0" }));
        defs.appendChild(grad);
        if (l.kind === "linear") {
          gh.appendChild(
            this.el0(
              "ellipse",
              Object.assign(
                {
                  cx: l.x,
                  cy: l.y,
                  rx: (120 + 200 * b).toFixed(1),
                  ry: (45 + 70 * b).toFixed(1),
                  class: "halo",
                  fill: "url(#" + gid + ")"
                },
                clip
              )
            )
          );
          gh.appendChild(
            this.el0(
              "ellipse",
              Object.assign(
                {
                  cx: l.x,
                  cy: l.y,
                  rx: (34 + 34 * b).toFixed(1),
                  ry: (13 + 8 * b).toFixed(1),
                  class: "halo",
                  fill: col,
                  opacity: (0.14 + 0.14 * b).toFixed(3)
                },
                clip
              )
            )
          );
        } else {
          gh.appendChild(
            this.el0(
              "circle",
              Object.assign(
                {
                  cx: l.x,
                  cy: l.y,
                  r: (60 + 190 * b).toFixed(1),
                  class: "halo",
                  fill: "url(#" + gid + ")"
                },
                clip
              )
            )
          );
          gh.appendChild(
            this.el0(
              "circle",
              Object.assign(
                {
                  cx: l.x,
                  cy: l.y,
                  r: (15 + 11 * b).toFixed(1),
                  class: "halo",
                  fill: col,
                  opacity: (0.16 + 0.16 * b).toFixed(3)
                },
                clip
              )
            )
          );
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
        const ar = this.el0("animate", {
          attributeName: "r",
          from: 12,
          to: 44,
          dur: "0.55s",
          begin: "indefinite",
          fill: "freeze"
        });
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
      const g = this.el0("g", {
        class:
          "lamp" +
          (on && !ur ? " lit" : "") +
          (c ? " colour" : "") +
          (ur ? " unreach" : "") +
          (this.sheetE === l.e ? " sel" : ""),
        "data-light": l.e
      });
      g.appendChild(this.el0("circle", { cx: l.x, cy: l.y, r: 30, fill: "transparent", stroke: "none" }));
      g.appendChild(
        this.el0("circle", Object.assign({ cx: l.x, cy: l.y, r: 13, class: "ring" }, c && !ur ? { style: "stroke:" + c } : {}))
      );
      if (on && !ur) {
        const C = 2 * Math.PI * 19;
        const dash = (b * C).toFixed(1);
        g.appendChild(
          this.el0(
            "circle",
            Object.assign(
              {
                cx: l.x,
                cy: l.y,
                r: 19,
                class: "arc",
                transform: `rotate(-90 ${l.x} ${l.y})`,
                "stroke-dasharray": dash + " " + C.toFixed(1)
              },
              c ? { style: "stroke:" + c } : {}
            )
          )
        );
      }
      g.appendChild(
        this.el0(
          "circle",
          Object.assign({ cx: l.x, cy: l.y, r: on && !ur ? 5 : 3.5, class: "core" }, c && !ur ? { style: "fill:" + c } : {})
        )
      );
      const t = this.el0("text", {
        x: l.x,
        y: l.y + 36,
        class: "lbl" + (ur ? " off-marks" : ""),
        "text-anchor": "middle"
      });
      t.textContent = this.nameFor(l.e) + (ur ? " \xB7 no link" : on ? " " + this.brightness(l.e) + "%" : "");
      g.appendChild(t);
      gl.appendChild(g);
    });
  }

  paintEntity(e) {
    this._syncStateSig(e);
    this.paintLamps();
    this.paintRoomsDynamic();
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
        const ur = this.unreachable(l.e);
        const on = this.isOn(l.e) && !ur;
        const b = this.brightness(l.e);
        const c = on ? this.lampHex(l.e) : null;
        const d = document.createElement("div");
        d.className = "item";
        d.dataset.light = l.e;
        const sw = document.createElement("span");
        sw.className = "sw" + (on ? " on" : "");
        if (on) {
          const col = c || P.lamp;
          sw.style.background = col;
          sw.style.boxShadow = "0 0 9px " + col;
        }
        const nm = document.createElement("span");
        nm.className = "nm";
        nm.textContent = this.nameFor(l.e);
        const sub = document.createElement("span");
        sub.className = "sub";
        if (ur) sub.style.color = P.lamp;
        sub.textContent = ur ? "no link" : on ? b + "%" : "off";
        d.appendChild(sw);
        d.appendChild(nm);
        d.appendChild(sub);
        if (on) {
          const lvl = document.createElement("span");
          lvl.className = "lvl";
          lvl.style.width = b + "%";
          lvl.style.background = c || P.lamp;
          d.appendChild(lvl);
        }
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
    const chips = this.el("#chips");
    if (!chips) return;
    chips.textContent = "";
    const addChip = (cls, parts) => {
      const sp = document.createElement("span");
      if (cls) sp.className = cls;
      parts.forEach((p) => {
        if (typeof p === "string") {
          sp.appendChild(document.createTextNode(p));
        } else if (p && p.b != null) {
          const b = document.createElement("b");
          b.textContent = String(p.b);
          sp.appendChild(b);
        }
      });
      chips.appendChild(sp);
    };
    addChip("clk", [this.clockText || ""]);
    const w = this.states["weather.home"];
    if (w && w.state && !w.state.startsWith("unavailable")) {
      const a = w.attributes || {};
      const parts = [String(w.state) + " ", { b: Math.round(a.temperature) + (a.temperature_unit || "") }];
      if (a.humidity != null) parts.push(" \xB7 hm ", { b: Math.round(a.humidity) + "%" });
      if (a.wind_speed != null) parts.push(" \xB7 wind ", { b: Math.round(a.wind_speed) + (a.wind_speed_unit || "") });
      addChip("", parts);
    }
    const dusk = this.hmOf("sensor.sun_next_dusk");
    if (dusk) addChip("", ["dusk ", { b: dusk }]);
    const list = this.states["todo.shopping_list"];
    if (list && /^\d+$/.test(list.state) && list.state !== "0") {
      addChip("", ["list ", { b: list.state }]);
    }
    const home = Object.keys(this.states)
      .filter((k) => k.startsWith("person."))
      .filter((k) => this.states[k].state === "home").length;
    if (home) addChip("", [{ b: home }, " home"]);
    const on = this.L.lights.filter((l) => this.isOn(l.e) && !this.unreachable(l.e)).length;
    addChip("", [{ b: on }, "/" + this.L.lights.length + " lights"]);
    const ur = this.L.lights.filter((l) => this.unreachable(l.e)).length;
    if (ur) addChip("warn", [ur + " no link"]);
    if (this.connWarn) addChip("warn", [this.connLabel == null ? "" : String(this.connLabel)]);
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
    this._toastT = setTimeout(() => (e.className = bad ? "bad" : ""), bad ? 5200 : 2600);
  }

  /* ---------- pointer ---------- */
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
        if (ev.pointerType !== "mouse") {
          this.act.hold = setTimeout(() => {
            if (this.act && !this.act.moved) {
              const e = this.act.e;
              this.act = null;
              this.openLightSheet(e);
            }
          }, 480);
        }
      }
      this.cap(svg, ev);
    });
    svg.addEventListener("pointermove", (ev) => {
      const a = this.act;
      if (!a) return;
      const dx = ev.clientX - a.sx;
      const dy = ev.clientY - a.sy;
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
        const w = this.toWorld(ev);
        const g = this.grid();
        if (!a.pushed) {
          this.pushUndo();
          a.pushed = true;
        }
        l.x = Math.round(w.x / g) * g;
        l.y = Math.round(w.y / g) * g;
        this.paintLamps();
        const r = this.roomAt(l.x, l.y);
        this.setHint(
          this.nameFor(a.e),
          P.ui,
          ` ${l.x}, ${l.y} \xB7 ` + (r ? r.name : "outside every room \u2014 will show as unplaced")
        );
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
    const finish = () => {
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
    svg.addEventListener(
      "wheel",
      (ev) => {
        ev.preventDefault();
        const w = this.toWorld(ev);
        const k = ev.deltaY > 0 ? 1.12 : 0.89;
        this.VB.w = Math.max(320, Math.min(3200, this.VB.w * k));
        this.VB.h = (this.VB.w * this.BASE.h) / this.BASE.w;
        this.VB.x = w.x - (w.x - this.VB.x) * k;
        this.VB.y = w.y - (w.y - this.VB.y) * k;
        this.applyVB();
      },
      { passive: false }
    );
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

  dragVertex(a, w) {
    if (!a.refs || !a.refs.length) return;
    if (!a.pushed) {
      this.pushUndo();
      a.pushed = true;
    }
    const g = this.grid();
    const tol = g * 0.5;
    const touched = new Set(a.refs.map((r) => r.room));
    let x = Math.round(w.x / g) * g;
    let y = Math.round(w.y / g) * g;
    const guides = [];
    let bx = null;
    let by = null;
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
      const wasRect = this.isRect(room.p);
      const old = room.p[ref.i];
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
    guides.forEach((v) =>
      gg.appendChild(this.el0("line", { x1: v[0], y1: v[1], x2: v[2], y2: v[3], class: "guide" }))
    );
    const ct = this.el0("text", { x, y: y - 14, class: "coord", "text-anchor": "middle" });
    ct.textContent = x + ", " + y;
    gg.appendChild(ct);
    this.paint();
    this.setHint(
      `${x}, ${y}`,
      P.ui,
      ` \xB7 grid ${g} \xB7 ` +
        (a.refs.length > 1 ? a.refs.length + " rooms share this corner" : "1 room") +
        (anyRect ? " \xB7 rectangle locked" : " \xB7 freeform")
    );
  }

  refLimits(refs, touched, g) {
    let x0 = -100;
    let x1 = 1400;
    let y0 = -100;
    let y1 = 940;
    this.L.rooms.forEach((r) => {
      if (!touched.has(r.id)) return;
      refs
        .filter((ref) => ref.room === r.id)
        .forEach((ref) => {
          const p = r.p[ref.i];
          if (!p) return;
          const xs = r.p
            .filter((q, i) => i !== ref.i)
            .map((q) => q[0])
            .filter((v) => Math.abs(v - p[0]) > 1);
          const ys = r.p
            .filter((q, i) => i !== ref.i)
            .map((q) => q[1])
            .filter((v) => Math.abs(v - p[1]) > 1);
          if (xs.length) {
            const lo = Math.min.apply(null, xs);
            const hi = Math.max.apply(null, xs);
            if (p[0] <= lo) x1 = Math.min(x1, hi - g);
            else x0 = Math.max(x0, lo + g);
          }
          if (ys.length) {
            const lo = Math.min.apply(null, ys);
            const hi = Math.max.apply(null, ys);
            if (p[1] <= lo) y1 = Math.min(y1, hi - g);
            else y0 = Math.max(y0, lo + g);
          }
        });
    });
    return { x0, x1, y0, y1 };
  }

  /* ---------- brightness ring ---------- */
  startRing() {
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
    arc.setAttribute("stroke-dasharray", ((pct / 100) * C).toFixed(1) + " " + C.toFixed(1));
    arc.setAttribute("transform", `rotate(-90 ${l.x} ${l.y})`);
    this.setHint(`${this.nameFor(e)} ${pct}%`, P.lamp, " \xB7 release to apply");
  }

  endRing(e) {
    const pct = this.ringPct;
    this.ringOn = false;
    this.ringPct = null;
    this.paintLamps();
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
    const s = this.el("#sheet");
    const on = this.isOn(e);
    const b = this.brightness(e) || 100;
    const col = this.canColor(e);
    s.innerHTML = `<div class="hd"><b>${escHtml(this.nameFor(e))}</b><span>${escHtml(
      this.roomFor(e) ? this.roomFor(e).name : "unplaced"
    )} \xB7 ${on ? "on " + b + "%" : "off"}</span></div>
      <div class="bar" id="barB"><div class="cap">Brightness</div><div class="fill" style="width:${
        on ? b : 0
      }%"></div><div class="pct">${on ? b + "%" : "\u2014"}</div></div>
      ${
        this.canTemp(e)
          ? `<div class="bar" id="barK" style="height:46px;margin-top:10px"><div class="cap">Warm \u21C4 Cool</div><div class="fill" style="width:${
              this.sheetK ? ((this.sheetK - 2e3) / 4535) * 100 : 60
            }%;background:linear-gradient(90deg,#FF9D4A,#E6F0FF)"></div><div class="pct" style="font-size:15px">${
              this.sheetK ? this.sheetK + "K" : "\u2014"
            }</div></div>`
          : ""
      }
      ${
        col
          ? `<div class="bar hue" id="barH" style="height:54px;margin-top:10px"><div class="bg"></div><div class="cap">Hue</div><div class="thumb" style="left:${(
              this.sheetH / 3.6
            ).toFixed(2)}%"></div><div class="pct" style="font-size:15px">${Math.round(this.sheetH)}\xB0</div></div>
      <div class="bar sat" id="barS" style="height:38px;margin-top:8px"><div class="bg" style="background:linear-gradient(90deg,#FFFFFF,${hsHex(
        this.sheetH,
        100,
        100
      )})"></div><div class="cap">Saturation</div><div class="thumb" style="left:${this.sheetS.toFixed(
              1
            )}%"></div><div class="pct" style="font-size:15px">${Math.round(this.sheetS)}%</div></div>
      <div class="swatches">${SWATCHES.map(
        (w) =>
          `<div class="swatch${w.s ? "" : " w"}" data-hue="${w.h}" data-sat="${w.s}" style="background:${
            w.s ? hsHex(w.h, w.s, 100) : "transparent"
          }">${w.n}</div>`
      ).join("")}</div>`
          : ""
      }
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
    if (this.canTemp(e)) {
      this.bindBar("#barK", this.sheetK ? ((this.sheetK - 2e3) / 4535) * 100 : 60, (v) => {
        this.sheetK = Math.round(2e3 + (4535 * v) / 100);
        this.sheetS = 0;
        if (this.isOn(e)) this.call("turn_on", { entity_id: e, kelvin: this.sheetK });
      });
    }
    if (col) {
      this.bindBar("#barH", this.sheetH / 3.6, (v) => this.pickHs(e, v * 3.6, this.sheetS), null, (v) => Math.round(v * 3.6) + "\xB0");
      this.bindBar("#barS", this.sheetS, (v) => this.pickHs(e, this.sheetH, v), null, (v) => Math.round(v) + "%");
      s.querySelectorAll(".swatch").forEach((w) => (w.onclick = () => this.pickHs(e, +w.dataset.hue, +w.dataset.sat)));
      this.paintHs();
    }
    this.bindSheetButtons("light", e);
    s.querySelectorAll(".achip").forEach(
      (c) =>
        (c.onclick = () => {
          const id = c.dataset.anim;
          if (id === "stop") this.stopAnim(e, this.nameFor(e) + " \xB7 animation stopped");
          else this.startAnim(e, id);
        })
    );
    this.paintLamps();
  }

  openRoomSheet(roomId) {
    const r = this.L.rooms.find((x) => x.id === roomId);
    if (!r) return;
    const ls = this.roomLights(roomId);
    const lit = ls.filter((l) => this.isOn(l.e));
    const avg = lit.length ? Math.round(lit.reduce((a, l) => a + this.brightness(l.e), 0) / lit.length) : 0;
    const s = this.el("#sheet");
    s.innerHTML = `<div class="hd"><b>${escHtml(r.name)}</b><span>${lit.length}/${ls.length} on</span></div>
      <div class="bar" id="barR"><div class="cap">All lamps to level</div><div class="fill" style="width:${avg}%"></div><div class="pct" id="pR">${
      avg ? avg + "%" : "\u2014"
    }</div></div>
      <div class="row">
        <button data-act="on">All on</button><button data-act="off">All off</button>
        <button data-act="25">25%</button><button data-act="50">50%</button><button data-act="100">100%</button>
        <button data-act="close">Close</button></div>
      <div style="color:${P.faint};font-size:10.5px;margin-top:14px;letter-spacing:.06em">
        ${ls.map((l) => escHtml(this.nameFor(l.e))).join(" \xB7 ") || "no lamps placed here yet"}</div>`;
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
    this.el("#sheet")
      .querySelectorAll("[data-act]")
      .forEach((b) => {
        b.onclick = () => {
          const a = b.dataset.act;
          if (a === "close") return this.closeSheet();
          if (kind === "light") {
            const col = this.canColor(id) ? [this.sheetH, this.sheetS] : null;
            if (a === "off") this.call("turn_off", { entity_id: id });
            else this.turnOn(id, a === "on" ? this.brightness(id) || 100 : +a, this.sheetK, col);
          } else {
            if (a === "off") this.roomAction(id, "off");
            else {
              const pct = a === "on" ? 100 : +a;
              this.roomAction(id, "on", Number.isFinite(pct) ? pct : 100);
            }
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
    let last = start;
    let fired = 0;
    const fill = bar.querySelector(".fill");
    const pctEl = bar.querySelector(".pct");
    const thumb = bar.querySelector(".thumb");
    const set = (ev) => {
      const r = bar.getBoundingClientRect();
      const v = Math.max(0, Math.min(100, Math.round(((ev.clientX - r.left) / r.width) * 100)));
      last = v;
      if (thumb) thumb.style.left = v + "%";
      else if (fill) fill.style.width = v + "%";
      if (pctEl && sel !== "#barR" && pctEl.id !== "pR") {
        pctEl.textContent = fmt ? fmt(v) : sel === "#barK" ? Math.round(2e3 + (4535 * v) / 100) + "K" : v + "%";
      }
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

  async allOff(requireConfirm) {
    const onList = this.L.lights.filter((l) => this.isOn(l.e) && !this.unreachable(l.e));
    const ur = this.L.lights.filter((l) => this.unreachable(l.e)).length;
    if (!onList.length) {
      return this.toast("every reachable mapped lamp is already off" + (ur ? " (" + ur + " unreachable)" : ""));
    }
    if (requireConfirm && !confirm("Turn off all " + onList.length + " mapped lamps?")) return;
    for (const l of onList) await this.call("turn_off", { entity_id: l.e });
    this.toast("all off \xB7 " + onList.length + " lamps" + (ur ? " \xB7 " + ur + " unreachable skipped" : ""));
  }

  bindHeader() {
    this.el("#bHome").onclick = () => this.homeVB();
    this.el("#bAllOff").onclick = () => this.allOff(true);
    this.el("#bEdit").onclick = () => this.setEdit(true);
    this.el("#bDone").onclick = () => this.setEdit(false);
    this.el("#bUndo").onclick = () => this.undo();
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
      if (
        !this.root.isConnected ||
        (!this.wrap.contains(document.activeElement) &&
          ["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement.tagName))
      ) {
        return;
      }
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
          this.setHint(
            this.nameFor(l.e),
            P.ui,
            ` ${l.x}, ${l.y} \xB7 ` + (r ? r.name : "outside every room \u2014 will show as unplaced")
          );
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
      const sw = document.createElement("span");
      sw.className = "sw";
      sw.style.background = this.roomColor(r);
      const inp = document.createElement("input");
      inp.style.cssText = `flex:1;min-height:28px;padding:4px 6px;background:${P.bg};color:${P.txt};border:1px solid ${P.line};border-radius:3px;font:inherit`;
      inp.value = r.name == null ? "" : String(r.name);
      inp.addEventListener("change", (ev) => {
        r.name = ev.target.value;
        this.save();
        this.paint();
      });
      const del = document.createElement("button");
      del.setAttribute("data-del", r.id == null ? "" : String(r.id));
      del.title = "Delete room";
      del.textContent = "\u2715";
      del.addEventListener("click", () => {
        this.pushUndo();
        this.L.rooms = this.L.rooms.filter((x) => x.id !== r.id);
        this.save();
        this.paint();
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
    const order = Object.keys(groups).sort((a, b) => (a === "Unplaced" ? -1 : b === "Unplaced" ? 1 : a.localeCompare(b)));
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
        const sw = document.createElement("span");
        sw.className = "sw" + (this.isOn(l.e) ? " on" : "");
        const nm = document.createElement("span");
        nm.className = "nm";
        nm.textContent = this.nameFor(l.e);
        const rm = document.createElement("button");
        rm.setAttribute("data-rm", l.e == null ? "" : String(l.e));
        rm.title = "Remove from map";
        rm.textContent = "\u2715";
        rm.onclick = () => {
          this.pushUndo();
          this.L.lights = this.L.lights.filter((x) => x.e !== l.e);
          this.save();
          this.paint();
        };
        d.appendChild(sw);
        d.appendChild(nm);
        d.appendChild(rm);
        tray.appendChild(d);
      });
    });
    this.el("#addRoom").onclick = () => {
      this.pushUndo();
      const g = this.grid();
      const x0 = 600;
      const y0 = 300;
      const w = 8 * g;
      const h = 6 * g;
      const id = "room" + Date.now().toString(36);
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
        this.L = JSON.parse(JSON.stringify(this.defaultLayout));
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
      this.knownLights[id] = s.attributes.friendly_name || id.split(".").pop();
    });
    this.L.lights = this.L.lights.filter((l) => {
      const s = this.states[l.e];
      return !s || s.attributes.available !== false;
    });
  }
}
