"""Synthetic test figures for the Mesh Forge (no AI needed): a grey body wearing a suit with front, back and side
cut-outs, boots and bracers - meshed like an image-to-3D model would deliver it (one closed envelope, body + outfit,
texture painted grey where skin shows). Also renders matching 'photos' with ground-truth labels."""
from __future__ import annotations

import math
import sys
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import qualia_mesh_forge as mf  # noqa: E402


def _cyl(P, a, b, r):
    ab = b - a
    t = np.clip(((P - a) @ ab) / (ab @ ab), 0, 1)
    d = np.linalg.norm(P - (a + t[..., None] * ab), axis=-1)
    return d <= r


def figure_occupancy(res: float = 1.0):
    """Voxel grids (cm) of body and garment. Returns (body, garment, origin, spacing)."""
    xs = np.arange(-48, 48, res)
    ys = np.arange(-2, 176, res)
    zs = np.arange(-18, 18, res)
    X, Y, Z = np.meshgrid(xs, ys, zs, indexing="ij")
    P = np.stack([X, Y, Z], -1)
    body = np.zeros(X.shape, bool)
    # torso as stacked ellipses
    torso = (Y >= 82) & (Y <= 146) & ((X / (13 + 2 * np.cos((Y - 82) / 64 * math.pi))) ** 2 + (Z / 9.5) ** 2 <= 1)
    body |= torso
    body |= _cyl(P, np.array([0, 146, 0.0]), np.array([0, 152, 0.0]), 5)
    body |= ((X / 9) ** 2 + ((Y - 161) / 11) ** 2 + (Z / 9.5) ** 2) <= 1
    for s in (-1, 1):
        body |= _cyl(P, np.array([s * 7.5, 84, 0.0]), np.array([s * 8.5, 44, 0.0]), 6.5)
        body |= _cyl(P, np.array([s * 8.5, 44, 0.0]), np.array([s * 9, 6, 0.0]), 5.0)
        body |= _cyl(P, np.array([s * 9, 6, 0.0]), np.array([s * 9, 2, 8.0]), 3.5)
        body |= _cyl(P, np.array([s * 14, 140, 0.0]), np.array([s * 30, 112, 0.0]), 4.2)
        body |= _cyl(P, np.array([s * 30, 112, 0.0]), np.array([s * 42, 88, 0.0]), 3.4)
    # garment: suit over torso + upper legs, boots, bracers
    from scipy.ndimage import binary_dilation
    grow = binary_dilation(body, iterations=2)
    suit = grow & (Y >= 60) & (Y <= 146) & ~((Y > 140) & (np.abs(X) > 11))
    # cut-outs: chest window (front), back window, waist side cut-outs
    suit &= ~((np.abs(X) < 5) & (Y > 116) & (Y < 130) & (Z > 2))
    suit &= ~((np.abs(X) < 6) & (Y > 100) & (Y < 124) & (Z < -2))
    suit &= ~((np.abs(X) > 10) & (Y > 98) & (Y < 108))
    boots = binary_dilation(body, iterations=2) & (Y <= 34) & (Y >= -2)
    bracer = np.zeros_like(body)
    for s in (-1, 1):
        bracer |= _cyl(P, np.array([s * 33, 106, 0.0]), np.array([s * 40, 92, 0.0]), 6.0)
    bracer &= binary_dilation(body, iterations=2)
    garment = suit | boots | bracer
    return body, garment, np.array([xs[0], ys[0], zs[0]]), res


def garment_color(p: np.ndarray) -> np.ndarray:
    """Procedural outfit print (RGB) so the texture has detail to compare."""
    s = (np.sin(p[:, 0] * 0.9) + np.sin(p[:, 1] * 0.7 + p[:, 2])) * 0.5
    base = np.array([96, 58, 150.0])
    accent = np.array([40, 200, 210.0])
    t = (s > 0.55).astype(np.float64)[:, None]
    return base * (1 - t) + accent * t


