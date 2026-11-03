// ─── Procedural concept silhouettes from parsed text (Concept & Silhouette Pass) ─
import type { Category, MeshMode, ShapeDef, Vec2 } from '../types';
import { loopsToShapes, traceContours } from './imageProcessing';
import { circlePts, rectPts, rng } from './util';

export interface GenResult {
  shapes: ShapeDef[];
  mode: MeshMode;
  profile?: Vec2[];
  floorPlans?: ShapeDef[][];
  depth: number;
  inflation: number;
  bevelSize: number;
  floorHeight?: number;
}

const S = (outer: Vec2[], holes: Vec2[][] = []): ShapeDef => ({ outer, holes });

function teardrop(cx: number, cy: number, r: number, n = 18): Vec2[] {
  const out: Vec2[] = [];
  for (let i = 0; i < n; i++) {
    const t = (i / n) * Math.PI * 2;
    const x = Math.sin(t) * Math.pow(Math.sin(t / 2), 1.2) * r * 0.75;
    const y = -Math.cos(t) * r;
    out.push([cx + x, cy + y]);
  }
  return out;
}

function mirror(rightHalfBottomToTop: Vec2[]): Vec2[] {
  const right = rightHalfBottomToTop;
  const left = right
    .slice()
    .reverse()
    .map(([x, y]) => [-x, y] as Vec2)
    .filter(([x]) => x !== 0);
  return right.concat(left);
}

function starPts(cx: number, cy: number, ro: number, ri: number, n: number, rot = Math.PI / 2): Vec2[] {
  const out: Vec2[] = [];
  for (let i = 0; i < n * 2; i++) {
    const r = i % 2 === 0 ? ro : ri;
    const a = rot + (i / (n * 2)) * Math.PI * 2;
    out.push([cx + Math.cos(a) * r, cy + Math.sin(a) * r]);
  }
  return out;
}

// ─── Weapons ────────────────────────────────────────────────────────────────

function blade(arch: string, desc: string[], r: () => number): ShapeDef[] {
  const dagger = /dagger|knife/.test(arch);
  const katana = /katana|saber|sabre/.test(arch);
  const claymore = /claymore/.test(arch);
  const L = dagger ? 0.34 : claymore ? 1.25 : katana ? 1.0 : 0.85 + r() * 0.15;
  const w = (dagger ? 0.05 : claymore ? 0.11 : katana ? 0.045 : 0.075) * (0.9 + r() * 0.2);
  const gripH = dagger ? 0.11 : claymore ? 0.32 : 0.22;
  const guardH = 0.045;
  const y0 = gripH + guardH; // blade base
  const curve = katana ? 0.12 : desc.includes('weeping') ? 0.03 : 0;
  const serr = desc.includes('serrated');
  const n = 28;
  const right: Vec2[] = [];
  const left: Vec2[] = [];
  for (let i = 0; i <= n; i++) {
    const t = i / n;
    const taper = t < 0.78 ? 1 - t * 0.18 : (1 - 0.78 * 0.18) * (1 - (t - 0.78) / 0.22);
    const cx = curve * t * t * L;
    let hw = (w / 2) * Math.max(0, taper);
    const y = y0 + t * L;
    let hwR = hw;
    if (serr && t > 0.08 && t < 0.75 && i % 2 === 1) hwR += w * 0.18;
    // weeping: drip-like scallops on the left edge
    if (desc.includes('weeping') && t > 0.12 && t < 0.7) hw -= Math.max(0, Math.sin(t * Math.PI * 9)) * w * 0.12;
    right.push([cx + hwR, y]);
    left.push([cx - hw, y]);
  }
  right[right.length - 1] = [curve * L, y0 + L];
  const bladeOuter = right.concat(left.reverse().slice(1));
  const holes: Vec2[][] = [];
  if (desc.includes('weeping')) {
    for (let k = 0; k < 3; k++) {
      const t = 0.2 + k * 0.17;
      holes.push(teardrop(curve * t * t * L, y0 + t * L, w * 0.18).map(([x, y]) => [x, y] as Vec2));
    }
  } else if (!dagger && !katana) {
    // fuller
    const fw = w * 0.12;
    holes.push(rectPts(-fw, y0 + L * 0.08, fw, y0 + L * 0.55));
  }
  const gw = (dagger ? 0.12 : claymore ? 0.42 : katana ? 0.09 : 0.26 + r() * 0.08) / 2;
  const guard: Vec2[] = katana
    ? circlePts(0, gripH + guardH / 2, gw, 20)
    : [
        [-gw, gripH] as Vec2,
        [gw, gripH],
        [gw * 1.08, gripH + guardH * 1.4],
        [gw * 0.6, gripH + guardH],
        [-gw * 0.6, gripH + guardH],
        [-gw * 1.08, gripH + guardH * 1.4],
      ];
  const grip = rectPts(-0.018, 0.035, 0.018, gripH + 0.002);
  const pommel = desc.includes('weeping') ? teardrop(0, 0.03, 0.035) : circlePts(0, 0.03, 0.032, 16);
  return [S(bladeOuter, holes), S(guard), S(grip), S(pommel)];
}

