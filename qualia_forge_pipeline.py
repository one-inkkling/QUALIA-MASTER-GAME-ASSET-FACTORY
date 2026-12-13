"""QUALIA Forge pipeline: sharper Trellis runs + the Mesh Forge post chain, wired into the bridge.

    - quality profiles (draft / high / ultra) patched into ANY Trellis / Hunyuan3D / TripoSG style workflow by input
      name, clamped to what the installed nodes accept (ComfyUI /object_info)
    - clean RGBA input (tight crop, square pad, 1024+ px, transparent pixels black so no grey 'insert' gets modelled)
    - best-of-N seeds, scored by how well the 3D silhouette matches the picture
    - post chain: worn garments (true cut-outs, thin shell, ZBrush closed copy), isolated pieces (cap removal),
      weapons / props (hard-surface clean-up, real size)
    - optional Blender headless retopology (QuadriFlow) + texture bake for game-ready quads

The bridge imports this module and calls register(app, bridge_module). Nothing here talks to the network except
ComfyUI on this machine.
"""
from __future__ import annotations

import io
import json
import math
import random
import shutil
import subprocess
import tempfile
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any, Callable, Optional

import cv2
import numpy as np

import qualia_mesh_forge as mf

try:  # route annotations are resolved at module level (from __future__ import annotations)
    from fastapi import File, Form, HTTPException, UploadFile
except ImportError:  # pragma: no cover - the pipeline itself works without the web stack
    File = Form = HTTPException = UploadFile = None  # type: ignore

# ─────────────────────────────────────────────────────────────────────────────
# Quality profiles
# ─────────────────────────────────────────────────────────────────────────────

# input name (lower case) -> value per profile. Only inputs that exist in the workflow are touched.
TRELLIS_PROFILES: dict[str, dict[str, Any]] = {
    "draft": {
        "ss_sampling_steps": 12, "slat_sampling_steps": 12, "sparse_structure_steps": 12, "steps": 20, "num_inference_steps": 25,
        "ss_guidance_strength": 7.5, "slat_guidance_strength": 3.0,
        "texture_size": 1024, "texture_resolution": 1024, "simplify": 0.95, "mesh_simplify": 0.95,
        "octree_resolution": 256, "resolution": 256, "target_face_num": 100000, "max_facenum": 100000, "face_count": 100000,
        "decimate_target": 100000, "max_num_faces": 100000,
    },
    "high": {
        "ss_sampling_steps": 30, "slat_sampling_steps": 30, "sparse_structure_steps": 30, "steps": 40, "num_inference_steps": 50,
        "ss_guidance_strength": 7.5, "slat_guidance_strength": 3.0,
        "texture_size": 2048, "texture_resolution": 2048, "simplify": 0.8, "mesh_simplify": 0.8,
        "octree_resolution": 384, "resolution": 384, "target_face_num": 400000, "max_facenum": 400000, "face_count": 400000,
        "decimate_target": 400000, "max_num_faces": 400000,
    },
    "ultra": {
        "ss_sampling_steps": 50, "slat_sampling_steps": 50, "sparse_structure_steps": 50, "steps": 60, "num_inference_steps": 75,
        "ss_guidance_strength": 8.0, "slat_guidance_strength": 3.5,
        "texture_size": 4096, "texture_resolution": 4096, "simplify": 0.5, "mesh_simplify": 0.5,
        "octree_resolution": 512, "resolution": 512, "target_face_num": 1000000, "max_facenum": 1000000, "face_count": 1000000,
        "decimate_target": 1000000, "max_num_faces": 1000000,
    },
}
# generic names are only touched on 3D nodes (a combined workflow may also hold a FLUX sampler)
_GENERIC = {"steps", "resolution", "num_inference_steps", "face_count"}
_3D_NODE = ("trellis", "hunyuan", "3d", "mesh", "tripo", "sam3d", "hy3d", "sf3d", "spar3d", "partcrafter")
# hole filling inside the 3D node closes cut-outs: the Mesh Forge handles openings itself
_NO_FILL_KEYS = ("fill_holes", "fill_hole", "fillholes")


def _limits(info: dict[str, Any], cls: str, key: str) -> Any:
    try:
        node = info.get(cls, {}).get("input", {})
        for grp in ("required", "optional"):
            spec = node.get(grp, {}).get(key)
            if spec is not None:
                return spec
    except Exception:
        pass
    return None