def build_figure(textured: bool = True, tex_size: int = 2048):
    body, garment, origin, sp = figure_occupancy()
    occ = body | garment
    V, T = mf.surface_nets(occ, sp, smooth=3)
    V = V + origin
    m = mf.orient_outward(mf.Mesh(V, T.astype(np.int64)))
    # ground truth: step half a voxel inside the surface from every face centre and ask the garment grid
    cen = m.V[m.F].mean(1)
    inner = cen - mf.face_normals(m.V, m.F) * (0.6 * sp)
    gi = np.clip(np.round((inner - origin) / sp).astype(int), 0, np.array(occ.shape) - 1)
    face_is_garment = garment[gi[:, 0], gi[:, 1], gi[:, 2]]
    vi = np.clip(np.round((m.V - mf.vertex_normals(m.V, m.F) * (0.6 * sp) - origin) / sp).astype(int), 0, np.array(occ.shape) - 1)
    vg = garment[vi[:, 0], vi[:, 1], vi[:, 2]]
    col = np.where(vg[:, None], garment_color(m.V), 128.0)
    if not textured:
        m.VC = col.astype(np.uint8)
        return m, face_is_garment
    # non-overlapping per-face atlas (like a real image-to-3D unwrap: every triangle owns its texels)
    nf = m.nf
    g = int(math.ceil(math.sqrt(nf)))
    cell = 1.0 / g
    fi = np.arange(nf)
    cu, cv_ = (fi % g) * cell, (fi // g) * cell
    pad = cell * 0.08
    tri_uv = np.stack([np.stack([cu + pad, cv_ + pad], 1), np.stack([cu + cell - pad, cv_ + pad], 1), np.stack([cu + pad, cv_ + cell - pad], 1)], 1)
    V2 = m.V[m.F].reshape(-1, 3)
    F = np.arange(nf * 3).reshape(nf, 3)
    UV2 = tri_uv.reshape(-1, 2)
    m2 = mf.Mesh(V2, F, UV2)
    P2 = np.stack([UV2[:, 0] * tex_size, (1 - UV2[:, 1]) * tex_size], 1)
    fid, _, bary = mf.raster(P2, np.zeros(len(V2)), F, tex_size, tex_size)
    hit = fid >= 0
    pos = np.einsum("ij,ijk->ik", bary[hit], V2[F[fid[hit]]])
    is_g = face_is_garment[fid[hit]]
    tex = np.full((tex_size, tex_size, 3), 128, np.uint8)
    c = np.where(is_g[:, None], garment_color(pos), 128.0)
    tex[hit] = c.astype(np.uint8)
    m2.tex = tex
    return m2, face_is_garment


def render_photo(m: mf.Mesh, face_garment: np.ndarray, view: str, size: int = 700, sharp: bool = True):
    """'Photo' of the figure + labels (garment / skin) like the skin-stripped reference would give."""
    V0 = m.V - (m.V.max(0) + m.V.min(0)) / 2
    ext = max(np.ptp(V0[:, 0]), np.ptp(V0[:, 1]), np.ptp(V0[:, 2]))
    cam = mf.Cam(view, size * 0.86 / ext, size / 2, size / 2, size, size)
    mm = mf.Mesh(V0, m.F, m.UV, m.tex, m.VC)
    rgba = mf.render_color(mm, cam, shade=True)
    fid, _, bary = mf.render_ids(mm, cam)
    if sharp and m.UV is not None:
        # sharp print in the 'photo' (the 3D texture is blurred) so re-projection has something to recover
        hit = fid >= 0
        pos = np.einsum("ij,ijk->ik", bary[hit], (V0 + (m.V.max(0) + m.V.min(0)) / 2)[m.F[fid[hit]]])
        g = face_garment[fid[hit]]
        col = np.where(g[:, None], garment_color(pos), 128.0)
        out = rgba[..., :3].copy()
        out[hit] = col.astype(np.uint8)
        rgba[..., :3] = out
    labels = np.zeros((size, size), np.uint8)
    hit = fid >= 0
    labels[hit] = np.where(face_garment[fid[hit]], mf.GARMENT, mf.SKIN)
    bg = np.full((size, size, 3), 225, np.uint8)
    a = (rgba[..., 3:] > 0)
    rgb = np.where(a, rgba[..., :3], bg)
    return {"name": view, "view": view, "rgb": rgb.astype(np.uint8), "mask": hit, "labels": labels}


def as_trellis(m: mf.Mesh, rot_x_deg: float = -90.0, scale: float = 1 / 178.0, shift=(0.03, -0.02, 0.01)) -> mf.Mesh:
    a = math.radians(rot_x_deg)
    R = np.array([[1, 0, 0], [0, math.cos(a), -math.sin(a)], [0, math.sin(a), math.cos(a)]])
    out = m.copy()
    out.V = (m.V - m.V.mean(0)) @ R.T * scale + np.array(shift)
    return out