function polearm(arch: string, r: () => number): ShapeDef[] {
  const H = arch === 'staff' || arch === 'wand' ? (arch === 'wand' ? 0.35 : 1.7) : 1.9;
  const sw = arch === 'wand' ? 0.012 : 0.028;
  const shaft = rectPts(-sw / 2, 0, sw / 2, H);
  if (arch === 'staff' || arch === 'wand') {
    const ro = arch === 'wand' ? 0.035 : 0.14;
    const ring = S(circlePts(0, H + ro * 0.9, ro, 28), [circlePts(0, H + ro * 0.9, ro * 0.7, 28)]);
    const gem = S(starPts(0, H + ro * 0.9, ro * 0.5, ro * 0.22, 4 + Math.floor(r() * 3)));
    return [S(shaft), ring, gem];
  }
  if (arch === 'axe') {
    const hy = H * 0.82;
    const head: Vec2[] = [];
    for (let i = 0; i <= 16; i++) {
      const a = -Math.PI / 2.4 + (i / 16) * (Math.PI / 1.2);
      head.push([0.04 + Math.cos(a) * 0.32, hy + Math.sin(a) * 0.22]);
    }
    head.push([0.02, hy + 0.06], [0.02, hy - 0.06]);
    return [S(rectPts(-sw / 2, 0, sw / 2, H * 0.95)), S(head)];
  }
  if (arch === 'hammer' || arch === 'mace') {
    const hy = H * 0.55;
    const head = arch === 'mace' ? starPts(0, hy + 0.1, 0.13, 0.08, 8) : rectPts(-0.16, hy, 0.16, hy + 0.17);
    return [S(rectPts(-sw / 2, 0, sw / 2, hy + 0.05)), S(head)];
  }
  if (arch === 'scythe') {
    const tip: Vec2[] = [];
    for (let i = 0; i <= 18; i++) {
      const t = i / 18;
      tip.push([-t * 0.65, H - 0.02 + Math.sin(t * Math.PI) * 0.12 - t * 0.12]);
    }
    for (let i = 18; i >= 0; i--) {
      const t = i / 18;
      tip.push([-t * 0.65, H - 0.02 + Math.sin(t * Math.PI) * 0.12 - t * 0.12 - 0.07 * (1 - t)]);
    }
    return [S(shaft), S(tip)];
  }
  if (arch === 'bow') {
    const outer: Vec2[] = [];
    const inner: Vec2[] = [];
    for (let i = 0; i <= 24; i++) {
      const t = i / 24;
      const y = t * 1.3;
      const x = Math.sin(t * Math.PI) * 0.22;
      outer.push([x + 0.025, y]);
      inner.push([x - 0.0, y]);
    }
    return [S(outer.concat(inner.reverse())), S(rectPts(-0.004, 0.02, 0.004, 1.28))];
  }
  if (arch === 'gun' || arch === 'rifle' || arch === 'pistol') {
    const k = arch === 'pistol' ? 0.35 : 1;
    const body: Vec2[] = [
      [0, 0.1],
      [0.75 * k, 0.1],
      [0.75 * k, 0.16],
      [0.3 * k, 0.16],
      [0.25 * k, 0.2],
      [0.05 * k, 0.2],
      [0, 0.16],
    ].map(([x, y]) => [x - 0.35 * k, y] as Vec2);
    const grip: Vec2[] = [
      [0.02, 0.1],
      [0.09, 0.1],
      [0.06, 0.0],
      [-0.01, 0.0],
    ].map(([x, y]) => [x - 0.25 * k, y] as Vec2);
    return [S(body, [rectPts(-0.2 * k, 0.12, -0.05 * k, 0.14)]), S(grip)];
  }
  // spear / lance / glaive / halberd
  const leaf: Vec2[] = [];
  for (let i = 0; i <= 14; i++) {
    const t = i / 14;
    leaf.push([Math.sin(t * Math.PI) * 0.05 * (1 - t * 0.4), H + t * 0.32]);
  }
  for (let i = 13; i > 0; i--) {
    const t = i / 14;
    leaf.push([-Math.sin(t * Math.PI) * 0.05 * (1 - t * 0.4), H + t * 0.32]);
  }
  return [S(shaft), S(leaf)];
}