def _clamp(spec: Any, value: Any, current: Any) -> Any:
    """Fit a value to an /object_info input spec. Unknown spec -> keep the type of the current value."""
    if spec is None:
        if isinstance(current, bool):
            return current
        if isinstance(current, int) and not isinstance(current, bool):
            return int(round(float(value)))
        if isinstance(current, float):
            return float(value)
        if isinstance(current, str) and isinstance(value, (int, float)):
            return str(int(value))
        return value
    opts = spec[0] if isinstance(spec, (list, tuple)) and spec else None
    if isinstance(opts, list):                     # combo: nearest numeric option (or keep)
        nums = []
        for o in opts:
            try:
                nums.append((abs(float(o) - float(value)), o))
            except (TypeError, ValueError):
                pass
        return min(nums)[1] if nums else current
    meta = spec[1] if isinstance(spec, (list, tuple)) and len(spec) > 1 and isinstance(spec[1], dict) else {}
    v = float(value)
    if "max" in meta:
        v = min(v, float(meta["max"]))
    if "min" in meta:
        v = max(v, float(meta["min"]))
    if opts == "INT" or (isinstance(current, int) and not isinstance(current, bool)):
        step = int(meta.get("step", 1) or 1)
        return int(round(v / step) * step)
    return float(v)


def tune_workflow(wf: dict[str, Any], profile: str, info: Optional[dict[str, Any]] = None, keep_holes: bool = True) -> tuple[dict[str, Any], list[str]]:
    """Apply a quality profile to a Trellis-type API workflow. Returns (patched copy, list of changes)."""
    prof = TRELLIS_PROFILES.get(profile) or TRELLIS_PROFILES["high"]
    info = info or {}
    p = json.loads(json.dumps(wf))
    changes: list[str] = []
    for nid, n in p.items():
        if not isinstance(n, dict):
            continue
        cls = str(n.get("class_type", ""))
        is3d = any(t in cls.lower() for t in _3D_NODE)
        ins = n.get("inputs", {})
        for k, cur in list(ins.items()):
            if isinstance(cur, list):
                continue                           # linked input
            lk = k.lower()
            if keep_holes and lk in _NO_FILL_KEYS and isinstance(cur, bool) and cur:
                ins[k] = False
                changes.append(f"{cls}.{k}: off (keeps cut-outs open)")
                continue
            if lk not in prof or (lk in _GENERIC and not is3d):
                continue
            if isinstance(cur, bool):
                continue
            new = _clamp(_limits(info, cls, k), prof[lk], cur)
            if new != cur:
                ins[k] = new
                changes.append(f"{cls}.{k}: {cur} -> {new}")
    return p, changes


# ─────────────────────────────────────────────────────────────────────────────
# Input preparation
# ─────────────────────────────────────────────────────────────────────────────

def prep_rgba(img: np.ndarray, size: int = 1024, margin: float = 0.08, sharpen: float = 0.6) -> np.ndarray:
    """Clean image for image-to-3D: tight crop on the alpha, square pad, Lanczos up-scale, light unsharp mask,
    hard alpha, and transparent pixels set to black (premultiplied) - grey left under alpha=0 is what made Trellis
    build an 'insert' inside cut-outs."""
    if img.ndim == 2:
        img = cv2.cvtColor(img, cv2.COLOR_GRAY2BGRA)
    if img.shape[2] == 3:
        a = np.full(img.shape[:2], 255, np.uint8)
        img = np.dstack([img, a])
    a = img[:, :, 3]
    ys, xs = np.nonzero(a > 16)
    if len(ys) == 0:
        return img
    x0, x1, y0, y1 = xs.min(), xs.max() + 1, ys.min(), ys.max() + 1
    crop = img[y0:y1, x0:x1]
    h, w = crop.shape[:2]
    side = int(max(h, w) * (1 + 2 * margin))
    canvas = np.zeros((side, side, 4), np.uint8)
    oy, ox = (side - h) // 2, (side - w) // 2
    canvas[oy:oy + h, ox:ox + w] = crop
    interp = cv2.INTER_LANCZOS4 if side < size else cv2.INTER_AREA
    out = cv2.resize(canvas, (size, size), interpolation=interp)
    rgb = out[:, :, :3].astype(np.float32)
    if sharpen > 0:
        blur = cv2.GaussianBlur(rgb, (0, 0), 1.2)
        rgb = np.clip(rgb + sharpen * (rgb - blur), 0, 255)
    alpha = out[:, :, 3]
    alpha = np.where(alpha > 127, 255, 0).astype(np.uint8)
    alpha = cv2.morphologyEx(alpha, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    rgb[alpha == 0] = 0
    return np.dstack([rgb.astype(np.uint8), alpha])


def rgba_view(rgba: np.ndarray, view: str = "front", name: Optional[str] = None) -> dict:
    """A Mesh Forge view from a cut-out (alpha = subject, everything opaque counts as garment)."""
    a = rgba[:, :, 3] > 127 if rgba.shape[2] == 4 else np.ones(rgba.shape[:2], bool)
    bgr = rgba[:, :, :3]
    lab = np.where(a, mf.GARMENT, mf.BG).astype(np.uint8)
    return {"name": name or view, "view": view, "rgb": cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB), "mask": a, "labels": lab}


