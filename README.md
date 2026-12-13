# QUALIA — Master Game Asset Factory & Pipeline Studio

## How to click it (Windows)

1. **Double-click `START_QUALIA_STUDIO.bat`.** First run installs everything it needs (internet needed once), puts the
   QUALIA FORGE add-on into Blender, and opens **QUALIA Studio in its own window**. After that it works offline.
2. **Open ComfyUI and Blender** as you normally do. The lights in the top-right of QUALIA Studio turn green.
   One time only: in the **E · Outfit Forge** tab press *Add a ComfyUI workflow* and pick your FLUX edit workflow and your
   `3d_pixel3d_trellis2` workflow (saved from ComfyUI with *Workflow → Export (API)*).
3. **Work.** *E · Outfit Forge*: drop an outfit photo → **1 Extract & Slice** → **2 Send to Trellis 3D** → **3 Push to Blender Avatar**.
   *F · Avatar Forge* drives the Blender human and creatures live. For hundreds of designs overnight, put photos in `inbox/`
   and double-click **`START_NIGHT_SHIFT.bat`**.

Everything lives in one program: QUALIA Studio (tabs A–F) plus its local engine (`qualia_local_bridge.py`, now on
**127.0.0.1:8717**) and the Blender add-on (`qualia_twin_avatar_forge.py`). Nothing goes to the internet; generated files land in `assets/`.

### Ecosystem spine: Coordinator & App Broker (127.0.0.1:8700)
`START_QUALIA_STUDIO.bat` also starts the **Coordinator & App Broker** in a minimized window (or run `START_COORDINATOR.bat`
on its own). It gives every app in the ecosystem a fixed port (8700–8717, no more fights over 8765), checks their health once a
second, restarts the ones it launched, links them on one message bus, and speaks MCP and A2A. Its dashboard is at
http://127.0.0.1:8700, and the **BROKER** tab on the right edge of the studio is the same panel every ecosystem app gets.
The engine moved from 8765 to 8717: saved settings, `.blend` files and your studio project carry over by themselves on the
first start. Cloud mirror: `docker-compose.cloud.yml`. Full details: [`docs/ECOSYSTEM_SPINE.md`](docs/ECOSYSTEM_SPINE.md).

### Blender: QUALIA FORGE tab (N-panel)
- **AAA human**: artist-modelled base body (CC0 MakeHuman assets, `blender_assets/`) with 163-bone game skeleton,
  per-vertex skin weights, eyes, teeth and lashes. Identity (gender, age, height in metres, proportions, heritage),
  physique, and **373 anatomy sliders** across 17 feature groups (brows, eyes, nose, lips, jaw, ears, cheeks, torso, legs,
  hands, 34 expression units, asymmetry…). **Sculpt** button: click a feature on the body and drag; the matching anatomy
  slider follows the mouse (Shift = fine, mirror symmetry on). Save / load characters as `.json`.
- Skin shader with lips, blush, brows, scalp shading, iris colour, and the 10 omni-state looks (scars, zombie, healing wave,
  ghost, glowing veins, scales, chrome…). Skin tone follows heritage until you pick a colour.
- 4-mode hair grown from the real scalp; amputee / prosthetic limbs; 9-slot wardrobe auto-snap with live body binding.
- Creature & Nightmare Forge, pre-rigged; FBX retarget with phase-offset gaits; game-ready GLB / FBX export.


One web app to concept, slice, sketch, extrude, block out, texture, tag, manage and export game assets: weapons, multi-floor buildings, characters, modular apparel, PBR materials and engine-logic JSON. An optional Python compiler and local AI/engine bridges plug in when they're running.

Everything works in the browser with no servers running. The bridges (ComfyUI, Unreal Engine 5 MCP, a local LLM, and the Python compiler) light up when they're reachable. When they're offline, the app falls back to its in-browser pipeline.

```bash
npm install
npm run dev        # http://localhost:5173
npm run build      # type-check + production bundle in dist/
```

## ⚡ WORK / AUTO-BUILD ALL

On first launch the project is pre-loaded with:

