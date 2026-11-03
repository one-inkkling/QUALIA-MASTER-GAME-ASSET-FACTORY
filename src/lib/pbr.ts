// ─── Procedural & image-derived PBR map generation (all seamless 256² tiles) ─
import type { PbrMaps, PbrPreset, PbrSpec } from '../types';
import { clamp, loadImage } from './util';

export const PBR_SIZE = 256;

export interface PbrField {
  size: number;
  albedo: Float32Array; // rgb 0..1
  height: Float32Array;
  rough: Float32Array;
  metal: Float32Array;
  emissive: Float32Array; // rgb 0..1
}

// ─── Tileable noise ──────────────────────────────────────────────────────────

function hash2(x: number, y: number, seed: number): number {
  let h = (x * 374761393 + y * 668265263 + seed * 2147483647) | 0;
  h = Math.imul(h ^ (h >>> 13), 1274126177);
  h ^= h >>> 16;
  return (h >>> 0) / 4294967296;
}

const fade = (t: number) => t * t * (3 - 2 * t);

/** Periodic value noise; u,v in [0,1), period = lattice cells per tile. */
function vnoise(u: number, v: number, period: number, seed: number): number {
  const x = u * period;
  const y = v * period;
  const x0 = Math.floor(x);
  const y0 = Math.floor(y);
  const fx = fade(x - x0);
  const fy = fade(y - y0);
  const m = (n: number) => ((n % period) + period) % period;
  const a = hash2(m(x0), m(y0), seed);
  const b = hash2(m(x0 + 1), m(y0), seed);
  const c = hash2(m(x0), m(y0 + 1), seed);
  const d = hash2(m(x0 + 1), m(y0 + 1), seed);
  return a + (b - a) * fx + (c - a) * fy + (a - b - c + d) * fx * fy;
}

function fbm(u: number, v: number, base: number, oct: number, seed: number, gain = 0.5): number {
  let amp = 0.5;
  let sum = 0;
  let norm = 0;
  let p = base;
  for (let i = 0; i < oct; i++) {
    sum += amp * vnoise(u, v, p, seed + i * 31);
    norm += amp;
    amp *= gain;
    p *= 2;
  }
  return sum / norm;
}

/** Periodic Worley noise → [F1, F2] distances (in cell units). */
function worley(u: number, v: number, cells: number, seed: number): [number, number] {
  const x = u * cells;
  const y = v * cells;
  const cx = Math.floor(x);
  const cy = Math.floor(y);
  let f1 = 9;
  let f2 = 9;
  for (let j = -1; j <= 1; j++)
    for (let i = -1; i <= 1; i++) {
      const gx = cx + i;
      const gy = cy + j;
      const mx = ((gx % cells) + cells) % cells;
      const my = ((gy % cells) + cells) % cells;
      const px = gx + hash2(mx, my, seed);
      const py = gy + hash2(mx, my, seed + 7);
      const d = Math.hypot(px - x, py - y);
      if (d < f1) {
        f2 = f1;
        f1 = d;
      } else if (d < f2) f2 = d;
    }
  return [f1, f2];
}

function hexToRgb(hex: string): [number, number, number] {
  const h = hex.replace('#', '');
  const n = parseInt(h.length === 3 ? h.split('').map((c) => c + c).join('') : h, 16);
  return [((n >> 16) & 255) / 255, ((n >> 8) & 255) / 255, (n & 255) / 255];
}

