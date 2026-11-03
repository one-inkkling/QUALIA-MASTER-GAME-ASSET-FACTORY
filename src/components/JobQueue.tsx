import { useState } from 'react';
import { useStore } from '../store/store';
import type { Job, StageName } from '../types';

const STAGES: { id: StageName; label: string }[] = [
  { id: 'concept', label: '1 Concept & Silhouette' },
  { id: 'mesh_pbr', label: '2 Mesh & PBR' },
  { id: 'syntax', label: '3 OI Syntax' },
  { id: 'staging', label: '4 Staging' },
];

export function StageChips({ job }: { job: Job }) {
  const idx = STAGES.findIndex((s) => s.id === job.stage);
  return (
    <div className="stage-chips">
      {STAGES.map((s, i) => {
        const state = job.stage === 'done' ? 'done' : job.stage === 'error' ? (i <= Math.max(0, idx) ? 'err' : 'idle') : i < idx ? 'done' : i === idx ? 'active' : 'idle';
        return (
          <span key={s.id} className={`stage-chip sc-${state}`}>
            {s.label}
          </span>
        );
      })}
    </div>
  );
}

export function JobCard({ job }: { job: Job }) {
  const [open, setOpen] = useState(job.stage !== 'done');
  const select = useStore((s) => s.select);
  const setTab = useStore((s) => s.setTab);
  return (
    <div className={`job job-${job.stage}`}>
      <div className="job-head" onClick={() => setOpen((v) => !v)}>
        <span className="job-title">{job.title}</span>
        <span className="job-stage">{job.stage}</span>
      </div>
      <StageChips job={job} />
      <div className="progress">
        <div style={{ width: `${Math.round(job.progress * 100)}%` }} />
      </div>
      {open && (
        <pre className="job-log">
          {job.log.slice(-40).join('\n')}
        </pre>
      )}
      {job.assetIds.length > 0 && (
        <div className="job-assets">
          {job.assetIds.map((id) => (
            <button
              key={id}
              className="link"
              onClick={() => {
                select(id);
                setTab('vault');
              }}
            >
              {id}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

export function JobQueue({ onClose }: { onClose: () => void }) {
  const jobs = useStore((s) => s.jobs);
  const clearJobs = useStore((s) => s.clearJobs);
  const running = useStore((s) => s.running);
  const list = [...jobs].reverse();
  return (
    <aside className="drawer">
      <header className="drawer-head">
        <h3>Autonomous Job Queue {running && <span className="pulse" />}</h3>
        <div className="row">
          <button className="btn sm" onClick={clearJobs}>
            Clear finished
          </button>
          <button className="btn sm" onClick={onClose}>
            ✕
          </button>
        </div>
      </header>
      <div className="drawer-body">
        {list.length === 0 && <div className="empty">No jobs yet. Press ⚡ WORK to compile everything in the inbox.</div>}
        {list.map((j) => (
          <JobCard key={j.id} job={j} />
        ))}
      </div>
    </aside>
  );
}