| Asset | Source |
|---|---|
| `weeping_obsidian_blade` | “Weeping Obsidian Blade that applies bleed on crit” |
| `apparel_night_star_corset_stress_v1` | Night-Star Bio-Mech Corset with stress lacing, 7 durability stages |
| `modular_hospital_panel_2x2_5m` | Modular hospital wall panel 2 × 2.5 m |
| `blueprint_neon_hospital_3floor` | Hand-drawn 3-floor blueprint image (Floor 1–3 frames) |

The Inbox also starts with a hand-drawn reference box-sheet (8 parts) and three text ideas.

Press **⚡ WORK** and every queued inbox item and every `Idea` asset runs through four stages:

1. **Concept & Silhouette.** Text is parsed and turned into a procedural silhouette (blade, corset, panel, floorplan, lathe prop, sigil…). Images go through Otsu thresholding, frame/blob detection, paper-background flood-fill removal and marching-squares contours. The result is transparent PNG cutouts plus vector outlines with holes.
2. **3D Mesh & PBR.** Builds an extruded mesh with bevel, organic inflation and multi-floor Z-stacking (or a floorplan wall stack, lathe or material ball). It generates seamless Albedo, Normal, Roughness, Height, Metallic, Emissive and AO maps, and prepares the ComfyUI payloads.
3. **Objective Information Syntax.** Auto-tags the asset and writes `asset_id`, `display_name`, `flavor_text`, `mechanical_hooks`, `lore_chain`, `world_interactions` and `thread_weaver_specs`. A local LLM enriches the text when one is online.
4. **Staging.** The asset lands in the Vault with a **dashed “Unverified Staging Asset” border**. **Commit to Game DB** turns the border solid.

## Modules

- **A · Concept Studio**
  - **Reference Board:** PureRef-style pan/zoom board. Drop or paste photos of paper box-sheets and press **✂ Auto-Slice** to get labelled asset slots.
  - **Drawing canvas:** pen pressure, layers, QuickShape (hold still at the end of a stroke to snap to a line, circle, ellipse or rectangle), mirror/quad/radial symmetry, fill and undo.
- **B · 3D Forge**
  - **Track 1, Extruder:** live sliders for depth, bevel/chamfer, inflation, floors, floor height, slab thickness and roof on/off.
  - **Track 2, Blockout:** SketchUp-style Line, Rectangle, Circle, Push/Pull, Offset and Move tools, with `three-bvh-csg` Union/Subtract. Push a face drawn on top of a solid downward and it cuts a hole. Bake the result into a staging asset.
  - **Exports:** `.GLB`, `.GLTF`, `.OBJ`, `.STL`, OI `.JSON`, Unreal DataTable `.CSV`/`.JSON`, and a bundle `.ZIP`.
- **B3 · Thread-Weaver:** preview materials on a mannequin, an asset mesh or a sphere. Derive the full PBR set from any 2D image (with a seamless option), download each map or all of them as a zip, and preview durability tiers 1–7 (Pristine → Disintegrating) with tear masks.
- **C · Asset Vault:** category × status filter matrix, search, inspector with live JSON (editable overrides), hook parameter editor, re-render / re-roll, commit, and whole-DB exports.
- **C · Concept Forge (sidebar):** a bank of Nouns, Adjectives, Verbs, Materials, Factions, Mechanical Hooks, Loot Tables and Destruction tags.
  - Drag a tag onto an asset card, the inspector or a graph node to wire it into the JSON.
  - Double-click a tag to rename it. This is a global alias: every connected asset updates.
