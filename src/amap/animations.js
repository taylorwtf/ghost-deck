export function hsToRgb(h, s, v) {
  h = (h % 360 + 360) % 360;
  s /= 100;
  v /= 100;
  const c = v * s;
  const x = c * (1 - Math.abs(h / 60 % 2 - 1));
  const m = v - c;
  const seg = [
    [c, x, 0],
    [x, c, 0],
    [0, c, x],
    [0, x, c],
    [x, 0, c],
    [c, 0, x]
  ][Math.floor(h / 60) % 6];
  return seg.map((q) => Math.round((q + m) * 255));
}

export function rgbToHs(r, g, b) {
  const M = Math.max(r, g, b);
  const m = Math.min(r, g, b);
  const d = M - m;
  let h = 0;
  if (d) {
    h = M === r ? 60 * ((g - b) / d % 6) : M === g ? 60 * ((b - r) / d + 2) : 60 * ((r - g) / d + 4);
  }
  return [(h + 360) % 360, M ? d / M * 100 : 0];
}

export function hex(c) {
  return "#" + c.map((v) => Math.max(0, Math.min(255, v)).toString(16).padStart(2, "0")).join("");
}

export function hsHex(h, s, v) {
  return hex(hsToRgb(h, s, v));
}

export const SWATCHES = [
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

export function hueLerp(a, b, f) {
  let d = (b - a) % 360;
  if (d > 180) d -= 360;
  if (d < -180) d += 360;
  return a + d * f;
}

export function kfHue(p, pts) {
  const n = pts.length;
  const u = p * n;
  const i = Math.floor(u) % n;
  return hueLerp(pts[i], pts[(i + 1) % n], u - Math.floor(u));
}

export function noise1(i) {
  const x = Math.sin(i * 127.1 + 311.7) * 43758.5453;
  return x - Math.floor(x);
}

export const ANIMS = [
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
    fn: (p, k) => ({
      h: 6 + 30 * noise1(k),
      s: 88 + 10 * noise1(k * 3),
      b: 45 + 40 * noise1(k * 2 + 7)
    })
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
    fn: (p) => ({
      h: 4 + 16 * (0.5 + 0.5 * Math.sin(2 * Math.PI * p)),
      s: 95,
      b: 60 + 25 * Math.sin(2 * Math.PI * p)
    })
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
    fn: (p, k) => ({
      h: null,
      b: Math.max(25, Math.min(95, 45 + 32 * Math.sin(2 * Math.PI * p * 3) + 15 * noise1(k)))
    })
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