# ─────────────────────────────────────────────────────────────────────────────
# Reference photos -> labelled views (front / back / side), turnaround sheets split
# ─────────────────────────────────────────────────────────────────────────────

def _assign_views(crops: list[dict], has_face: Callable[[np.ndarray], bool]) -> None:
    """Name the panels of a turnaround: the face panel is the front, the narrowest is the side, the rest the back."""
    n = len(crops)
    if n == 1:
        crops[0]["view"] = "front"
        return
    if n == 2:
        # weapon / prop pair: face-on + edge-on; figure pair: front + back
        w0, w1 = (c["mask"].sum(0).astype(bool).sum() / max(1, c["mask"].sum(1).astype(bool).sum()) for c in crops)
        f0, f1 = (has_face(c["bgr"]) for c in crops)
        a = 1 if (f1 and not f0) or (min(w0, w1) < 0.5 * max(w0, w1) and w1 > w0) else 0
        crops[a]["view"] = "front"
        crops[1 - a]["view"] = "right" if min(w0, w1) < 0.5 * max(w0, w1) else "back"
        return
    faces = [has_face(c["bgr"]) for c in crops]
    widths = [c["mask"].sum(0).astype(bool).sum() / max(1, c["mask"].sum(1).astype(bool).sum()) for c in crops]
    front = faces.index(True) if any(faces) else 0
    order = [i for i in range(n) if i != front]
    side = min(order, key=lambda i: widths[i]) if n >= 3 else None
    if n >= 3 and widths[side] > 0.8 * widths[front]:
        side = order[0] if n == 3 else side          # widths too similar: classic front / side / back order
    crops[front]["view"] = "front"
    rest = [i for i in order if i != side]
    if side is not None:
        crops[side]["view"] = "right"
    for k, i in enumerate(rest):
        crops[i]["view"] = "back" if k == 0 else ("left" if side is not None else "right")


def views_from_photos(B: Any, blobs: list[bytes], strip: bool = True, log: Callable[[str], None] = print, figure: bool = True) -> tuple[list[dict], list[np.ndarray]]:
    """Every upload is one view or a turnaround sheet. Returns (Mesh Forge views, RGBA image per view for Trellis)."""
    crops: list[dict] = []
    for blob in blobs:
        img = B.imread_bytes(blob)
        bgr = B.to_bgr(img)
        subject = (img[:, :, 3] > 127).astype(np.uint8) * 255 if (img.ndim == 3 and img.shape[2] == 4 and (img[:, :, 3] < 250).any()) else B.subject_mask(bgr)
        boxes = mf.split_turnaround(subject) if bgr.shape[1] > 1.15 * bgr.shape[0] else []
        if len(boxes) < 2:
            boxes = [mf._mask_bbox(subject > 0)]
        for (x0, y0, x1, y1) in boxes:
            pad = int(0.04 * max(x1 - x0, y1 - y0))
            X0, Y0 = max(0, x0 - pad), max(0, y0 - pad)
            X1, Y1 = min(bgr.shape[1], x1 + pad), min(bgr.shape[0], y1 + pad)
            crops.append({"bgr": bgr[Y0:Y1, X0:X1].copy(), "mask": subject[Y0:Y1, X0:X1] > 0})
    _assign_views(crops, lambda im: bool(B._faces(cv2.cvtColor(im, cv2.COLOR_BGR2GRAY))))
    views, rgbas = [], []
    seen: dict[str, int] = {}
    for c in crops:
        bgr, sub = c["bgr"], c["mask"].astype(np.uint8) * 255
        skin = None
        stripped = bgr
        if strip:
            stripped, _ = B.strip_skin(bgr)
            skin = ((np.abs(stripped.astype(np.int16) - 128).max(2) == 0) & (np.abs(bgr.astype(np.int16) - 128).max(2) > 0)).astype(np.uint8)
        if figure:
            labels, info = mf.photo_labels(bgr, sub, skin=skin)
        else:
            labels, info = np.where(sub > 0, mf.GARMENT, mf.BG).astype(np.uint8), {}
        if info:
            log(f"{c['view']} view: " + ", ".join(f"{k} {v}" for k, v in info.items()))
        v = c["view"]
        seen[v] = seen.get(v, 0) + 1
        name = v if seen[v] == 1 else f"{v}{seen[v]}"
        views.append({"name": name, "view": v, "rgb": cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB), "mask": labels > 0, "labels": labels})
        # what Trellis gets: the figure with skin flattened to grey, pedestal and background transparent
        rgba = np.dstack([stripped, ((labels > 0) * 255).astype(np.uint8)])
        rgbas.append(rgba)
    log("views: " + ", ".join(v["name"] for v in views))
    return views, rgbas


