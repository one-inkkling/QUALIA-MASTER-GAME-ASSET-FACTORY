// Fast concept drawing canvas: pressure, layers, symmetry guides, QuickShape
// (hold still at the end of a stroke to snap to line / circle / rectangle).
import { useCallback, useEffect, useRef, useState } from 'react';
import { useStore } from '../store/store';
import { download, uid } from '../lib/util';

const SIZE = 1024;

interface Layer {
  id: string;
  name: string;
  canvas: HTMLCanvasElement;
  visible: boolean;
  opacity: number;
}

type Tool = 'brush' | 'eraser' | 'fill';
type Sym = 'none' | 'vertical' | 'horizontal' | 'quad' | 'radial';

function newLayer(name: string): Layer {
  const c = document.createElement('canvas');
  c.width = SIZE;
  c.height = SIZE;
  return { id: uid('layer'), name, canvas: c, visible: true, opacity: 1 };
}

// module-level so work survives tab switches
const sketchState: { layers: Layer[]; active: number } = { layers: [], active: 0 };

type Pt = { x: number; y: number; p: number };

function recognize(pts: Pt[]): { kind: 'line' | 'circle' | 'ellipse' | 'rect' | 'none'; data: number[] } {
  if (pts.length < 6) return { kind: 'none', data: [] };
  const a = pts[0];
  const b = pts[pts.length - 1];
  let minX = Infinity,
    minY = Infinity,
    maxX = -Infinity,
    maxY = -Infinity,
    len = 0;
  for (let i = 0; i < pts.length; i++) {
    const p = pts[i];
    minX = Math.min(minX, p.x);
    maxX = Math.max(maxX, p.x);
    minY = Math.min(minY, p.y);
    maxY = Math.max(maxY, p.y);
    if (i) len += Math.hypot(p.x - pts[i - 1].x, p.y - pts[i - 1].y);
  }
  const diag = Math.hypot(maxX - minX, maxY - minY);
  const closed = Math.hypot(a.x - b.x, a.y - b.y) < Math.max(25, diag * 0.22);
  if (!closed) {
    // straightness: chord / path length
    const chord = Math.hypot(b.x - a.x, b.y - a.y);
    if (chord / len > 0.85) return { kind: 'line', data: [a.x, a.y, b.x, b.y] };
    return { kind: 'none', data: [] };
  }
  const cx = (minX + maxX) / 2;
  const cy = (minY + maxY) / 2;
  const rx = (maxX - minX) / 2;
  const ry = (maxY - minY) / 2;
  // ellipse residual
  let eErr = 0;
  for (const p of pts) {
    const d = Math.hypot((p.x - cx) / (rx || 1), (p.y - cy) / (ry || 1));
    eErr += Math.abs(d - 1);
  }
  eErr /= pts.length;
  // rectangle residual: distance to nearest bbox edge relative to size
  let rErr = 0;
  for (const p of pts) {
    const d = Math.min(Math.abs(p.x - minX), Math.abs(p.x - maxX), Math.abs(p.y - minY), Math.abs(p.y - maxY));
    rErr += d / (Math.min(rx, ry) || 1);
  }
  rErr /= pts.length;
  if (rErr < eErr * 0.9 && rErr < 0.18) return { kind: 'rect', data: [minX, minY, maxX, maxY] };
  if (eErr < 0.16) {
    if (Math.abs(rx - ry) / Math.max(rx, ry) < 0.18) {
      const r = (rx + ry) / 2;
      return { kind: 'circle', data: [cx, cy, r] };
    }
    return { kind: 'ellipse', data: [cx, cy, rx, ry] };
  }
  return { kind: 'none', data: [] };
}

