// ─── "Objective Information Syntax" — rule-based NL parser + engine JSON writer ─
import type { Asset, Category, HookParams, ObjectiveInfo, PbrPreset, Tag, TagGroup } from '../types';
import { DURABILITY_LABELS } from './pbr';
import { hashString, rng, snake, titleCase } from './util';

const CATEGORY_WORDS: Record<Category, string[]> = {
  Weapons: ['blade', 'sword', 'katana', 'dagger', 'knife', 'axe', 'spear', 'lance', 'staff', 'hammer', 'mace', 'bow', 'rifle', 'gun', 'pistol', 'scythe', 'glaive', 'halberd', 'whip', 'saber', 'sabre', 'weapon', 'claymore', 'rapier', 'wand'],
  Apparel: ['corset', 'cloak', 'coat', 'armor', 'armour', 'helm', 'helmet', 'boots', 'boot', 'gloves', 'gauntlet', 'gauntlets', 'pauldron', 'cuirass', 'dress', 'robe', 'hood', 'mask', 'apparel', 'garment', 'bodice', 'vest', 'jacket', 'skirt', 'chestplate', 'breastplate', 'cape', 'tunic', 'greaves', 'bracers', 'plate'],
  Architecture_Kit: ['panel', 'panels', 'wall', 'building', 'hospital', 'tower', 'door', 'window', 'stair', 'stairs', 'modular', 'blueprint', 'floorplan', 'room', 'house', 'story', 'storey', 'floor', 'floors', 'arch', 'pillar', 'facade', 'kit', 'gate', 'bridge'],
  Characters: ['character', 'npc', 'knight', 'warrior', 'witch', 'creature', 'beast', 'monster', 'golem', 'mage', 'hero', 'villain', 'dragon', 'humanoid', 'soldier', 'merchant', 'priest', 'android', 'cyborg', 'wraith', 'eye', 'nose', 'mouth', 'hair', 'ear', 'face', 'head', 'horn', 'claw', 'tuft', 'lips'],
  Props: ['barrel', 'crate', 'chest', 'lantern', 'lamp', 'bottle', 'potion', 'vase', 'chair', 'table', 'altar', 'statue', 'book', 'skull', 'urn', 'relic', 'totem', 'chalice', 'column', 'prop', 'shield', 'coffin', 'terminal'],
  Materials: ['material', 'texture', 'surface', 'pbr', 'shader', 'tileable', 'seamless'],
  Spells_Skills: ['spell', 'skill', 'ability', 'rune', 'sigil', 'aura', 'curse', 'hex', 'ritual', 'incantation', 'bolt', 'nova', 'glyph', 'emblem'],
};

