// Module C — Visual asset browser, category × status filter matrix, detail
// inspector with live Objective Information JSON, commit flow.
import { useMemo, useState } from 'react';
import { useStore } from '../store/store';
import { CATEGORIES, STATUSES, type Asset, type Category, type Status } from '../types';
import { buildObjectiveInfo } from '../lib/syntax';
import { createIdeaAsset, rerenderAsset, runWorkAll, submitToComfy } from '../lib/pipeline';
import { exportAllZip, exportDataTable } from '../lib/exporters';
import { AssetPreview3D, Section, StatusBadge, TagChip, useTagDrop } from './common';
import { ExportBar } from './Forge3D';
import { WORKFLOW_INFO, type WorkflowId } from '../services/comfyWorkflows';
import { PRESET_INFO } from '../lib/pbr';

function AssetCard({ asset, selected, onClick }: { asset: Asset; selected: boolean; onClick: () => void }) {
  const drop = useTagDrop(asset.id);
  const staging = asset.status !== 'Engine_Committed';
  return (
    <div className={`asset-card ${staging ? 'staging' : 'committed'} st-${asset.status} ${selected ? 'selected' : ''} ${drop.over ? 'drop-over' : ''}`} onClick={onClick} {...drop.props} title={staging ? 'Unverified Staging Asset — drop tags here' : 'Engine committed'}>
      <div className="card-thumb checker">{asset.conceptImage ? <img src={asset.conceptImage} alt="" /> : <span className="ii-icon">💡</span>}</div>
      <div className="card-body">
        <div className="card-title">{asset.displayName}</div>
        <div className="card-id">{asset.id}</div>
        <div className="row between">
          <span className="cat">{asset.category}</span>
          <StatusBadge status={asset.status} />
        </div>
        <div className="chips">
          {asset.tags.slice(0, 5).map((t) => (
            <TagChip key={t} uid={t} small />
          ))}
          {asset.tags.length > 5 && <span className="muted tiny">+{asset.tags.length - 5}</span>}
        </div>
      </div>
      {staging && asset.status !== 'Idea' && <div className="staging-ribbon">UNVERIFIED STAGING</div>}
    </div>
  );
}

