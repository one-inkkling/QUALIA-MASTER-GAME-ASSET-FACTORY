// PureRef-style infinite reference board with a box-sheet auto-slicer.
import { useCallback, useEffect, useRef, useState } from 'react';
import { useStore } from '../store/store';
import { sliceReferenceSheet, type Slice } from '../lib/imageProcessing';
import { download, fileToDataUrl, loadImage, uid } from '../lib/util';
import { drawBlueprint3F, drawReferenceSheet, REFERENCE_SHEET_LABELS } from '../data/sampleArt';

interface BoardItem {
  id: string;
  src: string;
  img: HTMLImageElement;
  x: number;
  y: number;
  scale: number;
  slices?: Slice[];
  rasterScale?: number; // natural px per raster px
  labels: string;
  mode?: string;
}

// survives tab switches
const boardState: { items: BoardItem[]; view: { x: number; y: number; z: number } } = { items: [], view: { x: 40, y: 40, z: 0.6 } };

export function ReferenceBoard() {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const wrapRef = useRef<HTMLDivElement>(null);
  const [items, setItems] = useState<BoardItem[]>(boardState.items);
  const [sel, setSel] = useState<string | null>(boardState.items[0]?.id ?? null);
  const [busy, setBusy] = useState(false);
  const view = useRef(boardState.view);
  const drag = useRef<{ kind: 'pan' | 'item'; id?: string; sx: number; sy: number; ox: number; oy: number } | null>(null);
  const addInbox = useStore((s) => s.addInbox);
  const setTransferImage = useStore((s) => s.setTransferImage);
  const setTab = useStore((s) => s.setTab);
  const toast = useStore((s) => s.toast);
  const fileRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    boardState.items = items;
  }, [items]);

  const draw = useCallback(() => {
    const c = canvasRef.current;
    const wrap = wrapRef.current;
    if (!c || !wrap) return;
    const dpr = window.devicePixelRatio || 1;
    const W = wrap.clientWidth;
    const H = wrap.clientHeight;
    if (c.width !== W * dpr || c.height !== H * dpr) {
      c.width = W * dpr;
      c.height = H * dpr;
      c.style.width = `${W}px`;
      c.style.height = `${H}px`;
    }
    const ctx = c.getContext('2d')!;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.fillStyle = '#15181f';
    ctx.fillRect(0, 0, W, H);
    const v = view.current;
    // dotted grid
    ctx.fillStyle = '#262b36';
    const step = 40 * v.z;
    if (step > 6) for (let x = ((v.x % step) + step) % step; x < W; x += step) for (let y = ((v.y % step) + step) % step; y < H; y += step) ctx.fillRect(x, y, 1.5, 1.5);
    ctx.save();
    ctx.translate(v.x, v.y);
    ctx.scale(v.z, v.z);
    for (const it of items) {
      const w = it.img.naturalWidth * it.scale;
      const h = it.img.naturalHeight * it.scale;
      ctx.shadowColor = 'rgba(0,0,0,0.5)';
      ctx.shadowBlur = 20;
      ctx.drawImage(it.img, it.x, it.y, w, h);
      ctx.shadowBlur = 0;
      if (it.slices && it.rasterScale) {
        it.slices.forEach((s, i) => {
          const k = it.rasterScale! * it.scale;
          ctx.strokeStyle = '#ffcf3f';
          ctx.lineWidth = 3 / v.z;
          ctx.setLineDash([10 / v.z, 6 / v.z]);
          ctx.strokeRect(it.x + s.bbox.x * k, it.y + s.bbox.y * k, s.bbox.w * k, s.bbox.h * k);
          ctx.setLineDash([]);
          ctx.fillStyle = '#ffcf3f';
          ctx.font = `${Math.max(12, 16 / v.z)}px ui-monospace, monospace`;
          ctx.fillText(`#${i + 1}`, it.x + s.bbox.x * k + 4 / v.z, it.y + s.bbox.y * k + 18 / v.z);
        });
      }
      if (it.id === sel) {
        ctx.strokeStyle = '#4fd1ff';
        ctx.lineWidth = 2 / v.z;
        ctx.strokeRect(it.x - 3 / v.z, it.y - 3 / v.z, w + 6 / v.z, h + 6 / v.z);
      }
    }
    ctx.restore();
    if (!items.length) {
      ctx.fillStyle = '#6b7385';
      ctx.font = '15px system-ui';
      ctx.fillText('Drop / paste reference photos or hand-drawn box sheets here.  Wheel = zoom · Right/Middle-drag = pan', 24, 34);
    }
  }, [items, sel]);

  useEffect(() => {
    draw();
    const ro = new ResizeObserver(draw);
    if (wrapRef.current) ro.observe(wrapRef.current);
    return () => ro.disconnect();
  }, [draw]);

  const addImage = async (src: string, labels = '') => {
    const img = await loadImage(src);
    const v = view.current;
    const maxW = 900;
    const scale = Math.min(1, maxW / img.naturalWidth);
    const last = items[items.length - 1];
    const x = last ? last.x + last.img.naturalWidth * last.scale + 40 : (40 - v.x) / v.z;
    const y = last ? last.y : (40 - v.y) / v.z;
    const it: BoardItem = { id: uid('ref'), src, img, x, y, scale, labels };
    setItems((p) => [...p, it]);
    setSel(it.id);
  };

  const toWorld = (e: React.PointerEvent | React.WheelEvent) => {
    const r = canvasRef.current!.getBoundingClientRect();
    const v = view.current;
    return { x: (e.clientX - r.left - v.x) / v.z, y: (e.clientY - r.top - v.y) / v.z, sx: e.clientX - r.left, sy: e.clientY - r.top };
  };

  const selItem = items.find((i) => i.id === sel) ?? null;

  const slice = async () => {
    if (!selItem) return;
    setBusy(true);
    try {
      const res = await sliceReferenceSheet(selItem.src, { size: 1 });
      const rasterScale = selItem.img.naturalWidth / res.w;
      setItems((p) => p.map((i) => (i.id === selItem.id ? { ...i, slices: res.slices, rasterScale, mode: `${res.mode} · Otsu ${res.threshold}` } : i)));
      toast(`Detected ${res.slices.length} boxes (${res.mode}, Otsu T=${res.threshold})`, 'ok');
    } catch (e) {
      toast(`Slice failed: ${(e as Error).message}`, 'err');
    } finally {
      setBusy(false);
    }
  };

  const labelFor = (it: BoardItem, i: number) => it.labels.split(',').map((s) => s.trim())[i] || `Ref Slice ${i + 1}`;

  return (
    <div className="board-layout">
      <div className="toolbar">
        <button className="btn" onClick={() => fileRef.current?.click()}>
          + Add reference
        </button>
        <input
          ref={fileRef}
          type="file"
          accept="image/*"
          multiple
          hidden
          onChange={async (e) => {
            for (const f of Array.from(e.target.files ?? [])) await addImage(await fileToDataUrl(f));
          }}
        />
        <button className="btn" onClick={() => void addImage(drawReferenceSheet(), REFERENCE_SHEET_LABELS)}>
          + Sample box-sheet
        </button>
        <button className="btn" onClick={() => void addImage(drawBlueprint3F(), 'Floor 1, Floor 2, Floor 3')}>
          + Sample blueprint
        </button>
        <span className="sep" />
        <button className="btn primary" disabled={!selItem || busy} onClick={() => void slice()}>
          {busy ? 'Slicing…' : '✂ Auto-Slice selected'}
        </button>
        <button
          className="btn"
          disabled={!selItem?.slices?.length}
          onClick={() => {
            selItem!.slices!.forEach((s, i) => addInbox({ kind: 'image', text: labelFor(selItem!, i), image: s.cutout, hint: 'sketch' }));
            toast(`${selItem!.slices!.length} cutouts sent to Inbox`, 'ok');
          }}
        >
          ⇢ Send all slices to Inbox
        </button>
        <button
          className="btn"
          disabled={!selItem}
          onClick={() => {
            addInbox({ kind: 'image', text: selItem!.labels ? 'Reference sheet' : 'Reference image', image: selItem!.src, hint: 'auto', labels: selItem!.labels || undefined });
            toast('Whole sheet queued in Inbox', 'ok');
          }}
        >
          ⇢ Queue whole sheet
        </button>
        <span className="sep" />
        <label className="muted small">
          Scale
          <input
            type="range"
            min={0.05}
            max={2}
            step={0.01}
            value={selItem?.scale ?? 1}
            disabled={!selItem}
            onChange={(e) => {
              const v = parseFloat(e.target.value);
              setItems((p) => p.map((i) => (i.id === sel ? { ...i, scale: v } : i)));
            }}
          />
        </label>
        <button className="btn" disabled={!selItem} onClick={() => { setItems((p) => p.filter((i) => i.id !== sel)); setSel(null); }}>
          Delete
        </button>
      </div>
      {selItem && (
        <div className="row labels-row">
          <span className="muted small">Slice labels (reading order):</span>
          <input className="input grow" value={selItem.labels} onChange={(e) => setItems((p) => p.map((i) => (i.id === sel ? { ...i, labels: e.target.value } : i)))} placeholder="Eyes, Nose, Mouth, Hair, Armor Plate…" />
          {selItem.mode && <span className="muted small">{selItem.mode}</span>}
        </div>
      )}
      <div className="board-split">
        <div
          ref={wrapRef}
          className="board"
          onDragOver={(e) => e.preventDefault()}
          onDrop={async (e) => {
            e.preventDefault();
            for (const f of Array.from(e.dataTransfer.files)) if (f.type.startsWith('image/')) await addImage(await fileToDataUrl(f));
          }}
          onPaste={async (e) => {
            for (const f of Array.from(e.clipboardData.files)) if (f.type.startsWith('image/')) await addImage(await fileToDataUrl(f));
          }}
          tabIndex={0}
        >
          <canvas
            ref={canvasRef}
            onContextMenu={(e) => e.preventDefault()}
            onWheel={(e) => {
              const p = toWorld(e);
              const v = view.current;
              const nz = Math.min(6, Math.max(0.05, v.z * Math.exp(-e.deltaY * 0.0015)));
              v.x = p.sx - p.x * nz;
              v.y = p.sy - p.y * nz;
              v.z = nz;
              draw();
            }}
            onPointerDown={(e) => {
              (e.target as HTMLElement).setPointerCapture(e.pointerId);
              const p = toWorld(e);
              if (e.button === 1 || e.button === 2) {
                drag.current = { kind: 'pan', sx: e.clientX, sy: e.clientY, ox: view.current.x, oy: view.current.y };
                return;
              }
              const hit = [...items].reverse().find((i) => p.x >= i.x && p.y >= i.y && p.x <= i.x + i.img.naturalWidth * i.scale && p.y <= i.y + i.img.naturalHeight * i.scale);
              if (hit) {
                setSel(hit.id);
                drag.current = { kind: 'item', id: hit.id, sx: p.x, sy: p.y, ox: hit.x, oy: hit.y };
              } else drag.current = { kind: 'pan', sx: e.clientX, sy: e.clientY, ox: view.current.x, oy: view.current.y };
            }}
            onPointerMove={(e) => {
              const d = drag.current;
              if (!d) return;
              if (d.kind === 'pan') {
                view.current.x = d.ox + (e.clientX - d.sx);
                view.current.y = d.oy + (e.clientY - d.sy);
                draw();
              } else {
                const p = toWorld(e);
                setItems((prev) => prev.map((i) => (i.id === d.id ? { ...i, x: d.ox + (p.x - d.sx), y: d.oy + (p.y - d.sy) } : i)));
              }
            }}
            onPointerUp={() => (drag.current = null)}
          />
        </div>
        <aside className="slice-panel">
          <h4>Asset slots {selItem?.slices ? `(${selItem.slices.length})` : ''}</h4>
          {!selItem?.slices && <div className="empty small">Select a sheet and press ✂ Auto-Slice. Boxes are detected, cropped, and the white paper is stripped.</div>}
          <div className="slice-grid">
            {selItem?.slices?.map((s, i) => (
              <div key={i} className="slice-card">
                <div className="checker">
                  <img src={s.cutout} alt="" />
                </div>
                <div className="small">
                  <b>#{i + 1}</b> {labelFor(selItem, i)}
                </div>
                <div className="muted tiny">
                  {s.maskW}×{s.maskH}px · {s.shapes.length} outline(s) · {s.shapes.reduce((n, sh) => n + sh.holes.length, 0)} holes
                </div>
                <div className="row wrap">
                  <button className="btn xs" onClick={() => { addInbox({ kind: 'image', text: labelFor(selItem, i), image: s.cutout, hint: 'sketch' }); toast('Slice queued', 'ok'); }}>
                    Inbox
                  </button>
                  <button
                    className="btn xs"
                    onClick={() => {
                      setTransferImage(s.cutout);
                      setTab('forge');
                    }}
                  >
                    Extrude
                  </button>
                  <button className="btn xs" onClick={() => download(`slice_${i + 1}.png`, new Blob([Uint8Array.from(atob(s.cutout.split(',')[1]), (c) => c.charCodeAt(0))], { type: 'image/png' }))}>
                    PNG
                  </button>
                </div>
              </div>
            ))}
          </div>
        </aside>
      </div>
    </div>
  );
}
