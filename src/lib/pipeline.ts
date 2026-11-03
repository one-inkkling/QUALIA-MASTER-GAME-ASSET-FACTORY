// ─── "⚡ WORK" Autonomous Batch Engine — the 4-stage asset compiler ──────────
//  1. Concept & Silhouette   2. 3D Mesh & PBR   3. Objective Information Syntax
//  4. Staging Area Placement
import type { Asset, Category, InboxItem, Job, MeshSpec, ShapeDef, StageName, Tag } from '../types';
import { useStore } from '../store/store';
import { api } from '../services/AssetPipelineAPI';
import { parseIdea, authorSyntax, buildObjectiveInfo, detectCategory, displayNameFrom, type ParsedIdea } from './syntax';
import { generateSilhouette, renderSilhouettePng } from './silhouettes';
import { defaultPbr, generatePbrMaps, PRESET_INFO } from './pbr';
import { buildAssetObject } from './geometry';
import { detectReferenceBoxes, processBlueprint, processSketch, rasterFromDataUrl, sliceReferenceSheet, type Slice } from './imageProcessing';
import type { WorkflowId } from '../services/comfyWorkflows';
import { hashString, nowIso, sleep, snake, uid } from './util';

const S = () => useStore.getState();

const SIZE_BY_CATEGORY: Record<Category, number> = {
  Weapons: 1.2,
  Apparel: 0.65,
  Architecture_Kit: 2.5,
  Characters: 0.35,
  Props: 0.8,
  Materials: 1,
  Spells_Skills: 1,
};

const DEPTH_BY_CATEGORY: Record<Category, number> = {
  Weapons: 0.025,
  Apparel: 0.03,
  Architecture_Kit: 0.2,
  Characters: 0.06,
  Props: 0.3,
  Materials: 0.05,
  Spells_Skills: 0.03,
};

function scaleShapes(shapes: ShapeDef[], k: number): ShapeDef[] {
  return shapes.map((s) => ({ outer: s.outer.map(([x, y]) => [x * k, y * k]), holes: s.holes.map((h) => h.map(([x, y]) => [x * k, y * k])) }));
}

function uniqueId(base: string, keep?: string): string {
  const ids = new Set(S().assets.filter((a) => a.id !== keep).map((a) => a.id));
  let id = snake(base) || 'asset';
  if (!ids.has(id)) return id;
  let n = 2;
  while (ids.has(`${id}_v${n}`)) n++;
  return `${id}_v${n}`;
}

export function baseMeshSpec(partial: Partial<MeshSpec> = {}): MeshSpec {
  return { mode: 'extrude', depth: 0.05, bevelSize: 0.005, bevelSegments: 2, inflation: 0, floors: 1, floorHeight: 0, slabThickness: 0.3, ...partial };
}

export function makeAsset(p: Partial<Asset> & Pick<Asset, 'id' | 'displayName' | 'category'>): Asset {
  const seed = hashString(p.id);
  return {
    status: 'Idea',
    sourceText: '',
    silhouette: [],
    meshSpec: baseMeshSpec(),
    pbr: defaultPbr('steel', seed),
    tags: [],
    overrides: {},
    version: 1,
    log: [`${nowIso()} created`],
    createdAt: nowIso(),
    updatedAt: nowIso(),
    ...p,
  };
}

/** Registers hook tags discovered in text ("applies shock on kill") into the Concept Forge. */
function ensureParsedTags(parsed: ParsedIdea): ParsedIdea {
  if (!parsed.newHookTags.length) return parsed;
  const out = { ...parsed, tagUids: [...parsed.tagUids], hooks: [...parsed.hooks] };
  for (const nh of parsed.newHookTags) {
    const t = S().addTag(nh.key, 'Mechanical_Hooks', `Auto-registered from idea text`, { trigger: nh.trigger, magnitude: 10, duration_s: 5, chance: 1 });
    out.tagUids.push(t.uid);
    out.hooks.push({ tagUid: t.uid, trigger: nh.trigger, chance: 1, magnitude: 10, duration_s: 5 });
  }
  return out;
}

function pbrFor(parsed: ParsedIdea) {
  return defaultPbr(parsed.preset, parsed.seed % 100000);
}

function conceptPng(shapes: ShapeDef[], pbr: Asset['pbr']) {
  const info = PRESET_INFO[pbr.preset];
  return renderSilhouettePng(shapes, pbr.baseColor, info.accent, pbr.emissiveIntensity > 0 ? pbr.emissiveColor : '#000000');
}

