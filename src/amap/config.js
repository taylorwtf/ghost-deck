export const DEFAULT_ORIGIN_PLACEHOLDER = "http://homeassistant.local:8123";

export const EMPTY_LAYOUT = {
  meta: { name: "Apartment", grid: 25, planRev: 0 },
  rooms: [],
  lights: [],
  furn: [],
  doors: [],
  scenes: []
};

function clone(obj) {
  return JSON.parse(JSON.stringify(obj));
}

export function normalizeLayout(layout) {
  if (!layout || typeof layout !== "object") return clone(EMPTY_LAYOUT);
  const meta = layout.meta && typeof layout.meta === "object" ? layout.meta : {};
  return {
    meta: {
      name: typeof meta.name === "string" && meta.name ? meta.name : EMPTY_LAYOUT.meta.name,
      grid: typeof meta.grid === "number" && meta.grid > 0 ? meta.grid : EMPTY_LAYOUT.meta.grid,
      planRev: typeof meta.planRev === "number" ? meta.planRev : EMPTY_LAYOUT.meta.planRev
    },
    rooms: Array.isArray(layout.rooms) ? clone(layout.rooms) : [],
    lights: Array.isArray(layout.lights) ? clone(layout.lights) : [],
    furn: Array.isArray(layout.furn) ? clone(layout.furn) : [],
    doors: Array.isArray(layout.doors) ? clone(layout.doors) : [],
    scenes: Array.isArray(layout.scenes) ? clone(layout.scenes) : []
  };
}

export function normalizeConfig(raw) {
  const cfg = raw && typeof raw === "object" ? raw : {};
  const known = cfg.knownLights && typeof cfg.knownLights === "object" ? Object.assign({}, cfg.knownLights) : {};
  const voiceUrl = typeof cfg.voiceUrl === "string" ? cfg.voiceUrl.trim() : "";
  const originPlaceholder =
    typeof cfg.originPlaceholder === "string" && cfg.originPlaceholder.trim()
      ? cfg.originPlaceholder.trim()
      : DEFAULT_ORIGIN_PLACEHOLDER;
  return {
    layout: normalizeLayout(cfg.layout),
    knownLights: known,
    voiceUrl,
    originPlaceholder
  };
}

export function readRuntimeConfig() {
  if (typeof window !== "undefined" && window.__AMAP_CONFIG__ && typeof window.__AMAP_CONFIG__ === "object") {
    return normalizeConfig(window.__AMAP_CONFIG__);
  }
  if (typeof document !== "undefined" && document.getElementById) {
    const el = document.getElementById("amap-config");
    if (el && el.textContent) {
      try {
        return normalizeConfig(JSON.parse(el.textContent));
      } catch (e) {
      }
    }
  }
  return normalizeConfig(null);
}
