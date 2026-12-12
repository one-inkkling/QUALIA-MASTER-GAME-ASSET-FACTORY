#!/usr/bin/env python3
"""
QUALIA Asset Compiler Server
============================

Standalone FastAPI + OpenCV + trimesh backend for heavy local batch processing
of 2D blueprints, reference box-sheets and sprite sheets into 3D meshes.

The browser studio works fully offline; when this server is running it is used
for sheet slicing and for writing compiled GLBs to disk (so the Unreal MCP
bridge can import real file paths).

Run:
    pip install -r requirements.txt
    python asset_compiler_server.py                     # http://127.0.0.1:8717
    python asset_compiler_server.py --port 9000
    python asset_compiler_server.py --batch ./sketches --out ./exports --mode auto

Endpoints:
    GET  /health
    POST /api/slice       multipart file            → transparent PNG cutouts (Otsu + contours)
    POST /api/extrude     multipart file + params   → .glb (silhouette extrusion, Z-stacking)
    POST /api/floorplan   multipart file + params   → .glb (multi-floor walls + slabs)
    POST /api/pbr         multipart file + params   → Normal/Roughness/Height/Metallic/Emissive/AO PNGs
    POST /api/store       JSON {asset_id, glb_base64, objective_info} → writes to export dir
    POST /api/batch       JSON {input_dir, output_dir, mode}         → processes a folder
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import trimesh
from shapely.geometry import Polygon

try:  # FastAPI is optional for --batch CLI usage
    from fastapi import FastAPI, File, Form, HTTPException, UploadFile
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.responses import JSONResponse, Response
    from pydantic import BaseModel
except ImportError:  # pragma: no cover
    FastAPI = None  # type: ignore

VERSION = "1.0.0"
EXPORT_DIR = Path(os.environ.get("QUALIA_EXPORT_DIR", Path(__file__).parent / "exports")).resolve()

# ─── Vision helpers ──────────────────────────────────────────────────────────


def decode_image(data: bytes, max_dim: int = 1400) -> np.ndarray:
    """Decode bytes → BGRA uint8, transparent pixels composited onto white paper."""
    arr = np.frombuffer(data, np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_UNCHANGED)
    if img is None:
        raise ValueError("could not decode image")
    if img.ndim == 2:
        img = cv2.cvtColor(img, cv2.COLOR_GRAY2BGRA)
    elif img.shape[2] == 3:
        img = cv2.cvtColor(img, cv2.COLOR_BGR2BGRA)
    alpha = img[:, :, 3:4].astype(np.float32) / 255.0
    img[:, :, :3] = (img[:, :, :3].astype(np.float32) * alpha + 255 * (1 - alpha)).astype(np.uint8)
    img[:, :, 3] = 255
    h, w = img.shape[:2]
    s = min(1.0, max_dim / max(h, w))
    if s < 1:
        img = cv2.resize(img, (int(w * s), int(h * s)), interpolation=cv2.INTER_AREA)
    return img


def otsu_ink(gray: np.ndarray, cap: int = 200) -> tuple[np.ndarray, float]:
    t, _ = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    t = min(float(t), cap)
    ink = (gray <= t).astype(np.uint8) * 255
    return ink, t


@dataclass
class Box:
    x: int
    y: int
    w: int
    h: int


def reading_order(boxes: list[Box]) -> list[Box]:
    rows: list[list[Box]] = []
    for b in sorted(boxes, key=lambda b: b.y):
        for r in rows:
            ref = r[0]
            overlap = min(ref.y + ref.h, b.y + b.h) - max(ref.y, b.y)
            if overlap > min(ref.h, b.h) * 0.4:
                r.append(b)
                break
        else:
            rows.append([b])
    return [b for r in rows for b in sorted(r, key=lambda b: b.x)]


def detect_boxes(img: np.ndarray) -> tuple[list[Box], str, float]:
    """Hand-drawn frames (hollow rectangles) or, failing that, ink blobs."""
    gray = cv2.cvtColor(img, cv2.COLOR_BGRA2GRAY)
    ink, t = otsu_ink(gray)
    h, w = gray.shape
    area = w * h
    # each hand-drawn frame is its own connected ink component: large, hollow,
    # with nearly all of its pixels in the outer band of its bounding box
    n, labels, stats, _ = cv2.connectedComponentsWithStats(ink, connectivity=8)
    frames: list[tuple[Box, float]] = []
    for lab in range(1, n):
        x, y, bw, bh, comp_area = (int(v) for v in stats[lab])
        if bw * bh < area * 0.01 or bw < w * 0.06 or bh < h * 0.06:
            continue
        if comp_area / float(bw * bh) > 0.3:
            continue
        sub = labels[y : y + bh, x : x + bw] == lab
        bx, by = max(2, round(bw * 0.12)), max(2, round(bh * 0.12))
        inner = sub[by : bh - by, bx : bw - bx].sum()
        rows_hit = sub.any(axis=1).mean()
        if (comp_area - inner) / comp_area > 0.85 and rows_hit > 0.9:
            frames.append((Box(x, y, bw, bh), comp_area / (2.0 * (bw + bh))))
    if frames:
        def contains(a: Box, b: Box) -> bool:
            return a.x <= b.x and a.y <= b.y and a.x + a.w >= b.x + b.w and a.y + a.h >= b.y + b.h

        kept = [f for f in frames if sum(contains(f[0], g[0]) for g in frames if g is not f) < 2]
        final = [f for f in kept if not any(g is not f and contains(g[0], f[0]) for g in kept)]
        boxes = []
        for b, thick in final:
            inset = int(np.ceil(thick * 1.5)) + 5
            boxes.append(Box(b.x + inset, b.y + inset, b.w - 2 * inset, b.h - 2 * inset))
        if boxes:
            return reading_order(boxes), "frames", t
    rad = max(2, round(max(w, h) / 120))
    merged = cv2.dilate(ink, cv2.getStructuringElement(cv2.MORPH_RECT, (2 * rad + 1, 2 * rad + 1)))
    n, _, stats, _ = cv2.connectedComponentsWithStats(merged, connectivity=8)
    boxes = [Box(int(s[0]), int(s[1]), int(s[2]), int(s[3])) for s in stats[1:] if s[4] > area * 0.0015]
    return reading_order(boxes), "blobs", t


def strip_paper(crop: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Paper connected to the crop border → transparent. Solid-fill drawings keep
    enclosed paper as holes (windows, rivets); line-art is filled solid."""
    gray = cv2.cvtColor(crop, cv2.COLOR_BGRA2GRAY)
    t, _ = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    t = float(np.clip(t, 60, 235))
    ink = (gray <= t).astype(np.uint8) * 255
    closed = cv2.dilate(ink, np.ones((3, 3), np.uint8))
    h, w = gray.shape
    flood = closed.copy()
    ff_mask = np.zeros((h + 2, w + 2), np.uint8)
    for x in range(w):
        for y in (0, h - 1):
            if flood[y, x] == 0:
                cv2.floodFill(flood, ff_mask, (x, y), 128)
    for y in range(h):
        for x in (0, w - 1):
            if flood[y, x] == 0:
                cv2.floodFill(flood, ff_mask, (x, y), 128)
    fg = (flood != 128).astype(np.uint8) * 255
    fg = cv2.erode(fg, np.ones((3, 3), np.uint8))
    fg = cv2.bitwise_or(fg, ink)
    # remove specks
    n, labels, stats, _ = cv2.connectedComponentsWithStats(fg, connectivity=8)
    if n > 1:
        max_a = stats[1:, 4].max()
        keep = np.zeros(n, bool)
        keep[1:] = stats[1:, 4] >= max(12, max_a * 0.015)
        fg = (keep[labels]).astype(np.uint8) * 255
    fg_count = cv2.countNonZero(fg)
    ink_count = cv2.countNonZero(cv2.bitwise_and(fg, ink))
    if fg_count and ink_count / fg_count > 0.5:
        holes = cv2.bitwise_and(fg, cv2.bitwise_not(ink))
        n, labels, stats, _ = cv2.connectedComponentsWithStats(holes, connectivity=4)
        big = np.zeros(n, bool)
        big[1:] = stats[1:, 4] >= max(10, fg_count * 0.002)
        fg[big[labels]] = 0
    out = crop.copy()
    out[:, :, 3] = fg
    return out, fg