// ─── Stage 1 — Concept & Silhouette ───────────────────────────────────────

interface Draft {
  asset: Asset;
  parsed: ParsedIdea;
}

function draftFromText(text: string, keep?: Asset): Draft {
  const bank = S().tags;
  const parsed = ensureParsedTags(parseIdea(text, bank));
  const gen = generateSilhouette(parsed.category, parsed.archetype, parsed.descriptors, parsed.seed, {
    dims: parsed.dims,
    floors: parsed.floors,
    wantsFloorplan: parsed.wantsFloorplan,
    text,
  });
  const pbr = keep?.pbr.maps && keep.status !== 'Idea' ? keep.pbr : pbrFor(parsed);
  const id = keep?.id ?? uniqueId(parsed.assetId);
  const meshSpec = baseMeshSpec({
    mode: gen.mode,
    depth: gen.depth,
    bevelSize: gen.bevelSize,
    inflation: gen.inflation,
    floors: parsed.floors,
    floorHeight: gen.floorHeight ?? 0,
    floorPlans: gen.floorPlans,
    profile: gen.profile,
  });
  const asset = makeAsset({
    ...(keep ?? {}),
    id,
    displayName: keep?.displayName ?? parsed.displayName,
    category: keep?.category ?? parsed.category,
    sourceText: text,
    silhouette: gen.shapes,
    meshSpec,
    pbr,
    tags: [...new Set([...(keep?.tags ?? []), ...parsed.tagUids])],
    conceptImage: conceptPng(gen.shapes, pbr),
  });
  if (asset.syntax || parsed.hooks.length) asset.syntax = { ...(asset.syntax ?? emptySyntax()), hooks: mergeHooks(asset.syntax?.hooks ?? [], parsed.hooks) };
  return { asset, parsed };
}

function emptySyntax(): NonNullable<Asset['syntax']> {
  return { flavor_text: '', rarity: 'Common', descriptors: [], lore: [], mass_kg: 1, sound_profile: 'sfx_default', interact_verbs: [], hooks: [] };
}

function mergeHooks(a: NonNullable<Asset['syntax']>['hooks'], b: NonNullable<Asset['syntax']>['hooks']) {
  const m = new Map(a.map((h) => [h.tagUid, h]));
  for (const h of b) m.set(h.tagUid, h);
  return [...m.values()];
}

function draftFromSlice(slice: Slice, label: string, contextText: string, keep?: Asset): Draft {
  const bank = S().tags;
  const text = `${label} ${contextText}`.trim();
  const parsed = ensureParsedTags(parseIdea(text, bank));
  const cat = keep?.category ?? detectCategory(label).category ?? parsed.category;
  const k = SIZE_BY_CATEGORY[cat];
  const shapes = scaleShapes(slice.shapes, k);
  const pbr = pbrFor(parsed);
  const id = keep?.id ?? uniqueId(snake(label) || parsed.assetId);
  const asset = makeAsset({
    ...(keep ?? {}),
    id,
    displayName: keep?.displayName ?? displayNameFrom(label),
    category: cat,
    sourceText: text,
    sourceImage: slice.cutout,
    conceptImage: slice.cutout,
    silhouette: shapes,
    meshSpec: baseMeshSpec({ mode: 'extrude', depth: DEPTH_BY_CATEGORY[cat], bevelSize: DEPTH_BY_CATEGORY[cat] * 0.2, inflation: cat === 'Characters' || cat === 'Apparel' ? 0.75 : 0.15 }),
    pbr,
    tags: [...new Set([...(keep?.tags ?? []), ...parsed.tagUids])],
  });
  if (parsed.hooks.length) asset.syntax = { ...(asset.syntax ?? emptySyntax()), hooks: mergeHooks(asset.syntax?.hooks ?? [], parsed.hooks) };
  return { asset, parsed };
}

async function slicesFromSheet(image: string, log: (s: string) => void): Promise<Slice[]> {
  const st = S();
  if (st.bridges.usePythonCompiler && st.bridgeState.compiler === 'online') {
    try {
      const res = await api.compilerSlice(image);
      log(`Python compiler (OpenCV) returned ${res.slices.length} cutouts`);
      const out: Slice[] = [];
      for (const s of res.slices) {
        const sl = await processSketch(`data:image/png;base64,${s.png_base64}`, 1);
        if (sl) out.push({ ...sl, index: s.index });
      }
      if (out.length) return out;
    } catch (e) {
      log(`Python compiler failed (${(e as Error).message}) → browser fallback`);
    }
  }
  const res = await sliceReferenceSheet(image, { size: 1 });
  log(`Otsu threshold=${res.threshold}, detection mode=${res.mode}, ${res.slices.length} cutouts`);
  return res.slices;
}