export const PRESET_INFO: Record<PbrPreset, { label: string; base: string; accent: string; emissive: string; metal: number; rough: number }> = {
  obsidian: { label: 'Obsidian Glass', base: '#120d18', accent: '#3b2a4a', emissive: '#ff2438', metal: 0.15, rough: 0.12 },
  void_essence: { label: 'Void Essence', base: '#0b0618', accent: '#5a1fa8', emissive: '#a855ff', metal: 0.2, rough: 0.35 },
  steel: { label: 'Forged Steel', base: '#8a9099', accent: '#c8ced6', emissive: '#000000', metal: 1, rough: 0.32 },
  gold: { label: 'Gilded Gold', base: '#b8862b', accent: '#ffd76a', emissive: '#000000', metal: 1, rough: 0.22 },
  leather: { label: 'Tanned Leather', base: '#4a2c1a', accent: '#7a4a2c', emissive: '#000000', metal: 0, rough: 0.72 },
  star_silk: { label: 'Night-Star Silk', base: '#0d1430', accent: '#2a3a78', emissive: '#bfe3ff', metal: 0.05, rough: 0.45 },
  biomech: { label: 'Bio-Mech Chitin', base: '#1d2a26', accent: '#4f6b5f', emissive: '#29ffc6', metal: 0.55, rough: 0.4 },
  concrete: { label: 'Hospital Concrete', base: '#8d8f8c', accent: '#b9bbb6', emissive: '#000000', metal: 0, rough: 0.92 },
  neon_alloy: { label: 'Neon Alloy Panel', base: '#1a1d26', accent: '#3a4152', emissive: '#00e5ff', metal: 0.8, rough: 0.38 },
  wood: { label: 'Aged Wood', base: '#5b3b22', accent: '#8a6040', emissive: '#000000', metal: 0, rough: 0.78 },
  bone: { label: 'Bleached Bone', base: '#cfc4a8', accent: '#efe8d4', emissive: '#000000', metal: 0, rough: 0.66 },
  crystal: { label: 'Resonant Crystal', base: '#2e7fa8', accent: '#9fe8ff', emissive: '#5fd7ff', metal: 0.1, rough: 0.08 },
  fabric: { label: 'Woven Fabric', base: '#5a2a3a', accent: '#8a4a5a', emissive: '#000000', metal: 0, rough: 0.85 },
};

export function defaultPbr(preset: PbrPreset, seed: number): PbrSpec {
  const p = PRESET_INFO[preset];
  return {
    preset,
    seed,
    baseColor: p.base,
    emissiveColor: p.emissive,
    emissiveIntensity: p.emissive === '#000000' ? 0 : 1.2,
    metalness: p.metal,
    roughness: p.rough,
    normalStrength: 2.5,
  };
}

