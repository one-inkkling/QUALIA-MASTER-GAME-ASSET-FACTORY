"""Realistic skin texture maps for the QUALIA AAA human (MakeHuman CC0 base mesh UV layout).

numpy only (runs inside Blender's Python as well as the studio's), so the add-on can build the maps on first use.

Every texel is traced back to its 3D point on the base mesh, and all detail is computed in 3D, so the maps have no
seams. Region masks come from the morph targets themselves (the nose targets move the nose, the ear targets the ears
...), so the zones fit the anatomy exactly.

Maps (sRGB PNG unless noted):
    skin_detail.png   albedo detail, multiplicative around 50 % grey (x2 in the shader): melanin variation, red zones
                      (nose, cheeks, ears, lips, knuckles, knees, elbows), under-eye tint, freckles / moles, pore cavity
    skin_normal.png   tangent-space normal map (OpenGL, Y+; linear): pores, micro-wrinkle cross-hatch, larger folds
    skin_rgs.png      R cavity / micro AO, G roughness (oily T-zone, lips), B subsurface thickness (ears, nose, fingers)
    skin_albedo.png   (on request) game-ready base colour for one skin tone = tone x detail

Usage:  python qualia_skin_maps.py [--size 4096] [--out blender_assets/skin_maps]
"""
from __future__ import annotations

import json
import math
import os
import struct
import sys
import time
import zlib
from pathlib import Path

import numpy as np

VERSION = 4
HERE = Path(__file__).resolve().parent
NPZ = HERE / "blender_assets" / "qualia_human.npz"
OUT = HERE / "blender_assets" / "skin_maps"

# morph-target families used as anatomical region masks
REGIONS = {
    "nose": ("nose/",),
    "ears": ("ears/",),
    "lips": ("mouth/mouth-lowerlip", "mouth/mouth-upperlip", "mouth/mouth-scale", "mouth/mouth-angles"),
    "cheeks": ("cheek/",),
    "eyes": ("eyes/",),
    "forehead": ("forehead/",),
    "chin": ("chin/",),
    "hands": ("armslegs/l-hand-", "armslegs/r-hand-"),
    "fingers": ("armslegs/l-hand-fingers", "armslegs/r-hand-fingers"),
    "feet": ("armslegs/l-foot-", "armslegs/r-foot-"),
    "neck": ("neck/",),
}


# ─────────────────────────────────────────────────────────────────────────────
# small numpy toolbox (no OpenCV / SciPy inside Blender)
# ─────────────────────────────────────────────────────────────────────────────

def write_png(path: Path, img: np.ndarray, level: int = 6) -> Path:
    """8-bit RGB / RGBA / grey PNG with zlib only."""
    a = np.ascontiguousarray(img.astype(np.uint8))
    if a.ndim == 2:
        a = a[:, :, None]
    h, w, c = a.shape
    ctype = {1: 0, 3: 2, 4: 6}[c]
    raw = np.concatenate([np.zeros((h, 1), np.uint8), a.reshape(h, w * c)], axis=1).tobytes()

    def chunk(t: bytes, d: bytes) -> bytes:
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)

    data = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, ctype, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw, level)) + chunk(b"IEND", b"")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)
    return path


def _hash3(ix, iy, iz, seed):
    h = (ix * 73856093) ^ (iy * 19349663) ^ (iz * 83492791) ^ (seed * 2654435761)
    h = (h ^ (h >> 13)) * 1274126177
    h = h ^ (h >> 16)
    return (h & 0xFFFFFF).astype(np.float32) / float(0xFFFFFF)


def value_noise(P: np.ndarray, freq: float, seed: int = 0) -> np.ndarray:
    """Smooth 3D value noise in [0, 1] (quintic fade), evaluated at points P (n, 3)."""
    Q = P * freq
    i0 = np.floor(Q).astype(np.int64)
    f = (Q - i0).astype(np.float32)
    u = f * f * f * (f * (f * 6 - 15) + 10)
    out = np.zeros(len(P), np.float32)
    for dx in (0, 1):
        wx = u[:, 0] if dx else 1 - u[:, 0]
        for dy in (0, 1):
            wy = u[:, 1] if dy else 1 - u[:, 1]
            for dz in (0, 1):
                wz = u[:, 2] if dz else 1 - u[:, 2]
                out += wx * wy * wz * _hash3(i0[:, 0] + dx, i0[:, 1] + dy, i0[:, 2] + dz, seed)
    return out