async function draftsFromImageItem(item: { image: string; text: string; hint: InboxItem['hint']; labels?: string }, log: (s: string) => void, keep?: Asset): Promise<Draft[]> {
  const lower = item.text.toLowerCase();
  let hint = item.hint;
  if (hint === 'auto') {
    if (/blueprint|floor ?plan|floors?\b|storey|story/.test(lower)) hint = 'blueprint';
    else {
      const r = await rasterFromDataUrl(item.image, 700);
      const det = detectReferenceBoxes(r);
      hint = det.boxes.length >= 2 ? 'reference_sheet' : 'sketch';
      log(`Auto-detect: ${det.boxes.length} region(s) via ${det.mode} → ${hint}`);
    }
  }
  if (hint === 'blueprint') {
    const bp = await processBlueprint(item.image, 20);
    log(`Blueprint: ${bp.plans.length} floor plan(s) traced from wall lines`);
    const bank = S().tags;
    const parsed = ensureParsedTags(parseIdea(item.text || 'building blueprint', bank));
    const floors = Math.max(parsed.floors, bp.plans.length, 1);
    const pbr = keep?.pbr && keep.status !== 'Idea' ? keep.pbr : defaultPbr(parsed.preset === 'steel' ? 'concrete' : parsed.preset, parsed.seed % 100000);
    const asset = makeAsset({
      ...(keep ?? {}),
      id: keep?.id ?? uniqueId(parsed.assetId),
      displayName: keep?.displayName ?? parsed.displayName,
      category: 'Architecture_Kit',
      sourceText: item.text,
      sourceImage: item.image,
      conceptImage: bp.cutouts[0],
      silhouette: bp.plans[0] ?? [],
      meshSpec: baseMeshSpec({ mode: 'floorplan', floors, floorHeight: 3.5, slabThickness: 0.3, depth: 3.2, floorPlans: bp.plans, bevelSize: 0 }),
      pbr,
      tags: [...new Set([...(keep?.tags ?? []), ...parsed.tagUids, 'tag_structural_collapse', 'tag_enter', 'tag_building'])].filter((u) => S().tags.some((t) => t.uid === u)),
    });
    return [{ asset, parsed }];
  }
  if (hint === 'reference_sheet') {
    const slices = await slicesFromSheet(item.image, log);
    const labels = (item.labels ?? '').split(',').map((s) => s.trim()).filter(Boolean);
    return slices.map((sl, i) => draftFromSlice(sl, labels[i] ?? `${item.text || 'Ref'} Part ${i + 1}`, item.text, undefined));
  }
  const sk = await processSketch(item.image, 1);
  if (!sk) throw new Error('No foreground found in sketch (blank image?)');
  log(`Sketch cleaned: ${sk.shapes.length} outline(s), coverage ${(sk.coverage * 100).toFixed(0)}%`);
  return [draftFromSlice(sk, item.text || 'Sketch', '', keep)];
}

// ─── Stage 2 — 3D Mesh & PBR ──────────────────────────────────────────────

export function comfyPayloadsFor(a: Asset): Record<string, unknown> {
  const prompt = `${a.displayName}, ${a.sourceText}`.slice(0, 300);
  const seed = a.pbr.seed;
  const pre = a.id;
  const out: Record<string, unknown> = {
    text_to_concept: api.buildComfyPayload('text_to_concept', { prompt, seed, prefix: pre }),
    seamless_pbr: api.buildComfyPayload('seamless_pbr', { prompt: `${PRESET_INFO[a.pbr.preset].label} material, ${prompt}`, seed, prefix: pre }),
  };
  if (a.conceptImage) {
    out.sketch_to_render = api.buildComfyPayload('sketch_to_render', { prompt, seed, prefix: pre, imageName: `${pre}_input.png` });
    out.image_to_3d_hunyuan = api.buildComfyPayload('image_to_3d_hunyuan', { prompt, seed, prefix: pre, imageName: `${pre}_input.png` });
    out.image_to_3d_triposr = api.buildComfyPayload('image_to_3d_triposr', { prompt, seed, prefix: pre, imageName: `${pre}_input.png` });
  }
  return out;
}