/** Builds the full procedural field for a preset. */
export function proceduralField(spec: PbrSpec, size = PBR_SIZE): PbrField {
  const n = size * size;
  const albedo = new Float32Array(n * 3);
  const height = new Float32Array(n);
  const rough = new Float32Array(n);
  const metal = new Float32Array(n);
  const emissive = new Float32Array(n * 3);
  const info = PRESET_INFO[spec.preset];
  const base = hexToRgb(spec.baseColor);
  const acc = hexToRgb(info.accent);
  const em = hexToRgb(spec.emissiveColor);
  const s = spec.seed;
  for (let y = 0; y < size; y++) {
    for (let x = 0; x < size; x++) {
      const u = x / size;
      const v = y / size;
      const i = y * size + x;
      let h = 0.5;
      let mix = 0;
      let r = spec.roughness;
      let m = spec.metalness;
      let e = 0;
      switch (spec.preset) {
        case 'obsidian': {
          const [f1, f2] = worley(u, v, 6, s);
          const edge = clamp((f2 - f1) * 4, 0, 1);
          const n1 = fbm(u, v, 4, 4, s);
          h = 0.4 + edge * 0.5 + n1 * 0.1;
          mix = Math.pow(1 - edge, 6) * 0.8 + n1 * 0.2;
          r = spec.roughness + (1 - edge) * 0.1;
          // weeping veins: thin bright lines along cell borders
          e = Math.pow(clamp(1 - (f2 - f1) * 14, 0, 1), 3) * fbm(u, v, 8, 2, s + 9);
          break;
        }
        case 'void_essence': {
          const wx = fbm(u, v, 3, 4, s);
          const wy = fbm(u, v, 3, 4, s + 17);
          const sw = fbm((u + wx * 0.35) % 1, (v + wy * 0.35) % 1, 4, 5, s + 3);
          h = sw;
          mix = Math.pow(sw, 2.2);
          e = Math.pow(clamp((sw - 0.55) * 3, 0, 1), 2);
          r = spec.roughness + (1 - sw) * 0.3;
          break;
        }
        case 'steel':
        case 'gold': {
          const brushed = fbm(u, (v * 1) % 1, 2, 3, s) * 0.3 + vnoise(u, v, 128, s + 5) * 0.15 + fbm(u * 1, v, 64, 2, s + 2) * 0.1;
          const scratches = Math.pow(vnoise(u, v, 32, s + 11), 12);
          h = 0.5 + brushed * 0.3 - scratches * 0.4;
          mix = brushed + scratches;
          r = spec.roughness + (brushed - 0.25) * 0.4 + scratches * 0.3;
          break;
        }
        case 'leather': {
          const [f1] = worley(u, v, 24, s);
          const crease = fbm(u, v, 6, 4, s + 3);
          h = clamp(f1, 0, 1) * 0.6 + crease * 0.4;
          mix = crease;
          r = spec.roughness + (1 - f1) * 0.15;
          break;
        }
        case 'star_silk':
        case 'fabric': {
          const t = 32;
          const wu = Math.sin(u * Math.PI * 2 * t);
          const wv = Math.sin(v * Math.PI * 2 * t);
          const over = (Math.floor(u * t * 2) + Math.floor(v * t * 2)) % 2 === 0;
          h = 0.5 + (over ? wu : wv) * 0.08 + fbm(u, v, 8, 3, s) * 0.25;
          mix = fbm(u, v, 4, 4, s + 1) * 0.7 + (over ? 0.2 : 0);
          r = spec.roughness + (over ? -0.08 : 0.06);
          if (spec.preset === 'star_silk') {
            const st = hash2(Math.floor(u * 96), Math.floor(v * 96), s + 99);
            const fx = (u * 96) % 1 - 0.5;
            const fy = (v * 96) % 1 - 0.5;
            if (st > 0.985) e = clamp(1 - Math.hypot(fx, fy) * 3, 0, 1);
            m = spec.metalness + e * 0.6;
          }
          break;
        }
        case 'biomech': {
          const [f1, f2] = worley(u, v, 8, s);
          const seam = clamp(1 - (f2 - f1) * 10, 0, 1);
          const plate = 1 - seam;
          const ridges = Math.abs(Math.sin((f1 * 6 + fbm(u, v, 4, 3, s)) * Math.PI));
          h = plate * (0.5 + ridges * 0.3);
          mix = ridges * plate;
          m = spec.metalness * plate;
          r = spec.roughness + seam * 0.4;
          e = Math.pow(seam, 3) * (0.5 + 0.5 * fbm(u, v, 6, 2, s + 4));
          break;
        }
        case 'concrete': {
          const n1 = fbm(u, v, 4, 6, s);
          const speck = vnoise(u, v, 160, s + 1) > 0.82 ? 1 : 0;
          const tile = (Math.abs(((u * 4) % 1) - 0.5) > 0.49 || Math.abs(((v * 4) % 1) - 0.5) > 0.49) ? 1 : 0;
          h = n1 * 0.7 - speck * 0.2 - tile * 0.5 + 0.3;
          mix = n1 - speck * 0.3 - tile * 0.4;
          r = spec.roughness - speck * 0.1;
          break;
        }
        case 'neon_alloy': {
          const gu = (u * 4) % 1;
          const gv = (v * 4) % 1;
          const groove = Math.min(Math.abs(gu - 0.5), Math.abs(gv - 0.5));
          const line = Math.max(clamp(1 - Math.abs(gu - 0.5) * 60, 0, 1), clamp(1 - Math.abs(gv - 0.5) * 60, 0, 1));
          const panel = fbm(u, v, 8, 3, s);
          h = groove > 0.47 ? 0.5 + panel * 0.2 : 0.2;
          h = 1 - h;
          mix = panel * 0.5;
          r = spec.roughness + panel * 0.2;
          e = line * (hash2(Math.floor(u * 4), Math.floor(v * 4), s) > 0.35 ? 1 : 0.15);
          break;
        }
        case 'wood': {
          const n1 = fbm(u, v, 4, 4, s);
          const rings = Math.abs(Math.sin((u * 10 + n1 * 3) * Math.PI * 2));
          const grain = fbm(u, v, 64, 2, s + 2);
          h = rings * 0.6 + grain * 0.4;
          mix = rings * 0.7 + grain * 0.3;
          r = spec.roughness + grain * 0.1;
          break;
        }
        case 'bone': {
          const n1 = fbm(u, v, 5, 5, s);
          const pores = Math.pow(vnoise(u, v, 96, s + 3), 8);
          h = n1 - pores * 0.5;
          mix = n1;
          r = spec.roughness - n1 * 0.1;
          break;
        }
        case 'crystal': {
          const [f1, f2] = worley(u, v, 5, s);
          const facet = f1;
          const edge = clamp((f2 - f1) * 6, 0, 1);
          h = 1 - facet * 0.8;
          mix = edge;
          r = spec.roughness + (1 - edge) * 0.05;
          e = Math.pow(1 - facet, 4) * 0.7;
          break;
        }
      }
      mix = clamp(mix, 0, 1);
      height[i] = clamp(h, 0, 1);
      rough[i] = clamp(r, 0.02, 1);
      metal[i] = clamp(m, 0, 1);
      albedo[i * 3] = base[0] + (acc[0] - base[0]) * mix;
      albedo[i * 3 + 1] = base[1] + (acc[1] - base[1]) * mix;
      albedo[i * 3 + 2] = base[2] + (acc[2] - base[2]) * mix;
      e = clamp(e, 0, 1);
      emissive[i * 3] = em[0] * e;
      emissive[i * 3 + 1] = em[1] * e;
      emissive[i * 3 + 2] = em[2] * e;
    }
  }
  return { size, albedo, height, rough, metal, emissive };
}

