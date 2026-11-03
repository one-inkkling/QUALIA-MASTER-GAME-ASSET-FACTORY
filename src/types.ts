// ─── Core domain types for the QUALIA asset pipeline ───────────────────────────

export type Vec2 = [number, number];

/** A closed outline with optional holes. Units are metres in asset space. */
export interface ShapeDef {
  outer: Vec2[];
  holes: Vec2[][];
}

export const CATEGORIES = [
  'Weapons',
  'Apparel',
  'Architecture_Kit',
  'Characters',
  'Props',
  'Materials',
  'Spells_Skills',
] as const;
export type Category = (typeof CATEGORIES)[number];

export const STATUSES = ['Idea', 'In_Staging', '3D_Ready', 'Engine_Committed'] as const;
export type Status = (typeof STATUSES)[number];

export type MeshMode = 'extrude' | 'floorplan' | 'lathe' | 'material_ball' | 'blockout';

export interface MeshSpec {
  mode: MeshMode;
  /** Extrusion depth in metres. */
  depth: number;
  bevelSize: number;
  bevelSegments: number;
  /** 0..1 organic inflation (pillowing of the caps). */
  inflation: number;
  /** Number of stacked floors (Z-stacking). */
  floors: number;
  floorHeight: number;
  slabThickness: number;
  /** Floorplans: add a roof slab (off = cutaway view of the top floor). */
  roof?: boolean;
  /** For floorplans: one plan per floor (repeats last one if fewer than `floors`). */
  floorPlans?: ShapeDef[][];
  /** Lathe half-profile (x = radius, y = height) */
  profile?: Vec2[];
  /** Serialised blockout solids (Track 2) */
  blockout?: BlockoutSolid[];
}

export interface BlockoutSolid {
  id: string;
  kind: 'rect' | 'circle' | 'poly';
  /** profile in XZ plane, local coords */
  points: Vec2[];
  baseY: number;
  height: number;
  x: number;
  z: number;
  op: 'union' | 'subtract';
  color: string;
}

export type PbrPreset =
  | 'obsidian'
  | 'void_essence'
  | 'steel'
  | 'gold'
  | 'leather'
  | 'star_silk'
  | 'biomech'
  | 'concrete'
  | 'neon_alloy'
  | 'wood'
  | 'bone'
  | 'crystal'
  | 'fabric';

export interface PbrMaps {
  albedo: string;
  normal: string;
  roughness: string;
  height: string;
  metallic: string;
  emissive: string;
  ao: string;
}

export interface PbrSpec {
  preset: PbrPreset;
  seed: number;
  baseColor: string;
  emissiveColor: string;
  emissiveIntensity: number;
  metalness: number;
  roughness: number;
  normalStrength: number;
  /** Generated map data-URLs (256² tiles). */
  maps?: PbrMaps;
  /** If maps were derived from a user image rather than procedurally. */
  sourceImage?: string;
}

export interface MechanicalHook {
  hook_id: string;
  trigger: string;
  chance: number;
  magnitude: number;
  duration_s: number;
}

export interface DurabilityStage {
  stage: number;
  label: string;
  integrity_pct: number;
  tear_coverage: number;
  stat_modifier: number;
}

export interface ObjectiveInfo {
  asset_id: string;
  display_name: string;
  category: Category;
  status: Status;
  flavor_text: string;
  rarity: string;
  materials: string[];
  factions: string[];
  descriptors: string[];
  mechanical_hooks: MechanicalHook[];
  lore_chain: { link: number; node: string; relation: string; text: string }[];
  world_interactions: {
    loot_tables: string[];
    destructible: { enabled: boolean; bits: number; hit_points: number };
    interact_verbs: string[];
    mass_kg: number;
    sound_profile: string;
    footprint_m: [number, number, number];
  };
  thread_weaver_specs: {
    fabric_layers: string[];
    durability_stages: DurabilityStage[];
    current_stage: number;
    cloth_sim: { stiffness: number; damping: number; tear_threshold: number };
    pbr_preset: string;
  };
  mesh: {
    mode: MeshMode;
    glb_path: string;
    tri_count: number;
    floors: number;
  };
  tags: string[];
  version: number;
}

