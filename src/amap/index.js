import { readRuntimeConfig } from "./config.js";
import { MapCore } from "./map-core.js";
import { RestBridge } from "./rest-bridge.js";

(function standalone() {
  const host = document.getElementById("amap-root");
  if (!host) return;
  const q = new URLSearchParams(location.search);
  const config = readRuntimeConfig();
  const core = new MapCore(host, { kiosk: q.get("kiosk") === "1", config });
  if (q.get("layout") === "reset") localStorage.removeItem("amap_layout");
  try {
    const j = JSON.parse(localStorage.getItem("amap_layout") || "null");
    if (j && j.rooms && j.lights && j.rooms.length) {
      core.L = j;
      if (!core.L.scenes || !core.L.scenes.length) {
        core.L.scenes = JSON.parse(JSON.stringify(core.defaultLayout.scenes || []));
      }
    }
  } catch (e) {
  }
  core.paint();
  core.voiceInit();
  window.amap = { core, bridge: new RestBridge(core) };
  window.amapIntent = {
    rooms: () => core.L.rooms.map((r) => ({ id: r.id, name: r.name, lamps: core.roomLights(r.id).length })),
    lights: () =>
      core.L.lights.map((l) => ({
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