# ─────────────────────────────────────────────────────────────────────────────
# Trellis runs (best of N) - falls back to the offline visual hull / relief
# ─────────────────────────────────────────────────────────────────────────────

def trellis_mesh(B: Any, job: dict, rgba: np.ndarray, name: str, *, quality: str = "high", seeds: int = 1,
                 extra_images: Optional[list[np.ndarray]] = None, score_view: Optional[dict] = None, keep_holes: bool = True) -> tuple[bytes, str, dict]:
    """Run the user's Trellis workflow with a quality profile; with seeds > 1 keep the mesh whose silhouette best matches
    the picture. Returns (mesh bytes, extension, info)."""
    wf, src = B.get_trellis_workflow()
    try:
        info = B.COMFY.object_info()
    except Exception:
        info = {}
    tuned, changes = tune_workflow(wf, quality, info, keep_holes=keep_holes)
    if changes:
        B.job_log(job, f"{quality} profile: " + "; ".join(changes[:8]) + (" ..." if len(changes) > 8 else ""))
    imgs = [prep_rgba(rgba)] + [prep_rgba(x) for x in (extra_images or [])]
    ups = [B.COMFY.upload(B.png_bytes(im), f"qualia_{name}_{i}.png") for i, im in enumerate(imgs)]
    sv = score_view or rgba_view(imgs[0])
    best: tuple[float, bytes, str, int] = (-1.0, b"", "", 0)
    tries = max(1, int(seeds))
    for k in range(tries):
        seed = random.randint(1, 2**31 - 1)
        patched = B.patch_workflow(tuned, images=ups, seed=seed, prefix=f"qualia/{name}_{k}")
        B.job_log(job, f"Trellis run {k + 1}/{tries} (seed {seed}, {src})")
        files = B.COMFY.run(patched)
        meshes = [f for f in files if f["filename"].lower().endswith(B.MESH_EXT)]
        pick = next((f for f in meshes if f["filename"].lower().endswith(".glb")), meshes[0] if meshes else None)
        if pick is None:
            raise B.ComfyError("Trellis finished but returned no mesh file")
        blob = B.COMFY.fetch(pick)
        ext = Path(pick["filename"]).suffix.lower()
        score = 0.0
        if tries > 1:
            try:
                m = mf.load_mesh(blob, ext=ext)
                _, _, sc = mf.align_to_views(m, [sv])
                score = float(max(sc.values()))
            except Exception:
                score = 0.0
            B.job_log(job, f"seed {seed}: silhouette match {score:.3f}")
        if score > best[0]:
            best = (score, blob, ext, seed)
    return best[1], best[2], {"engine": src, "quality": quality, "seed": best[3], "silhouette": round(best[0], 4) if tries > 1 else None, "profile_changes": changes}


def offline_mesh(views: list[dict], res: int = 160) -> mf.Mesh:
    """No ComfyUI: carve a solid from the silhouettes (several views) or inflate one silhouette, coloured from the photos."""
    m = mf.visual_hull(views, res=res)
    return m


# ─────────────────────────────────────────────────────────────────────────────
# Blender headless: QuadriFlow retopology + bake (optional, game-ready quads)
# ─────────────────────────────────────────────────────────────────────────────

