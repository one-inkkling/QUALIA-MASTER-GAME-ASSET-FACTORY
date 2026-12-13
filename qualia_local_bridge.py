#!/usr/bin/env python3
"""
QUALIA LOCAL BRIDGE
===================
One local orchestrator on http://127.0.0.1:8717 (cloud: /svc/factory) that connects:

    Dashboard (GET /)  <->  ComfyUI (127.0.0.1:8188)  <->  Trellis 3D workflow  <->  Blender

Micro-APIs
    POST /api/v1/image-slicer   skin-strip -> FLUX grid generation -> OpenCV 9-slot slicer (+ per-cell retry)
    POST /api/v1/trellis-3d     2D cutout -> Trellis 3D (.glb/.fbx) -> /assets/3d_wardrobe/{slot}/ -> Blender event
    POST /api/v1/marvelous-svg  black-on-white pattern sheet -> closed-spline .svg for Marvelous Designer / CLO3D
    WS   /api/v1/blender-live   live sliders / presets / creature limbs / garment attachments  <-> Blender add-on
    GET  /                      dashboard
    GET  /api/v1/ping           light health check used by the Coordinator & App Broker watchdog (1 Hz)
Extras
    POST /api/v1/night-shift/start   unattended overnight design batch (resumable queue)
    GET  /studio                     the full QUALIA web studio (pre-built)
    legacy /health /api/slice /api/extrude /api/floorplan /api/pbr /api/store /api/batch  (server/asset_compiler_server.py)

Port: 8717 is this app's fixed slot in the ecosystem port map (coordinator/port_map.json). It used to be 8765,
which several apps fought over. A saved config that still says 8765 is moved to 8717 automatically, and on the
first start after the move the studio project stored under the old address is carried over once.
When the Coordinator & App Broker (127.0.0.1:8700) is running, this engine registers with it and reports
finished jobs on its bus; when it is not running, nothing changes.

Everything runs on this PC. No internet is needed after the first setup. When ComfyUI is not
running, slicing, SVG tracing, the Blender bridge and a local relief-mesh 3D fallback still work.

Run:   python qualia_local_bridge.py            (START_QUALIA_STUDIO.bat does this for you)
       python qualia_local_bridge.py --selftest
       python qualia_local_bridge.py --install-addon
       python qualia_local_bridge.py --night-shift
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import io
import json
import math
import os
import random
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import traceback
import uuid
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Optional

import cv2
import numpy as np

try:
    import requests
except ImportError:  # pragma: no cover
    requests = None  # type: ignore

try:  # web stack is only needed for serving; --selftest and --install-addon work without it
    from fastapi import Body, FastAPI, File, Form, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
    from fastapi.staticfiles import StaticFiles
except ImportError:  # pragma: no cover
    FastAPI = None  # type: ignore

VERSION = "2.0.0"
ROOT = Path(__file__).resolve().parent
# all generated data lives next to this file unless QUALIA_DATA_DIR points somewhere else
DATA = Path(os.environ.get("QUALIA_DATA_DIR") or ROOT).resolve()
ASSETS = DATA / "assets"
WARDROBE = ASSETS / "3d_wardrobe"
SLICES = ASSETS / "2d_slices"
PATTERNS = ASSETS / "patterns"
DESIGNS = ASSETS / "designs"
JOBS_DIR = ASSETS / "jobs"
NIGHT_DIR = ASSETS / "night_shift"
WORKFLOWS = DATA / "workflows"
INBOX = DATA / "inbox"
STUDIO_DIR = ROOT / "studio_dist"
CONFIG_PATH = DATA / "qualia_bridge_config.json"
ADDON_FILE = ROOT / "qualia_twin_avatar_forge.py"

SLOTS = [
    "Outer_Top", "Mid_Top", "Inner_Top",
    "Undergarments", "Outer_Bottom", "Inner_Bottom",
    "Footwear", "Masks_Neck", "Artifacts_Jewelry",
]
# 3x3 grid on the 0-1000 coordinate scale: [x1, y1, x2, y2]
GRID9 = {
    "Outer_Top": [30, 20, 320, 320], "Mid_Top": [350, 20, 650, 320], "Inner_Top": [680, 20, 970, 320],
    "Undergarments": [30, 350, 320, 650], "Outer_Bottom": [350, 350, 650, 650], "Inner_Bottom": [680, 350, 970, 650],
    "Footwear": [30, 680, 320, 980], "Masks_Neck": [350, 680, 650, 980], "Artifacts_Jewelry": [680, 680, 970, 980],
}
# nominal real-world height (metres) of each slot, used to scale fallback meshes
SLOT_SIZE_M = {
    "Outer_Top": 0.75, "Mid_Top": 0.55, "Inner_Top": 0.5, "Undergarments": 0.45, "Outer_Bottom": 0.95,
    "Inner_Bottom": 0.85, "Footwear": 0.3, "Masks_Neck": 0.25, "Artifacts_Jewelry": 0.2,
}
GREY = (128, 128, 128)  # #808080 (same in BGR)

ENGINE_PORT = 8717   # ecosystem port map slot "factory" (cloud path /svc/factory)
LEGACY_PORT = 8765   # retired: collided with other apps
LEGACY_MARKER = DATA / "legacy_port_migration.json"
LEGACY_PROJECT = DATA / "legacy_project.json"

DEFAULT_CONFIG: dict[str, Any] = {
    "host": "127.0.0.1",
    "port": 8717,
    "comfy_url": "http://127.0.0.1:8188",
    "trellis_workflow": "3d_pixel3d_trellis2",
    "flux_edit_workflow": "",
    "flux_t2i_workflow": "",
    "blender_exe": "",
    "open_browser": True,
    "comfy_timeout_s": 1800,
    "sheet_megapixels": 2.0,
    "cell_retries": 2,
    "allow_3d_fallback": True,
    "trellis_quality": "high",          # draft | high | ultra (Mesh Forge quality profile for every Trellis run)
    "pattern_sheet_height_mm": 1500,
    "broker_url": "http://127.0.0.1:8700",  # Coordinator & App Broker; "" turns the link off
}


# ─────────────────────────────────────────────────────────────────────────────
# Config (never overwrites keys you already have; unknown keys are preserved)
# ─────────────────────────────────────────────────────────────────────────────

def load_config() -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        try:
            cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        except Exception as e:  # keep running on a broken file, do not clobber it
            print(f"[config] could not parse {CONFIG_PATH.name}: {e} (using defaults, file left untouched)")
    else:
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    if int(cfg.get("port") or 0) == LEGACY_PORT:  # move a saved legacy port to the ecosystem slot (only that key)
        cfg["port"] = ENGINE_PORT
        try:
            cur = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            cur["port"] = ENGINE_PORT
            CONFIG_PATH.write_text(json.dumps(cur, indent=2), encoding="utf-8")
            print(f"[config] moved the engine from port {LEGACY_PORT} to {ENGINE_PORT} (ecosystem port map)")
        except Exception:
            pass
    # optional .env passthrough (read-only): existing API keys stay where they are
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8", errors="ignore").splitlines():
            m = re.match(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)\s*$", line)
            if m and m.group(1) not in os.environ:
                os.environ[m.group(1)] = m.group(2).strip().strip('"').strip("'")
    if os.environ.get("QUALIA_COMFY_URL"):
        cfg["comfy_url"] = os.environ["QUALIA_COMFY_URL"]
    return cfg


def save_config(patch: dict[str, Any]) -> dict[str, Any]:
    cur: dict[str, Any] = {}
    if CONFIG_PATH.exists():
        try:
            cur = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            cur = {}
    cur.update(patch)
    CONFIG_PATH.write_text(json.dumps(cur, indent=2), encoding="utf-8")
    CFG.update(patch)
    return CFG


CFG = load_config()
for _d in (ASSETS, WARDROBE, SLICES, PATTERNS, DESIGNS, JOBS_DIR, NIGHT_DIR, WORKFLOWS, INBOX):
    _d.mkdir(parents=True, exist_ok=True)
for _s in SLOTS:
    (WARDROBE / _s).mkdir(parents=True, exist_ok=True)


def snake(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")[:60] or "design"


def asset_url(p: Path) -> str:
    try:
        return "/assets/" + p.resolve().relative_to(ASSETS.resolve()).as_posix()
    except ValueError:
        return ""


def imread_bytes(data: bytes, flags: int = cv2.IMREAD_UNCHANGED) -> np.ndarray:
    img = cv2.imdecode(np.frombuffer(data, np.uint8), flags)
    if img is None:
        raise ValueError("could not decode image")
    return img


def to_bgr(img: np.ndarray, bg=(255, 255, 255)) -> np.ndarray:
    if img.ndim == 2:
        return cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
    if img.shape[2] == 4:
        a = img[:, :, 3:4].astype(np.float32) / 255.0
        return (img[:, :, :3].astype(np.float32) * a + np.array(bg, np.float32) * (1 - a)).astype(np.uint8)
    return img[:, :, :3].copy()


def png_bytes(img: np.ndarray) -> bytes:
    ok, buf = cv2.imencode(".png", img)
    if not ok:
        raise ValueError("png encode failed")
    return buf.tobytes()


def write_png(path: Path, img: np.ndarray) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png_bytes(img))
    return path


# ─────────────────────────────────────────────────────────────────────────────
# 1. Skin / face / hair stripper  ->  flat #808080
# ─────────────────────────────────────────────────────────────────────────────

_REMBG = {"checked": False, "cloth": None, "general": None, "error": ""}


def _rembg_session(kind: str):
    """Lazy rembg session. Models download once; afterwards this works offline."""
    if not _REMBG["checked"]:
        _REMBG["checked"] = True
        try:
            import rembg  # noqa: F401
            _REMBG["module"] = rembg
        except Exception as e:  # not installed -> OpenCV-only path
            _REMBG["error"] = f"rembg not available ({e.__class__.__name__})"
            _REMBG["module"] = None
    mod = _REMBG.get("module")
    if mod is None:
        return None
    if _REMBG.get(kind) is None and _REMBG.get(kind + "_failed") is None:
        try:
            _REMBG[kind] = mod.new_session("u2net_cloth_seg" if kind == "cloth" else "u2net")
        except Exception as e:  # model not cached and no internet
            _REMBG[kind + "_failed"] = True
            _REMBG["error"] = f"rembg model '{kind}' unavailable ({e.__class__.__name__})"
    return _REMBG.get(kind)


def cloth_mask(bgr: np.ndarray) -> Optional[np.ndarray]:
    """Clothing mask from rembg's cloth segmentation model (None when unavailable)."""
    sess = _rembg_session("cloth")
    if sess is None:
        return None
    try:
        from PIL import Image
        pil = Image.fromarray(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB))
        out = np.array(_REMBG["module"].remove(pil, session=sess, only_mask=True))
        if out.ndim == 3:
            out = out[:, :, 0]
        h, w = bgr.shape[:2]
        if out.shape[0] >= h * 3 - 3:  # three stacked class masks (upper / lower / full)
            parts = [out[i * h:(i + 1) * h] for i in range(3)]
            out = np.maximum.reduce([cv2.resize(p, (w, h)) for p in parts])
        elif out.shape[:2] != (h, w):
            out = cv2.resize(out, (w, h))
        return (out > 127).astype(np.uint8) * 255
    except Exception as e:
        _REMBG["error"] = f"cloth segmentation failed ({e.__class__.__name__})"
        return None


