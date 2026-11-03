// Track 3 — "Thread-Weaver" apparel & PBR texture generator with 7-stage
// destructible clothing durability preview.
import { useEffect, useMemo, useRef, useState } from 'react';
import * as THREE from 'three';
import { zipSync } from 'fflate';
import { useStore } from '../store/store';
import { canvasesToMaps, DURABILITY_LABELS, fieldFromImage, fieldToCanvases, PRESET_INFO, proceduralField, tearMask, type PbrCanvases } from '../lib/pbr';
import { buildAssetGeometry } from '../lib/geometry';
import { durabilityStages } from '../lib/syntax';
import { dataUrlToBytes, download, fileToDataUrl } from '../lib/util';
import type { PbrPreset, PbrSpec, Vec2 } from '../types';
import { AssetPicker, Section, Slider, useDebounced } from './common';
import { useViewport } from './viewport';

type Target = 'mannequin' | 'asset' | 'sphere';

function mannequin(): { body: THREE.Group; garment: THREE.BufferGeometry } {
  const g = new THREE.Group();
  const skin = new THREE.MeshStandardMaterial({ color: 0x9aa3b2, roughness: 0.55, metalness: 0.05 });
  const torsoProfile: Vec2[] = [[0, 0.85], [0.16, 0.86], [0.17, 0.95], [0.14, 1.1], [0.12, 1.15], [0.15, 1.28], [0.17, 1.38], [0.16, 1.44], [0.08, 1.5], [0.06, 1.56], [0, 1.57]];
  const torso = new THREE.Mesh(new THREE.LatheGeometry(torsoProfile.map(([x, y]) => new THREE.Vector2(x, y)), 48), skin);
  torso.scale.set(1, 1, 0.72);
  const head = new THREE.Mesh(new THREE.SphereGeometry(0.11, 32, 24), skin);
  head.position.set(0, 1.68, 0);
  head.scale.set(0.9, 1.1, 0.95);
  const legL = new THREE.Mesh(new THREE.CapsuleGeometry(0.065, 0.72, 8, 16), skin);
  legL.position.set(-0.085, 0.44, 0);
  const legR = legL.clone();
  legR.position.x = 0.085;
  const armL = new THREE.Mesh(new THREE.CapsuleGeometry(0.04, 0.55, 8, 16), skin);
  armL.position.set(-0.23, 1.15, 0);
  armL.rotation.z = 0.18;
  const armR = armL.clone();
  armR.position.x = 0.23;
  armR.rotation.z = -0.18;
  const stand = new THREE.Mesh(new THREE.CylinderGeometry(0.18, 0.22, 0.04, 32), new THREE.MeshStandardMaterial({ color: 0x222831, metalness: 0.6, roughness: 0.3 }));
  stand.position.y = 0.02;
  g.add(torso, head, legL, legR, armL, armR, stand);
  g.traverse((o) => ((o as THREE.Mesh).castShadow = true));
  // corset / bodice garment hugging the torso
  const garmentProfile: Vec2[] = [[0.172, 0.9], [0.18, 0.96], [0.15, 1.1], [0.133, 1.16], [0.16, 1.28], [0.18, 1.37], [0.172, 1.42]];
  const garment = new THREE.LatheGeometry(garmentProfile.map(([x, y]) => new THREE.Vector2(x, y)), 64);
  garment.scale(1, 1, 0.74);
  return { body: g, garment };
}