/** Derives a PBR field from any 2D image (photo, sketch, texture). */
export async function fieldFromImage(
  src: string,
  opts: { seamless?: boolean; invertHeight?: boolean; emissiveThreshold?: number; metalFromSaturation?: boolean } = {},
  size = PBR_SIZE,
): Promise<PbrField> {
  const img = await loadImage(src);
  const c = document.createElement('canvas');
  c.width = size;
  c.height = size;
  const ctx = c.getContext('2d', { willReadFrequently: true })!;
  // cover-fit crop
  const s = Math.max(size / img.naturalWidth, size / img.naturalHeight);
  const dw = img.naturalWidth * s;
  const dh = img.naturalHeight * s;
  ctx.fillStyle = '#808080';
  ctx.fillRect(0, 0, size, size);
  ctx.drawImage(img, (size - dw) / 2, (size - dh) / 2, dw, dh);
  const d = ctx.getImageData(0, 0, size, size).data;
  const n = size * size;
  let albedo: Float32Array = new Float32Array(n * 3);
  let lum: Float32Array = new Float32Array(n);
  const sat = new Float32Array(n);
  for (let i = 0; i < n; i++) {
    const a = d[i * 4 + 3] / 255;
    const r = (d[i * 4] / 255) * a + 0.5 * (1 - a);
    const g = (d[i * 4 + 1] / 255) * a + 0.5 * (1 - a);
    const b = (d[i * 4 + 2] / 255) * a + 0.5 * (1 - a);
    albedo[i * 3] = r;
    albedo[i * 3 + 1] = g;
    albedo[i * 3 + 2] = b;
    lum[i] = 0.299 * r + 0.587 * g + 0.114 * b;
    const mx = Math.max(r, g, b);
    const mn = Math.min(r, g, b);
    sat[i] = mx > 0 ? (mx - mn) / mx : 0;
  }
  if (opts.seamless !== false) {
    albedo = makeSeamless(albedo, size, 3);
    lum = makeSeamless(lum, size, 1);
  }
  // height: luminance with a gentle blur to remove high-frequency noise
  let height = blur(lum, size, 1);
  if (opts.invertHeight) height = height.map((v) => 1 - v);
  // normalise height
  let mn = 1,
    mx = 0;
  for (const v of height) {
    if (v < mn) mn = v;
    if (v > mx) mx = v;
  }
  const span = mx - mn || 1;
  for (let i = 0; i < n; i++) height[i] = (height[i] - mn) / span;
  // roughness: inverse of local specular cue (bright & low-contrast = smooth)
  const lowpass = blur(lum, size, 4);
  const rough = new Float32Array(n);
  const metal = new Float32Array(n);
  const emissive = new Float32Array(n * 3);
  const et = opts.emissiveThreshold ?? 0.82;
  for (let i = 0; i < n; i++) {
    const detail = Math.abs(lum[i] - lowpass[i]) * 4;
    rough[i] = clamp(0.35 + detail * 0.9 + (1 - lum[i]) * 0.35, 0.05, 1);
    metal[i] = opts.metalFromSaturation === false ? 0 : clamp((1 - sat[i] * 2.5) * (lum[i] > 0.45 ? 1 : 0.2) * 0.9, 0, 1);
    const v = Math.max(albedo[i * 3], albedo[i * 3 + 1], albedo[i * 3 + 2]);
    const glow = v > et && sat[i] > 0.35 ? clamp((v - et) / (1 - et), 0, 1) : 0;
    emissive[i * 3] = albedo[i * 3] * glow;
    emissive[i * 3 + 1] = albedo[i * 3 + 1] * glow;
    emissive[i * 3 + 2] = albedo[i * 3 + 2] * glow;
  }
  return { size, albedo, height, rough, metal, emissive };
}

