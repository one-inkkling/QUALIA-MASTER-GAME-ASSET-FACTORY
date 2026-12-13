import { useEffect, useState } from 'react';
import { useStore, type Tab } from './store/store';
import { api } from './services/AssetPipelineAPI';
import { runWorkAll, regenerateMaps } from './lib/pipeline';
import { seedProject } from './data/samples';
import type { BridgeId } from './types';
import { PipelineView } from './components/PipelineView';
import { ConceptStudio } from './components/ConceptStudio';
import { Forge3D } from './components/Forge3D';
import { ThreadWeaver } from './components/ThreadWeaver';
import { AssetVault } from './components/AssetVault';
import { OntologyGraph } from './components/OntologyGraph';
import { BridgesPanel } from './components/BridgesPanel';
import { OutfitForge } from './components/OutfitForge';
import { AvatarForge } from './components/AvatarForge';
import { MeshForge } from './components/MeshForge';
import { ConceptForge } from './components/ConceptForge';
import { JobQueue } from './components/JobQueue';

const TABS: { id: Tab; label: string; hint: string }[] = [
  { id: 'pipeline', label: 'Inbox & Pipeline', hint: 'Idea & sketch inbox, autonomous job queue' },
  { id: 'concept', label: 'A · Concept Studio', hint: 'Reference board, box-sheet slicer, sketch canvas' },
  { id: 'forge', label: 'B · 3D Forge', hint: 'Extruder, push/pull blockout, exports' },
  { id: 'weaver', label: 'B3 · Thread-Weaver', hint: 'Apparel & PBR texture generator' },
  { id: 'vault', label: 'C · Asset Vault', hint: 'Browser, filter matrix, Objective Information JSON' },
  { id: 'graph', label: 'C · Ontology Graph', hint: 'Node graph of assets ↔ tags' },
  { id: 'outfit', label: 'E · Outfit Forge', hint: 'Photo → 9-slot breakdown → Trellis 3D → Blender, patterns, Night Shift' },
  { id: 'mesh', label: 'G · Mesh Forge', hint: 'Photos → wearable 3D garments with real cut-outs, weapons, live Game Link (UE5 / Unity / Godot)' },
  { id: 'avatar', label: 'F · Avatar Forge', hint: 'Live control of the Blender human & creature engines' },
  { id: 'bridges', label: 'D · API Bridges', hint: 'ComfyUI, Unreal MCP, LLM, Python compiler' },
];

const BRIDGE_LABEL: Record<BridgeId, string> = { comfy: 'ComfyUI', unreal: 'UE5 MCP', llm: 'LLM', compiler: 'Py Compiler' };

function useBridgeHealth() {
  const setBridgeState = useStore((s) => s.setBridgeState);
  const bridges = useStore((s) => s.bridges);
  useEffect(() => {
    let alive = true;
    const check = async () => {
      for (const id of ['comfy', 'unreal', 'llm', 'compiler'] as BridgeId[]) {
        const prev = useStore.getState().bridgeState[id];
        if (prev === 'unknown') setBridgeState(id, 'checking');
        const st = await api.health(id);
        if (alive) setBridgeState(id, st);
      }
    };
    check();
    const t = setInterval(check, 15000);
    return () => {
      alive = false;
      clearInterval(t);
    };
  }, [bridges.comfyUrl, bridges.unrealUrl, bridges.llmUrl, bridges.compilerUrl, bridges.llmApiKey, setBridgeState]);
}

