// ─── 2D vision pipeline: Otsu thresholding, connected components, box-sheet
// slicing, paper background removal and marching-squares contour tracing. ─────
import type { ShapeDef, Vec2 } from '../types';
import { loadImage, pointInPolygon, polygonArea, simplify } from './util';

export interface Raster {
  w: number;
  h: number;
  data: Uint8ClampedArray; // RGBA
}

export interface BBox {
  x: number;
  y: number;
  w: number;
  h: number;
}

export interface Slice {
  index: number;
  bbox: BBox; // in source raster coordinates
  cutout: string; // transparent PNG data URL
  shapes: ShapeDef[]; // normalized, metres
  aspect: number;
  coverage: number; // foreground ratio inside crop
  mask: Uint8Array;
  maskW: number;
  maskH: number;
}

export async function rasterFromDataUrl(src: string, maxDim = 768): Promise<Raster> {
  const img = await loadImage(src);
  const scale = Math.min(1, maxDim / Math.max(img.naturalWidth, img.naturalHeight));
  const w = Math.max(1, Math.round(img.naturalWidth * scale));
  const h = Math.max(1, Math.round(img.naturalHeight * scale));
  const c = document.createElement('canvas');
  c.width = w;
  c.height = h;
  const ctx = c.getContext('2d', { willReadFrequently: true })!;
  ctx.drawImage(img, 0, 0, w, h);
  return { w, h, data: ctx.getImageData(0, 0, w, h).data };
}

export function rasterToDataUrl(r: Raster): string {
  const c = document.createElement('canvas');
  c.width = r.w;
  c.height = r.h;
  const ctx = c.getContext('2d', { willReadFrequently: true })!;
  const id = ctx.createImageData(r.w, r.h);
  id.data.set(r.data);
  ctx.putImageData(id, 0, 0);
  return c.toDataURL('image/png');
}

/** Luminance (0..255); transparent pixels count as white paper. */
export function luminance(r: Raster): Uint8Array {
  const out = new Uint8Array(r.w * r.h);
  const d = r.data;
  for (let i = 0, p = 0; i < out.length; i++, p += 4) {
    const a = d[p + 3];
    const l = 0.299 * d[p] + 0.587 * d[p + 1] + 0.114 * d[p + 2];
    out[i] = a < 128 ? 255 : Math.round(l * (a / 255) + 255 * (1 - a / 255));
  }
  return out;
}

/** Otsu's method — maximises between-class variance over a 256-bin histogram. */
export function otsuThreshold(lum: Uint8Array): number {
  const hist = new Float64Array(256);
  for (let i = 0; i < lum.length; i++) hist[lum[i]]++;
  const total = lum.length;
  let sum = 0;
  for (let t = 0; t < 256; t++) sum += t * hist[t];
  let sumB = 0;
  let wB = 0;
  let maxVar = -1;
  let threshold = 127;
  for (let t = 0; t < 256; t++) {
    wB += hist[t];
    if (wB === 0) continue;
    const wF = total - wB;
    if (wF === 0) break;
    sumB += t * hist[t];
    const mB = sumB / wB;
    const mF = (sum - sumB) / wF;
    const between = wB * wF * (mB - mF) * (mB - mF);
    if (between > maxVar) {
      maxVar = between;
      threshold = t;
    }
  }
  return threshold;
}

export function thresholdMask(lum: Uint8Array, t: number): Uint8Array {
  const m = new Uint8Array(lum.length);
  for (let i = 0; i < lum.length; i++) m[i] = lum[i] <= t ? 1 : 0;
  return m;
}

export function dilate(mask: Uint8Array, w: number, h: number, r: number): Uint8Array {
  if (r <= 0) return mask;
  // separable box dilation
  const tmp = new Uint8Array(mask.length);
  for (let y = 0; y < h; y++) {
    let run = -1e9;
    for (let x = 0; x < w; x++) {
      if (mask[y * w + x]) run = x;
      if (x - run <= r) tmp[y * w + x] = 1;
    }
    run = 1e9;
    for (let x = w - 1; x >= 0; x--) {
      if (mask[y * w + x]) run = x;
      if (run - x <= r) tmp[y * w + x] = 1;
    }
  }
  const out = new Uint8Array(mask.length);
  for (let x = 0; x < w; x++) {
    let run = -1e9;
    for (let y = 0; y < h; y++) {
      if (tmp[y * w + x]) run = y;
      if (y - run <= r) out[y * w + x] = 1;
    }
    run = 1e9;
    for (let y = h - 1; y >= 0; y--) {
      if (tmp[y * w + x]) run = y;
      if (run - y <= r) out[y * w + x] = 1;
    }
  }
  return out;
}