/** Cross-fades opposite edges so the tile wraps without seams. */
function makeSeamless(src: Float32Array, size: number, ch: number): Float32Array {
  const out = new Float32Array(src.length);
  const half = size / 2;
  for (let y = 0; y < size; y++)
    for (let x = 0; x < size; x++) {
      const wx = 1 - Math.abs(x - half) / half; // 0 at edges, 1 centre
      const wy = 1 - Math.abs(y - half) / half;
      const xs = (x + half) % size;
      const ys = (y + half) % size;
      const w00 = wx * wy;
      const w10 = (1 - wx) * wy;
      const w01 = wx * (1 - wy);
      const w11 = (1 - wx) * (1 - wy);
      const tw = w00 + w10 + w01 + w11 || 1;
      for (let c = 0; c < ch; c++) {
        const v =
          src[(y * size + x) * ch + c] * w00 +
          src[(y * size + xs) * ch + c] * w10 +
          src[(ys * size + x) * ch + c] * w01 +
          src[(ys * size + xs) * ch + c] * w11;
        out[(y * size + x) * ch + c] = v / tw;
      }
    }
  return out;
}

function blur(src: Float32Array, size: number, r: number): Float32Array {
  if (r <= 0) return src.slice();
  const tmp = new Float32Array(src.length);
  const out = new Float32Array(src.length);
  const k = 2 * r + 1;
  for (let y = 0; y < size; y++)
    for (let x = 0; x < size; x++) {
      let s = 0;
      for (let i = -r; i <= r; i++) s += src[y * size + ((x + i + size) % size)];
      tmp[y * size + x] = s / k;
    }
  for (let y = 0; y < size; y++)
    for (let x = 0; x < size; x++) {
      let s = 0;
      for (let i = -r; i <= r; i++) s += tmp[((y + i + size) % size) * size + x];
      out[y * size + x] = s / k;
    }
  return out;
}

/** Sobel normal map (OpenGL convention, wraps for tiling). */
export function normalFromHeight(height: Float32Array, size: number, strength: number): Uint8ClampedArray {
  const out = new Uint8ClampedArray(size * size * 4);
  const H = (x: number, y: number) => height[((y + size) % size) * size + ((x + size) % size)];
  for (let y = 0; y < size; y++)
    for (let x = 0; x < size; x++) {
      const dx =
        H(x + 1, y - 1) + 2 * H(x + 1, y) + H(x + 1, y + 1) - (H(x - 1, y - 1) + 2 * H(x - 1, y) + H(x - 1, y + 1));
      const dy =
        H(x - 1, y + 1) + 2 * H(x, y + 1) + H(x + 1, y + 1) - (H(x - 1, y - 1) + 2 * H(x, y - 1) + H(x + 1, y - 1));
      let nx = -dx * strength;
      let ny = dy * strength;
      let nz = 1;
      const l = Math.hypot(nx, ny, nz);
      nx /= l;
      ny /= l;
      nz /= l;
      const i = (y * size + x) * 4;
      out[i] = (nx * 0.5 + 0.5) * 255;
      out[i + 1] = (ny * 0.5 + 0.5) * 255;
      out[i + 2] = (nz * 0.5 + 0.5) * 255;
      out[i + 3] = 255;
    }
  return out;
}