async function stageMeshPbr(a: Asset, log: (s: string) => void): Promise<Asset> {
  const maps = await generatePbrMaps(a.pbr);
  const withMaps = { ...a, pbr: { ...a.pbr, maps } };
  const built = buildAssetObject(withMaps);
  built.mesh.geometry.dispose();
  log(`Mesh: ${withMaps.meshSpec.mode}, ${built.tris.toLocaleString()} tris, footprint ${built.footprint.map((v) => v.toFixed(2)).join('×')} m`);
  log(`PBR: ${PRESET_INFO[a.pbr.preset].label} → albedo/normal/roughness/height/metallic/emissive/ao`);
  const payloads = comfyPayloadsFor(withMaps);
  log(`ComfyUI payloads prepared: ${Object.keys(payloads).join(', ')}`);
  return { ...withMaps, triCount: built.tris, comfyPayloads: payloads };
}

/** Fire-and-forget ComfyUI submission (when online + auto-submit). */
export function submitToComfy(assetId: string, workflow: WorkflowId) {
  const a = S().assets.find((x) => x.id === assetId);
  if (!a) return;
  const prompt = `${a.displayName}, ${a.sourceText}`.slice(0, 300);
  const needsImage = workflow === 'sketch_to_render' || workflow.startsWith('image_to_3d');
  S().updateAsset(assetId, (x) => ({ log: [...x.log, `${nowIso()} ComfyUI ${workflow} submitted`] }));
  api
    .comfyRun(workflow, { prompt, seed: a.pbr.seed, prefix: a.id }, needsImage ? a.conceptImage : undefined)
    .then((res) => {
      S().updateAsset(assetId, (x) => ({
        comfyResults: [...(x.comfyResults ?? []), { workflow, promptId: res.promptId, images: [...res.images, ...res.files], at: nowIso() }],
        log: [...x.log, `${nowIso()} ComfyUI ${workflow} done (${res.images.length} images)`],
      }));
      S().toast(`ComfyUI finished ${workflow} for ${assetId}`, 'ok');
    })
    .catch((e: Error) => {
      S().updateAsset(assetId, (x) => ({ comfyResults: [...(x.comfyResults ?? []), { workflow, error: e.message, at: nowIso() }] }));
      S().toast(`ComfyUI ${workflow} failed: ${e.message}`, 'err');
    });
}

// ─── Stage 3 — Objective Information Syntax ───────────────────────────────

async function stageSyntax(a: Asset, log: (s: string) => void): Promise<Asset> {
  const bank = S().tags;
  const syntax = authorSyntax(a, bank);
  if (a.syntax?.hooks.length) syntax.hooks = mergeHooks(syntax.hooks, a.syntax.hooks);
  const st = S();
  if (st.bridges.useLlm && st.bridgeState.llm === 'online') {
    try {
      const tags = a.tags.map((u) => bank.find((t) => t.uid === u)?.key).filter(Boolean);
      const res = await api.llmJson<{ flavor_text?: string; rarity?: string; lore?: { relation?: string; text?: string }[] }>(
        'You are the lead narrative designer of a dark-fantasy/cyberpunk game. Respond ONLY with JSON: {"flavor_text": string (max 40 words), "rarity": one of Common|Uncommon|Rare|Epic|Legendary, "lore": [{"relation": snake_case, "text": one sentence}] (2-3 items)}.',
        `Asset: ${a.displayName}\nCategory: ${a.category}\nIdea: ${a.sourceText}\nTags: ${tags.join(', ')}`,
      );
      if (res.flavor_text) syntax.flavor_text = res.flavor_text;
      if (res.rarity) syntax.rarity = res.rarity;
      if (res.lore?.length) syntax.lore = [...syntax.lore, ...res.lore.filter((l) => l.text).map((l, i) => ({ node: `llm_lore_${a.id}_${i + 1}`, relation: l.relation ?? 'related_to', text: l.text! }))];
      log('LLM enrichment merged (flavor text, rarity, lore)');
    } catch (e) {
      log(`LLM offline/failed (${(e as Error).message}) → rule-based syntax`);
    }
  }
  const next = { ...a, syntax };
  const info = buildObjectiveInfo(next, bank);
  log(`OI JSON: ${info.mechanical_hooks.length} hooks, ${info.materials.length} materials, ${info.lore_chain.length} lore links, rarity ${info.rarity}`);
  return next;
}

// ─── Runner ───────────────────────────────────────────────────────────────

const STAGE_ORDER: StageName[] = ['concept', 'mesh_pbr', 'syntax', 'staging'];