export interface Asset {
  id: string; // asset_id (snake_case)
  displayName: string;
  category: Category;
  status: Status;
  sourceText: string;
  conceptImage?: string; // transparent PNG data URL
  sourceImage?: string; // original uploaded crop, if any
  silhouette: ShapeDef[];
  meshSpec: MeshSpec;
  pbr: PbrSpec;
  /** Tag uids from the Concept Forge bank. */
  tags: string[];
  /** Manual edits of OI fields (merged over the computed JSON). */
  overrides: Partial<Pick<ObjectiveInfo, 'display_name' | 'flavor_text' | 'rarity'>> & {
    extra?: Record<string, unknown>;
  };
  /** Values produced by the syntax pass (persisted so they stay stable). */
  syntax?: {
    flavor_text: string;
    rarity: string;
    descriptors: string[];
    lore: { node: string; relation: string; text: string }[];
    mass_kg: number;
    sound_profile: string;
    interact_verbs: string[];
    hooks: HookParams[];
  };
  comfyPayloads?: Record<string, unknown>;
  comfyResults?: { workflow: string; promptId?: string; images?: string[]; error?: string; at: string }[];
  triCount?: number;
  version: number;
  log: string[];
  createdAt: string;
  updatedAt: string;
}

export type TagGroup = 'Nouns' | 'Adjectives' | 'Verbs' | 'Materials' | 'Factions' | 'Mechanical_Hooks' | 'Loot_Tables' | 'Destruction';

export const TAG_GROUPS: TagGroup[] = [
  'Mechanical_Hooks',
  'Materials',
  'Factions',
  'Loot_Tables',
  'Destruction',
  'Nouns',
  'Adjectives',
  'Verbs',
];

export interface Tag {
  uid: string;
  key: string; // e.g. apply_bleed  (renaming this = global alias)
  group: TagGroup;
  color: string;
  description: string;
  aliases: string[]; // previous keys
  meta?: {
    preset?: PbrPreset;
    trigger?: string;
    magnitude?: number;
    duration_s?: number;
    chance?: number;
    bits?: number;
  };
}

/** Per-asset parameters for a mechanical hook tag (keyed by tag uid so renames flow through). */
export interface HookParams {
  tagUid: string;
  trigger: string;
  chance: number;
  magnitude: number;
  duration_s: number;
}

export type InboxKind = 'text' | 'image';
export type InboxHint = 'auto' | 'reference_sheet' | 'sketch' | 'blueprint';

export interface InboxItem {
  id: string;
  kind: InboxKind;
  text: string;
  image?: string;
  hint: InboxHint;
  /** Comma separated labels for slices in reading order */
  labels?: string;
  status: 'queued' | 'processing' | 'done' | 'error';
  error?: string;
  producedAssetIds?: string[];
  createdAt: string;
}

export type StageName = 'concept' | 'mesh_pbr' | 'syntax' | 'staging';

export interface Job {
  id: string;
  title: string;
  sourceId: string;
  sourceType: 'inbox' | 'asset';
  stage: StageName | 'queued' | 'done' | 'error';
  progress: number; // 0..1
  log: string[];
  startedAt?: string;
  finishedAt?: string;
  error?: string;
  assetIds: string[];
}

export interface BridgeConfig {
  comfyUrl: string;
  unrealUrl: string;
  llmUrl: string;
  llmModel: string;
  llmApiKey: string;
  compilerUrl: string;
  autoSubmitComfy: boolean;
  useLlm: boolean;
  usePythonCompiler: boolean;
  unrealTool: string;
  unrealContentPath: string;
  exportDir: string;
}

export type BridgeId = 'comfy' | 'unreal' | 'llm' | 'compiler';
export type BridgeState = 'unknown' | 'checking' | 'online' | 'offline';