// ─── Apparel ────────────────────────────────────────────────────────────────

function apparel(arch: string, r: () => number): ShapeDef[] {
  if (/corset|bodice|vest/.test(arch)) {
    const right: Vec2[] = [
      [0, -0.02],
      [0.12, 0.0],
      [0.26, 0.02],
      [0.28, 0.1],
      [0.22, 0.2],
      [0.17, 0.3],
      [0.19, 0.4],
      [0.24, 0.5],
      [0.26, 0.58],
      [0.2, 0.62],
      [0.1, 0.6],
      [0, 0.55],
    ];
    const holes: Vec2[][] = [];
    for (let y = 0.06; y < 0.52; y += 0.065) {
      holes.push(circlePts(0.035, y, 0.01, 10));
      holes.push(circlePts(-0.035, y, 0.01, 10));
    }
    // boning channels
    for (const x of [0.12, -0.12]) holes.push(rectPts(x - 0.006, 0.08, x + 0.006, 0.46));
    return [S(mirror(right), holes)];
  }
  if (/cloak|cape|robe|dress|coat|tunic|jacket|skirt/.test(arch)) {
    const right: Vec2[] = [
      [0, 0],
      [0.45, 0],
      [0.32, 0.6],
      [0.24, 1.05],
      [0.28, 1.25],
      [0.18, 1.45],
      [0.0, 1.5],
    ];
    return [S(mirror(right), [teardrop(0, 1.28, 0.09)])];
  }
  if (/helm|helmet|mask|hood/.test(arch)) {
    const dome: Vec2[] = [];
    for (let i = 0; i <= 24; i++) {
      const a = (i / 24) * Math.PI;
      dome.push([Math.cos(a) * 0.15, 0.12 + Math.sin(a) * 0.18]);
    }
    dome.push([-0.15, 0.0], [-0.05, -0.04], [0.05, -0.04], [0.15, 0.0]);
    return [S(dome, [rectPts(-0.11, 0.12, -0.02, 0.16), rectPts(0.02, 0.12, 0.11, 0.16), rectPts(-0.01, 0.02, 0.01, 0.1)])];
  }
  if (/boot|greaves/.test(arch)) {
    return [S([[-0.06, 0], [0.22, 0], [0.24, 0.05], [0.08, 0.1], [0.06, 0.38], [-0.07, 0.38], [-0.08, 0.05]])];
  }
  if (/glove|gauntlet|bracer/.test(arch)) {
    const out = [S(rectPts(-0.06, 0, 0.06, 0.13))];
    for (let i = 0; i < 4; i++) out.push(S(rectPts(-0.055 + i * 0.03, 0.12, -0.035 + i * 0.03, 0.2 + (i === 1 || i === 2 ? 0.02 : 0))));
    out.push(S([[0.05, 0.03], [0.1, 0.08], [0.09, 0.11], [0.05, 0.09]]));
    return out;
  }
  // armour plate / pauldron / chestplate / cuirass
  const right: Vec2[] = [
    [0, 0],
    [0.16, 0.02],
    [0.22, 0.12],
    [0.24, 0.3],
    [0.3, 0.42],
    [0.22, 0.5],
    [0.08, 0.48],
    [0, 0.44],
  ];
  const holes: Vec2[][] = [];
  const nr = 3 + Math.floor(r() * 3);
  for (let i = 0; i < nr; i++) {
    const y = 0.08 + (i / nr) * 0.32;
    holes.push(circlePts(0.17, y, 0.008, 8), circlePts(-0.17, y, 0.008, 8));
  }
  return [S(mirror(right), holes)];
}