def _faces(gray: np.ndarray) -> list[tuple[int, int, int, int]]:
    out: list[tuple[int, int, int, int]] = []
    base = getattr(cv2, "data", None)
    if base is None:
        return out
    for name in ("haarcascade_frontalface_default.xml", "haarcascade_profileface.xml"):
        try:
            cas = cv2.CascadeClassifier(os.path.join(cv2.data.haarcascades, name))
            if cas.empty():
                continue
            found = cas.detectMultiScale(gray, 1.1, 5, minSize=(max(24, gray.shape[1] // 30),) * 2)
            out += [tuple(int(v) for v in f) for f in found]
        except Exception:
            continue
        if out:
            break
    return out


def strip_skin(bgr: np.ndarray) -> tuple[np.ndarray, dict[str, Any]]:
    """Replace human skin, face and hair pixels with flat neutral grey (#808080).

    Layers, all local:
      1. rembg cloth segmentation (when its model is cached) marks garment pixels as protected
      2. Haar face detection -> the head region (face + hair above/around it) is greyed
      3. skin-tone model in YCrCb, adapted to the detected face when there is one
    """
    h, w = bgr.shape[:2]
    scale = min(1.0, 1280 / max(h, w))
    small = cv2.resize(bgr, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA) if scale < 1 else bgr
    sh, sw = small.shape[:2]
    ycc = cv2.cvtColor(small, cv2.COLOR_BGR2YCrCb).astype(np.float32)
    hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
    protect = cloth_mask(small)
    faces = _faces(gray)

    # generic skin range (covers light to dark tones), then adapt to the face if we found one
    cr, cb = ycc[:, :, 1], ycc[:, :, 2]
    skin = ((cr > 135) & (cr < 180) & (cb > 85) & (cb < 135) & (hsv[:, :, 1] > 25) & (hsv[:, :, 2] > 50)).astype(np.uint8)
    head = np.zeros((sh, sw), np.uint8)
    for (fx, fy, fw, fh) in faces:
        cx0, cy0, cx1, cy1 = fx + fw // 4, fy + fh // 3, fx + 3 * fw // 4, fy + 3 * fh // 4
        patch = ycc[cy0:cy1, cx0:cx1].reshape(-1, 3)
        if len(patch) > 20:
            mu, sd = patch.mean(0), patch.std(0) + 4.0
            d = np.abs(ycc - mu) / sd
            adapt = ((d[:, :, 1] < 2.8) & (d[:, :, 2] < 2.8) & (d[:, :, 0] < 4.5)).astype(np.uint8)
            skin = cv2.bitwise_or(skin, adapt)
        # face ellipse
        cv2.ellipse(head, (fx + fw // 2, fy + fh // 2), (int(fw * 0.62), int(fh * 0.78)), 0, 0, 360, 255, -1)
        # hair: sample colour just above the forehead, grow it inside an enlarged head box
        hx0, hx1 = max(0, fx - int(fw * 0.7)), min(sw, fx + fw + int(fw * 0.7))
        hy0, hy1 = max(0, fy - int(fh * 0.9)), min(sh, fy + int(fh * 2.2))
        sy0, sy1 = max(0, fy - int(fh * 0.25)), max(1, fy + int(fh * 0.05))
        sample = small[sy0:sy1, fx + fw // 4: fx + 3 * fw // 4].reshape(-1, 3).astype(np.float32)
        if len(sample) > 10:
            lab = cv2.cvtColor(small[hy0:hy1, hx0:hx1], cv2.COLOR_BGR2LAB).astype(np.float32)
            smu = cv2.cvtColor(np.median(sample, 0).reshape(1, 1, 3).astype(np.uint8), cv2.COLOR_BGR2LAB).astype(np.float32)[0, 0]
            dist = np.linalg.norm(lab - smu, axis=2)
            hair = (dist < 26).astype(np.uint8) * 255
            hair = cv2.morphologyEx(hair, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
            # keep only hair blobs connected to the area around the face
            n, labels, stats, _ = cv2.connectedComponentsWithStats(hair, connectivity=8)
            seed = np.zeros_like(hair)
            cv2.ellipse(seed, (fx + fw // 2 - hx0, fy + fh // 3 - hy0), (int(fw * 0.75), int(fh * 0.95)), 0, 0, 360, 255, -1)
            keep = np.zeros(n, bool)
            for lab_id in np.unique(labels[seed > 0]):
                if lab_id:
                    keep[lab_id] = True
            head[hy0:hy1, hx0:hx1] = np.maximum(head[hy0:hy1, hx0:hx1], (keep[labels]).astype(np.uint8) * 255)

    skin = cv2.morphologyEx(skin * 255, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    skin = cv2.morphologyEx(skin, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    # drop specks: skin regions smaller than 0.04% of the image are almost always fabric highlights
    n, labels, stats, _ = cv2.connectedComponentsWithStats(skin, connectivity=8)
    keep = np.zeros(n, bool)
    keep[1:] = stats[1:, 4] >= max(30, sh * sw * 0.0004)
    skin = (keep[labels]).astype(np.uint8) * 255
    mask = cv2.bitwise_or(skin, head)
    if protect is not None:
        mask[cv2.erode(protect, np.ones((3, 3), np.uint8)) > 0] = 0
        mask = cv2.bitwise_or(mask, cv2.bitwise_and(head, cv2.bitwise_not(protect)))
    mask = cv2.dilate(mask, np.ones((3, 3), np.uint8))
    if scale < 1:
        mask = cv2.resize(mask, (w, h), interpolation=cv2.INTER_NEAREST)
    out = bgr.copy()
    out[mask > 0] = GREY
    stats_out = {
        "faces": len(faces),
        "stripped_pct": round(float((mask > 0).mean() * 100), 2),
        "cloth_model": protect is not None,
        "method": ("rembg-cloth + " if protect is not None else "") + ("face-adaptive skin model" if faces else "generic skin range"),
    }
    return out, stats_out


# ─────────────────────────────────────────────────────────────────────────────
# 2. Prompt library (colour-agnostic; positive-only wording so no skin tokens)
# ─────────────────────────────────────────────────────────────────────────────

SLOT_TITLE = {
    "Outer_Top": "OUTER TOP / COAT", "Mid_Top": "MID TOP", "Inner_Top": "INNER TOP", "Undergarments": "UNDERGARMENTS",
    "Outer_Bottom": "OUTER BOTTOM", "Inner_Bottom": "INNER BOTTOM", "Footwear": "FOOTWEAR",
    "Masks_Neck": "MASKS & NECK", "Artifacts_Jewelry": "ARTIFACTS & JEWELRY",
}

STYLES: dict[str, dict[str, Any]] = {
    "extract": {
        "label": "Exact Extraction (no redesign)",
        "intro": "Deconstruct the exact outfit from image 1 into a 9-piece modular RPG equipment kit sheet. Keep 100% of the original fabric textures, colours, trims and seam lines; every piece is copied from the reference, nothing is redesigned.",
        "slots": {
            "Outer_Top": "the outermost coat, jacket, bolero or mantle from the reference, floating hollow and unzipped",
            "Mid_Top": "the mid layer from the reference: vest, corset, chest harness or chest armour",
            "Inner_Top": "the base-layer top from the reference: shirt, blouse, crop top or mesh top",
            "Undergarments": "the innermost base garments from the reference laid flat as a set",
            "Outer_Bottom": "the outer lower garment from the reference: skirt, trousers, tassets or hanging tail panels",
            "Inner_Bottom": "the inner lower garment from the reference: leggings, shorts or unitard base",
            "Footwear": "the left and right shoes or boots from the reference as one pair, including greaves",
            "Masks_Neck": "headwear, mask, collar and neck pieces from the reference",
            "Artifacts_Jewelry": "jewelry, belts, gloves, rings, earrings and small hardware from the reference, neatly arranged",
        },
    },
    "cyberpunk": {
        "label": "Cyberpunk (80s/90s anime: Akira, Gundam, Trigun, Outlaw Star, Ghost in the Shell)",
        "intro": "Inherit the exact colour palette, colour blocking and material accents from image 1 and evolve them into a 9-piece modular late-80s / 90s golden-era anime CYBERPUNK equipment kit: heavy industrial cel-animation tailoring, multi-buckle outlaw dusters, boxy capsule bombers, molded pilot collars and thermoptic utility rigs.",
        "slots": {
            "Outer_Top": "heavy space-outlaw sweeping duster coat or boxy high-collar biker bomber with shoulder decals and hanging cargo buckle straps",
            "Mid_Top": "tactical ballistic vest, molded hard-shell pilot chest plate or contoured synth-leather corset with tension O-ring hardware",
            "Inner_Top": "sleeveless high-neck compression tank or ribbed crew top with contrast piping",
            "Undergarments": "everyday athletic base-layer set with contoured high-cut seams and woven elastic bands",
            "Outer_Bottom": "baggy pleated cargo trousers with knee-pad baffles, or asymmetrical split wrap skirt with utility straps",
            "Inner_Bottom": "high-tension plug-suit compression shorts or dual-stripe biomechanical leggings",
            "Footwear": "pair of chunky triple-strap mid-calf biker boots or split-toe street boots with geometric hollow truss heels",
            "Masks_Neck": "industrial corrugated-tube respirator half-mask with segmented high-collar neck guard and dual-axle neck joints",
            "Artifacts_Jewelry": "single-eye scouter visor, sync-crown forehead band, heavy metal ear cuffs and optical zoom glasses",
        },
    },
    "hell": {
        "label": "Hell (striated sinew, surgical bone-screws, shaman drapes)",
        "intro": "Sample the colour palette and silhouette influence from image 1 and mutate them into a 9-piece modular HELL-realm equipment kit: weightless micro-pleated shaman mantles fused with tight striated muscle-fibre textiles, calcified bone spines and surgical titanium cleats.",
        "slots": {
            "Outer_Top": "billowing micro-pleated shamanic cowl-hooded mantle with asymmetrical long drape and bone-screw closures",
            "Mid_Top": "suture-stitched ribcage corset and tensioned sinew harness bridged by surgical titanium cleats",
            "Inner_Top": "form-fitting striated muscle-fibre compression top with sheer veined mesh base",
            "Undergarments": "anatomical sinew-weave base-layer set with suture-seamed edges",
            "Outer_Bottom": "asymmetrical shaman pareo wrap skirt with split temple sash and hanging bone talismans",
            "Inner_Bottom": "tight striated muscle-fibre leggings with flared bell-bottom sinew hems",
            "Footwear": "pair of surgical-metal stiletto boots with five-toe muscle-sock inner",
            "Masks_Neck": "articulated jaw-bone and tensioned sinew half-mask with surgical pin neck brace",
            "Artifacts_Jewelry": "tentacle wrist-wrap bracer holding a glowing soul-pearl, bone-spine ear hooks and titanium rings",
        },
    },
    "clean": {
        "label": "Clean (minimalist origami, corporate executive, everyday NPC)",
        "intro": "Extract the colour scheme and proportions from image 1 and translate them into a 9-piece modular CLEAN everyday kit: sleek low-noise garments, sharp origami lapels, cashmere knits, shop-mannequin basics with zero visual clutter.",
        "slots": {
            "Outer_Top": "razor-sharp architectural origami-lapel trench coat or cropped minimalist blazer",
            "Mid_Top": "tailored minimalist waistcoat vest or draped bespoke cashmere sweater wrap",
            "Inner_Top": "clean everyday crew-neck t-shirt, silk camisole or fitted mock-neck sleeveless top",
            "Undergarments": "seamless minimalist everyday cotton-modal base-layer set, bandeau top and clean briefs",
            "Outer_Bottom": "tailored split-hem executive slacks or crisp knife-pleated A-line skirt",
            "Inner_Bottom": "high-waisted minimalist yoga leggings or sleek fitted capri base shorts",
            "Footwear": "pair of closed-toe angular carbon-matte wedges or minimalist geometric heels",
            "Masks_Neck": "sleek contoured acoustic-silk face mask and minimalist pleated origami neck scarf",
            "Artifacts_Jewelry": "minimalist brushed-metal headband, thin wire-frame glasses, bespoke watch and simple ring set",
        },
    },
    "super_scifi": {
        "label": "Super Sci-Fi (3D-printed Voronoi lattice, bismuth crystal, cantilevered gear)",
        "intro": "Sample the colour palette and structural lines from image 1 and upgrade them into a 9-piece modular SUPER SCI-FI kit: additive-manufactured 3D-printed textiles, interlocking hard-polymer carapaces, bismuth hopper crystals and heelless cantilevered torsion footwear.",
        "slots": {
            "Outer_Top": "hyper-advanced 3D-printed interlocking Voronoi-lattice long coat or one-shoulder carapace jacket",
            "Mid_Top": "contoured exoskeletal thorax harness and molded liquid-crystal chest carapace",
            "Inner_Top": "bio-nano pore-weave compression shirt with recessed hexagonal thermal vents",
            "Undergarments": "memory-weave base unitard set with laser-cut edge geometry",
            "Outer_Bottom": "segmented tasset-plate wrap skirt or six-tail front-drooping panel trousers",
            "Inner_Bottom": "form-fitting hex-lattice undershorts and cybernetic joint-lined compression leggings",
            "Footwear": "pair of heelless cantilevered torsion-bridge drift shoes with open arch cavities",
            "Masks_Neck": "holographic prism-visor half-mask and articulated bismuth-crystal collar gorget",
            "Artifacts_Jewelry": "floating magnetic-levitation halo headband, neural-link temple clips and crystal ring stack",
        },
    },
    "causality": {
        "label": "Causality (4D geometry, sacred-gold induction rings, autonomous satellites)",
        "intro": "Inherit the colour palette and core shapes from image 1 and transform them into a 9-piece modular CAUSALITY kit: autonomous levitating coats, 4D tesseract wireframes, sacred-geometry circuit traces and spellcaster-scientist silhouettes.",
        "slots": {
            "Outer_Top": "sentient high-collared lab mantle with twin shoulder-mounted induction rings and floating hem panels",
            "Mid_Top": "interlocking 4D polyhedral ribcage vest and clockwork causality-anchor chest rig",
            "Inner_Top": "sleeveless high-neck spellcaster-scientist inner tunic with metallic thread circuit traces",
            "Undergarments": "high-cut geometric-strapped base unitard set etched with fine meridian lines",
            "Outer_Bottom": "asymmetrical three-front-tail and three-back-tail planar tabard skirt with sharp geometric pleats",
            "Inner_Bottom": "fitted meridian-traced compression shorts and sheer-paneled base leggings",
            "Footwear": "pair of 4D wireframe block-heel mecha boots with concentric rotating ankle rings",
            "Masks_Neck": "kaleidoscopic multi-lens causality goggles paired with a rigid planar induction collar",
            "Artifacts_Jewelry": "orbiting ten-ring miniature halo headband, autonomous satellite gloves and sacred-gold rings",
        },
    },
    "qualia": {
        "label": "QUALIA Signature (nebula lining, vantablack ferrofluid, pristine rot)",
        "intro": "Sample the exterior colours and garment cuts from image 1 and infuse them into a 9-piece modular QUALIA signature kit: calm exterior silhouettes with 1980s dark-nebula parallax inner linings, vantablack ferrofluid spikes, somatic heart-rate fibre-optics and corset-stress cosmic core tears.",
        "slots": {
            "Outer_Top": "high-collared scientist haori trench coat with living vantablack ferrofluid trim and dark-nebula parallax inner lining",
            "Mid_Top": "singularity corset-stress contoured vest with sheer core micro-mesh and plasma seam tears",
            "Inner_Top": "two-tone sheer-over-matte inner blouse where the under-layer colour bleeds through at the seams",
            "Undergarments": "everyday base-layer set with contoured high-cut lines and fibre-optic piping",
            "Outer_Bottom": "high-slit asymmetrical wrap skirt with hanging pointed front lappets and nebula lining",
            "Inner_Bottom": "sleek two-tone compression leggings with silver thread joint-lining at the knees",
            "Footwear": "pair of interlocking carapace mecha stilettos with a smoked one-way sheer membrane",
            "Masks_Neck": "high origami collar with dark inner cloth neck-mask and broken-ripple iridescent edge",
            "Artifacts_Jewelry": "sync-crown temple headband, pristine-rot iridescent ring set and soul-pearl pendant",
        },
    },
    "balanced": {
        "label": "Balanced Sci-Fi Armor (60-30-10 palette, open cut-out windows)",
        "intro": "Take the silhouette, cut-out placement and armour layout from image 1 and rebuild it as a 9-piece modular BALANCED SCI-FI ARMOUR kit with a disciplined 60-30-10 colour rule: "
                 "60% one dominant matte base colour sampled from the reference (the fitted catsuit-style undersuit fabric), 30% one secondary colour for the hard armour plates and panels, "
                 "and only 10% one glowing accent colour, used for thin seam lines, edge trims and small emissive details. No more than three hues in total, no rainbow gradients, "
                 "consistent material roughness per colour, clean readable panel lines, symmetric left and right pieces, and every cut-out window kept as a crisp open hole with a trimmed rim.",
        "slots": {
            "Outer_Top": "cropped hard-shell shoulder mantle or high-collar armour jacket in the secondary colour with accent seam lines",
            "Mid_Top": "contoured chest carapace and rib-plate harness in the secondary colour with an open geometric centre window framed by accent trim",
            "Inner_Top": "fitted high-neck sleeved undersuit top in the dominant base colour with open shoulder and side cut-out windows and smooth matte fabric",
            "Undergarments": "fitted base-layer set in the dominant base colour with clean bonded seams",
            "Outer_Bottom": "segmented hip tasset plates and a short layered panel skirt in the secondary colour with accent edge lines",
            "Inner_Bottom": "fitted high-waist undersuit leggings in the dominant base colour with open thigh cut-out windows and knee armour plates",
            "Footwear": "pair of armoured knee-high boots with plated shins in the secondary colour and thin accent glow lines on the soles",
            "Masks_Neck": "slim armoured collar gorget and a half-face visor in the secondary colour with a single accent light strip",
            "Artifacts_Jewelry": "left and right armoured forearm bracers and gloves, a utility belt with small accent-lit modules and a simple ear comm piece",
        },
    },
    "armor": {
        "label": "Cloth -> Heavy Armor Set",
        "intro": "Transform the clothing from image 1 into a full hard-surface RPG heavy ARMOR set laid out as a 9-piece modular kit, translating every garment into interlocking ballistic plates while keeping the palette, trims and silhouette language of the reference.",
        "slots": {
            "Outer_Top": "contoured ballistic breastplate cuirass with segmented ribcage armour and shoulder pauldrons",
            "Mid_Top": "thorax harness, backplate and articulated spine guard",
            "Inner_Top": "padded gambeson under-armour top with reinforced collar",
            "Undergarments": "armour under-suit base layer with joint padding",
            "Outer_Bottom": "overlapping kinetic tasset plates and upper-leg cuisses",
            "Inner_Bottom": "mechanical knee-cops and lower-leg shin greaves as a left and right pair",
            "Footwear": "left and right heavy armoured sabaton boots with hollow geometric heels",
            "Masks_Neck": "combat visor-helm with mechanical collar gorget",
            "Artifacts_Jewelry": "left and right articulated forearm vambraces, elbow couters and hard-knuckle gauntlets",
        },
    },
}

SHEET_TAIL = (
    "Every piece is an empty, un-worn, standalone garment photographed as a hollow invisible-mannequin product shot, "
    "with the flat #808080 grey background visible through every neck, sleeve and keyhole opening. "
    "Solid flat neutral grey (#808080) background, wide empty margins between pieces, each piece centred inside its box, "
    "orthographic front view, even 8k studio lighting, sharp edges, zero shadows crossing between items, "
    "100% textile, leather and metal product photography."
)


def half_box(box: list[int], half: int) -> list[int]:
    """Map a full-sheet box into the left (0) or right (1) half of a dual-reality sheet."""
    x1, y1, x2, y2 = box
    return [int(x1 / 2 + half * 500), y1, int(x2 / 2 + half * 500), y2]


def build_sheet_prompt(style: str, dual: bool, n_refs: int = 1, direction: str = "", slots: Optional[list[str]] = None) -> str:
    st = STYLES.get(style, STYLES["extract"])
    slots = slots or SLOTS
    refs = "Reference image 1." if n_refs <= 1 else "Reference " + ", ".join(f"image {i + 1}" for i in range(n_refs)) + ". Combine the strongest pieces and motifs of every reference into one coherent outfit."
    lines = [refs, st["intro"]]
    if direction.strip():
        lines.append("Art direction: " + direction.strip())
    if dual:
        lines.append(
            "Create a Dual-Reality kit sheet. Left column [0, 0, 500, 1000]: 2D cel-shaded anime concept art with bold ink outlines "
            "in the mechanical design language of RahXephon, Evangelion, Gundam 00 and Macross. Right column [500, 0, 1000, 1000]: "
            "the exact same pieces as a 1:1 photorealistic physical build with real PBR materials. Each column holds the same 3x3 grid, "
            "so every piece sits at the same grid position in both columns."
        )
        for i, s in enumerate(slots):
            lines.append(f"- Box {half_box(GRID9[s], 0)} ({i + 1}. {SLOT_TITLE[s]} - 2D ANIME): {st['slots'][s]}, cel-shaded anime concept art.")
        for i, s in enumerate(slots):
            lines.append(f"- Box {half_box(GRID9[s], 1)} ({i + 1}. {SLOT_TITLE[s]} - PHOTOREAL): {st['slots'][s]}, photorealistic physical build.")
    else:
        lines.append("Lay the kit out as a strict 3x3 grid, one piece per box:")
        for i, s in enumerate(slots):
            lines.append(f"- Box {GRID9[s]} ({i + 1}. {SLOT_TITLE[s]}): {st['slots'][s]}.")
    lines.append(SHEET_TAIL)
    return "\n".join(lines)


def build_cell_prompt(style: str, slot: str, direction: str = "", anime: bool = False) -> str:
    st = STYLES.get(style, STYLES["extract"])
    look = "2D cel-shaded anime concept art with bold ink outlines" if anime else "hollow invisible-mannequin product shot"
    return (
        f"Reference image 1. {st['intro']} Render exactly ONE isolated piece: {SLOT_TITLE[slot]} - {st['slots'][slot]}. "
        + (f"Art direction: {direction.strip()} " if direction.strip() else "")
        + f"- Box [80, 80, 920, 920]: the single {SLOT_TITLE[slot].lower()} piece, {look}, centred. "
        "Solid flat neutral grey (#808080) background with wide empty margins on all four sides, orthographic front view, "
        "even studio lighting, sharp edges, the grey background visible through every opening."
    )


def build_pattern_prompt(style: str, slots: Optional[list[str]] = None) -> str:
    st = STYLES.get(style, STYLES["extract"])
    slots = slots or SLOTS
    lines = [
        "Reference image 1. 2D technical CAD sewing pattern draft and Marvelous Designer flat pattern layout of the garments in image 1 "
        "on a pure solid white (#FFFFFF) background, arranged as a strict 3x3 grid:",
    ]
    for i, s in enumerate(slots):
        lines.append(f"- Box {GRID9[s]} ({i + 1}. {SLOT_TITLE[s]}): flat unsewn pattern panels for {st['slots'][s]}.")
    lines.append(
        "Crisp 2px solid black outer cutting boundary lines forming closed shapes for every panel, dashed black internal lines for folds, "
        "pockets and darts, small perpendicular notches where seams join. Flat orthographic 2D vector line art, high-contrast black ink on "
        "pure white, zero overlaps, zero colour fills, ready for SVG vector tracing."
    )
    return "\n".join(lines)


# ─────────────────────────────────────────────────────────────────────────────
# 3. ComfyUI client + workflow templates
# ─────────────────────────────────────────────────────────────────────────────

class ComfyError(RuntimeError):
    pass


class Comfy:
    def __init__(self) -> None:
        self._info: Optional[dict[str, Any]] = None
        self._info_at = 0.0
        self.client_id = "qualia_" + uuid.uuid4().hex[:8]

    @property
    def url(self) -> str:
        return str(CFG["comfy_url"]).rstrip("/")

    def alive(self, timeout: float = 2.0) -> bool:
        if requests is None:
            return False
        try:
            return requests.get(self.url + "/system_stats", timeout=timeout).ok
        except Exception:
            return False

    def object_info(self) -> dict[str, Any]:
        if self._info is None or time.time() - self._info_at > 300:
            r = requests.get(self.url + "/object_info", timeout=30)
            r.raise_for_status()
            self._info, self._info_at = r.json(), time.time()
        return self._info or {}

    def upload(self, data: bytes, name: str) -> str:
        r = requests.post(self.url + "/upload/image", files={"image": (name, data, "image/png")}, data={"overwrite": "true"}, timeout=120)
        if not r.ok:
            raise ComfyError(f"ComfyUI upload failed (HTTP {r.status_code})")
        j = r.json()
        return f"{j['subfolder']}/{j['name']}" if j.get("subfolder") else j["name"]

    def queue(self, prompt: dict[str, Any]) -> str:
        r = requests.post(self.url + "/prompt", json={"prompt": prompt, "client_id": self.client_id}, timeout=60)
        try:
            j = r.json()
        except Exception:
            j = {}
        if not r.ok or "prompt_id" not in j:
            detail = j.get("error", {}).get("message") if isinstance(j.get("error"), dict) else j.get("error")
            nodes = j.get("node_errors") or {}
            if nodes:
                first = next(iter(nodes.values()))
                errs = first.get("errors") or [{}]
                detail = f"{detail}: node {first.get('class_type', '?')} - {errs[0].get('message', '')} {errs[0].get('details', '')}"
            raise ComfyError(f"ComfyUI rejected the workflow ({detail or 'HTTP ' + str(r.status_code)})")
        return j["prompt_id"]

    def wait(self, prompt_id: str, on_tick: Optional[Callable[[float], None]] = None, timeout: Optional[float] = None) -> list[dict[str, Any]]:
        """Poll /history until the prompt finishes. Returns output file entries."""
        timeout = timeout or float(CFG["comfy_timeout_s"])
        t0 = time.time()
        while time.time() - t0 < timeout:
            time.sleep(1.0)
            if on_tick:
                on_tick(time.time() - t0)
            try:
                r = requests.get(f"{self.url}/history/{prompt_id}", timeout=20)
                hist = r.json().get(prompt_id) if r.ok else None
            except Exception:
                hist = None
            if not hist:
                continue
            status = hist.get("status") or {}
            if status.get("status_str") == "error":
                msgs = [m for m in status.get("messages", []) if m and m[0] == "execution_error"]
                detail = msgs[0][1].get("exception_message", "") if msgs else ""
                raise ComfyError(f"ComfyUI execution error: {detail.strip() or 'see the ComfyUI console'}")
            if hist.get("outputs") is not None and (status.get("completed", True)):
                return self._collect(hist["outputs"])
        raise ComfyError("ComfyUI timed out")

    @staticmethod
    def _collect(outputs: Any) -> list[dict[str, Any]]:
        files: list[dict[str, Any]] = []

        def walk(o: Any) -> None:
            if isinstance(o, dict):
                if isinstance(o.get("filename"), str):
                    files.append({"filename": o["filename"], "subfolder": o.get("subfolder", ""), "type": o.get("type", "output")})
                else:
                    for v in o.values():
                        walk(v)
            elif isinstance(o, list):
                for v in o:
                    walk(v)
            elif isinstance(o, str) and re.search(r"\.(glb|gltf|fbx|obj|ply|png|jpg|jpeg|webp)$", o, re.I):
                files.append({"filename": os.path.basename(o), "subfolder": os.path.dirname(o), "type": "output", "path": o})

        walk(outputs)
        return files

    def fetch(self, f: dict[str, Any]) -> bytes:
        # ComfyUI runs on this machine, so absolute paths can be read directly
        p = f.get("path")
        if p and os.path.isabs(p) and os.path.exists(p):
            return Path(p).read_bytes()
        for sub in (f.get("subfolder", ""), ""):
            r = requests.get(self.url + "/view", params={"filename": f["filename"], "subfolder": sub, "type": f.get("type", "output")}, timeout=300)
            if r.ok and r.content:
                return r.content
        raise ComfyError(f"could not download {f['filename']} from ComfyUI")

    def run(self, prompt: dict[str, Any], on_tick: Optional[Callable[[float], None]] = None) -> list[dict[str, Any]]:
        return self.wait(self.queue(prompt), on_tick)


COMFY = Comfy()

UPSAMPLER_KEYS = {"enable_prompt_upsampler", "enable_upsampler", "prompt_upsampling", "upsample_prompt", "prompt_upsampler", "enable_prompt_upsampling", "upsampling"}
TEXT_KEYS = ("prompt", "text", "positive", "positive_prompt", "t5xxl", "clip_l", "text_g", "text_l", "string", "value")
IMAGE_EXT = (".png", ".jpg", ".jpeg", ".webp", ".bmp")
MESH_EXT = (".glb", ".gltf", ".fbx", ".obj", ".ply")


class WorkflowError(RuntimeError):
    pass


def is_api_format(d: Any) -> bool:
    return isinstance(d, dict) and len(d) > 0 and all(isinstance(v, dict) and "class_type" in v for v in d.values())


def ui_to_api(graph: dict[str, Any], info: dict[str, Any]) -> dict[str, Any]:
    """Best-effort conversion of a normal ComfyUI save (graph format) to API format.

    Handles standard nodes, bypassed/muted nodes, reroutes, primitives and seed control widgets.
    Workflows that use subgraphs must be exported from ComfyUI with Workflow -> Export (API).
    """
    if (graph.get("definitions") or {}).get("subgraphs"):
        raise WorkflowError("this workflow uses subgraphs; export it from ComfyUI with Workflow -> Export (API)")
    nodes = {n["id"]: n for n in graph.get("nodes", [])}
    links = {}
    for l in graph.get("links", []):
        if isinstance(l, list) and len(l) >= 5:
            links[l[0]] = (l[1], l[2])
        elif isinstance(l, dict):
            links[l["id"]] = (l["origin_id"], l["origin_slot"])

    def resolve(link_id: int, depth: int = 0) -> Any:
        if link_id not in links or depth > 20:
            return None
        src_id, src_slot = links[link_id]
        src = nodes.get(src_id)
        if src is None:
            return None
        t = src.get("type")
        if t == "Reroute" or src.get("mode") == 4:  # reroute / bypassed -> follow its first input
            for inp in src.get("inputs", []):
                if inp.get("link") is not None:
                    return resolve(inp["link"], depth + 1)
            return None
        if t == "PrimitiveNode":
            wv = src.get("widgets_values") or [None]
            return ("VALUE", wv[0])
        return [str(src_id), src_slot]

    out: dict[str, Any] = {}
    for nid, n in nodes.items():
        t = n.get("type")
        if n.get("mode") in (2, 4) or t in ("Reroute", "PrimitiveNode", "Note", "MarkdownNote"):
            continue
        spec = info.get(t)
        if spec is None:
            raise WorkflowError(f"node type '{t}' is not installed in ComfyUI")
        inputs: dict[str, Any] = {}
        linked = {i["name"]: i for i in n.get("inputs", [])}
        wv = n.get("widgets_values")
        wi = 0
        order = list((spec.get("input", {}).get("required") or {}).items()) + list((spec.get("input", {}).get("optional") or {}).items())
        for name, d in order:
            kind = d[0] if isinstance(d, list) and d else d
            opts = d[1] if isinstance(d, list) and len(d) > 1 and isinstance(d[1], dict) else {}
            is_widget = isinstance(kind, list) or kind in ("INT", "FLOAT", "STRING", "BOOLEAN", "COMBO")
            slot = linked.get(name)
            if slot is not None and slot.get("link") is not None:
                v = resolve(slot["link"])
                if isinstance(v, tuple):
                    inputs[name] = v[1]
                elif v is not None:
                    inputs[name] = v
                if is_widget and isinstance(wv, list) and not slot.get("widget") is None:
                    wi += 1
                    if name in ("seed", "noise_seed") or opts.get("control_after_generate"):
                        wi += 1
                continue
            if not is_widget:
                continue
            if isinstance(wv, dict):
                if name in wv:
                    inputs[name] = wv[name]
                continue
            if isinstance(wv, list) and wi < len(wv):
                inputs[name] = wv[wi]
                wi += 1
                if name in ("seed", "noise_seed") or opts.get("control_after_generate"):
                    wi += 1
                if opts.get("image_upload") and wi < len(wv) and wv[wi] in ("image", "upload"):
                    wi += 1
        out[str(nid)] = {"class_type": t, "inputs": inputs, "_meta": {"title": n.get("title") or t}}
    if not out:
        raise WorkflowError("workflow has no runnable nodes")
    return out


def load_workflow_file(path: Path) -> dict[str, Any]:
    d = json.loads(path.read_text(encoding="utf-8"))
    if is_api_format(d):
        return d
    if isinstance(d, dict) and "nodes" in d:
        return ui_to_api(d, COMFY.object_info())
    raise WorkflowError(f"{path.name} is not a ComfyUI workflow")


def _count_loaders(prompt: dict[str, Any]) -> list[str]:
    ids = [k for k, n in prompt.items() if n.get("class_type") in ("LoadImage", "LoadImageOutput") or (isinstance(n.get("inputs", {}).get("image"), str) and str(n["inputs"]["image"]).lower().endswith(IMAGE_EXT))]
    return sorted(ids, key=lambda k: (int(k) if str(k).isdigit() else 1 << 30, str(k)))


def _negative_ids(prompt: dict[str, Any]) -> set[str]:
    """Nodes whose output ends up in a 'negative' input (followed back a few hops)."""
    neg: set[str] = set()
    frontier: list[str] = []
    for n in prompt.values():
        for k, v in (n.get("inputs") or {}).items():
            if "negative" in k.lower() and isinstance(v, list) and v:
                frontier.append(str(v[0]))
    for _ in range(4):
        nxt: list[str] = []
        for nid in frontier:
            if nid in neg or nid not in prompt:
                continue
            neg.add(nid)
            for k, v in (prompt[nid].get("inputs") or {}).items():
                if isinstance(v, list) and v and k.lower() in ("conditioning", "clip_text", "text"):
                    nxt.append(str(v[0]))
        frontier = nxt
    return neg


def patch_workflow(prompt: dict[str, Any], *, text: Optional[str] = None, images: Optional[list[str]] = None, seed: Optional[int] = None,
                   width: Optional[int] = None, height: Optional[int] = None, prefix: Optional[str] = None) -> dict[str, Any]:
    """Inject prompt text, reference images, seed and size into ANY workflow (API format)
    and force every prompt-upsampler switch off."""
    p = json.loads(json.dumps(prompt))
    neg = _negative_ids(p)
    loaders = _count_loaders(p)
    used_placeholder = False
    for nid, n in p.items():
        ins = n.setdefault("inputs", {})
        for k, v in list(ins.items()):
            lk = k.lower()
            if lk in UPSAMPLER_KEYS and not isinstance(v, list):
                ins[k] = False
            if isinstance(v, str):
                if text is not None and "{{PROMPT}}" in v:
                    ins[k] = v.replace("{{PROMPT}}", text)
                    used_placeholder = True
                if images:
                    for i, im in enumerate(images):
                        if "{{IMAGE_%d}}" % (i + 1) in v:
                            ins[k] = v.replace("{{IMAGE_%d}}" % (i + 1), im)
            if seed is not None and lk in ("seed", "noise_seed") and isinstance(v, (int, float)):
                ins[k] = int(seed)
            if prefix and lk == "filename_prefix" and isinstance(v, str):
                ins[k] = prefix
        if width and height and isinstance(ins.get("width"), (int, float)) and isinstance(ins.get("height"), (int, float)):
            ins["width"], ins["height"] = int(width), int(height)
    if images:
        for i, nid in enumerate(loaders):
            p[nid]["inputs"]["image"] = images[min(i, len(images) - 1)]
    if text is not None and not used_placeholder:
        cands = []
        for nid, n in p.items():
            if nid in neg:
                continue
            title = str((n.get("_meta") or {}).get("title", "")).lower()
            if "negative" in title:
                continue
            keys = [k for k in TEXT_KEYS if isinstance(n.get("inputs", {}).get(k), str)]
            keys = [k for k in keys if not (k in ("string", "value") and "prompt" not in title and "text" not in n.get("class_type", "").lower())]
            if not keys:
                continue
            score = (3 if "positive" in title or "prompt" in title else 0) + (2 if "prompt" in keys else 0) + (1 if "textencode" in n.get("class_type", "").lower() else 0)
            score += min(2.0, max(len(str(n["inputs"][k])) for k in keys) / 400.0)
            cands.append((score, nid, keys))
        if not cands:
            raise WorkflowError("could not find a prompt text box in the workflow (add {{PROMPT}} where the prompt goes)")
        cands.sort(key=lambda c: -c[0])
        _, nid, keys = cands[0]
        for k in keys:
            p[nid]["inputs"][k] = text
    return p


def find_workflow(kind: str) -> Optional[Path]:
    """Locate a workflow JSON in /workflows for kind in {'trellis','edit','t2i'}."""
    cfg_name = {"trellis": CFG.get("trellis_workflow"), "edit": CFG.get("flux_edit_workflow"), "t2i": CFG.get("flux_t2i_workflow")}[kind]
    files = sorted(WORKFLOWS.glob("*.json"))
    if cfg_name:
        for f in files:
            if f.stem.lower() == str(cfg_name).lower():
                return f
    pats = {"trellis": r"trellis|3d_|hunyuan3d|image_?to_?3d|mesh", "edit": r"edit|kontext|i2i|reference", "t2i": r"t2i|text_?to_?image|txt2img"}[kind]
    for f in files:
        if re.search(pats, f.stem, re.I):
            return f
    if kind in ("edit", "t2i"):
        for f in files:
            if re.search(r"flux|klein", f.stem, re.I):
                return f
    return None


def fetch_comfy_workflow(name: str) -> Optional[dict[str, Any]]:
    """Try to pull a saved workflow / template straight out of the running ComfyUI."""
    for path in (f"/api/userdata/workflows%2F{name}.json", f"/userdata/workflows%2F{name}.json", f"/templates/{name}.json", f"/api/workflow_templates/{name}.json"):
        try:
            r = requests.get(COMFY.url + path, timeout=10)
            if r.ok:
                d = r.json()
                if is_api_format(d):
                    return d
                if isinstance(d, dict) and "nodes" in d:
                    return ui_to_api(d, COMFY.object_info())
        except WorkflowError:
            raise
        except Exception:
            continue
    return None


def _pick(info: dict[str, Any], node: str, field: str, pattern: str, default: str) -> str:
    try:
        opts = info[node]["input"]["required"][field][0]
        if isinstance(opts, list):
            for o in opts:
                if re.search(pattern, str(o), re.I):
                    return o
            if opts:
                return opts[0]
    except Exception:
        pass
    return default


def builtin_flux_workflow(edit: bool, megapixels: float, aspect: float) -> dict[str, Any]:
    """Fallback FLUX.2 Klein graph built from ComfyUI core nodes, with model files auto-picked
    from what is installed. Used only when no workflow is found in /workflows."""
    info = COMFY.object_info()
    need = ["UNETLoader", "CLIPLoader", "VAELoader", "CLIPTextEncode", "KSampler", "VAEDecode", "SaveImage"] + (["LoadImage", "VAEEncode", "ReferenceLatent"] if edit else [])
    missing = [n for n in need if n not in info]
    latent_node = "EmptyFlux2LatentImage" if "EmptyFlux2LatentImage" in info else ("EmptySD3LatentImage" if "EmptySD3LatentImage" in info else "EmptyLatentImage")
    if missing:
        raise WorkflowError("ComfyUI is missing nodes for the built-in FLUX graph: " + ", ".join(missing))
    h = int(round(math.sqrt(megapixels * 1_000_000 / aspect) / 16) * 16)
    w = int(round(h * aspect / 16) * 16)
    g: dict[str, Any] = {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": _pick(info, "UNETLoader", "unet_name", r"flux.?3|klein|flux", "flux-2-klein-9b-fp8.safetensors"), "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": _pick(info, "CLIPLoader", "clip_name", r"qwen", "qwen_3_8b_fp8mixed.safetensors"), "type": _pick(info, "CLIPLoader", "type", r"flux3|flux2", "flux2")}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": _pick(info, "VAELoader", "vae_name", r"flux2|flux", "flux2-vae.safetensors")}},
        "4": {"class_type": "CLIPTextEncode", "inputs": {"text": "{{PROMPT}}", "clip": ["2", 0]}, "_meta": {"title": "Positive Prompt"}},
        "5": {"class_type": "CLIPTextEncode", "inputs": {"text": "", "clip": ["2", 0]}, "_meta": {"title": "Negative Prompt"}},
        "6": {"class_type": latent_node, "inputs": {"width": w, "height": h, "batch_size": 1}},
        "9": {"class_type": "KSampler", "inputs": {"seed": 0, "steps": 8, "cfg": 1.0, "sampler_name": "euler", "scheduler": "simple", "denoise": 1.0,
                                                    "model": ["1", 0], "positive": ["4", 0], "negative": ["5", 0], "latent_image": ["6", 0]}},
        "10": {"class_type": "VAEDecode", "inputs": {"samples": ["9", 0], "vae": ["3", 0]}},
        "11": {"class_type": "SaveImage", "inputs": {"filename_prefix": "qualia/sheet", "images": ["10", 0]}},
    }
    if edit:
        g["20"] = {"class_type": "LoadImage", "inputs": {"image": "{{IMAGE_1}}"}}
        g["21"] = {"class_type": "VAEEncode", "inputs": {"pixels": ["20", 0], "vae": ["3", 0]}}
        g["22"] = {"class_type": "ReferenceLatent", "inputs": {"conditioning": ["4", 0], "latent": ["21", 0]}}
        g["9"]["inputs"]["positive"] = ["22", 0]
    return g


def get_flux_workflow(edit: bool, megapixels: float, aspect: float) -> tuple[dict[str, Any], str]:
    kind = "edit" if edit else "t2i"
    f = find_workflow(kind) or (find_workflow("edit") if not edit else None)
    if f:
        return load_workflow_file(f), f"workflows/{f.name}"
    return builtin_flux_workflow(edit, megapixels, aspect), "built-in FLUX.2 Klein graph"


def get_trellis_workflow() -> tuple[dict[str, Any], str]:
    f = find_workflow("trellis")
    if f:
        return load_workflow_file(f), f"workflows/{f.name}"
    name = str(CFG.get("trellis_workflow") or "")
    if name:
        d = fetch_comfy_workflow(name)
        if d:
            (WORKFLOWS / f"{name}.json").write_text(json.dumps(d, indent=1), encoding="utf-8")
            return d, f"ComfyUI workflow '{name}'"
    raise WorkflowError(
        f"Trellis workflow '{name}' not found. In ComfyUI open your Trellis workflow, choose Workflow -> Export (API), "
        "and drop the saved file onto the dashboard (or into the /workflows folder)."
    )


def contact_sheet(images: list[np.ndarray]) -> np.ndarray:
    """Composite several references side by side on grey (for workflows with one image input)."""
    hmax = min(1536, max(i.shape[0] for i in images))
    tiles = []
    for im in images:
        s = hmax / im.shape[0]
        tiles.append(cv2.resize(im, (max(8, int(im.shape[1] * s)), hmax), interpolation=cv2.INTER_AREA))
    gap = np.full((hmax, 24, 3), 128, np.uint8)
    row: list[np.ndarray] = []
    for i, t in enumerate(tiles):
        if i:
            row.append(gap)
        row.append(t)
    return np.concatenate(row, axis=1)


# ─────────────────────────────────────────────────────────────────────────────
# 4. OpenCV slicer + per-cell validation
# ─────────────────────────────────────────────────────────────────────────────

def foreground_mask(cell: np.ndarray, tol: float = 14.0) -> np.ndarray:
    """Pixels that differ from the cell's own background colour (sampled from its border).
    Background is flood-grown from the border so grey areas enclosed by a garment survive as holes
    only when they really are background-coloured and connected through an opening."""
    h, w = cell.shape[:2]
    lab = cv2.cvtColor(cell, cv2.COLOR_BGR2LAB).astype(np.float32)
    b = max(2, min(h, w) // 40)
    border = np.concatenate([lab[:b].reshape(-1, 3), lab[-b:].reshape(-1, 3), lab[:, :b].reshape(-1, 3), lab[:, -b:].reshape(-1, 3)])
    bg = np.median(border, axis=0)
    dist = np.linalg.norm(lab - bg, axis=2)
    similar = (dist < tol).astype(np.uint8)
    # flood from the border through background-like pixels
    num, labels = cv2.connectedComponents(similar, connectivity=4)
    edge = np.unique(np.concatenate([labels[0], labels[-1], labels[:, 0], labels[:, -1]]))
    bgmask = np.isin(labels, edge[edge > 0])
    # enclosed background-coloured regions (keyholes) also count as background when reasonably large
    enclosed = (similar > 0) & ~bgmask
    n2, l2, st2, _ = cv2.connectedComponentsWithStats(enclosed.astype(np.uint8), connectivity=4)
    big = np.zeros(n2, bool)
    big[1:] = st2[1:, 4] >= max(40, h * w * 0.0015)
    bgmask |= big[l2]
    fg = (~bgmask).astype(np.uint8) * 255
    fg = cv2.morphologyEx(fg, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    n3, l3, st3, _ = cv2.connectedComponentsWithStats(fg, connectivity=8)
    if n3 > 1:
        keep = np.zeros(n3, bool)
        keep[1:] = st3[1:, 4] >= max(25, st3[1:, 4].max() * 0.01)
        fg = keep[l3].astype(np.uint8) * 255
    return fg


def validate_mask(fg: np.ndarray) -> tuple[bool, str, dict[str, float]]:
    h, w = fg.shape
    cov = float((fg > 0).mean())
    edge = np.concatenate([fg[0], fg[-1], fg[:, 0], fg[:, -1]])
    touch = float((edge > 0).mean())
    m = {"coverage": round(cov, 4), "edge_touch": round(touch, 4)}
    if cov < 0.012:
        return False, "empty cell (nothing was drawn)", m
    if cov > 0.9:
        return False, "cell is filled edge to edge (no grey background)", m
    if touch > 0.22:
        return False, "piece bleeds over the cell border (merged with a neighbour)", m
    return True, "ok", m


def cut_piece(cell: np.ndarray, fg: np.ndarray, pad: int = 6) -> np.ndarray:
    ys, xs = np.nonzero(fg)
    x0, x1, y0, y1 = max(0, xs.min() - pad), min(cell.shape[1], xs.max() + pad + 1), max(0, ys.min() - pad), min(cell.shape[0], ys.max() + pad + 1)
    rgba = cv2.cvtColor(cell[y0:y1, x0:x1], cv2.COLOR_BGR2BGRA)
    alpha = fg[y0:y1, x0:x1]
    rgba[:, :, 3] = cv2.GaussianBlur(alpha, (3, 3), 0) if alpha.size > 9 else alpha
    return rgba


def box_px(box: list[int], w: int, h: int, grow: int = 12) -> tuple[int, int, int, int]:
    x1, y1, x2, y2 = box
    return (max(0, int((x1 - grow) * w / 1000)), max(0, int((y1 - grow) * h / 1000)), min(w, int((x2 + grow) * w / 1000)), min(h, int((y2 + grow) * h / 1000)))


def slice_grid(sheet: np.ndarray, boxes: dict[str, list[int]]) -> dict[str, dict[str, Any]]:
    """Cut every slot box out of a kit sheet, strip its background, validate it."""
    h, w = sheet.shape[:2]
    out: dict[str, dict[str, Any]] = {}
    for slot, box in boxes.items():
        x0, y0, x1, y1 = box_px(box, w, h)
        cell = sheet[y0:y1, x0:x1]
        if cell.size == 0:
            out[slot] = {"ok": False, "reason": "box outside the sheet", "metrics": {}}
            continue
        fg = foreground_mask(cell)
        ok, reason, metrics = validate_mask(fg)
        out[slot] = {"ok": ok, "reason": reason, "metrics": metrics, "rgba": cut_piece(cell, fg) if ok else None}
    return out


def slice_free(sheet: np.ndarray, boxes: dict[str, list[int]]) -> dict[str, dict[str, Any]]:
    """Layout-free fallback: find every isolated piece by contour and give each slot the
    largest piece whose centre is nearest to that slot's box (used when a sheet ignores the grid)."""
    h, w = sheet.shape[:2]
    fg = foreground_mask(sheet)
    merged = cv2.dilate(fg, np.ones((max(3, w // 160),) * 2, np.uint8))
    n, labels, stats, cents = cv2.connectedComponentsWithStats(merged, connectivity=8)
    comps = [(i, stats[i], cents[i]) for i in range(1, n) if stats[i, 4] > w * h * 0.002]
    out: dict[str, dict[str, Any]] = {s: {"ok": False, "reason": "no piece found near this grid position", "metrics": {}} for s in boxes}
    taken: set[int] = set()
    order = sorted(boxes.items(), key=lambda kv: (kv[1][1], kv[1][0]))
    for slot, box in order:
        cx, cy = (box[0] + box[2]) / 2000 * w, (box[1] + box[3]) / 2000 * h
        best, bd = None, 1e18
        for i, st, c in comps:
            if i in taken:
                continue
            d = math.hypot(c[0] - cx, c[1] - cy)
            if d < bd and d < 0.3 * max(w, h):
                best, bd = (i, st), d
        if best is None:
            continue
        i, st = best
        taken.add(i)
        x0, y0, ww, hh = int(st[0]), int(st[1]), int(st[2]), int(st[3])
        cell = sheet[y0:y0 + hh, x0:x0 + ww]
        m = ((labels[y0:y0 + hh, x0:x0 + ww] == i) & (fg[y0:y0 + hh, x0:x0 + ww] > 0)).astype(np.uint8) * 255
        if m.any():
            out[slot] = {"ok": True, "reason": "ok (free layout)", "metrics": {"coverage": round(float((m > 0).mean()), 4)}, "rgba": cut_piece(cell, m)}
    return out


def looks_like_sheet(bgr: np.ndarray) -> bool:
    """A kit sheet has a flat uniform border (grey or white studio background)."""
    h, w = bgr.shape[:2]
    b = max(3, min(h, w) // 50)
    border = np.concatenate([bgr[:b].reshape(-1, 3), bgr[-b:].reshape(-1, 3), bgr[:, :b].reshape(-1, 3), bgr[:, -b:].reshape(-1, 3)]).astype(np.float32)
    return float(border.std(axis=0).mean()) < 14.0


def subject_mask(bgr: np.ndarray) -> np.ndarray:
    """Foreground subject of a photo: rembg when available, GrabCut otherwise."""
    sess = _rembg_session("general")
    if sess is not None:
        try:
            from PIL import Image
            m = np.array(_REMBG["module"].remove(Image.fromarray(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)), session=sess, only_mask=True))
            return (m > 127).astype(np.uint8) * 255
        except Exception:
            pass
    h, w = bgr.shape[:2]
    s = min(1.0, 640 / max(h, w))
    small = cv2.resize(bgr, (int(w * s), int(h * s)))
    mask = np.zeros(small.shape[:2], np.uint8)
    rect = (int(small.shape[1] * 0.06), int(small.shape[0] * 0.03), int(small.shape[1] * 0.88), int(small.shape[0] * 0.94))
    try:
        cv2.grabCut(small, mask, rect, np.zeros((1, 65), np.float64), np.zeros((1, 65), np.float64), 4, cv2.GC_INIT_WITH_RECT)
        m = np.where((mask == cv2.GC_FGD) | (mask == cv2.GC_PR_FGD), 255, 0).astype(np.uint8)
    except Exception:
        m = np.full(small.shape[:2], 255, np.uint8)
    return cv2.resize(m, (w, h), interpolation=cv2.INTER_NEAREST)


def slice_regions(stripped: np.ndarray, original: np.ndarray) -> dict[str, dict[str, Any]]:
    """Offline fallback for a character PHOTO when ComfyUI is not running: cut the clothed
    silhouette (skin already greyed out) into coarse body bands. Clearly labelled as coarse."""
    subj = subject_mask(original)
    grey = (np.abs(stripped.astype(np.int16) - 128).max(axis=2) <= 2)
    m = cv2.bitwise_and(subj, (~grey).astype(np.uint8) * 255)
    m = cv2.morphologyEx(m, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
    out: dict[str, dict[str, Any]] = {s: {"ok": False, "reason": "needs ComfyUI for a real 9-slot breakdown", "metrics": {}} for s in SLOTS}
    ys, xs = np.nonzero(m)
    if len(ys) < 200:
        return out
    y0, y1 = int(ys.min()), int(ys.max())
    hh = y1 - y0
    bands = {"Masks_Neck": (0.0, 0.16), "Outer_Top": (0.14, 0.52), "Outer_Bottom": (0.48, 0.9), "Footwear": (0.88, 1.0)}
    for slot, (a, b) in bands.items():
        ya, yb = y0 + int(hh * a), y0 + int(hh * b)
        band = np.zeros_like(m)
        band[ya:yb] = m[ya:yb]
        if (band > 0).sum() < 150:
            continue
        out[slot] = {"ok": True, "reason": "coarse body-band cut (offline fallback)", "metrics": {"coverage": round(float((band > 0).mean()), 4)}, "rgba": cut_piece(stripped, band)}
    return out


# ─────────────────────────────────────────────────────────────────────────────
# 5. Marvelous Designer SVG vectorizer
# ─────────────────────────────────────────────────────────────────────────────

def _thin(binary: np.ndarray) -> np.ndarray:
    """Zhang-Suen thinning (vectorised). Input/outputs 0/1 uint8."""
    img = binary.copy().astype(np.uint8)
    changed = True
    while changed:
        changed = False
        for step in (0, 1):
            p = np.pad(img, 1)
            p2, p3, p4, p5 = p[:-2, 1:-1], p[:-2, 2:], p[1:-1, 2:], p[2:, 2:]
            p6, p7, p8, p9 = p[2:, 1:-1], p[2:, :-2], p[1:-1, :-2], p[:-2, :-2]
            nb = p2 + p3 + p4 + p5 + p6 + p7 + p8 + p9
            seq = [p2, p3, p4, p5, p6, p7, p8, p9, p2]
            trans = sum(((seq[i] == 0) & (seq[i + 1] == 1)).astype(np.uint8) for i in range(8))
            cond = (img == 1) & (nb >= 2) & (nb <= 6) & (trans == 1)
            if step == 0:
                cond &= (p2 * p4 * p6 == 0) & (p4 * p6 * p8 == 0)
            else:
                cond &= (p2 * p4 * p8 == 0) & (p2 * p6 * p8 == 0)
            if cond.any():
                img[cond] = 0
                changed = True
    return img


def _trace_skeleton(skel: np.ndarray, min_len: int = 10) -> list[np.ndarray]:
    """Order skeleton pixels into open polylines (walk from endpoints, split at branches)."""
    pts = set(zip(*np.nonzero(skel)))
    nbrs = [(-1, -1), (-1, 0), (-1, 1), (0, -1), (0, 1), (1, -1), (1, 0), (1, 1)]

    def neighbours(p):
        return [(p[0] + dy, p[1] + dx) for dy, dx in nbrs if (p[0] + dy, p[1] + dx) in pts]

    lines: list[np.ndarray] = []
    visited: set = set()
    endpoints = [p for p in pts if len(neighbours(p)) == 1]
    for start in endpoints + list(pts):
        if start in visited:
            continue
        line = [start]
        visited.add(start)
        cur = start
        while True:
            nxt = [q for q in neighbours(cur) if q not in visited]
            if not nxt:
                break
            cur = nxt[0]
            visited.add(cur)
            line.append(cur)
        if len(line) >= min_len:
            lines.append(np.array([[x, y] for y, x in line], np.float32))
    return lines


def _bezier_closed(pts: np.ndarray, tension: float = 0.5) -> str:
    """Closed Catmull-Rom spline through pts, emitted as cubic Bezier path data."""
    n = len(pts)
    if n < 3:
        return ""
    d = [f"M {pts[0][0]:.2f} {pts[0][1]:.2f}"]
    for i in range(n):
        p0, p1, p2, p3 = pts[(i - 1) % n], pts[i], pts[(i + 1) % n], pts[(i + 2) % n]
        c1 = p1 + (p2 - p0) * tension / 3.0
        c2 = p2 - (p3 - p1) * tension / 3.0
        d.append(f"C {c1[0]:.2f} {c1[1]:.2f}, {c2[0]:.2f} {c2[1]:.2f}, {p2[0]:.2f} {p2[1]:.2f}")
    d.append("Z")
    return " ".join(d)


def _corner_aware_path(pts: np.ndarray) -> str:
    """Closed path: straight segments at sharp corners, smooth Bezier elsewhere."""
    n = len(pts)
    if n < 3:
        return ""
    sharp = []
    for i in range(n):
        a, b, c = pts[(i - 1) % n], pts[i], pts[(i + 1) % n]
        v1, v2 = a - b, c - b
        cosang = float(np.dot(v1, v2) / (np.linalg.norm(v1) * np.linalg.norm(v2) + 1e-9))
        sharp.append(cosang > -0.82)  # interior angle < ~145 degrees
    if all(sharp) or n < 6:
        return "M " + " L ".join(f"{p[0]:.2f} {p[1]:.2f}" for p in pts) + " Z"
    d = [f"M {pts[0][0]:.2f} {pts[0][1]:.2f}"]
    for i in range(n):
        p0, p1, p2, p3 = pts[(i - 1) % n], pts[i], pts[(i + 1) % n], pts[(i + 2) % n]
        if sharp[i] or sharp[(i + 1) % n]:
            d.append(f"L {p2[0]:.2f} {p2[1]:.2f}")
        else:
            c1 = p1 + (p2 - p0) / 6.0
            c2 = p2 - (p3 - p1) / 6.0
            d.append(f"C {c1[0]:.2f} {c1[1]:.2f}, {c2[0]:.2f} {c2[1]:.2f}, {p2[0]:.2f} {p2[1]:.2f}")
    d.append("Z")
    return " ".join(d)


def vectorize_pattern(bgr: np.ndarray, sheet_height_mm: float = 1500.0, crop_right_half: bool = False) -> dict[str, Any]:
    """Trace black-on-white pattern outlines into closed-spline SVG paths (units: millimetres).

    Every closed ink loop becomes one pattern piece (class 'cut', a closed path). Ink inside a
    piece that is not part of its outline (darts, pocket lines, fold lines) becomes open
    'internal' polylines, which Marvelous Designer imports as internal lines."""
    if crop_right_half:
        bgr = bgr[:, bgr.shape[1] // 2:]
    h0, w0 = bgr.shape[:2]
    scale = min(1.0, 1800 / max(h0, w0))
    img = cv2.resize(bgr, (int(w0 * scale), int(h0 * scale)), interpolation=cv2.INTER_AREA) if scale < 1 else bgr
    h, w = img.shape[:2]
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    t, _ = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    ink = (gray <= min(float(t), 170)).astype(np.uint8)
    ink = cv2.morphologyEx(ink, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
    mm = sheet_height_mm / h
    # outside = white connected to the image border; a piece = everything that is not outside
    num, labels = cv2.connectedComponents((ink == 0).astype(np.uint8), connectivity=4)
    edge = np.unique(np.concatenate([labels[0], labels[-1], labels[:, 0], labels[:, -1]]))
    outside = np.isin(labels, edge[edge > 0])
    solid = (~outside).astype(np.uint8)
    contours, _ = cv2.findContours(solid, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    pieces = []
    for c in sorted(contours, key=lambda c: (cv2.boundingRect(c)[1] // max(1, h // 6), cv2.boundingRect(c)[0])):
        area = cv2.contourArea(c)
        if area < w * h * 0.002:
            continue
        x, y, bw, bh = cv2.boundingRect(c)
        pm = np.zeros((h, w), np.uint8)
        cv2.drawContours(pm, [c], -1, 1, -1)
        enclosed = int(((pm > 0) & (ink == 0)).sum())
        if enclosed < area * 0.25:  # a filled blob or text, not an outlined panel
            continue
        # stroke width estimate -> move the cut line to the centre of the drawn stroke
        stroke = max(1.0, float(((pm > 0) & (ink > 0)).sum()) / max(1.0, cv2.arcLength(c, True)) * 0.5)
        centre = cv2.erode(pm, np.ones((max(1, int(round(stroke))) * 2 + 1,) * 2, np.uint8)) if stroke >= 1.5 else pm
        cc, _ = cv2.findContours(centre, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
        if cc:
            c = max(cc, key=cv2.contourArea)
        eps = max(0.8, 0.0025 * cv2.arcLength(c, True))
        poly = cv2.approxPolyDP(c, eps, True).reshape(-1, 2).astype(np.float32)
        if len(poly) < 3:
            continue
        # internal lines: ink inside the piece, away from the outline band
        band = cv2.dilate(cv2.morphologyEx(pm, cv2.MORPH_GRADIENT, np.ones((3, 3), np.uint8)), np.ones((int(stroke * 4) + 5,) * 2, np.uint8))
        inner = ((pm > 0) & (ink > 0) & (band == 0)).astype(np.uint8)
        internals: list[np.ndarray] = []
        if inner.sum() > 12:
            sub = inner[y:y + bh, x:x + bw]
            for line in _trace_skeleton(_thin(sub), min_len=max(8, int(min(bw, bh) * 0.04))):
                line[:, 0] += x
                line[:, 1] += y
                simp = cv2.approxPolyDP(line.reshape(-1, 1, 2), 1.2, False).reshape(-1, 2)
                if len(simp) >= 2:
                    internals.append(simp)
        pieces.append({"outline": poly, "internals": internals, "bbox": [x, y, bw, bh], "area_px": float(area)})

    def piece_svg(p: dict[str, Any], ox: float = 0.0, oy: float = 0.0) -> str:
        o = (p["outline"] - np.array([ox, oy], np.float32)) * mm
        parts = [f'<path class="cut" d="{_corner_aware_path(o)}" fill="none" stroke="#000000" stroke-width="0.5"/>']
        for ln in p["internals"]:
            q = (ln - np.array([ox, oy], np.float32)) * mm
            parts.append('<polyline class="internal" points="' + " ".join(f"{a:.2f},{b:.2f}" for a, b in q) + '" fill="none" stroke="#000000" stroke-width="0.35" stroke-dasharray="3 2"/>')
        return "\n    ".join(parts)

    def wrap(body: str, wmm: float, hmm: float) -> str:
        return (f'<?xml version="1.0" encoding="UTF-8"?>\n<svg xmlns="http://www.w3.org/2000/svg" width="{wmm:.2f}mm" height="{hmm:.2f}mm" '
                f'viewBox="0 0 {wmm:.2f} {hmm:.2f}">\n  <!-- QUALIA pattern export: units = mm; closed paths = pattern pieces; dashed = internal lines -->\n{body}\n</svg>\n')

    combined = wrap("\n".join(f'  <g id="piece_{i + 1:02d}">\n    {piece_svg(p)}\n  </g>' for i, p in enumerate(pieces)), w * mm, h * mm)
    singles = []
    for i, p in enumerate(pieces):
        x, y, bw, bh = p["bbox"]
        pad = 4
        singles.append(wrap(f'  <g id="piece_{i + 1:02d}">\n    {piece_svg(p, x - pad, y - pad)}\n  </g>', (bw + 2 * pad) * mm, (bh + 2 * pad) * mm))
    return {
        "combined": combined,
        "pieces": singles,
        "count": len(pieces),
        "internal_lines": sum(len(p["internals"]) for p in pieces),
        "mm_per_px": round(mm / scale, 4),
        "sizes_mm": [[round(p["bbox"][2] * mm, 1), round(p["bbox"][3] * mm, 1)] for p in pieces],
    }


# ─────────────────────────────────────────────────────────────────────────────
# 6. Local 3D fallback: textured relief mesh (.glb) from a transparent PNG
# ─────────────────────────────────────────────────────────────────────────────

def relief_glb(rgba: np.ndarray, height_m: float = 0.6, thickness: float = 0.08, grid: int = 96) -> bytes:
    """Build a closed, UV-mapped 'pillow' mesh from a cutout and embed the PNG as its texture.
    Used when ComfyUI / Trellis is not running, so the pipeline never dead-ends offline."""
    if rgba.ndim != 3 or rgba.shape[2] != 4:
        rgba = cv2.cvtColor(to_bgr(rgba), cv2.COLOR_BGR2BGRA)
    H, W = rgba.shape[:2]
    s = min(1.0, grid / max(H, W))
    gw, gh = max(8, int(W * s)), max(8, int(H * s))
    alpha = cv2.resize(rgba[:, :, 3], (gw, gh), interpolation=cv2.INTER_AREA)
    mask = (alpha > 100).astype(np.uint8)
    mask = np.pad(mask, 1)
    dist = cv2.distanceTransform(mask, cv2.DIST_L2, 5)
    dmax = float(dist.max()) or 1.0
    prof = np.sqrt(np.clip(1 - (1 - np.clip((dist - 1) / max(dmax - 1, 1e-6), 0, 1)) ** 2, 0, 1))
    ys, xs = np.nonzero(mask)
    idx = -np.ones(mask.shape, np.int64)
    idx[ys, xs] = np.arange(len(ys))
    n = len(ys)
    if n < 4:
        raise ValueError("cutout is empty")
    scale = height_m / gh
    px = (xs - 1 - gw / 2.0) * scale
    py = (gh - (ys - 1)) * scale
    pz = prof[ys, xs] * thickness * height_m
    front = np.stack([px, py, pz], 1)
    back = np.stack([px, py, -pz], 1)
    uv = np.stack([(xs - 1 + 0.5) / gw, (ys - 1 + 0.5) / gh], 1)
    a, b, c, d = idx[:-1, :-1], idx[:-1, 1:], idx[1:, 1:], idx[1:, :-1]
    ok = (a >= 0) & (b >= 0) & (c >= 0) & (d >= 0)
    a, b, c, d = a[ok], b[ok], c[ok], d[ok]
    tri_f = np.concatenate([np.stack([a, d, c], 1), np.stack([a, c, b], 1)])
    tri_b = np.concatenate([np.stack([a, c, d], 1), np.stack([a, b, c], 1)]) + n
    pos = np.concatenate([front, back]).astype(np.float32)
    uvs = np.concatenate([uv, uv]).astype(np.float32)
    tris = np.concatenate([tri_f, tri_b]).astype(np.uint32)
    nrm = np.zeros_like(pos)
    v0, v1, v2 = pos[tris[:, 0]], pos[tris[:, 1]], pos[tris[:, 2]]
    fn = np.cross(v1 - v0, v2 - v0)
    for k in range(3):
        np.add.at(nrm, tris[:, k], fn)
    nrm /= (np.linalg.norm(nrm, axis=1, keepdims=True) + 1e-12)
    tex = png_bytes(rgba)

    def pad4(bts: bytes, fill: bytes = b"\x00") -> bytes:
        return bts + fill * ((4 - len(bts) % 4) % 4)

    chunks = [pad4(tris.tobytes()), pad4(pos.tobytes()), pad4(nrm.astype(np.float32).tobytes()), pad4(uvs.tobytes()), pad4(tex)]
    offs = np.cumsum([0] + [len(c_) for c_ in chunks]).tolist()
    gltf = {
        "asset": {"version": "2.0", "generator": f"QUALIA Local Bridge {VERSION} (relief fallback)"},
        "scene": 0, "scenes": [{"nodes": [0]}], "nodes": [{"mesh": 0, "name": "qualia_relief"}],
        "meshes": [{"name": "qualia_relief", "primitives": [{"attributes": {"POSITION": 1, "NORMAL": 2, "TEXCOORD_0": 3}, "indices": 0, "material": 0}]}],
        "materials": [{"name": "qualia_cutout", "pbrMetallicRoughness": {"baseColorTexture": {"index": 0}, "metallicFactor": 0.0, "roughnessFactor": 0.75},
                       "alphaMode": "MASK", "alphaCutoff": 0.5, "doubleSided": True}],
        "textures": [{"source": 0, "sampler": 0}], "samplers": [{"magFilter": 9729, "minFilter": 9987, "wrapS": 33071, "wrapT": 33071}],
        "images": [{"bufferView": 4, "mimeType": "image/png"}],
        "buffers": [{"byteLength": offs[-1]}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": offs[0], "byteLength": tris.nbytes, "target": 34963},
            {"buffer": 0, "byteOffset": offs[1], "byteLength": pos.nbytes, "target": 34962},
            {"buffer": 0, "byteOffset": offs[2], "byteLength": nrm.nbytes, "target": 34962},
            {"buffer": 0, "byteOffset": offs[3], "byteLength": uvs.nbytes, "target": 34962},
            {"buffer": 0, "byteOffset": offs[4], "byteLength": len(tex)},
        ],
        "accessors": [
            {"bufferView": 0, "componentType": 5125, "count": int(tris.size), "type": "SCALAR"},
            {"bufferView": 1, "componentType": 5126, "count": int(len(pos)), "type": "VEC3", "min": pos.min(0).tolist(), "max": pos.max(0).tolist()},
            {"bufferView": 2, "componentType": 5126, "count": int(len(pos)), "type": "VEC3"},
            {"bufferView": 3, "componentType": 5126, "count": int(len(pos)), "type": "VEC2"},
        ],
    }
    js = pad4(json.dumps(gltf, separators=(",", ":")).encode(), b" ")
    binc = b"".join(chunks)
    return struct.pack("<4sII", b"glTF", 2, 12 + 8 + len(js) + 8 + len(binc)) + struct.pack("<I4s", len(js), b"JSON") + js + struct.pack("<I4s", len(binc), b"BIN\x00") + binc


# ─────────────────────────────────────────────────────────────────────────────
# 7. Blender helpers (find exe, FBX conversion, add-on install)
# ─────────────────────────────────────────────────────────────────────────────

def find_blender() -> Optional[str]:
    cand: list[str] = []
    if CFG.get("blender_exe"):
        cand.append(str(CFG["blender_exe"]))
    w = shutil.which("blender")
    if w:
        cand.append(w)
    if os.name == "nt":
        import glob
        for base in (os.environ.get("ProgramFiles", r"C:\Program Files"), os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")):
            cand += sorted(glob.glob(os.path.join(base, "Blender Foundation", "Blender*", "blender.exe")), reverse=True)
            cand += glob.glob(os.path.join(base, "Steam", "steamapps", "common", "Blender", "blender.exe"))
        cand += sorted(glob.glob(os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "Blender*", "blender.exe")), reverse=True)
    elif sys.platform == "darwin":
        cand.append("/Applications/Blender.app/Contents/MacOS/Blender")
    else:
        cand += ["/usr/bin/blender", "/snap/bin/blender", os.path.expanduser("~/blender/blender")]
    for c in cand:
        if c and os.path.exists(c):
            return c
    return None


def blender_version(exe: str) -> Optional[str]:
    try:
        out = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=60).stdout
        m = re.search(r"Blender\s+(\d+)\.(\d+)", out)
        return f"{m.group(1)}.{m.group(2)}" if m else None
    except Exception:
        return None


def blender_config_root() -> Path:
    if os.name == "nt":
        return Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming"))) / "Blender Foundation" / "Blender"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Blender"
    return Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))) / "blender"


def install_blender_addon(enable: bool = True) -> dict[str, Any]:
    """Copy the add-on into every Blender (4.2+) user add-ons folder and enable it."""
    rep: dict[str, Any] = {"installed": [], "enabled": [], "notes": []}
    if not ADDON_FILE.exists():
        rep["notes"].append(f"{ADDON_FILE.name} not found next to the bridge")
        return rep
    root = blender_config_root()
    versions: set[str] = set()
    if root.exists():
        for d in root.iterdir():
            m = re.match(r"^(\d+)\.(\d+)$", d.name)
            if d.is_dir() and m and (int(m.group(1)), int(m.group(2))) >= (4, 2):
                versions.add(d.name)
    exe = find_blender()
    ver = blender_version(exe) if exe else None
    if ver and tuple(int(x) for x in ver.split(".")) >= (4, 2):
        versions.add(ver)
    if not versions:
        rep["notes"].append("Blender 4.2+ was not found on this PC. Install Blender, then run START_QUALIA_STUDIO.bat again.")
        return rep
    autoload = (
        "# Written by the QUALIA Local Bridge: switches the QUALIA Twin Avatar Forge add-on on at start-up.\n"
        "import bpy\n\n\n"
        "def _enable():\n"
        "    try:\n"
        "        import addon_utils\n"
        "        if not addon_utils.check('qualia_twin_avatar_forge')[1]:\n"
        "            addon_utils.enable('qualia_twin_avatar_forge', default_set=True, persistent=True)\n"
        "    except Exception as e:\n"
        "        print('[QUALIA] add-on auto-enable failed:', e)\n"
        "    return None\n\n\n"
        "def register():\n"
        "    _enable()\n\n\n"
        "def unregister():\n"
        "    pass\n"
    )
    for v in sorted(versions):
        dst = root / v / "scripts" / "addons"
        try:
            dst.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ADDON_FILE, dst / ADDON_FILE.name)
            rep["installed"].append(str(dst / ADDON_FILE.name))
            pack = ROOT / "blender_assets" / "qualia_human.npz"
            if pack.exists():  # the AAA human body pack travels with the add-on
                tgt = dst / pack.name
                if not tgt.exists() or tgt.stat().st_size != pack.stat().st_size or tgt.stat().st_mtime < pack.stat().st_mtime:
                    shutil.copy2(pack, tgt)
                shutil.copy2(ROOT / "blender_assets" / "LICENSE_ASSETS.txt", dst / "qualia_human_LICENSE_ASSETS.txt")
            else:
                rep["notes"].append("blender_assets/qualia_human.npz is missing: Blender will use the basic procedural body")
            start = root / v / "scripts" / "startup"
            start.mkdir(parents=True, exist_ok=True)
            (start / "qualia_forge_autoload.py").write_text(autoload, encoding="utf-8")
            rep["enabled"].append(f"{v} (on next Blender start)")
        except Exception as e:
            rep["notes"].append(f"could not copy into {dst}: {e}")
    marker = DATA / ".venv" / f".qualia_addon_enabled_{ver}"
    if enable and exe and ver and not marker.exists():  # second path, run once: enable through blender.exe itself
        expr = ("import bpy\n"
                "try:\n    bpy.ops.preferences.addon_enable(module='qualia_twin_avatar_forge')\n    bpy.ops.wm.save_userpref()\n    print('QUALIA_ADDON_ENABLED')\n"
                "except Exception as e:\n    print('QUALIA_ADDON_ENABLE_FAILED', e)\n")
        try:
            out = subprocess.run([exe, "-b", "--python-expr", expr], capture_output=True, text=True, timeout=180)
            if "QUALIA_ADDON_ENABLED" in out.stdout:
                rep["enabled"].append(f"{ver} (saved in Blender preferences)")
                try:
                    marker.parent.mkdir(parents=True, exist_ok=True)
                    marker.write_text("ok")
                except Exception:
                    pass
        except Exception:
            pass  # the start-up script still switches it on
    rep["blender_exe"] = exe
    return rep


def glb_to_fbx_headless(glb: Path, fbx: Path) -> bool:
    exe = find_blender()
    if not exe:
        return False
    script = (
        "import bpy,sys\n"
        "bpy.ops.wm.read_factory_settings(use_empty=True)\n"
        f"bpy.ops.import_scene.gltf(filepath=r'{glb}')\n"
        f"bpy.ops.export_scene.fbx(filepath=r'{fbx}', path_mode='COPY', embed_textures=True, add_leaf_bones=False)\n"
    )
    try:
        subprocess.run([exe, "-b", "--python-expr", script], capture_output=True, text=True, timeout=300)
        return fbx.exists() and fbx.stat().st_size > 0
    except Exception:
        return False


# ─────────────────────────────────────────────────────────────────────────────
# 8. Jobs + live hub
# ─────────────────────────────────────────────────────────────────────────────

class Hub:
    """WebSocket hub for /api/v1/blender-live with an HTTP-poll mirror for clients without sockets."""

    def __init__(self) -> None:
        self.clients: dict[Any, dict[str, Any]] = {}
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.seq = 0
        self.backlog: list[dict[str, Any]] = []  # messages addressed to Blender (ring buffer)
        self.blender_state: dict[str, Any] = {}
        self.params: dict[str, Any] = {}  # last known slider values, replayed when Blender connects
        self.last_poll = 0.0
        self.delivered = 0  # highest seq a live Blender socket has received; later ones are replayed on connect
        self.lock = threading.Lock()

    def roles(self) -> dict[str, int]:
        out = {"blender": 0, "ui": 0}
        for meta in self.clients.values():
            out[meta.get("role", "ui")] = out.get(meta.get("role", "ui"), 0) + 1
        if time.time() - self.last_poll < 6:
            out["blender"] += 1
        return out

    def to_blender(self, msg: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            self.seq += 1
            msg = {**msg, "seq": self.seq, "t": time.time()}
            self.backlog.append(msg)
            del self.backlog[:-500]
            if msg.get("type") == "set_param":
                self.params[str(msg.get("name"))] = msg.get("value")
            elif msg.get("type") == "set_params" and isinstance(msg.get("values"), dict):
                self.params.update(msg["values"])
        if any(m.get("role") == "blender" for m in self.clients.values()):
            self.delivered = msg["seq"]
        self.broadcast(msg, role="blender")
        return msg

    def pending_for_blender(self) -> list[dict[str, Any]]:
        """Commands issued while Blender was closed (slider moves are covered by the params sync)."""
        with self.lock:
            out = [m for m in self.backlog if m["seq"] > self.delivered and m.get("type") not in ("set_param", "set_params")]
            self.delivered = self.seq
        return out[-80:]

    def broadcast(self, msg: dict[str, Any], role: Optional[str] = None) -> None:
        if self.loop is None:
            return
        data = json.dumps(msg)

        async def _send() -> None:
            for ws, meta in list(self.clients.items()):
                if role and meta.get("role") != role:
                    continue
                try:
                    await ws.send_text(data)
                except Exception:
                    self.clients.pop(ws, None)

        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self.loop:
            self.loop.create_task(_send())
        else:
            asyncio.run_coroutine_threadsafe(_send(), self.loop)

    def event(self, msg: dict[str, Any]) -> None:
        """Pipeline event for dashboards (and Blender when it is a wardrobe asset)."""
        self.broadcast(msg, role="ui")


HUB = Hub()


class BrokerLink:
    """Keeps this engine registered with the Coordinator & App Broker and forwards job events to its bus.
    Best effort: when the broker is not running, every call is a quiet no-op and the engine works as before."""

    SLUG = "factory"

    def __init__(self) -> None:
        self.url = ""
        self.port = ENGINE_PORT
        self.state = "off"
        self.last_error = ""
        self.outbox: "list[dict[str, Any]]" = []
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.thread: Optional[threading.Thread] = None

    def start(self, port: int) -> None:
        self.url = (os.environ.get("BROKER_URL") or str(CFG.get("broker_url") or "")).rstrip("/")
        self.port = port
        if not self.url or self.thread:
            return
        self.state = "connecting"
        self.thread = threading.Thread(target=self._loop, daemon=True, name="qualia-broker-link")
        self.thread.start()

    def _post(self, path: str, body: dict[str, Any], timeout: float = 2.0) -> dict[str, Any]:
        headers = {"Content-Type": "application/json"}
        tok = os.environ.get("BROKER_TOKEN", "")
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
        data = json.dumps(body, default=str).encode()
        if requests is not None:
            r = requests.post(self.url + path, data=data, headers=headers, timeout=timeout)
            r.raise_for_status()
            return r.json()
        import urllib.request
        req = urllib.request.Request(self.url + path, data=data, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (local broker URL from config)
            return json.loads(resp.read())

    def registration(self) -> dict[str, Any]:
        return {
            "slug": self.SLUG, "port": self.port, "name": "QUALIA Master Game Asset Factory", "version": VERSION, "pid": os.getpid(),
            "health_path": "/api/v1/ping",
            "capabilities": ["image-slicer", "trellis-3d", "marvelous-svg", "blender-live", "night-shift", "studio"],
        }

    def _loop(self) -> None:
        next_reg = 0.0
        while True:
            now = time.time()
            try:
                if now >= next_reg:
                    self._post("/api/v1/register", self.registration())
                    next_reg = now + 15
                    if self.state != "online":
                        self.state, self.last_error = "online", ""
                with self.lock:
                    batch, self.outbox = self.outbox, []
                for i, msg in enumerate(batch):
                    try:
                        self._post("/api/v1/publish", msg)
                    except Exception:
                        with self.lock:  # keep what was not sent, in order
                            self.outbox[:0] = batch[i:]
                        raise
            except Exception as e:
                self.state = "offline"
                self.last_error = f"{e.__class__.__name__}"
                next_reg = now + 5
            self.wake.wait(5 if self.state != "online" else 15)
            self.wake.clear()

    def publish(self, topic: str, data: Any) -> None:
        if not self.thread:
            return
        with self.lock:
            self.outbox.append({"topic": topic, "data": data, "origin": self.SLUG})
            del self.outbox[:-200]  # broker down for a long time: keep the newest 200
        self.wake.set()

    def summary(self) -> dict[str, Any]:
        return {"url": self.url or None, "state": self.state, "error": self.last_error, "queued": len(self.outbox)}


BROKER = BrokerLink()
JOBS: dict[str, dict[str, Any]] = {}
POOL = ThreadPoolExecutor(max_workers=2)


def new_job(kind: str, title: str = "") -> dict[str, Any]:
    jid = time.strftime("%Y%m%d_%H%M%S_") + uuid.uuid4().hex[:5]
    job = {"id": jid, "kind": kind, "title": title, "status": "queued", "progress": 0.0, "message": "queued", "log": [], "result": None, "error": None, "created": time.time()}
    JOBS[jid] = job
    if len(JOBS) > 200:
        for k in sorted(JOBS, key=lambda k: JOBS[k]["created"])[:50]:
            JOBS.pop(k, None)
    return job


def job_log(job: dict[str, Any], msg: str, progress: Optional[float] = None) -> None:
    job["message"] = msg
    job["log"].append(f"{time.strftime('%H:%M:%S')} {msg}")
    if progress is not None:
        job["progress"] = round(float(progress), 3)
    HUB.event({"type": "job", "id": job["id"], "kind": job["kind"], "status": job["status"], "progress": job["progress"], "message": msg})


def run_job(job: dict[str, Any], fn: Callable[[dict[str, Any]], dict[str, Any]]) -> None:
    def _run() -> None:
        job["status"] = "running"
        try:
            job["result"] = fn(job)
            job["status"] = "done"
            job_log(job, "done", 1.0)
        except Exception as e:
            job["status"] = "error"
            job["error"] = str(e)
            job["log"].append(traceback.format_exc(limit=3))
            job_log(job, f"error: {e}")
        try:
            (JOBS_DIR / f"{job['id']}.json").write_text(json.dumps({k: v for k, v in job.items()}, indent=1, default=str), encoding="utf-8")
        except Exception:
            pass
        BROKER.publish(f"factory.job.{job['status']}", {"job_id": job["id"], "kind": job.get("kind"), "title": job.get("title"),
                                                         "error": job.get("error")})

    POOL.submit(_run)


# ─────────────────────────────────────────────────────────────────────────────
# 9. Pipelines
# ─────────────────────────────────────────────────────────────────────────────

def _comfy_sheet(job: dict[str, Any], ref_names: list[str], prompt: str, aspect: float, seed: int, tag: str, p0: float, p1: float) -> np.ndarray:
    wf, src = get_flux_workflow(bool(ref_names), float(CFG["sheet_megapixels"]), aspect)
    loaders = _count_loaders(wf)
    h = int(round(math.sqrt(float(CFG["sheet_megapixels"]) * 1_000_000 / aspect) / 16) * 16)
    w = int(round(h * aspect / 16) * 16)
    patched = patch_workflow(wf, text=prompt, images=ref_names[: max(1, len(loaders))] if ref_names else None, seed=seed, width=w, height=h, prefix=f"qualia/{job['id']}_{tag}")
    job_log(job, f"ComfyUI: queued {tag} ({src}, upsampler forced OFF, {w}x{h})", p0)
    files = COMFY.run(patched, lambda t: job.__setitem__("progress", round(min(p1, p0 + (p1 - p0) * (1 - math.exp(-t / 60.0))), 3)))
    imgs = [f for f in files if f["filename"].lower().endswith(IMAGE_EXT)]
    if not imgs:
        raise ComfyError("ComfyUI finished but returned no image")
    return to_bgr(imread_bytes(COMFY.fetch(imgs[-1])))


def run_image_slicer(job: dict[str, Any], images: list[bytes], names: list[str], *, style: str = "extract", dual: bool = False, pattern: bool = False,
                     strip: bool = True, use_comfy: str = "auto", direction: str = "", seed: Optional[int] = None, design: str = "") -> dict[str, Any]:
    seed = int(seed) if seed is not None else random.randint(1, 2**31 - 1)
    design_id = snake(design or (Path(names[0]).stem if names else "design")) + "_" + job["id"][-5:]
    out_dir = SLICES / design_id
    out_dir.mkdir(parents=True, exist_ok=True)
    refs = [to_bgr(imread_bytes(b)) for b in images]
    result: dict[str, Any] = {"job_id": job["id"], "design_id": design_id, "style": style, "dual_reality": dual, "seed": seed, "dir": str(out_dir),
                              "slots": {}, "stripped_refs": [], "strip_stats": [], "notes": []}
    # 1) skin / face / hair -> #808080 before anything reaches the model
    stripped: list[np.ndarray] = []
    for i, r in enumerate(refs):
        if strip:
            s, st = strip_skin(r)
            result["strip_stats"].append(st)
            job_log(job, f"reference {i + 1}: skin/face/hair -> #808080 ({st['stripped_pct']}% of pixels, {st['method']})", 0.05 + 0.05 * i)
        else:
            s = r
        stripped.append(s)
        result["stripped_refs"].append(asset_url(write_png(out_dir / f"ref_{i + 1}_stripped.png", s)))

    comfy_on = COMFY.alive() if use_comfy != "off" else False
    if use_comfy == "on" and not comfy_on:
        raise ComfyError(f"ComfyUI is not reachable at {COMFY.url}. Start ComfyUI and try again.")
    boxes_full = {s: GRID9[s] for s in SLOTS}
    cells: dict[str, dict[str, Any]] = {}
    cells_anime: dict[str, dict[str, Any]] = {}
    ref_names: list[str] = []

    if comfy_on:
        try:
            wf_probe, _ = get_flux_workflow(True, float(CFG["sheet_megapixels"]), 1.0)
            n_loaders = max(1, len(_count_loaders(wf_probe)))
            send = stripped if len(stripped) <= n_loaders else [contact_sheet(stripped)]
            ref_names = [COMFY.upload(png_bytes(im), f"qualia_{job['id']}_ref{i + 1}.png") for i, im in enumerate(send)]
            prompt = build_sheet_prompt(style, dual, len(send), direction)
            result["prompt"] = prompt
            sheet = _comfy_sheet(job, ref_names, prompt, 2.0 if dual else 1.0, seed, "sheet", 0.15, 0.6)
            result["sheet"] = asset_url(write_png(out_dir / "sheet.png", sheet))
            result["mode"] = "comfy_grid"
            if dual:
                cells_anime = slice_grid(sheet, {s: half_box(GRID9[s], 0) for s in SLOTS})
                cells = slice_grid(sheet, {s: half_box(GRID9[s], 1) for s in SLOTS})
            else:
                cells = slice_grid(sheet, boxes_full)
            bad = [s for s in SLOTS if not cells[s]["ok"]]
            if len(bad) >= 5:  # the model ignored the grid: fall back to layout-free contour slicing
                free = slice_free(sheet[:, sheet.shape[1] // 2:] if dual else sheet, boxes_full)
                if sum(v["ok"] for v in free.values()) > len(SLOTS) - len(bad):
                    cells = free
                    result["notes"].append("sheet did not follow the grid; pieces were matched by position instead")
            # 2) retry ONLY the cells that failed validation
            retries = int(CFG["cell_retries"])
            for slot in [s for s in SLOTS if not cells[s]["ok"]]:
                for attempt in range(1, retries + 1):
                    job_log(job, f"{slot}: {cells[slot]['reason']} -> retrying this cell only ({attempt}/{retries})", 0.6 + 0.3 * SLOTS.index(slot) / len(SLOTS))
                    try:
                        img = _comfy_sheet(job, ref_names, build_cell_prompt(style, slot, direction), 1.0, seed + 101 * attempt + SLOTS.index(slot), f"{slot}_retry{attempt}", job["progress"], min(0.95, job["progress"] + 0.03))
                    except (ComfyError, WorkflowError) as e:
                        cells[slot]["reason"] = f"retry failed: {e}"
                        break
                    write_png(out_dir / f"{slot}_retry{attempt}_sheet.png", img)
                    one = slice_grid(img, {slot: [20, 20, 980, 980]})[slot]
                    one["retries"] = attempt
                    if one["ok"]:
                        cells[slot] = one
                        break
                    cells[slot] = {**one, "retries": attempt}
        except (ComfyError, WorkflowError) as e:
            if use_comfy == "on":
                raise
            result["notes"].append(f"ComfyUI step skipped: {e}")
            comfy_on = False
            cells = {}

    if not cells:  # no ComfyUI: slice what was dropped
        base = stripped[0]
        if looks_like_sheet(refs[0]):
            cells = slice_grid(refs[0], boxes_full)
            if sum(v["ok"] for v in cells.values()) < 5:
                free = slice_free(refs[0], boxes_full)
                if sum(v["ok"] for v in free.values()) >= sum(v["ok"] for v in cells.values()):
                    cells = free
            result["mode"] = "direct_sheet"
            job_log(job, "ComfyUI offline -> slicing the dropped kit sheet directly", 0.5)
        else:
            cells = slice_regions(base, refs[0])
            result["mode"] = "regions_fallback"
            result["notes"].append("ComfyUI is not running, so this photo was cut into coarse body bands. Start ComfyUI for the full 9-slot breakdown.")
            job_log(job, "ComfyUI offline -> coarse body-band cut of the photo", 0.5)

    for slot in SLOTS:
        c = cells.get(slot) or {"ok": False, "reason": "not produced", "metrics": {}}
        entry: dict[str, Any] = {"status": "ok" if c["ok"] else "failed", "reason": c["reason"], "metrics": c.get("metrics", {}), "retries": c.get("retries", 0)}
        if c["ok"]:
            p = write_png(out_dir / f"{slot}.png", c["rgba"])
            entry.update({"png": asset_url(p), "path": str(p)})
        a = cells_anime.get(slot)
        if a and a["ok"]:
            pa = write_png(out_dir / f"{slot}_anime.png", a["rgba"])
            entry.update({"anime_png": asset_url(pa), "anime_path": str(pa)})
        result["slots"][slot] = entry
    result["ok_count"] = sum(1 for s in result["slots"].values() if s["status"] == "ok")

    # 3) optional Marvelous Designer pattern sheet -> SVG
    if pattern and comfy_on and ref_names:
        try:
            psheet = _comfy_sheet(job, ref_names, build_pattern_prompt(style), 1.0, seed + 7, "pattern", 0.9, 0.97)
            pp = write_png(out_dir / "pattern_sheet.png", psheet)
            result["pattern_sheet"] = asset_url(pp)
            result["pattern"] = save_pattern_svgs(psheet, design_id)
        except (ComfyError, WorkflowError) as e:
            result["notes"].append(f"pattern sheet skipped: {e}")
    elif pattern:
        result["notes"].append("pattern sheet needs ComfyUI; drop an existing black-on-white pattern image on 'Vectorize Pattern' instead")
    (out_dir / "manifest.json").write_text(json.dumps(result, indent=1), encoding="utf-8")
    return result


def save_pattern_svgs(bgr: np.ndarray, design_id: str, crop_right_half: bool = False, sheet_height_mm: Optional[float] = None) -> dict[str, Any]:
    v = vectorize_pattern(bgr, float(sheet_height_mm or CFG["pattern_sheet_height_mm"]), crop_right_half)
    d = PATTERNS / design_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "pattern_all.svg").write_text(v["combined"], encoding="utf-8")
    files = [asset_url(d / "pattern_all.svg")]
    for i, s in enumerate(v["pieces"]):
        p = d / f"piece_{i + 1:02d}.svg"
        p.write_text(s, encoding="utf-8")
        files.append(asset_url(p))
    return {"dir": str(d), "files": files, "pieces": v["count"], "internal_lines": v["internal_lines"], "mm_per_px": v["mm_per_px"], "sizes_mm": v["sizes_mm"]}


def _forge_module():
    try:
        import qualia_forge_pipeline as fp
        return fp
    except Exception:
        return None


def run_trellis(job: dict[str, Any], items: list[dict[str, Any]], design_id: str = "", allow_fallback: Optional[bool] = None, want_fbx: bool = True,
                quality: Optional[str] = None, forge: Optional[bool] = None) -> dict[str, Any]:
    """items: [{slot, path}] transparent PNGs. Produces /assets/3d_wardrobe/{slot}/{design}_{slot}.glb (+ .fbx).
    With the Mesh Forge available the Trellis input is cleaned first and the result is post-processed (caps and inserts
    removed, thin shell, watertight ZBrush copy); the untouched Trellis mesh is kept as *_trellis_raw.glb."""
    allow_fallback = CFG["allow_3d_fallback"] if allow_fallback is None else allow_fallback
    quality = quality or str(CFG.get("trellis_quality") or "high")
    fp = _forge_module()
    forge = (fp is not None) if forge is None else (forge and fp is not None)
    comfy_on = COMFY.alive()
    wf: Optional[dict[str, Any]] = None
    wf_src = ""
    wf_err = ""
    if comfy_on:
        try:
            wf, wf_src = get_trellis_workflow()
            if fp is not None:
                try:
                    info = COMFY.object_info()
                except Exception:
                    info = {}
                wf, changes = fp.tune_workflow(wf, quality, info)
                if changes:
                    job_log(job, f"Trellis {quality} profile: " + "; ".join(changes[:6]))
        except (WorkflowError, Exception) as e:
            wf_err = str(e)
    else:
        wf_err = f"ComfyUI is not reachable at {COMFY.url}"
    res: dict[str, Any] = {"job_id": job["id"], "design_id": design_id, "engine": wf_src or "local relief fallback", "items": [], "notes": [wf_err] if wf_err else []}
    for i, it in enumerate(items):
        slot = it["slot"]
        src = Path(it["path"])
        name = f"{design_id or snake(src.stem)}_{slot}".strip("_")
        out_glb = WARDROBE / slot / f"{name}.glb"
        entry: dict[str, Any] = {"slot": slot, "source": asset_url(src), "engine": None}
        p0 = i / max(1, len(items))
        try:
            data = src.read_bytes()
            glb: Optional[bytes] = None
            if wf is not None:
                try:
                    send = png_bytes(fp.prep_rgba(imread_bytes(data))) if fp is not None else data
                    up = COMFY.upload(send, f"qualia_{name}.png")
                    patched = patch_workflow(wf, images=[up], seed=random.randint(1, 2**31 - 1), prefix=f"qualia/{name}")
                    job_log(job, f"{slot}: queued in Trellis ({wf_src})", p0)
                    files = COMFY.run(patched, lambda t, p0=p0: job.__setitem__("progress", round(min(p0 + 0.9 / len(items), p0 + (0.9 / len(items)) * (1 - math.exp(-t / 90.0))), 3)))
                    meshes = [f for f in files if f["filename"].lower().endswith(MESH_EXT)]
                    pick = next((f for f in meshes if f["filename"].lower().endswith(".glb")), meshes[0] if meshes else None)
                    if pick is None:
                        raise ComfyError("Trellis finished but returned no mesh file")
                    blob = COMFY.fetch(pick)
                    ext = Path(pick["filename"]).suffix.lower()
                    if ext == ".glb":
                        glb = blob
                    else:
                        (WARDROBE / slot / f"{name}{ext}").write_bytes(blob)
                        entry[ext.strip(".")] = asset_url(WARDROBE / slot / f"{name}{ext}")
                    entry["engine"] = "trellis"
                except (ComfyError, WorkflowError) as e:
                    entry["trellis_error"] = str(e)
                    job_log(job, f"{slot}: Trellis failed ({e})", p0)
            if glb is None and entry.get("engine") != "trellis":
                if not allow_fallback:
                    raise ComfyError(entry.get("trellis_error") or wf_err or "Trellis unavailable")
                rgba = imread_bytes(data)
                glb = relief_glb(rgba, SLOT_SIZE_M.get(slot, 0.5))
                entry["engine"] = "relief_fallback"
                job_log(job, f"{slot}: built local relief mesh (Trellis unavailable)", p0)
            if glb is not None:
                out_glb.write_bytes(glb)
                entry.update({"glb": asset_url(out_glb), "glb_path": str(out_glb)})
                if forge and entry.get("engine") == "trellis":
                    raw = out_glb.with_name(f"{name}_trellis_raw.glb")
                    shutil.copyfile(out_glb, raw)
                    post = fp.postprocess_trellis_piece(sys.modules[__name__], raw, imread_bytes(data), slot, lambda m: job_log(job, f"{slot}: {m}"))
                    if post:
                        shutil.copyfile(post["shell_glb"], out_glb)
                        entry["trellis_raw"] = asset_url(raw)
                        entry["forge"] = {k: (asset_url(Path(v)) if isinstance(v, str) else v) for k, v in post.items()}
                        job_log(job, f"{slot}: cleaned ({post['caps_removed_faces']} cap faces opened, {post['openings']} openings, thin shell)")
                if want_fbx:
                    fbx = out_glb.with_suffix(".fbx")
                    if glb_to_fbx_headless(out_glb, fbx):
                        entry.update({"fbx": asset_url(fbx), "fbx_path": str(fbx)})
                    else:
                        HUB.to_blender({"type": "convert_fbx", "glb_path": str(out_glb), "fbx_path": str(fbx)})
                        entry["fbx_note"] = "FBX is written by Blender as soon as the add-on is connected"
                # tell Blender right away so the piece shows up in its wardrobe panel
                HUB.to_blender({"type": "wardrobe_asset", "slot": slot, "name": name, "glb_path": str(out_glb), "engine": entry["engine"]})
                HUB.event({"type": "wardrobe_asset", "slot": slot, "name": name, "glb": entry["glb"], "engine": entry["engine"]})
            entry["status"] = "ok"
        except Exception as e:
            entry.update({"status": "failed", "reason": str(e)})
        res["items"].append(entry)
    res["ok_count"] = sum(1 for e in res["items"] if e["status"] == "ok")
    return res


def list_wardrobe() -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for s in SLOTS:
        items = []
        for g in sorted((WARDROBE / s).glob("*.glb"), key=lambda p: -p.stat().st_mtime)[:60]:
            items.append({"name": g.stem, "glb": asset_url(g), "glb_path": str(g), "fbx": asset_url(g.with_suffix(".fbx")) if g.with_suffix(".fbx").exists() else None})
        out[s] = items
    return out


# ─────────────────────────────────────────────────────────────────────────────
# 10. Night Shift: unattended overnight design batch (resumable)
# ─────────────────────────────────────────────────────────────────────────────

class NightShift:
    def __init__(self) -> None:
        self.queue_file = NIGHT_DIR / "queue.json"
        self.state: dict[str, Any] = {"running": False, "items": [], "done": 0, "failed": 0, "message": "idle", "started": None}
        self.stop_flag = threading.Event()
        self.thread: Optional[threading.Thread] = None
        if self.queue_file.exists():
            try:
                self.state.update(json.loads(self.queue_file.read_text(encoding="utf-8")))
                self.state["running"] = False
            except Exception:
                pass

    def save(self) -> None:
        self.queue_file.write_text(json.dumps(self.state, indent=1), encoding="utf-8")

    def plan(self, refs_dir: Path, styles: list[str], per_ref: int, mashups: int, dual: bool, do_3d: bool, pattern: bool, direction: str, max_designs: int) -> int:
        refs = sorted([p for p in refs_dir.iterdir() if p.suffix.lower() in IMAGE_EXT]) if refs_dir.exists() else []
        items: list[dict[str, Any]] = []
        rnd = random.Random()
        for r in refs:
            for st in styles:
                for k in range(per_ref):
                    items.append({"refs": [str(r)], "style": st, "seed": rnd.randint(1, 2**31 - 1), "state": "queued"})
        for _ in range(mashups if len(refs) >= 2 else 0):
            pick = rnd.sample(refs, min(len(refs), rnd.choice([2, 2, 3])))
            items.append({"refs": [str(p) for p in pick], "style": rnd.choice(styles), "seed": rnd.randint(1, 2**31 - 1), "state": "queued"})
        rnd.shuffle(items)
        items = items[:max_designs]
        keep = [i for i in self.state.get("items", []) if i.get("state") == "queued"]
        self.state.update({"items": keep + items, "dual": dual, "do_3d": do_3d, "pattern": pattern, "direction": direction, "refs_dir": str(refs_dir)})
        self.save()
        return len(items)

    def start(self) -> None:
        if self.thread and self.thread.is_alive():
            return
        self.stop_flag.clear()
        self.state.update({"running": True, "started": time.time(), "message": "starting"})
        self.thread = threading.Thread(target=self._loop, daemon=True, name="night-shift")
        self.thread.start()

    def stop(self) -> None:
        self.stop_flag.set()
        self.state["message"] = "stopping after the current design"

    def _loop(self) -> None:
        day = DESIGNS / time.strftime("%Y-%m-%d")
        day.mkdir(parents=True, exist_ok=True)
        try:
            while not self.stop_flag.is_set():
                item = next((i for i in self.state["items"] if i.get("state") == "queued"), None)
                if item is None:
                    self.state["message"] = "queue finished"
                    break
                if not COMFY.alive():
                    self.state["message"] = f"waiting for ComfyUI at {COMFY.url} (retrying every 30 s)"
                    HUB.event({"type": "night_shift", **self.summary()})
                    if self.stop_flag.wait(30):
                        break
                    continue
                item["state"] = "running"
                self.state["message"] = f"designing: {Path(item['refs'][0]).stem} / {item['style']}"
                HUB.event({"type": "night_shift", **self.summary()})
                job = new_job("night-shift", self.state["message"])
                job["status"] = "running"
                try:
                    blobs = [Path(p).read_bytes() for p in item["refs"]]
                    res = run_image_slicer(job, blobs, [Path(p).name for p in item["refs"]], style=item["style"], dual=bool(self.state.get("dual")),
                                           pattern=bool(self.state.get("pattern")), use_comfy="on", direction=str(self.state.get("direction", "")), seed=item["seed"],
                                           design=f"{Path(item['refs'][0]).stem}_{item['style']}")
                    if self.state.get("do_3d") and res["ok_count"]:
                        t = run_trellis(job, [{"slot": s, "path": v["path"]} for s, v in res["slots"].items() if v["status"] == "ok"], res["design_id"])
                        res["trellis"] = t
                    item.update({"state": "done", "design_id": res["design_id"], "ok_slots": res["ok_count"], "sheet": res.get("sheet")})
                    (day / f"{res['design_id']}.json").write_text(json.dumps(res, indent=1, default=str), encoding="utf-8")
                    self.state["done"] = int(self.state.get("done", 0)) + 1
                    job["status"] = "done"
                except Exception as e:
                    item.update({"state": "failed", "error": str(e)})
                    self.state["failed"] = int(self.state.get("failed", 0)) + 1
                    job["status"] = "error"
                    job["error"] = str(e)
                self.save()
                HUB.event({"type": "night_shift", **self.summary()})
        finally:
            self.state["running"] = False
            self.save()
            HUB.event({"type": "night_shift", **self.summary()})

    def summary(self) -> dict[str, Any]:
        items = self.state.get("items", [])
        return {"running": bool(self.state.get("running")), "message": self.state.get("message"), "queued": sum(1 for i in items if i.get("state") == "queued"),
                "done": sum(1 for i in items if i.get("state") == "done"), "failed": sum(1 for i in items if i.get("state") == "failed"), "total": len(items),
                "recent": [i for i in items if i.get("state") in ("done", "failed")][-12:]}


NIGHT = NightShift()


# ─────────────────────────────────────────────────────────────────────────────
# 11. FastAPI app
# ─────────────────────────────────────────────────────────────────────────────

def build_app():
    if FastAPI is None:
        raise SystemExit("fastapi / uvicorn are not installed. Run START_QUALIA_STUDIO.bat (it installs them).")
    app = FastAPI(title="QUALIA Local Bridge", version=VERSION)
    app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])
    legacy = {"loaded": False, "error": ""}

    # ── keep the existing compiler API intact (same port, same routes) ──
    try:
        sys.path.insert(0, str(ROOT / "server"))
        import asset_compiler_server as legacy_mod  # type: ignore
        if getattr(legacy_mod, "FastAPI", None) is not None:
            for r in legacy_mod.app.router.routes:
                if getattr(r, "path", "") in ("/health",) or getattr(r, "path", "").startswith("/api/"):
                    if getattr(r, "path", "") != "/health":
                        app.router.routes.append(r)
            legacy["loaded"] = True
    except Exception as e:  # optional extras (trimesh/shapely) not installed
        legacy["error"] = f"{e.__class__.__name__}: {e}"

    @app.on_event("startup")
    async def _startup() -> None:
        HUB.loop = asyncio.get_running_loop()

    def status() -> dict[str, Any]:
        comfy_on = COMFY.alive(1.5)
        return {
            "status": "ok", "version": VERSION, "bridge": f"http://{CFG['host']}:{CFG['port']}",
            "comfy": {"url": COMFY.url, "online": comfy_on},
            "workflows": {k: (find_workflow(k).name if find_workflow(k) else None) for k in ("edit", "t2i", "trellis")},
            "trellis_workflow": CFG.get("trellis_workflow"),
            "blender": {"connected": HUB.roles().get("blender", 0), "exe": find_blender(), "state": HUB.blender_state},
            "rembg": {"installed": _REMBG.get("module") is not None if _REMBG["checked"] else None, "note": _REMBG.get("error", "")},
            "legacy_api": legacy, "studio": STUDIO_DIR.exists(),
            "night_shift": NIGHT.summary(), "slots": SLOTS, "styles": {k: v["label"] for k, v in STYLES.items()},
            "export_dir": str(ASSETS), "opencv": cv2.__version__, "broker": BROKER.summary(),
        }

    @app.get("/health")
    def health() -> dict[str, Any]:
        return status()

    @app.get("/api/v1/status")
    def api_status() -> dict[str, Any]:
        return status()

    @app.get("/api/v1/ping")
    def ping() -> dict[str, Any]:
        """Cheap liveness check (no ComfyUI / Blender probing) for the broker watchdog."""
        return {"status": "ok", "service": "factory", "version": VERSION, "port": CFG["port"]}

    # ── one-time carry-over of the studio project saved under the old :8765 address ──
    @app.post("/api/v1/project/legacy")
    async def legacy_project_store(request: Request) -> dict[str, Any]:
        raw = await request.body()
        if not raw:
            LEGACY_MARKER.write_text(json.dumps({"status": "empty", "at": time.time()}), encoding="utf-8")
            return {"ok": True, "status": "empty"}
        try:
            json.loads(raw)
        except Exception:
            raise HTTPException(400, "project must be JSON")
        tmp = LEGACY_PROJECT.with_suffix(".tmp")
        tmp.write_bytes(raw)
        tmp.replace(LEGACY_PROJECT)
        LEGACY_MARKER.write_text(json.dumps({"status": "captured", "bytes": len(raw), "at": time.time()}), encoding="utf-8")
        return {"ok": True, "status": "captured", "bytes": len(raw)}

    @app.get("/api/v1/project/legacy")
    def legacy_project_get():
        if not LEGACY_PROJECT.exists():
            raise HTTPException(404, "no legacy project waiting")
        return FileResponse(str(LEGACY_PROJECT), media_type="application/json")

    @app.post("/api/v1/project/legacy/ack")
    def legacy_project_ack() -> dict[str, Any]:
        if LEGACY_PROJECT.exists():
            LEGACY_PROJECT.replace(LEGACY_PROJECT.with_name("legacy_project.imported.json"))
        LEGACY_MARKER.write_text(json.dumps({"status": "imported", "at": time.time()}), encoding="utf-8")
        return {"ok": True}

    @app.get("/", response_class=HTMLResponse)
    def studio_index():
        f = STUDIO_DIR / "index.html"
        if not f.exists():
            return HTMLResponse("<h1>QUALIA Studio</h1><p>studio_dist is missing: run <code>npm run build:studio</code>.</p>")
        return FileResponse(f, media_type="text/html", headers={"Cache-Control": "no-cache"})

    @app.api_route("/comfy/{path:path}", methods=["GET", "POST"])
    async def comfy_proxy(path: str, request: Request):
        """Same-origin pass-through to ComfyUI, so the studio never needs ComfyUI's CORS flag."""
        body = await request.body()
        headers = {k: v for k, v in request.headers.items() if k.lower() in ("content-type", "accept")}

        def _go():
            return requests.request(request.method, f"{COMFY.url}/{path}", params=dict(request.query_params), data=body or None, headers=headers, timeout=600)
        try:
            r = await asyncio.get_running_loop().run_in_executor(None, _go)
        except Exception as e:
            return JSONResponse({"error": f"ComfyUI unreachable: {e.__class__.__name__}"}, status_code=502)
        return Response(r.content, status_code=r.status_code, media_type=r.headers.get("content-type"))

    async def _read_uploads(files: Optional[list[UploadFile]]) -> tuple[list[bytes], list[str]]:
        blobs, names = [], []
        for f in files or []:
            data = await f.read()
            if data:
                blobs.append(data)
                names.append(f.filename or "image.png")
        return blobs, names

    # ── 1. image slicer ──
    @app.post("/api/v1/image-slicer")
    async def image_slicer(
        files: list[UploadFile] = File(...),
        style: str = Form("extract"), dual_reality: bool = Form(False), pattern: bool = Form(False), strip_skin_first: bool = Form(True),
        use_comfy: str = Form("auto"), direction: str = Form(""), seed: Optional[int] = Form(None), design: str = Form(""), wait: bool = Form(False),
    ):
        blobs, names = await _read_uploads(files)
        if not blobs:
            raise HTTPException(400, "no image uploaded")
        for b in blobs:
            try:
                imread_bytes(b)
            except ValueError:
                raise HTTPException(400, "one of the files is not a readable image")
        if style not in STYLES:
            raise HTTPException(400, f"unknown style '{style}'")
        job = new_job("image-slicer", names[0])
        fn = lambda j: run_image_slicer(j, blobs, names, style=style, dual=dual_reality, pattern=pattern, strip=strip_skin_first, use_comfy=use_comfy, direction=direction, seed=seed, design=design)  # noqa: E731
        if wait:
            job["status"] = "running"
            try:
                job["result"] = await asyncio.get_running_loop().run_in_executor(None, fn, job)
                job["status"] = "done"
            except Exception as e:
                job.update({"status": "error", "error": str(e)})
            return job
        run_job(job, fn)
        return {"job_id": job["id"], "status": job["status"]}

    @app.post("/api/v1/strip-skin")
    async def api_strip(file: UploadFile = File(...)):
        out, st = strip_skin(to_bgr(imread_bytes(await file.read())))
        return {"png_base64": base64.b64encode(png_bytes(out)).decode(), **st}

    # ── 2. trellis 3d ──
    @app.post("/api/v1/trellis-3d")
    async def trellis_3d(
        job_id: str = Form(""), design_id: str = Form(""), slots: str = Form(""), variant: str = Form("real"),
        files: Optional[list[UploadFile]] = File(None), slot: str = Form("Outer_Top"), allow_fallback: Optional[bool] = Form(None), wait: bool = Form(False),
        quality: str = Form(""), forge: Optional[bool] = Form(None),
    ):
        items: list[dict[str, Any]] = []
        want = [s for s in slots.split(",") if s.strip()] or SLOTS
        src = JOBS.get(job_id, {}).get("result") if job_id else None
        if src is None and design_id and (SLICES / design_id / "manifest.json").exists():
            src = json.loads((SLICES / design_id / "manifest.json").read_text(encoding="utf-8"))
        if src:
            design_id = src["design_id"]
            for s, v in src["slots"].items():
                if s in want and v["status"] == "ok":
                    items.append({"slot": s, "path": v.get("anime_path") if variant == "anime" and v.get("anime_path") else v["path"]})
        blobs, names = await _read_uploads(files)
        for b, n in zip(blobs, names):
            guess = next((s for s in SLOTS if s.lower() in n.lower()), slot if slot in SLOTS else "Outer_Top")
            p = SLICES / "_uploads" / f"{snake(Path(n).stem)}_{uuid.uuid4().hex[:4]}.png"
            write_png(p, imread_bytes(b))
            items.append({"slot": guess, "path": str(p)})
        if not items:
            raise HTTPException(400, "nothing to convert: slice an outfit first or upload PNG cutouts")
        job = new_job("trellis-3d", design_id or names[0] if names else design_id)
        fn = lambda j: run_trellis(j, items, design_id, allow_fallback, quality=quality or None, forge=forge)  # noqa: E731
        if wait:
            job["status"] = "running"
            try:
                job["result"] = await asyncio.get_running_loop().run_in_executor(None, fn, job)
                job["status"] = "done"
            except Exception as e:
                job.update({"status": "error", "error": str(e)})
            return job
        run_job(job, fn)
        return {"job_id": job["id"], "status": job["status"], "count": len(items)}

    @app.get("/api/v1/wardrobe")
    def wardrobe():
        return list_wardrobe()

    # ── 3. marvelous svg ──
    @app.post("/api/v1/marvelous-svg")
    async def marvelous_svg(file: Optional[UploadFile] = File(None), job_id: str = Form(""), right_half: bool = Form(False), sheet_height_mm: Optional[float] = Form(None), design: str = Form("")):
        bgr = None
        if file is not None:
            data = await file.read()
            if data:
                bgr = to_bgr(imread_bytes(data))
                design = design or snake(Path(file.filename or "pattern").stem)
        if bgr is None and job_id and JOBS.get(job_id, {}).get("result"):
            res = JOBS[job_id]["result"]
            d = Path(res["dir"])
            src = d / "pattern_sheet.png" if (d / "pattern_sheet.png").exists() else d / "sheet.png"
            if src.exists():
                bgr = to_bgr(imread_bytes(src.read_bytes()))
                design = design or res["design_id"]
                right_half = right_half or (src.name == "sheet.png" and bool(res.get("dual_reality")) is False and False)
        if bgr is None:
            raise HTTPException(400, "upload a black-on-white pattern image (or pass a job_id that produced a pattern sheet)")
        out = save_pattern_svgs(bgr, design or "pattern", right_half, sheet_height_mm)
        if not out["pieces"]:
            raise HTTPException(422, "no closed pattern outlines were found; the image needs black outlines on a white background")
        return out

    # ── 4. blender live ──
    @app.websocket("/api/v1/blender-live")
    async def blender_live(ws: WebSocket):
        await ws.accept()
        HUB.clients[ws] = {"role": "ui"}
        try:
            await ws.send_text(json.dumps({"type": "welcome", "version": VERSION, "slots": SLOTS, "params": HUB.params, "blender": HUB.roles().get("blender", 0)}))
            while True:
                raw = await ws.receive_text()
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                t = msg.get("type")
                if t == "hello":
                    HUB.clients[ws] = {"role": msg.get("role", "ui"), "name": msg.get("name", "")}
                    if msg.get("role") == "blender":
                        await ws.send_text(json.dumps({"type": "sync", "params": HUB.params, "wardrobe": list_wardrobe()}))
                        for queued in HUB.pending_for_blender():
                            await ws.send_text(json.dumps(queued))
                        HUB.event({"type": "blender_connected", "name": msg.get("name", "")})
                elif HUB.clients[ws].get("role") == "blender":
                    if t == "state":
                        HUB.blender_state = msg.get("state", {})
                    HUB.broadcast(msg, role="ui")
                elif t == "ping":
                    await ws.send_text(json.dumps({"type": "pong"}))
                else:
                    HUB.to_blender(msg)
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            meta = HUB.clients.pop(ws, {})
            if meta.get("role") == "blender":
                HUB.event({"type": "blender_disconnected"})

    @app.post("/api/v1/blender/command")
    def blender_command(msg: dict[str, Any] = Body(...)):
        sent = HUB.to_blender(msg)
        return {"ok": True, "seq": sent["seq"], "blender_connected": HUB.roles().get("blender", 0)}

    @app.get("/api/v1/blender/poll")
    def blender_poll(after: int = 0):
        HUB.last_poll = time.time()
        with HUB.lock:
            msgs = [m for m in HUB.backlog if m["seq"] > after]
        return {"seq": HUB.seq, "messages": msgs[-100:], "params": HUB.params if after == 0 else None}

    @app.post("/api/v1/blender/report")
    def blender_report(msg: dict[str, Any] = Body(...)):
        HUB.last_poll = time.time()
        if msg.get("type") == "state":
            HUB.blender_state = msg.get("state", {})
        HUB.broadcast(msg, role="ui")
        return {"ok": True}

    @app.post("/api/v1/blender/launch")
    def blender_launch():
        exe = find_blender()
        if not exe:
            raise HTTPException(404, "Blender was not found on this PC")
        subprocess.Popen([exe], close_fds=True)
        return {"ok": True, "exe": exe}

    @app.post("/api/v1/blender/install-addon")
    def blender_install():
        return install_blender_addon()

    # convenience wrappers named in the original plan
    @app.post("/api/v1/human-forge")
    def human_forge(msg: dict[str, Any] = Body(...)):
        return blender_command({"type": msg.pop("type", "human_forge"), **msg})

    @app.post("/api/v1/creature-forge")
    def creature_forge(msg: dict[str, Any] = Body(...)):
        return blender_command({"type": msg.pop("type", "create_creature"), **msg})

    @app.post("/api/v1/autorig-anim")
    def autorig_anim(msg: dict[str, Any] = Body(...)):
        return blender_command({"type": msg.pop("type", "retarget"), **msg})

    # ── jobs / workflows / config ──
    @app.get("/api/v1/jobs/{job_id}")
    def get_job(job_id: str):
        if job_id not in JOBS:
            raise HTTPException(404, "unknown job")
        return JOBS[job_id]

    @app.get("/api/v1/jobs")
    def get_jobs():
        return sorted(({k: v for k, v in j.items() if k != "log"} for j in JOBS.values()), key=lambda j: -j["created"])[:40]

    @app.post("/api/v1/workflows")
    async def upload_workflow(file: UploadFile = File(...), kind: str = Form("")):
        raw = await file.read()
        try:
            d = json.loads(raw.decode("utf-8"))
        except Exception:
            raise HTTPException(400, "that file is not JSON")
        name = snake(Path(file.filename or "workflow").stem)
        note = "API format: ready to run"
        if not is_api_format(d):
            if not (isinstance(d, dict) and "nodes" in d):
                raise HTTPException(400, "that JSON is not a ComfyUI workflow")
            try:
                d = ui_to_api(d, COMFY.object_info()) if COMFY.alive() else d
                note = "converted from the normal save format" if is_api_format(d) else "saved; it will be converted when ComfyUI is running"
            except WorkflowError as e:
                raise HTTPException(422, str(e))
        text = json.dumps(d)
        if not kind:
            kind = "trellis" if re.search(r"trellis|hunyuan3d|SaveGLB|mesh", text, re.I) else ("edit" if "LoadImage" in text else "t2i")
        (WORKFLOWS / f"{name}.json").write_text(json.dumps(d, indent=1), encoding="utf-8")
        save_config({{"trellis": "trellis_workflow", "edit": "flux_edit_workflow", "t2i": "flux_t2i_workflow"}[kind]: name})
        return {"ok": True, "name": name, "kind": kind, "note": note}

    @app.get("/api/v1/comfy/discover")
    def comfy_discover():
        if not COMFY.alive():
            return {"online": False, "url": COMFY.url}
        info = COMFY.object_info()
        names = list(info.keys())
        return {"online": True, "url": COMFY.url, "node_count": len(names),
                "flux_nodes": [n for n in names if re.search(r"flux|klein", n, re.I)][:60],
                "trellis_nodes": [n for n in names if re.search(r"trellis", n, re.I)][:60],
                "3d_nodes": [n for n in names if re.search(r"hunyuan3d|glb|mesh|3d", n, re.I)][:60],
                "segment_nodes": [n for n in names if re.search(r"segformer|sam2|florence|rembg", n, re.I)][:40]}

    @app.post("/api/v1/config")
    def set_config(patch: dict[str, Any] = Body(...)):
        allowed = {k: v for k, v in patch.items() if k in DEFAULT_CONFIG}
        return save_config(allowed)

    @app.get("/api/v1/prompt-preview")
    def prompt_preview(style: str = "extract", dual: bool = False, direction: str = ""):
        return {"sheet": build_sheet_prompt(style, dual, 1, direction), "pattern": build_pattern_prompt(style), "cell": build_cell_prompt(style, "Outer_Top", direction)}

    # ── night shift ──
    @app.post("/api/v1/night-shift/start")
    def night_start(cfg: dict[str, Any] = Body(default={})):
        styles = [s for s in (cfg.get("styles") or ["cyberpunk", "hell", "clean", "super_scifi", "causality", "qualia", "balanced"]) if s in STYLES]
        n = NIGHT.plan(Path(cfg.get("refs_dir") or INBOX), styles, int(cfg.get("per_ref", 2)), int(cfg.get("mashups", 10)), bool(cfg.get("dual_reality", False)),
                       bool(cfg.get("do_3d", True)), bool(cfg.get("pattern", False)), str(cfg.get("direction", "")), int(cfg.get("max_designs", 300)))
        if n == 0 and not any(i.get("state") == "queued" for i in NIGHT.state.get("items", [])):
            raise HTTPException(400, f"no reference images found. Put photos into {cfg.get('refs_dir') or INBOX} first.")
        NIGHT.start()
        return {"ok": True, "planned": n, **NIGHT.summary()}

    @app.post("/api/v1/night-shift/stop")
    def night_stop():
        NIGHT.stop()
        return NIGHT.summary()

    @app.get("/api/v1/night-shift")
    def night_status():
        return NIGHT.summary()

    @app.post("/api/v1/inbox")
    async def inbox_add(files: list[UploadFile] = File(...)):
        saved = []
        for f in files:
            data = await f.read()
            try:
                imread_bytes(data)
            except ValueError:
                continue
            p = INBOX / (snake(Path(f.filename or "ref").stem) + Path(f.filename or ".png").suffix.lower())
            p.write_bytes(data)
            saved.append(p.name)
        return {"saved": saved, "inbox": str(INBOX), "count": len([p for p in INBOX.iterdir() if p.suffix.lower() in IMAGE_EXT])}

    @app.get("/api/v1/designs")
    def designs(limit: int = 60):
        out = []
        for m in sorted(SLICES.glob("*/manifest.json"), key=lambda p: -p.stat().st_mtime)[:limit]:
            try:
                d = json.loads(m.read_text(encoding="utf-8"))
                out.append({"design_id": d["design_id"], "style": d.get("style"), "sheet": d.get("sheet"), "ok_count": d.get("ok_count"),
                            "slots": {s: v.get("png") for s, v in d["slots"].items() if v.get("png")}})
            except Exception:
                continue
        return out

    # Mesh Forge (outfit / weapon 3D with real cut-outs) and the live game link register their own routes
    for _modname in ("qualia_forge_pipeline", "qualia_game_link"):
        try:
            __import__(_modname).register(app, sys.modules[__name__])
        except Exception as _e:  # optional parts must never stop the studio from starting
            print(f"[QUALIA] {_modname} not loaded: {_e}")

    app.mount("/assets", StaticFiles(directory=str(ASSETS)), name="assets")

    @app.get("/studio")
    def studio_compat():
        return RedirectResponse("./")  # relative, so it also works behind the cloud gateway at /svc/factory/
    if (STUDIO_DIR / "app").exists():
        app.mount("/app", StaticFiles(directory=str(STUDIO_DIR / "app")), name="studio_app")
    return app


# ─────────────────────────────────────────────────────────────────────────────
# 12. Self-test (no ComfyUI / Blender needed)
# ─────────────────────────────────────────────────────────────────────────────

def make_test_sheet(size: int = 900, bad_slot: Optional[str] = None) -> np.ndarray:
    """Synthetic 3x3 kit sheet on #808080 for tests."""
    img = np.full((size, size, 3), 128, np.uint8)
    rnd = random.Random(7)
    for slot, box in GRID9.items():
        if slot == bad_slot:
            continue
        x0, y0, x1, y1 = [int(v * size / 1000) for v in box]
        cx, cy, rw, rh = (x0 + x1) // 2, (y0 + y1) // 2, (x1 - x0) // 3, (y1 - y0) // 3
        col = (rnd.randint(20, 90), rnd.randint(20, 220), rnd.randint(150, 250))
        pts = np.array([[cx - rw, cy - rh], [cx + rw, cy - rh], [cx + rw // 2, cy + rh], [cx - rw // 2, cy + rh]], np.int32)
        cv2.fillPoly(img, [pts], col)
        cv2.circle(img, (cx, cy - rh // 3), rw // 4, (128, 128, 128), -1)  # keyhole showing the grey background
        cv2.line(img, (cx - rw, cy - rh), (cx + rw, cy - rh), (20, 20, 20), 3)
    return img


def make_test_pattern(size: int = 900) -> np.ndarray:
    img = np.full((size, size, 3), 255, np.uint8)
    cv2.polylines(img, [np.array([[80, 80], [380, 90], [420, 300], [360, 520], [100, 500], [60, 280]], np.int32)], True, (0, 0, 0), 3)
    cv2.line(img, (150, 200), (330, 210), (0, 0, 0), 2)  # internal pocket line
    cv2.ellipse(img, (650, 300), (160, 220), 0, 0, 360, (0, 0, 0), 3)
    cv2.line(img, (650, 140), (650, 300), (0, 0, 0), 2)  # dart
    cv2.rectangle(img, (120, 620), (780, 820), (0, 0, 0), 3)
    return img


def selftest() -> int:
    ok = True

    def check(name: str, cond: bool, extra: str = "") -> None:
        nonlocal ok
        ok &= bool(cond)
        print(f"  [{'PASS' if cond else 'FAIL'}] {name} {extra}")

    print("QUALIA Local Bridge self-test")
    sheet = make_test_sheet()
    cells = slice_grid(sheet, GRID9)
    check("slicer cuts all 9 slots", all(c["ok"] for c in cells.values()), str({k: v["reason"] for k, v in cells.items() if not v["ok"]}))
    rg = cells["Outer_Top"]["rgba"]
    check("cutouts are transparent PNGs with keyhole holes", rg.shape[2] == 4 and (rg[:, :, 3] == 0).any() and rg[rg.shape[0] // 3, rg.shape[1] // 2, 3] == 0)
    bad = slice_grid(make_test_sheet(bad_slot="Footwear"), GRID9)
    check("validation flags an empty cell", not bad["Footwear"]["ok"] and sum(c["ok"] for c in bad.values()) == 8, bad["Footwear"]["reason"])
    free = slice_free(sheet, GRID9)
    check("layout-free slicing finds the pieces", sum(c["ok"] for c in free.values()) == 9)
    person = np.full((600, 400, 3), 200, np.uint8)
    cv2.rectangle(person, (150, 200), (250, 420), (160, 60, 40), -1)   # garment
    cv2.circle(person, (200, 150), 45, (140, 170, 225), -1)             # skin-tone head
    cv2.rectangle(person, (120, 220), (150, 380), (140, 170, 225), -1)  # skin-tone arm
    stripped, st = strip_skin(person)
    check("skin pixels become #808080", tuple(int(v) for v in stripped[150, 200]) == GREY and tuple(int(v) for v in stripped[300, 135]) == GREY, str(st))
    check("garment pixels are untouched", tuple(int(v) for v in stripped[300, 200]) == (160, 60, 40))
    v = vectorize_pattern(make_test_pattern())
    check("pattern vectorizer finds 3 closed pieces", v["count"] == 3 and all("Z" in s for s in v["pieces"]), f"pieces={v['count']} internal={v['internal_lines']}")
    check("internal lines are traced", v["internal_lines"] >= 2)
    glb = relief_glb(cells["Outer_Top"]["rgba"])
    check("relief GLB is a valid binary glTF", glb[:4] == b"glTF" and struct.unpack("<I", glb[8:12])[0] == len(glb), f"{len(glb)} bytes")
    p = build_sheet_prompt("cyberpunk", True)
    check("dual-reality prompt uses 0-1000 boxes for both columns", "[0, 0, 500, 1000]" in p and "[500, 0, 1000, 1000]" in p and p.count("- Box [") == 18)
    allp = " ".join(build_sheet_prompt(k, d) + build_cell_prompt(k, sl) + build_pattern_prompt(k) for k in STYLES for d in (False, True) for sl in SLOTS)
    hit = re.search(r"\b(second-skin|skin|nude|naked|bodysuit|body|human|legs)\b", allp, re.I)
    check("no prompt in any style contains skin/body tokens", hit is None, hit.group(0) if hit else "")
    wf = {"1": {"class_type": "X", "inputs": {"prompt": "old", "enable_prompt_upsampler": True, "seed": 1}}, "2": {"class_type": "LoadImage", "inputs": {"image": "a.png"}},
          "3": {"class_type": "CLIPTextEncode", "inputs": {"text": "bad stuff"}, "_meta": {"title": "Negative"}}}
    pw = patch_workflow(wf, text="NEW", images=["ref.png"], seed=42)
    check("workflow patcher: upsampler OFF, prompt/image/seed injected, negative untouched",
          pw["1"]["inputs"] == {"prompt": "NEW", "enable_prompt_upsampler": False, "seed": 42} and pw["2"]["inputs"]["image"] == "ref.png" and pw["3"]["inputs"]["text"] == "bad stuff")
    print("RESULT:", "ALL PASS" if ok else "FAILURES")
    return 0 if ok else 1


# ─────────────────────────────────────────────────────────────────────────────
# 13. Entry point
# ─────────────────────────────────────────────────────────────────────────────

def main() -> None:
    ap = argparse.ArgumentParser(description="QUALIA Local Bridge")
    ap.add_argument("--host", default=CFG["host"])
    ap.add_argument("--port", type=int, default=int(CFG["port"]))
    ap.add_argument("--no-browser", action="store_true", help="do not open any window (headless engine)")
    ap.add_argument("--browser", action="store_true", help="open in the web browser instead of the desktop window")
    ap.add_argument("--selftest", action="store_true", help="run the offline self-test and exit")
    ap.add_argument("--install-addon", action="store_true", help="install the Blender add-on and exit")
    ap.add_argument("--night-shift", action="store_true", help="start the overnight design batch on /inbox right away")
    args = ap.parse_args()
    if args.selftest:
        sys.exit(selftest())
    if args.install_addon:
        rep = install_blender_addon()
        for p in rep["installed"]:
            print("  installed:", p)
        for v in rep["enabled"]:
            print("  enabled in Blender", v)
        for n in rep["notes"]:
            print("  note:", n)
        sys.exit(0)
    import uvicorn
    CFG["host"], CFG["port"] = args.host, args.port
    try:  # a bridge is already running on this port: reuse it instead of crashing
        if requests is not None and requests.get(f"http://{args.host}:{args.port}/health", timeout=1.5).json().get("status") == "ok":
            print(f"QUALIA Local Bridge is already running at http://{args.host}:{args.port} - opening the dashboard.")
            if not args.no_browser:
                webbrowser.open(f"http://{args.host}:{args.port}")
            return
    except Exception:
        pass
    app = build_app()
    url = f"http://{args.host}:{args.port}"
    print("=" * 66)
    print(f"  QUALIA Local Bridge {VERSION}")
    print(f"  Dashboard : {url}")
    print(f"  Studio    : {url}/studio")
    print(f"  ComfyUI   : {COMFY.url}  ({'online' if COMFY.alive() else 'not running yet - start it any time'})")
    print(f"  Output    : {ASSETS}")
    print(f"  Broker    : {CFG.get('broker_url') or 'off'}  (Coordinator & App Broker, optional)")
    print("=" * 66)
    if args.night_shift:
        def _kick() -> None:
            time.sleep(3)
            NIGHT.plan(INBOX, ["cyberpunk", "hell", "clean", "super_scifi", "causality", "qualia", "balanced"], 2, 10, False, True, False, "", 300)
            NIGHT.start()
        threading.Thread(target=_kick, daemon=True).start()
    BROKER.start(args.port)
    if args.no_browser or not CFG.get("open_browser", True):
        uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
        return
    first_url = start_legacy_migration(args.port) or url
    if not args.browser and run_desktop_window(app, args.host, args.port, url, first_url):
        return
    threading.Timer(1.5, lambda: webbrowser.open(first_url)).start()
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


MIGRATE_HTML = """<!DOCTYPE html><html><head><meta charset="utf-8"><title>QUALIA Studio - moving</title>
<style>body{margin:0;height:100vh;display:grid;place-items:center;background:#0B0D12;color:#e7eaf0;font:15px system-ui,sans-serif}</style>
</head><body><div id="m">Moving your QUALIA Studio project to its new address&hellip;</div><script>
(function () {
  var NEXT = "__NEXT__", ENGINE = "__ENGINE__";
  function done(msg) { document.getElementById('m').textContent = msg; setTimeout(function () { location.replace(NEXT); }, 400); }
  function send(body) {
    return fetch(ENGINE + '/api/v1/project/legacy', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: body || '' });
  }
  var req;
  try { req = indexedDB.open('qualia-asset-factory', 1); } catch (e) { send('').then(function () { done('Nothing to move.'); }); return; }
  req.onupgradeneeded = function () { req.result.createObjectStore('kv'); };
  req.onerror = function () { send('').finally(function () { done('Nothing to move.'); }); };
  req.onsuccess = function () {
    var get = req.result.transaction('kv', 'readonly').objectStore('kv').get('qualia-project-v1');
    get.onsuccess = function () {
      var raw = get.result;
      send(raw || '').then(function (r) { done(raw && r.ok ? 'Project moved.' : 'Nothing to move.'); })
        .catch(function () { done('Could not move the project; opening the studio.'); });
    };
    get.onerror = function () { send('').finally(function () { done('Nothing to move.'); }); };
  };
})();
</script></body></html>"""


def start_legacy_migration(engine_port: int) -> Optional[str]:
    """First start after the move from :8765: serve one tiny page on the old address. It reads the studio project the
    browser stored for that address and hands it to the engine on the new port, then forwards to the studio.
    Returns the page URL, or None when there is nothing to do."""
    if engine_port == LEGACY_PORT or LEGACY_MARKER.exists():
        return None
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    page = MIGRATE_HTML.replace("__NEXT__", f"http://127.0.0.1:{engine_port}/").replace("__ENGINE__", f"http://127.0.0.1:{engine_port}").encode()

    class _Page(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(page)

        def log_message(self, *a: Any) -> None:
            pass

    try:
        srv = ThreadingHTTPServer(("127.0.0.1", LEGACY_PORT), _Page)
    except OSError:  # something else owns 8765 now: skip, the studio simply starts with a fresh project
        return None

    def _serve() -> None:
        t_end = time.time() + 900
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        while time.time() < t_end and not LEGACY_MARKER.exists():
            time.sleep(0.5)
        time.sleep(2)
        srv.shutdown()
        srv.server_close()

    threading.Thread(target=_serve, daemon=True, name="qualia-legacy-migration").start()
    return f"http://127.0.0.1:{LEGACY_PORT}/migrate"


def run_desktop_window(app, host: str, port: int, url: str, open_url: Optional[str] = None) -> bool:
    """QUALIA Studio as a native desktop window (Edge WebView2 on Windows). The engine runs in a
    background thread and stops when the window is closed. Returns False if no native window is available."""
    try:
        import webview  # pywebview
    except Exception:
        return False
    import uvicorn
    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True, name="qualia-engine")
    t.start()
    for _ in range(100):
        try:
            if requests is not None and requests.get(url + "/health", timeout=0.5).ok:
                break
        except Exception:
            time.sleep(0.1)
    try:
        webview.create_window("QUALIA Studio", open_url or url, width=1680, height=1020, min_size=(1100, 700), background_color="#0B0D12", text_select=True)
        webview.start(private_mode=False)
    except Exception as e:
        print(f"[QUALIA] desktop window unavailable ({e.__class__.__name__}: {e}); opening the browser instead")
        webbrowser.open(open_url or url)
        t.join()
        return True
    server.should_exit = True
    t.join(timeout=5)
    return True


if __name__ == "__main__":
    main()
