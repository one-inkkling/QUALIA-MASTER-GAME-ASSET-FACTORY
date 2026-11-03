// Track 2 — SketchUp-style direct modelling: Line / Rectangle / Circle faces,
// Push/Pull, Offset, Move, and three-bvh-csg Boolean Union / Subtract.
import { useEffect, useMemo, useRef, useState } from 'react';
import * as THREE from 'three';
import { useStore } from '../store/store';
import { blockoutGeometry, solidGeometry } from '../lib/geometry';
import { saveBlockoutAsset } from '../lib/actions';
import { circlePts, offsetPolygon, uid } from '../lib/util';
import { PRESET_INFO } from '../lib/pbr';
import { CATEGORIES, type BlockoutSolid, type Category, type PbrPreset, type Vec2 } from '../types';
import { useViewport } from './viewport';

type Tool = 'select' | 'line' | 'rect' | 'circle' | 'pushpull' | 'offset' | 'union' | 'subtract';

const TOOLS: { id: Tool; label: string; key: string; hint: string }[] = [
  { id: 'select', label: '⇱ Move', key: 'V', hint: 'Drag a solid across its plane. Empty space = orbit.' },
  { id: 'line', label: '╱ Line', key: 'L', hint: 'Click points; click the first point or double-click to close a face.' },
  { id: 'rect', label: '▭ Rectangle', key: 'R', hint: 'Drag on the ground or on top of a solid.' },
  { id: 'circle', label: '◯ Circle', key: 'C', hint: 'Drag from centre to radius.' },
  { id: 'pushpull', label: '⇕ Push/Pull', key: 'P', hint: 'Drag a face up/down. Pushing a face drawn on a solid downward cuts a hole.' },
  { id: 'offset', label: '⧈ Offset', key: 'F', hint: 'Drag left/right to offset a profile inward/outward.' },
  { id: 'union', label: '∪ Union', key: 'U', hint: 'Click a solid to make it additive.' },
  { id: 'subtract', label: '∖ Subtract', key: 'S', hint: 'Click a solid to make it a CSG cutter.' },
];

const state: { solids: BlockoutSolid[] } = {
  solids: [
    { id: 'bo_base', kind: 'rect', points: [[-1.5, -1], [1.5, -1], [1.5, 1], [-1.5, 1]], baseY: 0, height: 1.2, x: 0, z: 0, op: 'union', color: '#8fa3bf' },
    { id: 'bo_tower', kind: 'circle', points: circlePts(0, 0, 0.5, 32), baseY: 1.2, height: 1.4, x: 0.8, z: 0, op: 'union', color: '#8fa3bf' },
    { id: 'bo_door', kind: 'rect', points: [[-0.35, -0.6], [0.35, -0.6], [0.35, 0.6], [-0.35, 0.6]], baseY: 0, height: 0.9, x: -0.6, z: 0.9, op: 'subtract', color: '#ff5a6e' },
  ],
};