export function erode(mask: Uint8Array, w: number, h: number, r: number): Uint8Array {
  const inv = new Uint8Array(mask.length);
  for (let i = 0; i < mask.length; i++) inv[i] = mask[i] ? 0 : 1;
  const d = dilate(inv, w, h, r);
  for (let i = 0; i < d.length; i++) d[i] = d[i] ? 0 : 1;
  return d;
}

export interface Component {
  label: number;
  area: number;
  bbox: BBox;
}

/** 8-connected component labelling (iterative flood fill). */
export function connectedComponents(mask: Uint8Array, w: number, h: number): { labels: Int32Array; comps: Component[] } {
  const labels = new Int32Array(w * h);
  const comps: Component[] = [];
  const stack = new Int32Array(w * h);
  let next = 1;
  for (let i = 0; i < mask.length; i++) {
    if (!mask[i] || labels[i]) continue;
    let sp = 0;
    stack[sp++] = i;
    labels[i] = next;
    let area = 0;
    let minX = w,
      minY = h,
      maxX = 0,
      maxY = 0;
    while (sp > 0) {
      const p = stack[--sp];
      area++;
      const x = p % w;
      const y = (p / w) | 0;
      if (x < minX) minX = x;
      if (x > maxX) maxX = x;
      if (y < minY) minY = y;
      if (y > maxY) maxY = y;
      for (let dy = -1; dy <= 1; dy++) {
        const ny = y + dy;
        if (ny < 0 || ny >= h) continue;
        for (let dx = -1; dx <= 1; dx++) {
          const nx = x + dx;
          if (nx < 0 || nx >= w) continue;
          const q = ny * w + nx;
          if (mask[q] && !labels[q]) {
            labels[q] = next;
            stack[sp++] = q;
          }
        }
      }
    }
    comps.push({ label: next, area, bbox: { x: minX, y: minY, w: maxX - minX + 1, h: maxY - minY + 1 } });
    next++;
  }
  return { labels, comps };
}

/**
 * Detects hand-drawn reference boxes: large, hollow components whose ink sits
 * on the bounding-box border. Falls back to blob detection when no frames.
 */
export function detectReferenceBoxes(r: Raster): { boxes: BBox[]; mode: 'frames' | 'blobs'; threshold: number } {
  const lum = luminance(r);
  const t = otsuThreshold(lum);
  const ink = thresholdMask(lum, Math.min(t, 200));
  const { w, h } = r;
  const { labels, comps } = connectedComponents(ink, w, h);
  const imgArea = w * h;
  const frames: (Component & { thick: number })[] = [];
  for (const c of comps) {
    const ba = c.bbox.w * c.bbox.h;
    if (ba < imgArea * 0.01 || c.bbox.w < w * 0.06 || c.bbox.h < h * 0.06) continue;
    const fill = c.area / ba;
    if (fill > 0.3) continue;
    // fraction of component pixels lying in the outer 12% band of its bbox
    const bx = Math.max(2, Math.round(c.bbox.w * 0.12));
    const by = Math.max(2, Math.round(c.bbox.h * 0.12));
    let band = 0;
    let rowsHit = 0;
    for (let y = c.bbox.y; y < c.bbox.y + c.bbox.h; y++) {
      let rowHas = false;
      for (let x = c.bbox.x; x < c.bbox.x + c.bbox.w; x++) {
        if (labels[y * w + x] !== c.label) continue;
        rowHas = true;
        if (x < c.bbox.x + bx || x >= c.bbox.x + c.bbox.w - bx || y < c.bbox.y + by || y >= c.bbox.y + c.bbox.h - by) band++;
      }
      if (rowHas) rowsHit++;
    }
    if (band / c.area > 0.85 && rowsHit / c.bbox.h > 0.9) {
      frames.push({ ...c, thick: c.area / (2 * (c.bbox.w + c.bbox.h)) });
    }
  }
  // drop page borders (frames that contain 2+ other frames)
  const contains = (a: BBox, b: BBox) => a.x <= b.x && a.y <= b.y && a.x + a.w >= b.x + b.w && a.y + a.h >= b.y + b.h;
  const kept = frames.filter((f) => frames.filter((g) => g !== f && contains(f.bbox, g.bbox)).length < 2);
  // drop frames nested inside another kept frame
  const final = kept.filter((f) => !kept.some((g) => g !== f && contains(g.bbox, f.bbox)));
  if (final.length >= 1 && !(final.length === 1 && final[0].bbox.w * final[0].bbox.h > imgArea * 0.8 && comps.length < 3)) {
    const boxes = final.map((f) => {
      const inset = Math.ceil(f.thick * 1.5) + 5;
      return { x: f.bbox.x + inset, y: f.bbox.y + inset, w: f.bbox.w - inset * 2, h: f.bbox.h - inset * 2 };
    });
    return { boxes: sortReadingOrder(boxes), mode: 'frames', threshold: t };
  }
  // blob mode: merge nearby strokes with dilation
  const rad = Math.max(2, Math.round(Math.max(w, h) / 120));
  const merged = dilate(ink, w, h, rad);
  const cc = connectedComponents(merged, w, h);
  const boxes = cc.comps
    .filter((c) => c.area > imgArea * 0.0015)
    .map((c) => ({
      x: Math.max(0, c.bbox.x - 2),
      y: Math.max(0, c.bbox.y - 2),
      w: Math.min(w - c.bbox.x + 2, c.bbox.w + 4),
      h: Math.min(h - c.bbox.y + 2, c.bbox.h + 4),
    }));
  return { boxes: sortReadingOrder(boxes), mode: 'blobs', threshold: t };
}