// ─── Architecture ───────────────────────────────────────────────────────────

function panel(arch: string, desc: string[], dims: [number, number] | undefined, text: string): ShapeDef[] {
  const [W, H] = dims ?? [2, 2.5];
  const holes: Vec2[][] = [];
  const cyber = desc.includes('cyberpunk') || /cyber|neon/.test(text);
  if (/door|gate/.test(arch) || /door/.test(text)) {
    const dw = Math.min(1.1, W * 0.5);
    const arc: Vec2[] = [[-dw / 2, 0.05], [dw / 2, 0.05]];
    for (let i = 0; i <= 12; i++) {
      const a = (i / 12) * Math.PI;
      arc.push([Math.cos(a) * (dw / 2), H * 0.75 + Math.sin(a) * (dw / 2) * 0.6]);
    }
    holes.push(arc);
  } else if (/arch/.test(arch)) {
    const arc: Vec2[] = [[-W * 0.35, 0.0001], [W * 0.35, 0.0001]];
    for (let i = 0; i <= 16; i++) {
      const a = (i / 16) * Math.PI;
      arc.push([Math.cos(a) * W * 0.35, H * 0.55 + Math.sin(a) * W * 0.35]);
    }
    holes.push(arc);
  } else {
    // windows: hospital gets a wide clinical window, generic gets a 2x1 grid
    if (/hospital|clinic/.test(text)) {
      holes.push(rectPts(-W * 0.32, H * 0.42, W * 0.32, H * 0.82));
      if (!cyber) holes.push(rectPts(-W * 0.3, H * 0.08, -W * 0.1, H * 0.2), rectPts(W * 0.1, H * 0.08, W * 0.3, H * 0.2));
    } else {
      holes.push(rectPts(-W * 0.38, H * 0.45, -W * 0.06, H * 0.8), rectPts(W * 0.06, H * 0.45, W * 0.38, H * 0.8));
    }
    if (cyber) for (let i = 0; i < 4; i++) holes.push(rectPts(-W * 0.36, H * 0.1 + i * H * 0.055, W * 0.36, H * 0.1 + i * H * 0.055 + H * 0.022));
  }
  return [S(rectPts(-W / 2, 0, W / 2, H), holes.filter((h) => h.length >= 3))];
}