export function BlockoutEditor() {
  const { ref, vp } = useViewport({ background: 0x10141b });
  const [solids, setSolidsRaw] = useState<BlockoutSolid[]>(state.solids);
  const [sel, setSel] = useState<string | null>(null);
  const [tool, setTool] = useState<Tool>('rect');
  const [snap, setSnap] = useState(true);
  const [showCsg, setShowCsg] = useState(true);
  const [name, setName] = useState('Blockout Structure');
  const [category, setCategory] = useState<Category>('Architecture_Kit');
  const [preset, setPreset] = useState<PbrPreset>('concrete');
  const [editingId, setEditingId] = useState<string | undefined>();
  const [busy, setBusy] = useState(false);
  const [csgMs, setCsgMs] = useState(0);
  const [linePts, setLinePts] = useState<Vec2[]>([]);
  const history = useRef<BlockoutSolid[][]>([]);
  const meshes = useRef<Map<string, THREE.Mesh>>(new Map());
  const preview = useRef<THREE.Line | null>(null);
  const drag = useRef<null | { mode: 'draw' | 'pushpull' | 'offset' | 'move'; id?: string; start: THREE.Vector3; planeY: number; sx: number; sy: number; h0?: number; pts0?: Vec2[]; x0?: number; z0?: number; startBase?: number }>(null);
  const selectedAsset = useStore((s) => s.assets.find((a) => a.id === s.selectedId));
  const select = useStore((s) => s.select);
  const toast = useStore((s) => s.toast);

  const setSolids = (fn: (p: BlockoutSolid[]) => BlockoutSolid[], record = true) => {
    setSolidsRaw((p) => {
      if (record) {
        history.current.push(p);
        if (history.current.length > 50) history.current.shift();
      }
      const n = fn(p);
      state.solids = n;
      return n;
    });
  };

  const sn = (v: number) => (snap ? Math.round(v * 10) / 10 : v);

  // ── render solids ──────────────────────────────────────────────────────
  useEffect(() => {
    if (!vp) return;
    const group = new THREE.Group();
    meshes.current.clear();
    const t0 = performance.now();
    if (showCsg) {
      const g = blockoutGeometry(solids);
      const m = new THREE.Mesh(g, new THREE.MeshStandardMaterial({ color: 0x9fb0c8, roughness: 0.7, metalness: 0.05, side: THREE.DoubleSide }));
      m.castShadow = m.receiveShadow = true;
      m.name = '__csg';
      group.add(m);
    }
    setCsgMs(Math.round(performance.now() - t0));
    for (const s of solids) {
      const g = solidGeometry(s);
      const isSel = s.id === sel;
      const ghost = showCsg;
      const mat = new THREE.MeshStandardMaterial({
        color: s.op === 'subtract' ? 0xff5a6e : isSel ? 0x4fd1ff : new THREE.Color(s.color),
        transparent: ghost || s.op === 'subtract',
        opacity: ghost ? (isSel ? 0.35 : 0.08) : s.op === 'subtract' ? 0.35 : 1,
        depthWrite: !ghost && s.op !== 'subtract',
        roughness: 0.6,
        side: THREE.DoubleSide,
      });
      const m = new THREE.Mesh(g, mat);
      m.userData.solidId = s.id;
      m.castShadow = !ghost;
      group.add(m);
      meshes.current.set(s.id, m);
      const edges = new THREE.LineSegments(new THREE.EdgesGeometry(g, 25), new THREE.LineBasicMaterial({ color: isSel ? 0x4fd1ff : s.op === 'subtract' ? 0xff5a6e : 0x2a3346, transparent: true, opacity: isSel ? 1 : 0.6 }));
      group.add(edges);
    }
    vp.setContent(group, false);
  }, [vp, solids, sel, showCsg]);

  useEffect(() => {
    if (!vp) return;
    // drawing tools own the left button → right button orbits, middle pans
    vp.controls.mouseButtons = { LEFT: THREE.MOUSE.ROTATE, MIDDLE: THREE.MOUSE.PAN, RIGHT: tool === 'select' ? THREE.MOUSE.PAN : THREE.MOUSE.ROTATE };
  }, [vp, tool]);

  useEffect(() => {
    if (!vp) return;
    vp.camera.position.set(5, 4.5, 6);
    vp.controls.target.set(0, 0.8, 0);
  }, [vp]);

  // ── picking helpers ───────────────────────────────────────────────────
  const ray = (e: { clientX: number; clientY: number }) => {
    const el = vp!.renderer.domElement;
    const r = el.getBoundingClientRect();
    const ndc = new THREE.Vector2(((e.clientX - r.left) / r.width) * 2 - 1, -((e.clientY - r.top) / r.height) * 2 + 1);
    const rc = new THREE.Raycaster();
    rc.setFromCamera(ndc, vp!.camera);
    return rc;
  };
  const pickSolid = (e: { clientX: number; clientY: number }) => {
    const rc = ray(e);
    const hits = rc.intersectObjects([...meshes.current.values()], false);
    return hits[0] ? { id: hits[0].object.userData.solidId as string, hit: hits[0] } : null;
  };
  const planePoint = (e: { clientX: number; clientY: number }, y: number) => {
    const rc = ray(e);
    const p = new THREE.Vector3();
    return rc.ray.intersectPlane(new THREE.Plane(new THREE.Vector3(0, 1, 0), -y), p) ? p : null;
  };
  /** Drawing plane: top face of a solid under the cursor, or the ground. */
  const drawPlane = (e: { clientX: number; clientY: number }) => {
    const rc = ray(e);
    const hits = rc.intersectObjects([...meshes.current.values()].filter((m) => solids.find((s) => s.id === m.userData.solidId)?.op !== 'subtract'), false);
    const h = hits[0];
    if (h?.face) {
      const n = h.face.normal.clone().transformDirection(h.object.matrixWorld);
      if (n.y > 0.9) return h.point.y;
    }
    return 0;
  };
  const worldPerPixel = () => {
    const d = vp!.camera.position.distanceTo(vp!.controls.target);
    return (2 * d * Math.tan((vp!.camera.fov * Math.PI) / 360)) / vp!.renderer.domElement.clientHeight;
  };

  const setPreview = (pts: THREE.Vector3[] | null) => {
    if (!vp) return;
    if (preview.current) {
      vp.helpers.remove(preview.current);
      preview.current.geometry.dispose();
      preview.current = null;
    }
    if (!pts || pts.length < 2) return;
    const g = new THREE.BufferGeometry().setFromPoints(pts);
    const l = new THREE.Line(g, new THREE.LineBasicMaterial({ color: 0xffcf3f }));
    preview.current = l;
    vp.helpers.add(l);
  };

  const finishLine = (pts: Vec2[], y: number) => {
    if (pts.length < 3) return;
    const cx = pts.reduce((s, p) => s + p[0], 0) / pts.length;
    const cz = pts.reduce((s, p) => s + p[1], 0) / pts.length;
    const solid: BlockoutSolid = { id: uid('bo'), kind: 'poly', points: pts.map(([x, z]) => [x - cx, z - cz]), baseY: y, height: 0.02, x: cx, z: cz, op: 'union', color: '#8fa3bf' };
    setSolids((p) => [...p, solid]);
    setSel(solid.id);
    setLinePts([]);
    setPreview(null);
    setTool('pushpull');
  };

  // ── pointer handlers (capture phase so OrbitControls doesn't see tool drags) ─
  const onDown = (e: React.PointerEvent) => {
    if (!vp || e.button !== 0) return;
    const hit = pickSolid(e);
    const stop = () => {
      e.stopPropagation();
      (e.currentTarget as HTMLElement).setPointerCapture(e.pointerId);
    };
    switch (tool) {
      case 'select': {
        if (!hit) {
          setSel(null);
          return; // allow orbit
        }
        const s = solids.find((x) => x.id === hit.id)!;
        setSel(s.id);
        const p = planePoint(e, s.baseY);
        if (!p) return;
        stop();
        history.current.push(solids);
        drag.current = { mode: 'move', id: s.id, start: p, planeY: s.baseY, sx: e.clientX, sy: e.clientY, x0: s.x, z0: s.z };
        return;
      }
      case 'rect':
      case 'circle': {
        const y = drawPlane(e);
        const p = planePoint(e, y);
        if (!p) return;
        stop();
        p.x = sn(p.x);
        p.z = sn(p.z);
        drag.current = { mode: 'draw', start: p, planeY: y, sx: e.clientX, sy: e.clientY };
        return;
      }
      case 'line': {
        stop();
        const y = linePts.length ? (drag.current?.planeY ?? 0) : drawPlane(e);
        const p = planePoint(e, y);
        if (!p) return;
        const pt: Vec2 = [sn(p.x), sn(p.z)];
        if (linePts.length >= 3 && Math.hypot(pt[0] - linePts[0][0], pt[1] - linePts[0][1]) < 0.15) {
          finishLine(linePts, y);
          drag.current = null;
          return;
        }
        setLinePts((l) => [...l, pt]);
        drag.current = { mode: 'draw', start: p, planeY: y, sx: e.clientX, sy: e.clientY };
        return;
      }
      case 'pushpull':
      case 'offset': {
        if (!hit) return;
        stop();
        const s = solids.find((x) => x.id === hit.id)!;
        setSel(s.id);
        history.current.push(solids);
        drag.current = { mode: tool, id: s.id, start: hit.hit.point, planeY: s.baseY, sx: e.clientX, sy: e.clientY, h0: s.height, pts0: s.points, startBase: s.baseY };
        return;
      }
      case 'union':
      case 'subtract': {
        if (!hit) return;
        stop();
        setSolids((p) => p.map((s) => (s.id === hit.id ? { ...s, op: tool, color: tool === 'subtract' ? '#ff5a6e' : '#8fa3bf' } : s)));
        setSel(hit.id);
        return;
      }
    }
  };

  const onMove = (e: React.PointerEvent) => {
    const d = drag.current;
    if (tool === 'line' && linePts.length && vp) {
      const y = d?.planeY ?? 0;
      const p = planePoint(e, y);
      if (p) setPreview([...linePts.map(([x, z]) => new THREE.Vector3(x, y + 0.01, z)), new THREE.Vector3(sn(p.x), y + 0.01, sn(p.z))]);
      return;
    }
    if (!d || !vp) return;
    e.stopPropagation();
    if (d.mode === 'draw') {
      const p = planePoint(e, d.planeY);
      if (!p) return;
      const y = d.planeY + 0.01;
      if (tool === 'rect') {
        const x1 = sn(p.x), z1 = sn(p.z);
        setPreview([new THREE.Vector3(d.start.x, y, d.start.z), new THREE.Vector3(x1, y, d.start.z), new THREE.Vector3(x1, y, z1), new THREE.Vector3(d.start.x, y, z1), new THREE.Vector3(d.start.x, y, d.start.z)]);
      } else if (tool === 'circle') {
        const r = Math.max(0.05, sn(Math.hypot(p.x - d.start.x, p.z - d.start.z)));
        setPreview(circlePts(d.start.x, d.start.z, r, 48).concat([[d.start.x + r, d.start.z]]).map(([x, z]) => new THREE.Vector3(x, y, z)));
      }
      return;
    }
    const wpp = worldPerPixel();
    if (d.mode === 'pushpull' && d.id) {
      let h = (d.h0 ?? 0) - (e.clientY - d.sy) * wpp * 1.5;
      if (snap) h = Math.round(h * 20) / 20;
      if (Math.abs(h) < 0.01) h = h < 0 ? -0.01 : 0.01;
      const onSolid = (d.startBase ?? 0) > 0.001;
      setSolids((p) => p.map((s) => (s.id === d.id ? { ...s, height: h, op: onSolid && h < 0 ? 'subtract' : s.op === 'subtract' && h > 0 && onSolid ? 'union' : s.op, color: onSolid && h < 0 ? '#ff5a6e' : s.color } : s)), false);
    } else if (d.mode === 'offset' && d.id && d.pts0) {
      const off = (e.clientX - d.sx) * wpp;
      setSolids((p) => p.map((s) => (s.id === d.id ? { ...s, points: offsetPolygon(d.pts0!, snap ? Math.round(off * 20) / 20 : off) } : s)), false);
    } else if (d.mode === 'move' && d.id) {
      const p = planePoint(e, d.planeY);
      if (!p) return;
      setSolids((prev) => prev.map((s) => (s.id === d.id ? { ...s, x: sn((d.x0 ?? 0) + p.x - d.start.x), z: sn((d.z0 ?? 0) + p.z - d.start.z) } : s)), false);
    }
  };

  const onUp = (e: React.PointerEvent) => {
    const d = drag.current;
    if (!d || !vp) return;
    if (d.mode === 'draw' && (tool === 'rect' || tool === 'circle')) {
      const p = planePoint(e, d.planeY);
      setPreview(null);
      drag.current = null;
      if (!p) return;
      let solid: BlockoutSolid | null = null;
      if (tool === 'rect') {
        const x1 = sn(p.x), z1 = sn(p.z);
        const w = Math.abs(x1 - d.start.x), dd = Math.abs(z1 - d.start.z);
        if (w > 0.04 && dd > 0.04) solid = { id: uid('bo'), kind: 'rect', points: [[-w / 2, -dd / 2], [w / 2, -dd / 2], [w / 2, dd / 2], [-w / 2, dd / 2]], baseY: d.planeY, height: 0.02, x: (x1 + d.start.x) / 2, z: (z1 + d.start.z) / 2, op: 'union', color: '#8fa3bf' };
      } else {
        const r = sn(Math.hypot(p.x - d.start.x, p.z - d.start.z));
        if (r > 0.04) solid = { id: uid('bo'), kind: 'circle', points: circlePts(0, 0, r, 32), baseY: d.planeY, height: 0.02, x: d.start.x, z: d.start.z, op: 'union', color: '#8fa3bf' };
      }
      if (solid) {
        const s = solid;
        setSolids((p2) => [...p2, s]);
        setSel(s.id);
        setTool('pushpull');
        toast('Face created → Push/Pull it up (or down into a solid to cut)', 'info');
      }
      return;
    }
    if (d.mode !== 'draw') drag.current = null;
  };

  // keyboard shortcuts
  useEffect(() => {
    const k = (e: KeyboardEvent) => {
      if ((e.target as HTMLElement)?.tagName === 'INPUT' || (e.target as HTMLElement)?.tagName === 'SELECT') return;
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'z') {
        const prev = history.current.pop();
        if (prev) {
          state.solids = prev;
          setSolidsRaw(prev);
        }
        return;
      }
      if ((e.key === 'Delete' || e.key === 'Backspace') && sel) {
        setSolids((p) => p.filter((s) => s.id !== sel));
        setSel(null);
        return;
      }
      if (e.key === 'Escape') {
        setLinePts([]);
        setPreview(null);
        drag.current = null;
        return;
      }
      if (e.key === 'Enter' && linePts.length >= 3) {
        finishLine(linePts, drag.current?.planeY ?? 0);
        return;
      }
      const t = TOOLS.find((x) => x.key.toLowerCase() === e.key.toLowerCase());
      if (t && !e.ctrlKey && !e.metaKey) setTool(t.id);
    };
    window.addEventListener('keydown', k);
    return () => window.removeEventListener('keydown', k);
  });

  const selSolid = solids.find((s) => s.id === sel);
  const toolHint = useMemo(() => TOOLS.find((t) => t.id === tool)?.hint, [tool]);

  const save = async () => {
    if (!vp) return;
    setBusy(true);
    try {
      const shot = vp.snapshot();
      const id = await saveBlockoutAsset(solids, name, category, preset, editingId, shot);
      setEditingId(id);
      select(id);
      toast(`Blockout saved as ${id} (staging)`, 'ok');
    } catch (e) {
      toast(`Save failed: ${(e as Error).message}`, 'err');
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="forge-layout">
      <aside className="tool-panel wide">
        <h4>Direct modelling tools</h4>
        <div className="tool-grid">
          {TOOLS.map((t) => (
            <button key={t.id} className={`btn sm ${tool === t.id ? 'active' : ''}`} onClick={() => setTool(t.id)} title={`${t.hint} (${t.key})`}>
              {t.label} <kbd>{t.key}</kbd>
            </button>
          ))}
        </div>
        <p className="muted small">{toolHint}</p>
        <label className="check">
          <input type="checkbox" checked={snap} onChange={(e) => setSnap(e.target.checked)} /> Snap to 10 cm grid
        </label>
        <label className="check">
          <input type="checkbox" checked={showCsg} onChange={(e) => setShowCsg(e.target.checked)} /> Show CSG result (three-bvh-csg) {showCsg && <span className="muted">· {csgMs} ms</span>}
        </label>
        {selSolid ? (
          <div className="section">
            <h4>Selected: {selSolid.kind}</h4>
            <div className="field-grid">
              <label>Height<input className="input" type="number" step={0.05} value={+selSolid.height.toFixed(3)} onChange={(e) => setSolids((p) => p.map((s) => (s.id === sel ? { ...s, height: parseFloat(e.target.value) || 0.01 } : s)))} /></label>
              <label>Base Y<input className="input" type="number" step={0.05} value={+selSolid.baseY.toFixed(3)} onChange={(e) => setSolids((p) => p.map((s) => (s.id === sel ? { ...s, baseY: parseFloat(e.target.value) || 0 } : s)))} /></label>
              <label>X<input className="input" type="number" step={0.1} value={+selSolid.x.toFixed(3)} onChange={(e) => setSolids((p) => p.map((s) => (s.id === sel ? { ...s, x: parseFloat(e.target.value) || 0 } : s)))} /></label>
              <label>Z<input className="input" type="number" step={0.1} value={+selSolid.z.toFixed(3)} onChange={(e) => setSolids((p) => p.map((s) => (s.id === sel ? { ...s, z: parseFloat(e.target.value) || 0 } : s)))} /></label>
            </div>
            <div className="row wrap">
              <button className={`btn sm ${selSolid.op === 'union' ? 'active' : ''}`} onClick={() => setSolids((p) => p.map((s) => (s.id === sel ? { ...s, op: 'union', color: '#8fa3bf' } : s)))}>∪ Union</button>
              <button className={`btn sm ${selSolid.op === 'subtract' ? 'active' : ''}`} onClick={() => setSolids((p) => p.map((s) => (s.id === sel ? { ...s, op: 'subtract', color: '#ff5a6e' } : s)))}>∖ Subtract</button>
              <button className="btn sm" onClick={() => setSolids((p) => { const s = p.find((x) => x.id === sel)!; return [...p, { ...s, id: uid('bo'), x: s.x + 0.5 }]; })}>Duplicate</button>
              <button className="btn sm" onClick={() => { setSolids((p) => p.filter((s) => s.id !== sel)); setSel(null); }}>Delete</button>
            </div>
          </div>
        ) : (
          <p className="muted small">Click a solid to select. Del = delete, Ctrl+Z = undo, Esc = cancel line, Enter = close line.</p>
        )}
        <div className="section">
          <h4>Import</h4>
          <button
            className="btn sm"
            disabled={!selectedAsset?.silhouette.length}
            onClick={() => {
              const sh = selectedAsset!.silhouette;
              const outer = sh.reduce((a, b) => (b.outer.length > a.outer.length ? b : a)).outer;
              setSolids((p) => [...p, { id: uid('bo'), kind: 'poly', points: outer.map(([x, y]) => [x, -y] as Vec2), baseY: 0, height: 0.3, x: 0, z: 0, op: 'union', color: '#8fa3bf' }]);
            }}
          >
            Selected asset silhouette → footprint
          </button>
          <button
            className="btn sm"
            disabled={selectedAsset?.meshSpec.mode !== 'blockout'}
            onClick={() => {
              setSolids(() => selectedAsset!.meshSpec.blockout ?? []);
              setEditingId(selectedAsset!.id);
              setName(selectedAsset!.displayName);
              setCategory(selectedAsset!.category);
            }}
          >
            Edit selected blockout asset
          </button>
          <button className="btn sm" onClick={() => { setSolids(() => []); setEditingId(undefined); }}>New empty scene</button>
        </div>
        <div className="section">
          <h4>Save to Asset Vault</h4>
          <input className="input" value={name} onChange={(e) => setName(e.target.value)} />
          <select className="input" value={category} onChange={(e) => setCategory(e.target.value as Category)}>
            {CATEGORIES.map((c) => <option key={c}>{c}</option>)}
          </select>
          <select className="input" value={preset} onChange={(e) => setPreset(e.target.value as PbrPreset)}>
            {(Object.keys(PRESET_INFO) as PbrPreset[]).map((p) => <option key={p} value={p}>{PRESET_INFO[p].label}</option>)}
          </select>
          <button className="btn primary" disabled={busy || !solids.length} onClick={() => void save()}>
            {busy ? 'Compiling…' : editingId ? `Update ${editingId}` : 'Bake CSG → Staging asset'}
          </button>
        </div>
      </aside>
      <div className="forge-view">
        <div ref={ref} className="viewport" onPointerDownCapture={onDown} onPointerMoveCapture={onMove} onPointerUpCapture={onUp} onDoubleClick={() => linePts.length >= 3 && finishLine(linePts, drag.current?.planeY ?? 0)} onContextMenu={(e) => e.preventDefault()} />
        <div className="overlay-top muted small">
          {solids.length} solids · {solids.filter((s) => s.op === 'subtract').length} cutters · tool: <b>{tool}</b>
          {linePts.length > 0 && ` · line points: ${linePts.length}`}
        </div>
      </div>
    </div>
  );
}