function sortReadingOrder(boxes: BBox[]): BBox[] {
  if (boxes.length < 2) return boxes;
  const sorted = boxes.slice().sort((a, b) => a.y - b.y);
  const rows: BBox[][] = [];
  for (const b of sorted) {
    const row = rows.find((r) => {
      const ref = r[0];
      const overlap = Math.min(ref.y + ref.h, b.y + b.h) - Math.max(ref.y, b.y);
      return overlap > Math.min(ref.h, b.h) * 0.4;
    });
    if (row) row.push(b);
    else rows.push([b]);
  }
  return rows.flatMap((r) => r.sort((a, b) => a.x - b.x));
}

export function cropRaster(r: Raster, b: BBox): Raster {
  const x0 = Math.max(0, Math.floor(b.x));
  const y0 = Math.max(0, Math.floor(b.y));
  const w = Math.max(1, Math.min(r.w - x0, Math.floor(b.w)));
  const h = Math.max(1, Math.min(r.h - y0, Math.floor(b.h)));
  const data = new Uint8ClampedArray(w * h * 4);
  for (let y = 0; y < h; y++) {
    const src = ((y0 + y) * r.w + x0) * 4;
    data.set(r.data.subarray(src, src + w * 4), y * w * 4);
  }
  return { w, h, data };
}

/**
 * Strips the paper background: paper pixels (above Otsu) connected to the crop
 * border are made transparent. Enclosed paper (e.g. the white of an eye) stays.
 */
export function removePaperBackground(r: Raster, forcedThreshold?: number): { raster: Raster; mask: Uint8Array; threshold: number } {
  const { w, h } = r;
  const lum = luminance(r);
  let t = forcedThreshold ?? otsuThreshold(lum);
  t = Math.max(60, Math.min(235, t));
  const ink = thresholdMask(lum, t);
  const closed = dilate(ink, w, h, 1); // closes 2px stroke gaps
  const bg = new Uint8Array(w * h);
  const stack = new Int32Array(w * h);
  let sp = 0;
  const push = (i: number) => {
    if (!closed[i] && !bg[i]) {
      bg[i] = 1;
      stack[sp++] = i;
    }
  };
  for (let x = 0; x < w; x++) {
    push(x);
    push((h - 1) * w + x);
  }
  for (let y = 0; y < h; y++) {
    push(y * w);
    push(y * w + w - 1);
  }
  while (sp > 0) {
    const p = stack[--sp];
    const x = p % w;
    const y = (p / w) | 0;
    if (x > 0) push(p - 1);
    if (x < w - 1) push(p + 1);
    if (y > 0) push(p - w);
    if (y < h - 1) push(p + w);
  }
  // foreground = not background; shrink back the 1px dilation on the outside
  let fg: Uint8Array = new Uint8Array(w * h);
  for (let i = 0; i < fg.length; i++) fg[i] = bg[i] ? 0 : 1;
  fg = erode(fg, w, h, 1);
  for (let i = 0; i < fg.length; i++) if (ink[i]) fg[i] = 1;
  // remove specks: keep components > 0.4% of the largest
  const { labels, comps } = connectedComponents(fg, w, h);
  const maxA = comps.reduce((m, c) => Math.max(m, c.area), 0);
  const keep = new Set(comps.filter((c) => c.area >= Math.max(12, maxA * 0.015)).map((c) => c.label));
  let fgCount = 0;
  let inkCount = 0;
  for (let i = 0; i < fg.length; i++) {
    if (!keep.has(labels[i])) fg[i] = 0;
    if (fg[i]) {
      fgCount++;
      if (ink[i]) inkCount++;
    }
  }
  // Solid-fill drawings (marker silhouettes): enclosed paper = cut-out holes
  // (windows, rivets). Line-art drawings: enclosed paper is part of the form.
  const solidStyle = fgCount > 0 && inkCount / fgCount > 0.5;
  if (solidStyle) {
    const holes = new Uint8Array(fg.length);
    for (let i = 0; i < fg.length; i++) holes[i] = fg[i] && !ink[i] ? 1 : 0;
    const hc = connectedComponents(holes, w, h);
    const minHole = Math.max(10, fgCount * 0.002);
    const big = new Set(hc.comps.filter((c) => c.area >= minHole).map((c) => c.label));
    for (let i = 0; i < fg.length; i++) if (holes[i] && big.has(hc.labels[i])) fg[i] = 0;
  }
  const out = new Uint8ClampedArray(r.data);
  for (let i = 0; i < fg.length; i++) out[i * 4 + 3] = fg[i] ? 255 : 0;
  return { raster: { w, h, data: out }, mask: fg, threshold: t };
}