def png_b64(img: np.ndarray) -> str:
    ok, buf = cv2.imencode(".png", img)
    if not ok:
        raise ValueError("png encode failed")
    return base64.b64encode(buf.tobytes()).decode()


def slice_sheet(data: bytes) -> dict[str, Any]:
    img = decode_image(data)
    boxes, mode, t = detect_boxes(img)
    slices = []
    for i, b in enumerate(boxes):
        if b.w < 6 or b.h < 6:
            continue
        crop = img[b.y : b.y + b.h, b.x : b.x + b.w]
        cut, fg = strip_paper(crop)
        ys, xs = np.nonzero(fg)
        if not len(xs):
            continue
        x0, x1, y0, y1 = max(0, xs.min() - 2), min(b.w, xs.max() + 3), max(0, ys.min() - 2), min(b.h, ys.max() + 3)
        trimmed = cut[y0:y1, x0:x1]
        slices.append({"index": i, "bbox": [b.x + int(x0), b.y + int(y0), int(x1 - x0), int(y1 - y0)], "png_base64": png_b64(trimmed)})
    return {"mode": mode, "otsu_threshold": t, "width": img.shape[1], "height": img.shape[0], "slices": slices}


# ─── Geometry ────────────────────────────────────────────────────────────────


def mask_to_polygons(mask: np.ndarray, size_m: float, simplify_px: float = 1.0, anchor_base: bool = True, scale_ref: int | None = None) -> list[Polygon]:
    """Contours with hierarchy (RETR_CCOMP) → shapely polygons with holes, in metres."""
    h, w = mask.shape
    contours, hier = cv2.findContours(mask, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_NONE)
    if hier is None:
        return []
    hier = hier[0]
    s = size_m / float(scale_ref or max(w, h))
    min_area = max(6.0, w * h * 0.0006)

    def conv(c: np.ndarray) -> list[tuple[float, float]]:
        c = cv2.approxPolyDP(c, simplify_px, True).reshape(-1, 2)
        if anchor_base:
            return [((x - w / 2) * s, (h - y) * s) for x, y in c]
        return [((x - w / 2) * s, (h / 2 - y) * s) for x, y in c]

    polys: list[Polygon] = []
    for i, c in enumerate(contours):
        if hier[i][3] != -1 or cv2.contourArea(c) < min_area:
            continue
        holes = []
        j = hier[i][2]
        while j != -1:
            if cv2.contourArea(contours[j]) >= min_area * 0.5 and len(contours[j]) >= 3:
                hp = conv(contours[j])
                if len(hp) >= 3:
                    holes.append(hp)
            j = hier[j][0]
        outer = conv(c)
        if len(outer) < 3:
            continue
        p = Polygon(outer, holes).buffer(0)
        if not p.is_empty:
            polys.extend(list(p.geoms) if p.geom_type == "MultiPolygon" else [p])
    return polys