/** keyword regex → tag uid. */
const LEXICON: [RegExp, string][] = [
  [/bleed|bleeding|hemorrhag|blood/, 'tag_apply_bleed'],
  [/burn|fire|flame|ember|infern/, 'tag_apply_burn'],
  [/poison|venom|toxic|blight/, 'tag_apply_poison'],
  [/frost|freez|ice|cryo|glacial/, 'tag_apply_frost'],
  [/stun|daze|concuss/, 'tag_apply_stun'],
  [/lifesteal|life ?drain|vampir|leech/, 'tag_lifesteal_on_hit'],
  [/stress|tension|strain/, 'tag_stress_tension_meter'],
  [/shred|sunder|rend/, 'tag_armor_shred'],
  [/mana ?drain|siphon/, 'tag_mana_drain'],
  [/echo|spectral|phantom/, 'tag_summon_echo'],
  [/knockback|shockwave|push/, 'tag_knockback'],
  [/regen|heal/, 'tag_heal_over_time'],
  [/glow|radian|light|lantern|lamp|neon/, 'tag_emit_light_aura'],
  [/obsidian/, 'tag_mat_obsidian_glass'],
  [/\bvoid\b|abyss|null/, 'tag_mat_void_essence'],
  [/steel|iron|metal/, 'tag_mat_forged_steel'],
  [/gold|gilded|golden/, 'tag_mat_gilded_gold'],
  [/leather|hide/, 'tag_mat_tanned_leather'],
  [/night[- ]?star|starlight|star[- ]silk|silk/, 'tag_mat_night_star_silk'],
  [/bio[- ]?mech|chitin|organic/, 'tag_mat_biomech_chitin'],
  [/hospital|concrete|clinic|sterile/, 'tag_mat_hospital_concrete'],
  [/cyber|neon|chrome|alloy/, 'tag_mat_neon_alloy'],
  [/wood|oak|timber/, 'tag_mat_aged_wood'],
  [/bone|skull|ossuar/, 'tag_mat_bleached_bone'],
  [/crystal|gem|quartz|prism/, 'tag_mat_resonant_crystal'],
  [/cloth|fabric|linen|cotton|wool/, 'tag_mat_woven_fabric'],
  [/weeping|tear|sorrow/, 'tag_faction_weeping_order'],
  [/night[- ]?star|celestial|astral/, 'tag_faction_night_star_covenant'],
  [/cyber|neon|syndicate|corporate/, 'tag_faction_neon_syndicate'],
  [/cavern|cave|deep|obsidian|mine/, 'tag_faction_deep_caverns_clans'],
  [/\bvoid\b|hollow|heretic/, 'tag_faction_hollow_saints'],
  [/cavern|cave|deep|obsidian/, 'tag_loot_table_deep_caverns'],
  [/cyber|neon|district|hospital/, 'tag_loot_table_neon_district'],
  [/star|celestial|reliqu/, 'tag_loot_table_starfall_reliquary'],
  [/legendary|unique|boss|mythic/, 'tag_loot_table_boss_unique'],
  [/destructib|breakable|shatter|crumbl/, 'tag_3_bit_destructible'],
  [/collapse|multi[- ]?floor|\d[- ]?(story|storey|floor)/, 'tag_structural_collapse'],
  [/weeping/, 'tag_weeping'],
  [/cursed|curse/, 'tag_cursed'],
  [/radiant|holy|shining/, 'tag_radiant'],
  [/serrat|jagged|saw/, 'tag_serrated'],
  [/ancient|elder|forgotten/, 'tag_ancient'],
  [/cyber/, 'tag_cyberpunk'],
  [/bio[- ]?mech/, 'tag_bio_mech'],
  [/modular|kit|panel/, 'tag_modular'],
  [/blade|sword|katana|dagger|saber|claymore/, 'tag_blade'],
  [/corset|bodice/, 'tag_corset'],
  [/panel/, 'tag_panel'],
  [/building|hospital|tower|house|floorplan|blueprint/, 'tag_building'],
  [/sigil|rune|glyph|emblem/, 'tag_sigil'],
  [/relic|artefact|artifact/, 'tag_relic'],
  [/creature|beast|monster|dragon/, 'tag_creature'],
];

const TRIGGERS: [RegExp, string][] = [
  [/crit/, 'on_critical_hit'],
  [/kill|slay/, 'on_kill'],
  [/block|parry/, 'on_block'],
  [/equip|wear/, 'on_equip'],
  [/heavy|charged/, 'on_heavy_attack'],
  [/damage taken|hit taken|struck|when hit/, 'on_damage_taken'],
  [/hit|strike|attack/, 'on_hit'],
  [/cast/, 'on_cast'],
  [/dodge|roll/, 'on_dodge'],
];

const CATEGORY_DEFAULT_TAGS: Record<Category, string[]> = {
  Weapons: ['tag_slash', 'tag_equip', 'tag_1_bit_breakable'],
  Apparel: ['tag_wear', 'tag_equip', 'tag_cloth_tear_7_stage'],
  Architecture_Kit: ['tag_3_bit_destructible', 'tag_modular', 'tag_climb'],
  Characters: ['tag_creature'],
  Props: ['tag_open', 'tag_1_bit_breakable', 'tag_loot_table_common_crafting'],
  Materials: [],
  Spells_Skills: ['tag_cast'],
};

