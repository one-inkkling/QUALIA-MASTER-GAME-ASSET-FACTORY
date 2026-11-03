// ─── 2D→3D mesh builders: extrusion w/ bevel + organic inflation, floorplan
// Z-stacking, lathe props, material balls and CSG blockouts. ─────────────────
import * as THREE from 'three';
import { mergeGeometries } from 'three/examples/jsm/utils/BufferGeometryUtils.js';
import Delaunator from 'delaunator';
import { ADDITION, Brush, Evaluator, SUBTRACTION } from 'three-bvh-csg';
import type { Asset, BlockoutSolid, MeshSpec, PbrSpec, ShapeDef, Vec2 } from '../types';
import { bboxOf, clamp, distToSegment, pointInPolygon, polygonArea } from './util';

export function shapeDefToThree(s: ShapeDef): THREE.Shape {
  const outer = Math.abs(polygonArea(s.outer)) > 0 ? s.outer : s.outer;
  const shape = new THREE.Shape(outer.map(([x, y]) => new THREE.Vector2(x, y)));
  for (const h of s.holes) if (h.length >= 3) shape.holes.push(new THREE.Path(h.map(([x, y]) => new THREE.Vector2(x, y))));
  return shape;
}

function nonIndexed(g: THREE.BufferGeometry): THREE.BufferGeometry {
  const out = g.index ? g.toNonIndexed() : g;
  if (!out.getAttribute('uv')) {
    const n = out.getAttribute('position').count;
    out.setAttribute('uv', new THREE.BufferAttribute(new Float32Array(n * 2), 2));
  }
  if (!out.getAttribute('normal')) out.computeVertexNormals();
  // strip extra attributes so merges are compatible
  for (const k of Object.keys(out.attributes)) if (!['position', 'normal', 'uv'].includes(k)) out.deleteAttribute(k);
  out.clearGroups();
  return out;
}

export function merge(geos: THREE.BufferGeometry[]): THREE.BufferGeometry {
  const list = geos.filter((g) => g.getAttribute('position')?.count > 0).map(nonIndexed);
  if (!list.length) return new THREE.BufferGeometry();
  if (list.length === 1) return list[0];
  return mergeGeometries(list, false) ?? list[0];
}

function minFeatureSize(shapes: ShapeDef[]): number {
  let m = Infinity;
  for (const s of shapes) {
    const b = bboxOf(s.outer);
    m = Math.min(m, b.maxX - b.minX, b.maxY - b.minY);
  }
  return isFinite(m) ? m : 1;
}

/** Extrudes silhouettes along Z (centred), with bevel and optional inflation. */
export function extrudeShapes(shapes: ShapeDef[], depth: number, bevelSize: number, bevelSegments: number, inflation: number): THREE.BufferGeometry {
  const valid = shapes.filter((s) => s.outer.length >= 3 && Math.abs(polygonArea(s.outer)) > 1e-9);
  if (!valid.length) return new THREE.BufferGeometry();
  const feature = minFeatureSize(valid);
  const bevel = clamp(bevelSize, 0, Math.min(depth * 0.45, feature * 0.2));
  if (inflation > 0.001) {
    const g = inflate(valid, depth, inflation);
    g.computeBoundingBox();
    return g;
  }
  const geos = valid.map((s) => {
    const g = new THREE.ExtrudeGeometry(shapeDefToThree(s), {
      depth: Math.max(0.0005, depth),
      bevelEnabled: bevel > 0 && bevelSegments > 0,
      bevelThickness: bevel,
      bevelSize: bevel,
      bevelOffset: -bevel,
      bevelSegments: Math.max(1, Math.round(bevelSegments)),
      curveSegments: 6,
      steps: 1,
    });
    g.translate(0, 0, -depth / 2);
    return g;
  });
  const g = merge(geos);
  g.computeBoundingBox();
  return g;
}