def extrude_polys(polys: list[Polygon], depth: float, z0: float = 0.0) -> trimesh.Trimesh | None:
    meshes = []
    for p in polys:
        try:
            m = trimesh.creation.extrude_polygon(p, height=max(depth, 1e-4))
            m.apply_translation([0, 0, z0])
            meshes.append(m)
        except Exception as e:  # pragma: no cover
            print(f"[warn] extrude failed: {e}", file=sys.stderr)
    if not meshes:
        return None
    return trimesh.util.concatenate(meshes)


def silhouette_glb(data: bytes, depth: float, size_m: float, floors: int, floor_step: float, inflate: float) -> tuple[bytes, dict[str, Any]]:
    img = decode_image(data, 1024)
    _, fg = strip_paper(img)
    polys = mask_to_polygons(fg, size_m)
    mesh = extrude_polys(polys, depth, -depth / 2)
    if mesh is None:
        raise ValueError("no silhouette found")
    if inflate > 0:
        # organic inflation: subdivide, then push cap vertices along Z by a
        # circular profile of their distance to the outline (distance transform)
        h, w = fg.shape
        s = size_m / float(max(w, h))
        mesh = mesh.subdivide_to_size(max_edge=size_m / 48.0, max_iter=8)
        dist = cv2.distanceTransform((fg > 0).astype(np.uint8), cv2.DIST_L2, 5)
        v = mesh.vertices.copy()
        px = np.clip((v[:, 0] / s + w / 2).round().astype(int), 0, w - 1)
        py = np.clip((h - v[:, 1] / s).round().astype(int), 0, h - 1)
        d = dist[py, px] * s
        dmax = d.max() or 1.0
        cap = np.abs(v[:, 2]) >= depth / 2 - 1e-6
        prof = np.sqrt(1 - (1 - np.clip(d / dmax, 0, 1)) ** 2)
        v[cap, 2] += np.sign(v[cap, 2]) * inflate * dmax * 0.9 * prof[cap]
        mesh.vertices = v
        mesh.merge_vertices()
    # Y-up for glTF: XY silhouette stands upright, extrusion along Z already
    stack = [mesh]
    if floors > 1:
        step = floor_step or (mesh.bounds[1][1] - mesh.bounds[0][1])
        for f in range(1, floors):
            m = mesh.copy()
            m.apply_translation([0, f * step, 0])
            stack.append(m)
    out = trimesh.util.concatenate(stack)
    return export_glb(out), {"triangles": int(len(out.faces)), "bounds": out.bounds.tolist(), "polygons": len(polys)}