def fbm(P, freq, octaves, seed=0, gain=0.5, lac=2.03, texel=None):
    """Fractal noise in about [-1, 1]; octaves finer than 2.5 texels fade out (no aliasing)."""
    out = np.zeros(len(P), np.float32)
    amp, tot = 1.0, 0.0
    for o in range(octaves):
        period = 1.0 / (freq * lac ** o)
        w = np.float32(amp)
        if texel is not None:
            w = amp * np.clip((period / texel - 2.5) / 2.5, 0, 1).astype(np.float32)
        out += w * (value_noise(P, freq * lac ** o, seed + 17 * o) * 2 - 1)
        tot += amp
        amp *= gain
    return out / tot


def cells(P: np.ndarray, freq: float, seed: int = 0) -> np.ndarray:
    """Worley F1 distance (cell units) - round pores. 27-cell search."""
    Q = P * freq
    i0 = np.floor(Q).astype(np.int64)
    best = np.full(len(P), 9.0, np.float32)
    for dx in (-1, 0, 1):
        for dy in (-1, 0, 1):
            for dz in (-1, 0, 1):
                c = i0 + np.array([dx, dy, dz])
                fp = np.stack([_hash3(c[:, 0], c[:, 1], c[:, 2], seed + k) for k in (1, 2, 3)], 1)
                d = np.sqrt(((c + fp - Q) ** 2).sum(1)).astype(np.float32)
                best = np.minimum(best, d)
    return best


def smoothstep(a, b, x):
    t = np.clip((x - a) / (b - a), 0, 1)
    return t * t * (3 - 2 * t)


def dilate_fill(img: np.ndarray, covered: np.ndarray, iters: int = 12) -> np.ndarray:
    """Grow island borders outwards (texture padding so mip-maps and bilinear filtering never see black)."""
    img = img.copy()
    cov = covered.copy()
    for _ in range(iters):
        acc = np.zeros_like(img, dtype=np.float32)
        cnt = np.zeros(cov.shape, np.float32)
        for sh, ax in ((1, 0), (-1, 0), (1, 1), (-1, 1)):
            c = np.roll(cov, sh, ax)
            acc += np.roll(img, sh, ax).astype(np.float32) * (c[..., None] if img.ndim == 3 else c)
            cnt += c
        new = (~cov) & (cnt > 0)
        if not new.any():
            break
        if img.ndim == 3:
            img[new] = (acc[new] / cnt[new][:, None]).astype(img.dtype)
        else:
            img[new] = (acc[new] / cnt[new]).astype(img.dtype)
        cov |= new
    return img


# ─────────────────────────────────────────────────────────────────────────────
# Base mesh -> texel samples
# ─────────────────────────────────────────────────────────────────────────────