export function SketchCanvas() {
  const viewRef = useRef<HTMLCanvasElement>(null);
  const [layers, setLayers] = useState<Layer[]>(() => {
    if (!sketchState.layers.length) {
      const bg = newLayer('Paper');
      const ctx = bg.canvas.getContext('2d', { willReadFrequently: true })!;
      ctx.fillStyle = '#ffffff';
      ctx.fillRect(0, 0, SIZE, SIZE);
      sketchState.layers = [bg, newLayer('Ink 1')];
      sketchState.active = 1;
    }
    return sketchState.layers;
  });
  const [active, setActive] = useState(sketchState.active);
  const [tool, setTool] = useState<Tool>('brush');
  const [color, setColor] = useState('#111111');
  const [size, setSize] = useState(14);
  const [pressure, setPressure] = useState(true);
  const [sym, setSym] = useState<Sym>('vertical');
  const [radialN, setRadialN] = useState(6);
  const [quickShape, setQuickShape] = useState(true);
  const [qsMsg, setQsMsg] = useState('');
  const [, force] = useState(0);
  const undo = useRef<{ layer: string; data: ImageData }[]>([]);
  const redo = useRef<{ layer: string; data: ImageData }[]>([]);
  const stroke = useRef<{ pts: Pt[]; snapshot: ImageData; holdTimer: number; lastMove: number; snapped: boolean } | null>(null);
  const addInbox = useStore((s) => s.addInbox);
  const setTransferImage = useStore((s) => s.setTransferImage);
  const setTab = useStore((s) => s.setTab);
  const toast = useStore((s) => s.toast);
  const assets = useStore((s) => s.assets);

  useEffect(() => {
    sketchState.layers = layers;
    sketchState.active = active;
  }, [layers, active]);

  const composite = useCallback(
    (withGuides = true) => {
      const v = viewRef.current;
      if (!v) return;
      const ctx = v.getContext('2d')!;
      ctx.clearRect(0, 0, SIZE, SIZE);
      for (const l of layers) {
        if (!l.visible) continue;
        ctx.globalAlpha = l.opacity;
        ctx.drawImage(l.canvas, 0, 0);
      }
      ctx.globalAlpha = 1;
      if (withGuides && sym !== 'none') {
        ctx.save();
        ctx.strokeStyle = 'rgba(79,209,255,0.55)';
        ctx.setLineDash([8, 8]);
        ctx.lineWidth = 1.5;
        const c = SIZE / 2;
        ctx.beginPath();
        if (sym === 'vertical' || sym === 'quad') {
          ctx.moveTo(c, 0);
          ctx.lineTo(c, SIZE);
        }
        if (sym === 'horizontal' || sym === 'quad') {
          ctx.moveTo(0, c);
          ctx.lineTo(SIZE, c);
        }
        if (sym === 'radial')
          for (let i = 0; i < radialN; i++) {
            const a = (i / radialN) * Math.PI * 2;
            ctx.moveTo(c, c);
            ctx.lineTo(c + Math.cos(a) * SIZE, c + Math.sin(a) * SIZE);
          }
        ctx.stroke();
        ctx.restore();
      }
    },
    [layers, sym, radialN],
  );

  useEffect(() => composite(), [composite]);

  const layer = layers[active] ?? layers[layers.length - 1];

  /** All symmetric transforms of a point. */
  const mirrors = useCallback(
    (x: number, y: number): [number, number][] => {
      const c = SIZE / 2;
      switch (sym) {
        case 'vertical':
          return [[x, y], [SIZE - x, y]];
        case 'horizontal':
          return [[x, y], [x, SIZE - y]];
        case 'quad':
          return [[x, y], [SIZE - x, y], [x, SIZE - y], [SIZE - x, SIZE - y]];
        case 'radial': {
          const out: [number, number][] = [];
          for (let i = 0; i < radialN; i++) {
            const a = (i / radialN) * Math.PI * 2;
            const dx = x - c;
            const dy = y - c;
            out.push([c + dx * Math.cos(a) - dy * Math.sin(a), c + dx * Math.sin(a) + dy * Math.cos(a)]);
          }
          return out;
        }
        default:
          return [[x, y]];
      }
    },
    [sym, radialN],
  );

  const ctxFor = (l: Layer) => {
    const ctx = l.canvas.getContext('2d', { willReadFrequently: true })!;
    ctx.lineCap = 'round';
    ctx.lineJoin = 'round';
    ctx.globalCompositeOperation = tool === 'eraser' ? 'destination-out' : 'source-over';
    ctx.strokeStyle = color;
    ctx.fillStyle = color;
    return ctx;
  };

  const seg = (a: Pt, b: Pt) => {
    const ctx = ctxFor(layer);
    const w = size * (pressure ? 0.15 + b.p * 1.1 : 1);
    ctx.lineWidth = w;
    const ma = mirrors(a.x, a.y);
    const mb = mirrors(b.x, b.y);
    ctx.beginPath();
    for (let i = 0; i < ma.length; i++) {
      ctx.moveTo(ma[i][0], ma[i][1]);
      ctx.lineTo(mb[i][0], mb[i][1]);
    }
    ctx.stroke();
  };

  const drawShape = (kind: string, d: number[]) => {
    const ctx = ctxFor(layer);
    ctx.lineWidth = size;
    const paths: Path2D[] = [];
    const xform = (pts: [number, number][]) => {
      // apply symmetry to a polyline
      const sets = pts.map(([x, y]) => mirrors(x, y));
      for (let k = 0; k < sets[0].length; k++) {
        const p = new Path2D();
        sets.forEach((s, i) => (i ? p.lineTo(s[k][0], s[k][1]) : p.moveTo(s[k][0], s[k][1])));
        paths.push(p);
      }
    };
    if (kind === 'line') xform([[d[0], d[1]], [d[2], d[3]]]);
    if (kind === 'rect') xform([[d[0], d[1]], [d[2], d[1]], [d[2], d[3]], [d[0], d[3]], [d[0], d[1]]]);
    if (kind === 'circle' || kind === 'ellipse') {
      const rx = d[2];
      const ry = kind === 'circle' ? d[2] : d[3];
      const pts: [number, number][] = [];
      for (let i = 0; i <= 64; i++) pts.push([d[0] + Math.cos((i / 64) * Math.PI * 2) * rx, d[1] + Math.sin((i / 64) * Math.PI * 2) * ry]);
      xform(pts);
    }
    for (const p of paths) ctx.stroke(p);
  };

  const pos = (e: React.PointerEvent): Pt => {
    const r = viewRef.current!.getBoundingClientRect();
    const p = e.pointerType === 'mouse' ? 0.6 : e.pressure || 0.5;
    return { x: ((e.clientX - r.left) / r.width) * SIZE, y: ((e.clientY - r.top) / r.height) * SIZE, p };
  };

  const pushUndo = () => {
    const ctx = layer.canvas.getContext('2d', { willReadFrequently: true })!;
    undo.current.push({ layer: layer.id, data: ctx.getImageData(0, 0, SIZE, SIZE) });
    if (undo.current.length > 30) undo.current.shift();
    redo.current = [];
  };

  const floodFill = (x: number, y: number) => {
    // fill based on the visible composite so you can fill outlines drawn on any layer
    const comp = document.createElement('canvas');
    comp.width = SIZE;
    comp.height = SIZE;
    const cctx = comp.getContext('2d', { willReadFrequently: true })!;
    for (const l of layers) if (l.visible) cctx.drawImage(l.canvas, 0, 0);
    const src = cctx.getImageData(0, 0, SIZE, SIZE).data;
    const ix = Math.floor(x);
    const iy = Math.floor(y);
    const i0 = (iy * SIZE + ix) * 4;
    const tr = src[i0], tg = src[i0 + 1], tb = src[i0 + 2], ta = src[i0 + 3];
    const tol = 48;
    const match = (i: number) => Math.abs(src[i] - tr) + Math.abs(src[i + 1] - tg) + Math.abs(src[i + 2] - tb) + Math.abs(src[i + 3] - ta) < tol;
    const ctx = layer.canvas.getContext('2d', { willReadFrequently: true })!;
    const out = ctx.getImageData(0, 0, SIZE, SIZE);
    const hex = color.replace('#', '');
    const cr = parseInt(hex.slice(0, 2), 16), cg = parseInt(hex.slice(2, 4), 16), cb = parseInt(hex.slice(4, 6), 16);
    const seen = new Uint8Array(SIZE * SIZE);
    const stack = [iy * SIZE + ix];
    while (stack.length) {
      const p = stack.pop()!;
      if (seen[p]) continue;
      seen[p] = 1;
      if (!match(p * 4)) continue;
      out.data[p * 4] = cr;
      out.data[p * 4 + 1] = cg;
      out.data[p * 4 + 2] = cb;
      out.data[p * 4 + 3] = 255;
      const px = p % SIZE;
      if (px > 0) stack.push(p - 1);
      if (px < SIZE - 1) stack.push(p + 1);
      if (p >= SIZE) stack.push(p - SIZE);
      if (p < SIZE * (SIZE - 1)) stack.push(p + SIZE);
    }
    ctx.putImageData(out, 0, 0);
  };

  const onDown = (e: React.PointerEvent) => {
    (e.target as HTMLElement).setPointerCapture(e.pointerId);
    pushUndo();
    const p = pos(e);
    if (tool === 'fill') {
      floodFill(p.x, p.y);
      composite();
      return;
    }
    const ctx = layer.canvas.getContext('2d', { willReadFrequently: true })!;
    stroke.current = { pts: [p], snapshot: ctx.getImageData(0, 0, SIZE, SIZE), holdTimer: 0, lastMove: performance.now(), snapped: false };
    seg(p, p);
    composite();
  };

  const trySnap = () => {
    const s = stroke.current;
    if (!s || s.snapped || !quickShape || tool !== 'brush') return;
    const r = recognize(s.pts);
    if (r.kind === 'none') return;
    const ctx = layer.canvas.getContext('2d', { willReadFrequently: true })!;
    ctx.putImageData(s.snapshot, 0, 0);
    drawShape(r.kind, r.data);
    s.snapped = true;
    setQsMsg(`QuickShape → ${r.kind}`);
    setTimeout(() => setQsMsg(''), 1400);
    composite();
  };

  const onMove = (e: React.PointerEvent) => {
    const s = stroke.current;
    if (!s || s.snapped) return;
    const p = pos(e);
    const last = s.pts[s.pts.length - 1];
    if (Math.hypot(p.x - last.x, p.y - last.y) < 1.5) return;
    s.pts.push(p);
    seg(last, p);
    composite();
    clearTimeout(s.holdTimer);
    s.holdTimer = window.setTimeout(trySnap, 550);
  };

  const onUp = () => {
    if (stroke.current) clearTimeout(stroke.current.holdTimer);
    stroke.current = null;
  };

  const doUndo = () => {
    const u = undo.current.pop();
    if (!u) return;
    const l = layers.find((x) => x.id === u.layer);
    if (!l) return;
    const ctx = l.canvas.getContext('2d', { willReadFrequently: true })!;
    redo.current.push({ layer: l.id, data: ctx.getImageData(0, 0, SIZE, SIZE) });
    ctx.putImageData(u.data, 0, 0);
    composite();
  };
  const doRedo = () => {
    const u = redo.current.pop();
    if (!u) return;
    const l = layers.find((x) => x.id === u.layer);
    if (!l) return;
    const ctx = l.canvas.getContext('2d', { willReadFrequently: true })!;
    undo.current.push({ layer: l.id, data: ctx.getImageData(0, 0, SIZE, SIZE) });
    ctx.putImageData(u.data, 0, 0);
    composite();
  };

  useEffect(() => {
    const k = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'z') {
        e.preventDefault();
        if (e.shiftKey) doRedo();
        else doUndo();
      }
    };
    window.addEventListener('keydown', k);
    return () => window.removeEventListener('keydown', k);
  });

  const exportPng = (): string => {
    const c = document.createElement('canvas');
    c.width = SIZE;
    c.height = SIZE;
    const ctx = c.getContext('2d', { willReadFrequently: true })!;
    ctx.fillStyle = '#fff';
    ctx.fillRect(0, 0, SIZE, SIZE);
    for (const l of layers) if (l.visible) {
      ctx.globalAlpha = l.opacity;
      ctx.drawImage(l.canvas, 0, 0);
    }
    return c.toDataURL('image/png');
  };

  const loadAsset = async (id: string) => {
    const a = assets.find((x) => x.id === id);
    if (!a?.conceptImage) return;
    const img = new Image();
    img.src = a.conceptImage;
    await img.decode();
    const l = newLayer(`Ref: ${a.id}`);
    const ctx = l.canvas.getContext('2d', { willReadFrequently: true })!;
    const s = Math.min(SIZE / img.width, SIZE / img.height) * 0.9;
    ctx.globalAlpha = 0.5;
    ctx.drawImage(img, (SIZE - img.width * s) / 2, (SIZE - img.height * s) / 2, img.width * s, img.height * s);
    setLayers((p) => [...p.slice(0, 1), l, ...p.slice(1)]);
    setActive(layers.length);
  };

  return (
    <div className="sketch-layout">
      <aside className="tool-panel">
        <h4>Tools</h4>
        <div className="seg">
          {(['brush', 'eraser', 'fill'] as Tool[]).map((t) => (
            <button key={t} className={`btn sm ${tool === t ? 'active' : ''}`} onClick={() => setTool(t)}>
              {t === 'brush' ? '✎ Brush' : t === 'eraser' ? '⌫ Eraser' : '▧ Fill'}
            </button>
          ))}
        </div>
        <label className="slider">
          <span className="slider-label">
            Size <b>{size}px</b>
          </span>
          <input type="range" min={1} max={120} value={size} onChange={(e) => setSize(+e.target.value)} />
        </label>
        <div className="row">
          <input type="color" value={color} onChange={(e) => setColor(e.target.value)} />
          {['#111111', '#ffffff', '#c0392b', '#2b6cb0', '#7a4a2c'].map((c) => (
            <button key={c} className="swatch" style={{ background: c }} onClick={() => setColor(c)} aria-label={c} />
          ))}
        </div>
        <label className="check">
          <input type="checkbox" checked={pressure} onChange={(e) => setPressure(e.target.checked)} /> Pen pressure
        </label>
        <label className="check">
          <input type="checkbox" checked={quickShape} onChange={(e) => setQuickShape(e.target.checked)} /> QuickShape (hold to snap)
        </label>
        <h4>Symmetry</h4>
        <select className="input" value={sym} onChange={(e) => setSym(e.target.value as Sym)}>
          <option value="none">None</option>
          <option value="vertical">Vertical mirror</option>
          <option value="horizontal">Horizontal mirror</option>
          <option value="quad">Quad (4-way)</option>
          <option value="radial">Radial</option>
        </select>
        {sym === 'radial' && (
          <label className="slider">
            <span className="slider-label">
              Segments <b>{radialN}</b>
            </span>
            <input type="range" min={2} max={16} value={radialN} onChange={(e) => setRadialN(+e.target.value)} />
          </label>
        )}
        <div className="row">
          <button className="btn sm" onClick={doUndo}>↶ Undo</button>
          <button className="btn sm" onClick={doRedo}>↷ Redo</button>
          <button
            className="btn sm"
            onClick={() => {
              pushUndo();
              layer.canvas.getContext('2d', { willReadFrequently: true })!.clearRect(0, 0, SIZE, SIZE);
              if (active === 0) {
                const c = layer.canvas.getContext('2d', { willReadFrequently: true })!;
                c.fillStyle = '#fff';
                c.fillRect(0, 0, SIZE, SIZE);
              }
              composite();
            }}
          >
            Clear layer
          </button>
        </div>
        <h4>Layers</h4>
        <div className="layers">
          {[...layers].map((l, i) => ({ l, i })).reverse().map(({ l, i }) => (
            <div key={l.id} className={`layer ${i === active ? 'active' : ''}`} onClick={() => setActive(i)}>
              <input type="checkbox" checked={l.visible} onChange={(e) => { l.visible = e.target.checked; force((x) => x + 1); composite(); }} onClick={(e) => e.stopPropagation()} />
              <input className="input ghost" value={l.name} onChange={(e) => { l.name = e.target.value; force((x) => x + 1); }} />
              <input type="range" min={0} max={1} step={0.05} value={l.opacity} title="opacity" onChange={(e) => { l.opacity = +e.target.value; force((x) => x + 1); composite(); }} />
            </div>
          ))}
        </div>
        <div className="row">
          <button className="btn sm" onClick={() => { setLayers((p) => [...p, newLayer(`Ink ${p.length}`)]); setActive(layers.length); }}>+ Layer</button>
          <button className="btn sm" disabled={layers.length <= 1 || active === 0} onClick={() => { setLayers((p) => p.filter((_, i) => i !== active)); setActive(Math.max(0, active - 1)); }}>− Layer</button>
        </div>
        <h4>Modify existing concept</h4>
        <select className="input" value="" onChange={(e) => void loadAsset(e.target.value)}>
          <option value="">Load asset concept as tracing layer…</option>
          {assets.filter((a) => a.conceptImage).map((a) => (
            <option key={a.id} value={a.id}>{a.id}</option>
          ))}
        </select>
      </aside>
      <div className="sketch-stage">
        <canvas ref={viewRef} width={SIZE} height={SIZE} className="sketch-canvas" onPointerDown={onDown} onPointerMove={onMove} onPointerUp={onUp} onPointerCancel={onUp} style={{ touchAction: 'none' }} />
        {qsMsg && <div className="qs-msg">{qsMsg}</div>}
      </div>
      <aside className="tool-panel">
        <h4>Send sketch</h4>
        <button className="btn primary" onClick={() => { addInbox({ kind: 'image', text: 'Canvas sketch', image: exportPng(), hint: 'sketch' }); toast('Sketch queued in Inbox — press ⚡ WORK', 'ok'); }}>⇢ Queue in Inbox</button>
        <button className="btn" onClick={() => { setTransferImage(exportPng()); setTab('forge'); }}>⇢ Live-extrude in 3D Forge</button>
        <button className="btn" onClick={() => { addInbox({ kind: 'image', text: 'Canvas floorplan', image: exportPng(), hint: 'blueprint' }); toast('Floorplan queued', 'ok'); }}>⇢ Queue as floorplan</button>
        <button className="btn" onClick={() => download('qualia_sketch.png', new Blob([Uint8Array.from(atob(exportPng().split(',')[1]), (c) => c.charCodeAt(0))], { type: 'image/png' }))}>⬇ Download PNG</button>
        <p className="muted small">
          Tip: draw solid-filled silhouettes for clean extrusions. Enclosed white areas in filled shapes become holes (windows, rivets); line-art outlines are filled solid. Hold the pen still at the end of a stroke for QuickShape.
        </p>
      </aside>
    </div>
  );
}
