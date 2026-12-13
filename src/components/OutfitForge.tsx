// Module E — Outfit Forge: photo → skin-safe 9-slot breakdown (FLUX via ComfyUI) → Trellis 3D →
// Blender avatar, plus sewing-pattern SVGs and the unattended Night Shift.
import { useEffect, useMemo, useRef, useState } from 'react';
import { useStore } from '../store/store';
import { makeAsset, baseMeshSpec, rerenderAsset } from '../lib/pipeline';
import { processSketch } from '../lib/imageProcessing';
import { assetUrl, engine, followJob, postJSON, useBlenderLink, useEngineStatus, type NightState } from '../services/localBridge';
import { Section } from './common';
import type { Category } from '../types';

const SLOTS = ['Outer_Top', 'Mid_Top', 'Inner_Top', 'Undergarments', 'Outer_Bottom', 'Inner_Bottom', 'Footwear', 'Masks_Neck', 'Artifacts_Jewelry'];
const SLOT_CATEGORY: Record<string, Category> = { Artifacts_Jewelry: 'Props' };

interface SlotResult {
  status: 'ok' | 'failed';
  reason: string;
  png?: string;
  path?: string;
  anime_png?: string;
  retries: number;
  metrics: { coverage?: number };
}
interface SliceResult {
  design_id: string;
  mode: string;
  ok_count: number;
  slots: Record<string, SlotResult>;
  sheet?: string;
  stripped_refs: string[];
  pattern_sheet?: string;
  pattern?: { pieces: number; files: string[] };
  notes: string[];
}
interface TrellisItem {
  slot: string;
  engine: string;
  status: string;
  glb?: string;
  glb_path?: string;
  fbx?: string;
  reason?: string;
}
interface TrellisResult {
  items: TrellisItem[];
  ok_count: number;
  notes: string[];
}

function Light({ on, mid, label, title }: { on: boolean; mid?: boolean; label: string; title?: string }) {
  return (
    <span className={`bridge-dot inline ${on ? 'b-online' : mid ? 'b-checking' : 'b-offline'}`} title={title}>
      <i />
      {label}
    </span>
  );
}