/** Procedural multi-floor floorplan, rasterised then traced so walls are a clean shape with room holes. */
export function proceduralFloorplans(floors: number, seed: number, W = 28, D = 16): { plans: ShapeDef[][]; masks: { mask: Uint8Array; w: number; h: number }[] } {
  const ppm = 8; // pixels per metre
  const w = Math.round(W * ppm);
  const h = Math.round(D * ppm);
  const t = 3; // wall px
  const plans: ShapeDef[][] = [];
  const masks: { mask: Uint8Array; w: number; h: number }[] = [];
  for (let f = 0; f < floors; f++) {
    const r = rng(seed + f * 977);
    const m = new Uint8Array(w * h);
    const fill = (x0: number, y0: number, x1: number, y1: number, v = 1) => {
      for (let y = Math.max(0, y0); y < Math.min(h, y1); y++) for (let x = Math.max(0, x0); x < Math.min(w, x1); x++) m[y * w + x] = v;
    };
    // exterior
    fill(0, 0, w, t);
    fill(0, h - t, w, h);
    fill(0, 0, t, h);
    fill(w - t, 0, w, h);
    // corridor walls
    const cy0 = Math.round(h / 2 - 1.3 * ppm);
    const cy1 = Math.round(h / 2 + 1.3 * ppm);
    fill(t, cy0, w - t, cy0 + t);
    fill(t, cy1 - t, w - t, cy1);
    // stair core (same on every floor)
    const sx0 = Math.round(w / 2 - 2 * ppm);
    const sx1 = Math.round(w / 2 + 2 * ppm);
    fill(sx0, 0, sx0 + t, cy0);
    fill(sx1 - t, 0, sx1, cy0);
    // rooms north & south of corridor
    for (const side of [0, 1]) {
      let x = t;
      while (x < w - t - 3 * ppm) {
        const rw = Math.round((3 + r() * 3.5) * ppm);
        const nx = Math.min(w - t, x + rw);
        if (!(side === 0 && nx > sx0 - ppm && x < sx1 + ppm)) {
          if (nx < w - t - 2 * ppm) fill(nx, side === 0 ? 0 : cy1, nx + t, side === 0 ? cy0 : h);
          // door to corridor
          const dx = Math.round(x + (nx - x) / 2 - 0.5 * ppm);
          if (side === 0) fill(dx, cy0, dx + ppm, cy0 + t, 0);
          else fill(dx, cy1 - t, dx + ppm, cy1, 0);
        }
        x = nx;
      }
    }
    // stair door
    fill(Math.round(w / 2 - 0.5 * ppm), cy0, Math.round(w / 2 + 0.5 * ppm), cy0 + t, 0);
    // entrances on the ground floor, windows (gaps) elsewhere
    if (f === 0) {
      fill(0, cy0 + t, t, cy1 - t, 0);
      fill(w - t, cy0 + t, w, cy1 - t, 0);
    }
    masks.push({ mask: m, w, h });
    const shapes = loopsToShapes(traceContours(m, w, h), 4, 0.5);
    const conv = (p: Vec2): Vec2 => [(p[0] - w / 2) / ppm, (h / 2 - p[1]) / ppm];
    plans.push(shapes.map((s) => ({ outer: s.outer.map(conv), holes: s.holes.map((hh) => hh.map(conv)) })));
  }
  return { plans, masks };
}

// ─── Characters / Props / Spells ────────────────────────────────────────────

function humanoid(arch: string, r: () => number): ShapeDef[] {
  if (/creature|beast|monster|dragon/.test(arch)) {
    const body = circlePts(0, 0.75, 0.5, 30).map(([x, y]) => [x, 0.75 + (y - 0.75) * 0.5] as Vec2);
    const head = circlePts(0.62, 1.05, 0.2, 20);
    const legs = [-0.3, -0.1, 0.15, 0.32].map((x) => S(rectPts(x - 0.05, 0, x + 0.05, 0.6)));
    const tail: Vec2[] = [[-0.45, 0.8], [-0.95, 1.1], [-1.0, 1.05], [-0.48, 0.7]];
    return [S(body), S(head, [circlePts(0.68, 1.1, 0.03, 8)]), S(tail), ...legs];
  }
  const s = 1.75 + r() * 0.15;
  const k = s / 1.8;
  const P = (pts: Vec2[]) => pts.map(([x, y]) => [x * k, y * k] as Vec2);
  return [
    S(P(circlePts(0, 1.62, 0.12, 22))),
    S(P([[-0.21, 0.92], [0.21, 0.92], [0.24, 1.42], [0.08, 1.5], [-0.08, 1.5], [-0.24, 1.42]])),
    S(P([[0.22, 1.4], [0.3, 1.38], [0.4, 0.86], [0.33, 0.84]])),
    S(P([[-0.22, 1.4], [-0.3, 1.38], [-0.4, 0.86], [-0.33, 0.84]])),
    S(P(rectPts(-0.19, 0.0, -0.04, 0.95))),
    S(P(rectPts(0.04, 0.0, 0.19, 0.95))),
  ];
}