const PRESET_BY_CATEGORY: Record<Category, PbrPreset> = {
  Weapons: 'steel',
  Apparel: 'fabric',
  Architecture_Kit: 'concrete',
  Characters: 'bone',
  Props: 'wood',
  Materials: 'concrete',
  Spells_Skills: 'crystal',
};

export interface ParsedIdea {
  category: Category;
  archetype: string;
  displayName: string;
  assetId: string;
  tagUids: string[];
  newHookTags: { key: string; trigger: string }[];
  hooks: HookParams[];
  floors: number;
  dims?: [number, number];
  preset: PbrPreset;
  descriptors: string[];
  wantsFloorplan: boolean;
  seed: number;
}

function tokenize(s: string): string[] {
  return s.toLowerCase().replace(/[^a-z0-9\s-]/g, ' ').split(/[\s]+/).filter(Boolean);
}

export function detectCategory(text: string): { category: Category; archetype: string } {
  const toks = tokenize(text).flatMap((t) => [t, ...t.split('-')]);
  let best: Category = 'Props';
  let bestScore = 0;
  let archetype = '';
  let bestPos = 1e9;
  (Object.keys(CATEGORY_WORDS) as Category[]).forEach((c) => {
    let score = 0;
    let firstHit = '';
    let pos = 1e9;
    toks.forEach((t, i) => {
      const singular = t.replace(/s$/, '');
      if (CATEGORY_WORDS[c].includes(t) || CATEGORY_WORDS[c].includes(singular)) {
        score++;
        if (!firstHit) {
          firstHit = CATEGORY_WORDS[c].includes(t) ? t : singular;
          pos = i;
        }
      }
    });
    // later nouns ("... obsidian blade") are usually the head noun → slight boost
    const weighted = score + (pos < 1e9 ? pos * 0.01 : 0);
    if (score > 0 && (weighted > bestScore || (weighted === bestScore && pos < bestPos))) {
      best = c;
      bestScore = weighted;
      archetype = firstHit;
      bestPos = pos;
    }
  });
  // apparel overrides weapon/architecture if a garment noun is the head noun
  return { category: best, archetype: archetype || defaultArchetype(best) };
}

function defaultArchetype(c: Category): string {
  return { Weapons: 'blade', Apparel: 'plate', Architecture_Kit: 'panel', Characters: 'humanoid', Props: 'crate', Materials: 'material', Spells_Skills: 'sigil' }[c];
}

