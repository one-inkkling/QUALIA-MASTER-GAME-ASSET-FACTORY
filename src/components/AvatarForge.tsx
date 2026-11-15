// Module F — Avatar Forge: drives the QUALIA Twin Avatar Forge inside Blender live
// (AAA human with 1,274 anatomy morphs, skin, hair, creature assembler, animation, export).
import { useEffect, useState } from 'react';
import { useStore } from '../store/store';
import { engine, postJSON, useBlenderLink, useEngineStatus } from '../services/localBridge';
import { Section } from './common';

type Num = [key: string, label: string, min: number, max: number, def: number, step?: number];

const IDENTITY: Num[] = [
  ['h_gender', 'Gender  (female ↔ male)', 0, 1, 0],
  ['h_age', 'Age  (1 → 25 → 90 yrs)', 0, 1, 0.5],
  ['height', 'Height (m)', 1.2, 2.3, 1.72],
  ['h_proportions', 'Proportions  (uncommon ↔ heroic)', 0, 1, 0.6],
];
const HERITAGE: Num[] = [
  ['h_african', 'African', 0, 1, 0.333],
  ['h_asian', 'Asian', 0, 1, 0.333],
  ['h_caucasian', 'Caucasian', 0, 1, 0.334],
];
const PHYSIQUE: Num[] = [
  ['h_muscle', 'Muscle', 0, 1, 0.5],
  ['h_weight', 'Weight', 0, 1, 0.5],
  ['h_cup', 'Breast size', 0, 1, 0.5],
  ['h_firmness', 'Breast firmness', 0, 1, 0.5],
];
const SKIN: Num[] = [
  ['skin_pores', 'Pore SSS skin', 0, 1, 0.5],
  ['lip_tint', 'Lip tint', 0, 1, 0.55],
  ['blush', 'Blush', 0, 1, 0.25],
  ['brow_density', 'Brow density', 0, 1, 0.7],
  ['skin_weathering', 'Weathering / scars', 0, 1, 0],
  ['skin_zombie', 'Zombie / sinew', 0, 1, 0],
  ['skin_healing', 'Healing wave', 0, 1, 0],
  ['skin_heal_phase', 'Healing front', 0, 1, 0.5],
  ['skin_ghost', 'Ghost / nebula', 0, 1, 0],
  ['skin_glow', 'Glowing veins', 0, 1, 0],
  ['skin_scales', 'Reptilian scales', 0, 1, 0],
  ['skin_chrome', 'Liquid chrome', 0, 1, 0],
  ['skin_stretch', 'Elastic stretch', 0, 1, 0],
];
const HAIR: Num[] = [
  ['hair_length', 'Length', 0.02, 1.6, 0.24],
  ['hair_density', 'Strands', 4, 4000, 260, 1],
  ['hair_gravity', 'Gravity', 0, 3, 1.4],
  ['hair_stiffness', 'Spring stiffness', 0.01, 1, 0.18],
  ['hair_damping', 'Spring damping', 0, 1, 0.12],
];
const CREATURE: Num[] = [
  ['arm_count', 'Arms', 0, 16, 0, 1],
  ['leg_count', 'Legs', 0, 100, 4, 1],
  ['head_count', 'Heads', 1, 7, 1, 1],
  ['tails', 'Tails', 0, 9, 1, 1],
  ['wings', 'Wings', 0, 8, 0, 1],
  ['torso_count', 'Torsos (nightmare)', 2, 24, 4, 1],
  ['creature_scale', 'Scale', 0.2, 6, 1],
];
const PRESETS = [
  ['ATHLETIC_HERO', 'Athletic Hero'],
  ['HEAVY_BODYBUILDER', 'Heavy Bodybuilder'],
  ['SLENDER_RUNWAY', 'Slender / Runway'],
  ['CURVY_THICK', 'Curvy / Thick'],
  ['PETITE_CHIBI', 'Petite / Chibi'],
  ['CYBER_BRUTE', 'Cyber-Brute'],
];
const CPRESETS = [
  ['QUADRUPED_STALKER', 'Quadruped Stalker'],
  ['ARACHNID', '8-Leg Arachnid'],
  ['MULTI_ARMED_ASURA', 'Multi-Armed Asura'],
  ['CENTIPEDE', 'Centipede'],
  ['NIGHTMARE_CHAIN', 'Nightmare Chain'],
  ['FUSED_CHOIR', 'Fused Choir'],
];
const toHex = (c: number[]) => '#' + c.map((v) => Math.round(Math.max(0, Math.min(1, v)) ** (1 / 2.2) * 255).toString(16).padStart(2, '0')).join('');
const fromHex = (h: string) => [1, 3, 5].map((i) => (parseInt(h.slice(i, i + 2), 16) / 255) ** 2.2);