const LATHE: Record<string, Vec2[]> = {
  barrel: [[0, 0], [0.26, 0], [0.3, 0.2], [0.32, 0.45], [0.3, 0.7], [0.26, 0.9], [0, 0.9]],
  bottle: [[0, 0], [0.09, 0], [0.1, 0.18], [0.09, 0.22], [0.03, 0.28], [0.03, 0.36], [0.04, 0.37], [0, 0.38]],
  potion: [[0, 0], [0.06, 0.005], [0.12, 0.06], [0.13, 0.13], [0.09, 0.2], [0.03, 0.23], [0.03, 0.3], [0.045, 0.31], [0, 0.32]],
  vase: [[0, 0], [0.1, 0], [0.18, 0.15], [0.2, 0.3], [0.1, 0.48], [0.08, 0.55], [0.12, 0.6], [0, 0.6]],
  urn: [[0, 0], [0.12, 0], [0.14, 0.05], [0.22, 0.25], [0.18, 0.42], [0.14, 0.46], [0.16, 0.5], [0, 0.52]],
  lantern: [[0, 0], [0.12, 0], [0.12, 0.03], [0.09, 0.05], [0.1, 0.25], [0.12, 0.27], [0.06, 0.34], [0.02, 0.36], [0.02, 0.42], [0, 0.42]],
  lamp: [[0, 0], [0.12, 0], [0.12, 0.03], [0.03, 0.05], [0.03, 0.5], [0.2, 0.62], [0.12, 0.7], [0, 0.72]],
  column: [[0, 0], [0.35, 0], [0.35, 0.12], [0.26, 0.18], [0.24, 2.6], [0.3, 2.7], [0.35, 2.8], [0, 2.8]],
  pillar: [[0, 0], [0.35, 0], [0.35, 0.12], [0.26, 0.18], [0.24, 2.6], [0.3, 2.7], [0.35, 2.8], [0, 2.8]],
  chalice: [[0, 0], [0.09, 0], [0.09, 0.015], [0.015, 0.04], [0.015, 0.12], [0.08, 0.16], [0.1, 0.24], [0.09, 0.24], [0, 0.18]],
  totem: [[0, 0], [0.2, 0], [0.18, 0.4], [0.22, 0.45], [0.16, 0.9], [0.2, 0.95], [0.12, 1.4], [0, 1.45]],
};

