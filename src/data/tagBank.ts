// Default Concept Forge tag bank. `uid` is stable forever; `key` is the
// renameable public ID (global aliasing updates every asset through the uid).
import type { PbrPreset, Tag, TagGroup } from '../types';

const GROUP_COLOR: Record<TagGroup, string> = {
  Mechanical_Hooks: '#ff5a6e',
  Materials: '#4fd1ff',
  Factions: '#c58bff',
  Loot_Tables: '#ffcf3f',
  Destruction: '#ff9a3c',
  Nouns: '#7ee787',
  Adjectives: '#f4a6d7',
  Verbs: '#9fb4ff',
};

export const groupColor = (g: TagGroup) => GROUP_COLOR[g];

type Def = [key: string, description: string, meta?: Tag['meta']];

const DEFS: Record<TagGroup, Def[]> = {
  Mechanical_Hooks: [
    ['apply_bleed', 'Applies stacking Bleed damage-over-time', { trigger: 'on_critical_hit', magnitude: 12, duration_s: 6, chance: 1 }],
    ['apply_burn', 'Ignites the target', { trigger: 'on_hit', magnitude: 8, duration_s: 4, chance: 0.25 }],
    ['apply_poison', 'Applies Poison; reduces healing', { trigger: 'on_hit', magnitude: 5, duration_s: 10, chance: 0.3 }],
    ['apply_frost', 'Slows target movement & attack speed', { trigger: 'on_hit', magnitude: 0.3, duration_s: 3, chance: 0.2 }],
    ['apply_stun', 'Stuns target', { trigger: 'on_heavy_attack', magnitude: 1, duration_s: 1.5, chance: 0.15 }],
    ['lifesteal_on_hit', 'Heals wielder for % of damage dealt', { trigger: 'on_hit', magnitude: 0.08, duration_s: 0, chance: 1 }],
    ['stress_tension_meter', 'Garment stress meter: fills under strain, tears at max', { trigger: 'on_damage_taken', magnitude: 1, duration_s: 0, chance: 1 }],
    ['armor_shred', 'Reduces target armor per hit', { trigger: 'on_hit', magnitude: 4, duration_s: 8, chance: 0.5 }],
    ['mana_drain', 'Drains target mana', { trigger: 'on_hit', magnitude: 6, duration_s: 0, chance: 0.4 }],
    ['summon_echo', 'Spawns a spectral echo of the attack', { trigger: 'on_kill', magnitude: 1, duration_s: 5, chance: 0.2 }],
    ['knockback', 'Pushes target away', { trigger: 'on_heavy_attack', magnitude: 3, duration_s: 0, chance: 1 }],
    ['heal_over_time', 'Restores health over time', { trigger: 'on_equip', magnitude: 2, duration_s: 10, chance: 1 }],
    ['shield_on_block', 'Grants a barrier when blocking', { trigger: 'on_block', magnitude: 25, duration_s: 4, chance: 1 }],
    ['emit_light_aura', 'Emits a light/aura volume', { trigger: 'passive', magnitude: 400, duration_s: 0, chance: 1 }],
  ],
  Materials: [
    ['mat_obsidian_glass', 'Volcanic glass, razor fractures', { preset: 'obsidian' }],
    ['mat_void_essence', 'Condensed nothingness, glows violet', { preset: 'void_essence' }],
    ['mat_forged_steel', 'Brushed forged steel', { preset: 'steel' }],
    ['mat_gilded_gold', 'Gold leaf over alloy', { preset: 'gold' }],
    ['mat_tanned_leather', 'Cured hide', { preset: 'leather' }],
    ['mat_night_star_silk', 'Midnight silk woven with starlight', { preset: 'star_silk' }],
    ['mat_biomech_chitin', 'Grown chitin fused with machinery', { preset: 'biomech' }],
    ['mat_hospital_concrete', 'Sterile cast concrete tiles', { preset: 'concrete' }],
    ['mat_neon_alloy', 'Cyberpunk alloy with neon inlays', { preset: 'neon_alloy' }],
    ['mat_aged_wood', 'Weathered hardwood', { preset: 'wood' }],
    ['mat_bleached_bone', 'Sun-bleached bone', { preset: 'bone' }],
    ['mat_resonant_crystal', 'Singing crystal lattice', { preset: 'crystal' }],
    ['mat_woven_fabric', 'Common woven cloth', { preset: 'fabric' }],
  ],
  Factions: [
    ['faction_weeping_order', 'Monastic smiths who temper blades in their own tears'],
    ['faction_night_star_covenant', 'Couturiers of the night sky; bio-mech tailors'],
    ['faction_neon_syndicate', 'Corporate cartel ruling the neon districts'],
    ['faction_deep_caverns_clans', 'Subterranean miners of obsidian & crystal'],
    ['faction_iron_choir', 'Militant engineers'],
    ['faction_hollow_saints', 'Void-touched heretics'],
  ],
  Loot_Tables: [
    ['loot_table_deep_caverns', 'Drops in the Deep Caverns biome'],
    ['loot_table_neon_district', 'Drops in the Neon District'],
    ['loot_table_starfall_reliquary', 'Starfall Reliquary vault'],
    ['loot_table_boss_unique', 'Unique boss drop'],
    ['loot_table_common_crafting', 'Common crafting pool'],
  ],
  Destruction: [
    ['3_bit_destructible', '8-state destruction (3 bits): intact → rubble', { bits: 3 }],
    ['1_bit_breakable', 'Intact / broken', { bits: 1 }],
    ['cloth_tear_7_stage', 'Thread-Weaver 7-stage cloth durability', { bits: 3 }],
    ['structural_collapse', 'Supports collapse simulation; drops upper floors', { bits: 2 }],
    ['indestructible', 'Cannot be damaged', { bits: 0 }],
  ],
  Nouns: [
    ['blade', 'Edged weapon'],
    ['corset', 'Structured bodice garment'],
    ['panel', 'Modular architecture panel'],
    ['building', 'Multi-floor structure'],
    ['sigil', 'Arcane emblem'],
    ['relic', 'Ancient artefact'],
    ['creature', 'Living entity'],
  ],
  Adjectives: [
    ['weeping', 'Constantly leaking / sorrowful'],
    ['cursed', 'Bears a malediction'],
    ['radiant', 'Emits light'],
    ['serrated', 'Saw-toothed edge'],
    ['ancient', 'Of a forgotten age'],
    ['cyberpunk', 'High-tech, low-life'],
    ['bio_mech', 'Organic machinery'],
    ['modular', 'Snaps to a grid kit'],
  ],
  Verbs: [
    ['slash', 'Primary attack verb'],
    ['pierce', 'Thrust attack'],
    ['equip', 'Can be equipped'],
    ['wear', 'Can be worn'],
    ['open', 'Can be opened'],
    ['enter', 'Can be entered'],
    ['climb', 'Can be climbed'],
    ['cast', 'Can be cast'],
    ['break', 'Can be broken'],
  ],
};

export function defaultTagBank(): Tag[] {
  const out: Tag[] = [];
  (Object.keys(DEFS) as TagGroup[]).forEach((g) => {
    for (const [key, description, meta] of DEFS[g]) {
      out.push({ uid: `tag_${key}`, key, group: g, color: GROUP_COLOR[g], description, aliases: [], meta });
    }
  });
  return out;
}

export function presetForMaterialTag(t: Tag | undefined): PbrPreset | undefined {
  return t?.meta?.preset;
}