function resampleLoop(loop: Vec2[], step: number): Vec2[] {
  const out: Vec2[] = [];
  for (let i = 0; i < loop.length; i++) {
    const a = loop[i];
    const b = loop[(i + 1) % loop.length];
    const n = Math.max(1, Math.ceil(Math.hypot(b[0] - a[0], b[1] - a[1]) / step));
    for (let k = 0; k < n; k++) out.push([a[0] + ((b[0] - a[0]) * k) / n, a[1] + ((b[1] - a[1]) * k) / n]);
  }
  return out;
}

/**
 * Organic inflation ("pillowing"): caps are re-triangulated with a uniform grid
 * of Steiner points (earcut), then each cap vertex is lifted along Z by a
 * circular profile of its distance to the outline. Watertight, no T-junctions.
 */
export function inflate(shapes: ShapeDef[], depth: number, amount: number): THREE.BufferGeometry {
  let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
  for (const s of shapes)
    for (const [x, y] of s.outer) {
      minX = Math.min(minX, x); maxX = Math.max(maxX, x); minY = Math.min(minY, y); maxY = Math.max(maxY, y);
    }
  const size = Math.max(maxX - minX, maxY - minY, 1e-6);
  const step = size / 64;
  const segs: number[] = [];
  for (const s of shapes)
    for (const loop of [s.outer, ...s.holes])
      for (let i = 0; i < loop.length; i++) {
        const a = loop[i];
        const b = loop[(i + 1) % loop.length];
        segs.push(a[0], a[1], b[0], b[1]);
      }
  const distTo = (x: number, y: number) => {
    let d = Infinity;
    for (let k = 0; k < segs.length; k += 4) d = Math.min(d, distToSegment(x, y, segs[k], segs[k + 1], segs[k + 2], segs[k + 3]));
    return d;
  };
  interface Built { pts: Vec2[]; d: number[]; tris: number[][]; loops: Vec2[][] }
  const built: Built[] = [];
  let D = 0;
  for (const s of shapes) {
    // orient: outer CCW, holes CW (outward-facing side walls)
    const outer = resampleLoop(polygonArea(s.outer) > 0 ? s.outer : [...s.outer].reverse(), step);
    const holes = s.holes.filter((h) => h.length >= 3).map((h) => resampleLoop(polygonArea(h) < 0 ? h : [...h].reverse(), step));
    const steiner: Vec2[] = [];
    const b = bboxOf(s.outer);
    for (let y = b.minY + step / 2; y < b.maxY; y += step)
      for (let x = b.minX + step / 2; x < b.maxX; x += step) {
        if (!pointInPolygon([x, y], s.outer) || s.holes.some((h) => pointInPolygon([x, y], h))) continue;
        if (distTo(x, y) < step * 0.5) continue;
        steiner.push([x, y]);
      }
    const pts: Vec2[] = [...outer, ...holes.flat(), ...steiner];
    // Delaunay over boundary samples + interior grid, then keep triangles inside the shape
    const del = Delaunator.from(pts);
    const tris: number[][] = [];
    for (let t = 0; t < del.triangles.length; t += 3) {
      const a = del.triangles[t], b2 = del.triangles[t + 1], c = del.triangles[t + 2];
      const cx = (pts[a][0] + pts[b2][0] + pts[c][0]) / 3;
      const cy = (pts[a][1] + pts[b2][1] + pts[c][1]) / 3;
      if (!pointInPolygon([cx, cy], s.outer) || s.holes.some((h) => pointInPolygon([cx, cy], h))) continue;
      tris.push([a, b2, c]);
    }
    const d = pts.map((p, i) => (i < outer.length + holes.reduce((n, h) => n + h.length, 0) ? 0 : distTo(p[0], p[1])));
    for (const v of d) D = Math.max(D, v);
    built.push({ pts, d, tris, loops: [outer, ...holes] });
  }
  const lift = amount * Math.max(D, 1e-6) * 0.9;
  const geos: THREE.BufferGeometry[] = [];
  for (const bt of built) {
    const pos: number[] = [];
    const uv: number[] = [];
    const idx: number[] = [];
    const n = bt.pts.length;
    for (const side of [1, -1]) {
      bt.pts.forEach(([x, y], i) => {
        const t = D > 0 ? clamp(bt.d[i] / D, 0, 1) : 0;
        pos.push(x, y, side * (depth / 2 + lift * Math.sqrt(1 - (1 - t) * (1 - t))));
        uv.push(x, y);
      });
    }
    for (const [a, b, c] of bt.tris) {
      const [ax, ay] = bt.pts[a];
      const [bx, by] = bt.pts[b];
      const [cx, cy] = bt.pts[c];
      const ccw = (bx - ax) * (cy - ay) - (by - ay) * (cx - ax) > 0;
      if (ccw) {
        idx.push(a, b, c);
        idx.push(n + a, n + c, n + b);
      } else {
        idx.push(a, c, b);
        idx.push(n + a, n + b, n + c);
      }
    }
    const capGeo = new THREE.BufferGeometry();
    capGeo.setAttribute('position', new THREE.Float32BufferAttribute(pos, 3));
    capGeo.setAttribute('uv', new THREE.Float32BufferAttribute(uv, 2));
    capGeo.setIndex(idx);
    capGeo.computeVertexNormals();
    geos.push(capGeo);
    // side walls (hard edge, own vertices)
    const sp: number[] = [];
    const su: number[] = [];
    for (const loop of bt.loops) {
      let run = 0;
      for (let i = 0; i < loop.length; i++) {
        const [x0, y0] = loop[i];
        const [x1, y1] = loop[(i + 1) % loop.length];
        const len = Math.hypot(x1 - x0, y1 - y0);
        const zt = depth / 2;
        // A=front_i, B=front_i+1, C=back_i+1, E=back_i → (A,E,C) (A,C,B)
        sp.push(x0, y0, zt, x0, y0, -zt, x1, y1, -zt, x0, y0, zt, x1, y1, -zt, x1, y1, zt);
        su.push(run, 1, run, 0, run + len, 0, run, 1, run + len, 0, run + len, 1);
        run += len;
      }
    }
    const side = new THREE.BufferGeometry();
    side.setAttribute('position', new THREE.Float32BufferAttribute(sp, 3));
    side.setAttribute('uv', new THREE.Float32BufferAttribute(su, 2));
    side.computeVertexNormals();
    geos.push(side);
  }
  return merge(geos);
}