function prop(arch: string, r: () => number): { shapes: ShapeDef[]; profile?: Vec2[] } {
  const prof = LATHE[arch];
  if (prof) {
    const p = prof.map(([x, y]) => [x * (0.92 + r() * 0.16), y] as Vec2);
    const right = p.filter(([x]) => x > 0);
    const outline = mirror([[0, p[0][1]], ...right, [0, p[p.length - 1][1]]]);
    return { shapes: [S(outline)], profile: p };
  }
  switch (arch) {
    case 'crate': {
      const s = 0.8;
      return { shapes: [S(rectPts(-s / 2, 0, s / 2, s), [[[-0.32, 0.08], [0.22, 0.08], [-0.32, 0.62]], [[0.32, 0.72], [-0.22, 0.72], [0.32, 0.18]]])] };
    }
    case 'chest':
    case 'coffin': {
      const lid: Vec2[] = [[-0.45, 0], [0.45, 0], [0.45, 0.4]];
      for (let i = 0; i <= 12; i++) {
        const a = (i / 12) * Math.PI;
        lid.push([Math.cos(a) * 0.45, 0.4 + Math.sin(a) * 0.18]);
      }
      return { shapes: [S(lid, [rectPts(-0.05, 0.3, 0.05, 0.42)])] };
    }
    case 'shield': {
      const right: Vec2[] = [[0, 0], [0.18, 0.15], [0.3, 0.4], [0.32, 0.7], [0.3, 0.78], [0, 0.82]];
      return { shapes: [S(mirror(right), [circlePts(0, 0.5, 0.06, 14)])] };
    }
    case 'skull': {
      const cran = circlePts(0, 0.22, 0.16, 26);
      return { shapes: [S(cran, [circlePts(-0.06, 0.2, 0.04, 12), circlePts(0.06, 0.2, 0.04, 12), [[0, 0.14], [0.02, 0.1], [-0.02, 0.1]]]), S(rectPts(-0.09, 0.02, 0.09, 0.1))] };
    }
    case 'table':
      return { shapes: [S(rectPts(-0.7, 0.72, 0.7, 0.78)), S(rectPts(-0.65, 0, -0.58, 0.72)), S(rectPts(0.58, 0, 0.65, 0.72))] };
    case 'chair':
      return { shapes: [S(rectPts(-0.22, 0.44, 0.22, 0.48)), S(rectPts(-0.22, 0, -0.18, 0.95)), S(rectPts(0.18, 0, 0.22, 0.48))] };
    case 'altar':
      return { shapes: [S([[-0.7, 0], [0.7, 0], [0.6, 0.15], [0.55, 0.85], [0.7, 0.95], [-0.7, 0.95], [-0.55, 0.85], [-0.6, 0.15]], [circlePts(0, 0.5, 0.12, 6)])] };
    case 'statue':
      return { shapes: [S(rectPts(-0.4, 0, 0.4, 0.4)), ...humanoid('humanoid', r).map((s) => ({ outer: s.outer.map(([x, y]) => [x, y + 0.4] as Vec2), holes: s.holes }))] };
    case 'book':
      return { shapes: [S(rectPts(-0.12, 0, 0.12, 0.32), [rectPts(-0.08, 0.2, 0.08, 0.26)])] };
    case 'terminal':
      return { shapes: [S(rectPts(-0.3, 0, 0.3, 1.2), [rectPts(-0.24, 0.65, 0.24, 1.1), rectPts(-0.2, 0.4, 0.2, 0.5)])] };
    case 'relic':
      return { shapes: [S(starPts(0, 0.2, 0.2, 0.08, 6), [circlePts(0, 0.2, 0.04, 12)])] };
    default:
      return { shapes: [S(rectPts(-0.4, 0, 0.4, 0.8))] };
  }
}

function sigil(r: () => number): ShapeDef[] {
  const n = 5 + Math.floor(r() * 4);
  const ring = S(circlePts(0, 0, 0.5, 48), [circlePts(0, 0, 0.44, 48)]);
  const star = S(starPts(0, 0, 0.42, 0.17, n), [circlePts(0, 0, 0.07, 18)]);
  const orbs = Array.from({ length: n }, (_, i) => {
    const a = Math.PI / 2 + (i / n) * Math.PI * 2 + Math.PI / n;
    return S(circlePts(Math.cos(a) * 0.62, Math.sin(a) * 0.62, 0.05, 12));
  });
  return [ring, star, ...orbs];
}