function Inspector({ asset }: { asset: Asset }) {
  const tags = useStore((s) => s.tags);
  const updateAsset = useStore((s) => s.updateAsset);
  const removeTagFromAsset = useStore((s) => s.removeTagFromAsset);
  const commitAsset = useStore((s) => s.commitAsset);
  const setStatus = useStore((s) => s.setStatus);
  const removeAsset = useStore((s) => s.removeAsset);
  const renameAssetId = useStore((s) => s.renameAssetId);
  const setTab = useStore((s) => s.setTab);
  const toast = useStore((s) => s.toast);
  const bridgeState = useStore((s) => s.bridgeState);
  const [tris, setTris] = useState(asset.triCount ?? 0);
  const [busy, setBusy] = useState('');
  const [view, setView] = useState<'json' | 'maps' | 'log' | 'comfy'>('json');
  const [idDraft, setIdDraft] = useState(asset.id);
  const [jsonDraft, setJsonDraft] = useState<string | null>(null);
  const drop = useTagDrop(asset.id);
  const info = useMemo(() => buildObjectiveInfo({ ...asset, triCount: tris || asset.triCount }, tags), [asset, tags, tris]);
  const json = JSON.stringify(info, null, 2);

  const run = async (label: string, fn: () => Promise<void>) => {
    setBusy(label);
    try {
      await fn();
    } catch (e) {
      toast(`${label} failed: ${(e as Error).message}`, 'err');
    } finally {
      setBusy('');
    }
  };

  const applyJson = () => {
    if (jsonDraft == null) return;
    try {
      const j = JSON.parse(jsonDraft) as Record<string, unknown>;
      const known = new Set(Object.keys(info));
      const extra: Record<string, unknown> = { ...(asset.overrides.extra ?? {}) };
      for (const [k, v] of Object.entries(j)) if (!known.has(k)) extra[k] = v;
      updateAsset(asset.id, (a) => ({
        overrides: {
          ...a.overrides,
          display_name: typeof j.display_name === 'string' ? j.display_name : a.overrides.display_name,
          flavor_text: typeof j.flavor_text === 'string' ? j.flavor_text : a.overrides.flavor_text,
          rarity: typeof j.rarity === 'string' ? j.rarity : a.overrides.rarity,
          extra,
        },
        syntax: a.syntax && Array.isArray(j.mechanical_hooks)
          ? {
              ...a.syntax,
              hooks: a.syntax.hooks.map((h) => {
                const key = tags.find((t) => t.uid === h.tagUid)?.key;
                const m = (j.mechanical_hooks as { hook_id: string; trigger: string; chance: number; magnitude: number; duration_s: number }[]).find((x) => x.hook_id === key);
                return m ? { ...h, trigger: m.trigger ?? h.trigger, chance: +m.chance || h.chance, magnitude: +m.magnitude || h.magnitude, duration_s: +m.duration_s || h.duration_s } : h;
              }),
            }
          : a.syntax,
      }));
      setJsonDraft(null);
      toast('JSON overrides applied', 'ok');
    } catch (e) {
      toast(`Invalid JSON: ${(e as Error).message}`, 'err');
    }
  };

  return (
    <div className={`inspector ${asset.status !== 'Engine_Committed' ? 'staging' : 'committed'}`}>
      <div className="insp-head">
        <div>
          <input className="input title-input" value={asset.overrides.display_name ?? asset.displayName} onChange={(e) => updateAsset(asset.id, (a) => ({ overrides: { ...a.overrides, display_name: e.target.value } }))} />
          <div className="row">
            <input className="input mono sm" value={idDraft} onChange={(e) => setIdDraft(e.target.value)} />
            {idDraft !== asset.id && (
              <button className="btn xs" onClick={() => (renameAssetId(asset.id, idDraft) ? toast('asset_id renamed', 'ok') : toast('ID invalid or taken', 'warn'))}>
                Rename ID
              </button>
            )}
          </div>
        </div>
        <StatusBadge status={asset.status} />
      </div>
      <div className="insp-preview">
        {asset.status === 'Idea' && !asset.silhouette.length ? (
          <div className="empty">
            Idea only — press <b>⚡ WORK</b> to compile concept, mesh, PBR and JSON.
            <button className="btn primary" onClick={() => void runWorkAll()}>⚡ WORK</button>
          </div>
        ) : (
          <AssetPreview3D asset={asset} onTris={setTris} />
        )}
        {asset.conceptImage && <img className="insp-concept checker" src={asset.conceptImage} alt="concept" />}
      </div>
      <div className="row wrap actions">
        <button className="btn commit" disabled={asset.status === 'Engine_Committed' || asset.status === 'Idea'} onClick={() => commitAsset(asset.id)}>
          ✔ Commit to Game DB
        </button>
        <button className="btn" disabled={asset.status !== 'In_Staging'} onClick={() => setStatus(asset.id, '3D_Ready')}>
          Mark 3D Ready
        </button>
        <button className="btn" disabled={!!busy} onClick={() => void run('Re-render', () => rerenderAsset(asset.id))}>
          {busy === 'Re-render' ? '…' : '↻ Re-render'}
        </button>
        <button className="btn" disabled={!!busy} onClick={() => void run('Re-roll', () => rerenderAsset(asset.id, true))}>
          {busy === 'Re-roll' ? '…' : '🎲 Re-roll variant'}
        </button>
        <button className="btn" onClick={() => setTab('forge')}>Tweak in 3D Forge</button>
        <button className="btn" onClick={() => setTab('weaver')}>Thread-Weaver</button>
        <button className="btn danger" onClick={() => { if (confirm(`Delete ${asset.id}?`)) removeAsset(asset.id); }}>Delete</button>
      </div>
      <ExportBar asset={asset} />
      <div className="field-grid">
        <label>
          Category
          <select className="input" value={asset.category} onChange={(e) => updateAsset(asset.id, { category: e.target.value as Category })}>
            {CATEGORIES.map((c) => <option key={c}>{c}</option>)}
          </select>
        </label>
        <label>
          Rarity
          <select className="input" value={info.rarity} onChange={(e) => updateAsset(asset.id, (a) => ({ overrides: { ...a.overrides, rarity: e.target.value } }))}>
            {['Common', 'Uncommon', 'Rare', 'Epic', 'Legendary'].map((r) => <option key={r}>{r}</option>)}
          </select>
        </label>
        <label>
          PBR preset
          <select className="input" value={asset.pbr.preset} onChange={(e) => updateAsset(asset.id, (a) => ({ pbr: { ...a.pbr, preset: e.target.value as typeof a.pbr.preset, baseColor: PRESET_INFO[e.target.value as typeof a.pbr.preset].base, emissiveColor: PRESET_INFO[e.target.value as typeof a.pbr.preset].emissive, sourceImage: undefined, maps: undefined } }))}>
            {Object.entries(PRESET_INFO).map(([k, v]) => <option key={k} value={k}>{v.label}</option>)}
          </select>
        </label>
        <label>
          Status
          <select className="input" value={asset.status} onChange={(e) => setStatus(asset.id, e.target.value as Status)}>
            {STATUSES.map((s) => <option key={s}>{s}</option>)}
          </select>
        </label>
      </div>
      <label className="field">
        Flavor text
        <textarea className="input" rows={2} value={info.flavor_text} onChange={(e) => updateAsset(asset.id, (a) => ({ overrides: { ...a.overrides, flavor_text: e.target.value } }))} />
      </label>
      <div className={`tag-drop ${drop.over ? 'over' : ''}`} {...drop.props}>
        <div className="muted small">Tags — drag from the Concept Forge to wire into JSON &amp; ontology</div>
        <div className="chips">
          {asset.tags.map((t) => (
            <TagChip key={t} uid={t} onRemove={() => removeTagFromAsset(asset.id, t)} />
          ))}
          {!asset.tags.length && <span className="muted small">Drop tags here</span>}
        </div>
      </div>
      {asset.syntax?.hooks.length ? (
        <div className="hooks">
          <div className="muted small">Mechanical hooks</div>
          {asset.syntax.hooks.filter((h) => asset.tags.includes(h.tagUid)).map((h) => (
            <div key={h.tagUid} className="hook-row">
              <TagChip uid={h.tagUid} small />
              <select className="input xs" value={h.trigger} onChange={(e) => updateAsset(asset.id, (a) => ({ syntax: { ...a.syntax!, hooks: a.syntax!.hooks.map((x) => (x.tagUid === h.tagUid ? { ...x, trigger: e.target.value } : x)) } }))}>
                {['on_hit', 'on_critical_hit', 'on_kill', 'on_block', 'on_equip', 'on_heavy_attack', 'on_damage_taken', 'on_cast', 'on_dodge', 'passive', h.trigger].filter((v, i, arr) => arr.indexOf(v) === i).map((t) => <option key={t}>{t}</option>)}
              </select>
              <label className="tiny">mag <input className="input xs" type="number" value={h.magnitude} onChange={(e) => updateAsset(asset.id, (a) => ({ syntax: { ...a.syntax!, hooks: a.syntax!.hooks.map((x) => (x.tagUid === h.tagUid ? { ...x, magnitude: +e.target.value } : x)) } }))} /></label>
              <label className="tiny">dur <input className="input xs" type="number" value={h.duration_s} onChange={(e) => updateAsset(asset.id, (a) => ({ syntax: { ...a.syntax!, hooks: a.syntax!.hooks.map((x) => (x.tagUid === h.tagUid ? { ...x, duration_s: +e.target.value } : x)) } }))} /></label>
              <label className="tiny">chance <input className="input xs" type="number" step={0.05} min={0} max={1} value={h.chance} onChange={(e) => updateAsset(asset.id, (a) => ({ syntax: { ...a.syntax!, hooks: a.syntax!.hooks.map((x) => (x.tagUid === h.tagUid ? { ...x, chance: +e.target.value } : x)) } }))} /></label>
            </div>
          ))}
        </div>
      ) : null}
      <div className="subtabs small">
        {(['json', 'maps', 'comfy', 'log'] as const).map((v) => (
          <button key={v} className={`subtab ${view === v ? 'active' : ''}`} onClick={() => setView(v)}>
            {v === 'json' ? 'Objective Information JSON' : v === 'maps' ? 'PBR maps' : v === 'comfy' ? 'ComfyUI' : 'History'}
          </button>
        ))}
      </div>
      {view === 'json' && (
        <div className="json-wrap">
          <textarea className="json" spellCheck={false} value={jsonDraft ?? json} onChange={(e) => setJsonDraft(e.target.value)} />
          <div className="row">
            <button className="btn sm" disabled={jsonDraft == null} onClick={applyJson}>Apply JSON edits</button>
            <button className="btn sm" disabled={jsonDraft == null} onClick={() => setJsonDraft(null)}>Revert</button>
            <button className="btn sm" onClick={() => { void navigator.clipboard?.writeText(json); toast('JSON copied', 'ok'); }}>Copy</button>
          </div>
        </div>
      )}
      {view === 'maps' && (
        <div className="map-strip">
          {asset.pbr.maps ? Object.entries(asset.pbr.maps).map(([k, v]) => (
            <div key={k} className="map-card"><img src={v} alt={k} /><span className="small">{k}</span></div>
          )) : <div className="empty">Maps generate during ⚡ WORK (stage 2).</div>}
        </div>
      )}
      {view === 'comfy' && (
        <div className="comfy-list">
          <div className="muted small">ComfyUI {bridgeState.comfy} — payloads are prepared in stage 2 and can be queued any time.</div>
          {(Object.keys(WORKFLOW_INFO) as WorkflowId[]).map((w) => (
            <div key={w} className="row between">
              <span className="small">{WORKFLOW_INFO[w].label}</span>
              <button className="btn xs" disabled={bridgeState.comfy !== 'online' || (WORKFLOW_INFO[w].needsImage && !asset.conceptImage)} onClick={() => submitToComfy(asset.id, w)}>Queue</button>
            </div>
          ))}
          {asset.comfyResults?.map((r, i) => (
            <div key={i} className="comfy-res">
              <b>{r.workflow}</b> {r.error ? <span className="err">{r.error}</span> : <span className="muted">{r.promptId}</span>}
              <div className="row wrap">{r.images?.map((src, j) => (src.startsWith('data:') ? <img key={j} src={src} alt="" /> : <a key={j} href={src} target="_blank" rel="noreferrer">{src.split('filename=')[1]?.split('&')[0] ?? 'file'}</a>))}</div>
            </div>
          ))}
          {asset.comfyPayloads && <details><summary className="small">Prepared payloads</summary><pre className="json small">{JSON.stringify(asset.comfyPayloads, null, 2)}</pre></details>}
        </div>
      )}
      {view === 'log' && <pre className="job-log">{asset.log.slice(-60).join('\n')}</pre>}
    </div>
  );
}

