// Pre-loaded project samples so "⚡ WORK" can be tested immediately on launch.
import { useStore } from '../store/store';
import { makeAsset, baseMeshSpec } from '../lib/pipeline';
import { defaultPbr } from '../lib/pbr';
import { parseIdea } from '../lib/syntax';
import { drawBlueprint3F, drawReferenceSheet, REFERENCE_SHEET_LABELS } from './sampleArt';
import type { Category, PbrPreset } from '../types';

interface SampleDef {
  id: string;
  displayName: string;
  category: Category;
  text: string;
  preset: PbrPreset;
  image?: () => string;
  floorplan?: boolean;
}

export const SAMPLE_ASSETS: SampleDef[] = [
  {
    id: 'weeping_obsidian_blade',
    displayName: 'Weeping Obsidian Blade',
    category: 'Weapons',
    text: 'Weeping Obsidian Blade that applies bleed on crit',
    preset: 'obsidian',
  },
  {
    id: 'apparel_night_star_corset_stress_v1',
    displayName: 'Night-Star Bio-Mech Corset (Stress v1)',
    category: 'Apparel',
    text: 'Night-Star Bio-Mech Corset with stress tension lacing that tears through 7 durability stages',
    preset: 'star_silk',
  },
  {
    id: 'modular_hospital_panel_2x2_5m',
    displayName: 'Modular Hospital Panel 2x2.5m',
    category: 'Architecture_Kit',
    text: 'Modular hospital wall panel 2x2_5m with clinical window, 3-bit destructible',
    preset: 'concrete',
  },
  {
    id: 'blueprint_neon_hospital_3floor',
    displayName: 'Neon Hospital Blueprint (3 Floors)',
    category: 'Architecture_Kit',
    text: '3-floor cyberpunk neon hospital blueprint, structural collapse enabled',
    preset: 'concrete',
    image: drawBlueprint3F,
    floorplan: true,
  },
];

export function seedProject() {
  const st = useStore.getState();
  if (st.seeded) return;
  st.markSeeded();
  const bank = st.tags;
  for (const s of SAMPLE_ASSETS) {
    if (st.assets.some((a) => a.id === s.id)) continue;
    const parsed = parseIdea(s.text, bank);
    const img = s.image?.();
    st.upsertAsset(
      makeAsset({
        id: s.id,
        displayName: s.displayName,
        category: s.category,
        sourceText: s.text,
        sourceImage: img,
        conceptImage: img,
        tags: parsed.tagUids,
        pbr: defaultPbr(s.preset, parsed.seed % 100000),
        meshSpec: baseMeshSpec(s.floorplan ? { mode: 'floorplan', floors: 3, floorHeight: 3.5 } : {}),
        log: [`${new Date().toISOString()} pre-loaded sample`],
      }),
    );
  }
  st.addInbox({ kind: 'image', text: 'Character & kit reference sheet', image: drawReferenceSheet(), hint: 'reference_sheet', labels: REFERENCE_SHEET_LABELS });
  st.addInbox({ kind: 'text', text: '3-story cyberpunk hospital modular panels', hint: 'auto' });
  st.addInbox({ kind: 'text', text: 'Void Sigil of the Hollow Saints that applies mana drain on cast', hint: 'auto' });
  st.addInbox({ kind: 'text', text: 'Ancient obsidian lantern that glows in the deep caverns', hint: 'auto' });
}