export function maskBBox(mask: Uint8Array, w: number, h: number): BBox | null {
  let minX = w,
    minY = h,
    maxX = -1,
    maxY = -1;
  for (let y = 0; y < h; y++)
    for (let x = 0; x < w; x++)
      if (mask[y * w + x]) {
        if (x < minX) minX = x;
        if (x > maxX) maxX = x;
        if (y < minY) minY = y;
        if (y > maxY) maxY = y;
      }
  if (maxX < 0) return null;
  return { x: minX, y: minY, w: maxX - minX + 1, h: maxY - minY + 1 };
}

export function cropMask(mask: Uint8Array, w: number, b: BBox): Uint8Array {
  const out = new Uint8Array(b.w * b.h);
  for (let y = 0; y < b.h; y++) for (let x = 0; x < b.w; x++) out[y * b.w + x] = mask[(b.y + y) * w + b.x + x];
  return out;
}

// ─── Marching squares contour tracing ─────────────────────────────────────────

/** Returns closed loops in pixel coordinates (pixel centres at integers). */
export function traceContours(mask: Uint8Array, w: number, h: number): Vec2[][] {
  const W = w + 2;
  const H = h + 2;
  const P = (x: number, y: number) => (x <= 0 || y <= 0 || x > w || y > h ? 0 : mask[(y - 1) * w + (x - 1)]);
  const KW = 2 * W + 1;
  const segA: number[] = [];
  const segB: number[] = [];
  const adj = new Map<number, number[]>();
  const key = (x2: number, y2: number) => y2 * KW + x2;
  const addSeg = (ax2: number, ay2: number, bx2: number, by2: number) => {
    const a = key(ax2, ay2);
    const b = key(bx2, by2);
    const idx = segA.length;
    segA.push(a);
    segB.push(b);
    const la = adj.get(a);
    if (la) la.push(idx);
    else adj.set(a, [idx]);
    const lb = adj.get(b);
    if (lb) lb.push(idx);
    else adj.set(b, [idx]);
  };
  for (let j = 0; j < H - 1; j++) {
    for (let i = 0; i < W - 1; i++) {
      const tl = P(i, j);
      const tr = P(i + 1, j);
      const br = P(i + 1, j + 1);
      const bl = P(i, j + 1);
      const c = tl * 8 + tr * 4 + br * 2 + bl;
      if (c === 0 || c === 15) continue;
      // doubled coordinates of edge midpoints
      const T: [number, number] = [2 * i + 1, 2 * j];
      const R: [number, number] = [2 * i + 2, 2 * j + 1];
      const B: [number, number] = [2 * i + 1, 2 * j + 2];
      const L: [number, number] = [2 * i, 2 * j + 1];
      const s = (p: [number, number], q: [number, number]) => addSeg(p[0], p[1], q[0], q[1]);
      switch (c) {
        case 1: s(L, B); break;
        case 2: s(B, R); break;
        case 3: s(L, R); break;
        case 4: s(T, R); break;
        case 5: s(L, T); s(B, R); break;
        case 6: s(T, B); break;
        case 7: s(L, T); break;
        case 8: s(L, T); break;
        case 9: s(T, B); break;
        case 10: s(T, R); s(L, B); break;
        case 11: s(T, R); break;
        case 12: s(L, R); break;
        case 13: s(B, R); break;
        case 14: s(L, B); break;
      }
    }
  }
  const used = new Uint8Array(segA.length);
  const loops: Vec2[][] = [];
  const toPt = (k: number): Vec2 => {
    const x2 = k % KW;
    const y2 = (k - x2) / KW;
    return [x2 / 2 - 1, y2 / 2 - 1];
  };
  for (let s0 = 0; s0 < segA.length; s0++) {
    if (used[s0]) continue;
    used[s0] = 1;
    const start = segA[s0];
    let cur = segB[s0];
    const loop: Vec2[] = [toPt(start)];
    let guard = 0;
    while (cur !== start && guard++ < 1e6) {
      loop.push(toPt(cur));
      const list = adj.get(cur);
      let nextSeg = -1;
      if (list) for (const si of list) if (!used[si]) { nextSeg = si; break; }
      if (nextSeg < 0) break;
      used[nextSeg] = 1;
      cur = segA[nextSeg] === cur ? segB[nextSeg] : segA[nextSeg];
    }
    if (loop.length >= 3) loops.push(loop);
  }
  return loops;
}

