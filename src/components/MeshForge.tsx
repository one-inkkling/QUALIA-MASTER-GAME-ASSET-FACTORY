// Module G — Mesh Forge: photos → wearable 3D garments with real cut-outs (thin shell + ZBrush closed copy),
// weapon / prop photos → real-size models, and the live Game Link (Unreal 5 / Unity / Godot).
import { useEffect, useMemo, useRef, useState } from 'react';
import { useStore } from '../store/store';
import { assetUrl, engine, followJob, postJSON } from '../services/localBridge';
import { Section } from './common';

const SLOTS = ['Outer_Top', 'Mid_Top', 'Inner_Top', 'Undergarments', 'Outer_Bottom', 'Inner_Bottom', 'Footwear', 'Masks_Neck', 'Artifacts_Jewelry'];

interface Piece {
  slot: string;
  name: string;
  faces: number;
  openings: number;
  files: Record<string, string>;
  wardrobe_glb?: string;
  wardrobe_glb_url?: string;
  retopo?: { ok: boolean; faces?: number; glb?: string; glb_url?: string };
}
interface OutfitResult {
  name: string;
  pieces: Piece[];
  outputs: Record<string, string>;
  alignment_iou?: Record<string, number>;
  faces_by_class?: Record<string, number>;
  trellis?: { engine: string; quality?: string; seed?: number; silhouette?: number | null };
  zip_url?: string;
  seconds: number;
}
interface WeaponResult {
  name: string;
  outputs: Record<string, string>;
  output_faces: number;
  holes_closed: number;
  trellis?: { engine: string };
  zip_url?: string;
  wardrobe_glb?: string;
}
interface GameProject {
  id: string;
  engine: 'unreal' | 'unity' | 'godot';
  path: string;
  name: string;
  online?: boolean;
  auto_push?: boolean;
  notes?: string[];
  linked?: boolean;
}

const ENGINE_LABEL: Record<string, string> = { unreal: 'Unreal 5', unity: 'Unity', godot: 'Godot 4' };

function useFiles() {
  const [files, setFiles] = useState<File[]>([]);
  const previews = useMemo(() => files.map((f) => (f.type.startsWith('image/') ? URL.createObjectURL(f) : '')), [files]);
  useEffect(() => () => previews.forEach((u) => u && URL.revokeObjectURL(u)), [previews]);
  return { files, setFiles, previews };
}

function Drop(props: { label: string; accept: string; onFiles: (f: File[]) => void }) {
  const ref = useRef<HTMLInputElement>(null);
  const [over, setOver] = useState(false);
  return (
    <>
      <div
        className={`dropzone ${over ? 'over' : ''}`}
        style={{ cursor: 'pointer', textAlign: 'center' }}
        onClick={() => ref.current?.click()}
        onDragOver={(e) => {
          e.preventDefault();
          setOver(true);
        }}
        onDragLeave={() => setOver(false)}
        onDrop={(e) => {
          e.preventDefault();
          setOver(false);
          props.onFiles(Array.from(e.dataTransfer.files));
        }}
      >
        {props.label}
      </div>
      <input ref={ref} type="file" accept={props.accept} multiple hidden onChange={(e) => e.target.files && props.onFiles(Array.from(e.target.files))} />
    </>
  );
}

function Thumbs({ files, previews, onRemove }: { files: File[]; previews: string[]; onRemove: (i: number) => void }) {
  if (!files.length) return null;
  return (
    <div className="row wrap">
      {files.map((f, i) => (
        <div key={f.name + i} className="ref-thumb" title={f.name}>
          {previews[i] ? <img src={previews[i]} alt="" /> : <span className="muted small">{f.name}</span>}
          <button className="chip-x" onClick={() => onRemove(i)}>
            ×
          </button>
        </div>
      ))}
    </div>
  );
}

