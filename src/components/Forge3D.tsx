import { useEffect, useMemo, useRef, useState } from 'react';
import { useStore } from '../store/store';
import { compileInboxItemNow } from '../lib/pipeline';
import { exportAsset, type ExportFormat } from '../lib/exporters';
import { pushAssetToUnreal } from '../lib/actions';
import type { Asset, MeshMode, MeshSpec, ShapeDef } from '../types';
import { AssetPicker, AssetPreview3D, EmptyState, Section, Slider, StatusBadge } from './common';
import { BlockoutEditor } from './BlockoutEditor';

export function ShapePreview2D({ shapes, plans, size = 220 }: { shapes: ShapeDef[]; plans?: ShapeDef[][]; size?: number }) {
  const ref = useRef<HTMLCanvasElement>(null);
  useEffect(() => {
    const c = ref.current;
    if (!c) return;
    const ctx = c.getContext('2d')!;
    ctx.clearRect(0, 0, size, size);
    const all = plans?.length ? plans : [shapes];
    const pts = all.flat().flatMap((s) => s.outer);
    if (!pts.length) return;
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    for (const [x, y] of pts) {
      minX = Math.min(minX, x); maxX = Math.max(maxX, x); minY = Math.min(minY, y); maxY = Math.max(maxY, y);
    }
    const s = (size * 0.86) / Math.max(maxX - minX, maxY - minY, 1e-6);
    const ox = size / 2 - ((minX + maxX) / 2) * s;
    const oy = size / 2 + ((minY + maxY) / 2) * s;
    const colors = ['#4fd1ff', '#ffcf3f', '#ff5a6e', '#7ee787'];
    all.forEach((plan, fi) => {
      ctx.strokeStyle = colors[fi % colors.length];
      ctx.fillStyle = `${colors[fi % colors.length]}22`;
      ctx.lineWidth = 1.5;
      for (const sh of plan) {
        const p = new Path2D();
        for (const loop of [sh.outer, ...sh.holes]) {
          loop.forEach(([x, y], i) => (i ? p.lineTo(ox + x * s + fi * 3, oy - y * s - fi * 3) : p.moveTo(ox + x * s + fi * 3, oy - y * s - fi * 3)));
          p.closePath();
        }
        ctx.fill(p, 'evenodd');
        ctx.stroke(p);
      }
    });
  }, [shapes, plans, size]);
  return <canvas ref={ref} width={size} height={size} className="shape-preview" />;
}

export const EXPORTS: { fmt: ExportFormat; label: string }[] = [
  { fmt: 'glb', label: '.GLB' },
  { fmt: 'gltf', label: '.GLTF' },
  { fmt: 'obj', label: '.OBJ' },
  { fmt: 'stl', label: '.STL' },
  { fmt: 'json', label: 'OI .JSON' },
  { fmt: 'ue_csv', label: 'UE DataTable .CSV' },
  { fmt: 'ue_json', label: 'UE DataTable .JSON' },
  { fmt: 'zip', label: 'Bundle .ZIP' },
];

export function ExportBar({ asset }: { asset: Asset }) {
  const tags = useStore((s) => s.tags);
  const toast = useStore((s) => s.toast);
  const [busy, setBusy] = useState<string | null>(null);
  return (
    <div className="export-bar">
      {EXPORTS.map((e) => (
        <button
          key={e.fmt}
          className="btn sm"
          disabled={!!busy}
          onClick={async () => {
            setBusy(e.fmt);
            try {
              await exportAsset(asset, tags, e.fmt);
            } catch (err) {
              toast(`Export failed: ${(err as Error).message}`, 'err');
            } finally {
              setBusy(null);
            }
          }}
        >
          {busy === e.fmt ? '…' : e.label}
        </button>
      ))}
      <button
        className="btn sm ue"
        disabled={!!busy}
        onClick={async () => {
          setBusy('ue');
          await pushAssetToUnreal(asset.id).finally(() => setBusy(null));
        }}
      >
        {busy === 'ue' ? 'Pushing…' : '⇪ Push Asset to Unreal Engine'}
      </button>
    </div>
  );
}

