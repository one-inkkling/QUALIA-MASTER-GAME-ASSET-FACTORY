// ─── One-click exporters: GLB/GLTF, OBJ, STL, Unreal DataTables, zip bundles ─
import * as THREE from 'three';
import { GLTFExporter } from 'three/examples/jsm/exporters/GLTFExporter.js';
import { OBJExporter } from 'three/examples/jsm/exporters/OBJExporter.js';
import { STLExporter } from 'three/examples/jsm/exporters/STLExporter.js';
import { zipSync, strToU8 } from 'fflate';
import type { Asset, Tag } from '../types';
import { buildAssetObject, texturesReady } from './geometry';
import { buildObjectiveInfo, toUnrealCsv, toUnrealRow } from './syntax';
import { dataUrlToBytes, download } from './util';

export async function exportGLB(obj: THREE.Object3D): Promise<ArrayBuffer> {
  await texturesReady(obj);
  const exporter = new GLTFExporter();
  const res = await exporter.parseAsync(obj, { binary: true, onlyVisible: true, maxTextureSize: 1024 });
  return res as ArrayBuffer;
}

export async function exportGLTF(obj: THREE.Object3D): Promise<string> {
  await texturesReady(obj);
  const exporter = new GLTFExporter();
  const res = await exporter.parseAsync(obj, { binary: false, onlyVisible: true, maxTextureSize: 1024 });
  return JSON.stringify(res, null, 2);
}

export function exportOBJ(obj: THREE.Object3D): string {
  return new OBJExporter().parse(obj);
}

export function exportSTL(obj: THREE.Object3D): DataView {
  return new STLExporter().parse(obj, { binary: true }) as unknown as DataView;
}

export type ExportFormat = 'glb' | 'gltf' | 'obj' | 'stl' | 'json' | 'ue_json' | 'ue_csv' | 'zip';

export async function exportAsset(asset: Asset, bank: Tag[], fmt: ExportFormat): Promise<void> {
  const built = buildAssetObject(asset);
  const info = buildObjectiveInfo({ ...asset, triCount: built.tris }, bank, built.footprint);
  const id = asset.id;
  switch (fmt) {
    case 'glb':
      download(`${id}.glb`, new Blob([await exportGLB(built.object)], { type: 'model/gltf-binary' }));
      break;
    case 'gltf':
      download(`${id}.gltf`, await exportGLTF(built.object), 'model/gltf+json');
      break;
    case 'obj':
      download(`${id}.obj`, exportOBJ(built.object), 'text/plain');
      break;
    case 'stl': {
      const dv = exportSTL(built.object);
      download(`${id}.stl`, new Blob([dv.buffer as ArrayBuffer], { type: 'model/stl' }));
      break;
    }
    case 'json':
      download(`${id}.json`, JSON.stringify(info, null, 2), 'application/json');
      break;
    case 'ue_json':
      download(`DT_${id}.json`, JSON.stringify([toUnrealRow(info)], null, 2), 'application/json');
      break;
    case 'ue_csv':
      download(`DT_${id}.csv`, toUnrealCsv([toUnrealRow(info)]), 'text/csv');
      break;
    case 'zip':
      download(`${id}_bundle.zip`, new Blob([(await bundleAsset(asset, bank)) as BlobPart], { type: 'application/zip' }));
      break;
  }
}

export async function bundleAsset(asset: Asset, bank: Tag[]): Promise<Uint8Array> {
  const built = buildAssetObject(asset);
  const info = buildObjectiveInfo({ ...asset, triCount: built.tris }, bank, built.footprint);
  const files: Record<string, Uint8Array> = {};
  files[`${asset.id}/${asset.id}.glb`] = new Uint8Array(await exportGLB(built.object));
  files[`${asset.id}/${asset.id}.obj`] = strToU8(exportOBJ(built.object));
  files[`${asset.id}/${asset.id}.json`] = strToU8(JSON.stringify(info, null, 2));
  files[`${asset.id}/DT_${asset.id}.csv`] = strToU8(toUnrealCsv([toUnrealRow(info)]));
  if (asset.conceptImage) files[`${asset.id}/concept.png`] = dataUrlToBytes(asset.conceptImage);
  if (asset.pbr.maps) for (const [k, v] of Object.entries(asset.pbr.maps)) files[`${asset.id}/textures/T_${asset.id}_${k}.png`] = dataUrlToBytes(v);
  if (asset.comfyPayloads) files[`${asset.id}/comfyui_payloads.json`] = strToU8(JSON.stringify(asset.comfyPayloads, null, 2));
  return zipSync(files, { level: 6 });
}

/** Whole-database exports for Unreal: one DataTable with every asset row. */
export function exportDataTable(assets: Asset[], bank: Tag[], fmt: 'csv' | 'json') {
  const rows = assets.map((a) => toUnrealRow(buildObjectiveInfo(a, bank)));
  if (fmt === 'csv') download('DT_QualiaAssets.csv', toUnrealCsv(rows), 'text/csv');
  else download('DT_QualiaAssets.json', JSON.stringify(rows, null, 2), 'application/json');
}

export async function exportAllZip(assets: Asset[], bank: Tag[]) {
  const files: Record<string, Uint8Array> = {};
  for (const a of assets) {
    const built = buildAssetObject(a);
    files[`${a.category}/${a.id}.glb`] = new Uint8Array(await exportGLB(built.object));
    files[`${a.category}/${a.id}.json`] = strToU8(JSON.stringify(buildObjectiveInfo({ ...a, triCount: built.tris }, bank, built.footprint), null, 2));
  }
  files['DT_QualiaAssets.csv'] = strToU8(toUnrealCsv(assets.map((a) => toUnrealRow(buildObjectiveInfo(a, bank)))));
  files['tag_bank.json'] = strToU8(JSON.stringify(bank, null, 2));
  download('qualia_asset_db.zip', new Blob([zipSync(files, { level: 6 }) as BlobPart], { type: 'application/zip' }));
}