/** Converts raw loops into outer+hole ShapeDefs using containment depth. */
export function loopsToShapes(loops: Vec2[][], minArea: number, eps = 1.0): ShapeDef[] {
  const simp = loops
    .map((l) => simplify(l, eps))
    .filter((l) => l.length >= 3 && Math.abs(polygonArea(l)) >= minArea)
    .map((l) => ({ pts: l, area: Math.abs(polygonArea(l)) }))
    .sort((a, b) => b.area - a.area);
  const depth: number[] = simp.map(() => 0);
  const parent: number[] = simp.map(() => -1);
  for (let i = 0; i < simp.length; i++) {
    const p = simp[i].pts[0];
    for (let j = 0; j < i; j++) {
      if (simp[j].area > simp[i].area && pointInPolygon(p, simp[j].pts)) {
        depth[i]++;
        // the deepest container (smallest area) is the last one found since sorted desc
        parent[i] = j;
      }
    }
  }
  const shapes = new Map<number, ShapeDef>();
  simp.forEach((s, i) => {
    if (depth[i] % 2 === 0) shapes.set(i, { outer: s.pts, holes: [] });
  });
  simp.forEach((s, i) => {
    if (depth[i] % 2 === 1 && parent[i] >= 0) shapes.get(parent[i])?.holes.push(s.pts);
  });
  return [...shapes.values()];
}

/**
 * Normalises pixel-space shapes to metres: centred on X, base at y=0 (y-up),
 * largest dimension = `size`.
 */
export function normalizeShapes(shapes: ShapeDef[], w: number, h: number, size: number, anchor: 'base' | 'center' = 'center'): ShapeDef[] {
  const s = size / Math.max(w, h);
  const conv = (p: Vec2): Vec2 => [(p[0] - w / 2) * s, anchor === 'base' ? (h - p[1]) * s : (h / 2 - p[1]) * s];
  return shapes.map((sh) => ({ outer: sh.outer.map(conv), holes: sh.holes.map((hl) => hl.map(conv)) }));
}

export function maskToShapes(mask: Uint8Array, w: number, h: number, size = 1, anchor: 'base' | 'center' = 'center'): ShapeDef[] {
  const loops = traceContours(mask, w, h);
  const minArea = Math.max(6, w * h * 0.0006);
  const eps = Math.max(0.6, Math.max(w, h) / 300);
  return normalizeShapes(loopsToShapes(loops, minArea, eps), w, h, size, anchor);
}