RETOPO_SCRIPT = r'''
import bpy, sys
argv = sys.argv[sys.argv.index("--") + 1:]
src, dst, faces, tex = argv[0], argv[1], int(argv[2]), int(argv[3])
bpy.ops.wm.read_factory_settings(use_empty=True)
if src.lower().endswith(".obj"):
    bpy.ops.wm.obj_import(filepath=src)
else:
    bpy.ops.import_scene.gltf(filepath=src)
objs = [o for o in bpy.context.scene.objects if o.type == "MESH"]
bpy.ops.object.select_all(action="DESELECT")
for o in objs:
    o.select_set(True)
bpy.context.view_layer.objects.active = objs[0]
if len(objs) > 1:
    bpy.ops.object.join()
hi = bpy.context.view_layer.objects.active
hi.name = "high"
bpy.ops.object.duplicate()
lo = bpy.context.view_layer.objects.active
lo.name = "QUALIA_retopo"
lo.data.materials.clear()
# glTF import splits vertices at UV seams: weld so QuadriFlow sees one manifold surface
bpy.ops.object.mode_set(mode="EDIT")
bpy.ops.mesh.select_all(action="SELECT")
bpy.ops.mesh.remove_doubles(threshold=1e-5)
bpy.ops.mesh.normals_make_consistent(inside=False)
bpy.ops.object.mode_set(mode="OBJECT")
n0 = len(lo.data.polygons)
ok = True
try:
    r = bpy.ops.object.quadriflow_remesh(target_faces=max(500, faces), use_preserve_sharp=True, use_preserve_boundary=True, use_mesh_symmetry=False, smooth_normals=False, seed=0)
    ok = "FINISHED" in r and len(lo.data.polygons) != n0
except Exception as e:
    print("QUALIA_RETOPO_QUADRIFLOW_FAILED", e)
    ok = False
if not ok:
    mod = lo.modifiers.new("dec", "DECIMATE")
    mod.ratio = min(1.0, faces / max(1, len(lo.data.polygons)))
    bpy.ops.object.modifier_apply(modifier="dec")
# carry boundary shape: shrinkwrap onto the original surface
sw = lo.modifiers.new("sw", "SHRINKWRAP")
sw.target = hi
sw.wrap_method = "NEAREST_SURFACEPOINT"
bpy.ops.object.modifier_apply(modifier="sw")
bpy.ops.object.select_all(action="DESELECT")
lo.select_set(True)
bpy.context.view_layer.objects.active = lo
bpy.ops.object.mode_set(mode="EDIT")
bpy.ops.mesh.select_all(action="SELECT")
bpy.ops.uv.smart_project(angle_limit=1.15192, island_margin=0.004)
bpy.ops.object.mode_set(mode="OBJECT")
img = bpy.data.images.new("QUALIA_baked", tex, tex)
mat = bpy.data.materials.new("QUALIA_baked")
mat.use_nodes = True
nt = mat.node_tree
bsdf = nt.nodes.get("Principled BSDF")
tn = nt.nodes.new("ShaderNodeTexImage")
tn.image = img
nt.nodes.active = tn
lo.data.materials.append(mat)
scene = bpy.context.scene
scene.render.engine = "CYCLES"
scene.cycles.device = "CPU"
scene.cycles.samples = 1
scene.render.bake.use_selected_to_active = True
scene.render.bake.cage_extrusion = 0.01
scene.render.bake.max_ray_distance = 0.05
scene.render.bake.use_pass_direct = False
scene.render.bake.use_pass_indirect = False
scene.render.bake.margin = 8
bpy.ops.object.select_all(action="DESELECT")
hi.select_set(True)
lo.select_set(True)
bpy.context.view_layer.objects.active = lo
try:
    bpy.ops.object.bake(type="DIFFUSE")
except Exception as e:
    print("QUALIA_RETOPO_BAKE_FAILED", e)
nt.links.new(tn.outputs["Color"], bsdf.inputs["Base Color"])
img.filepath_raw = dst.rsplit(".", 1)[0] + "_baked.png"
img.file_format = "PNG"
img.save()
img.pack()
bpy.data.objects.remove(hi, do_unlink=True)
bpy.ops.object.select_all(action="DESELECT")
lo.select_set(True)
bpy.ops.export_scene.gltf(filepath=dst, export_format="GLB", use_selection=True, export_draco_mesh_compression_enable=False)
print("QUALIA_RETOPO_OK", len(lo.data.polygons), "quadriflow" if ok else "decimate")
'''


