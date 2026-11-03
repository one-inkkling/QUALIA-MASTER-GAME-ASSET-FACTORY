// Cross-module actions: Unreal push, quick image compile, blockout save.
import { useStore } from '../store/store';
import { api } from '../services/AssetPipelineAPI';
import { buildAssetObject } from './geometry';
import { exportGLB } from './exporters';
import { buildObjectiveInfo } from './syntax';
import { bytesToBase64, download, nowIso } from './util';
import { makeAsset, baseMeshSpec, rerenderAsset } from './pipeline';
import { defaultPbr } from './pbr';
import type { BlockoutSolid, Category, PbrPreset } from '../types';
import { hashString, snake } from './util';

const S = () => useStore.getState();

/** Builds the GLB, stores it via the Python compiler (if online) and calls the UE5 MCP tool. */
export async function pushAssetToUnreal(id: string, spawn = true): Promise<void> {
  const a = S().assets.find((x) => x.id === id);
  if (!a) return;
  const built = buildAssetObject(a);
  const glb = await exportGLB(built.object);
  const info = buildObjectiveInfo({ ...a, triCount: built.tris }, S().tags, built.footprint);
  let glbPath = `${S().bridges.exportDir.replace(/\/+$/, '')}/${a.id}.glb`;
  if (S().bridgeState.compiler === 'online') {
    try {
      glbPath = await api.compilerStoreGlb(a.id, glb, info);
    } catch (e) {
      S().toast(`Compiler store failed: ${(e as Error).message}`, 'warn');
    }
  } else {
    // no local server to write files: give the user the GLB so the path can be honoured
    download(`${a.id}.glb`, new Blob([glb], { type: 'model/gltf-binary' }));
  }
  try {
    const res = await api.pushToUnreal({ assetId: a.id, glbPath, glbBase64: glb.byteLength < 8 * 1024 * 1024 ? bytesToBase64(new Uint8Array(glb)) : undefined, objectiveInfo: info, spawn });
    S().updateAsset(id, (x) => ({ log: [...x.log, `${nowIso()} pushed to Unreal via ${res.tool}`] }));
    S().toast(`Pushed ${a.id} to Unreal (${res.tool})`, 'ok');
  } catch (e) {
    S().pushBridgeLog({ at: nowIso(), bridge: 'unreal', ok: false, message: `Push failed: ${(e as Error).message}`, payload: api.unrealPreview({ assetId: a.id, glbPath, objectiveInfo: info }) });
    S().toast(`Unreal MCP unreachable (${(e as Error).message}). Payload logged in API Bridges; GLB saved locally.`, 'err');
  }
}

export async function saveBlockoutAsset(solids: BlockoutSolid[], name: string, category: Category, preset: PbrPreset, existingId?: string, snapshot?: string): Promise<string> {
  const id = existingId ?? (snake(name) || 'blockout');
  const existing = S().assets.find((a) => a.id === id);
  const finalId = existing && !existingId ? `${id}_${Date.now().toString(36).slice(-4)}` : id;
  const base = existing && existingId ? existing : makeAsset({ id: finalId, displayName: name, category, sourceText: `Blockout: ${name}`, pbr: defaultPbr(preset, hashString(finalId) % 100000) });
  S().upsertAsset({
    ...base,
    id: finalId,
    displayName: name,
    category,
    meshSpec: baseMeshSpec({ mode: 'blockout', blockout: solids }),
    conceptImage: snapshot ?? base.conceptImage,
    pbr: base.pbr.preset === preset ? base.pbr : defaultPbr(preset, base.pbr.seed),
    status: 'In_Staging',
    log: [...base.log, `${nowIso()} blockout saved (${solids.length} solids)`],
  });
  await rerenderAsset(finalId);
  return finalId;
}