def floorplan_glb(data: bytes, floors: int, floor_height: float, slab: float, size_m: float) -> tuple[bytes, dict[str, Any]]:
    img = decode_image(data, 1400)
    boxes, mode, _ = detect_boxes(img)
    if mode != "frames":
        boxes = [Box(0, 0, img.shape[1], img.shape[0])]
    ref = max(max(b.w, b.h) for b in boxes)
    plans: list[list[Polygon]] = []
    for b in boxes:
        crop = img[b.y : b.y + b.h, b.x : b.x + b.w]
        gray = cv2.cvtColor(crop, cv2.COLOR_BGRA2GRAY)
        walls, _ = otsu_ink(gray, 170)
        plans.append(mask_to_polygons(walls, size_m, 0.8, anchor_base=False, scale_ref=ref))
    floors = max(floors, len(plans))
    wall_h = max(0.1, floor_height - slab)
    parts = []
    for f in range(floors):
        plan = plans[min(f, len(plans) - 1)]
        if not plan:
            continue
        w = extrude_polys(plan, wall_h, f * floor_height + slab)
        if w is not None:
            parts.append(w)
        footprint = max(plan, key=lambda p: p.area)
        s = extrude_polys([Polygon(footprint.exterior)], slab, f * floor_height)
        if s is not None:
            parts.append(s)
    top = max(plans[-1], key=lambda p: p.area) if plans[-1] else None
    if top is not None:
        roof = extrude_polys([Polygon(top.exterior)], slab, floors * floor_height)
        if roof is not None:
            parts.append(roof)
    if not parts:
        raise ValueError("no walls detected")
    mesh = trimesh.util.concatenate(parts)
    # plan is XY with Z up → rotate to glTF Y-up
    mesh.apply_transform(trimesh.transformations.rotation_matrix(-np.pi / 2, [1, 0, 0]))
    return export_glb(mesh), {"triangles": int(len(mesh.faces)), "floors": floors, "plans": len(plans), "detection": mode}


def export_glb(mesh: trimesh.Trimesh) -> bytes:
    mesh.visual = trimesh.visual.ColorVisuals(mesh, face_colors=[170, 178, 190, 255])
    return trimesh.Scene(mesh).export(file_type="glb")


# ─── PBR ─────────────────────────────────────────────────────────────────────