export function ThreadWeaver() {
  const assets = useStore((s) => s.assets);
  const selectedId = useStore((s) => s.selectedId);
  const select = useStore((s) => s.select);
  const updateAsset = useStore((s) => s.updateAsset);
  const toast = useStore((s) => s.toast);
  const asset = useMemo(() => assets.find((a) => a.id === selectedId) ?? assets.find((a) => a.category === 'Apparel') ?? assets[0], [assets, selectedId]);
  const [target, setTarget] = useState<Target>('mannequin');
  const [spec, setSpec] = useState<PbrSpec>(() => ({ ...(asset?.pbr ?? { preset: 'star_silk', seed: 7, baseColor: '#0d1430', emissiveColor: '#bfe3ff', emissiveIntensity: 1.2, metalness: 0.05, roughness: 0.45, normalStrength: 2.5 }), maps: undefined }));
  const [srcImage, setSrcImage] = useState<string | null>(asset?.pbr.sourceImage ?? null);
  const [seamless, setSeamless] = useState(true);
  const [invertH, setInvertH] = useState(false);
  const [stage, setStage] = useState<number>((asset?.overrides.extra?.thread_weaver_stage as number) ?? 1);
  const [canv, setCanv] = useState<PbrCanvases | null>(null);
  const [repeat, setRepeat] = useState(3);
  const { ref, vp } = useViewport({ autoRotate: false });
  const fileRef = useRef<HTMLInputElement>(null);
  const loadedFor = useRef<string | null>(null);

  // load asset material when switching asset
  useEffect(() => {
    if (!asset || loadedFor.current === asset.id) return;
    loadedFor.current = asset.id;
    setSpec({ ...asset.pbr, maps: undefined });
    setSrcImage(asset.pbr.sourceImage ?? null);
    setStage((asset.overrides.extra?.thread_weaver_stage as number) ?? 1);
    setTarget(asset.category === 'Apparel' ? 'mannequin' : 'asset');
  }, [asset]);

  const dSpec = useDebounced(JSON.stringify({ spec, srcImage, seamless, invertH }), 200);
  useEffect(() => {
    let alive = true;
    (async () => {
      const field = srcImage ? await fieldFromImage(srcImage, { seamless, invertHeight: invertH }) : proceduralField(spec);
      if (alive) setCanv(fieldToCanvases(field, spec.normalStrength));
    })();
    return () => {
      alive = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [dSpec]);

  // scene
  useEffect(() => {
    if (!vp || !canv) return;
    const mk = (c: HTMLCanvasElement, srgb = false) => {
      const t = new THREE.CanvasTexture(c);
      t.wrapS = t.wrapT = THREE.RepeatWrapping;
      t.repeat.set(repeat, repeat);
      t.colorSpace = srgb ? THREE.SRGBColorSpace : THREE.NoColorSpace;
      t.anisotropy = 8;
      return t;
    };
    const tear = stage > 1 ? mk(tearMask(stage, spec.seed)) : null;
    const grime = new THREE.Color(spec.baseColor).lerp(new THREE.Color('#3a2d22'), (stage - 1) / 10);
    const mat = new THREE.MeshStandardMaterial({
      map: mk(canv.albedo, true),
      normalMap: mk(canv.normal),
      roughnessMap: mk(canv.roughness),
      metalnessMap: mk(canv.metallic),
      aoMap: mk(canv.ao),
      emissiveMap: mk(canv.emissive, true),
      emissive: new THREE.Color(spec.emissiveIntensity > 0 ? 0xffffff : 0x000000),
      emissiveIntensity: spec.emissiveIntensity * 2 * (1 - (stage - 1) / 9),
      metalness: Math.min(1, spec.metalness + 0.05),
      roughness: Math.min(1.5, 0.45 + spec.roughness + (stage - 1) * 0.04),
      color: new THREE.Color(0xffffff).lerp(grime, 0.25),
      alphaTest: tear ? 0.5 : 0,
      side: THREE.DoubleSide,
    });
    if (tear) mat.alphaMap = tear;
    const root = new THREE.Group();
    if (target === 'mannequin') {
      const m = mannequin();
      root.add(m.body);
      const gm = new THREE.Mesh(m.garment, mat);
      gm.castShadow = true;
      root.add(gm);
    } else if (target === 'sphere') {
      const s = new THREE.Mesh(new THREE.SphereGeometry(0.5, 128, 64), mat);
      s.position.y = 0.5;
      s.castShadow = true;
      root.add(s);
    } else if (asset) {
      const g = buildAssetGeometry(asset);
      const m = new THREE.Mesh(g, mat);
      m.castShadow = true;
      root.add(m);
    }
    vp.setContent(root, true);
  }, [vp, canv, target, stage, repeat, asset?.id, asset?.meshSpec, spec.seed, spec.emissiveIntensity, spec.metalness, spec.roughness, spec.baseColor]);

  const maps = useMemo(() => (canv ? { Albedo: canv.albedo, Normal: canv.normal, Roughness: canv.roughness, Height: canv.height, Metallic: canv.metallic, Emissive: canv.emissive, AO: canv.ao } : null), [canv]);
  const mapUrls = useMemo(() => (maps ? Object.fromEntries(Object.entries(maps).map(([k, c]) => [k, c.toDataURL('image/png')])) : {}), [maps]);
  const setP = (p: Partial<PbrSpec>) => setSpec((s) => ({ ...s, ...p }));
  const stages = durabilityStages();

  const apply = () => {
    if (!asset || !canv) return;
    updateAsset(asset.id, (a) => ({
      pbr: { ...spec, sourceImage: srcImage ?? undefined, maps: canvasesToMaps(canv) },
      overrides: { ...a.overrides, extra: { ...(a.overrides.extra ?? {}), thread_weaver_stage: stage } },
      status: a.status === 'Engine_Committed' ? 'In_Staging' : a.status === 'Idea' ? 'In_Staging' : a.status,
      log: [...a.log, `${new Date().toISOString()} Thread-Weaver material applied (stage ${stage})`],
    }));
    toast(`Material + durability stage ${stage} applied to ${asset.id}`, 'ok');
  };

  return (
    <div className="forge-layout">
      <aside className="tool-panel wide">
        <Section title="Target">
          <AssetPicker value={asset?.id ?? null} onChange={(id) => { select(id); loadedFor.current = null; }} />
          <div className="seg">
            {(['mannequin', 'asset', 'sphere'] as Target[]).map((t) => (
              <button key={t} className={`btn sm ${target === t ? 'active' : ''}`} onClick={() => setTarget(t)}>
                {t === 'mannequin' ? '🧍 Mannequin' : t === 'asset' ? '◆ Asset mesh' : '● Sphere'}
              </button>
            ))}
          </div>
        </Section>
        <Section title="Material source">
          <select className="input" value={spec.preset} onChange={(e) => { const p = e.target.value as PbrPreset; const i = PRESET_INFO[p]; setSrcImage(null); setP({ preset: p, baseColor: i.base, emissiveColor: i.emissive, metalness: i.metal, roughness: i.rough, emissiveIntensity: i.emissive === '#000000' ? 0 : 1.2 }); }}>
            {(Object.keys(PRESET_INFO) as PbrPreset[]).map((p) => <option key={p} value={p}>{PRESET_INFO[p].label}</option>)}
          </select>
          <div className="row">
            <button className="btn sm" onClick={() => fileRef.current?.click()}>From 2D image…</button>
            <input ref={fileRef} type="file" accept="image/*" hidden onChange={async (e) => { const f = e.target.files?.[0]; if (f) setSrcImage(await fileToDataUrl(f)); }} />
            {asset?.conceptImage && <button className="btn sm" onClick={() => setSrcImage(asset.conceptImage!)}>From concept</button>}
            {srcImage && <button className="btn sm" onClick={() => setSrcImage(null)}>Procedural</button>}
          </div>
          {srcImage && (
            <>
              <img className="src-thumb" src={srcImage} alt="" />
              <label className="check"><input type="checkbox" checked={seamless} onChange={(e) => setSeamless(e.target.checked)} /> Make seamless</label>
              <label className="check"><input type="checkbox" checked={invertH} onChange={(e) => setInvertH(e.target.checked)} /> Invert height</label>
            </>
          )}
          {!srcImage && (
            <div className="row">
              <label className="small">Base <input type="color" value={spec.baseColor} onChange={(e) => setP({ baseColor: e.target.value })} /></label>
              <label className="small">Emissive <input type="color" value={spec.emissiveColor} onChange={(e) => setP({ emissiveColor: e.target.value })} /></label>
              <button className="btn sm" onClick={() => setP({ seed: (spec.seed * 48271 + 11) % 100000 })}>🎲 Seed</button>
            </div>
          )}
          <Slider label="Normal strength" value={spec.normalStrength} min={0} max={10} step={0.1} onChange={(v) => setP({ normalStrength: v })} />
          <Slider label="Roughness bias" value={spec.roughness} min={0} max={1} onChange={(v) => setP({ roughness: v })} />
          <Slider label="Metalness" value={spec.metalness} min={0} max={1} onChange={(v) => setP({ metalness: v })} />
          <Slider label="Emissive intensity" value={spec.emissiveIntensity} min={0} max={4} onChange={(v) => setP({ emissiveIntensity: v })} />
          <Slider label="UV tiling" value={repeat} min={0.5} max={10} step={0.5} onChange={setRepeat} />
        </Section>
        <Section title="Destructible durability tiers">
          <Slider label={`Stage ${stage} — ${DURABILITY_LABELS[stage - 1]}`} value={stage} min={1} max={7} step={1} onChange={setStage} />
          <table className="stage-table">
            <thead><tr><th>#</th><th>Tier</th><th>Integrity</th><th>Tears</th><th>Stat ×</th></tr></thead>
            <tbody>
              {stages.map((s) => (
                <tr key={s.stage} className={s.stage === stage ? 'active' : ''} onClick={() => setStage(s.stage)}>
                  <td>{s.stage}</td><td>{s.label}</td><td>{s.integrity_pct}%</td><td>{Math.round(s.tear_coverage * 100)}%</td><td>{s.stat_modifier}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </Section>
        <button className="btn primary" disabled={!asset || !canv} onClick={apply}>Apply material &amp; stage to {asset?.id ?? 'asset'}</button>
      </aside>
      <div className="forge-view split-v">
        <div ref={ref} className="viewport" />
        <div className="map-strip">
          {maps &&
            Object.entries(maps).map(([k, c]) => (
              <div key={k} className="map-card">
                <img src={mapUrls[k]} alt={k} />
                <div className="row between">
                  <span className="small">{k}</span>
                  <button className="btn xs" onClick={() => download(`T_${asset?.id ?? 'material'}_${k.toLowerCase()}.png`, new Blob([dataUrlToBytes(mapUrls[k] ?? c.toDataURL('image/png')) as BlobPart], { type: 'image/png' }))}>⬇</button>
                </div>
              </div>
            ))}
          {maps && (
            <button
              className="btn sm"
              onClick={() => {
                const files: Record<string, Uint8Array> = {};
                for (const [k, c] of Object.entries(maps)) files[`T_${asset?.id ?? 'material'}_${k.toLowerCase()}.png`] = dataUrlToBytes(c.toDataURL('image/png'));
                if (stage > 1) files[`T_${asset?.id ?? 'material'}_tear_stage${stage}.png`] = dataUrlToBytes(tearMask(stage, spec.seed).toDataURL('image/png'));
                download(`${asset?.id ?? 'material'}_pbr_maps.zip`, new Blob([zipSync(files) as BlobPart], { type: 'application/zip' }));
              }}
            >
              ⬇ All maps (.zip)
            </button>
          )}
        </div>
      </div>
    </div>
  );
}
