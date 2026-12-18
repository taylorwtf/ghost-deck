export class RestBridge {
  constructor(core) {
    this.core = core;
    this.canSettings = true;
    this.sim = true;
    this.label = "offline";
    this.ws = null;
    this.wsRetry = 0;
    this.token = null;
    this.base = "";
    this._pending = {};
    this._wsid = 100;
    this._etag = null;
    this._polling = false;
    this._visBound = false;
    this.init();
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

  autoAuth() {
    this.core.setConn("connecting\u2026");
    fetch("amap.session", { cache: "no-store" })
      .then((r) => {
        if (!r.ok) throw new Error("credential HTTP " + r.status);
        return r.text();
      })
      .then((t) => {
        const tok = (t || "").trim();
        if (!tok) throw new Error("credential empty");
        this.token = tok;
        localStorage.setItem("amap_token", tok);
        return this.connect();
      })
      .catch((e) => {
        this.sim = true;
        this.core.setConn("not connected (" + e.message + ")", true);
      });
  }

  async api(path, opts) {
    const headers = { "Content-Type": "application/json" };
    if (this.token && !this.isProxyBase()) {
      headers.Authorization = "Bearer " + this.token;
    }
    const r = await fetch(this.base + path, Object.assign({ headers }, opts || {}));
    if (!r.ok) throw new Error(path.split("/").slice(-1)[0] + " HTTP " + r.status);
    return r.json();
  }

  statesPath() {
    return this.isProxyBase() ? "/api/states?scope=map" : "/api/states";
  }

  async fetchStates(useEtag) {
    const headers = { "Content-Type": "application/json" };
    if (this.token && !this.isProxyBase()) {
      headers.Authorization = "Bearer " + this.token;
    }
    if (useEtag && this._etag) {
      headers["If-None-Match"] = this._etag;
    }
    const path = this.statesPath();
    const r = await fetch(this.base + path, { headers });
    if (r.status === 304) {
      if (r.headers && typeof r.headers.get === "function") {
        const et = r.headers.get("ETag") || r.headers.get("etag");
        if (et) this._etag = et;
      }
      return null;
    }
    if (!r.ok) throw new Error(path.split("/").slice(-1)[0] + " HTTP " + r.status);
    if (r.headers && typeof r.headers.get === "function") {
      const et = r.headers.get("ETag") || r.headers.get("etag");
      if (et) this._etag = et;
    }
    return r.json();
  }

  async connect() {
    this.core.setConn("connecting\u2026");
    this._etag = null;
    try {
      const st = await this.fetchStates(false);
      const map = {};
      if (st) st.forEach((s) => (map[s.entity_id] = s));
      this.sim = false;
      this.core.setConn("live");
      this.core.setStates(map);
      clearInterval(this._poll);
      this._poll = setInterval(() => this.poll(), 2e4);
      if (!this._visBound && typeof document !== "undefined" && document.addEventListener) {
        this._visBound = true;
        this._onVis = () => {
          if (typeof document !== "undefined" && !document.hidden) {
            this.poll();
          }
        };
        document.addEventListener("visibilitychange", this._onVis);
      }
      this.wsConnect();
      this.pullLayout();
    } catch (e) {
      if (!this.isProxyBase() && !this.autoTried) {
        this.autoTried = true;
        return this.autoAuth();
      }
      this.sim = true;
      this.core.setConn(
        this.token || this.isProxyBase() ? "auth failed (" + e.message + ")" : "not connected",
        true
      );
    }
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
          ws.send(JSON.stringify({ id: 1, type: "subscribe_events", event_type: "state_changed" }));
          this.core.setConn("live");
          this.core.connWarn = false;
        } else if (m.type === "event") {
          const s = m.event.new_state;
          if (!s) return;
          this.core.states[s.entity_id] = s;
          if (s.entity_id === "sun.sun") this.core.setDay(s.state === "above_horizon");
          if (s.entity_id.startsWith("light.") || s.entity_id.startsWith("switch.")) {
            this.core.paintEntity(s.entity_id);
          } else {
            this.core.paintChips();
          }
        } else if (m.type === "result") {
          const p = this._pending[m.id];
          if (!p) return;
          delete this._pending[m.id];
          if (m.success) p.resolve(m.result);
          else p.reject(new Error((m.error && m.error.message) || "ws command failed"));
        } else if (m.type === "auth_not_required") {
          this.wsRetry = 0;
        }
      };
      ws.onclose = () => {
        this.ws = null;
        const n = this.wsRetry++;
        if (n === 3) this.core.setConn("live (websocket down, polling)", true);
        const dl = Math.min(3e4, 800 * Math.pow(2, Math.min(n, 6))) + Math.random() * 900;
        setTimeout(() => this.wsConnect(), dl);
      };
      ws.onerror = () => {
      };
    } catch (e) {
      this.core.setConn("live (websocket unavailable)", true);
    }
  }

  async poll() {
    if (this.sim) return;
    if (typeof document !== "undefined" && document.hidden) return;
    if (this._polling) return;
    this._polling = true;
    try {
      const st = await this.fetchStates(true);
      if (st !== null) {
        const map = {};
        st.forEach((s) => (map[s.entity_id] = s));
        this.core.setStates(map);
      }
      if (!this.ws || this.ws.readyState > 1) this.wsConnect();
    } catch (e) {
    } finally {
      this._polling = false;
    }
  }

  async refresh(eid) {
    try {
      const s = await this.api("/api/states/" + eid);
      this.core.states[eid] = s;
    } catch (e) {
      const st = await this.api(this.statesPath());
      this.core.states = {};
      st.forEach((s) => (this.core.states[s.entity_id] = s));
    }
  }

  callService(dom, svc, data) {
    return this.api("/api/services/" + dom + "/" + svc, {
      method: "POST",
      body: JSON.stringify(data)
    });
  }

  static get LAYOUT_PATH() {
    return "amap-layout";
  }

  static get STORE_MARK() {
    return "amap-layout-store";
  }

  static unpack(cfg) {
    for (const v of (cfg && cfg.views) || []) {
      for (const c of (v && v.cards) || []) {
        if (!c || typeof c.content !== "string" || c.content.indexOf("__kind") < 0) continue;
        try {
          const j = JSON.parse(c.content);
          if (j && j.__kind === RestBridge.STORE_MARK && j.layout && j.layout.rooms) return j;
        } catch (e) {
        }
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
    const defLayout = core.defaultLayout || { meta: { planRev: 0 }, rooms: [], lights: [] };
    const srev = (j.layout.meta && j.layout.meta.planRev) || 0;
    const frev = (defLayout.meta && defLayout.meta.planRev) || 0;
    if (srev === frev) {
      core.L = j.layout;
      core.paint();
      return;
    }
    if (srev < frev) {
      localStorage.setItem("amap_layout_prev", JSON.stringify(j.layout));
      core.L = JSON.parse(JSON.stringify(defLayout));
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
        const body = JSON.stringify({
          __kind: RestBridge.STORE_MARK,
          at: new Date().toISOString(),
          layout: L
        });
        this.callWS("lovelace/config/save", {
          url_path: RestBridge.LAYOUT_PATH,
          config: { views: [{ title: "internal", cards: [{ type: "markdown", content: body }] }] }
        })
          .then(resolve)
          .catch(reject);
      }, 1200);
    });
  }

  settings() {
    return {
      token: this.isProxyBase() ? "" : localStorage.getItem("amap_token") || "",
      origin: localStorage.getItem("amap_origin") || "",
      bmode: localStorage.getItem("amap_bmode") || "instant",
      status: `${this.base} \xB7 ${
        !this.sim
          ? "connected, " + Object.keys(this.core.states).filter((k) => k.startsWith("light.")).length + " lights"
          : "not connected"
      }`
    };
  }

  applySettings(s) {
    if (s.origin) localStorage.setItem("amap_origin", s.origin);
    else localStorage.removeItem("amap_origin");
    localStorage.setItem("amap_bmode", s.bmode || "instant");
    this.base = (s.origin || location.origin).replace(/\/$/, "");
    if (this.isProxyBase()) {
      try {
        localStorage.removeItem("amap_token");
      } catch (e) {
      }
      this.token = null;
    } else {
      if (s.token) localStorage.setItem("amap_token", s.token);
      else localStorage.removeItem("amap_token");
      this.token = s.token || RestBridge.tokenFromSession();
    }
    this.connect();
  }
}