function ExtruderTrack() {
  const selectedId = useStore((s) => s.selectedId);
  const assets = useStore((s) => s.assets);
  const select = useStore((s) => s.select);
  const updateAsset = useStore((s) => s.updateAsset);
  const transferImage = useStore((s) => s.transferImage);
  const setTransferImage = useStore((s) => s.setTransferImage);
  const addInbox = useStore((s) => s.addInbox);
  const toast = useStore((s) => s.toast);
  const [tris, setTris] = useState(0);
  const [busy, setBusy] = useState(false);
  const [name, setName] = useState('Forge Sketch');
  const asset = useMemo(() => assets.find((a) => a.id === selectedId) ?? assets.find((a) => a.status !== 'Idea') ?? null, [assets, selectedId]);

  const set = (patch: Partial<MeshSpec>) => {
    if (!asset) return;
    updateAsset(asset.id, (a) => ({ meshSpec: { ...a.meshSpec, ...patch }, status: a.status === 'Engine_Committed' ? 'In_Staging' : a.status }));
  };

  const compileTransfer = async (hint: 'sketch' | 'blueprint') => {
    if (!transferImage) return;
    setBusy(true);
    try {
      const id = addInbox({ kind: 'image', text: name, image: transferImage, hint });
      const ids = await compileInboxItemNow(id);
      if (ids[0]) {
        select(ids[0]);
        toast(`Extruded ${ids[0]} — tweak the sliders live`, 'ok');
      }
      setTransferImage(null);
    } finally {
      setBusy(false);
    }
  };

  const sp = asset?.meshSpec;
  const isPlan = sp?.mode === 'floorplan';
  return (
    <div className="forge-layout">
      <aside className="tool-panel wide">
        {transferImage && (
          <Section title="Incoming 2D drawing">
            <div className="checker small-img">
              <img src={transferImage} alt="" />
            </div>
            <input className="input" value={name} onChange={(e) => setName(e.target.value)} />
            <div className="row wrap">
              <button className="btn primary" disabled={busy} onClick={() => void compileTransfer('sketch')}>
                {busy ? 'Compiling…' : 'Extrude silhouette'}
              </button>
              <button className="btn" disabled={busy} onClick={() => void compileTransfer('blueprint')}>
                As floorplan
              </button>
              <button className="btn" onClick={() => setTransferImage(null)}>
                Discard
              </button>
            </div>
          </Section>
        )}
        <Section title="Track 1 · Silhouette & Floorplan Extruder">
          <AssetPicker value={asset?.id ?? null} onChange={select} filter={(a) => a.meshSpec.mode !== 'blockout'} />
          {asset && sp ? (
            <>
              <div className="row between">
                <StatusBadge status={asset.status} />
                <span className="muted small">{tris.toLocaleString()} tris</span>
              </div>
              <ShapePreview2D shapes={asset.silhouette} plans={isPlan ? sp.floorPlans : undefined} />
              <label className="field">
                Mesh mode
                <select className="input" value={sp.mode} onChange={(e) => set({ mode: e.target.value as MeshMode })}>
                  <option value="extrude">Extrude silhouette</option>
                  <option value="floorplan">Floorplan walls (Z-stack)</option>
                  <option value="lathe" disabled={!sp.profile}>Lathe (round prop)</option>
                  <option value="material_ball">Material ball</option>
                </select>
              </label>
              {!isPlan && sp.mode === 'extrude' && (
                <>
                  <Slider label="Extrusion depth" value={sp.depth} min={0.002} max={1.5} step={0.001} unit=" m" onChange={(v) => set({ depth: v })} />
                  <Slider label="Bevel / chamfer" value={sp.bevelSize} min={0} max={0.1} step={0.001} unit=" m" onChange={(v) => set({ bevelSize: v })} />
                  <Slider label="Bevel profile segments" value={sp.bevelSegments} min={1} max={8} step={1} onChange={(v) => set({ bevelSegments: v })} />
                  <Slider label="Organic inflation" value={sp.inflation} min={0} max={1.5} step={0.01} onChange={(v) => set({ inflation: v })} />
                </>
              )}
              {(isPlan || sp.mode === 'extrude') && (
                <>
                  <Slider label="Multi-floor Z-stacking (floors)" value={sp.floors} min={1} max={10} step={1} onChange={(v) => set({ floors: v })} />
                  <Slider label={isPlan ? 'Floor height' : 'Stack step (0 = auto)'} value={sp.floorHeight} min={0} max={8} step={0.05} unit=" m" onChange={(v) => set({ floorHeight: v })} />
                </>
              )}
              {isPlan && <Slider label="Slab thickness" value={sp.slabThickness} min={0.05} max={1} step={0.01} unit=" m" onChange={(v) => set({ slabThickness: v })} />}
              {isPlan && (
                <label className="check">
                  <input type="checkbox" checked={!!sp.roof} onChange={(e) => set({ roof: e.target.checked })} /> Roof slab (off = cutaway)
                </label>
              )}
              {isPlan && sp.floorPlans && (
                <div className="muted small">
                  {sp.floorPlans.length} traced plan(s): {sp.floorPlans.map((p, i) => `F${i + 1}: ${p.length} wall loops`).join(' · ')}
                  {sp.floors > sp.floorPlans.length && ' · upper floors repeat the last plan'}
                </div>
              )}
            </>
          ) : (
            <EmptyState>Select an asset, or send a sketch here from the Concept Studio.</EmptyState>
          )}
        </Section>
      </aside>
      <div className="forge-view">
        {asset ? <AssetPreview3D asset={asset} onTris={setTris} /> : <EmptyState>No asset selected.</EmptyState>}
        {asset && (
          <div className="overlay-bottom">
            <ExportBar asset={asset} />
          </div>
        )}
      </div>
    </div>
  );
}

export function Forge3D() {
  const [track, setTrack] = useState<'extrude' | 'blockout'>('extrude');
  return (
    <div className="forge">
      <div className="subtabs">
        <button className={`subtab ${track === 'extrude' ? 'active' : ''}`} onClick={() => setTrack('extrude')}>
          Track 1 — 2D Silhouette &amp; Floorplan Extruder
        </button>
        <button className={`subtab ${track === 'blockout' ? 'active' : ''}`} onClick={() => setTrack('blockout')}>
          Track 2 — Push/Pull Blockout + CSG
        </button>
      </div>
      {track === 'extrude' ? <ExtruderTrack /> : <BlockoutEditor />}
    </div>
  );
}