/** Full box-sheet slicing: detect boxes, crop, strip paper, trace contours. */
export async function sliceReferenceSheet(src: string, opts: { size?: number; maxDim?: number } = {}): Promise<{ slices: Slice[]; mode: 'frames' | 'blobs'; threshold: number; w: number; h: number }> {
  const r = await rasterFromDataUrl(src, opts.maxDim ?? 900);
  const det = detectReferenceBoxes(r);
  const slices: Slice[] = [];
  det.boxes.forEach((b, index) => {
    if (b.w < 6 || b.h < 6) return;
    const crop = cropRaster(r, b);
    const res = removePaperBackground(crop);
    const fb = maskBBox(res.mask, crop.w, crop.h);
    if (!fb) return;
    const pad = 2;
    const tb: BBox = {
      x: Math.max(0, fb.x - pad),
      y: Math.max(0, fb.y - pad),
      w: Math.min(crop.w - Math.max(0, fb.x - pad), fb.w + pad * 2),
      h: Math.min(crop.h - Math.max(0, fb.y - pad), fb.h + pad * 2),
    };
    const trimmed = cropRaster(res.raster, tb);
    const tmask = cropMask(res.mask, crop.w, tb);
    let cov = 0;
    for (let i = 0; i < tmask.length; i++) cov += tmask[i];
    const shapes = maskToShapes(tmask, tb.w, tb.h, opts.size ?? 1);
    if (!shapes.length) return;
    slices.push({
      index,
      bbox: { x: b.x + tb.x, y: b.y + tb.y, w: tb.w, h: tb.h },
      cutout: rasterToDataUrl(trimmed),
      shapes,
      aspect: tb.w / tb.h,
      coverage: cov / tmask.length,
      mask: tmask,
      maskW: tb.w,
      maskH: tb.h,
    });
  });
  return { slices, mode: det.mode, threshold: det.threshold, w: r.w, h: r.h };
}

/** Single sketch → one cleaned cutout + silhouette (largest region set). */
export async function processSketch(src: string, size = 1, anchor: 'base' | 'center' = 'center'): Promise<Slice | null> {
  const r = await rasterFromDataUrl(src, 640);
  const res = removePaperBackground(r);
  const fb = maskBBox(res.mask, r.w, r.h);
  if (!fb) return null;
  const pad = 2;
  const tb: BBox = {
    x: Math.max(0, fb.x - pad),
    y: Math.max(0, fb.y - pad),
    w: Math.min(r.w - Math.max(0, fb.x - pad), fb.w + pad * 2),
    h: Math.min(r.h - Math.max(0, fb.y - pad), fb.h + pad * 2),
  };
  const trimmed = cropRaster(res.raster, tb);
  const tmask = cropMask(res.mask, r.w, tb);
  const shapes = maskToShapes(tmask, tb.w, tb.h, size, anchor);
  let cov = 0;
  for (let i = 0; i < tmask.length; i++) cov += tmask[i];
  return { index: 0, bbox: tb, cutout: rasterToDataUrl(trimmed), shapes, aspect: tb.w / tb.h, coverage: cov / tmask.length, mask: tmask, maskW: tb.w, maskH: tb.h };
}

/**
 * Floorplan: dark wall lines → wall solids (ink mask only, holes preserved).
 * Returns one plan per detected frame (multi-floor sheets) or a single plan.
 */
export async function processBlueprint(src: string, size = 20): Promise<{ plans: ShapeDef[][]; cutouts: string[] }> {
  const r = await rasterFromDataUrl(src, 1000);
  const det = detectReferenceBoxes(r);
  const boxes = det.mode === 'frames' ? det.boxes : [{ x: 0, y: 0, w: r.w, h: r.h }];
  const plans: ShapeDef[][] = [];
  const cutouts: string[] = [];
  // all floors share the same scale so they line up when stacked
  const maxBox = boxes.reduce((m, b) => Math.max(m, b.w, b.h), 1);
  for (const b of boxes) {
    const crop = cropRaster(r, b);
    const lum = luminance(crop);
    const t = Math.min(otsuThreshold(lum), 170);
    const walls = thresholdMask(lum, t);
    const fb = maskBBox(walls, crop.w, crop.h);
    if (!fb) continue;
    const loops = traceContours(walls, crop.w, crop.h);
    const shapes = loopsToShapes(loops, Math.max(8, crop.w * crop.h * 0.0002), 0.8);
    // normalise in a shared frame: centre of the box, shared scale
    const s = size / maxBox;
    const conv = (p: Vec2): Vec2 => [(p[0] - crop.w / 2) * s, (crop.h / 2 - p[1]) * s];
    plans.push(shapes.map((sh) => ({ outer: sh.outer.map(conv), holes: sh.holes.map((hl) => hl.map(conv)) })));
    const out = new Uint8ClampedArray(crop.data);
    for (let i = 0; i < walls.length; i++) out[i * 4 + 3] = walls[i] ? 255 : 0;
    cutouts.push(rasterToDataUrl({ w: crop.w, h: crop.h, data: out }));
  }
  return { plans, cutouts };
}
