// ─── AssetPipelineAPI — modular bridge layer: ComfyUI, Unreal MCP, LLM, and the
// Python compiler server. Every call degrades gracefully to browser fallbacks. ─
import type { BridgeConfig, BridgeId, BridgeState } from '../types';
import { buildWorkflow, type WorkflowId, type WorkflowParams } from './comfyWorkflows';
import { bytesToBase64, dataUrlToBytes, sleep } from '../lib/util';
import { engineBase, migrateLegacyUrl, servedByEngine } from './enginePort';

export const DEFAULT_BRIDGES: BridgeConfig = {
  // inside the QUALIA desktop window ComfyUI is reached through the engine (no CORS flag needed)
  comfyUrl: servedByEngine() ? `${engineBase()}/comfy` : 'http://127.0.0.1:8188',
  unrealUrl: 'http://127.0.0.1:8000/mcp',
  llmUrl: 'http://127.0.0.1:11434/v1',
  llmModel: 'llama3.1',
  llmApiKey: '',
  compilerUrl: engineBase(),
  autoSubmitComfy: false,
  useLlm: true,
  usePythonCompiler: true,
  unrealTool: 'import_asset',
  unrealContentPath: '/Game/Qualia',
  exportDir: './server/exports',
};

/** Bridge settings saved before the engine moved from :8765 to :8717. */
export function migrateBridgeConfig(b: BridgeConfig): BridgeConfig {
  return { ...b, comfyUrl: migrateLegacyUrl(b.comfyUrl), compilerUrl: migrateLegacyUrl(b.compilerUrl) };
}

export interface BridgeLogEntry {
  at: string;
  bridge: BridgeId;
  ok: boolean;
  message: string;
  payload?: unknown;
}

type Listener = (e: BridgeLogEntry) => void;

async function fetchTimeout(url: string, init: RequestInit = {}, ms = 2500): Promise<Response> {
  const ctl = new AbortController();
  const t = setTimeout(() => ctl.abort(), ms);
  try {
    return await fetch(url, { ...init, signal: ctl.signal });
  } finally {
    clearTimeout(t);
  }
}

const trimSlash = (s: string) => s.replace(/\/+$/, '');

export class AssetPipelineAPI {
  cfg: BridgeConfig;
  private listeners = new Set<Listener>();
  private mcpSession: string | null = null;
  private rpcId = 1;
  readonly clientId = `qualia_${Math.random().toString(36).slice(2, 10)}`;

  constructor(cfg: BridgeConfig) {
    this.cfg = cfg;
  }

  setConfig(cfg: BridgeConfig) {
    if (cfg.unrealUrl !== this.cfg.unrealUrl) this.mcpSession = null;
    this.cfg = cfg;
  }

  onLog(l: Listener) {
    this.listeners.add(l);
    return () => this.listeners.delete(l);
  }

  private log(bridge: BridgeId, ok: boolean, message: string, payload?: unknown) {
    const e = { at: new Date().toISOString(), bridge, ok, message, payload };
    this.listeners.forEach((l) => l(e));
  }

  // ─── Health ──────────────────────────────────────────────────────────────
  async health(id: BridgeId): Promise<BridgeState> {
    try {
      switch (id) {
        case 'comfy': {
          const r = await fetchTimeout(`${trimSlash(this.cfg.comfyUrl)}/system_stats`);
          return r.ok ? 'online' : 'offline';
        }
        case 'compiler': {
          const r = await fetchTimeout(`${trimSlash(this.cfg.compilerUrl)}/health`);
          return r.ok ? 'online' : 'offline';
        }
        case 'llm': {
          const r = await fetchTimeout(`${trimSlash(this.cfg.llmUrl)}/models`, { headers: this.llmHeaders() });
          return r.ok ? 'online' : 'offline';
        }
        case 'unreal': {
          await this.mcpInitialize();
          return 'online';
        }
      }
    } catch {
      if (id === 'unreal') this.mcpSession = null;
      return 'offline';
    }
  }