function aoFromHeight(height: Float32Array, size: number): Float32Array {
  const low = blur(height, size, 6);
  const out = new Float32Array(height.length);
  for (let i = 0; i < out.length; i++) out[i] = clamp(1 - Math.max(0, low[i] - height[i]) * 2.5, 0, 1);
  return out;
}

function toCanvas(size: number, fill: (i: number, px: Uint8ClampedArray, o: number) => void): HTMLCanvasElement {
  const c = document.createElement('canvas');
  c.width = size;
  c.height = size;
  const ctx = c.getContext('2d', { willReadFrequently: true })!;
  const id = ctx.createImageData(size, size);
  for (let i = 0; i < size * size; i++) {
    fill(i, id.data, i * 4);
    id.data[i * 4 + 3] = 255;
  }
  ctx.putImageData(id, 0, 0);
  return c;
}

export interface PbrCanvases {
  albedo: HTMLCanvasElement;
  normal: HTMLCanvasElement;
  roughness: HTMLCanvasElement;
  height: HTMLCanvasElement;
  metallic: HTMLCanvasElement;
  emissive: HTMLCanvasElement;
  ao: HTMLCanvasElement;
}

export function fieldToCanvases(f: PbrField, normalStrength: number): PbrCanvases {
  const { size } = f;
  const g = (arr: Float32Array) => (i: number, px: Uint8ClampedArray, o: number) => {
    const v = arr[i] * 255;
    px[o] = v;
    px[o + 1] = v;
    px[o + 2] = v;
  };
  const rgb = (arr: Float32Array) => (i: number, px: Uint8ClampedArray, o: number) => {
    px[o] = arr[i * 3] * 255;
    px[o + 1] = arr[i * 3 + 1] * 255;
    px[o + 2] = arr[i * 3 + 2] * 255;
  };
  const nrm = normalFromHeight(f.height, size, normalStrength);
  const normal = toCanvas(size, (i, px, o) => {
    px[o] = nrm[i * 4];
    px[o + 1] = nrm[i * 4 + 1];
    px[o + 2] = nrm[i * 4 + 2];
  });
  return {
    albedo: toCanvas(size, rgb(f.albedo)),
    normal,
    roughness: toCanvas(size, g(f.rough)),
    height: toCanvas(size, g(f.height)),
    metallic: toCanvas(size, g(f.metal)),
    emissive: toCanvas(size, rgb(f.emissive)),
    ao: toCanvas(size, g(aoFromHeight(f.height, size))),
  };
}

export function canvasesToMaps(c: PbrCanvases): PbrMaps {
  return {
    albedo: c.albedo.toDataURL('image/png'),
    normal: c.normal.toDataURL('image/png'),
    roughness: c.roughness.toDataURL('image/png'),
    height: c.height.toDataURL('image/png'),
    metallic: c.metallic.toDataURL('image/png'),
    emissive: c.emissive.toDataURL('image/png'),
    ao: c.ao.toDataURL('image/png'),
  };
}

/** Generates the 7 PBR maps for a spec (procedural, or from its source image). */
export async function generatePbrMaps(spec: PbrSpec): Promise<PbrMaps> {
  const field = spec.sourceImage ? await fieldFromImage(spec.sourceImage) : proceduralField(spec);
  return canvasesToMaps(fieldToCanvases(field, spec.normalStrength));
}

/** Durability tear mask for Thread-Weaver stage 1..7 (white = cloth kept). */
export function tearMask(stage: number, seed: number, size = PBR_SIZE): HTMLCanvasElement {
  const coverage = [0, 0.03, 0.08, 0.15, 0.25, 0.38, 0.55][clamp(stage, 1, 7) - 1];
  return toCanvas(size, (i, px, o) => {
    const x = i % size;
    const y = (i / size) | 0;
    const u = x / size;
    const v = y / size;
    const n = fbm(u, v, 4, 5, seed + 101);
    const [f1] = worley(u, v, 6, seed + 33);
    const val = n * 0.7 + (1 - f1) * 0.3;
    const keep = val > 1 - coverage * 1.35 ? 0 : 255;
    px[o] = keep;
    px[o + 1] = keep;
    px[o + 2] = keep;
  });
}

export const DURABILITY_LABELS = ['Pristine', 'Scuffed', 'Frayed', 'Torn', 'Shredded', 'Ruined', 'Disintegrating'];