/** Main dispatcher: category + archetype + descriptors → silhouette & mesh hints. */
export function generateSilhouette(
  category: Category,
  archetype: string,
  desc: string[],
  seed: number,
  opts: { dims?: [number, number]; floors?: number; wantsFloorplan?: boolean; text?: string } = {},
): GenResult {
  const r = rng(seed);
  const text = (opts.text ?? '').toLowerCase();
  switch (category) {
    case 'Weapons': {
      const isBlade = /blade|sword|katana|dagger|knife|saber|sabre|claymore|rapier|weapon/.test(archetype);
      return { shapes: isBlade ? blade(archetype, desc, r) : polearm(archetype, r), mode: 'extrude', depth: 0.022, inflation: 0.25, bevelSize: 0.004 };
    }
    case 'Apparel':
      return { shapes: apparel(archetype, r), mode: 'extrude', depth: 0.03, inflation: 0.7, bevelSize: 0.006 };
    case 'Architecture_Kit': {
      if (opts.wantsFloorplan) {
        const fl = Math.max(1, opts.floors ?? 1);
        const { plans } = proceduralFloorplans(fl, seed, opts.dims?.[0] ?? 28, opts.dims?.[1] ?? 16);
        return { shapes: plans[0], mode: 'floorplan', floorPlans: plans, depth: 3.2, inflation: 0, bevelSize: 0, floorHeight: 3.5 };
      }
      if (/pillar|column/.test(archetype)) {
        const p = prop('column', r);
        return { shapes: p.shapes, profile: p.profile, mode: 'lathe', depth: 0, inflation: 0, bevelSize: 0 };
      }
      return { shapes: panel(archetype, desc, opts.dims, text), mode: 'extrude', depth: 0.2, inflation: 0, bevelSize: 0.015, floorHeight: (opts.dims?.[1] ?? 2.5) };
    }
    case 'Characters':
      return { shapes: humanoid(archetype, r), mode: 'extrude', depth: 0.25, inflation: 0.85, bevelSize: 0.01 };
    case 'Props': {
      const p = prop(archetype, r);
      return { shapes: p.shapes, profile: p.profile, mode: p.profile ? 'lathe' : 'extrude', depth: 0.5, inflation: 0.1, bevelSize: 0.02 };
    }
    case 'Materials':
      return { shapes: [S(circlePts(0, 0, 0.5, 40))], mode: 'material_ball', depth: 0, inflation: 0, bevelSize: 0 };
    case 'Spells_Skills':
      return { shapes: sigil(r), mode: 'extrude', depth: 0.03, inflation: 0.2, bevelSize: 0.004 };
  }
}

/** Renders silhouette shapes to a transparent concept PNG with shading. */
export function renderSilhouettePng(shapes: ShapeDef[], base: string, accent: string, emissive: string, size = 512): string {
  const c = document.createElement('canvas');
  c.width = size;
  c.height = size;
  const ctx = c.getContext('2d', { willReadFrequently: true })!;
  let minX = Infinity,
    minY = Infinity,
    maxX = -Infinity,
    maxY = -Infinity;
  for (const s of shapes)
    for (const [x, y] of s.outer) {
      minX = Math.min(minX, x);
      maxX = Math.max(maxX, x);
      minY = Math.min(minY, y);
      maxY = Math.max(maxY, y);
    }
  if (!isFinite(minX)) return c.toDataURL();
  const pad = size * 0.08;
  const sc = (size - pad * 2) / Math.max(maxX - minX, maxY - minY, 1e-6);
  const ox = size / 2 - ((minX + maxX) / 2) * sc;
  const oy = size / 2 + ((minY + maxY) / 2) * sc;
  const tp = ([x, y]: Vec2): [number, number] => [ox + x * sc, oy - y * sc];
  const path = (s: ShapeDef) => {
    const p = new Path2D();
    for (const loop of [s.outer, ...s.holes]) {
      loop.forEach((pt, i) => {
        const [x, y] = tp(pt);
        if (i === 0) p.moveTo(x, y);
        else p.lineTo(x, y);
      });
      p.closePath();
    }
    return p;
  };
  const g = ctx.createLinearGradient(0, 0, size, size);
  g.addColorStop(0, accent);
  g.addColorStop(1, base);
  ctx.shadowColor = emissive !== '#000000' ? emissive : 'rgba(0,0,0,0.5)';
  ctx.shadowBlur = emissive !== '#000000' ? 18 : 6;
  for (const s of shapes) {
    const p = path(s);
    ctx.fillStyle = g;
    ctx.fill(p, 'evenodd');
  }
  ctx.shadowBlur = 0;
  ctx.lineWidth = 2;
  ctx.strokeStyle = 'rgba(255,255,255,0.65)';
  for (const s of shapes) ctx.stroke(path(s));
  // hatching highlight
  ctx.save();
  ctx.globalCompositeOperation = 'source-atop';
  ctx.strokeStyle = 'rgba(255,255,255,0.08)';
  ctx.lineWidth = 1;
  for (let i = -size; i < size * 2; i += 9) {
    ctx.beginPath();
    ctx.moveTo(i, 0);
    ctx.lineTo(i - size, size);
    ctx.stroke();
  }
  ctx.restore();
  return c.toDataURL('image/png');
}