- **C · Ontology Graph:** a force-directed node graph, or a Category → Asset → Tag tree. Tags can be dropped onto nodes here too.
- **G · Mesh Forge:** photos → clean, game-ready 3D (`qualia_mesh_forge.py`, `qualia_forge_pipeline.py`).
  - **Outfit → wearable 3D.** Drop a front photo, plus side/back views or a turnaround sheet if you have them.
    - Trellis runs on your ComfyUI with a **draft / high / ultra** profile and best-of-N seeds (the best is picked by silhouette match).
    - The result is aligned to the photos. Every face is labelled garment / skin / background from the photo.
    - Body and skin faces are deleted, so the cut-outs stay **open** (no grey inserts). Studio-grey mannequins and pedestals are ignored.
    - The garment is rebuilt as a thin shell (2.5 mm by default) with the photo texture reprojected.
    - Each piece gets three files:
      - `*_shell.glb`: the game-ready thin shell
      - `*_surface.glb`: the single-layer surface
      - `*_closed.obj`: every hole filled, watertight, for ZBrush
    - Optional: Blender QuadriFlow quad retopology with a baked texture.
    - Mode **isolated** is for product shots of a garment on its own.
  - **Weapon → 3D.** Front and side photos become a textured, watertight mesh, through Trellis or, offline, a visual hull. It is copied to `Artifacts_Jewelry`.
  - **Game Link.** Finds Unreal 5, Unity and Godot 4 projects on your drives. **Link** writes a small live-link script into the project; your `.uproject`, `manifest.json` and `project.godot` are backed up as `*.qualia_bak` first. Every new forge result is then pushed to the running editor or game:
    - **Unreal:** actors tagged `QualiaSlot_<slot>`, or the player pawn during PIE.
    - **Unity:** a `QualiaSlot` component (uses glTFast).
    - **Godot:** nodes in the group `qualia_<slot>`.
- **Realistic skin:** `qualia_skin_maps.py` builds 4K pore / micro-wrinkle / melanin / redness / freckle detail, normal, roughness, cavity and SSS maps for the AAA human (the first launch builds them in the background). Avatar export bakes them onto the game mesh, so GLB/FBX ship with skin textures.
- **VS Code / agents:** the engine speaks MCP at `http://127.0.0.1:8717/mcp`, already registered in `.vscode/mcp.json`. Tools:
  - `forge_outfit`, `forge_weapon`, `job_status`
  - `list_wardrobe`
  - `game_projects`, `game_link`, `game_push`
- **D · API Bridges:** live status dots, URLs, tests and logs. All bridge code lives in `src/services/AssetPipelineAPI.ts`.

## Bridges

| Bridge | Default | Notes |
|---|---|---|
| ComfyUI | `http://127.0.0.1:8188` | Start with `--enable-cors-header "*"`. Templates (`src/services/comfyWorkflows.ts`): Text→Concept, Sketch→Render (ControlNet scribble), Seamless PBR, Image→3D (Hunyuan3D-2 core nodes, TripoSR). Uses `/upload/image` → `/prompt` → `/history` → `/view`. |
| Unreal Engine 5 MCP | `http://127.0.0.1:8000/mcp` | JSON-RPC 2.0 over streamable HTTP: `initialize` → `tools/list` → `tools/call`. Sends the GLB path (plus base64 when < 8 MB) and the Objective Information JSON. Supports `import_asset`, `spawn_actor` or `execute_python` (it generates an `unreal.AssetImportTask` script). |
| LLM | `http://127.0.0.1:11434/v1` | Any OpenAI-compatible server (Ollama, LM Studio, vLLM). Used for flavor text and lore. |
| Python compiler | `http://127.0.0.1:8717` | `server/asset_compiler_server.py`, see below (built into the local engine too). |

## Python companion (`/server`)

```bash
cd server
pip install -r requirements.txt
python asset_compiler_server.py                                    # FastAPI on :8717
python asset_compiler_server.py --batch ./sketches --out ./exports # headless batch
```

Endpoints:

- `GET /health`
- `POST /api/slice`: box-sheet → PNG cutouts
- `POST /api/extrude`: silhouette → GLB, with inflation and Z-stacking
- `POST /api/floorplan`: multi-frame blueprint → multi-floor GLB
- `POST /api/pbr`: image → 7 maps
- `POST /api/store`: writes the GLB and JSON for the Unreal import path
- `POST /api/batch`

Built on OpenCV (Otsu, connected components, `RETR_CCOMP` contours, distance transform) and trimesh/shapely.

## Project data

The project (assets, tags, inbox, bridge settings) lives in the browser's IndexedDB. Writes are debounced, because texture data-URLs are large. Use **⬇ Whole DB .zip** in the Vault to export every GLB, the JSON files, the Unreal DataTable and the tag bank.