/** Floorplan stack: walls extruded up Y, slabs between floors, roof on top. */
export function floorplanGeometry(plans: ShapeDef[][], spec: MeshSpec): THREE.BufferGeometry {
  const floors = Math.max(1, spec.floors);
  const fh = spec.floorHeight;
  const slab = spec.slabThickness;
  const wallH = Math.max(0.1, fh - slab);
  const geos: THREE.BufferGeometry[] = [];
  for (let f = 0; f < floors; f++) {
    const plan = plans[Math.min(f, plans.length - 1)] ?? [];
    if (!plan.length) continue;
    const walls = extrudeShapes(plan, wallH, 0, 0, 0);
    // XY plan → XZ ground; extrusion Z → Y up
    walls.rotateX(-Math.PI / 2);
    walls.translate(0, f * fh + slab + wallH / 2, 0);
    geos.push(walls);
    geos.push(slabFor(plan, slab, f * fh));
  }
  const top = plans[Math.min(floors - 1, plans.length - 1)];
  if (spec.roof && top?.length) geos.push(slabFor(top, slab, floors * fh));
  return merge(geos);
}

function slabFor(plan: ShapeDef[], thick: number, y: number): THREE.BufferGeometry {
  const outers = plan.map((s) => ({ outer: s.outer, holes: [] as Vec2[][] }));
  // keep only outers not contained in a bigger outer (the footprint)
  const big = outers.sort((a, b) => Math.abs(polygonArea(b.outer)) - Math.abs(polygonArea(a.outer))).slice(0, 1);
  const g = extrudeShapes(big, thick, 0, 0, 0);
  g.rotateX(-Math.PI / 2);
  g.translate(0, y + thick / 2, 0);
  return g;
}

export function latheGeometry(profile: Vec2[], segments = 48): THREE.BufferGeometry {
  const pts = profile.map(([x, y]) => new THREE.Vector2(Math.max(0, x), y));
  const g = new THREE.LatheGeometry(pts, segments);
  return g;
}