function useJobRunner() {
  const toast = useStore((s) => s.toast);
  const [busy, setBusy] = useState(false);
  const [progress, setProgress] = useState(0);
  const [log, setLog] = useState<string[]>([]);
  const last = useRef('');
  const run = async <R,>(path: string, fd: FormData, first: string): Promise<R | null> => {
    setBusy(true);
    setProgress(0);
    setLog([first]);
    last.current = '';
    try {
      const r = await engine<{ job_id: string }>(path, { method: 'POST', body: fd });
      const j = await followJob<R>(r.job_id, (jj) => {
        setProgress(jj.progress);
        const fresh = jj.log.filter((l) => l !== last.current);
        if (jj.log.length) last.current = jj.log[jj.log.length - 1];
        if (fresh.length) setLog(jj.log.slice(-40));
      });
      if (j.status === 'error') throw new Error(j.error || 'failed');
      return j.result as R;
    } catch (e) {
      setLog((l) => [...l, '✖ ' + (e as Error).message]);
      toast((e as Error).message, 'err');
      return null;
    } finally {
      setBusy(false);
    }
  };
  return { busy, progress, log, run };
}

function OutfitTo3D({ projects }: { projects: GameProject[] }) {
  const { files, setFiles, previews } = useFiles();
  const [mode, setMode] = useState<'worn' | 'isolated'>('worn');
  const [quality, setQuality] = useState('high');
  const [seeds, setSeeds] = useState(2);
  const [thick, setThick] = useState(2.5);
  const [height, setHeight] = useState(1.7);
  const [lod, setLod] = useState(0);
  const [retopo, setRetopo] = useState(false);
  const [slot, setSlot] = useState('Outer_Top');
  const [name, setName] = useState('');
  const [res, setRes] = useState<OutfitResult | null>(null);
  const job = useJobRunner();
  const go = async () => {
    const fd = new FormData();
    files.forEach((f) => fd.append('files', f, f.name));
    Object.entries({ name, mode, slot, quality, seeds, thickness_mm: thick, height_m: height, game_faces: lod, retopo }).forEach(([k, v]) => fd.append(k, String(v)));
    setRes(null);
    const r = await job.run<OutfitResult>('/api/v1/forge/outfit-3d', fd, 'Reading the photos…');
    if (r) setRes(r);
  };
  const push = async (p: Piece) => {
    await postJSON('/api/v1/game/push', { asset: p.wardrobe_glb, slot: p.slot, name: p.name });
  };
  return (
    <div className="outfit">
      <div className="outfit-col">
        <Section title="1 · Outfit photos" right={<span className="muted small">{files.length ? `${files.length} file(s)` : ''}</span>}>
          <Drop label="Drop a dressed figure, a mannequin or a turnaround sheet (front / side / back). Add a .glb to fix an existing model." accept="image/*,.glb,.gltf,.obj,.ply" onFiles={(f) => setFiles((x) => [...x, ...f])} />
          <Thumbs files={files} previews={previews} onRemove={(i) => setFiles((x) => x.filter((_, k) => k !== i))} />
          <label className="field">
            Name
            <input className="input" value={name} onChange={(e) => setName(e.target.value)} placeholder="nebula bodysuit" />
          </label>
          <label className="field">
            What is in the photo
            <select className="input" value={mode} onChange={(e) => setMode(e.target.value as 'worn' | 'isolated')}>
              <option value="worn">Worn: person or mannequin wearing it (true cut-outs, best)</option>
              <option value="isolated">Single garment on its own (caps / inserts removed)</option>
            </select>
          </label>
          {mode === 'isolated' && (
            <label className="field">
              Slot
              <select className="input" value={slot} onChange={(e) => setSlot(e.target.value)}>
                {SLOTS.map((s) => (
                  <option key={s} value={s}>
                    {s.replace(/_/g, ' ')}
                  </option>
                ))}
              </select>
            </label>
          )}
        </Section>
        <Section title="2 · Quality">
          <div className="row">
            <label className="field grow">
              Trellis profile
              <select className="input" value={quality} onChange={(e) => setQuality(e.target.value)}>
                <option value="draft">Draft (fast)</option>
                <option value="high">High (2K texture, fine mesh)</option>
                <option value="ultra">Ultra (4K texture, densest mesh)</option>
              </select>
            </label>
            <label className="field grow">
              Best of seeds
              <input className="input" type="number" min={1} max={8} value={seeds} onChange={(e) => setSeeds(Number(e.target.value))} />
            </label>
          </div>
          <div className="row">
            <label className="field grow">
              Shell thickness (mm)
              <input className="input" type="number" min={0.5} max={20} step={0.5} value={thick} onChange={(e) => setThick(Number(e.target.value))} />
            </label>
            <label className="field grow">
              Figure height (m)
              <input className="input" type="number" min={0.3} max={3} step={0.01} value={height} onChange={(e) => setHeight(Number(e.target.value))} />
            </label>
          </div>
          <div className="row">
            <label className="field grow">
              Game LOD faces (0 = keep all)
              <input className="input" type="number" min={0} step={1000} value={lod} onChange={(e) => setLod(Number(e.target.value))} />
            </label>
            <label className="check grow">
              <input type="checkbox" checked={retopo} onChange={(e) => setRetopo(e.target.checked)} /> Quad retopology + texture bake (Blender)
            </label>
          </div>
          <button className="btn big-step pri" disabled={job.busy || !files.some((f) => f.type.startsWith('image/'))} onClick={() => void go()}>
            <i>▶</i>Forge wearable 3D outfit
          </button>
          <div className="progress">
            <div style={{ width: `${Math.round(job.progress * 100)}%` }} />
          </div>
          <pre className="job-log">{job.log.join('\n') || 'The body is removed using the photo itself: cut-outs stay open, nothing is filled with grey.'}</pre>
        </Section>
      </div>
      <div className="outfit-main">
        <Section title="Result" right={res ? <span className="muted small">{res.trellis?.engine} · {res.seconds}s</span> : null}>
          {!res && <div className="muted">Every piece comes out three ways: a thin shell for the game (.glb), the single surface, and a closed watertight copy for ZBrush (.obj).</div>}
          {res && (
            <>
              <figure className="fig">
                <img src={assetUrl(res.outputs.preview_png_url || res.outputs.preview_png)} alt="" style={{ maxHeight: 420 }} />
                <figcaption>
                  top: raw 3D · bottom: QUALIA garment shell
                  {res.alignment_iou ? ` · photo match ${Object.entries(res.alignment_iou).map(([k, v]) => `${k} ${Math.round(v * 100)}%`).join(', ')}` : ''}
                </figcaption>
              </figure>
              <div className="row wrap">
                {res.zip_url && (
                  <a className="btn" href={assetUrl(res.zip_url)} download>
                    Download everything (.zip)
                  </a>
                )}
                <a className="btn" href={assetUrl(res.outputs.outfit_shell_glb_url)} download>
                  Whole outfit · shell .glb
                </a>
                <a className="btn" href={assetUrl(res.outputs.outfit_closed_obj_url)} download>
                  Whole outfit · closed .obj (ZBrush)
                </a>
              </div>
              <table className="mini-table">
                <thead>
                  <tr>
                    <th>Piece</th>
                    <th>Slot</th>
                    <th>Openings</th>
                    <th>Faces</th>
                    <th>Files</th>
                    <th />
                  </tr>
                </thead>
                <tbody>
                  {res.pieces.map((p) => (
                    <tr key={p.name}>
                      <td>{p.name}</td>
                      <td>{p.slot.replace(/_/g, ' ')}</td>
                      <td>{p.openings}</td>
                      <td>{p.faces.toLocaleString()}</td>
                      <td>
                        <a href={assetUrl(p.files.shell_glb_url)} download>
                          shell
                        </a>{' '}
                        ·{' '}
                        <a href={assetUrl(p.files.surface_glb_url)} download>
                          surface
                        </a>{' '}
                        ·{' '}
                        <a href={assetUrl(p.files.closed_obj_url)} download>
                          ZBrush
                        </a>
                        {p.retopo?.ok && p.retopo.glb_url && (
                          <>
                            {' '}
                            ·{' '}
                            <a href={assetUrl(p.retopo.glb_url)} download>
                              quads
                            </a>
                          </>
                        )}
                      </td>
                      <td>
                        <button className="btn sm" disabled={!projects.length} title={projects.length ? 'Send to the linked game(s)' : 'Link a game project first'} onClick={() => void push(p)}>
                          → game
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </>
          )}
        </Section>
      </div>
    </div>
  );
}

function WeaponTo3D({ projects }: { projects: GameProject[] }) {
  const { files, setFiles, previews } = useFiles();
  const [name, setName] = useState('');
  const [length, setLength] = useState(1.0);
  const [quality, setQuality] = useState('high');
  const [lod, setLod] = useState(0);
  const [res, setRes] = useState<WeaponResult | null>(null);
  const job = useJobRunner();
  const go = async () => {
    const fd = new FormData();
    files.forEach((f) => fd.append('files', f, f.name));
    Object.entries({ name, length_m: length, quality, game_faces: lod }).forEach(([k, v]) => fd.append(k, String(v)));
    setRes(null);
    const r = await job.run<WeaponResult>('/api/v1/forge/weapon-3d', fd, 'Reading the weapon photos…');
    if (r) setRes(r);
  };
  return (
    <div className="outfit">
      <div className="outfit-col">
        <Section title="Weapon / prop photos">
          <Drop label="Drop the weapon photo (face-on). An edge-on photo as a second image makes the thickness exact." accept="image/*,.glb,.obj" onFiles={(f) => setFiles((x) => [...x, ...f])} />
          <Thumbs files={files} previews={previews} onRemove={(i) => setFiles((x) => x.filter((_, k) => k !== i))} />
          <div className="row">
            <label className="field grow">
              Name
              <input className="input" value={name} onChange={(e) => setName(e.target.value)} placeholder="void katana" />
            </label>
            <label className="field grow">
              Real length (m)
              <input className="input" type="number" min={0.05} max={5} step={0.05} value={length} onChange={(e) => setLength(Number(e.target.value))} />
            </label>
          </div>
          <div className="row">
            <label className="field grow">
              Quality
              <select className="input" value={quality} onChange={(e) => setQuality(e.target.value)}>
                <option value="draft">Draft</option>
                <option value="high">High</option>
                <option value="ultra">Ultra</option>
              </select>
            </label>
            <label className="field grow">
              Game LOD faces
              <input className="input" type="number" min={0} step={500} value={lod} onChange={(e) => setLod(Number(e.target.value))} />
            </label>
          </div>
          <button className="btn big-step pri" disabled={job.busy || !files.length} onClick={() => void go()}>
            <i>▶</i>Forge weapon
          </button>
          <div className="progress">
            <div style={{ width: `${Math.round(job.progress * 100)}%` }} />
          </div>
          <pre className="job-log">{job.log.join('\n') || 'Trellis when ComfyUI runs; otherwise the model is carved from the silhouettes.'}</pre>
        </Section>
      </div>
      <div className="outfit-main">
        <Section title="Result">
          {!res && <div className="muted">Clean, watertight, real-size model with the photo projected on it.</div>}
          {res && (
            <>
              <figure className="fig">
                <img src={assetUrl(res.outputs.preview_png_url)} alt="" style={{ maxHeight: 420 }} />
                <figcaption>
                  {res.output_faces.toLocaleString()} faces · {res.holes_closed} holes closed · {res.trellis?.engine}
                </figcaption>
              </figure>
              <div className="row wrap">
                <a className="btn" href={assetUrl(res.outputs.glb_url)} download>
                  .glb
                </a>
                <a className="btn" href={assetUrl(res.outputs.obj_url)} download>
                  .obj
                </a>
                {res.zip_url && (
                  <a className="btn" href={assetUrl(res.zip_url)} download>
                    everything (.zip)
                  </a>
                )}
                <button className="btn" disabled={!projects.length} onClick={() => void postJSON('/api/v1/game/push', { asset: res.wardrobe_glb, slot: 'Artifacts_Jewelry', name: res.name })}>
                  → game
                </button>
              </div>
            </>
          )}
        </Section>
      </div>
    </div>
  );
}

function GameLink({ projects, refresh }: { projects: GameProject[]; refresh: () => void }) {
  const toast = useStore((s) => s.toast);
  const [found, setFound] = useState<GameProject[] | null>(null);
  const [path, setPath] = useState('');
  const [scanning, setScanning] = useState(false);
  const scan = async () => {
    setScanning(true);
    try {
      const r = await engine<{ found: GameProject[] }>('/api/v1/game/detect' + (path ? `?path=${encodeURIComponent(path)}` : ''));
      setFound(r.found);
    } catch (e) {
      toast((e as Error).message, 'err');
    } finally {
      setScanning(false);
    }
  };
  const link = async (p: string) => {
    try {
      const r = await postJSON<GameProject>('/api/v1/game/link', { path: p });
      toast(`${ENGINE_LABEL[r.engine]} project linked: ${r.name}`, 'ok');
      refresh();
      void scan();
    } catch (e) {
      toast((e as Error).message, 'err');
    }
  };
  return (
    <div className="outfit">
      <div className="outfit-col">
        <Section title="Linked games" right={<button className="btn sm" onClick={refresh}>↻</button>}>
          {!projects.length && <div className="muted">No game linked yet. Find your projects below and press Link: assets you forge appear in the running game.</div>}
          {projects.map((p) => (
            <div key={p.id} className="slot-card ok" style={{ padding: 8 }}>
              <div className="slot-head">
                <span>
                  <b>{p.name}</b> · {ENGINE_LABEL[p.engine]}
                </span>
                <span className={`bridge-dot inline ${p.online ? 'b-online' : 'b-offline'}`} title={p.online ? 'the game / editor is listening' : 'open the project to go live'}>
                  <i />
                  {p.online ? 'live' : 'waiting'}
                </span>
              </div>
              <div className="muted small">{p.path}</div>
              {(p.notes || []).map((n) => (
                <div key={n} className="muted small">
                  • {n}
                </div>
              ))}
              <div className="row">
                <button className="btn sm" onClick={() => void engine(`/api/v1/game/link/${p.id}`, { method: 'DELETE' }).then(refresh)}>
                  Unlink
                </button>
              </div>
            </div>
          ))}
        </Section>
        <Section title="Find projects">
          <label className="field">
            Folder (optional, otherwise the usual places are searched)
            <input className="input" value={path} onChange={(e) => setPath(e.target.value)} placeholder="D:\Games\MyProject" />
          </label>
          <div className="row">
            <button className="btn pri" disabled={scanning} onClick={() => void scan()}>
              {scanning ? 'Searching…' : 'Find Unreal / Unity / Godot projects'}
            </button>
            {path && (
              <button className="btn" onClick={() => void link(path)}>
                Link this folder
              </button>
            )}
          </div>
          {found && !found.length && <div className="muted small">Nothing found. Type the project folder above and press Link this folder.</div>}
          {found?.map((f) => (
            <div key={f.path} className="row" style={{ alignItems: 'center' }}>
              <span className="grow">
                <b>{f.name}</b> <span className="muted small">{ENGINE_LABEL[f.engine]} · {f.path}</span>
              </span>
              <button className="btn sm" disabled={f.linked} onClick={() => void link(f.path)}>
                {f.linked ? 'linked' : 'Link'}
              </button>
            </div>
          ))}
        </Section>
      </div>
      <div className="outfit-main">
        <Section title="How it shows up in the game">
          <div className="muted">
            <p>
              <b>Unreal 5</b>: restart the editor once after linking. Tag any actor <code>QualiaSlot_Outer_Top</code> (or another slot) and the newest asset for that slot swaps in, in the level and while you Play. With no tagged actor the garment is attached to the player pawn during Play.
            </p>
            <p>
              <b>Unity</b>: add a <code>QualiaSlot</code> component under your character and set its slot. Works in Edit and Play mode (glTFast is added for .glb).
            </p>
            <p>
              <b>Godot 4</b>: put a node in the group <code>qualia_Outer_Top</code> (or another slot) under your character. The running game loads the .glb straight away.
            </p>
            <p>
              <b>VS Code</b>: the repo's <code>.vscode/mcp.json</code> gives agent mode the factory tools (forge outfit / weapon, push to game, job status).
            </p>
          </div>
        </Section>
      </div>
    </div>
  );
}

export function MeshForge() {
  const [view, setView] = useState<'outfit' | 'weapon' | 'game'>('outfit');
  const [projects, setProjects] = useState<GameProject[]>([]);
  const refresh = () =>
    void engine<{ projects: GameProject[] }>('/api/v1/game/status')
      .then((r) => setProjects(r.projects))
      .catch(() => setProjects([]));
  useEffect(() => {
    refresh();
    const t = setInterval(refresh, 5000);
    return () => clearInterval(t);
  }, []);
  return (
    <div className="mesh-forge">
      <div className="row" style={{ marginBottom: 10 }}>
        {(
          [
            ['outfit', 'Outfit → wearable 3D'],
            ['weapon', 'Weapon / prop → 3D'],
            ['game', `Game Link${projects.length ? ` (${projects.length})` : ''}`],
          ] as const
        ).map(([k, l]) => (
          <button key={k} className={`btn ${view === k ? 'pri' : ''}`} onClick={() => setView(k)}>
            {l}
          </button>
        ))}
      </div>
      {view === 'outfit' && <OutfitTo3D projects={projects} />}
      {view === 'weapon' && <WeaponTo3D projects={projects} />}
      {view === 'game' && <GameLink projects={projects} refresh={refresh} />}
    </div>
  );
}