def pbr_maps(data: bytes, size: int, normal_strength: float, seamless: bool) -> dict[str, str]:
    img = decode_image(data, 2048)
    bgr = cv2.resize(img[:, :, :3], (size, size), interpolation=cv2.INTER_AREA)
    if seamless:
        shifted = np.roll(np.roll(bgr, size // 2, 0), size // 2, 1).astype(np.float32)
        ramp = 1 - np.abs(np.linspace(-1, 1, size))
        wgt = np.minimum.outer(ramp, ramp)[..., None]
        bgr = (bgr.astype(np.float32) * wgt + shifted * (1 - wgt)).astype(np.uint8)
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY).astype(np.float32) / 255.0
    height = cv2.GaussianBlur(gray, (3, 3), 0)
    height = (height - height.min()) / max(1e-6, height.max() - height.min())
    padded = cv2.copyMakeBorder(height, 1, 1, 1, 1, cv2.BORDER_WRAP)
    dx = cv2.Sobel(padded, cv2.CV_32F, 1, 0, ksize=3)[1:-1, 1:-1]
    dy = cv2.Sobel(padded, cv2.CV_32F, 0, 1, ksize=3)[1:-1, 1:-1]
    n = np.dstack([-dx * normal_strength, dy * normal_strength, np.ones_like(dx)])
    n /= np.linalg.norm(n, axis=2, keepdims=True)
    normal_rgb = ((n * 0.5 + 0.5) * 255).astype(np.uint8)
    low = cv2.GaussianBlur(gray, (0, 0), 4)
    rough = np.clip(0.35 + np.abs(gray - low) * 3.6 + (1 - gray) * 0.35, 0.05, 1)
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV).astype(np.float32) / 255.0
    metal = np.clip((1 - hsv[:, :, 1] * 2.5) * np.where(gray > 0.45, 1, 0.2) * 0.9, 0, 1)
    glow = np.where((hsv[:, :, 2] > 0.82) & (hsv[:, :, 1] > 0.35), (hsv[:, :, 2] - 0.82) / 0.18, 0)
    emissive = (bgr.astype(np.float32) * glow[..., None]).astype(np.uint8)
    ao = np.clip(1 - np.maximum(0, cv2.GaussianBlur(height, (0, 0), 6) - height) * 2.5, 0, 1)
    to8 = lambda a: (np.clip(a, 0, 1) * 255).astype(np.uint8)  # noqa: E731
    return {
        "albedo": png_b64(bgr),
        "normal": png_b64(cv2.cvtColor(normal_rgb, cv2.COLOR_RGB2BGR)),
        "roughness": png_b64(to8(rough)),
        "height": png_b64(to8(height)),
        "metallic": png_b64(to8(metal)),
        "emissive": png_b64(emissive),
        "ao": png_b64(to8(ao)),
    }


# ─── Batch ───────────────────────────────────────────────────────────────────

IMG_EXT = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}