def blender_retopo(B: Any, src: Path, dst: Path, faces: int = 20000, tex: int = 2048, timeout: int = 1800) -> Optional[dict]:
    exe = B.find_blender() if hasattr(B, "find_blender") else None
    if not exe:
        return None
    with tempfile.TemporaryDirectory() as td:
        sp = Path(td) / "qualia_retopo.py"
        sp.write_text(RETOPO_SCRIPT, encoding="utf-8")
        try:
            out = subprocess.run([exe, "-b", "--factory-startup", "--python", str(sp), "--", str(src), str(dst), str(int(faces)), str(int(tex))],
                                 capture_output=True, text=True, timeout=timeout)
        except Exception as e:
            return {"ok": False, "error": str(e)}
    line = next((l for l in out.stdout.splitlines() if l.startswith("QUALIA_RETOPO_OK")), "")
    if not line or not dst.exists():
        return {"ok": False, "error": (out.stderr or out.stdout)[-400:]}
    parts = line.split()
    return {"ok": True, "faces": int(parts[1]), "method": parts[2], "glb": str(dst)}


# ─────────────────────────────────────────────────────────────────────────────
# Jobs
# ─────────────────────────────────────────────────────────────────────────────

def _zip_dir(d: Path, out: Path) -> Path:
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(d.iterdir()):
            if f.is_file() and f != out:
                z.write(f, f.name)
    return out


def _urlify(B: Any, rep: Any) -> Any:
    """Add /assets URLs next to every file path in a report."""
    if isinstance(rep, dict):
        out = {}
        for k, v in rep.items():
            out[k] = _urlify(B, v)
            if isinstance(v, str) and len(v) < 600 and Path(v).suffix.lower() in (".glb", ".obj", ".png", ".fbx", ".zip", ".json"):
                try:
                    if Path(v).exists():
                        out[k + "_url"] = B.asset_url(Path(v))
                except OSError:
                    pass
        return out
    if isinstance(rep, list):
        return [_urlify(B, x) for x in rep]
    return rep


def run_outfit_forge(B: Any, job: dict, photos: list[bytes], *, mesh_blob: Optional[bytes] = None, mesh_ext: str = "glb",
                     name: str = "", mode: str = "worn", slot: str = "Outer_Top", quality: str = "high", seeds: int = 1,
                     thickness_mm: float = 2.5, height_m: float = 1.7, game_faces: int = 0, retopo: bool = False,
                     strip: bool = True) -> dict:
    """Photo(s) of a dressed figure / mannequin / turnaround (or a single garment) -> wearable 3D garment pieces."""
    log = lambda s: B.job_log(job, s)  # noqa: E731
    name = B.snake(name or "outfit") + "_" + time.strftime("%m%d_%H%M%S")
    out_dir = B.WARDROBE / "_forge" / name
    out_dir.mkdir(parents=True, exist_ok=True)
    if not photos:
        raise ValueError("upload at least one photo (front view; back / side views or a turnaround sheet make it better)")
    views, rgbas = views_from_photos(B, photos, strip=strip and mode == "worn", log=log)
    if mode != "worn":
        views = [rgba_view(r, v["view"], v["name"]) for r, v in zip(rgbas, views)]
    for v, r in zip(views, rgbas):
        B.write_png(out_dir / f"ref_{v['name']}.png", r)
    info: dict[str, Any] = {}
    src_mesh: Any
    if mesh_blob:
        log("using the uploaded 3D model (fix-existing mode)")
        src_mesh = mf.load_mesh(mesh_blob, ext=mesh_ext)
        info = {"engine": "uploaded model"}
    elif B.COMFY.alive():
        front = next(i for i, v in enumerate(views) if v["view"] == "front") if any(v["view"] == "front" for v in views) else 0
        others = [r for i, r in enumerate(rgbas) if i != front]
        blob, ext, info = trellis_mesh(B, job, rgbas[front], name, quality=quality, seeds=seeds, extra_images=others,
                                       score_view=views[front], keep_holes=True)
        raw = out_dir / f"{name}_trellis_raw{ext}"
        raw.write_bytes(blob)
        src_mesh = mf.load_mesh(raw)
    else:
        log(f"ComfyUI is not running at {B.COMFY.url}: building an offline silhouette model (start ComfyUI for full detail)")
        src_mesh = offline_mesh(views)
        info = {"engine": "offline visual hull"}
    B.job_log(job, "Mesh Forge: aligning, separating garment from body, building shells", 0.6)
    rep = mf.forge_garment(src_mesh, views, out_dir, name, mode=mode, slot=slot, height_m=height_m, thickness_mm=thickness_mm,
                           target_faces=game_faces, log=log)
    rep["trellis"] = info
    # file every piece into the wardrobe slot so Blender / the game link pick it up
    for p in rep["pieces"]:
        dst = B.WARDROBE / p["slot"] / f"{p['name']}.glb"
        shutil.copyfile(p["files"]["shell_glb"], dst)
        p["wardrobe_glb"] = str(dst)
        if retopo:
            r = blender_retopo(B, Path(p["files"]["shell_glb"]), out_dir / f"{p['name']}_retopo.glb", faces=max(4000, game_faces or 30000))
            if r:
                p["retopo"] = r
                log(f"{p['name']}: retopology {'ok' if r.get('ok') else 'failed'}")
        B.HUB.to_blender({"type": "wardrobe_asset", "slot": p["slot"], "name": p["name"], "glb_path": str(dst), "engine": "mesh_forge"})
        B.HUB.event({"type": "wardrobe_asset", "slot": p["slot"], "name": p["name"], "glb": B.asset_url(dst), "engine": "mesh_forge"})
    rep["zip"] = str(_zip_dir(out_dir, out_dir / f"{name}_all.zip"))
    rep["dir"] = str(out_dir)
    return _urlify(B, rep)