/** Background worker: any staged asset missing PBR maps (e.g. after a material tag drop) gets them regenerated. */
function useMapsWorker() {
  const pending = useStore((s) => s.assets.filter((a) => a.status !== 'Idea' && !a.pbr.maps).map((a) => a.id).join(','));
  useEffect(() => {
    if (!pending) return;
    let cancelled = false;
    (async () => {
      for (const id of pending.split(',')) {
        if (cancelled) return;
        await regenerateMaps(id);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [pending]);
}

export default function App() {
  const tab = useStore((s) => s.tab);
  const setTab = useStore((s) => s.setTab);
  const running = useStore((s) => s.running);
  const hydrated = useStore((s) => s.hydrated);
  const seeded = useStore((s) => s.seeded);
  const toasts = useStore((s) => s.toasts);
  const dismissToast = useStore((s) => s.dismissToast);
  const bridgeState = useStore((s) => s.bridgeState);
  const inboxCount = useStore((s) => s.inbox.filter((i) => i.status === 'queued' || i.status === 'error').length);
  const ideaCount = useStore((s) => s.assets.filter((a) => a.status === 'Idea').length);
  const stagingCount = useStore((s) => s.assets.filter((a) => a.status === 'In_Staging' || a.status === '3D_Ready').length);
  const activeJob = useStore((s) => s.jobs.find((j) => j.stage !== 'done' && j.stage !== 'error'));
  const [showQueue, setShowQueue] = useState(false);
  const [forgeOpen, setForgeOpen] = useState(true);

  useBridgeHealth();
  useMapsWorker();

  useEffect(() => {
    if (hydrated && !seeded) seedProject();
  }, [hydrated, seeded]);

  const queued = inboxCount + ideaCount;
  const sidebarTabs: Tab[] = ['vault', 'graph', 'pipeline', 'forge', 'weaver'];

  return (
    <div className="app">
      <header className="topbar">
        <div className="brand">
          <span className="logo">◆</span>
          <div>
            <div className="brand-title">QUALIA</div>
            <div className="brand-sub">Master Game Asset Factory &amp; Pipeline Studio</div>
          </div>
        </div>
        <button
          className={`work-btn ${running ? 'running' : ''}`}
          onClick={() => {
            setShowQueue(true);
            void runWorkAll();
          }}
          disabled={running || !hydrated}
          title="Runs the 4-stage compiler on every queued inbox item and Idea asset"
        >
          <span className="bolt">⚡</span>
          <span>{running ? 'WORKING…' : 'WORK / AUTO-BUILD ALL'}</span>
          <span className="work-count">{queued}</span>
        </button>
        <button className="queue-btn" onClick={() => setShowQueue((v) => !v)}>
          Job Queue
          {activeJob ? <span className="pulse" /> : null}
          {stagingCount > 0 && <span className="pill">{stagingCount} staged</span>}
        </button>
        <div className="bridges">
          {(Object.keys(BRIDGE_LABEL) as BridgeId[]).map((id) => (
            <button key={id} className={`bridge-dot b-${bridgeState[id]}`} onClick={() => setTab('bridges')} title={`${BRIDGE_LABEL[id]}: ${bridgeState[id]}${bridgeState[id] === 'offline' ? ' (browser fallback active)' : ''}`}>
              <i />
              {BRIDGE_LABEL[id]}
            </button>
          ))}
        </div>
      </header>
      <nav className="tabs">
        {TABS.map((t) => (
          <button key={t.id} className={`tab ${tab === t.id ? 'active' : ''}`} onClick={() => setTab(t.id)} title={t.hint}>
            {t.label}
          </button>
        ))}
        {sidebarTabs.includes(tab) && (
          <button className="tab tab-right" onClick={() => setForgeOpen((v) => !v)}>
            {forgeOpen ? 'Hide' : 'Show'} Concept Forge
          </button>
        )}
      </nav>
      <div className="body">
        <main className="main">
          {!hydrated ? (
            <div className="empty">Loading project…</div>
          ) : (
            <>
              {tab === 'pipeline' && <PipelineView />}
              {tab === 'concept' && <ConceptStudio />}
              {tab === 'forge' && <Forge3D />}
              {tab === 'weaver' && <ThreadWeaver />}
              {tab === 'vault' && <AssetVault />}
              {tab === 'graph' && <OntologyGraph />}
              {tab === 'outfit' && <OutfitForge />}
              {tab === 'avatar' && <AvatarForge />}
              {tab === 'mesh' && <MeshForge />}
              {tab === 'bridges' && <BridgesPanel />}
            </>
          )}
        </main>
        {forgeOpen && sidebarTabs.includes(tab) && <ConceptForge />}
      </div>
      {showQueue && <JobQueue onClose={() => setShowQueue(false)} />}
      <div className="toasts">
        {toasts.map((t) => (
          <div key={t.id} className={`toast toast-${t.kind}`} onClick={() => dismissToast(t.id)}>
            {t.text}
          </div>
        ))}
      </div>
    </div>
  );
}