  // ─── ComfyUI ─────────────────────────────────────────────────────────────
  buildComfyPayload(id: WorkflowId, p: WorkflowParams) {
    return { prompt: buildWorkflow(id, p), client_id: this.clientId, extra_data: { extra_pnginfo: { qualia_workflow: id } } };
  }

  async comfyUploadImage(dataUrl: string, name: string): Promise<string> {
    const bytes = dataUrlToBytes(dataUrl);
    const fd = new FormData();
    fd.append('image', new Blob([bytes as BlobPart], { type: 'image/png' }), name);
    fd.append('overwrite', 'true');
    const r = await fetchTimeout(`${trimSlash(this.cfg.comfyUrl)}/upload/image`, { method: 'POST', body: fd }, 15000);
    if (!r.ok) throw new Error(`upload failed ${r.status}`);
    const j = (await r.json()) as { name: string; subfolder?: string };
    return j.subfolder ? `${j.subfolder}/${j.name}` : j.name;
  }

  async comfyQueue(payload: { prompt: Record<string, unknown>; client_id: string }): Promise<string> {
    const r = await fetchTimeout(`${trimSlash(this.cfg.comfyUrl)}/prompt`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) }, 15000);
    const j = (await r.json().catch(() => ({}))) as { prompt_id?: string; error?: { message?: string }; node_errors?: unknown };
    if (!r.ok || !j.prompt_id) {
      this.log('comfy', false, `Queue rejected: ${j.error?.message ?? r.status}`, j.node_errors);
      throw new Error(j.error?.message ?? `ComfyUI /prompt HTTP ${r.status}`);
    }
    this.log('comfy', true, `Queued prompt ${j.prompt_id}`);
    return j.prompt_id;
  }

  /** Polls /history until outputs exist; returns image data URLs (and GLB urls for 3D). */
  async comfyWait(promptId: string, timeoutMs = 180000): Promise<{ images: string[]; files: string[] }> {
    const base = trimSlash(this.cfg.comfyUrl);
    const t0 = Date.now();
    while (Date.now() - t0 < timeoutMs) {
      await sleep(1500);
      const r = await fetchTimeout(`${base}/history/${promptId}`, {}, 5000).catch(() => null);
      if (!r?.ok) continue;
      const j = (await r.json()) as Record<string, { outputs?: Record<string, Record<string, { filename: string; subfolder: string; type: string }[]>> }>;
      const entry = j[promptId];
      if (!entry?.outputs) continue;
      const images: string[] = [];
      const files: string[] = [];
      for (const out of Object.values(entry.outputs)) {
        for (const [kind, list] of Object.entries(out)) {
          if (!Array.isArray(list)) continue;
          for (const f of list) {
            if (!f?.filename) continue;
            const url = `${base}/view?filename=${encodeURIComponent(f.filename)}&subfolder=${encodeURIComponent(f.subfolder ?? '')}&type=${encodeURIComponent(f.type ?? 'output')}`;
            if (kind === 'images') {
              const ir = await fetchTimeout(url, {}, 15000);
              const blob = await ir.blob();
              images.push(await new Promise<string>((res) => {
                const fr = new FileReader();
                fr.onload = () => res(String(fr.result));
                fr.readAsDataURL(blob);
              }));
            } else files.push(url);
          }
        }
      }
      this.log('comfy', true, `Prompt ${promptId} finished (${images.length} images, ${files.length} files)`);
      return { images, files };
    }
    throw new Error('ComfyUI timed out');
  }

  async comfyRun(id: WorkflowId, p: WorkflowParams, image?: string) {
    const params = { ...p };
    if (image) params.imageName = await this.comfyUploadImage(image, `${p.prefix ?? 'qualia'}_input.png`);
    const payload = this.buildComfyPayload(id, params);
    const promptId = await this.comfyQueue(payload);
    const res = await this.comfyWait(promptId);
    return { promptId, ...res };
  }

  // ─── Unreal Engine 5 MCP (JSON-RPC 2.0 over streamable HTTP) ─────────────
  private async rpc(method: string, params?: unknown, notify = false): Promise<unknown> {
    const body: Record<string, unknown> = { jsonrpc: '2.0', method };
    if (params !== undefined) body.params = params;
    if (!notify) body.id = this.rpcId++;
    const headers: Record<string, string> = { 'Content-Type': 'application/json', Accept: 'application/json, text/event-stream' };
    if (this.mcpSession) headers['Mcp-Session-Id'] = this.mcpSession;
    const r = await fetchTimeout(this.cfg.unrealUrl, { method: 'POST', headers, body: JSON.stringify(body) }, notify ? 4000 : 20000);
    const sid = r.headers.get('mcp-session-id');
    if (sid) this.mcpSession = sid;
    if (notify) return null;
    if (!r.ok) throw new Error(`MCP HTTP ${r.status}`);
    const ct = r.headers.get('content-type') ?? '';
    let msg: { result?: unknown; error?: { message: string } };
    if (ct.includes('text/event-stream')) {
      const text = await r.text();
      const datas = text
        .split(/\n/)
        .filter((l) => l.startsWith('data:'))
        .map((l) => l.slice(5).trim())
        .filter(Boolean);
      msg = JSON.parse(datas[datas.length - 1] ?? '{}');
    } else msg = await r.json();
    if (msg.error) throw new Error(msg.error.message);
    return msg.result;
  }

  private mcpInit: Promise<void> | null = null;

  async mcpInitialize(): Promise<void> {
    if (this.mcpSession) return;
    // share one in-flight handshake between concurrent callers
    this.mcpInit ??= (async () => {
      await this.rpc('initialize', { protocolVersion: '2025-06-18', capabilities: {}, clientInfo: { name: 'qualia-asset-factory', version: '1.0.0' } });
      await this.rpc('notifications/initialized', undefined, true).catch(() => null);
      if (!this.mcpSession) this.mcpSession = 'stateless';
    })().finally(() => {
      this.mcpInit = null;
    });
    return this.mcpInit;
  }

  async mcpListTools(): Promise<{ name: string; description?: string }[]> {
    await this.mcpInitialize();
    const res = (await this.rpc('tools/list', {})) as { tools?: { name: string; description?: string }[] };
    return res?.tools ?? [];
  }

  async pushToUnreal(args: { assetId: string; glbPath: string; glbBase64?: string; objectiveInfo: unknown; spawn?: boolean }) {
    await this.mcpInitialize();
    const tools = await this.mcpListTools().catch(() => []);
    const preferred = [this.cfg.unrealTool, 'import_asset', 'import_static_mesh', 'spawn_actor', 'execute_python'];
    const tool = preferred.find((t) => tools.some((x) => x.name === t)) ?? this.cfg.unrealTool;
    const destination = `${this.cfg.unrealContentPath}/${(args.objectiveInfo as { category?: string })?.category ?? 'Assets'}`;
    const pythonScript = [
      'import unreal, json',
      `task = unreal.AssetImportTask()`,
      `task.filename = r"${args.glbPath}"`,
      `task.destination_path = "${destination}"`,
      `task.destination_name = "SM_${args.assetId}"`,
      'task.automated = True',
      'task.replace_existing = True',
      'task.save = True',
      'unreal.AssetToolsHelpers.get_asset_tools().import_asset_tasks([task])',
      args.spawn ? `unreal.EditorLevelLibrary.spawn_actor_from_object(unreal.load_asset("${destination}/SM_${args.assetId}"), unreal.Vector(0,0,0))` : '',
    ]
      .filter(Boolean)
      .join('\n');
    const argumentsByTool: Record<string, unknown> = {
      execute_python: { code: pythonScript, script: pythonScript },
      spawn_actor: { name: args.assetId, type: 'StaticMeshActor', static_mesh: `${destination}/SM_${args.assetId}`, location: [0, 0, 0] },
    };
    const callArgs = argumentsByTool[tool] ?? {
      asset_id: args.assetId,
      file_path: args.glbPath,
      destination_path: destination,
      glb_base64: args.glbBase64,
      objective_info: args.objectiveInfo,
      spawn_in_level: !!args.spawn,
    };
    const result = await this.rpc('tools/call', { name: tool, arguments: callArgs });
    this.log('unreal', true, `tools/call ${tool} → ${args.assetId}`, result);
    return { tool, result };
  }

  /** The exact JSON-RPC body that will be sent (for preview / copy). */
  unrealPreview(args: { assetId: string; glbPath: string; objectiveInfo: unknown }) {
    return {
      jsonrpc: '2.0',
      id: 1,
      method: 'tools/call',
      params: { name: this.cfg.unrealTool, arguments: { asset_id: args.assetId, file_path: args.glbPath, destination_path: this.cfg.unrealContentPath, objective_info: args.objectiveInfo, spawn_in_level: true } },
    };
  }

  // ─── LLM (OpenAI-compatible: Ollama, LM Studio, vLLM, llama.cpp) ─────────
  private llmHeaders(): Record<string, string> {
    const h: Record<string, string> = { 'Content-Type': 'application/json' };
    if (this.cfg.llmApiKey) h.Authorization = `Bearer ${this.cfg.llmApiKey}`;
    return h;
  }

  async llmJson<T>(system: string, user: string): Promise<T> {
    const r = await fetchTimeout(
      `${trimSlash(this.cfg.llmUrl)}/chat/completions`,
      {
        method: 'POST',
        headers: this.llmHeaders(),
        body: JSON.stringify({
          model: this.cfg.llmModel,
          temperature: 0.8,
          response_format: { type: 'json_object' },
          messages: [
            { role: 'system', content: system },
            { role: 'user', content: user },
          ],
        }),
      },
      45000,
    );
    if (!r.ok) throw new Error(`LLM HTTP ${r.status}`);
    const j = (await r.json()) as { choices?: { message?: { content?: string } }[] };
    const content = j.choices?.[0]?.message?.content ?? '{}';
    const m = content.match(/\{[\s\S]*\}/);
    const parsed = JSON.parse(m ? m[0] : content) as T;
    this.log('llm', true, 'LLM enrichment received');
    return parsed;
  }

  // ─── Python compiler server ──────────────────────────────────────────────
  async compilerSlice(dataUrl: string): Promise<{ slices: { index: number; bbox: number[]; png_base64: string }[] }> {
    const fd = new FormData();
    fd.append('file', new Blob([dataUrlToBytes(dataUrl) as BlobPart], { type: 'image/png' }), 'sheet.png');
    const r = await fetchTimeout(`${trimSlash(this.cfg.compilerUrl)}/api/slice`, { method: 'POST', body: fd }, 60000);
    if (!r.ok) throw new Error(`compiler HTTP ${r.status}`);
    this.log('compiler', true, 'Sheet sliced by Python compiler');
    return r.json();
  }

  async compilerStoreGlb(assetId: string, glb: ArrayBuffer, info: unknown): Promise<string> {
    const r = await fetchTimeout(
      `${trimSlash(this.cfg.compilerUrl)}/api/store`,
      { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ asset_id: assetId, glb_base64: bytesToBase64(new Uint8Array(glb)), objective_info: info }) },
      60000,
    );
    if (!r.ok) throw new Error(`compiler HTTP ${r.status}`);
    const j = (await r.json()) as { glb_path: string };
    this.log('compiler', true, `Stored ${assetId}.glb → ${j.glb_path}`);
    return j.glb_path;
  }
}

export const api = new AssetPipelineAPI(DEFAULT_BRIDGES);