export function displayNameFrom(text: string): string {
  const head = text
    .split(/\b(that|which|who|with|applies|applying|for|to)\b|[,.;:(]/i)[0]
    .trim();
  return titleCase(head.length > 2 ? head : text).slice(0, 60);
}

/** Parses a raw idea line into category, tags, hooks, dimensions and floor count. */
export function parseIdea(text: string, bank: Tag[]): ParsedIdea {
  const lower = text.toLowerCase();
  const { category, archetype } = detectCategory(text);
  const displayName = displayNameFrom(text);
  const tagSet = new Set<string>();
  const bankUids = new Set(bank.map((t) => t.uid));
  for (const [re, uid] of LEXICON) if (re.test(lower) && bankUids.has(uid)) tagSet.add(uid);
  for (const u of CATEGORY_DEFAULT_TAGS[category]) if (bankUids.has(u)) tagSet.add(u);
  // also match any user-created tag whose key words appear in the text
  for (const t of bank) {
    const words = t.key.replace(/^(mat|faction|loot_table|tag)_/, '').split('_').filter((w) => w.length > 3);
    if (words.length && words.every((w) => lower.includes(w))) tagSet.add(t.uid);
  }

  // "applies X on Y" / "inflicts X when Y"
  const hooks: HookParams[] = [];
  const newHookTags: { key: string; trigger: string }[] = [];
  const re = /(?:appl(?:y|ies|ying)|inflicts?|causes?|grants?|triggers?)\s+([a-z\s-]+?)\s+(?:on|when|upon|after)\s+([a-z\s-]+?)(?:[,.;]|$|\band\b)/gi;
  let m: RegExpExecArray | null;
  while ((m = re.exec(lower))) {
    const effect = snake(m[1].replace(/\b(a|an|the|stacks? of)\b/g, ''));
    const trig = TRIGGERS.find(([r]) => r.test(m![2]))?.[1] ?? `on_${snake(m[2])}`;
    const key = effect.startsWith('apply_') ? effect : `apply_${effect}`;
    const existing = bank.find((t) => t.group === 'Mechanical_Hooks' && (t.key === key || t.key === effect || t.aliases.includes(key) || t.aliases.includes(effect) || t.key.startsWith(`${effect}_`)));
    if (existing) {
      tagSet.add(existing.uid);
      hooks.push({ tagUid: existing.uid, trigger: trig, chance: existing.meta?.chance ?? 1, magnitude: existing.meta?.magnitude ?? 10, duration_s: existing.meta?.duration_s ?? 5 });
    } else newHookTags.push({ key, trigger: trig });
  }
  // a lone trigger phrase ("bleed on crit") without verb
  if (!hooks.length) {
    const t2 = /([a-z]+)\s+on\s+(crit|critical|hit|kill|block|equip)/.exec(lower);
    if (t2) {
      const key = `apply_${t2[1]}`;
      const ex = bank.find((t) => t.key === key);
      const trig = TRIGGERS.find(([r]) => r.test(t2[2]))?.[1] ?? 'on_hit';
      if (ex) {
        tagSet.add(ex.uid);
        hooks.push({ tagUid: ex.uid, trigger: trig, chance: 1, magnitude: ex.meta?.magnitude ?? 10, duration_s: ex.meta?.duration_s ?? 5 });
      }
    }
  }

  const floorsMatch = /(\d+)\s*[- ]?\s*(story|storey|stories|floor|floors|level|levels)/.exec(lower);
  const wordFloors: Record<string, number> = { one: 1, two: 2, three: 3, four: 4, five: 5, six: 6 };
  const wf = /\b(one|two|three|four|five|six)[- ](story|storey|floor|level)/.exec(lower);
  const floors = floorsMatch ? Math.min(12, parseInt(floorsMatch[1], 10)) : wf ? wordFloors[wf[1]] : 1;
  const dm = /(\d+(?:[._]\d+)?)\s*x\s*(\d+(?:[._]\d+)?)\s*m?/.exec(lower);
  const dims: [number, number] | undefined = dm ? [parseFloat(dm[1].replace('_', '.')), parseFloat(dm[2].replace('_', '.'))] : undefined;

  // material preset: first material tag found
  const matTag = bank.find((t) => t.group === 'Materials' && tagSet.has(t.uid) && t.meta?.preset);
  const preset = matTag?.meta?.preset ?? PRESET_BY_CATEGORY[category];
  const descriptors = bank.filter((t) => t.group === 'Adjectives' && tagSet.has(t.uid)).map((t) => t.key);
  const wantsFloorplan = category === 'Architecture_Kit' && /(floorplan|floor plan|blueprint|building|tower|house|layout)/.test(lower) && !/panel/.test(lower);
  const baseId = snake(displayName) || 'asset';
  return {
    category,
    archetype,
    displayName,
    assetId: baseId,
    tagUids: [...tagSet],
    newHookTags,
    hooks,
    floors,
    dims,
    preset,
    descriptors,
    wantsFloorplan,
    seed: hashString(text),
  };
}

// ─── Flavor & lore authoring (deterministic, seeded) ─────────────────────────

const HOOK_PHRASES: Record<string, string> = {
  apply_bleed: 'weeps crimson from every wound it opens',
  apply_burn: 'leaves cinders where it lands',
  apply_poison: 'carries a slow, patient venom',
  apply_frost: 'breathes a frost that stills the blood',
  apply_stun: 'rings skulls like temple bells',
  lifesteal_on_hit: 'drinks a little of every life it touches',
  stress_tension_meter: 'creaks and sings as the strain mounts',
  armor_shred: 'peels plate like bark',
  mana_drain: 'siphons the arcane from its victims',
  summon_echo: 'leaves a ghost of each strike hanging in the air',
  knockback: 'hits with the weight of a landslide',
  heal_over_time: 'mends its bearer slowly',
  shield_on_block: 'answers every blow with a barrier',
  emit_light_aura: 'sheds a cold, steady light',
};

const OPENERS: Record<Category, string[]> = {
  Weapons: ['Forged in', 'Quenched in', 'Hammered from', 'Grown from'],
  Apparel: ['Stitched from', 'Laced with', 'Tailored in', 'Woven from'],
  Architecture_Kit: ['Cast in', 'Poured from', 'Assembled from', 'Bolted together from'],
  Characters: ['Born of', 'Shaped from', 'Risen from', 'Bound in'],
  Props: ['Carved from', 'Crafted from', 'Salvaged from', 'Bound in'],
  Materials: ['A surface of', 'A lattice of', 'A skin of', 'A weave of'],
  Spells_Skills: ['Scribed in', 'Channelled through', 'Etched in', 'Sung through'],
};

const RARITIES = ['Common', 'Uncommon', 'Rare', 'Epic', 'Legendary'];

export function authorSyntax(asset: Asset, bank: Tag[]): NonNullable<Asset['syntax']> {
  const r = rng(hashString(asset.id + asset.sourceText));
  const tags = asset.tags.map((u) => bank.find((t) => t.uid === u)).filter(Boolean) as Tag[];
  const mats = tags.filter((t) => t.group === 'Materials');
  const facs = tags.filter((t) => t.group === 'Factions');
  const hooks = tags.filter((t) => t.group === 'Mechanical_Hooks');
  const loots = tags.filter((t) => t.group === 'Loot_Tables');
  const adjs = tags.filter((t) => t.group === 'Adjectives');
  const pick = <T,>(a: T[]) => a[Math.floor(r() * a.length)];
  const matPhrase = mats.length ? mats.map((m) => m.description.toLowerCase()).slice(0, 2).join(' and ') : 'nameless stuff';
  const facName = facs.length ? titleCase(facs[0].key.replace(/^faction_/, '')) : 'an unknown hand';
  const hookPhrase = hooks.length ? HOOK_PHRASES[hooks[0].key] ?? `channels ${hooks[0].key.replace(/_/g, ' ')}` : 'waits for a purpose';
  const flavor = `${pick(OPENERS[asset.category])} ${matPhrase} by ${facs.length ? 'the ' : ''}${facName}, the ${asset.displayName} ${hookPhrase}.`;
  const legendary = adjs.some((a) => ['weeping', 'cursed', 'ancient', 'radiant'].includes(a.key)) || loots.some((l) => l.key.includes('boss'));
  const rarity = legendary ? pick(['Epic', 'Legendary']) : RARITIES[Math.floor(r() * 3)];
  const lore: { node: string; relation: string; text: string }[] = [];
  if (facs[0]) lore.push({ node: facs[0].key, relation: 'crafted_by', text: facs[0].description });
  if (mats[0]) lore.push({ node: mats[0].key, relation: 'composed_of', text: mats[0].description });
  if (loots[0]) lore.push({ node: loots[0].key, relation: 'found_in', text: loots[0].description });
  lore.push({ node: `event_${snake(asset.displayName)}_origin`, relation: 'witnessed', text: `The first ${asset.displayName} surfaced during the ${pick(['Long Eclipse', 'Glass Rain', 'Neon Riots', 'Starfall', 'Hollow Schism'])}.` });
  const massBase: Record<Category, number> = { Weapons: 3.2, Apparel: 1.4, Architecture_Kit: 420, Characters: 80, Props: 18, Materials: 0, Spells_Skills: 0 };
  const sounds: Record<Category, string> = { Weapons: 'sfx_metal_ring', Apparel: 'sfx_cloth_rustle', Architecture_Kit: 'sfx_concrete_impact', Characters: 'sfx_footstep_flesh', Props: 'sfx_wood_knock', Materials: 'sfx_none', Spells_Skills: 'sfx_arcane_whoosh' };
  const verbs = tags.filter((t) => t.group === 'Verbs').map((t) => t.key);
  const prev = asset.syntax?.hooks ?? [];
  const hookParams: HookParams[] = hooks.map((h) => {
    const p = prev.find((x) => x.tagUid === h.uid);
    return p ?? { tagUid: h.uid, trigger: h.meta?.trigger ?? 'on_hit', chance: h.meta?.chance ?? 1, magnitude: h.meta?.magnitude ?? 10, duration_s: h.meta?.duration_s ?? 5 };
  });
  return {
    flavor_text: flavor,
    rarity,
    descriptors: adjs.map((a) => a.key),
    lore,
    mass_kg: +(massBase[asset.category] * (0.7 + r() * 0.6)).toFixed(2),
    sound_profile: mats[0] ? `sfx_${mats[0].key.replace(/^mat_/, '')}` : sounds[asset.category],
    interact_verbs: verbs,
    hooks: hookParams,
  };
}

export function durabilityStages(): ObjectiveInfo['thread_weaver_specs']['durability_stages'] {
  const cov = [0, 0.03, 0.08, 0.15, 0.25, 0.38, 0.55];
  return DURABILITY_LABELS.map((label, i) => ({
    stage: i + 1,
    label,
    integrity_pct: Math.round(100 - (i / 6) * 100),
    tear_coverage: cov[i],
    stat_modifier: +(1 - i * 0.12).toFixed(2),
  }));
}

function groupKeys(tags: Tag[], g: TagGroup) {
  return tags.filter((t) => t.group === g).map((t) => t.key);
}

/** Builds the complete engine JSON from asset state + live tag bank (aliases resolve here). */
export function buildObjectiveInfo(asset: Asset, bank: Tag[], footprint: [number, number, number] = [1, 1, 1]): ObjectiveInfo {
  const tags = asset.tags.map((u) => bank.find((t) => t.uid === u)).filter(Boolean) as Tag[];
  const syn = asset.syntax;
  const hookTags = tags.filter((t) => t.group === 'Mechanical_Hooks');
  const dest = tags.filter((t) => t.group === 'Destruction');
  const bits = dest.reduce((m, t) => Math.max(m, t.meta?.bits ?? 0), 0);
  const indestructible = dest.some((t) => t.key === 'indestructible' || t.uid === 'tag_indestructible');
  const twStage = (asset.overrides.extra?.thread_weaver_stage as number | undefined) ?? 1;
  const info: ObjectiveInfo = {
    asset_id: asset.id,
    display_name: asset.overrides.display_name ?? asset.displayName,
    category: asset.category,
    status: asset.status,
    flavor_text: asset.overrides.flavor_text ?? syn?.flavor_text ?? '',
    rarity: asset.overrides.rarity ?? syn?.rarity ?? 'Common',
    materials: groupKeys(tags, 'Materials'),
    factions: groupKeys(tags, 'Factions'),
    descriptors: [...groupKeys(tags, 'Adjectives'), ...groupKeys(tags, 'Nouns')],
    mechanical_hooks: hookTags.map((t) => {
      const p = syn?.hooks.find((h) => h.tagUid === t.uid);
      return {
        hook_id: t.key,
        trigger: p?.trigger ?? t.meta?.trigger ?? 'on_hit',
        chance: p?.chance ?? t.meta?.chance ?? 1,
        magnitude: p?.magnitude ?? t.meta?.magnitude ?? 10,
        duration_s: p?.duration_s ?? t.meta?.duration_s ?? 5,
      };
    }),
    lore_chain: (syn?.lore ?? []).map((l, i) => {
      // resolve aliased nodes to current keys
      const t = bank.find((b) => b.aliases.includes(l.node));
      return { link: i + 1, node: t ? t.key : l.node, relation: l.relation, text: l.text };
    }),
    world_interactions: {
      loot_tables: groupKeys(tags, 'Loot_Tables'),
      destructible: { enabled: !indestructible && bits > 0, bits, hit_points: indestructible ? -1 : Math.round((bits || 1) * (asset.category === 'Architecture_Kit' ? 500 : 60)) },
      interact_verbs: groupKeys(tags, 'Verbs'),
      mass_kg: syn?.mass_kg ?? 1,
      sound_profile: syn?.sound_profile ?? 'sfx_default',
      footprint_m: footprint.map((v) => +v.toFixed(3)) as [number, number, number],
    },
    thread_weaver_specs: {
      fabric_layers: asset.category === 'Apparel' ? ['outer_shell', 'boning_structure', 'lining'] : ['surface'],
      durability_stages: durabilityStages(),
      current_stage: twStage,
      cloth_sim: asset.category === 'Apparel' ? { stiffness: 0.62, damping: 0.18, tear_threshold: 0.85 } : { stiffness: 1, damping: 0, tear_threshold: 1 },
      pbr_preset: asset.pbr.preset,
    },
    mesh: {
      mode: asset.meshSpec.mode,
      glb_path: `/Game/Qualia/${asset.category}/${asset.id}.glb`,
      tri_count: asset.triCount ?? 0,
      floors: asset.meshSpec.floors,
    },
    tags: tags.map((t) => t.key),
    version: asset.version,
  };
  if (asset.overrides.extra) {
    const { thread_weaver_stage: _ignored, ...rest } = asset.overrides.extra as Record<string, unknown>;
    void _ignored;
    Object.assign(info as unknown as Record<string, unknown>, rest);
  }
  return info;
}

/** Unreal DataTable rows (FQualiaAssetRow). */
export function toUnrealRow(info: ObjectiveInfo): Record<string, string | number> {
  return {
    Name: info.asset_id,
    DisplayName: info.display_name,
    Category: info.category,
    Rarity: info.rarity,
    FlavorText: info.flavor_text,
    Materials: info.materials.join('|'),
    Factions: info.factions.join('|'),
    MechanicalHooks: info.mechanical_hooks.map((h) => `${h.hook_id}@${h.trigger}:${h.magnitude}`).join('|'),
    LootTables: info.world_interactions.loot_tables.join('|'),
    DestructibleBits: info.world_interactions.destructible.bits,
    HitPoints: info.world_interactions.destructible.hit_points,
    MassKg: info.world_interactions.mass_kg,
    MeshPath: info.mesh.glb_path,
    TriCount: info.mesh.tri_count,
    Floors: info.mesh.floors,
    PbrPreset: info.thread_weaver_specs.pbr_preset,
    Status: info.status,
  };
}

export function toUnrealCsv(rows: Record<string, string | number>[]): string {
  if (!rows.length) return '';
  const cols = Object.keys(rows[0]);
  const esc = (v: string | number) => {
    const s = String(v);
    return /[",\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
  };
  // UE DataTable CSV: first column header is "---" (row name)
  return ['---,' + cols.slice(1).join(','), ...rows.map((r) => cols.map((c) => esc(r[c])).join(','))].join('\n');
}