class SkinSurface:
    def __init__(self, npz: Path = NPZ):
        z = np.load(npz, allow_pickle=False)
        meta = json.loads(bytes(z["meta"]).decode("utf-8"))
        co = z["co"].astype(np.float32)
        used = z["used"].astype(np.int64)
        ls = z["loop_start"].astype(np.int64)
        loops = z["loops"].astype(np.int64)
        luv = z["loop_uv"].astype(np.float32)
        part = z["face_part"].astype(np.int64)
        tot = np.diff(np.append(ls, len(loops)))
        # triangulate the skin polygons (fan), keep loop indices for UVs
        tris = []
        for k in (3, 4):
            sel = np.nonzero((part == 0) & (tot == k))[0]
            s = ls[sel]
            tris.append(np.stack([s, s + 1, s + 2], 1))
            if k == 4:
                tris.append(np.stack([s, s + 2, s + 3], 1))
        T = np.concatenate(tris)                       # loop ids
        self.loopV = co[used[loops]]                   # 3D position per loop (metres, Z up, -Y front)
        self.loopUV = luv
        self.T = T
        vid = loops                                    # index into `used`
        self.vid = vid
        # vertex normals on the used vertices
        V = co[used]
        Fv = vid[T]
        fn = np.cross(V[Fv[:, 1]] - V[Fv[:, 0]], V[Fv[:, 2]] - V[Fv[:, 0]])
        vn = np.zeros_like(V)
        for j in range(3):
            np.add.at(vn, Fv[:, j], fn)
        vn /= np.linalg.norm(vn, axis=1, keepdims=True) + 1e-12
        self.V, self.Fv, self.vn = V, Fv, vn
        # region masks per used vertex from the morph targets
        names = meta["targets"]
        t_off, t_idx, t_vec = z["t_off"].astype(np.int64), z["t_idx"], z["t_vec"]
        full_to_used = -np.ones(len(co), np.int64)
        full_to_used[used] = np.arange(len(used))
        self.mask = {}
        for reg, prefixes in REGIONS.items():
            m = np.zeros(len(used), np.float32)
            for i, n in enumerate(names):
                if not n.startswith(prefixes):
                    continue
                idx = full_to_used[t_idx[t_off[i]:t_off[i + 1]].astype(np.int64)]
                d = np.linalg.norm(t_vec[t_off[i]:t_off[i + 1]].astype(np.float32), axis=1)
                ok = idx >= 0
                if not ok.any() or d.max() <= 0:
                    continue
                np.maximum.at(m, idx[ok], d[ok] / d[ok].max())
            self.mask[reg] = np.sqrt(np.clip(m, 0, 1))
        self.height = float(V[:, 2].max() - V[:, 2].min())
        self.zmin = float(V[:, 2].min())

    def sample(self, size: int):
        """Rasterise the UV layout: per texel the 3D point, normal, region masks and texel size (metres)."""
        uv = self.loopUV[self.T]                         # (t,3,2)
        P2 = np.stack([uv[..., 0] * size, (1 - uv[..., 1]) * size], -1)
        fid = np.full(size * size, -1, np.int64)
        bar = np.zeros((size * size, 3), np.float32)
        lo = np.floor(P2.min(1)).astype(np.int64)
        hi = np.ceil(P2.max(1)).astype(np.int64)
        ext = np.maximum(hi - lo, 1).max(1)
        for b in (4, 8, 16, 32, 64, 128, 256, 512, 1024, 4096):
            sel = np.nonzero((ext <= b) & (ext > b // 2 if b > 4 else ext <= b))[0]
            if len(sel) == 0:
                continue
            g = np.arange(b + 1)
            gx, gy = np.meshgrid(g, g)
            gx, gy = gx.ravel(), gy.ravel()
            for c0 in range(0, len(sel), max(1, 2_000_000 // len(gx))):
                s = sel[c0:c0 + max(1, 2_000_000 // len(gx))]
                X = lo[s, 0][:, None] + gx[None] + 0.5
                Y = lo[s, 1][:, None] + gy[None] + 0.5
                a, bb, c = P2[s, 0], P2[s, 1], P2[s, 2]
                den = (bb[:, 1] - c[:, 1]) * (a[:, 0] - c[:, 0]) + (c[:, 0] - bb[:, 0]) * (a[:, 1] - c[:, 1])
                den = np.where(np.abs(den) < 1e-12, 1e-12, den)[:, None]
                w0 = ((bb[:, 1] - c[:, 1])[:, None] * (X - c[:, 0][:, None]) + (c[:, 0] - bb[:, 0])[:, None] * (Y - c[:, 1][:, None])) / den
                w1 = ((c[:, 1] - a[:, 1])[:, None] * (X - c[:, 0][:, None]) + (a[:, 0] - c[:, 0])[:, None] * (Y - c[:, 1][:, None])) / den
                w2 = 1 - w0 - w1
                inside = (w0 >= -1e-4) & (w1 >= -1e-4) & (w2 >= -1e-4) & (X >= 0) & (X < size) & (Y >= 0) & (Y < size)
                ti, pi = np.nonzero(inside)
                pix = (Y[ti, pi].astype(np.int64)) * size + X[ti, pi].astype(np.int64)
                fid[pix] = s[ti]
                bar[pix] = np.stack([w0[ti, pi], w1[ti, pi], w2[ti, pi]], 1)
        cov = fid >= 0
        f = fid[cov]
        w = bar[cov]
        Fv = self.Fv[f]
        P = np.einsum("nj,njk->nk", w, self.V[Fv])
        N = np.einsum("nj,njk->nk", w, self.vn[Fv])
        N /= np.linalg.norm(N, axis=1, keepdims=True) + 1e-12
        masks = {k: np.einsum("nj,nj->n", w, m[Fv]) for k, m in self.mask.items()}
        # texel size in metres (3D area / UV area of the triangle)
        A3 = 0.5 * np.linalg.norm(np.cross(self.V[self.Fv[:, 1]] - self.V[self.Fv[:, 0]], self.V[self.Fv[:, 2]] - self.V[self.Fv[:, 0]]), axis=1)
        d1, d2 = P2[:, 1] - P2[:, 0], P2[:, 2] - P2[:, 0]
        A2 = 0.5 * np.abs(d1[:, 0] * d2[:, 1] - d1[:, 1] * d2[:, 0]) + 1e-9
        texel = np.sqrt(A3 / A2)[f].astype(np.float32)
        return cov.reshape(size, size), P.astype(np.float32), N.astype(np.float32), masks, texel


# ─────────────────────────────────────────────────────────────────────────────
# Map synthesis
# ─────────────────────────────────────────────────────────────────────────────

def build_maps(size: int = 4096, out_dir: Path = OUT, npz: Path = NPZ, seed: int = 7, log=print) -> dict:
    t0 = time.time()
    S = SkinSurface(npz)
    cov, P, N, M, texel = S.sample(size)
    log(f"skin maps: {cov.sum():,} skin texels at {size}px ({time.time() - t0:.1f}s)")
    zf = (P[:, 2] - S.zmin) / S.height                 # 0 feet .. 1 crown
    face = np.clip(M["nose"] + M["cheeks"] + M["lips"] + M["eyes"] + M["forehead"] + M["chin"], 0, 1)
    face = np.maximum(face, smoothstep(0.86, 0.9, zf) * (N[:, 1] < 0.2))   # whole front of the head
    # ── height field (metres-scaled noise, all in 3D) ──
    pore_freq = 1.0 / np.where(face > 0.3, 0.0011, 0.0016)   # pore spacing ~1.1 mm on the face, 1.6 mm on the body
    pores = np.zeros(len(P), np.float32)
    for fq in (1.0 / 0.0011, 1.0 / 0.0016):
        sel = np.isclose(pore_freq, fq)
        if sel.any():
            d = cells(P[sel], fq, seed)
            pores[sel] = 1 - smoothstep(0.08, 0.38, d)           # dimples
    pore_vis = np.clip((1.0 / pore_freq) / texel / 2.2 - 0.6, 0, 1)   # fade pores when a texel is too coarse
    pores *= pore_vis * (0.55 + 0.45 * face) * (1 - 0.6 * M["lips"])
    # micro-wrinkles: two families of fine ridged lines (skin's diamond cross-hatch)
    def lines(direction, freq, sd):
        d = np.array(direction, np.float32)
        d /= np.linalg.norm(d)
        Pt = P + 0.0008 * np.stack([fbm(P, 600, 2, sd + k) for k in range(3)], 1)
        stretch = Pt + np.outer(Pt @ d, d) * 6.0                    # elongate along the line direction
        n = fbm(stretch, freq, 3, sd, texel=texel)
        return 1 - np.abs(n)
    hatch = 0.5 * lines((1, 0.3, 0.6), 520, seed + 100) + 0.5 * lines((-0.4, 0.8, 0.5), 520, seed + 200)
    hatch = smoothstep(0.55, 1.0, hatch) * (1 - 0.7 * M["lips"])
    # lips: vertical fissures
    lip_lines = smoothstep(0.6, 1.0, 1 - np.abs(fbm(P * np.array([10.0, 1.0, 0.4], np.float32), 260, 2, seed + 300))) * M["lips"]
    # joints / knuckles: soft folds
    folds = smoothstep(0.55, 0.95, 1 - np.abs(fbm(P, 90, 3, seed + 400, texel=texel))) * np.clip(M["fingers"] + 0.4 * M["hands"], 0, 1)
    broad = fbm(P, 18, 4, seed + 500, texel=texel)
    H = -0.55 * pores + 0.28 * hatch + 0.35 * lip_lines + 0.4 * folds + 0.15 * broad
    # ── albedo detail (multiplicative, 1.0 = neutral) ──
    mel = fbm(P, 6.0, 5, seed + 600) * 0.06 + fbm(P, 40, 3, seed + 650, texel=texel) * 0.025
    red = np.clip(0.55 * M["nose"] + 0.5 * M["cheeks"] + 0.6 * M["ears"] + 0.35 * M["chin"] + 0.45 * M["fingers"] + 0.25 * M["hands"], 0, 1)
    knees = np.exp(-((zf - 0.285) / 0.03) ** 2) * (N[:, 1] < -0.3)
    elbows = np.exp(-((zf - 0.62) / 0.035) ** 2) * (np.abs(P[:, 0]) > 0.18) * (N[:, 1] > 0.2)
    red = np.clip(red + 0.35 * knees + 0.3 * elbows, 0, 1)
    # under-eye: only below the eye line (the eye targets also reach the brows)
    ew = M["eyes"] ** 4
    eye_z = float((P[:, 2] * ew).sum() / max(ew.sum(), 1e-6))
    under_eye = M["eyes"] * smoothstep(0.004, 0.018, eye_z - P[:, 2]) * (1 - smoothstep(0.02, 0.04, eye_z - P[:, 2])) * (1 - M["cheeks"] * 0.5)
    soles = M["feet"] * smoothstep(0.3, 0.8, -N[:, 2])
    freck_n = value_noise(P, 1 / 0.0026, seed + 700)
    freckles = 0.6 * smoothstep(0.9, 0.95, freck_n) * (0.3 + 0.7 * smoothstep(0.75, 0.95, zf)) * smoothstep(-0.2, 0.4, -N[:, 1] + N[:, 2])
    moles = smoothstep(0.985, 0.992, value_noise(P, 1 / 0.012, seed + 800)) * (1 - face * 0.6)
    lum = 1.0 + mel - 0.1 * pores - 0.03 * hatch
    R = lum * (1 + 0.10 * red) * (1 - 0.06 * under_eye) * (1 + 0.10 * soles) * (1 - 0.18 * freckles) * (1 - 0.55 * moles)
    G = lum * (1 - 0.09 * red) * (1 - 0.09 * under_eye) * (1 + 0.10 * soles) * (1 - 0.26 * freckles) * (1 - 0.6 * moles)
    B = lum * (1 - 0.07 * red) * (1 + 0.02 * under_eye) * (1 + 0.09 * soles) * (1 - 0.32 * freckles) * (1 - 0.62 * moles)
    detail = np.stack([R, G, B], 1)
    # ── roughness / cavity / SSS ──
    tzone = np.clip(M["nose"] + 0.7 * M["forehead"] + 0.6 * M["chin"], 0, 1)
    rough = 0.6 - 0.1 * tzone - 0.14 * M["lips"] + 0.08 * pores + 0.05 * hatch + 0.06 * (knees + elbows) + 0.03 * broad
    cavity = 1 - 0.45 * pores - 0.15 * hatch - 0.2 * lip_lines - 0.25 * folds
    sss = np.clip(0.35 + 0.65 * M["ears"] + 0.35 * M["nose"] + 0.45 * M["fingers"] + 0.25 * M["lips"], 0, 1)
    # ── write images ──
    def img(vals, ch):
        a = np.zeros((size * size, ch), np.float32)
        a[cov.ravel()] = vals.reshape(len(vals), ch)
        return a.reshape(size, size, ch)
    Himg = img(H, 1)[..., 0]
    Himg = dilate_fill(Himg, cov, 6)
    # tangent-space normal from texel-space height gradient; strength scales with the texel size (metres)
    tex_img = img(texel, 1)[..., 0]
    tex_img = dilate_fill(tex_img, cov, 6)
    dhx = (np.roll(Himg, -1, 1) - np.roll(Himg, 1, 1)) * 0.5
    dhy = (np.roll(Himg, -1, 0) - np.roll(Himg, 1, 0)) * 0.5
    k = 0.00022 / np.maximum(tex_img, 1e-5)          # height unit ~0.22 mm of relief
    nx, ny = -dhx * k, dhy * k                       # image rows run down = -V, OpenGL normal maps are +Y up
    nz = np.ones_like(nx)
    ln = np.sqrt(nx * nx + ny * ny + nz * nz)
    nrm = np.stack([nx / ln, ny / ln, nz / ln], -1)
    nrm_u8 = ((nrm * 0.5 + 0.5) * 255 + 0.5).clip(0, 255).astype(np.uint8)
    det_u8 = (np.clip(img(detail, 3) * 0.5, 0, 1) * 255 + 0.5).astype(np.uint8)
    rgs = np.concatenate([img(cavity, 1), img(rough, 1), img(sss, 1)], -1)
    rgs_u8 = (np.clip(rgs, 0, 1) * 255 + 0.5).astype(np.uint8)
    det_u8 = dilate_fill(det_u8, cov, 16)
    rgs_u8 = dilate_fill(rgs_u8, cov, 16)
    nrm_u8 = dilate_fill(np.where(cov[..., None], nrm_u8, 0).astype(np.uint8), cov, 16)
    nrm_u8[~dilate_fill(cov.astype(np.uint8), cov, 16).astype(bool)] = (128, 128, 255)
    det_u8[det_u8.sum(-1) == 0] = 128
    rgs_u8[rgs_u8.sum(-1) == 0] = (255, 130, 90)
    out_dir = Path(out_dir)
    files = {
        "detail": str(write_png(out_dir / "skin_detail.png", det_u8)),
        "normal": str(write_png(out_dir / "skin_normal.png", nrm_u8)),
        "rgs": str(write_png(out_dir / "skin_rgs.png", rgs_u8)),
    }
    info = {"version": VERSION, "size": size, "seconds": round(time.time() - t0, 1), "files": files}
    (out_dir / "skin_maps.json").write_text(json.dumps(info, indent=1), encoding="utf-8")
    log(f"skin maps written in {info['seconds']}s -> {out_dir}")
    return info


def maps_ready(out_dir: Path = OUT, size: int = 0) -> bool:
    j = Path(out_dir) / "skin_maps.json"
    try:
        info = json.loads(j.read_text(encoding="utf-8"))
        return info.get("version") == VERSION and (not size or info.get("size") == size) and all(Path(f).exists() for f in info["files"].values())
    except Exception:
        return False


def bake_albedo(tone_linear, out_path: Path, out_dir: Path = OUT) -> Path:
    """Game-ready base colour for one skin tone (linear RGB 0-1) = tone x detail, written as sRGB."""
    det = _read_png(Path(out_dir) / "skin_detail.png").astype(np.float32) / 255.0 * 2.0
    lin = np.clip(np.asarray(tone_linear, np.float32)[None, None, :3] * det, 0, 1)
    srgb = np.where(lin <= 0.0031308, lin * 12.92, 1.055 * np.power(lin, 1 / 2.4) - 0.055)
    return write_png(out_path, (srgb * 255 + 0.5).astype(np.uint8))


def _read_png(path: Path) -> np.ndarray:
    """Reader for the PNGs this module writes (8-bit, filter 0)."""
    b = Path(path).read_bytes()
    pos, idat = 8, b""
    w = h = c = 0
    while pos < len(b):
        ln = struct.unpack(">I", b[pos:pos + 4])[0]
        t = b[pos + 4:pos + 8]
        d = b[pos + 8:pos + 8 + ln]
        if t == b"IHDR":
            w, h, _, ct = struct.unpack(">IIBB", d[:10])
            c = {0: 1, 2: 3, 6: 4}[ct]
        elif t == b"IDAT":
            idat += d
        pos += 12 + ln
    raw = np.frombuffer(zlib.decompress(idat), np.uint8).reshape(h, 1 + w * c)
    if raw[:, 0].any():
        raise ValueError("only unfiltered PNGs are supported here")
    return raw[:, 1:].reshape(h, w, c)


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--size", type=int, default=4096)
    ap.add_argument("--out", default=str(OUT))
    ap.add_argument("--npz", default=str(NPZ))
    a = ap.parse_args()
    if not Path(a.npz).exists():
        sys.exit(f"missing {a.npz}")
    build_maps(a.size, Path(a.out), Path(a.npz))