def run_weapon_forge(B: Any, job: dict, photos: list[bytes], *, mesh_blob: Optional[bytes] = None, mesh_ext: str = "glb",
                     name: str = "", length_m: float = 1.0, quality: str = "high", seeds: int = 1, game_faces: int = 0, retopo: bool = False) -> dict:
    """Weapon / prop photo(s) -> clean, real-size, textured, watertight model (Trellis when ComfyUI runs, silhouettes otherwise)."""
    log = lambda s: B.job_log(job, s)  # noqa: E731
    name = B.snake(name or "weapon") + "_" + time.strftime("%m%d_%H%M%S")
    out_dir = B.ASSETS / "3d_weapons" / name
    out_dir.mkdir(parents=True, exist_ok=True)
    if not photos and not mesh_blob:
        raise ValueError("upload a photo of the weapon (face-on; an edge-on photo as a second view makes it exact)")
    views, rgbas = views_from_photos(B, photos, strip=False, log=log, figure=False) if photos else ([], [])
    views = [rgba_view(r, v["view"], v["name"]) for r, v in zip(rgbas, views)]
    for v, r in zip(views, rgbas):
        B.write_png(out_dir / f"ref_{v['name']}.png", r)
    info: dict[str, Any]
    if mesh_blob:
        src_mesh = mf.load_mesh(mesh_blob, ext=mesh_ext)
        info = {"engine": "uploaded model"}
    elif B.COMFY.alive():
        blob, ext, info = trellis_mesh(B, job, rgbas[0], name, quality=quality, seeds=seeds, extra_images=rgbas[1:], score_view=views[0], keep_holes=False)
        raw = out_dir / f"{name}_trellis_raw{ext}"
        raw.write_bytes(blob)
        src_mesh = mf.load_mesh(raw)
    else:
        log(f"ComfyUI is not running at {B.COMFY.url}: building the weapon from its silhouettes")
        src_mesh = offline_mesh(views, res=220)
        info = {"engine": "offline visual hull"}
    rep = mf.forge_hardsurface(src_mesh, views, out_dir, name, length_m=length_m, target_faces=game_faces, log=log)
    rep["trellis"] = info
    if retopo:
        r = blender_retopo(B, Path(rep["outputs"]["glb"]), out_dir / f"{name}_retopo.glb", faces=max(2000, game_faces or 12000))
        if r:
            rep["retopo"] = r
    dst = B.WARDROBE / "Artifacts_Jewelry" / f"{name}.glb"
    shutil.copyfile(rep["outputs"]["glb"], dst)
    rep["wardrobe_glb"] = str(dst)
    B.HUB.event({"type": "weapon_asset", "name": name, "glb": B.asset_url(Path(rep["outputs"]["glb"]))})
    rep["zip"] = str(_zip_dir(out_dir, out_dir / f"{name}_all.zip"))
    rep["dir"] = str(out_dir)
    return _urlify(B, rep)