export function OutfitForge() {
  const st = useEngineStatus();
  const toast = useStore((s) => s.toast);
  const upsertAsset = useStore((s) => s.upsertAsset);
  const [refs, setRefs] = useState<File[]>([]);
  const [style, setStyle] = useState('extract');
  const [direction, setDirection] = useState('');
  const [dual, setDual] = useState(false);
  const [pattern, setPattern] = useState(false);
  const [strip, setStrip] = useState(true);
  const [tQuality, setTQuality] = useState('high');
  const [tForge, setTForge] = useState(true);
  const [busy, setBusy] = useState(false);
  const [progress, setProgress] = useState(0);
  const [log, setLog] = useState<string[]>(['Drop an outfit photo, then press 1.']);
  const [res, setRes] = useState<SliceResult | null>(null);
  const [tre, setTre] = useState<TrellisResult | null>(null);
  const [night, setNight] = useState<NightState | null>(null);
  const [nsPer, setNsPer] = useState(2);
  const [nsMash, setNsMash] = useState(10);
  const [nsMax, setNsMax] = useState(300);
  const [ns3d, setNs3d] = useState(true);
  const [nsStyles, setNsStyles] = useState<string[]>(['cyberpunk', 'hell', 'clean', 'super_scifi', 'causality', 'qualia', 'balanced']);
  const [inboxCount, setInboxCount] = useState<number | null>(null);
  const [setupMsg, setSetupMsg] = useState('');
  const [drag, setDrag] = useState(false);
  const fileRef = useRef<HTMLInputElement>(null);
  const svgRef = useRef<HTMLInputElement>(null);
  const wfRef = useRef<HTMLInputElement>(null);
  const inboxRef = useRef<HTMLInputElement>(null);
  const lastLine = useRef('');
  const { send } = useBlenderLink((m) => {
    if (m.type === 'night_shift') setNight(m);
    if (m.type === 'ack' && m.cmd === 'attach_wardrobe' && m.ok) say(`Blender is wearing ${(m.attached || []).filter((a: any) => a.object).length} garment(s)`);
  });
  const say = (s: string) => setLog((l) => [...l.slice(-60), s]);
  const previews = useMemo(() => refs.map((f) => URL.createObjectURL(f)), [refs]);
  useEffect(() => () => previews.forEach((u) => URL.revokeObjectURL(u)), [previews]);
  useEffect(() => {
    if (st?.night_shift) setNight(st.night_shift);
  }, [st?.night_shift?.done, st?.night_shift?.running]); // eslint-disable-line react-hooks/exhaustive-deps

  const addRefs = (files: FileList | File[]) => setRefs((r) => [...r, ...Array.from(files).filter((f) => f.type.startsWith('image/'))]);

  const track = (j: { progress: number; log: string[] }) => {
    setProgress(j.progress);
    const ln = j.log[j.log.length - 1];
    if (ln && ln !== lastLine.current) {
      lastLine.current = ln;
      say(ln);
    }
  };

  const slice = async () => {
    const fd = new FormData();
    refs.forEach((f) => fd.append('files', f, f.name));
    fd.append('style', style);
    fd.append('dual_reality', String(dual));
    fd.append('pattern', String(pattern));
    fd.append('strip_skin_first', String(strip));
    fd.append('direction', direction);
    setBusy(true);
    setTre(null);
    setLog(['Extract & slice…']);
    try {
      const r = await engine<{ job_id: string }>('/api/v1/image-slicer', { method: 'POST', body: fd });
      const j = await followJob<SliceResult>(r.job_id, track);
      if (j.status === 'error') throw new Error(j.error || 'failed');
      setRes(j.result);
      say(`✔ ${j.result!.ok_count}/9 slots cut out`);
    } catch (e) {
      say('✖ ' + (e as Error).message);
      toast((e as Error).message, 'err');
    } finally {
      setBusy(false);
    }
  };

  const trellis = async () => {
    if (!res) return;
    const fd = new FormData();
    fd.append('design_id', res.design_id);
    fd.append('quality', tQuality);
    fd.append('forge', String(tForge));
    setBusy(true);
    say(`Sending cutouts to Trellis 3D (${tQuality})…`);
    try {
      const r = await engine<{ job_id: string }>('/api/v1/trellis-3d', { method: 'POST', body: fd });
      const j = await followJob<TrellisResult>(r.job_id, track);
      if (j.status === 'error') throw new Error(j.error || 'failed');
      setTre(j.result);
      const fb = j.result!.items.filter((i) => i.engine === 'relief_fallback').length;
      say(`✔ ${j.result!.ok_count} meshes saved to assets/3d_wardrobe` + (fb ? ` (${fb} local relief meshes: ${j.result!.notes[0] || 'Trellis unavailable'})` : ''));
    } catch (e) {
      say('✖ ' + (e as Error).message);
      toast((e as Error).message, 'err');
    } finally {
      setBusy(false);
    }
  };

  const toBlender = () => {
    if (!tre) return;
    const items = tre.items.filter((i) => i.glb_path).map((i) => ({ slot: i.slot, glb_path: i.glb_path }));
    send({ type: 'attach_wardrobe', items });
    say(st?.blender.connected ? `→ ${items.length} garments sent to the Blender avatar` : 'Blender is not open yet: the garments are queued and will be worn when it connects.');
  };

  /** Each cut-out also becomes a Vault asset, so it flows into the rest of the studio. */
  const toVault = async () => {
    if (!res) return;
    let n = 0;
    for (const s of SLOTS) {
      const v = res.slots[s];
      if (v?.status !== 'ok' || !v.png) continue;
      const blob = await (await fetch(assetUrl(v.png))).blob();
      const dataUrl: string = await new Promise((ok) => {
        const fr = new FileReader();
        fr.onload = () => ok(String(fr.result));
        fr.readAsDataURL(blob);
      });
      const sk = await processSketch(dataUrl, 1);
      if (!sk) continue;
      const id = `${res.design_id}_${s.toLowerCase()}`;
      upsertAsset(
        makeAsset({
          id,
          displayName: `${res.design_id.replace(/_/g, ' ')} · ${s.replace(/_/g, ' ')}`,
          category: SLOT_CATEGORY[s] ?? 'Apparel',
          sourceText: `${s.replace(/_/g, ' ')} from outfit ${res.design_id}`,
          sourceImage: dataUrl,
          conceptImage: dataUrl,
          silhouette: sk.shapes.map((sh) => ({ outer: sh.outer.map(([x, y]) => [x * 0.6, y * 0.6]), holes: sh.holes.map((h) => h.map(([x, y]) => [x * 0.6, y * 0.6])) })),
          meshSpec: baseMeshSpec({ mode: 'extrude', depth: 0.03, bevelSize: 0.006, inflation: 0.75 }),
          status: 'In_Staging',
        }),
      );
      await rerenderAsset(id);
      n++;
    }
    toast(`${n} outfit pieces added to the Asset Vault (staging)`, 'ok');
  };

  const vectorize = async (f: File) => {
    const fd = new FormData();
    fd.append('file', f, f.name);
    try {
      const r = await engine<{ pieces: number; internal_lines: number; dir: string }>('/api/v1/marvelous-svg', { method: 'POST', body: fd });
      say(`✔ ${r.pieces} pattern pieces (${r.internal_lines} internal lines) → ${r.dir}`);
    } catch (e) {
      say('✖ ' + (e as Error).message);
    }
  };

  const uploadWorkflow = async (files: FileList | File[]) => {
    for (const f of Array.from(files)) {
      const fd = new FormData();
      fd.append('file', f, f.name);
      try {
        const r = await engine<{ name: string; kind: string; note: string }>('/api/v1/workflows', { method: 'POST', body: fd });
        setSetupMsg(`✔ ${r.name} saved as the ${r.kind} workflow (${r.note})`);
      } catch (e) {
        setSetupMsg('✖ ' + (e as Error).message);
      }
    }
  };

  const addInbox = async (files: FileList | File[]) => {
    const fd = new FormData();
    Array.from(files)
      .filter((f) => f.type.startsWith('image/'))
      .forEach((f) => fd.append('files', f, f.name));
    try {
      const r = await engine<{ saved: string[]; count: number }>('/api/v1/inbox', { method: 'POST', body: fd });
      setInboxCount(r.count);
      toast(`${r.saved.length} photo(s) added to the Night Shift inbox`, 'ok');
    } catch (e) {
      toast((e as Error).message, 'err');
    }
  };

  const startNight = async () => {
    try {
      const r = await postJSON<NightState>('/api/v1/night-shift/start', { styles: nsStyles, per_ref: nsPer, mashups: nsMash, max_designs: nsMax, do_3d: ns3d, dual_reality: dual, pattern, direction });
      setNight(r);
      toast(`Night Shift started: ${r.queued} designs queued`, 'ok');
    } catch (e) {
      toast((e as Error).message, 'err');
    }
  };

  if (st === null) {
    return (
      <div className="empty" style={{ height: '70vh' }}>
        <h3>The QUALIA engine is not running</h3>
        <div className="muted">Start QUALIA Studio with START_QUALIA_STUDIO.bat. It runs the outfit engine and opens this window for you.</div>
      </div>
    );
  }

  const t3: Record<string, TrellisItem> = {};
  (tre?.items ?? []).forEach((i) => (t3[i.slot] = i));
  const styles = st.styles;
  return (
    <div className="outfit">
      <div className="outfit-col">
        <div className="row wrap">
          <Light on={st.comfy.online} label="ComfyUI" title={st.comfy.url} />
          <Light on={!!(st.workflows.edit || st.workflows.t2i)} mid label="FLUX workflow" title={st.workflows.edit || st.workflows.t2i || 'built-in FLUX.2 Klein graph'} />
          <Light on={!!st.workflows.trellis} mid label="Trellis" title={st.workflows.trellis || `not found: ${st.trellis_workflow}`} />
          <Light on={st.blender.connected > 0} label="Blender" />
        </div>
        <Section title="1 · Outfit reference" right={<span className="muted">{refs.length ? `${refs.length} image(s)` : ''}</span>}>
          <div
            className={`dropzone ${drag ? 'over' : ''}`}
            onClick={() => fileRef.current?.click()}
            onDragOver={(e) => {
              e.preventDefault();
              setDrag(true);
            }}
            onDragLeave={() => setDrag(false)}
            onDrop={(e) => {
              e.preventDefault();
              setDrag(false);
              addRefs(e.dataTransfer.files);
            }}
            style={{ cursor: 'pointer', textAlign: 'center' }}
          >
            Drag &amp; drop outfit photos here (several photos are merged into one design)
          </div>
          <input ref={fileRef} type="file" accept="image/*" multiple hidden onChange={(e) => e.target.files && addRefs(e.target.files)} />
          {refs.length > 0 && (
            <div className="row wrap">
              {previews.map((u, i) => (
                <div key={u} className="ref-thumb">
                  <img src={u} alt="" />
                  <button className="chip-x" onClick={() => setRefs((r) => r.filter((_, k) => k !== i))}>
                    ×
                  </button>
                </div>
              ))}
            </div>
          )}
          <label className="field">
            Style
            <select className="input" value={style} onChange={(e) => setStyle(e.target.value)}>
              {Object.entries(styles).map(([k, v]) => (
                <option key={k} value={k}>
                  {v}
                </option>
              ))}
            </select>
          </label>
          <label className="field">
            Direction (optional, plain words)
            <textarea className="input" rows={2} value={direction} onChange={(e) => setDirection(e.target.value)} placeholder="shorter jacket, more straps, heavier boots" />
          </label>
          <label className="check">
            <input type="checkbox" checked={dual} onChange={(e) => setDual(e.target.checked)} /> Dual-Reality sheet (2D anime | photoreal)
          </label>
          <label className="check">
            <input type="checkbox" checked={pattern} onChange={(e) => setPattern(e.target.checked)} /> Also draw the sewing pattern (Marvelous Designer)
          </label>
          <label className="check">
            <input type="checkbox" checked={strip} onChange={(e) => setStrip(e.target.checked)} /> Replace skin / face / hair with flat grey first
          </label>
        </Section>
        <Section title="2 · Run">
          <button className="btn big-step pri" disabled={busy || !refs.length} onClick={() => void slice()}>
            <i>1</i>Extract &amp; Slice Outfit
          </button>
          <button className="btn big-step" disabled={busy || !res?.ok_count} onClick={() => void trellis()}>
            <i>2</i>Send to Trellis 3D
          </button>
          <div className="row">
            <select value={tQuality} onChange={(e) => setTQuality(e.target.value)} title="Trellis sampling / texture profile">
              <option value="draft">Trellis: draft (fast)</option>
              <option value="high">Trellis: high</option>
              <option value="ultra">Trellis: ultra (sharpest)</option>
            </select>
            <label className="check" title="Open the neck/arm/leg caps Trellis closes, keep the raw mesh next to it">
              <input type="checkbox" checked={tForge} onChange={(e) => setTForge(e.target.checked)} /> Open cut-outs
            </label>
          </div>
          <button className="btn big-step" disabled={busy || !tre} onClick={toBlender}>
            <i>3</i>Push to Blender Avatar
          </button>
          <div className="row">
            <button className="btn grow" disabled={busy || !res?.ok_count} onClick={() => void toVault()}>
              Add pieces to Asset Vault
            </button>
            <button className="btn grow" onClick={() => svgRef.current?.click()}>
              Pattern image → .SVG
            </button>
            <input ref={svgRef} type="file" accept="image/*" hidden onChange={(e) => e.target.files?.[0] && void vectorize(e.target.files[0])} />
          </div>
          <div className="progress">
            <div style={{ width: `${Math.round(progress * 100)}%` }} />
          </div>
          <pre className="job-log">{log.join('\n')}</pre>
        </Section>
        <Section title="Setup (one time)">
          <div className="muted small">
            FLUX edit: <b>{st.workflows.edit || 'built-in graph'}</b> · Trellis: <b>{st.workflows.trellis || `not set (${st.trellis_workflow})`}</b>
          </div>
          <button className="btn" onClick={() => wfRef.current?.click()}>
            Add a ComfyUI workflow (Workflow → Export (API))
          </button>
          <input ref={wfRef} type="file" accept=".json" multiple hidden onChange={(e) => e.target.files && void uploadWorkflow(e.target.files)} />
          <div className="row">
            <button className="btn sm" onClick={() => postJSON<any>('/api/v1/blender/install-addon', {}).then((r) => setSetupMsg(`Add-on copied to ${r.installed.length} Blender version(s). ${r.notes.join(' ')}`)).catch((e) => setSetupMsg(e.message))}>
              Install Blender add-on
            </button>
            <button className="btn sm" onClick={() => postJSON('/api/v1/blender/launch', {}).then(() => setSetupMsg('Blender is starting…')).catch((e) => setSetupMsg(e.message))}>
              Open Blender
            </button>
          </div>
          {setupMsg && <div className="muted small">{setupMsg}</div>}
        </Section>
      </div>
      <div className="outfit-main">
        <Section title="9-slot wardrobe breakdown" right={<span className="muted small">{res ? `${res.design_id} · ${res.mode.replace('_', ' ')}` : ''}</span>}>
          <div className="slot-grid">
            {SLOTS.map((s, i) => {
              const v = res?.slots[s];
              const m = t3[s];
              return (
                <div key={s} className={`slot-card ${v?.status ?? ''}`}>
                  <div className="slot-head">
                    <span>
                      {i + 1} · {s.replace(/_/g, ' ')}
                    </span>
                    <span>{v ? (v.status === 'ok' ? '✔' : '✖') : ''}</span>
                  </div>
                  <div className="slot-pic checker">{v?.png ? <img src={assetUrl(v.png)} alt="" /> : <span className="muted small">{v ? v.reason : '—'}</span>}</div>
                  <div className="slot-meta">
                    {v?.status === 'ok' && (
                      <span>
                        {Math.round((v.metrics.coverage ?? 0) * 100)}% fill{v.retries ? ` · retried ×${v.retries}` : ''}
                      </span>
                    )}
                    {v?.anime_png && (
                      <a href={assetUrl(v.anime_png)} target="_blank" rel="noreferrer">
                        anime
                      </a>
                    )}
                    {m?.glb && (
                      <>
                        <span className={`tag3d ${m.engine === 'trellis' ? 't' : 'f'}`}>{m.engine === 'trellis' ? 'Trellis 3D' : 'relief 3D'}</span>
                        <a href={assetUrl(m.glb)} download>
                          .glb
                        </a>
                        {m.fbx && (
                          <a href={assetUrl(m.fbx)} download>
                            .fbx
                          </a>
                        )}
                      </>
                    )}
                  </div>
                </div>
              );
            })}
          </div>
          {res && (
            <div className="row wrap">
              {res.stripped_refs.map((u, i) => (
                <figure key={u} className="fig">
                  <img src={assetUrl(u)} alt="" />
                  <figcaption>reference {i + 1}: skin → grey</figcaption>
                </figure>
              ))}
              {res.sheet && (
                <figure className="fig">
                  <img src={assetUrl(res.sheet)} alt="" />
                  <figcaption>generated kit sheet</figcaption>
                </figure>
              )}
              {res.pattern_sheet && (
                <figure className="fig">
                  <img src={assetUrl(res.pattern_sheet)} alt="" />
                  <figcaption>sewing pattern ({res.pattern?.pieces ?? 0} pieces)</figcaption>
                </figure>
              )}
            </div>
          )}
          {res?.notes.length ? <div className="muted small">{res.notes.join(' · ')}</div> : null}
        </Section>
        <Section title="Night Shift · unattended design batch" right={<span className="muted small">{night?.running ? 'RUNNING' : 'idle'}</span>}>
          <div className="row">
            <button className="btn grow" onClick={() => inboxRef.current?.click()}>
              Add reference photos to the inbox {inboxCount !== null ? `(${inboxCount} waiting)` : ''}
            </button>
            <input ref={inboxRef} type="file" accept="image/*" multiple hidden onChange={(e) => e.target.files && void addInbox(e.target.files)} />
          </div>
          <div className="field-grid three">
            <label>
              Variations per photo &amp; style
              <input className="input" type="number" min={1} max={20} value={nsPer} onChange={(e) => setNsPer(+e.target.value)} />
            </label>
            <label>
              Random mash-ups
              <input className="input" type="number" min={0} max={500} value={nsMash} onChange={(e) => setNsMash(+e.target.value)} />
            </label>
            <label>
              Stop after (designs)
              <input className="input" type="number" min={1} max={5000} value={nsMax} onChange={(e) => setNsMax(+e.target.value)} />
            </label>
          </div>
          <div className="row wrap">
            {Object.entries(styles)
              .filter(([k]) => !['extract', 'armor'].includes(k))
              .map(([k, v]) => (
                <label key={k} className="check">
                  <input type="checkbox" checked={nsStyles.includes(k)} onChange={(e) => setNsStyles((s) => (e.target.checked ? [...s, k] : s.filter((x) => x !== k)))} />
                  {v.split(' (')[0]}
                </label>
              ))}
            <label className="check">
              <input type="checkbox" checked={ns3d} onChange={(e) => setNs3d(e.target.checked)} /> Build 3D for every piece
            </label>
          </div>
          <div className="row">
            <button className="btn work-mini grow" onClick={() => void startNight()}>
              ▶ Start Night Shift
            </button>
            <button className="btn" onClick={() => postJSON<NightState>('/api/v1/night-shift/stop', {}).then(setNight)}>
              ■ Stop
            </button>
          </div>
          {night && night.total > 0 && (
            <>
              <div className="progress">
                <div style={{ width: `${Math.round((100 * (night.done + night.failed)) / night.total)}%` }} />
              </div>
              <div className="muted small">
                {night.done} designs finished · {night.failed} failed · {night.queued} waiting — {night.message}
              </div>
            </>
          )}
          <div className="muted small">Needs ComfyUI. It keeps working on its own, waits if ComfyUI is closed, and resumes after a restart.</div>
        </Section>
      </div>
    </div>
  );
}