/** Blockout solids → CSG-evaluated geometry (union / subtract in order). */
export function blockoutGeometry(solids: BlockoutSolid[]): THREE.BufferGeometry {
  if (!solids.length) return new THREE.BufferGeometry();
  const evaluator = new Evaluator();
  evaluator.attributes = ['position', 'normal', 'uv'];
  evaluator.useGroups = false;
  let result: Brush | null = null;
  for (const s of solids) {
    const geo = solidGeometry(s);
    const brush = new Brush(nonIndexed(geo));
    brush.updateMatrixWorld();
    if (!result) {
      if (s.op === 'subtract') continue;
      result = brush;
      continue;
    }
    result = evaluator.evaluate(result, brush, s.op === 'subtract' ? SUBTRACTION : ADDITION);
  }
  return result ? nonIndexed(result.geometry) : new THREE.BufferGeometry();
}

export function solidGeometry(s: BlockoutSolid): THREE.BufferGeometry {
  const shape = new THREE.Shape(s.points.map(([x, z]) => new THREE.Vector2(x, -z)));
  const h = Math.max(0.01, Math.abs(s.height));
  const g = new THREE.ExtrudeGeometry(shape, { depth: h, bevelEnabled: false, curveSegments: 24 });
  g.rotateX(-Math.PI / 2);
  // extrusion now goes +Y from 0..h; negative heights push downward
  g.translate(s.x, s.height >= 0 ? s.baseY : s.baseY - h, s.z);
  return g;
}

/** Builds the geometry for an asset (no material). */
export function buildAssetGeometry(asset: Asset): THREE.BufferGeometry {
  const sp = asset.meshSpec;
  let g: THREE.BufferGeometry;
  switch (sp.mode) {
    case 'floorplan':
      g = floorplanGeometry(sp.floorPlans?.length ? sp.floorPlans : [asset.silhouette], sp);
      break;
    case 'lathe':
      g = sp.profile?.length ? latheGeometry(sp.profile) : new THREE.SphereGeometry(0.3, 32, 16);
      break;
    case 'material_ball':
      g = new THREE.SphereGeometry(0.5, 96, 48);
      g.translate(0, 0.5, 0);
      break;
    case 'blockout':
      g = blockoutGeometry(sp.blockout ?? []);
      break;
    case 'extrude':
    default: {
      const base = extrudeShapes(asset.silhouette, sp.depth, sp.bevelSize, sp.bevelSegments, sp.inflation);
      base.computeBoundingBox();
      const bb = base.boundingBox!;
      // sit on ground
      base.translate(0, -bb.min.y, 0);
      if (sp.floors > 1) {
        const step = sp.floorHeight > 0 ? sp.floorHeight : bb.max.y - bb.min.y;
        const parts = [base];
        for (let f = 1; f < sp.floors; f++) parts.push(base.clone().translate(0, f * step, 0));
        g = merge(parts);
      } else g = base;
    }
  }
  g = nonIndexed(g);
  g.computeBoundingBox();
  g.computeBoundingSphere();
  return g;
}

export function triCount(g: THREE.BufferGeometry): number {
  return g.index ? g.index.count / 3 : (g.getAttribute('position')?.count ?? 0) / 3;
}

export function footprint(g: THREE.BufferGeometry): [number, number, number] {
  g.computeBoundingBox();
  const b = g.boundingBox;
  if (!b || !isFinite(b.min.x)) return [0, 0, 0];
  return [b.max.x - b.min.x, b.max.y - b.min.y, b.max.z - b.min.z];
}

// ─── Materials ──────────────────────────────────────────────────────────────

const texLoader = new THREE.TextureLoader();
const texCache = new Map<string, THREE.Texture>();

function tex(url: string, srgb = false, repeat = 1): THREE.Texture {
  const key = `${url.length}:${url.slice(-64)}:${srgb}:${repeat}`;
  let t = texCache.get(key);
  if (!t) {
    t = texLoader.load(url);
    t.wrapS = t.wrapT = THREE.RepeatWrapping;
    t.repeat.set(repeat, repeat);
    t.colorSpace = srgb ? THREE.SRGBColorSpace : THREE.NoColorSpace;
    t.anisotropy = 4;
    texCache.set(key, t);
    if (texCache.size > 300) {
      const first = texCache.keys().next().value;
      if (first) {
        texCache.get(first)?.dispose();
        texCache.delete(first);
      }
    }
  }
  return t;
}