export function AvatarForge() {
  const st = useEngineStatus();
  const toast = useStore((s) => s.toast);
  const [vals, setVals] = useState<Record<string, any>>(() => {
    const v: Record<string, any> = {};
    [...IDENTITY, ...HERITAGE, ...PHYSIQUE, ...SKIN, ...HAIR, ...CREATURE].forEach(([k, , , , d]) => (v[k] = d));
    return { ...v, arm_l: 'NATURAL', arm_r: 'NATURAL', leg_l: 'NATURAL', leg_r: 'NATURAL', hair_mode: 'ANIME', salon_style: 'CURLS', body_type: 'QUADRUPED', chain_mode: 'END_TO_END', skin_tone: [0.78, 0.52, 0.42], eye_color: [0.18, 0.32, 0.12], hair_color: [0.05, 0.03, 0.08] };
  });
  const [fbx, setFbx] = useState('');
  const [target, setTarget] = useState<'human' | 'creature'>('human');
  const [fmt, setFmt] = useState<'GLB' | 'FBX'>('GLB');
  const [msg, setMsg] = useState('');
  const { send, sendParam } = useBlenderLink((m) => {
    if (m.type === 'state' && m.state?.params) setVals((v) => ({ ...v, ...m.state.params }));
    if (m.type === 'ack') {
      if (!m.ok) toast(`${m.cmd}: ${m.message}`, 'err');
      else if (m.cmd === 'retarget') setMsg(`✔ ${m.frames} frames on ${m.mapped} humanoid bones + ${m.gait_limbs} phase-offset limbs`);
      else if (m.cmd === 'export') setMsg('✔ exported ' + m.file);
      else if (m.cmd === 'save_character' && m.character) {
        const blob = new Blob([JSON.stringify(m.character, null, 1)], { type: 'application/json' });
        const a = document.createElement('a');
        a.href = URL.createObjectURL(blob);
        a.download = 'qualia_character.json';
        a.click();
      }
    }
  });
  useEffect(() => {
    if (st?.blender.state?.params) setVals((v) => ({ ...v, ...st.blender.state.params }));
  }, [st?.blender.connected]); // eslint-disable-line react-hooks/exhaustive-deps

  const set = (k: string, v: any) => {
    setVals((s) => ({ ...s, [k]: v }));
    sendParam(k, v);
  };
  const slider = ([k, label, min, max, , step]: Num) => (
    <label key={k} className="slider">
      <span className="slider-label">
        {label}
        <b>{Number(vals[k] ?? 0).toFixed(step === 1 ? 0 : 2)}</b>
      </span>
      <input type="range" min={min} max={max} step={step ?? 0.01} value={vals[k] ?? 0} onChange={(e) => set(k, +e.target.value)} />
    </label>
  );
  const connected = (st?.blender.connected ?? 0) > 0;

  if (st === null) {
    return (
      <div className="empty" style={{ height: '70vh' }}>
        <h3>The QUALIA engine is not running</h3>
        <div className="muted">Start QUALIA Studio with START_QUALIA_STUDIO.bat.</div>
      </div>
    );
  }
  return (
    <div className="avatar-forge">
      <div className="af-banner">
        <span className={`bridge-dot inline ${connected ? 'b-online' : 'b-offline'}`}>
          <i />
          Blender {connected ? 'connected' : 'not connected'}
        </span>
        {!connected && (
          <>
            <span className="muted small">Open Blender: the QUALIA FORGE add-on connects by itself. Changes you make now are applied when it connects.</span>
            <button className="btn sm" onClick={() => postJSON('/api/v1/blender/launch', {}).catch((e) => toast(e.message, 'err'))}>
              Open Blender
            </button>
          </>
        )}
        <span className="grow" />
        <button className="btn sm" onClick={() => send({ type: 'create_human' })}>
          Spawn / rebuild human
        </button>
        <button className="btn sm" onClick={() => send({ type: 'save_character' })}>
          Save character
        </button>
        <label className="btn sm">
          Load character
          <input
            type="file"
            accept=".json"
            hidden
            onChange={async (e) => {
              const f = e.target.files?.[0];
              if (f) send({ type: 'load_character', character: JSON.parse(await f.text()) });
            }}
          />
        </label>
      </div>
      <div className="af-grid">
        <div className="col">
          <Section title="Engine A · Human Forge">
            <div className="grid-btns">
              {PRESETS.map(([k, l]) => (
                <button key={k} className="btn sm" onClick={() => send({ type: 'apply_preset', name: k })}>
                  {l}
                </button>
              ))}
            </div>
            <h4>Identity</h4>
            {IDENTITY.map(slider)}
            <h4>Heritage</h4>
            {HERITAGE.map(slider)}
            <h4>Physique</h4>
            {PHYSIQUE.map(slider)}
            <h4>Face</h4>
            <div className="row">
              <button className="btn sm grow" onClick={() => send({ type: 'randomize_face', amount: 0.45 })}>
                Randomize face
              </button>
              <button className="btn sm grow" onClick={() => send({ type: 'randomize_face', amount: 0.8 })}>
                Wild face
              </button>
            </div>
            <div className="muted small">
              Fine detail (373 sliders: brows, eyes, nose, lips, jaw, ears, cheeks, expressions…) and click-and-drag sculpting live in Blender: QUALIA FORGE tab → Sculpt.
            </div>
            <h4>Limbs</h4>
            <div className="field-grid">
              {['arm_l', 'arm_r', 'leg_l', 'leg_r'].map((k) => (
                <label key={k}>
                  {k.replace('_l', ' left').replace('_r', ' right')}
                  <select className="input" value={vals[k]} onChange={(e) => set(k, e.target.value)}>
                    <option value="NATURAL">Natural</option>
                    <option value="AMPUTEE">Amputee</option>
                    <option value="PROSTHETIC">Prosthetic</option>
                  </select>
                </label>
              ))}
            </div>
          </Section>
        </div>
        <div className="col">
          <Section title="Skin, eyes & make-up">
            <label className="check">
              <input type="checkbox" checked={vals.skin_auto ?? true} onChange={(e) => set('skin_auto', e.target.checked)} /> Skin tone follows heritage
            </label>
            <div className="row wrap">
              {(
                [
                  ['skin_tone', 'Skin'],
                  ['eye_color', 'Iris'],
                  ['hair_color', 'Hair'],
                ] as const
              ).map(([k, l]) => (
                <label key={k} className="check">
                  {l}
                  <input type="color" value={toHex(vals[k])} onChange={(e) => set(k, fromHex(e.target.value))} />
                </label>
              ))}
            </div>
            {SKIN.map(slider)}
          </Section>
          <Section title="Spline hair">
            <select className="input" value={vals.hair_mode} onChange={(e) => (setVals((v) => ({ ...v, hair_mode: e.target.value })), send({ type: 'set_hair', hair_mode: e.target.value, salon_style: vals.salon_style }))}>
              <option value="ANIME">Anime / game chunky ribbons</option>
              <option value="SALON">Salon styled</option>
              <option value="STRANDS">Realistic groomed strands</option>
              <option value="PHYSICS">Auto-spring physics hair</option>
            </select>
            {vals.hair_mode === 'SALON' && (
              <select className="input" value={vals.salon_style} onChange={(e) => (setVals((v) => ({ ...v, salon_style: e.target.value })), send({ type: 'set_hair', hair_mode: 'SALON', salon_style: e.target.value }))}>
                <option value="CURLS">Curls</option>
                <option value="BRAIDS">Braids</option>
                <option value="BUNS">Space buns</option>
              </select>
            )}
            {HAIR.map(slider)}
          </Section>
        </div>
        <div className="col">
          <Section title="Engine B · Creature & Nightmare Forge">
            <div className="grid-btns">
              {CPRESETS.map(([k, l]) => (
                <button key={k} className="btn sm" onClick={() => send({ type: 'apply_preset', name: k })}>
                  {l}
                </button>
              ))}
            </div>
            <select className="input" value={vals.body_type} onChange={(e) => setVals((v) => ({ ...v, body_type: e.target.value }))}>
              <option value="BIPEDAL">Bipedal</option>
              <option value="QUADRUPED">Quadruped beast</option>
              <option value="ARACHNID">8-legged arachnid / spider</option>
              <option value="CENTIPEDE">Segmented centipede</option>
              <option value="NIGHTMARE">Multi-torso fused nightmare chain</option>
            </select>
            {vals.body_type === 'NIGHTMARE' && (
              <select className="input" value={vals.chain_mode} onChange={(e) => setVals((v) => ({ ...v, chain_mode: e.target.value }))}>
                <option value="END_TO_END">Torsos end-to-end</option>
                <option value="BACK_TO_BACK">Torsos back-to-back</option>
              </select>
            )}
            {CREATURE.map(([k, label, min, max, , step]) => (
              <label key={k} className="slider">
                <span className="slider-label">
                  {label}
                  <b>{Number(vals[k]).toFixed(step === 1 ? 0 : 2)}</b>
                </span>
                <input type="range" min={min} max={max} step={step ?? 0.01} value={vals[k]} onChange={(e) => setVals((v) => ({ ...v, [k]: +e.target.value }))} />
              </label>
            ))}
            <button
              className="btn primary"
              onClick={() => {
                const m: Record<string, unknown> = { type: 'create_creature', body_type: vals.body_type, chain_mode: vals.chain_mode };
                CREATURE.forEach(([k]) => (m[k] = vals[k]));
                send(m);
              }}
            >
              Assemble creature in Blender
            </button>
          </Section>
          <Section title="Engine C · Animation & export">
            <div className="row">
              <select className="input" style={{ width: 120 }} value={target} onChange={(e) => setTarget(e.target.value as 'human' | 'creature')}>
                <option value="human">Human</option>
                <option value="creature">Creature</option>
              </select>
              <input className="input grow" value={fbx} onChange={(e) => setFbx(e.target.value)} placeholder="Path to a humanoid .fbx animation" />
            </div>
            <button
              className="btn"
              onClick={() => {
                if (!fbx.trim()) return toast('Type the path of an .fbx animation file', 'warn');
                send({ type: 'retarget', fbx_path: fbx.trim().replace(/^"|"$/g, ''), target });
                setMsg('Retargeting…');
              }}
            >
              Attach &amp; retarget animation
            </button>
            <div className="row">
              <select className="input" style={{ width: 90 }} value={fmt} onChange={(e) => setFmt(e.target.value as 'GLB' | 'FBX')}>
                <option>GLB</option>
                <option>FBX</option>
              </select>
              <button
                className="btn grow"
                onClick={async () => {
                  const s = await engine<{ export_dir: string }>('/api/v1/status');
                  const path = `${s.export_dir}/exports/qualia_${target}_${Date.now()}.${fmt.toLowerCase()}`;
                  send({ type: 'export', path, format: fmt, target });
                  setMsg('Exporting to ' + path + ' …');
                }}
              >
                Export game-ready file
              </button>
            </div>
            {msg && <div className="muted small">{msg}</div>}
          </Section>
        </div>
      </div>
    </div>
  );
}