export function AssetVault() {
  const assets = useStore((s) => s.assets);
  const tags = useStore((s) => s.tags);
  const selectedId = useStore((s) => s.selectedId);
  const select = useStore((s) => s.select);
  const commitAsset = useStore((s) => s.commitAsset);
  const toast = useStore((s) => s.toast);
  const [cat, setCat] = useState<Category | null>(null);
  const [status, setStatusF] = useState<Status | null>(null);
  const [q, setQ] = useState('');
  const [tagFilter, setTagFilter] = useState<string>('');
  const [newIdea, setNewIdea] = useState('');

  const counts = useMemo(() => {
    const m = new Map<string, number>();
    for (const a of assets) m.set(`${a.category}|${a.status}`, (m.get(`${a.category}|${a.status}`) ?? 0) + 1);
    return m;
  }, [assets]);

  const filtered = useMemo(() => {
    const ql = q.toLowerCase();
    return assets.filter(
      (a) =>
        (!cat || a.category === cat) &&
        (!status || a.status === status) &&
        (!tagFilter || a.tags.includes(tagFilter)) &&
        (!ql || a.id.includes(ql) || a.displayName.toLowerCase().includes(ql) || a.sourceText.toLowerCase().includes(ql) || a.tags.some((t) => tags.find((x) => x.uid === t)?.key.includes(ql))),
    );
  }, [assets, cat, status, q, tagFilter, tags]);

  const selected = assets.find((a) => a.id === selectedId) ?? null;
  const stagingIds = assets.filter((a) => a.status === 'In_Staging' || a.status === '3D_Ready').map((a) => a.id);

  return (
    <div className="vault">
      <div className="vault-left">
        <Section
          title="Filter Matrix"
          right={
            <button className="btn xs" onClick={() => { setCat(null); setStatusF(null); setTagFilter(''); setQ(''); }}>
              Reset
            </button>
          }
        >
          <table className="matrix">
            <thead>
              <tr>
                <th />
                {STATUSES.map((s) => (
                  <th key={s} className={status === s ? 'on' : ''} onClick={() => setStatusF(status === s ? null : s)}>
                    {s.replace('_', ' ')}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {CATEGORIES.map((c) => (
                <tr key={c}>
                  <th className={cat === c ? 'on' : ''} onClick={() => setCat(cat === c ? null : c)}>
                    {c}
                  </th>
                  {STATUSES.map((s) => {
                    const n = counts.get(`${c}|${s}`) ?? 0;
                    return (
                      <td key={s} className={`${cat === c && status === s ? 'on' : ''} ${n ? 'has' : ''}`} onClick={() => { setCat(c); setStatusF(s); }}>
                        {n || '·'}
                      </td>
                    );
                  })}
                </tr>
              ))}
            </tbody>
          </table>
          <div className="row">
            <input className="input grow" placeholder="Search id, name, tag…" value={q} onChange={(e) => setQ(e.target.value)} />
            <select className="input sm" value={tagFilter} onChange={(e) => setTagFilter(e.target.value)}>
              <option value="">Any tag</option>
              {tags.map((t) => <option key={t.uid} value={t.uid}>{t.key}</option>)}
            </select>
          </div>
        </Section>
        <div className="row wrap vault-actions">
          <input className="input grow" placeholder="+ New idea (text) → Idea asset" value={newIdea} onChange={(e) => setNewIdea(e.target.value)} onKeyDown={(e) => { if (e.key === 'Enter' && newIdea.trim()) { const a = createIdeaAsset(newIdea.trim()); select(a.id); setNewIdea(''); } }} />
          <button className="btn" disabled={!stagingIds.length} onClick={() => { stagingIds.forEach((id) => commitAsset(id)); toast(`${stagingIds.length} assets committed`, 'ok'); }}>
            ✔ Commit all staged ({stagingIds.length})
          </button>
          <button className="btn" onClick={() => exportDataTable(assets.filter((a) => a.status !== 'Idea'), tags, 'csv')}>UE DataTable CSV</button>
          <button className="btn" onClick={() => exportDataTable(assets.filter((a) => a.status !== 'Idea'), tags, 'json')}>UE DataTable JSON</button>
          <button className="btn" onClick={() => void exportAllZip(assets.filter((a) => a.status !== 'Idea'), tags)}>⬇ Whole DB .zip</button>
        </div>
        <div className="asset-grid">
          {filtered.map((a) => (
            <AssetCard key={a.id} asset={a} selected={a.id === selectedId} onClick={() => select(a.id)} />
          ))}
          {!filtered.length && <div className="empty">No assets match.</div>}
        </div>
      </div>
      <div className="vault-right">{selected ? <Inspector key={selected.id} asset={selected} /> : <div className="empty">Select an asset to inspect. Dashed border = Unverified Staging Asset · solid = committed.</div>}</div>
    </div>
  );
}