function jobUpdater(job: Job) {
  const push = () => S().upsertJob({ ...job, log: [...job.log], assetIds: [...job.assetIds] });
  return {
    job,
    stage(st: StageName) {
      job.stage = st;
      job.progress = STAGE_ORDER.indexOf(st) / STAGE_ORDER.length;
      job.log.push(`▶ ${st.toUpperCase()}`);
      push();
    },
    log(s: string) {
      job.log.push(s);
      push();
    },
    progress(p: number) {
      job.progress = p;
      push();
    },
    done() {
      job.stage = 'done';
      job.progress = 1;
      job.finishedAt = nowIso();
      job.log.push(`✔ done → ${job.assetIds.join(', ')}`);
      push();
    },
    fail(e: Error) {
      job.stage = 'error';
      job.error = e.message;
      job.finishedAt = nowIso();
      job.log.push(`✖ ${e.message}`);
      push();
    },
  };
}

async function compileDrafts(drafts: Draft[], ju: ReturnType<typeof jobUpdater>) {
  ju.stage('mesh_pbr');
  const meshed: Asset[] = [];
  for (const d of drafts) {
    meshed.push(await stageMeshPbr(d.asset, (s) => ju.log(`[${d.asset.id}] ${s}`)));
    await sleep(30);
  }
  ju.stage('syntax');
  const authored: Asset[] = [];
  for (const a of meshed) authored.push(await stageSyntax(a, (s) => ju.log(`[${a.id}] ${s}`)));
  ju.stage('staging');
  for (const a of authored) {
    const staged: Asset = {
      ...a,
      status: 'In_Staging',
      updatedAt: nowIso(),
      log: [...a.log, `${nowIso()} ⚡ WORK compiled → In_Staging (unverified)`],
    };
    S().upsertAsset(staged);
    ju.job.assetIds.push(staged.id);
    const st = S();
    if (st.bridges.autoSubmitComfy && st.bridgeState.comfy === 'online') submitToComfy(staged.id, staged.conceptImage && staged.sourceImage ? 'sketch_to_render' : 'text_to_concept');
  }
  await sleep(60);
  ju.done();
}

async function processInboxItem(item: InboxItem) {
  const ju = jobUpdater({ id: uid('job'), title: item.kind === 'text' ? item.text.slice(0, 60) : `🖼 ${item.text || 'image'}`, sourceId: item.id, sourceType: 'inbox', stage: 'queued', progress: 0, log: [], startedAt: nowIso(), assetIds: [] });
  S().updateInbox(item.id, { status: 'processing' });
  try {
    ju.stage('concept');
    let drafts: Draft[];
    if (item.kind === 'image' && item.image) drafts = await draftsFromImageItem({ image: item.image, text: item.text, hint: item.hint, labels: item.labels }, (s) => ju.log(s));
    else {
      drafts = [draftFromText(item.text)];
      ju.log(`Parsed → ${drafts[0].parsed.category} / archetype "${drafts[0].parsed.archetype}" / ${drafts[0].parsed.tagUids.length} tags / floors ${drafts[0].parsed.floors}`);
    }
    if (!drafts.length) throw new Error('Concept pass produced no assets');
    ju.log(`${drafts.length} concept silhouette(s) ready`);
    await sleep(60);
    await compileDrafts(drafts, ju);
    S().updateInbox(item.id, { status: 'done', producedAssetIds: ju.job.assetIds });
  } catch (e) {
    ju.fail(e as Error);
    S().updateInbox(item.id, { status: 'error', error: (e as Error).message });
  }
}

async function processIdeaAsset(a: Asset) {
  const ju = jobUpdater({ id: uid('job'), title: `${a.displayName}`, sourceId: a.id, sourceType: 'asset', stage: 'queued', progress: 0, log: [], startedAt: nowIso(), assetIds: [] });
  try {
    ju.stage('concept');
    let drafts: Draft[];
    if (a.sourceImage && a.meshSpec.mode === 'floorplan') drafts = await draftsFromImageItem({ image: a.sourceImage, text: a.sourceText, hint: 'blueprint' }, (s) => ju.log(s), a);
    else if (a.sourceImage) drafts = await draftsFromImageItem({ image: a.sourceImage, text: a.displayName, hint: 'sketch' }, (s) => ju.log(s), a);
    else {
      drafts = [draftFromText(a.sourceText || a.displayName, a)];
      ju.log(`Parsed → ${drafts[0].parsed.category} / "${drafts[0].parsed.archetype}" / ${drafts[0].asset.tags.length} tags`);
    }
    await compileDrafts(drafts, ju);
  } catch (e) {
    ju.fail(e as Error);
  }
}