def postprocess_trellis_piece(B: Any, glb_path: Path, cutout_rgba: np.ndarray, slot: str, log: Callable[[str], None]) -> Optional[dict]:
    """Isolated slice -> Trellis -> remove caps / inserts, thin shell, closed copy. Used by the classic trellis-3d route."""
    try:
        view = rgba_view(prep_rgba(cutout_rgba), "front")
        out_dir = glb_path.parent / "_forge" / glb_path.stem
        rep = mf.forge_garment(glb_path, [view], out_dir, glb_path.stem, mode="isolated", slot=slot,
                               height_m=B.SLOT_SIZE_M.get(slot, 0.5) / 0.55 if slot in ("Outer_Top", "Mid_Top", "Inner_Top") else 1.7,
                               split_pieces=False, log=log)
        piece = rep["pieces"][0]
        return {"shell_glb": piece["files"]["shell_glb"], "surface_glb": piece["files"]["surface_glb"], "closed_obj": piece["files"]["closed_obj"],
                "openings": piece["openings"], "caps_removed_faces": rep.get("caps_removed_faces", 0), "preview_png": rep["outputs"]["preview_png"]}
    except Exception as e:
        log(f"Mesh Forge post-process skipped: {e}")
        return None


# ─────────────────────────────────────────────────────────────────────────────
# Routes
# ─────────────────────────────────────────────────────────────────────────────

def register(app: Any, B: Any) -> None:
    async def _split(files: Optional[list[UploadFile]]) -> tuple[list[bytes], Optional[bytes], str]:
        photos: list[bytes] = []
        mesh, ext = None, "glb"
        for f in files or []:
            data = await f.read()
            if not data:
                continue
            suf = Path(f.filename or "").suffix.lower()
            if suf in (".glb", ".gltf", ".obj", ".ply", ".stl", ".fbx"):
                if suf == ".fbx":
                    raise HTTPException(400, "FBX cannot be read here: export the model as GLB or OBJ")
                mesh, ext = data, suf.strip(".")
            else:
                photos.append(data)
        return photos, mesh, ext

    @app.get("/api/v1/forge/profiles")
    def forge_profiles():
        return {"quality": list(TRELLIS_PROFILES), "modes": ["worn", "isolated"], "defaults": {"quality": "high", "seeds": 1, "thickness_mm": 2.5, "height_m": 1.7},
                "blender": bool(B.find_blender()) if hasattr(B, "find_blender") else False, "comfy": B.COMFY.alive()}

    @app.post("/api/v1/forge/outfit-3d")
    async def forge_outfit(files: Optional[list[UploadFile]] = File(None), name: str = Form(""), mode: str = Form("worn"), slot: str = Form("Outer_Top"),
                           quality: str = Form("high"), seeds: int = Form(1), thickness_mm: float = Form(2.5), height_m: float = Form(1.7),
                           game_faces: int = Form(0), retopo: bool = Form(False), strip: bool = Form(True)):
        photos, mesh, ext = await _split(files)
        if not photos:
            raise HTTPException(400, "upload the outfit photo(s): a dressed figure, mannequin or turnaround sheet (optionally with a .glb to fix)")
        job = B.new_job("outfit-forge", name or "outfit")
        B.run_job(job, lambda j: run_outfit_forge(B, j, photos, mesh_blob=mesh, mesh_ext=ext, name=name, mode=mode if mode in ("worn", "isolated") else "worn",
                                                  slot=slot if slot in B.SLOTS else "Outer_Top", quality=quality, seeds=max(1, min(8, seeds)),
                                                  thickness_mm=max(0.5, min(20.0, thickness_mm)), height_m=max(0.3, min(3.0, height_m)),
                                                  game_faces=max(0, game_faces), retopo=retopo, strip=strip))
        return {"job_id": job["id"], "status": job["status"]}

    @app.post("/api/v1/forge/weapon-3d")
    async def forge_weapon(files: Optional[list[UploadFile]] = File(None), name: str = Form(""), length_m: float = Form(1.0), quality: str = Form("high"),
                           seeds: int = Form(1), game_faces: int = Form(0), retopo: bool = Form(False)):
        photos, mesh, ext = await _split(files)
        if not photos and not mesh:
            raise HTTPException(400, "upload a weapon photo (face-on, optionally an edge-on second photo) or a model to clean up")
        job = B.new_job("weapon-forge", name or "weapon")
        B.run_job(job, lambda j: run_weapon_forge(B, j, photos, mesh_blob=mesh, mesh_ext=ext, name=name, length_m=max(0.05, min(5.0, length_m)),
                                                  quality=quality, seeds=max(1, min(8, seeds)), game_faces=max(0, game_faces), retopo=retopo))
        return {"job_id": job["id"], "status": job["status"]}
