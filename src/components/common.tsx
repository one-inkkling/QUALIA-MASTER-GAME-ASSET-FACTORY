import { useEffect, useRef, useState, type ReactNode } from 'react';
import type { Asset, Status } from '../types';
import { useStore } from '../store/store';
import { buildAssetObject } from '../lib/geometry';
import { useViewport } from './viewport';

export function Slider(props: { label: string; value: number; min: number; max: number; step?: number; onChange: (v: number) => void; unit?: string; disabled?: boolean }) {
  const { label, value, min, max, step = 0.01, onChange, unit, disabled } = props;
  return (
    <label className="slider">
      <span className="slider-label">
        {label}
        <b>
          {Number.isInteger(step) ? value : value.toFixed(step < 0.01 ? 3 : 2)}
          {unit ?? ''}
        </b>
      </span>
      <input type="range" min={min} max={max} step={step} value={value} disabled={disabled} onChange={(e) => onChange(parseFloat(e.target.value))} />
    </label>
  );
}

export function Section(props: { title: string; children: ReactNode; right?: ReactNode; className?: string }) {
  return (
    <section className={`section ${props.className ?? ''}`}>
      <header className="section-head">
        <h3>{props.title}</h3>
        {props.right}
      </header>
      {props.children}
    </section>
  );
}

const STATUS_LABEL: Record<Status, string> = {
  Idea: 'Idea',
  In_Staging: 'Unverified Staging',
  '3D_Ready': '3D Ready',
  Engine_Committed: 'Engine Committed',
};

export function StatusBadge({ status }: { status: Status }) {
  return <span className={`status-badge st-${status}`}>{STATUS_LABEL[status]}</span>;
}

export function useDebounced<T>(value: T, ms: number): T {
  const [v, setV] = useState(value);
  useEffect(() => {
    const t = setTimeout(() => setV(value), ms);
    return () => clearTimeout(t);
  }, [value, ms]);
  return v;
}

/** Live 3D preview for one asset. */
export function AssetPreview3D({ asset, autoRotate = false, className = '', onTris }: { asset: Asset; autoRotate?: boolean; className?: string; onTris?: (n: number) => void }) {
  const { ref, vp } = useViewport({ autoRotate });
  const key = useDebounced(JSON.stringify([asset.meshSpec, asset.silhouette.length, asset.silhouette[0]?.outer.length, asset.pbr.preset, asset.pbr.seed, !!asset.pbr.maps, asset.pbr.maps?.albedo.length, asset.pbr.emissiveIntensity, asset.pbr.baseColor]), 120);
  const lastId = useRef<string>('');
  useEffect(() => {
    if (!vp) return;
    try {
      const built = buildAssetObject(asset);
      vp.setContent(built.object, lastId.current !== asset.id);
      lastId.current = asset.id;
      onTris?.(built.tris);
    } catch (e) {
      console.error(e);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [vp, key, asset.id]);
  return <div ref={ref} className={`viewport ${className}`} />;
}

export function EmptyState({ children }: { children: ReactNode }) {
  return <div className="empty">{children}</div>;
}

export function AssetPicker({ value, onChange, filter }: { value: string | null; onChange: (id: string) => void; filter?: (a: Asset) => boolean }) {
  const assets = useStore((s) => s.assets);
  const list = filter ? assets.filter(filter) : assets;
  return (
    <select className="input" value={value ?? ''} onChange={(e) => onChange(e.target.value)}>
      <option value="" disabled>
        — choose asset —
      </option>
      {list.map((a) => (
        <option key={a.id} value={a.id}>
          {a.displayName} · {a.category} · {a.status}
        </option>
      ))}
    </select>
  );
}

export function TagChip({ uid, onRemove, small }: { uid: string; onRemove?: () => void; small?: boolean }) {
  const tag = useStore((s) => s.tags.find((t) => t.uid === uid));
  if (!tag) return null;
  return (
    <span className={`chip ${small ? 'chip-sm' : ''}`} style={{ borderColor: tag.color, color: tag.color }} title={`${tag.group}: ${tag.description}`}>
      {tag.key}
      {onRemove && (
        <button className="chip-x" onClick={onRemove} aria-label={`remove ${tag.key}`}>
          ×
        </button>
      )}
    </span>
  );
}

export const TAG_MIME = 'application/x-qualia-tag';

/** Drop target that accepts Concept Forge tags. */
export function useTagDrop(assetId: string | null) {
  const addTagToAsset = useStore((s) => s.addTagToAsset);
  const [over, setOver] = useState(false);
  return {
    over,
    props: {
      onDragOver: (e: React.DragEvent) => {
        if (!assetId) return;
        if (e.dataTransfer.types.includes(TAG_MIME)) {
          e.preventDefault();
          e.dataTransfer.dropEffect = 'copy';
          setOver(true);
        }
      },
      onDragLeave: () => setOver(false),
      onDrop: (e: React.DragEvent) => {
        setOver(false);
        const uid = e.dataTransfer.getData(TAG_MIME);
        if (uid && assetId) {
          e.preventDefault();
          addTagToAsset(assetId, uid);
          const t = useStore.getState().tags.find((x) => x.uid === uid);
          useStore.getState().toast(`Wired ${t?.key} → ${assetId} (JSON updated)`, 'ok');
        }
      },
    },
  };
}