/** Compiles a single inbox item immediately (used by the Forge for live sketches). */
export async function compileInboxItemNow(itemId: string): Promise<string[]> {
  const it = S().inbox.find((i) => i.id === itemId);
  if (!it) return [];
  await processInboxItem(it);
  return S().inbox.find((i) => i.id === itemId)?.producedAssetIds ?? [];
}

/** The big button. Processes every queued inbox item and every Idea-stage asset. */
export async function runWorkAll(): Promise<number> {
  const st = S();
  if (st.running) return 0;
  st.setRunning(true);
  let n = 0;
  try {
    const items = st.inbox.filter((i) => i.status === 'queued' || i.status === 'error');
    const ideas = st.assets.filter((a) => a.status === 'Idea');
    if (!items.length && !ideas.length) {
      st.toast('Nothing queued — add ideas or sketches to the Inbox', 'warn');
      return 0;
    }
    st.toast(`⚡ WORK started: ${items.length} inbox item(s) + ${ideas.length} idea asset(s)`, 'info');
    for (const a of ideas) {
      await processIdeaAsset(a);
      n++;
    }
    for (const it of items) {
      await processInboxItem(it);
      n++;
    }
    S().toast(`⚡ WORK complete — ${n} job(s) compiled into Staging`, 'ok');
  } finally {
    S().setRunning(false);
  }
  return n;
}

/** Re-render: rebuilds maps, mesh stats, payloads and syntax for one asset. Reroll = new seed variant. */
export async function rerenderAsset(id: string, reroll = false): Promise<void> {
  const a = S().assets.find((x) => x.id === id);
  if (!a) return;
  let next: Asset = { ...a };
  if (reroll) {
    const seed = (a.pbr.seed * 1103515245 + 12345) % 100000;
    next.pbr = { ...a.pbr, seed, maps: undefined };
    if (!a.sourceImage && a.sourceText) {
      const parsed = parseIdea(a.sourceText, S().tags);
      const gen = generateSilhouette(a.category, parsed.archetype, parsed.descriptors, seed, { dims: parsed.dims, floors: a.meshSpec.floors, wantsFloorplan: a.meshSpec.mode === 'floorplan', text: a.sourceText });
      next.silhouette = gen.shapes;
      next.meshSpec = { ...a.meshSpec, floorPlans: gen.floorPlans ?? a.meshSpec.floorPlans, profile: gen.profile ?? a.meshSpec.profile };
      next.conceptImage = conceptPng(gen.shapes, next.pbr);
    }
  } else if (!a.sourceImage && a.silhouette.length) next.conceptImage = conceptPng(a.silhouette, a.pbr);
  const logs: string[] = [];
  next = await stageMeshPbr(next, (s) => logs.push(s));
  if (reroll || !next.syntax?.flavor_text) next = await stageSyntax({ ...next, syntax: reroll ? undefined : next.syntax }, (s) => logs.push(s));
  S().upsertAsset({ ...next, status: a.status === 'Engine_Committed' ? 'In_Staging' : a.status === 'Idea' ? 'In_Staging' : a.status, updatedAt: nowIso(), log: [...a.log, ...logs.map((l) => `${nowIso()} ${l}`), `${nowIso()} re-rendered${reroll ? ' (re-rolled)' : ''}`] });
}

/** Regenerates only the PBR maps (after preset/colour edits). */
export async function regenerateMaps(id: string): Promise<void> {
  const a = S().assets.find((x) => x.id === id);
  if (!a) return;
  const maps = await generatePbrMaps(a.pbr);
  S().updateAsset(id, (x) => ({ pbr: { ...x.pbr, maps } }));
}

/** Creates a new Idea asset from text directly (Vault "+ New idea"). */
export function createIdeaAsset(text: string): Asset {
  const parsed = parseIdea(text, S().tags);
  const a = makeAsset({ id: uniqueId(parsed.assetId), displayName: parsed.displayName, category: parsed.category, sourceText: text, tags: parsed.tagUids, pbr: pbrFor(parsed) });
  S().upsertAsset(a);
  return a;
}

export function tagsOf(a: Asset, bank: Tag[]): Tag[] {
  return a.tags.map((u) => bank.find((t) => t.uid === u)).filter(Boolean) as Tag[];
}
