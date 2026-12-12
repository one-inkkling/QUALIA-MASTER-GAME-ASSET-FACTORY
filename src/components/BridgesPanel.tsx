// Module D — API Bridges: ComfyUI headless, Unreal Engine 5 MCP, LLM, Python compiler.
import { useMemo, useState } from 'react';
import { useStore } from '../store/store';
import { api } from '../services/AssetPipelineAPI';
import { WORKFLOW_INFO, type WorkflowId } from '../services/comfyWorkflows';
import { buildObjectiveInfo } from '../lib/syntax';
import { submitToComfy } from '../lib/pipeline';
import { pushAssetToUnreal } from '../lib/actions';
import type { BridgeId, BridgeState } from '../types';
import { AssetPicker, Section } from './common';

function Dot({ s }: { s: BridgeState }) {
  return <span className={`bridge-dot inline b-${s}`}><i />{s}</span>;
}

export function BridgesPanel() {
  const bridges = useStore((s) => s.bridges);
  const setBridges = useStore((s) => s.setBridges);
  const bridgeState = useStore((s) => s.bridgeState);
  const setBridgeState = useStore((s) => s.setBridgeState);
  const log = useStore((s) => s.bridgeLog);
  const assets = useStore((s) => s.assets);
  const tags = useStore((s) => s.tags);
  const selectedId = useStore((s) => s.selectedId);
  const select = useStore((s) => s.select);
  const toast = useStore((s) => s.toast);
  const [wf, setWf] = useState<WorkflowId>('text_to_concept');
  const [tools, setTools] = useState<{ name: string; description?: string }[] | null>(null);
  const asset = assets.find((a) => a.id === selectedId) ?? assets.find((a) => a.status !== 'Idea') ?? null;

  const test = async (id: BridgeId) => {
    setBridgeState(id, 'checking');
    const st = await api.health(id);
    setBridgeState(id, st);
    toast(`${id}: ${st}`, st === 'online' ? 'ok' : 'warn');
  };

  const comfyPreview = useMemo(() => {
    if (!asset) return '';
    return JSON.stringify(api.buildComfyPayload(wf, { prompt: `${asset.displayName}, ${asset.sourceText}`, seed: asset.pbr.seed, prefix: asset.id, imageName: `${asset.id}_input.png` }), null, 2);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [asset?.id, wf, bridges.comfyUrl]);

  const uePreview = useMemo(() => {
    if (!asset) return '';
    const info = buildObjectiveInfo(asset, tags);
    return JSON.stringify(api.unrealPreview({ assetId: asset.id, glbPath: `${bridges.exportDir}/${asset.id}.glb`, objectiveInfo: info }), null, 2);
  }, [asset, tags, bridges.exportDir, bridges.unrealTool, bridges.unrealContentPath]);

  return (
    <div className="bridges-grid">
      <div className="col">
        <Section title="ComfyUI Headless API" right={<Dot s={bridgeState.comfy} />}>
          <label className="field">Base URL<input className="input" value={bridges.comfyUrl} onChange={(e) => setBridges({ comfyUrl: e.target.value })} /></label>
          <div className="row wrap">
            <button className="btn sm" onClick={() => void test('comfy')}>Test /system_stats</button>
            <label className="check"><input type="checkbox" checked={bridges.autoSubmitComfy} onChange={(e) => setBridges({ autoSubmitComfy: e.target.checked })} /> Auto-submit during ⚡ WORK</label>
          </div>
          <p className="muted small">Start ComfyUI with <code>--enable-cors-header "*"</code> (or <code>--enable-cors-header http://localhost:5173</code>) so the browser can call <code>/prompt</code>, <code>/upload/image</code>, <code>/history</code>, <code>/view</code>.</p>
          <div className="row">
            <AssetPicker value={asset?.id ?? null} onChange={select} />
            <select className="input" value={wf} onChange={(e) => setWf(e.target.value as WorkflowId)}>
              {(Object.keys(WORKFLOW_INFO) as WorkflowId[]).map((w) => <option key={w} value={w}>{WORKFLOW_INFO[w].label}</option>)}
            </select>
          </div>
          <p className="muted small">{WORKFLOW_INFO[wf].description}</p>
          <pre className="json small tall">{comfyPreview}</pre>
          <div className="row">
            <button className="btn primary sm" disabled={!asset || bridgeState.comfy !== 'online'} onClick={() => asset && submitToComfy(asset.id, wf)}>Queue on ComfyUI</button>
            <button className="btn sm" onClick={() => { void navigator.clipboard?.writeText(comfyPreview); toast('Workflow JSON copied', 'ok'); }}>Copy JSON</button>
          </div>
        </Section>
        <Section title="Python Asset Compiler (FastAPI + OpenCV + trimesh)" right={<Dot s={bridgeState.compiler} />}>
          <label className="field">Server URL<input className="input" value={bridges.compilerUrl} onChange={(e) => setBridges({ compilerUrl: e.target.value })} /></label>
          <label className="field">Export dir (used for GLB paths sent to Unreal)<input className="input" value={bridges.exportDir} onChange={(e) => setBridges({ exportDir: e.target.value })} /></label>
          <div className="row wrap">
            <button className="btn sm" onClick={() => void test('compiler')}>Test /health</button>
            <label className="check"><input type="checkbox" checked={bridges.usePythonCompiler} onChange={(e) => setBridges({ usePythonCompiler: e.target.checked })} /> Use for sheet slicing when online</label>
          </div>
          <pre className="code small">{`cd server
pip install -r requirements.txt
python asset_compiler_server.py      # → http://127.0.0.1:8717
# batch: python asset_compiler_server.py --batch ./sketches --out ./exports`}</pre>
        </Section>
      </div>
      <div className="col">
        <Section title="Unreal Engine 5 MCP Bridge (JSON-RPC)" right={<Dot s={bridgeState.unreal} />}>
          <label className="field">MCP endpoint<input className="input" value={bridges.unrealUrl} onChange={(e) => setBridges({ unrealUrl: e.target.value })} /></label>
          <div className="field-grid">
            <label>Tool name<input className="input" value={bridges.unrealTool} onChange={(e) => setBridges({ unrealTool: e.target.value })} /></label>
            <label>Content path<input className="input" value={bridges.unrealContentPath} onChange={(e) => setBridges({ unrealContentPath: e.target.value })} /></label>
          </div>
          <div className="row wrap">
            <button className="btn sm" onClick={() => void test('unreal')}>Test initialize</button>
            <button className="btn sm" onClick={async () => { try { setTools(await api.mcpListTools()); } catch (e) { toast(`tools/list failed: ${(e as Error).message}`, 'err'); } }}>tools/list</button>
            <button className="btn primary sm" disabled={!asset} onClick={() => asset && void pushAssetToUnreal(asset.id)}>⇪ Push selected asset</button>
          </div>
          {tools && (
            <div className="chips">
              {tools.map((t) => (
                <button key={t.name} className={`chip ${t.name === bridges.unrealTool ? 'on' : ''}`} title={t.description} onClick={() => setBridges({ unrealTool: t.name })}>{t.name}</button>
              ))}
              {!tools.length && <span className="muted small">Server returned no tools.</span>}
            </div>
          )}
          <p className="muted small">Sends <code>initialize</code> → <code>tools/call</code> with the compiled GLB path (+ base64 when &lt; 8 MB) and the full Objective Information JSON. Works with UE MCP servers exposing <code>import_asset</code>, <code>spawn_actor</code> or <code>execute_python</code> (auto-generates an <code>unreal.AssetImportTask</code> script).</p>
          <pre className="json small tall">{uePreview}</pre>
        </Section>
        <Section title="LLM (OpenAI-compatible: Ollama / LM Studio / vLLM)" right={<Dot s={bridgeState.llm} />}>
          <div className="field-grid">
            <label>Base URL<input className="input" value={bridges.llmUrl} onChange={(e) => setBridges({ llmUrl: e.target.value })} /></label>
            <label>Model<input className="input" value={bridges.llmModel} onChange={(e) => setBridges({ llmModel: e.target.value })} /></label>
          </div>
          <label className="field">API key (optional, stored locally)<input className="input" type="password" value={bridges.llmApiKey} onChange={(e) => setBridges({ llmApiKey: e.target.value })} /></label>
          <div className="row wrap">
            <button className="btn sm" onClick={() => void test('llm')}>Test /models</button>
            <label className="check"><input type="checkbox" checked={bridges.useLlm} onChange={(e) => setBridges({ useLlm: e.target.checked })} /> Enrich flavor text &amp; lore during stage 3</label>
          </div>
          <p className="muted small">Offline → the deterministic rule-based Objective Information Syntax writer is used, so the pipeline never blocks.</p>
        </Section>
        <Section title="Bridge log">
          <div className="bridge-log">
            {[...log].reverse().map((e, i) => (
              <details key={i} className={e.ok ? 'ok' : 'err'}>
                <summary>
                  <span className="mono tiny">{e.at.slice(11, 19)}</span> <b>{e.bridge}</b> {e.message}
                </summary>
                {e.payload !== undefined && <pre className="json small">{JSON.stringify(e.payload, null, 2)}</pre>}
              </details>
            ))}
            {!log.length && <div className="empty small">No bridge traffic yet.</div>}
          </div>
        </Section>
      </div>
    </div>
  );
}
