import { useMemo, useRef, useState } from 'react';
import { useStore } from '../store/store';
import { runWorkAll } from '../lib/pipeline';
import { fileToDataUrl } from '../lib/util';
import type { InboxHint } from '../types';
import { Section, StatusBadge } from './common';
import { JobCard } from './JobQueue';

export function PipelineView() {
  const inbox = useStore((s) => s.inbox);
  const assets = useStore((s) => s.assets);
  const jobs = useStore((s) => s.jobs);
  const running = useStore((s) => s.running);
  const addInbox = useStore((s) => s.addInbox);
  const removeInbox = useStore((s) => s.removeInbox);
  const updateInbox = useStore((s) => s.updateInbox);
  const clearDoneInbox = useStore((s) => s.clearDoneInbox);
  const select = useStore((s) => s.select);
  const setTab = useStore((s) => s.setTab);
  const [text, setText] = useState('');
  const [hint, setHint] = useState<InboxHint>('auto');
  const [labels, setLabels] = useState('');
  const [drag, setDrag] = useState(false);
  const fileRef = useRef<HTMLInputElement>(null);

  const ideas = useMemo(() => assets.filter((a) => a.status === 'Idea'), [assets]);
  const staged = useMemo(() => assets.filter((a) => a.status === 'In_Staging' || a.status === '3D_Ready').slice(-12).reverse(), [assets]);
  const recentJobs = useMemo(() => [...jobs].reverse().slice(0, 8), [jobs]);

  const submitText = () => {
    const lines = text.split('\n').map((l) => l.trim()).filter(Boolean);
    lines.forEach((l) => addInbox({ kind: 'text', text: l, hint: 'auto' }));
    setText('');
  };

  const addFiles = async (files: FileList | File[]) => {
    for (const f of Array.from(files)) {
      if (!f.type.startsWith('image/')) continue;
      const image = await fileToDataUrl(f);
      addInbox({ kind: 'image', text: text.trim() || f.name.replace(/\.[^.]+$/, '').replace(/[_-]+/g, ' '), image, hint, labels: labels || undefined });
    }
    setText('');
  };

  return (
    <div className="pipeline grid-2">
      <div className="col">
        <Section title="Unprocessed Idea & Sketch Inbox" right={<span className="muted">{inbox.filter((i) => i.status !== 'done').length} pending</span>}>
          <div
            className={`dropzone ${drag ? 'over' : ''}`}
            onDragOver={(e) => {
              e.preventDefault();
              setDrag(true);
            }}
            onDragLeave={() => setDrag(false)}
            onDrop={(e) => {
              e.preventDefault();
              setDrag(false);
              void addFiles(e.dataTransfer.files);
            }}
            onPaste={(e) => {
              const files = Array.from(e.clipboardData.files);
              if (files.length) void addFiles(files);
            }}
          >
            <textarea
              className="input idea-input"
              placeholder={'Dump raw ideas — one per line:\nWeeping Obsidian Blade that applies bleed on crit\n3-story cyberpunk hospital modular panels\nNight-Star Bio-Mech Corset\n\n…or drop / paste sketches & reference sheets here'}
              value={text}
              onChange={(e) => setText(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) submitText();
              }}
            />
            <div className="row wrap">
              <button className="btn primary" onClick={submitText} disabled={!text.trim()}>
                + Queue text ideas
              </button>
              <button className="btn" onClick={() => fileRef.current?.click()}>
                + Add sketch / sheet image
              </button>
              <input ref={fileRef} type="file" accept="image/*" multiple hidden onChange={(e) => e.target.files && void addFiles(e.target.files)} />
              <select className="input sm" value={hint} onChange={(e) => setHint(e.target.value as InboxHint)} title="How images should be interpreted">
                <option value="auto">Image: auto-detect</option>
                <option value="reference_sheet">Reference box-sheet (slice)</option>
                <option value="sketch">Single sketch</option>
                <option value="blueprint">Floorplan / blueprint</option>
              </select>
              <input className="input sm grow" placeholder="Slice labels (comma separated, reading order)" value={labels} onChange={(e) => setLabels(e.target.value)} />
            </div>
          </div>
          <div className="inbox-list">
            {inbox.length === 0 && <div className="empty">Inbox empty.</div>}
            {inbox.map((i) => (
              <div key={i.id} className={`inbox-item ii-${i.status}`}>
                {i.image ? <img src={i.image} alt="" /> : <div className="ii-icon">✎</div>}
                <div className="ii-body">
                  <input className="input ghost" value={i.text} onChange={(e) => updateInbox(i.id, { text: e.target.value })} disabled={i.status === 'processing'} />
                  <div className="muted small">
                    {i.kind === 'image' ? `image · ${i.hint}` : 'text idea'} · <b className={`st-${i.status}`}>{i.status}</b>
                    {i.error && <span className="err"> — {i.error}</span>}
                    {i.labels && <span> · labels: {i.labels}</span>}
                  </div>
                  {i.producedAssetIds && (
                    <div className="row wrap">
                      {i.producedAssetIds.map((id) => (
                        <button
                          key={id}
                          className="link"
                          onClick={() => {
                            select(id);
                            setTab('vault');
                          }}
                        >
                          → {id}
                        </button>
                      ))}
                    </div>
                  )}
                </div>
                <div className="col-tight">
                  {i.status !== 'queued' && i.status !== 'processing' && (
                    <button className="btn sm" onClick={() => updateInbox(i.id, { status: 'queued', error: undefined })} title="Re-queue">
                      ↻
                    </button>
                  )}
                  <button className="btn sm" onClick={() => removeInbox(i.id)} disabled={i.status === 'processing'} title="Remove">
                    ✕
                  </button>
                </div>
              </div>
            ))}
          </div>
          <div className="row">
            <button className="btn" onClick={clearDoneInbox}>
              Clear processed
            </button>
          </div>
        </Section>
        <Section title="Idea-stage assets (also compiled by ⚡ WORK)">
          {ideas.length === 0 ? (
            <div className="empty">No Idea-stage assets.</div>
          ) : (
            <div className="mini-cards">
              {ideas.map((a) => (
                <div
                  key={a.id}
                  className="mini-card"
                  onClick={() => {
                    select(a.id);
                    setTab('vault');
                  }}
                >
                  {a.conceptImage ? <img src={a.conceptImage} alt="" /> : <div className="ii-icon">💡</div>}
                  <div>
                    <b>{a.id}</b>
                    <div className="muted small">{a.sourceText}</div>
                  </div>
                </div>
              ))}
            </div>
          )}
        </Section>
      </div>
      <div className="col">
        <Section
          title="Autonomous Batch Engine"
          right={
            <button className="btn work-mini" onClick={() => void runWorkAll()} disabled={running}>
              ⚡ {running ? 'Working…' : 'WORK'}
            </button>
          }
        >
          <ol className="stages-explain">
            <li>
              <b>Concept &amp; Silhouette</b> — parses text into procedural silhouettes, or slices reference sheets (Otsu + contour detection) into transparent PNG cutouts.
            </li>
            <li>
              <b>3D Mesh &amp; PBR</b> — extrudes / inflates / Z-stacks a mesh, generates Normal · Roughness · Height · Metallic · Emissive · AO, prepares ComfyUI payloads.
            </li>
            <li>
              <b>Objective Information Syntax</b> — auto-tags and writes the engine JSON (hooks, lore chain, world interactions, Thread-Weaver specs).
            </li>
            <li>
              <b>Staging</b> — places assets in the Vault with a dashed “Unverified Staging Asset” border for review → Commit to Game DB.
            </li>
          </ol>
          <div className="job-list">
            {recentJobs.length === 0 && <div className="empty">No jobs yet.</div>}
            {recentJobs.map((j) => (
              <JobCard key={j.id} job={j} />
            ))}
          </div>
        </Section>
        <Section title="Staging Area" right={<button className="btn sm" onClick={() => setTab('vault')}>Open Vault →</button>}>
          {staged.length === 0 ? (
            <div className="empty">Nothing in staging yet.</div>
          ) : (
            <div className="staging-strip">
              {staged.map((a) => (
                <button
                  key={a.id}
                  className="stage-thumb staging"
                  onClick={() => {
                    select(a.id);
                    setTab('vault');
                  }}
                  title={a.id}
                >
                  {a.conceptImage && <img src={a.conceptImage} alt="" />}
                  <span>{a.displayName}</span>
                  <StatusBadge status={a.status} />
                </button>
              ))}
            </div>
          )}
        </Section>
      </div>
    </div>
  );
}
