// Interactive Node Graph / Ontology Tree: Category → Asset → Tag wiring.
// Drop Concept Forge tags on asset nodes to wire them in.
import { useEffect, useMemo, useRef, useState } from 'react';
import { useStore } from '../store/store';
import { CATEGORIES } from '../types';
import { TAG_MIME } from './common';

interface N {
  id: string;
  kind: 'cat' | 'asset' | 'tag';
  label: string;
  color: string;
  x: number;
  y: number;
  vx: number;
  vy: number;
  fixed?: boolean;
  ref?: string;
  staging?: boolean;
}
interface E {
  a: string;
  b: string;
  kind: 'cat' | 'tag';
}

const CAT_COLORS = ['#ff7a59', '#f4a6d7', '#4fd1ff', '#7ee787', '#ffcf3f', '#9fb4ff', '#c58bff'];
const positions = new Map<string, { x: number; y: number }>();

export function OntologyGraph() {
  const assets = useStore((s) => s.assets);
  const tags = useStore((s) => s.tags);
  const selectedId = useStore((s) => s.selectedId);
  const select = useStore((s) => s.select);
  const setTab = useStore((s) => s.setTab);
  const addTagToAsset = useStore((s) => s.addTagToAsset);
  const toast = useStore((s) => s.toast);
  const [mode, setMode] = useState<'force' | 'tree'>('force');
  const [showUnused, setShowUnused] = useState(false);
  const [view, setView] = useState({ x: 0, y: 0, k: 1 });
  const [, tick] = useState(0);
  const [hoverDrop, setHoverDrop] = useState<string | null>(null);
  const svgRef = useRef<SVGSVGElement>(null);
  const drag = useRef<{ id?: string; pan?: boolean; sx: number; sy: number; ox: number; oy: number } | null>(null);
  const [size, setSize] = useState({ w: 800, h: 600 });
  useEffect(() => {
    const el = svgRef.current;
    if (!el) return;
    const ro = new ResizeObserver(() => setSize({ w: el.clientWidth, h: el.clientHeight }));
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  const { nodes, edges } = useMemo(() => {
    const nodes: N[] = [];
    const edges: E[] = [];
    const used = new Set(assets.flatMap((a) => a.tags));
    const pos = (id: string, dx: number, dy: number) => positions.get(id) ?? { x: dx + (Math.random() - 0.5) * 80, y: dy + (Math.random() - 0.5) * 80 };
    CATEGORIES.forEach((c, i) => {
      const a = (i / CATEGORIES.length) * Math.PI * 2;
      const p = pos(`cat:${c}`, Math.cos(a) * 260, Math.sin(a) * 260);
      nodes.push({ id: `cat:${c}`, kind: 'cat', label: c, color: CAT_COLORS[i], ...p, vx: 0, vy: 0 });
    });
    for (const a of assets) {
      const ci = CATEGORIES.indexOf(a.category);
      const cp = nodes[ci];
      const p = pos(`asset:${a.id}`, cp.x * 1.3, cp.y * 1.3);
      nodes.push({ id: `asset:${a.id}`, kind: 'asset', label: a.id, color: CAT_COLORS[ci], ...p, vx: 0, vy: 0, ref: a.id, staging: a.status !== 'Engine_Committed' });
      edges.push({ a: `cat:${a.category}`, b: `asset:${a.id}`, kind: 'cat' });
      for (const t of a.tags) edges.push({ a: `asset:${a.id}`, b: `tag:${t}`, kind: 'tag' });
    }
    for (const t of tags) {
      if (!used.has(t.uid) && !showUnused) continue;
      const p = pos(`tag:${t.uid}`, (Math.random() - 0.5) * 900, (Math.random() - 0.5) * 700);
      nodes.push({ id: `tag:${t.uid}`, kind: 'tag', label: t.key, color: t.color, ...p, vx: 0, vy: 0, ref: t.uid });
    }
    const ids = new Set(nodes.map((n) => n.id));
    return { nodes, edges: edges.filter((e) => ids.has(e.a) && ids.has(e.b)) };
  }, [assets, tags, showUnused]);

  // tree layout
  useEffect(() => {
    if (mode !== 'tree') return;
    const cats = nodes.filter((n) => n.kind === 'cat');
    const as = nodes.filter((n) => n.kind === 'asset');
    const ts = nodes.filter((n) => n.kind === 'tag');
    let y = -((as.length - 1) * 34) / 2;
    const assetY = new Map<string, number>();
    for (const c of cats) {
      const kids = as.filter((a) => edges.some((e) => e.a === c.id && e.b === a.id));
      const y0 = y;
      for (const k of kids) {
        k.x = 0;
        k.y = y;
        assetY.set(k.id, y);
        y += 34;
      }
      c.x = -340;
      c.y = kids.length ? (y0 + y - 34) / 2 : y;
      if (!kids.length) y += 20;
    }
    ts.sort((a, b) => a.color.localeCompare(b.color) || a.label.localeCompare(b.label));
    const tspan = Math.max(as.length * 34, ts.length * 22);
    ts.forEach((t, i) => {
      t.x = 380;
      t.y = -tspan / 2 + i * (tspan / Math.max(1, ts.length - 1 || 1));
    });
    nodes.forEach((n) => positions.set(n.id, { x: n.x, y: n.y }));
    tick((v) => v + 1);
  }, [mode, nodes, edges]);

  // force simulation
  useEffect(() => {
    if (mode !== 'force') return;
    let raf = 0;
    let iter = 0;
    const byId = new Map(nodes.map((n) => [n.id, n]));
    const step = () => {
      const alpha = Math.max(0.02, 1 - iter / 260);
      for (let i = 0; i < nodes.length; i++) {
        const a = nodes[i];
        for (let j = i + 1; j < nodes.length; j++) {
          const b = nodes[j];
          let dx = b.x - a.x;
          let dy = b.y - a.y;
          let d2 = dx * dx + dy * dy;
          if (d2 < 1) {
            dx = Math.random();
            dy = Math.random();
            d2 = 1;
          }
          if (d2 > 250000) continue;
          const f = (4200 / d2) * alpha;
          const d = Math.sqrt(d2);
          a.vx -= (dx / d) * f;
          a.vy -= (dy / d) * f;
          b.vx += (dx / d) * f;
          b.vy += (dy / d) * f;
        }
      }
      for (const e of edges) {
        const a = byId.get(e.a)!;
        const b = byId.get(e.b)!;
        const dx = b.x - a.x;
        const dy = b.y - a.y;
        const d = Math.sqrt(dx * dx + dy * dy) || 1;
        const rest = e.kind === 'cat' ? 110 : 150;
        const f = (d - rest) * 0.012 * alpha;
        a.vx += (dx / d) * f;
        a.vy += (dy / d) * f;
        b.vx -= (dx / d) * f;
        b.vy -= (dy / d) * f;
      }
      for (const n of nodes) {
        if (n.kind === 'cat') {
          n.vx -= n.x * 0.002 * alpha;
          n.vy -= n.y * 0.002 * alpha;
        } else {
          n.vx -= n.x * 0.0006 * alpha;
          n.vy -= n.y * 0.0006 * alpha;
        }
        if (n.fixed || drag.current?.id === n.id) {
          n.vx = n.vy = 0;
          continue;
        }
        n.vx *= 0.82;
        n.vy *= 0.82;
        n.x += Math.max(-30, Math.min(30, n.vx));
        n.y += Math.max(-30, Math.min(30, n.vy));
        positions.set(n.id, { x: n.x, y: n.y });
      }
      iter++;
      tick((v) => v + 1);
      if (iter < 320 || drag.current) raf = requestAnimationFrame(step);
    };
    raf = requestAnimationFrame(step);
    return () => cancelAnimationFrame(raf);
  }, [mode, nodes, edges]);

  const byId = new Map(nodes.map((n) => [n.id, n]));
  const sel = assets.find((a) => a.id === selectedId);
  const toWorld = (cx: number, cy: number) => {
    const r = svgRef.current!.getBoundingClientRect();
    return { x: (cx - r.left - r.width / 2 - view.x) / view.k, y: (cy - r.top - r.height / 2 - view.y) / view.k };
  };

  return (
    <div className="graph-wrap">
      <div className="toolbar">
        <div className="seg">
          <button className={`btn sm ${mode === 'force' ? 'active' : ''}`} onClick={() => setMode('force')}>Node Graph</button>
          <button className={`btn sm ${mode === 'tree' ? 'active' : ''}`} onClick={() => setMode('tree')}>Ontology Tree</button>
        </div>
        <label className="check"><input type="checkbox" checked={showUnused} onChange={(e) => setShowUnused(e.target.checked)} /> Show unused tags</label>
        <button className="btn sm" onClick={() => setView({ x: 0, y: 0, k: 1 })}>Reset view</button>
        <span className="muted small">{nodes.filter((n) => n.kind === 'asset').length} assets · {nodes.filter((n) => n.kind === 'tag').length} tags · {edges.length} links — drag tags from the Concept Forge onto asset nodes</span>
      </div>
      <svg
        ref={svgRef}
        className="graph"
        onWheel={(e) => {
          const k = Math.min(4, Math.max(0.2, view.k * Math.exp(-e.deltaY * 0.0015)));
          setView((v) => ({ ...v, k }));
        }}
        onPointerDown={(e) => {
          if ((e.target as Element).closest('.gnode')) return;
          drag.current = { pan: true, sx: e.clientX, sy: e.clientY, ox: view.x, oy: view.y };
          (e.target as Element).setPointerCapture(e.pointerId);
        }}
        onPointerMove={(e) => {
          const d = drag.current;
          if (!d) return;
          if (d.pan) setView((v) => ({ ...v, x: d.ox + e.clientX - d.sx, y: d.oy + e.clientY - d.sy }));
          else if (d.id) {
            const n = byId.get(d.id);
            if (!n) return;
            const p = toWorld(e.clientX, e.clientY);
            n.x = p.x;
            n.y = p.y;
            positions.set(n.id, { x: n.x, y: n.y });
            tick((v) => v + 1);
          }
        }}
        onPointerUp={() => (drag.current = null)}
      >
        <g transform={`translate(${size.w / 2 + view.x},${size.h / 2 + view.y}) scale(${view.k})`}>
          <g className="gviewport">
            {edges.map((e, i) => {
              const a = byId.get(e.a)!;
              const b = byId.get(e.b)!;
              const hl = sel && (e.a === `asset:${sel.id}` || e.b === `asset:${sel.id}`);
              return mode === 'tree' ? (
                <path key={i} d={`M${a.x},${a.y} C${(a.x + b.x) / 2},${a.y} ${(a.x + b.x) / 2},${b.y} ${b.x},${b.y}`} className={`gedge ${e.kind} ${hl ? 'hl' : ''}`} />
              ) : (
                <line key={i} x1={a.x} y1={a.y} x2={b.x} y2={b.y} className={`gedge ${e.kind} ${hl ? 'hl' : ''}`} />
              );
            })}
            {nodes.map((n) => {
              const isSel = n.kind === 'asset' && n.ref === selectedId;
              return (
                <g
                  key={n.id}
                  className={`gnode g-${n.kind} ${isSel ? 'sel' : ''} ${hoverDrop === n.id ? 'drop' : ''}`}
                  transform={`translate(${n.x},${n.y})`}
                  onPointerDown={(e) => {
                    e.stopPropagation();
                    drag.current = { id: n.id, sx: e.clientX, sy: e.clientY, ox: n.x, oy: n.y };
                    (e.currentTarget as Element).setPointerCapture(e.pointerId);
                  }}
                  onPointerUp={(e) => {
                    const d = drag.current;
                    if (d && Math.hypot(e.clientX - d.sx, e.clientY - d.sy) < 4 && n.kind === 'asset') select(n.ref!);
                  }}
                  onDoubleClick={() => {
                    if (n.kind === 'asset') {
                      select(n.ref!);
                      setTab('vault');
                    }
                  }}
                  onDragOver={(e) => {
                    if (n.kind === 'asset' && e.dataTransfer.types.includes(TAG_MIME)) {
                      e.preventDefault();
                      setHoverDrop(n.id);
                    }
                  }}
                  onDragLeave={() => setHoverDrop(null)}
                  onDrop={(e) => {
                    setHoverDrop(null);
                    const uid = e.dataTransfer.getData(TAG_MIME);
                    if (uid && n.kind === 'asset') {
                      addTagToAsset(n.ref!, uid);
                      toast(`Wired ${tags.find((t) => t.uid === uid)?.key} → ${n.ref}`, 'ok');
                    }
                  }}
                >
                  {n.kind === 'cat' && <circle r={26} fill={n.color} opacity={0.9} />}
                  {n.kind === 'asset' && <circle r={isSel ? 14 : 11} fill="#141821" stroke={n.color} strokeWidth={3} strokeDasharray={n.staging ? '4 3' : undefined} />}
                  {n.kind === 'tag' && <rect x={-6} y={-6} width={12} height={12} rx={3} fill={n.color} />}
                  <text className="glabel" x={n.kind === 'cat' ? 0 : 16} y={n.kind === 'cat' ? 44 : 4} textAnchor={n.kind === 'cat' ? 'middle' : 'start'}>
                    {n.label}
                  </text>
                </g>
              );
            })}
          </g>
        </g>
      </svg>
      {sel && (
        <div className="graph-info">
          <b>{sel.displayName}</b>
          <div className="muted small">{sel.id} · {sel.category} · {sel.status}</div>
          <div className="small">{sel.tags.length} tags wired</div>
          <button className="btn xs" onClick={() => setTab('vault')}>Open in Vault</button>
        </div>
      )}
    </div>
  );
}