export function textureRepeatFor(asset: Asset): number {
  if (asset.meshSpec.mode === 'floorplan') return 0.5;
  if (asset.meshSpec.mode === 'material_ball') return 2;
  if (asset.category === 'Architecture_Kit') return 1;
  if (asset.category === 'Apparel' || asset.category === 'Characters') return 1.5;
  return 3;
}

export function makeMaterial(pbr: PbrSpec, repeat = 1, extra?: { alphaMap?: THREE.Texture }): THREE.MeshStandardMaterial {
  const m = new THREE.MeshStandardMaterial({
    color: pbr.maps ? 0xffffff : new THREE.Color(pbr.baseColor),
    metalness: pbr.maps ? 1 : pbr.metalness,
    roughness: pbr.maps ? 1 : pbr.roughness,
    side: THREE.DoubleSide,
    // closed meshes: render back faces into the shadow map to avoid self-shadow acne
    shadowSide: THREE.BackSide,
  });
  if (pbr.maps) {
    m.map = tex(pbr.maps.albedo, true, repeat);
    m.normalMap = tex(pbr.maps.normal, false, repeat);
    m.normalScale = new THREE.Vector2(1, 1);
    m.roughnessMap = tex(pbr.maps.roughness, false, repeat);
    m.metalnessMap = tex(pbr.maps.metallic, false, repeat);
    m.metalness = clamp(pbr.metalness * 1.1 + 0.05, 0, 1);
    m.roughness = clamp(0.4 + pbr.roughness, 0.2, 1.4);
    m.aoMap = tex(pbr.maps.ao, false, repeat);
    if (pbr.emissiveIntensity > 0) {
      m.emissiveMap = tex(pbr.maps.emissive, true, repeat);
      m.emissive = new THREE.Color(0xffffff);
      m.emissiveIntensity = pbr.emissiveIntensity * 2;
    }
  } else if (pbr.emissiveIntensity > 0) {
    m.emissive = new THREE.Color(pbr.emissiveColor);
    m.emissiveIntensity = pbr.emissiveIntensity * 0.25;
  }
  if (extra?.alphaMap) {
    m.alphaMap = extra.alphaMap;
    m.alphaTest = 0.5;
    m.transparent = false;
  }
  m.needsUpdate = true;
  return m;
}

/** Full renderable object for an asset (mesh + material), named for export. */
export function buildAssetObject(asset: Asset): { object: THREE.Group; mesh: THREE.Mesh; tris: number; footprint: [number, number, number] } {
  const geo = buildAssetGeometry(asset);
  const mat = makeMaterial(asset.pbr, textureRepeatFor(asset));
  const mesh = new THREE.Mesh(geo, mat);
  mesh.name = asset.id;
  mesh.castShadow = true;
  mesh.receiveShadow = true;
  const group = new THREE.Group();
  group.name = `${asset.id}_root`;
  group.userData = { asset_id: asset.id, category: asset.category };
  group.add(mesh);
  return { object: group, mesh, tris: Math.round(triCount(geo)), footprint: footprint(geo) };
}

/** Waits until every texture image on the object's materials is decoded (needed for GLB export). */
export async function texturesReady(obj: THREE.Object3D): Promise<void> {
  const waits: Promise<void>[] = [];
  obj.traverse((o) => {
    const m = (o as THREE.Mesh).material as THREE.MeshStandardMaterial | undefined;
    if (!m) return;
    for (const t of [m.map, m.normalMap, m.roughnessMap, m.metalnessMap, m.emissiveMap, m.aoMap]) {
      const img = t?.image as HTMLImageElement | undefined;
      if (img && 'complete' in img && !img.complete) waits.push(new Promise((r) => img.addEventListener('load', () => r(), { once: true })));
    }
  });
  await Promise.all(waits);
}