def snake(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")[:64] or "asset"


def run_batch(input_dir: str, output_dir: str, mode: str = "auto") -> list[dict[str, Any]]:
    src = Path(input_dir)
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    report = []
    for f in sorted(src.iterdir()):
        if f.suffix.lower() not in IMG_EXT:
            continue
        data = f.read_bytes()
        name = snake(f.stem)
        m = mode
        if m == "auto":
            m = "floorplan" if re.search(r"blueprint|floor|plan", f.stem, re.I) else "sheet" if detect_boxes(decode_image(data))[0].__len__() >= 2 else "sketch"
        t0 = time.time()
        try:
            if m == "floorplan":
                glb, stats = floorplan_glb(data, 1, 3.5, 0.3, 20.0)
                (out / f"{name}.glb").write_bytes(glb)
                report.append({"file": f.name, "mode": m, "outputs": [f"{name}.glb"], **stats})
            elif m == "sheet":
                res = slice_sheet(data)
                outs = []
                for s in res["slices"]:
                    png = base64.b64decode(s["png_base64"])
                    sid = f"{name}_slice_{s['index'] + 1:02d}"
                    (out / f"{sid}.png").write_bytes(png)
                    glb, _ = silhouette_glb(png, 0.04, 1.0, 1, 0, 0.3)
                    (out / f"{sid}.glb").write_bytes(glb)
                    outs += [f"{sid}.png", f"{sid}.glb"]
                report.append({"file": f.name, "mode": m, "outputs": outs, "slices": len(res["slices"])})
            else:
                glb, stats = silhouette_glb(data, 0.05, 1.0, 1, 0, 0.3)
                (out / f"{name}.glb").write_bytes(glb)
                report.append({"file": f.name, "mode": m, "outputs": [f"{name}.glb"], **stats})
        except Exception as e:
            report.append({"file": f.name, "mode": m, "error": str(e)})
        report[-1]["seconds"] = round(time.time() - t0, 3)
        print(json.dumps(report[-1]))
    (out / "batch_report.json").write_text(json.dumps(report, indent=2))
    return report


# ─── API ─────────────────────────────────────────────────────────────────────

if FastAPI is not None:
    app = FastAPI(title="QUALIA Asset Compiler", version=VERSION)
    app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

    class StoreReq(BaseModel):
        asset_id: str
        glb_base64: str
        objective_info: dict[str, Any] | None = None

    class BatchReq(BaseModel):
        input_dir: str
        output_dir: str = str(EXPORT_DIR / "batch")
        mode: str = "auto"

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "version": VERSION, "opencv": cv2.__version__, "trimesh": trimesh.__version__, "export_dir": str(EXPORT_DIR)}

    @app.post("/api/slice")
    async def api_slice(file: UploadFile = File(...)) -> JSONResponse:
        try:
            return JSONResponse(slice_sheet(await file.read()))
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.post("/api/extrude")
    async def api_extrude(
        file: UploadFile = File(...),
        depth: float = Form(0.05),
        size_m: float = Form(1.0),
        floors: int = Form(1),
        floor_step: float = Form(0.0),
        inflate: float = Form(0.0),
    ) -> Response:
        try:
            glb, stats = silhouette_glb(await file.read(), depth, size_m, floors, floor_step, inflate)
        except ValueError as e:
            raise HTTPException(400, str(e))
        return Response(glb, media_type="model/gltf-binary", headers={"X-Qualia-Stats": json.dumps(stats)})

    @app.post("/api/floorplan")
    async def api_floorplan(
        file: UploadFile = File(...),
        floors: int = Form(1),
        floor_height: float = Form(3.5),
        slab: float = Form(0.3),
        size_m: float = Form(20.0),
    ) -> Response:
        try:
            glb, stats = floorplan_glb(await file.read(), floors, floor_height, slab, size_m)
        except ValueError as e:
            raise HTTPException(400, str(e))
        return Response(glb, media_type="model/gltf-binary", headers={"X-Qualia-Stats": json.dumps(stats)})

    @app.post("/api/pbr")
    async def api_pbr(file: UploadFile = File(...), size: int = Form(1024), normal_strength: float = Form(2.5), seamless: bool = Form(True)) -> JSONResponse:
        return JSONResponse(pbr_maps(await file.read(), size, normal_strength, seamless))

    @app.post("/api/store")
    def api_store(req: StoreReq) -> dict[str, str]:
        EXPORT_DIR.mkdir(parents=True, exist_ok=True)
        aid = snake(req.asset_id)
        glb_path = EXPORT_DIR / f"{aid}.glb"
        glb_path.write_bytes(base64.b64decode(req.glb_base64))
        if req.objective_info is not None:
            (EXPORT_DIR / f"{aid}.json").write_text(json.dumps(req.objective_info, indent=2))
        return {"glb_path": str(glb_path).replace("\\", "/")}

    @app.post("/api/batch")
    def api_batch(req: BatchReq) -> dict[str, Any]:
        if not Path(req.input_dir).is_dir():
            raise HTTPException(400, "input_dir does not exist")
        return {"report": run_batch(req.input_dir, req.output_dir, req.mode)}


def main() -> None:
    ap = argparse.ArgumentParser(description="QUALIA Asset Compiler Server")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8717)  # ecosystem port map slot "factory" (was 8765)
    ap.add_argument("--batch", help="process every image in this folder and exit")
    ap.add_argument("--out", default=str(EXPORT_DIR / "batch"))
    ap.add_argument("--mode", default="auto", choices=["auto", "sketch", "sheet", "floorplan"])
    args = ap.parse_args()
    if args.batch:
        run_batch(args.batch, args.out, args.mode)
        return
    if FastAPI is None:
        sys.exit("fastapi/uvicorn not installed: pip install -r requirements.txt")
    import uvicorn

    print(f"QUALIA Asset Compiler {VERSION} → http://{args.host}:{args.port}  (exports: {EXPORT_DIR})")
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
