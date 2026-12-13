#!/usr/bin/env python3
"""
QUALIA MESH FORGE
=================
Turns raw image-to-3D output (Trellis / TRELLIS.2 / Hunyuan3D / any .glb) into clean game and ZBrush assets.

Garments ("as worn", the default when the picture shows the outfit on a body)
    The reference is skin-stripped (skin -> grey, hair -> grey) so the 3D model is body + outfit. Every view we have
    (front, plus back / side from a turnaround sheet) is projected onto the mesh: faces that sit where the picture
    shows skin or hair are body, faces that sit on fabric are garment. Hidden faces are decided by colour and
    surface connectivity. The body is deleted, so the outfit keeps exactly the openings and cut-outs of the picture
    (no inserts where skin should show), and is split into its separate pieces.

Garments ("isolated", for single-piece product shots)
    Faces seen through transparent / background pixels (keyholes, gaps, junk outside the silhouette) are carved away,
    and the flat caps Trellis puts over neck, hem, sleeve and leg openings are removed with slot-aware rules.

Then, for both
    thin shell     the single-layer surface is thickened inward (real hem thickness, watertight, game ready)
    closed         every opening filled -> watertight volume for ZBrush (DynaMesh / ZRemesher)
    sharp texture  the original picture is projected back onto the faces it shows, so prints stay crisp
    game LOD       quadric decimation that keeps UVs
    previews       front / three-quarter / back renders and a JSON quality report

Hard-surface props / weapons
    clean, align to the photo, re-project the photo, decimate, close; plus visual-hull and relief builders that need
    no AI at all (several photos of the same object -> one solid mesh).

Only numpy + OpenCV are required; trimesh (GLB I/O), scipy (graphs) and fast-simplification (LOD) are used when
installed (START_QUALIA_STUDIO.bat installs them).
"""
from __future__ import annotations

import io
import json
import math
import struct
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import cv2
import numpy as np

try:
    import scipy.sparse as sp
    from scipy.sparse.csgraph import connected_components as _cc
except Exception:  # pragma: no cover
    sp = None  # type: ignore
    _cc = None  # type: ignore

BG, GARMENT, SKIN, HAIR = 0, 1, 2, 3
CLASS_NAMES = ["background", "garment", "skin", "hair"]

# slot -> which openings Trellis typically caps (used by the isolated-garment cap remover)
SLOT_FAMILY = {
    "Outer_Top": "top", "Mid_Top": "top", "Inner_Top": "top", "Undergarments": "top",
    "Outer_Bottom": "bottom", "Inner_Bottom": "bottom", "Footwear": "shoe", "Masks_Neck": "neck",
    "Artifacts_Jewelry": "solid", "Weapon": "solid",
}
# body bands (fraction of figure height, feet = 0) used to name the pieces of a worn outfit
SLOT_BANDS = {
    "Footwear": (0.0, 0.10), "Inner_Bottom": (0.08, 0.48), "Outer_Bottom": (0.30, 0.56),
    "Mid_Top": (0.50, 0.80), "Masks_Neck": (0.80, 0.93),
}


# ─────────────────────────────────────────────────────────────────────────────
# Mesh container + I/O
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class Mesh:
    V: np.ndarray                      # (n,3) float64 positions
    F: np.ndarray                      # (m,3) int64 triangles
    UV: Optional[np.ndarray] = None    # (n,2) float, v up (trimesh / OpenGL convention)
    tex: Optional[np.ndarray] = None   # (h,w,3) uint8 RGB base colour texture
    VC: Optional[np.ndarray] = None    # (n,3) uint8 RGB vertex colours
    name: str = "mesh"
    meta: dict = field(default_factory=dict)

    def copy(self) -> "Mesh":
        return Mesh(self.V.copy(), self.F.copy(), None if self.UV is None else self.UV.copy(), self.tex,
                    None if self.VC is None else self.VC.copy(), self.name, dict(self.meta))

    @property
    def nf(self) -> int:
        return int(len(self.F))

    def subset(self, keep: np.ndarray) -> "Mesh":
        """Keep the faces where keep is True and drop vertices nothing uses any more."""
        keep = np.asarray(keep, bool)
        F = self.F[keep]
        used = np.zeros(len(self.V), bool)
        used[F.ravel()] = True
        remap = -np.ones(len(self.V), np.int64)
        remap[used] = np.arange(int(used.sum()))
        return Mesh(self.V[used], remap[F], None if self.UV is None else self.UV[used], self.tex,
                    None if self.VC is None else self.VC[used], self.name, dict(self.meta))


def _trimesh():
    import trimesh  # noqa: WPS433 (optional dependency)
    return trimesh


def load_mesh(src: Any, ext: str = ".glb") -> Mesh:
    """Load .glb/.gltf/.obj/.ply/.fbx(not supported by trimesh) from a path or bytes into one Mesh."""
    tm = _trimesh()
    if isinstance(src, (str, Path)):
        p = Path(src)
        scene = tm.load(str(p), force="scene", process=False)
        name = p.stem
    else:
        scene = tm.load(io.BytesIO(src), file_type=ext.strip("."), force="scene", process=False)
        name = "mesh"
    geoms = []
    for node in scene.graph.nodes_geometry:
        T, gname = scene.graph[node]
        g = scene.geometry[gname]
        if not isinstance(g, tm.Trimesh) or len(g.faces) == 0:
            continue
        g = g.copy()
        g.apply_transform(T)
        geoms.append(g)
    if not geoms:
        raise ValueError("the file contains no triangle mesh")
    textured = [g for g in geoms if _texture_of(g) is not None]
    if len(geoms) > 1:
        # keep every part; parts without a texture get their material colour baked into the atlas-less path
        if len(textured) == len(geoms):
            try:
                g = tm.util.concatenate(geoms)
            except Exception:
                g = max(geoms, key=lambda x: len(x.faces))
        else:
            g = tm.util.concatenate([_as_vertex_colour(x) for x in geoms])
    else:
        g = geoms[0]
    V = np.asarray(g.vertices, np.float64)
    F = np.asarray(g.faces, np.int64)
    m = Mesh(V, F, name=name)
    tex = _texture_of(g)
    if tex is not None:
        m.UV = np.asarray(g.visual.uv, np.float64)
        m.tex = tex
    else:
        try:
            vc = np.asarray(g.visual.vertex_colors)[:, :3]
            if vc.shape[0] == len(V) and not np.all(vc == vc[0]):
                m.VC = vc.astype(np.uint8)
            elif vc.shape[0] == len(V):
                m.VC = vc.astype(np.uint8)
        except Exception:
            pass
    return m


def _texture_of(g) -> Optional[np.ndarray]:
    vis = getattr(g, "visual", None)
    if vis is None or getattr(vis, "kind", None) != "texture" or getattr(vis, "uv", None) is None:
        return None
    mat = getattr(vis, "material", None)
    img = getattr(mat, "baseColorTexture", None) or getattr(mat, "image", None)
    if img is None:
        return None
    arr = np.asarray(img.convert("RGB"))
    fac = getattr(mat, "baseColorFactor", None)
    if fac is not None:
        f = np.asarray(fac, np.float64).ravel()[:3]
        if f.max() > 1.0:
            f = f / 255.0
        if np.any(f < 0.999):
            arr = np.clip(arr.astype(np.float64) * f, 0, 255).astype(np.uint8)
    return arr


def _as_vertex_colour(g):
    try:
        g = g.copy()
        g.visual = g.visual.to_color()
    except Exception:
        pass
    return g


def save_glb(m: Mesh, path: Path, double_sided: bool = False, roughness: float = 0.65, metallic: float = 0.0) -> Path:
    tm = _trimesh()
    from PIL import Image
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if m.UV is not None and m.tex is not None:
        mat = tm.visual.material.PBRMaterial(baseColorTexture=Image.fromarray(m.tex), metallicFactor=metallic, roughnessFactor=roughness,
                                             doubleSided=double_sided, name=m.name + "_mat")
        vis = tm.visual.TextureVisuals(uv=m.UV, material=mat)
    elif m.VC is not None:
        vis = tm.visual.ColorVisuals(vertex_colors=np.concatenate([m.VC, np.full((len(m.VC), 1), 255, np.uint8)], 1))
    else:
        vis = None
    t = tm.Trimesh(vertices=m.V, faces=m.F, visual=vis, process=False)
    path.write_bytes(t.export(file_type="glb"))
    return path


def save_obj(m: Mesh, path: Path, with_texture: bool = True) -> Path:
    """Plain OBJ (+MTL +PNG) that ZBrush, Blender, Maya and Marvelous all open."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    out = io.StringIO()
    use_tex = with_texture and m.UV is not None and m.tex is not None
    if use_tex:
        out.write(f"mtllib {path.stem}.mtl\nusemtl {path.stem}\n")
    np.savetxt(out, m.V, fmt="v %.6f %.6f %.6f")
    if use_tex:
        np.savetxt(out, m.UV, fmt="vt %.6f %.6f")
        f1 = m.F + 1
        np.savetxt(out, np.stack([f1[:, 0], f1[:, 0], f1[:, 1], f1[:, 1], f1[:, 2], f1[:, 2]], 1), fmt="f %d/%d %d/%d %d/%d")
        cv2.imwrite(str(path.with_suffix(".png")), cv2.cvtColor(m.tex, cv2.COLOR_RGB2BGR))
        path.with_suffix(".mtl").write_text(f"newmtl {path.stem}\nKd 1 1 1\nmap_Kd {path.stem}.png\n", encoding="utf-8")
    else:
        np.savetxt(out, m.F + 1, fmt="f %d %d %d")
    path.write_text(out.getvalue(), encoding="utf-8")
    return path


# ─────────────────────────────────────────────────────────────────────────────
# Geometry helpers
# ─────────────────────────────────────────────────────────────────────────────

def bbox_diag(V: np.ndarray) -> float:
    return float(np.linalg.norm(V.max(0) - V.min(0))) or 1.0


def weld_ids(V: np.ndarray, tol: Optional[float] = None) -> np.ndarray:
    """Map every vertex to a welded id (vertices split only for UV seams share an id)."""
    tol = tol or bbox_diag(V) * 1e-6
    q = np.round(V / tol).astype(np.int64)
    _, inv = np.unique(q, axis=0, return_inverse=True)
    return inv.ravel()


def face_normals(V: np.ndarray, F: np.ndarray, unit: bool = True) -> np.ndarray:
    n = np.cross(V[F[:, 1]] - V[F[:, 0]], V[F[:, 2]] - V[F[:, 0]])
    if unit:
        n = n / (np.linalg.norm(n, axis=1, keepdims=True) + 1e-20)
    return n


def face_areas(V: np.ndarray, F: np.ndarray) -> np.ndarray:
    return 0.5 * np.linalg.norm(face_normals(V, F, unit=False), axis=1)


def vertex_normals(V: np.ndarray, F: np.ndarray, wid: Optional[np.ndarray] = None) -> np.ndarray:
    """Area-weighted normals, shared across UV seams when wid is given."""
    fn = face_normals(V, F, unit=False)
    ids = F if wid is None else wid[F]
    n_ids = int(ids.max()) + 1
    acc = np.zeros((n_ids, 3))
    for k in range(3):
        np.add.at(acc, ids[:, k], fn)
    acc /= (np.linalg.norm(acc, axis=1, keepdims=True) + 1e-20)
    return acc if wid is None else acc[wid]


class Topo:
    """Welded edge/face topology for analysis. Faces stay index-compatible with the Mesh."""

    def __init__(self, m: Mesh) -> None:
        self.wid = weld_ids(m.V)
        self.Fw = self.wid[m.F]
        nf = len(self.Fw)
        he = np.concatenate([self.Fw[:, [0, 1]], self.Fw[:, [1, 2]], self.Fw[:, [2, 0]]])   # half-edges, face-major blocks
        self.he = he
        self.he_face = np.tile(np.arange(nf), 3)
        key = np.sort(he, axis=1)
        self.ekey, self.he_edge, self.ecount = np.unique(key, axis=0, return_inverse=True, return_counts=True)
        self.he_edge = self.he_edge.ravel()
        # face adjacency across manifold edges
        order = np.argsort(self.he_edge, kind="stable")
        e_sorted = self.he_edge[order]
        f_sorted = self.he_face[order]
        two = self.ecount[e_sorted] == 2
        idx = np.nonzero(two)[0]
        first = idx[np.r_[True, e_sorted[idx[1:]] != e_sorted[idx[:-1]]]] if len(idx) else idx
        self.adj = np.stack([f_sorted[first], f_sorted[first + 1]], 1) if len(first) else np.zeros((0, 2), np.int64)
        self.nf = nf

    def boundary_halfedges(self) -> np.ndarray:
        return np.nonzero(self.ecount[self.he_edge] == 1)[0]

    def components(self, faces_mask: Optional[np.ndarray] = None) -> np.ndarray:
        """Connected components of faces (over manifold edges)."""
        adj = self.adj
        if faces_mask is not None:
            adj = adj[faces_mask[adj[:, 0]] & faces_mask[adj[:, 1]]]
        if sp is None:
            return _components_python(self.nf, adj)
        A = sp.coo_matrix((np.ones(len(adj)), (adj[:, 0], adj[:, 1])), shape=(self.nf, self.nf))
        _, lab = _cc(A, directed=False)
        return lab

    def inconsistent_fraction(self) -> float:
        """Share of manifold edges whose two faces walk them in the same direction (bad winding)."""
        b = self.he_edge
        same = np.zeros(len(self.ekey), np.int64)
        fwd = self.he[:, 0] < self.he[:, 1]
        np.add.at(same, b, np.where(fwd, 1, -1))
        man = self.ecount == 2
        return float((np.abs(same[man]) == 2).mean()) if man.any() else 0.0


def _components_python(nf: int, adj: np.ndarray) -> np.ndarray:
    parent = np.arange(nf)

    def find(a: int) -> int:
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a
    for a, b in adj:
        ra, rb = find(int(a)), find(int(b))
        if ra != rb:
            parent[ra] = rb
    return np.array([find(i) for i in range(nf)])


def boundary_loops(m: Mesh, topo: Optional[Topo] = None) -> list[np.ndarray]:
    """Boundary loops as arrays of ORIGINAL vertex ids (one per welded vertex), in face winding order."""
    topo = topo or Topo(m)
    bh = topo.boundary_halfedges()
    if len(bh) == 0:
        return []
    face = topo.he_face[bh]
    k = bh // topo.nf          # which edge of the face (0: v0->v1, 1: v1->v2, 2: v2->v0)
    a_orig = m.F[face, k]
    b_orig = m.F[face, (k + 1) % 3]
    aw, bw = topo.wid[a_orig], topo.wid[b_orig]
    nxt: dict[int, list[int]] = {}
    for i, a in enumerate(aw.tolist()):
        nxt.setdefault(a, []).append(i)
    used = np.zeros(len(bh), bool)
    loops: list[np.ndarray] = []
    for s in range(len(bh)):
        if used[s]:
            continue
        loop = []
        e = s
        guard = 0
        while not used[e] and guard < len(bh) + 2:
            used[e] = True
            loop.append(int(a_orig[e]))
            cand = [c for c in nxt.get(int(bw[e]), []) if not used[c]]
            if not cand:
                break
            e = cand[0]
            guard += 1
        if len(loop) >= 3:
            loops.append(np.array(loop, np.int64))
    return loops


def orient_outward(m: Mesh) -> Mesh:
    """Make the winding consistent and the normals point outwards."""
    topo = Topo(m)
    if topo.inconsistent_fraction() > 0.01:
        try:
            tm = _trimesh()
            t = tm.Trimesh(m.V, m.F, process=False)
            tm.repair.fix_winding(t)
            m = Mesh(m.V, np.asarray(t.faces, np.int64), m.UV, m.tex, m.VC, m.name, m.meta)
            topo = Topo(m)
        except Exception:
            pass
    lab = topo.components()
    c = m.V.mean(0)
    v0, v1, v2 = m.V[m.F[:, 0]] - c, m.V[m.F[:, 1]] - c, m.V[m.F[:, 2]] - c
    vol = np.einsum("ij,ij->i", v0, np.cross(v1, v2))
    per = np.bincount(lab, weights=vol)
    flip = per[lab] < 0
    if flip.any():
        F = m.F.copy()
        F[flip] = F[flip][:, ::-1]
        m = Mesh(m.V, F, m.UV, m.tex, m.VC, m.name, m.meta)
    return m


def clean(m: Mesh, min_island: float = 0.002) -> Mesh:
    """Drop degenerate faces, duplicate faces and floating specks (by area share)."""
    A = face_areas(m.V, m.F)
    keep = A > (bbox_diag(m.V) ** 2) * 1e-14
    topo_w = weld_ids(m.V)[m.F]
    s = np.sort(topo_w, axis=1)
    _, first = np.unique(s, axis=0, return_index=True)
    dup = np.ones(len(m.F), bool)
    dup[first] = False
    keep &= ~dup
    m = m.subset(keep)
    if min_island > 0 and m.nf:
        m = drop_islands(m, min_island)
    return m


def drop_islands(m: Mesh, min_share: float) -> Mesh:
    topo = Topo(m)
    lab = topo.components()
    A = face_areas(m.V, m.F)
    per = np.bincount(lab, weights=A)
    keep = per[lab] >= per.sum() * min_share
    return m.subset(keep) if not keep.all() else m


# ─────────────────────────────────────────────────────────────────────────────
# Software rasterizer (z-buffer, face ids, barycentrics) - vectorised numpy
# ─────────────────────────────────────────────────────────────────────────────

_LAT: dict[int, np.ndarray] = {}


def _lattice(n: int) -> np.ndarray:
    if n not in _LAT:
        i, j = np.meshgrid(np.arange(n + 1), np.arange(n + 1), indexing="ij")
        keep = (i + j) <= n
        a, b = i[keep] / n, j[keep] / n
        _LAT[n] = np.stack([1 - a - b, a, b], 1).astype(np.float32)
    return _LAT[n]


def raster(P2: np.ndarray, Z: np.ndarray, F: np.ndarray, W: int, H: int, faces: Optional[np.ndarray] = None,
           step: float = 0.55, chunk: int = 4_000_000) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Rasterize triangles given per-vertex pixel coords P2 (x right, y down; pixel x covers [x, x+1)) and depth Z
    (smaller = closer). Returns (face id image, depth image, barycentric image)."""
    if faces is None:
        faces = np.arange(len(F))
    faces = np.asarray(faces)
    zbuf = np.full(H * W, np.inf, np.float32)
    fbuf = np.full(H * W, -1, np.int64)
    bbuf = np.zeros((H * W, 3), np.float32)
    if len(faces) == 0:
        return fbuf.reshape(H, W), zbuf.reshape(H, W), bbuf.reshape(H, W, 3)
    T = P2[F[faces]].astype(np.float32)          # (k,3,2)
    TZ = Z[F[faces]].astype(np.float32)          # (k,3)
    # cull faces fully outside the image
    mn, mx = T.min(1), T.max(1)
    inside = (mx[:, 0] >= 0) & (mx[:, 1] >= 0) & (mn[:, 0] < W) & (mn[:, 1] < H)
    faces, T, TZ = faces[inside], T[inside], TZ[inside]
    if len(faces) == 0:
        return fbuf.reshape(H, W), zbuf.reshape(H, W), bbuf.reshape(H, W, 3)
    L = np.maximum.reduce([np.linalg.norm(T[:, 0] - T[:, 1], axis=1), np.linalg.norm(T[:, 1] - T[:, 2], axis=1), np.linalg.norm(T[:, 2] - T[:, 0], axis=1)])
    n_of = np.clip(np.ceil(L / step), 1, 4096).astype(np.int64)
    for n in np.unique(n_of):
        grp = np.nonzero(n_of == n)[0]
        lat = _lattice(int(n))
        per = max(1, chunk // len(lat))
        for s in range(0, len(grp), per):
            g = grp[s:s + per]
            pts = np.einsum("kj,gjd->gkd", lat, T[g])          # (g,k,2)
            zz = np.einsum("kj,gj->gk", lat, TZ[g])
            px = np.floor(pts[..., 0]).astype(np.int64)
            py = np.floor(pts[..., 1]).astype(np.int64)
            ok = (px >= 0) & (px < W) & (py >= 0) & (py < H)
            gi, ki = np.nonzero(ok)
            if len(gi) == 0:
                continue
            pix = py[gi, ki] * W + px[gi, ki]
            z = zz[gi, ki]
            o = np.lexsort((z, pix))
            pix, z, gi, ki = pix[o], z[o], gi[o], ki[o]
            first = np.r_[True, pix[1:] != pix[:-1]]
            pix, z, gi, ki = pix[first], z[first], gi[first], ki[first]
            better = z < zbuf[pix]
            pix, z, gi, ki = pix[better], z[better], gi[better], ki[better]
            zbuf[pix] = z
            fbuf[pix] = faces[g[gi]]
            bbuf[pix] = lat[ki]
    return fbuf.reshape(H, W), zbuf.reshape(H, W), bbuf.reshape(H, W, 3)


# ─────────────────────────────────────────────────────────────────────────────
# Cameras (orthographic views of the canonical frame: +Y up, +Z towards the front camera)
# ─────────────────────────────────────────────────────────────────────────────

def rot_y(deg: float) -> np.ndarray:
    a = math.radians(deg)
    c, s = math.cos(a), math.sin(a)
    return np.array([[c, 0, s], [0, 1, 0], [-s, 0, c]])


VIEW_ROT = {"front": rot_y(0), "back": rot_y(180), "left": rot_y(90), "right": rot_y(-90)}
# "right" = camera on the +X side of the object (it sees the object's +X flank)


@dataclass
class Cam:
    view: str
    s: float          # pixels per unit
    tx: float
    ty: float
    W: int
    H: int

    def project(self, V: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        Q = V @ VIEW_ROT[self.view].T
        P2 = np.stack([self.s * Q[:, 0] + self.tx, -self.s * Q[:, 1] + self.ty], 1)
        return P2, -Q[:, 2]

    def dir(self) -> np.ndarray:
        """Unit vector from the object towards this camera (canonical frame)."""
        return VIEW_ROT[self.view].T @ np.array([0.0, 0.0, 1.0])

    def scaled(self, k: float) -> "Cam":
        return Cam(self.view, self.s * k, self.tx * k, self.ty * k, max(1, int(round(self.W * k))), max(1, int(round(self.H * k))))


def render_ids(m: Mesh, cam: Cam, faces: Optional[np.ndarray] = None):
    P2, Z = cam.project(m.V)
    return raster(P2, Z, m.F, cam.W, cam.H, faces)


def _cube_rotations() -> list[np.ndarray]:
    out = []
    for perm in ([0, 1, 2], [0, 2, 1], [1, 0, 2], [1, 2, 0], [2, 0, 1], [2, 1, 0]):
        for sx in (1, -1):
            for sy in (1, -1):
                for sz in (1, -1):
                    R = np.zeros((3, 3))
                    R[0, perm[0]], R[1, perm[1]], R[2, perm[2]] = sx, sy, sz
                    if np.linalg.det(R) > 0:
                        out.append(R)
    # put the upright ones (Y stays Y) first: Trellis / glTF are Y-up
    out.sort(key=lambda R: 0 if R[1, 1] == 1 else 1)
    return out


def _fit_cam(Pv: np.ndarray, mask_bbox: tuple[int, int, int, int], view: str, W: int, H: int, mode: str) -> Cam:
    """Orthographic cam that maps the projected bbox of already-rotated points Pv onto the mask bbox."""
    Q = Pv @ VIEW_ROT[view].T
    x0, x1 = Q[:, 0].min(), Q[:, 0].max()
    y0, y1 = Q[:, 1].min(), Q[:, 1].max()
    bx0, by0, bx1, by1 = mask_bbox
    sh = (by1 - by0) / max(y1 - y0, 1e-9)
    sw = (bx1 - bx0) / max(x1 - x0, 1e-9)
    s = sh if mode == "h" else (sw if mode == "w" else math.sqrt(sh * sw))
    tx = (bx0 + bx1) / 2.0 - s * (x0 + x1) / 2.0
    ty = (by0 + by1) / 2.0 + s * (y0 + y1) / 2.0
    return Cam(view, s, tx, ty, W, H)


def _iou(a: np.ndarray, b: np.ndarray) -> float:
    u = np.logical_or(a, b).sum()
    return float(np.logical_and(a, b).sum() / u) if u else 0.0


def _mask_bbox(mask: np.ndarray) -> tuple[int, int, int, int]:
    ys, xs = np.nonzero(mask)
    return int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1


def _splat_silhouette(pts: np.ndarray, cam: "Cam") -> np.ndarray:
    """Fast silhouette from dense surface points (vertices + face centres) - used for alignment search."""
    P2, _ = cam.project(pts)
    x = np.floor(P2[:, 0]).astype(np.int64)
    y = np.floor(P2[:, 1]).astype(np.int64)
    ok = (x >= 0) & (x < cam.W) & (y >= 0) & (y < cam.H)
    img = np.zeros((cam.H, cam.W), np.uint8)
    img[y[ok], x[ok]] = 1
    img = cv2.morphologyEx(img, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
    return img > 0


def _surface_points(m: "Mesh", V: np.ndarray, cap: int = 400_000) -> np.ndarray:
    F = m.F if m.nf <= cap else m.F[np.linspace(0, m.nf - 1, cap).astype(np.int64)]
    tri = V[F]
    pts = [V, tri.mean(1)]
    big = face_areas(V, F) > np.percentile(face_areas(V, F), 90) if len(F) > 10 else np.ones(len(F), bool)
    lat = _lattice(4)
    pts.append(np.einsum("kj,gjd->gkd", lat, tri[big]).reshape(-1, 3))
    return np.concatenate(pts)


def align_to_views(m: Mesh, views: list[dict], log=None) -> tuple[np.ndarray, dict[str, Cam], dict[str, float]]:
    """Find the rotation R (applied as V @ R.T) that puts the mesh in the canonical frame of the FRONT view
    (best silhouette IoU, colour breaks front/back ties), plus a camera per view.
    views: [{"view": "front"|"back"|"left"|"right", "mask": bool HxW (object silhouette), "rgb": HxWx3 RGB (optional)}]"""
    front = next((v for v in views if v["view"] == "front"), views[0])
    H, W = front["mask"].shape
    k = min(1.0, 200.0 / max(H, W))
    small = cv2.resize(front["mask"].astype(np.uint8), (max(8, int(W * k)), max(8, int(H * k))), interpolation=cv2.INTER_AREA) > 0
    sb = _mask_bbox(small)
    cands = []
    Vc = m.V - (m.V.max(0) + m.V.min(0)) / 2.0
    S = _surface_points(m, Vc)
    for R in _cube_rotations():
        Pv = Vc @ R.T
        Sv = S @ R.T
        best = (-1.0, None)
        for mode in ("h", "w", "g"):
            cam = _fit_cam(Pv, sb, front["view"], small.shape[1], small.shape[0], mode)
            iou = _iou(_splat_silhouette(Sv, cam), small)
            if iou > best[0]:
                best = (iou, cam)
        cands.append((best[0], R, best[1]))
    cands.sort(key=lambda c: -c[0])
    top = [c for c in cands if c[0] >= cands[0][0] - 0.04][:6]
    rgb = front.get("rgb")
    if len(top) > 1 and rgb is not None and (m.tex is not None or m.VC is not None):
        rgb_s = cv2.resize(rgb, (small.shape[1], small.shape[0]), interpolation=cv2.INTER_AREA).astype(np.float32)
        scored = []
        for iou, R, cam in top:
            Pv = Vc @ R.T
            col = render_color(Mesh(Pv, m.F, m.UV, m.tex, m.VC), cam, shade=False)
            both = (col[..., 3] > 0) & small
            err = float(np.abs(col[..., :3].astype(np.float32) - rgb_s)[both].mean()) if both.any() else 999.0
            scored.append((err - 200.0 * iou, iou, R, cam))
        scored.sort(key=lambda c: c[0])
        _, iou0, R0, _ = scored[0]
    else:
        iou0, R0, _ = top[0]
    # refine the front camera at full resolution, then fit the other views
    Vr = Vc @ R0.T
    Sr = S @ R0.T
    cams: dict[str, Cam] = {}
    scores: dict[str, float] = {}
    for v in views:
        mask = v["mask"]
        h, w = mask.shape
        kk = min(1.0, 400.0 / max(h, w))
        ms = cv2.resize(mask.astype(np.uint8), (max(8, int(w * kk)), max(8, int(h * kk))), interpolation=cv2.INTER_AREA) > 0
        views_try = [v["view"]] if v["view"] in ("front", "back") else ["left", "right"]
        best = (-1.0, None)
        for vv in views_try:
            for mode in ("h", "w", "g"):
                cam = _fit_cam(Vr, _mask_bbox(ms), vv, ms.shape[1], ms.shape[0], mode)
                for ds in (0.97, 1.0, 1.03):
                    c2 = Cam(cam.view, cam.s * ds, cam.tx + (1 - ds) * (ms.shape[1] / 2.0), cam.ty + (1 - ds) * (ms.shape[0] / 2.0), cam.W, cam.H)
                    iou = _iou(_splat_silhouette(Sr, c2), ms)
                    if iou > best[0]:
                        best = (iou, c2)
        cam = best[1].scaled(1.0 / kk)
        cam.W, cam.H = w, h
        cams[v["name"] if "name" in v else v["view"]] = cam
        scores[v.get("name", v["view"])] = round(best[0], 4)
    T = np.eye(4)
    T[:3, :3] = R0
    T[:3, 3] = -(R0 @ ((m.V.max(0) + m.V.min(0)) / 2.0))
    if log:
        log(f"aligned mesh to {len(views)} view(s): IoU " + ", ".join(f"{k} {v:.2f}" for k, v in scores.items()))
    return T, cams, scores


def apply_T(m: Mesh, T: np.ndarray) -> Mesh:
    out = m.copy()
    out.V = m.V @ T[:3, :3].T + T[:3, 3]
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Colour sampling and rendering
# ─────────────────────────────────────────────────────────────────────────────

def remap_points(img: np.ndarray, x: np.ndarray, y: np.ndarray, border=cv2.BORDER_REPLICATE) -> np.ndarray:
    """Bilinear lookup of img at float pixel coords (any number of points; works around OpenCV's 32k limit)."""
    n = len(x)
    if n == 0:
        return np.zeros((0,) + img.shape[2:], img.dtype)
    cols = 1024
    rows = (n + cols - 1) // cols
    pad = rows * cols - n
    xx = np.concatenate([x.astype(np.float32), np.zeros(pad, np.float32)]).reshape(rows, cols)
    yy = np.concatenate([y.astype(np.float32), np.zeros(pad, np.float32)]).reshape(rows, cols)
    out = []
    for r0 in range(0, rows, 16000):
        out.append(cv2.remap(img, xx[r0:r0 + 16000], yy[r0:r0 + 16000], cv2.INTER_LINEAR, borderMode=border))
    o = np.concatenate(out, 0)
    return o.reshape((rows * cols,) + img.shape[2:])[:n]


def sample_tex(tex: np.ndarray, uv: np.ndarray) -> np.ndarray:
    h, w = tex.shape[:2]
    x = (np.mod(uv[:, 0], 1.0) * w - 0.5).astype(np.float32)
    y = ((1.0 - np.mod(uv[:, 1], 1.0)) * h - 0.5).astype(np.float32)
    return remap_points(tex, x, y, cv2.BORDER_WRAP).reshape(-1, 3)


def face_colors(m: Mesh) -> Optional[np.ndarray]:
    """Mean RGB of each face (texture sampled at 4 points, or vertex colours)."""
    if m.UV is not None and m.tex is not None:
        uv = m.UV[m.F]                                  # (f,3,2)
        pts = [uv.mean(1)] + [uv[:, i] * 0.6 + uv.mean(1) * 0.4 for i in range(3)]
        cols = np.mean([sample_tex(m.tex, p).astype(np.float32) for p in pts], axis=0)
        return cols
    if m.VC is not None:
        return m.VC[m.F].astype(np.float32).mean(1)
    return None


def render_color(m: Mesh, cam: Cam, shade: bool = True, faces: Optional[np.ndarray] = None, bg=(0, 0, 0, 0)) -> np.ndarray:
    """RGBA render (RGB order) with texture / vertex colours and simple lambert shading."""
    fid, _, bary = render_ids(m, cam, faces)
    H, W = fid.shape
    out = np.zeros((H, W, 4), np.uint8)
    out[:] = bg
    hit = fid >= 0
    if not hit.any():
        return out
    f = fid[hit]
    b = bary[hit]
    if m.UV is not None and m.tex is not None:
        uv = np.einsum("ij,ijk->ik", b, m.UV[m.F[f]])
        col = sample_tex(m.tex, uv).astype(np.float32)
    elif m.VC is not None:
        col = np.einsum("ij,ijk->ik", b, m.VC[m.F[f]].astype(np.float32))
    else:
        col = np.full((len(f), 3), 190.0, np.float32)
    if shade:
        n = face_normals(m.V, m.F)[f]
        d = cam.dir()
        light = np.array([0.35, 0.55, 0.75]) @ VIEW_ROT[cam.view]  # key light from the camera side
        light /= np.linalg.norm(light)
        lam = np.clip(np.abs(n @ light), 0, 1) * 0.65 + 0.35
        back = (n @ d) < 0
        lam[back] *= 0.55                                           # inside of shells reads darker
        col = col * lam[:, None]
    out[hit, :3] = np.clip(col, 0, 255).astype(np.uint8)
    out[hit, 3] = 255
    return out


def preview_sheet(m: Mesh, size: int = 512, title: str = "", views: tuple[str, ...] = ("front", "q34", "right", "back")) -> np.ndarray:
    """Contact sheet of renders around the mesh (BGR, for PNG)."""
    V0 = m.V - (m.V.max(0) + m.V.min(0)) / 2.0
    ext = max(np.ptp(V0[:, 0]), np.ptp(V0[:, 1]), np.ptp(V0[:, 2])) or 1.0
    tiles = []
    for v in views:
        if v == "q34":
            mm = Mesh(V0 @ rot_y(-35).T, m.F, m.UV, m.tex, m.VC)
            cam = Cam("front", size * 0.9 / ext, size / 2, size / 2, size, size)
        else:
            mm = Mesh(V0, m.F, m.UV, m.tex, m.VC)
            cam = Cam(v, size * 0.9 / ext, size / 2, size / 2, size, size)
        rgba = render_color(mm, cam)
        tile = np.full((size, size, 3), 236, np.uint8)
        a = rgba[..., 3:4].astype(np.float32) / 255.0
        tile = (tile * (1 - a) + rgba[..., :3] * a).astype(np.uint8)
        tiles.append(cv2.cvtColor(tile, cv2.COLOR_RGB2BGR))
    sheet = np.concatenate(tiles, 1)
    if title:
        cv2.putText(sheet, title, (10, 24), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (40, 40, 40), 1, cv2.LINE_AA)
    return sheet


# ─────────────────────────────────────────────────────────────────────────────
# Labelling faces from the views (garment / skin / hair / background)
# ─────────────────────────────────────────────────────────────────────────────

def view_votes(m: Mesh, cams: dict[str, Cam], views: list[dict], margin_px: int = 2) -> np.ndarray:
    """(faces x 4) votes: how much of each face is seen over each label class in every view."""
    votes = np.zeros((m.nf, 4), np.float64)
    fn = face_normals(m.V, m.F)
    for v in views:
        cam = cams[v.get("name", v["view"])]
        lab = v["labels"]
        fid, _, _ = render_ids(m, cam)
        # pixels right at a class border are unreliable: alignment is never perfect
        sure = np.ones(lab.shape, bool)
        if margin_px > 0:
            k = np.ones((2 * margin_px + 1,) * 2, np.uint8)
            for c in range(4):
                mc = (lab == c).astype(np.uint8)
                edge = cv2.dilate(mc, k) & (1 - cv2.erode(mc, k))
                sure &= edge == 0
        hit = (fid >= 0) & sure
        f = fid[hit]
        c = lab[hit].astype(np.int64)
        facing = np.clip(fn[f] @ cam.dir(), 0.05, 1.0)
        np.add.at(votes, (f, c), facing)
        # faces smaller than a pixel rarely win a pixel: test sample points of every front-facing face against the
        # depth buffer so dense meshes (Trellis exports 200k-1M faces) are observed almost everywhere they are visible
        zimg = _depth_image(m, cam)
        P2, Z = cam.project(m.V)
        tri2, triz = P2[m.F], Z[m.F]
        cand = np.nonzero(fn @ cam.dir() > 0.02)[0]
        tol = 2.0 / max(cam.s, 1e-9) + 0.002 * bbox_diag(m.V)
        for bw in _VOTE_BARY:
            xy = np.einsum("j,fjd->fd", bw, tri2[cand])
            z = triz[cand] @ bw
            xi = np.floor(xy[:, 0]).astype(np.int64)
            yi = np.floor(xy[:, 1]).astype(np.int64)
            ok = (xi >= 0) & (xi < cam.W) & (yi >= 0) & (yi < cam.H)
            fc, xi, yi, z = cand[ok], xi[ok], yi[ok], z[ok]
            vis = (z <= zimg[yi, xi] + tol) & sure[yi, xi]
            fc, xi, yi = fc[vis], xi[vis], yi[vis]
            np.add.at(votes, (fc, lab[yi, xi].astype(np.int64)), 0.5 * np.clip(fn[fc] @ cam.dir(), 0.05, 1.0))
    return votes


_VOTE_BARY = np.array([[1 / 3, 1 / 3, 1 / 3], [0.6, 0.2, 0.2], [0.2, 0.6, 0.2], [0.2, 0.2, 0.6]])


def _depth_image(m: Mesh, cam: "Cam") -> np.ndarray:
    """Z-buffer with holes between sub-pixel faces closed (min filter on the finite depths)."""
    _, z, _ = render_ids(m, cam)
    zf = np.where(np.isfinite(z), z, np.float32(1e30)).astype(np.float32)
    zc = cv2.erode(zf, np.ones((3, 3), np.uint8))          # erode = min: nearest neighbour depth fills pinholes
    return np.where(np.isfinite(z), z, np.where(zc < 1e29, zc, np.inf)).astype(np.float32)


def _despeckle(cls: np.ndarray, topo: Topo, A: np.ndarray, hole_share: float = 0.0012, island_share: float = 0.0006) -> np.ndarray:
    """Noise in Trellis textures leaves pinholes (tiny 'skin' islands inside garment) and specks (tiny garment islands
    on skin). Real cut-outs are far bigger than these thresholds, so they stay open."""
    out = cls.copy()
    g = out == GARMENT
    total = float(A[g].sum()) or float(A.sum())
    for want, share, to in ((False, hole_share, GARMENT), (True, island_share, None)):
        sel = g == want
        lab = topo.components(sel)
        per = np.bincount(lab, weights=np.where(sel, A, 0.0))
        small = sel & (per[lab] < total * share)
        if not small.any():
            continue
        if to is None:
            # garment speck -> the class most of its neighbours have
            a, b = topo.adj[:, 0], topo.adj[:, 1]
            nb = np.zeros((len(out), 4))
            np.add.at(nb, (a, out[b]), 1.0)
            np.add.at(nb, (b, out[a]), 1.0)
            nb[:, GARMENT] = 0
            out[small] = np.where(nb[small].sum(1) > 0, nb[small].argmax(1), SKIN)
        else:
            # only fill a hole that garment surrounds completely (otherwise it is the edge of a real opening)
            a, b = topo.adj[:, 0], topo.adj[:, 1]
            touches_other = np.zeros(len(out), bool)
            for x, y in ((a, b), (b, a)):
                hit = small[x] & ~g[y] & ~small[y]
                touches_other[x[hit]] = True
            bad = np.unique(lab[touches_other])
            fill = small & ~np.isin(lab, bad)
            out[fill] = to
        g = out == GARMENT
    return out


def classify_faces(m: Mesh, votes: np.ndarray, topo: Topo, iters: int = 60, log=None) -> np.ndarray:
    """Every face -> class. Observed faces take their votes; hidden faces are decided by colour prototypes of each
    class (k-means) and smoothed over the surface graph."""
    C = 4
    tot = votes.sum(1)
    obs = tot > 0.5
    share = np.zeros_like(votes)
    share[obs] = votes[obs] / tot[obs, None]
    sure = obs & (share.max(1) >= 0.6)
    obs_lab = share.argmax(1)
    cols = face_colors(m)
    prior = np.full((m.nf, C), 1.0 / C)
    if cols is not None:
        lab = cv2.cvtColor(np.clip(cols, 0, 255).astype(np.uint8).reshape(-1, 1, 3), cv2.COLOR_RGB2LAB).reshape(-1, 3).astype(np.float32)
        protos, pcls = [], []
        for c in range(C):
            sel = np.nonzero(sure & (obs_lab == c))[0]
            if len(sel) < 8:
                continue
            k = int(min(6, max(1, len(sel) // 60)))
            data = lab[sel][:: max(1, len(sel) // 20000)]
            if k > 1 and len(data) > k * 4:
                _, _, cen = cv2.kmeans(data, k, None, (cv2.TERM_CRITERIA_MAX_ITER + cv2.TERM_CRITERIA_EPS, 20, 0.5), 2, cv2.KMEANS_PP_CENTERS)
            else:
                cen = data.mean(0, keepdims=True)
            protos.append(cen)
            pcls += [c] * len(cen)
        if protos:
            P = np.concatenate(protos)
            pcls_a = np.array(pcls)
            d2 = ((lab[:, None, :] - P[None]) ** 2).sum(2)           # (f, protos)
            best = np.full((m.nf, C), np.inf)
            for c in range(C):
                cc = pcls_a == c
                if cc.any():
                    best[:, c] = d2[:, cc].min(1)
            sig = 18.0 ** 2
            prior = np.exp(-(best - best.min(1, keepdims=True)) / (2 * sig))
            prior /= prior.sum(1, keepdims=True)
    P = prior.copy()
    P[sure] = np.eye(C)[obs_lab[sure]]
    if sp is not None and len(topo.adj):
        a, b = topo.adj[:, 0], topo.adj[:, 1]
        if cols is not None:
            dc = np.linalg.norm(lab[a] - lab[b], axis=1)
            w = np.exp(-(dc ** 2) / (2 * 10.0 ** 2)) + 0.02
        else:
            w = np.ones(len(a))
        A = sp.coo_matrix((np.r_[w, w], (np.r_[a, b], np.r_[b, a])), shape=(m.nf, m.nf)).tocsr()
        deg = np.asarray(A.sum(1)).ravel() + 1e-9
        alpha = 0.25 if cols is not None else 0.0
        clamp = np.eye(C)[obs_lab[sure]]
        for _ in range(iters):
            P = alpha * prior + (1 - alpha) * (A @ P) / deg[:, None]
            P[sure] = clamp
    out = _despeckle(P.argmax(1), topo, face_areas(m.V, m.F))
    if log:
        cnt = np.bincount(out, minlength=C)
        log("faces: " + ", ".join(f"{CLASS_NAMES[c]} {cnt[c]}" for c in range(C)) + f" ({int(sure.sum())} seen directly)")
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Surface operations
# ─────────────────────────────────────────────────────────────────────────────

def prune_ragged(m: Mesh, passes: int = 2) -> Mesh:
    """Remove faces hanging on by one edge (two or three boundary edges) left behind by carving."""
    for _ in range(passes):
        topo = Topo(m)
        bnd = topo.ecount[topo.he_edge] == 1
        per_face = np.zeros(m.nf, np.int64)
        np.add.at(per_face, topo.he_face, bnd.astype(np.int64))
        bad = per_face >= 2
        if not bad.any():
            break
        m = m.subset(~bad)
    return m


def smooth_boundaries(m: Mesh, iters: int = 6, lam: float = 0.5, inner_ring: bool = True) -> Mesh:
    """Relax jagged boundary loops (cut edges become clean hems) without shrinking the garment much."""
    topo = Topo(m)
    loops = boundary_loops(m, topo)
    if not loops:
        return m
    wid = topo.wid
    nW = int(wid.max()) + 1
    Pw = np.zeros((nW, 3))
    Pw[wid] = m.V
    on_bnd = np.zeros(nW, bool)
    for loop in loops:
        w = wid[loop]
        on_bnd[w] = True
        if len(w) < 5:
            continue
        for _ in range(iters):
            prev, nxt = np.roll(w, 1), np.roll(w, -1)
            target = (Pw[prev] + Pw[nxt]) / 2.0
            Pw[w] += lam * (target - Pw[w])
            # Taubin-style inflate step so loops do not shrink
            prev_t, nxt_t = Pw[np.roll(w, 1)], Pw[np.roll(w, -1)]
            Pw[w] += -0.53 * lam * ((prev_t + nxt_t) / 2.0 - Pw[w])
    if inner_ring:
        # pull the first interior ring halfway towards its neighbours so the hem has no kinks
        E = topo.ekey
        nb_sum = np.zeros((nW, 3))
        nb_cnt = np.zeros(nW)
        np.add.at(nb_sum, E[:, 0], Pw[E[:, 1]])
        np.add.at(nb_cnt, E[:, 0], 1)
        np.add.at(nb_sum, E[:, 1], Pw[E[:, 0]])
        np.add.at(nb_cnt, E[:, 1], 1)
        touch = np.zeros(nW, bool)
        np.logical_or.at(touch, E[:, 0], on_bnd[E[:, 1]])
        np.logical_or.at(touch, E[:, 1], on_bnd[E[:, 0]])
        ring = touch & ~on_bnd & (nb_cnt > 0)
        Pw[ring] += 0.3 * (nb_sum[ring] / nb_cnt[ring, None] - Pw[ring])
    out = m.copy()
    out.V = Pw[wid]
    return out


def solidify(m: Mesh, thickness: float) -> Mesh:
    """Thicken an open surface inward (against its normals) and close the rims -> watertight thin shell."""
    topo = Topo(m)
    vn = vertex_normals(m.V, m.F, topo.wid)
    n = len(m.V)
    inner_V = m.V - vn * thickness
    V = np.concatenate([m.V, inner_V])
    F_out = m.F
    F_in = m.F[:, ::-1] + n
    bh = topo.boundary_halfedges()
    face = topo.he_face[bh]
    k = bh // topo.nf
    a = m.F[face, k]
    b = m.F[face, (k + 1) % 3]
    rim = np.concatenate([np.stack([b, a, a + n], 1), np.stack([b, a + n, b + n], 1)])
    F = np.concatenate([F_out, F_in, rim])
    UV = None if m.UV is None else np.concatenate([m.UV, m.UV])
    VC = None if m.VC is None else np.concatenate([m.VC, m.VC])
    return Mesh(V, F.astype(np.int64), UV, m.tex, VC, m.name, dict(m.meta, thickness=thickness))


def fill_holes(m: Mesh, loops: Optional[list[np.ndarray]] = None, max_loops: int = 10_000) -> Mesh:
    """Close boundary loops with a centre fan (ZBrush-ready watertight fallback)."""
    loops = boundary_loops(m) if loops is None else loops
    if not loops:
        return m
    V = [m.V]
    F = [m.F]
    UV = [m.UV] if m.UV is not None else None
    VC = [m.VC] if m.VC is not None else None
    n = len(m.V)
    for loop in loops[:max_loops]:
        c = m.V[loop].mean(0)
        V.append(c[None])
        if UV is not None:
            UV.append(m.UV[loop].mean(0, keepdims=True))
        if VC is not None:
            VC.append(m.VC[loop].mean(0, keepdims=True).astype(np.uint8))
        a = loop
        b = np.roll(loop, -1)
        # boundary half-edges run a->b in face order; the patch must walk them b->a
        F.append(np.stack([b, a, np.full(len(a), n)], 1))
        n += 1
    return Mesh(np.concatenate(V), np.concatenate(F).astype(np.int64), None if UV is None else np.concatenate(UV), m.tex,
                None if VC is None else np.concatenate(VC), m.name, m.meta)


def decimate(m: Mesh, target_faces: int) -> Mesh:
    """Quadric decimation that keeps UVs (UV seams are preserved as borders)."""
    if m.nf <= target_faces:
        return m
    try:
        import fast_simplification as fs
    except Exception:
        return m
    has_uv = m.UV is not None
    if has_uv:
        pts, tris, coll = fs.simplify(m.V, m.F.astype(np.int32), target_count=int(target_faces), return_collapses=True, preserve_border=True)
        try:
            _, tris2, mapping = fs.replay_simplification(m.V.astype(np.float64), m.F.astype(np.int32), coll)
            mapping = np.asarray(mapping)
            nn = int(mapping.max()) + 1
            uv = np.zeros((nn, 2))
            cnt = np.zeros(nn)
            np.add.at(uv, mapping, m.UV)
            np.add.at(cnt, mapping, 1)
            uv /= np.maximum(cnt, 1)[:, None]
            pts2 = np.zeros((nn, 3))
            np.add.at(pts2, mapping, m.V)
            pts2 /= np.maximum(cnt, 1)[:, None]
            if len(pts) == nn:
                pts2 = pts
            return Mesh(np.asarray(pts2, np.float64), np.asarray(tris2, np.int64), uv, m.tex, None, m.name, m.meta)
        except Exception:
            return Mesh(np.asarray(pts, np.float64), np.asarray(tris, np.int64), None, None, None, m.name, m.meta)
    wid = weld_ids(m.V)
    first = np.zeros(int(wid.max()) + 1, np.int64)
    first[wid] = np.arange(len(wid))
    Vw = m.V[first]
    pts, tris = fs.simplify(Vw, wid[m.F].astype(np.int32), target_count=int(target_faces))
    return Mesh(np.asarray(pts, np.float64), np.asarray(tris, np.int64), None, None, None, m.name, m.meta)


# ─────────────────────────────────────────────────────────────────────────────
# Isolated garments: carve what the picture says is empty, remove opening caps
# ─────────────────────────────────────────────────────────────────────────────

def carve_from_views(m: Mesh, cams: dict[str, Cam], views: list[dict], peel_depth: float, log=None) -> Mesh:
    """Delete faces the views see over background pixels (holes, keyholes, junk outside the silhouette).
    Peels a second layer when it sits within peel_depth of the first one (Trellis' double-sided inserts)."""
    removed_total = 0
    for v in views:
        cam = cams[v.get("name", v["view"])]
        empty = v["labels"] == BG
        empty = cv2.erode(empty.astype(np.uint8), np.ones((3, 3), np.uint8)) > 0
        first_depth = None
        for layer in range(3):
            fid, depth, _ = render_ids(m, cam)
            hit = (fid >= 0) & empty
            if layer > 0 and first_depth is not None:
                hit &= np.isfinite(first_depth) & (depth - first_depth < peel_depth)
            if not hit.any():
                break
            cnt = np.bincount(fid[hit], minlength=m.nf)
            seen = np.bincount(fid[fid >= 0], minlength=m.nf)
            kill = (cnt > 0) & (cnt >= 0.5 * np.maximum(seen, 1))
            if layer == 0:
                first_depth = np.where(hit, depth, np.nan)
            if not kill.any():
                break
            removed_total += int(kill.sum())
            m = m.subset(~kill)
    if log:
        log(f"carved {removed_total} faces that covered empty space in the picture")
    return m


def remove_caps(m: Mesh, slot: str, log=None) -> tuple[Mesh, int]:
    """Remove the flat lids Trellis puts over garment openings (neck, hem, sleeve and leg ends), slot-aware and
    conservative: shoulders, soles and sleeve undersides are protected by position rules."""
    fam = SLOT_FAMILY.get(slot, "top")
    if fam == "solid":
        return m, 0
    V = m.V
    lo, hi = V.min(0), V.max(0)
    ext = hi - lo
    Hh = ext[1] or 1.0
    halfw = ext[0] / 2.0 or 1.0
    cx = (lo[0] + hi[0]) / 2.0
    fn = face_normals(V, m.F)
    fa = face_areas(V, m.F)
    cen = V[m.F].mean(1)
    topo = Topo(m)
    rules = []
    if fam in ("top", "bottom", "neck"):
        rules.append(("up", np.array([0.0, 1.0, 0.0]), lambda c: c[:, 1] > hi[1] - 0.14 * Hh))
        rules.append(("down", np.array([0.0, -1.0, 0.0]), lambda c: c[:, 1] < lo[1] + 0.10 * Hh))
    if fam == "shoe":
        rules.append(("up", np.array([0.0, 1.0, 0.0]), lambda c: c[:, 1] > hi[1] - 0.25 * Hh))
    if fam == "top":
        for sgn in (1.0, -1.0):
            for ang in (0.0, -25.0, -50.0):
                d = np.array([sgn * math.cos(math.radians(ang)), math.sin(math.radians(ang)), 0.0])
                rules.append(("side", d, (lambda c, sgn=sgn: sgn * (c[:, 0] - cx) > 0.62 * halfw)))
    removed = np.zeros(m.nf, bool)
    total_area = fa.sum()
    for kind, d, where in rules:
        cand = (fn @ d > math.cos(math.radians(38))) & where(cen) & ~removed
        if not cand.any():
            continue
        # exposure: the lid must be the outermost surface in its direction
        exposed = _exposed_faces(m, d, cand)
        cand &= exposed
        if not cand.any():
            continue
        lab = topo.components(cand)
        for c in np.unique(lab[cand]):
            sel = cand & (lab == c)
            area = fa[sel].sum()
            if area < total_area * 0.004:
                continue
            nm = (fn[sel] * fa[sel, None]).sum(0)
            coh = np.linalg.norm(nm) / area
            if coh < 0.8:
                continue
            pts = cen[sel]
            span_along = np.ptp(pts @ d)
            span_across = max(np.ptp(pts[:, 0]), np.ptp(pts[:, 2]), np.ptp(pts[:, 1]) if kind == "side" else 0.0)
            if span_along > 0.35 * max(span_across, 1e-9):
                continue
            if abs(nm[2] / (np.linalg.norm(nm) + 1e-12)) > 0.5:
                continue
            if kind == "side" and np.ptp(pts[:, 1]) > 0.35 * Hh:
                continue
            if kind == "up" and fam == "top" and np.ptp(pts[:, 0]) > 0.6 * ext[0]:
                continue  # merged with the shoulders: leave it rather than cut the shoulders off
            removed |= sel
    if log:
        log(f"opened {int(removed.sum())} cap faces (neck / hem / sleeve / leg lids)")
    return (m.subset(~removed) if removed.any() else m), int(removed.sum())


def _exposed_faces(m: Mesh, d: np.ndarray, cand: np.ndarray, res: int = 512) -> np.ndarray:
    """Faces visible from direction d (orthographic)."""
    d = d / np.linalg.norm(d)
    up = np.array([0.0, 1.0, 0.0]) if abs(d[1]) < 0.9 else np.array([0.0, 0.0, 1.0])
    xa = np.cross(up, d)
    xa /= np.linalg.norm(xa)
    ya = np.cross(d, xa)
    Q = np.stack([m.V @ xa, m.V @ ya, m.V @ d], 1)
    lo, hi = Q[:, :2].min(0), Q[:, :2].max(0)
    s = (res - 4) / max((hi - lo).max(), 1e-9)
    P2 = np.stack([(Q[:, 0] - lo[0]) * s + 2, (hi[1] - Q[:, 1]) * s + 2], 1)
    fid, zb, _ = raster(P2, -Q[:, 2], m.F, res, res)
    vis = np.zeros(m.nf, bool)
    vis[fid[fid >= 0]] = True
    # tiny faces may own no pixel: accept them when their centroid depth matches the z-buffer
    small = cand & ~vis
    if small.any():
        idx = np.nonzero(small)[0]
        c2 = P2[m.F[idx]].mean(1).astype(np.int64)
        cz = (-Q[:, 2])[m.F[idx]].mean(1)
        okp = (c2[:, 0] >= 0) & (c2[:, 0] < res) & (c2[:, 1] >= 0) & (c2[:, 1] < res)
        z_at = np.full(len(idx), np.inf)
        z_at[okp] = zb[c2[okp, 1], c2[okp, 0]]
        vis[idx] = cz <= z_at + 2.0 / s
    return vis


# ─────────────────────────────────────────────────────────────────────────────
# Sharp texture: project the original picture back onto the faces it shows
# ─────────────────────────────────────────────────────────────────────────────

def reproject_vertex_colors(m: Mesh, cams: dict[str, Cam], views: list[dict]) -> Mesh:
    """Meshes without UVs (offline silhouettes, untextured uploads): colour every vertex from the view that sees it most
    head-on (depth tested), blending views by facing weight."""
    vn = vertex_normals(m.V, m.F)
    acc = np.zeros((len(m.V), 3), np.float64)
    wsum = np.zeros(len(m.V))
    tol = 0.004 * bbox_diag(m.V)
    for v in views:
        rgb = v.get("rgb")
        cam = cams.get(v.get("name", v["view"]))
        if rgb is None or cam is None:
            continue
        zimg = _depth_image(m, cam)
        P2, Z = cam.project(m.V)
        xi = np.clip(np.floor(P2[:, 0]).astype(np.int64), 0, cam.W - 1)
        yi = np.clip(np.floor(P2[:, 1]).astype(np.int64), 0, cam.H - 1)
        w = np.clip(vn @ cam.dir(), 0, 1) ** 2
        ok = (w > 0.05) & (Z <= zimg[yi, xi] + tol + 2.0 / cam.s) & v["mask"][yi, xi]
        if rgb.shape[:2] != (cam.H, cam.W):
            continue
        acc[ok] += rgb[yi[ok], xi[ok]].astype(np.float64) * w[ok, None]
        wsum[ok] += w[ok]
    out = m.copy()
    base = m.VC.astype(np.float64) if m.VC is not None else np.full((len(m.V), 3), 160.0)
    seen = wsum > 1e-6
    base[seen] = acc[seen] / wsum[seen, None]
    out.VC = np.clip(base, 0, 255).astype(np.uint8)
    return out


def reproject_texture(m: Mesh, cams: dict[str, Cam], views: list[dict], keep_classes=(GARMENT,), min_size: int = 2048, log=None) -> Mesh:
    if (m.UV is None or m.tex is None) and views:
        return reproject_vertex_colors(m, cams, views)
    if m.UV is None or m.tex is None or not views:
        return m
    tex = m.tex
    th, tw = tex.shape[:2]
    if max(th, tw) < min_size:
        k = min_size / max(th, tw)
        tex = cv2.resize(tex, (int(tw * k), int(th * k)), interpolation=cv2.INTER_CUBIC)
        th, tw = tex.shape[:2]
    # texel -> surface point
    P2 = np.stack([np.mod(m.UV[:, 0], 1.0) * tw, (1.0 - np.mod(m.UV[:, 1], 1.0)) * th], 1)
    fid, _, bary = raster(P2, np.zeros(len(m.V)), m.F, tw, th)
    hit = fid >= 0
    f = fid[hit]
    b = bary[hit]
    pos = np.einsum("ij,ijk->ik", b, m.V[m.F[f]])
    fn = face_normals(m.V, m.F)[f]
    acc = np.zeros((len(f), 3), np.float32)
    wsum = np.zeros(len(f), np.float32)
    diag = bbox_diag(m.V)
    for v in views:
        cam = cams[v.get("name", v["view"])]
        rgb = v.get("rgb")
        if rgb is None:
            continue
        zfid, zbuf, _ = render_ids(m, cam)
        Q = pos @ VIEW_ROT[cam.view].T
        x = cam.s * Q[:, 0] + cam.tx
        y = -cam.s * Q[:, 1] + cam.ty
        z = -Q[:, 2]
        xi, yi = np.floor(x).astype(np.int64), np.floor(y).astype(np.int64)
        ok = (xi >= 0) & (xi < cam.W) & (yi >= 0) & (yi < cam.H)
        vis = np.zeros(len(f), bool)
        vis[ok] = np.abs(zbuf[yi[ok], xi[ok]] - z[ok]) < 0.004 * diag
        lab = v["labels"]
        good_lab = np.isin(lab, keep_classes)
        good_lab = cv2.erode(good_lab.astype(np.uint8), np.ones((3, 3), np.uint8)) > 0
        vis[ok] &= good_lab[yi[ok], xi[ok]]
        facing = fn @ cam.dir()
        w = np.clip((facing - 0.3) / 0.45, 0, 1) ** 1.5 * vis
        if not w.any():
            continue
        col = remap_points(rgb, x - 0.5, y - 0.5).reshape(-1, 3).astype(np.float32)
        acc += col * w[:, None]
        wsum += w
    if not wsum.any():
        return m
    old = tex.reshape(-1, 3)[np.nonzero(hit.ravel())[0]].astype(np.float32)
    ww = np.clip(wsum, 0, 1)[:, None]
    new = old * (1 - ww) + (acc / np.maximum(wsum, 1e-6)[:, None]) * ww
    out_tex = tex.copy().reshape(-1, 3)
    out_tex[np.nonzero(hit.ravel())[0]] = np.clip(new, 0, 255).astype(np.uint8)
    out = m.copy()
    out.tex = out_tex.reshape(th, tw, 3)
    if log:
        log(f"projected the picture onto {int((wsum > 0).sum())} texels ({tw}x{th} texture)")
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Image helpers for the bridge: views from pictures and turnaround sheets
# ─────────────────────────────────────────────────────────────────────────────

def make_view(name: str, view: str, bgr: np.ndarray, subject: np.ndarray, skin: Optional[np.ndarray] = None,
              hair: Optional[np.ndarray] = None) -> dict:
    """labels: 0 background, 1 garment, 2 skin, 3 hair (all masks HxW, nonzero = set)."""
    lab = np.zeros(subject.shape[:2], np.uint8)
    lab[subject > 0] = GARMENT
    if skin is not None:
        lab[(skin > 0) & (subject > 0)] = SKIN
    if hair is not None:
        lab[(hair > 0) & (subject > 0)] = HAIR
    return {"name": name, "view": view, "rgb": cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB), "mask": subject > 0, "labels": lab}


def mannequin_mask(bgr: np.ndarray, subject: np.ndarray) -> np.ndarray:
    """Faceless display mannequins (flat grey / white / black plastic). Seeded from the head - the top of the figure
    is the mannequin's head whenever it is smooth and colourless - then every smooth region of the same colour is
    mannequin too (arms, legs, neck). Patterned or coloured grey fabric does not match the seed and stays garment."""
    H, W = subject.shape[:2]
    sub = subject > 0
    ys = np.nonzero(sub.any(1))[0]
    if len(ys) < 20:
        return np.zeros((H, W), bool)
    y0, y1 = int(ys[0]), int(ys[-1])
    lab = cv2.cvtColor(bgr, cv2.COLOR_BGR2LAB).astype(np.float32)
    chroma = np.hypot(lab[..., 1] - 128, lab[..., 2] - 128)
    g = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY).astype(np.float32)
    k = max(3, (y1 - y0) // 120) | 1
    mu = cv2.blur(g, (k, k))
    tex = np.sqrt(np.maximum(cv2.blur(g * g, (k, k)) - mu * mu, 0))
    smooth = (tex < 9.0) & sub
    head_band = np.zeros((H, W), bool)
    head_band[y0:y0 + max(4, int(0.11 * (y1 - y0)))] = True
    seed = head_band & smooth & (chroma < 14)
    if seed.sum() < max(30, 0.002 * sub.sum()):
        return np.zeros((H, W), bool)
    ref = np.median(lab[seed], 0)
    d = np.linalg.norm(lab - ref, axis=2)
    cand = (smooth & (d < 13.0)).astype(np.uint8)
    cand = cv2.morphologyEx(cand, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    n, cc, st, _ = cv2.connectedComponentsWithStats(cand, connectivity=8)
    keep = np.zeros(n, bool)
    keep[np.unique(cc[seed & (cand > 0)])] = True
    keep[1:] |= st[1:, 4] >= 0.0015 * sub.sum()        # same-colour smooth areas cut off by clothes (legs, cut-out windows)
    keep[0] = False
    return keep[cc]


def pedestal_rows(subject: np.ndarray) -> int:
    """Display stand / plinth under the figure: a solid block at the bottom much wider than the feet.
    Returns the first row of the stand (H when there is none)."""
    H, W = subject.shape[:2]
    sub = subject > 0
    rows = np.nonzero(sub.any(1))[0]
    if len(rows) < 40:
        return H
    y0, y1 = int(rows[0]), int(rows[-1])
    h = y1 - y0
    ext = np.zeros(H)
    fill = np.zeros(H)
    for y in range(y0, y1 + 1):
        xs = np.nonzero(sub[y])[0]
        if len(xs):
            ext[y] = xs[-1] - xs[0] + 1
            fill[y] = len(xs) / ext[y]
    legs = np.median(ext[y0 + int(0.62 * h): y0 + int(0.82 * h)]) or 1.0
    start = H
    y = y1
    while y > y0 + int(0.7 * h) and ext[y] > 1.45 * legs and fill[y] > 0.82:
        start = y
        y -= 1
    return start if start < H and (y1 - start) > 0.015 * h else H


def photo_labels(bgr: np.ndarray, subject: np.ndarray, skin: Optional[np.ndarray] = None, hair: Optional[np.ndarray] = None,
                 detect_mannequin: bool = True, drop_pedestal: bool = True) -> tuple[np.ndarray, dict]:
    """Label map for one reference view: 0 background, 1 garment, 2 skin (incl. mannequin), 3 hair."""
    sub = subject > 0
    info: dict[str, Any] = {}
    if drop_pedestal:
        r = pedestal_rows(subject)
        if r < sub.shape[0]:
            sub = sub.copy()
            sub[r:] = False
            info["pedestal_from_row"] = int(r)
    lab = np.zeros(sub.shape, np.uint8)
    lab[sub] = GARMENT
    if skin is not None:
        lab[(skin > 0) & sub] = SKIN
    # the studio's skin-stripped references paint skin flat #808080: that exact grey is body wherever it forms a patch
    flat = (np.abs(bgr.astype(np.int16) - 128).max(2) <= 3).astype(np.uint8)
    flat = cv2.morphologyEx(flat, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    n, cc, st, _ = cv2.connectedComponentsWithStats(flat, connectivity=8)
    big = np.zeros(n, bool)
    big[1:] = st[1:, 4] >= max(20, 0.0004 * sub.sum())
    studio_grey = big[cc] & sub
    if studio_grey.any():
        lab[studio_grey] = SKIN
        info["studio_grey_pct"] = round(float(studio_grey[sub].mean() * 100), 1)
    if detect_mannequin:
        mq = mannequin_mask(bgr, sub.astype(np.uint8))
        if mq.any():
            lab[mq & sub] = SKIN
            info["mannequin_pct"] = round(float(mq[sub].mean() * 100), 1)
    if hair is not None:
        lab[(hair > 0) & sub] = HAIR
    return lab, info


def split_turnaround(subject: np.ndarray, min_share: float = 0.08) -> list[tuple[int, int, int, int]]:
    """Find the separate figures of a turnaround sheet -> bounding boxes left to right."""
    H, W = subject.shape[:2]
    m = (subject > 0).astype(np.uint8)
    # merge parts of one figure (hair strands, a floating weapon) but not neighbours
    k = max(3, W // 120)
    m2 = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((k * 3, k), np.uint8))
    n, labels, st, _ = cv2.connectedComponentsWithStats(m2, connectivity=8)
    boxes = []
    for i in range(1, n):
        x, y, w, h, a = st[i]
        if h >= H * 0.35 and a >= m.sum() * min_share * 0.5:
            boxes.append((int(x), int(y), int(x + w), int(y + h)))
    if len(boxes) <= 1:
        # figures touch: split on empty columns
        cols = m.sum(0)
        gaps = cols < max(1, 0.002 * H)
        segs = []
        x = 0
        while x < W:
            if not gaps[x]:
                s = x
                while x < W and not gaps[x]:
                    x += 1
                if x - s > W * 0.08:
                    ys = np.nonzero(m[:, s:x].any(1))[0]
                    segs.append((s, int(ys.min()), x, int(ys.max()) + 1))
            x += 1
        if len(segs) > 1:
            boxes = segs
    boxes.sort(key=lambda b: b[0])
    return boxes


# ─────────────────────────────────────────────────────────────────────────────
# High-level pipelines
# ─────────────────────────────────────────────────────────────────────────────

def _log_fn(log):
    return log if log else (lambda *_: None)


def _pieces_and_slots(m: Mesh, figure_lo: np.ndarray, figure_hi: np.ndarray, min_share: float = 0.004) -> list[tuple[str, Mesh]]:
    topo = Topo(m)
    lab = topo.components()
    A = face_areas(m.V, m.F)
    per = np.bincount(lab, weights=A)
    Hf = (figure_hi[1] - figure_lo[1]) or 1.0
    cx = (figure_lo[0] + figure_hi[0]) / 2.0
    out = []
    for c in np.argsort(-per):
        if per[c] < per.sum() * min_share:
            continue
        piece = m.subset(lab == c)
        y0, y1 = (piece.V[:, 1].min() - figure_lo[1]) / Hf, (piece.V[:, 1].max() - figure_lo[1]) / Hf
        xc = (piece.V[:, 0].mean() - cx) / Hf
        slot = "Outer_Top"
        if y1 <= 0.38 and y0 <= 0.05:
            slot = "Footwear"
        elif y0 >= 0.79:
            slot = "Masks_Neck"
        elif abs(xc) > 0.13 and y1 - y0 < 0.3 and y0 > 0.35:
            slot = "Artifacts_Jewelry"   # bracers, gloves, arm bands
        elif y0 < 0.3 and y1 > 0.6:
            slot = "Undergarments"       # one-piece suit / leotard + leggings
        else:
            best = -1.0
            for s, (b0, b1) in SLOT_BANDS.items():
                ov = max(0.0, min(y1, b1) - max(y0, b0)) / max(b1 - b0, 1e-6)
                if ov > best:
                    best, slot = ov, s
        out.append((slot, piece))
    return out


def forge_garment(mesh_src: Any, views: list[dict], out_dir: Path, name: str, *, mode: str = "worn", slot: str = "Outer_Top",
                  height_m: float = 1.7, thickness_mm: float = 2.5, target_faces: int = 0, reproject: bool = True,
                  split_pieces: bool = True, log=None) -> dict[str, Any]:
    """Full garment chain. Writes GLB / OBJ / previews into out_dir and returns a report."""
    log = _log_fn(log)
    t0 = time.time()
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    m = load_mesh(mesh_src) if not isinstance(mesh_src, Mesh) else mesh_src
    rep: dict[str, Any] = {"name": name, "mode": mode, "input_faces": m.nf, "outputs": {}, "pieces": []}
    log(f"loaded {m.nf} faces, {'texture ' + 'x'.join(map(str, m.tex.shape[1::-1])) if m.tex is not None else 'no texture'}")
    m = clean(m, min_island=0.001)
    m = orient_outward(m)
    raw_preview = m
    # 1. align with the picture(s)
    T, cams, scores = align_to_views(m, views, log)
    m = apply_T(m, T)
    rep["alignment_iou"] = scores
    # 2. decide what is garment
    topo = Topo(m)
    if mode == "worn":
        votes = view_votes(m, cams, views)
        cls = classify_faces(m, votes, topo, log=log)
        keep = cls == GARMENT
        rep["faces_by_class"] = {CLASS_NAMES[c]: int((cls == c).sum()) for c in range(4)}
        figure_lo, figure_hi = m.V.min(0), m.V.max(0)
        surf = m.subset(keep)
        surf = clean(surf, min_island=0.0015)
    else:
        diag = bbox_diag(m.V)
        surf = carve_from_views(m, cams, views, peel_depth=0.05 * diag, log=log)
        surf, ncap = remove_caps(surf, slot, log=log)
        rep["caps_removed_faces"] = ncap
        figure_lo, figure_hi = surf.V.min(0), surf.V.max(0)
        surf = clean(surf, min_island=0.0015)
    if surf.nf == 0:
        raise ValueError("nothing was left after removing the body: the picture and the 3D model do not match")
    surf = prune_ragged(surf)
    surf = smooth_boundaries(surf)
    # 3. sharp texture from the picture
    if reproject:
        surf = reproject_texture(surf, cams, views, log=log)
    # 4. real-world scale: figure height (worn) or slot size (isolated)
    k = height_m / max(figure_hi[1] - figure_lo[1], 1e-9)
    shift = np.array([-(figure_lo[0] + figure_hi[0]) / 2.0, -figure_lo[1], -(figure_lo[2] + figure_hi[2]) / 2.0])
    surf.V = (surf.V + shift) * k
    raw_preview = apply_T(raw_preview, T)
    raw_preview.V = (raw_preview.V + shift) * k
    rep["figure_height_m"] = height_m
    rep["scale_m_per_unit"] = k
    if target_faces and surf.nf > target_faces:
        surf = decimate(surf, target_faces)
        log(f"game LOD: {surf.nf} faces")
    t = thickness_mm / 1000.0
    # 5. outputs
    pieces = _pieces_and_slots(surf, (figure_lo + shift) * k, (figure_hi + shift) * k) if (mode == "worn" and split_pieces) else [(slot, surf)]
    used: dict[str, int] = {}
    for i, (pslot, piece) in enumerate(pieces):
        used[pslot] = used.get(pslot, 0) + 1
        pname = f"{name}_{pslot}" + (f"_{used[pslot]}" if used[pslot] > 1 else "")
        piece = smooth_boundaries(piece, iters=2)
        shell = solidify(piece, t)
        loops = boundary_loops(piece)
        closed = fill_holes(piece, loops)
        files = {
            "shell_glb": str(save_glb(shell, out_dir / f"{pname}_shell.glb")),
            "surface_glb": str(save_glb(piece, out_dir / f"{pname}_surface.glb", double_sided=True)),
            "closed_obj": str(save_obj(closed, out_dir / f"{pname}_closed.obj")),
        }
        rep["pieces"].append({"slot": pslot, "name": pname, "faces": shell.nf, "openings": len(loops), "files": files,
                              "bbox_m": [np.round(piece.V.min(0), 4).tolist(), np.round(piece.V.max(0), 4).tolist()]})
    outfit_shell = solidify(surf, t)
    rep["outputs"]["outfit_shell_glb"] = str(save_glb(outfit_shell, out_dir / f"{name}_outfit_shell.glb"))
    rep["outputs"]["outfit_surface_glb"] = str(save_glb(surf, out_dir / f"{name}_outfit_surface.glb", double_sided=True))
    rep["outputs"]["outfit_closed_obj"] = str(save_obj(fill_holes(surf), out_dir / f"{name}_outfit_closed.obj"))
    before = preview_sheet(raw_preview, 384, "Trellis raw")
    after = preview_sheet(outfit_shell, 384, "QUALIA garment shell")
    cv2.imwrite(str(out_dir / f"{name}_preview.png"), np.concatenate([before, after], 0))
    rep["outputs"]["preview_png"] = str(out_dir / f"{name}_preview.png")
    rep["thickness_mm"] = thickness_mm
    rep["output_faces"] = outfit_shell.nf
    rep["seconds"] = round(time.time() - t0, 2)
    (out_dir / f"{name}_report.json").write_text(json.dumps(rep, indent=1), encoding="utf-8")
    log(f"done: {len(rep['pieces'])} piece(s), {outfit_shell.nf} faces, {rep['seconds']} s")
    return rep


def forge_hardsurface(mesh_src: Any, views: list[dict], out_dir: Path, name: str, *, length_m: float = 1.0, target_faces: int = 0,
                      reproject: bool = True, log=None) -> dict[str, Any]:
    """Weapons and props: clean, align to the photo, re-project the photo, real size, decimate, watertight copy."""
    log = _log_fn(log)
    t0 = time.time()
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    m = load_mesh(mesh_src) if not isinstance(mesh_src, Mesh) else mesh_src
    rep: dict[str, Any] = {"name": name, "input_faces": m.nf, "outputs": {}}
    m = orient_outward(clean(m, min_island=0.002))
    raw = m
    if views:
        T, cams, scores = align_to_views(m, views, log)
        m = apply_T(m, T)
        raw = apply_T(raw, T)
        rep["alignment_iou"] = scores
        m = carve_from_views(m, cams, views, peel_depth=0.02 * bbox_diag(m.V), log=log)
        m = clean(m, min_island=0.002)
        if reproject:
            m = reproject_texture(m, cams, views, log=log)
    lo, hi = m.V.min(0), m.V.max(0)
    k = length_m / max((hi - lo).max(), 1e-9)
    shift = -(lo + hi) / 2.0
    m.V = (m.V + shift) * k
    raw.V = (raw.V + shift) * k
    if target_faces and m.nf > target_faces:
        m = decimate(m, target_faces)
    loops = boundary_loops(m)
    closed = fill_holes(m, loops) if loops else m
    rep["outputs"]["glb"] = str(save_glb(closed, out_dir / f"{name}.glb", roughness=0.45, metallic=0.2))
    rep["outputs"]["obj"] = str(save_obj(closed, out_dir / f"{name}.obj"))
    cv2.imwrite(str(out_dir / f"{name}_preview.png"), np.concatenate([preview_sheet(raw, 384, "raw"), preview_sheet(closed, 384, "QUALIA")], 0))
    rep["outputs"]["preview_png"] = str(out_dir / f"{name}_preview.png")
    rep["holes_closed"] = len(loops)
    rep["output_faces"] = closed.nf
    rep["seconds"] = round(time.time() - t0, 2)
    (out_dir / f"{name}_report.json").write_text(json.dumps(rep, indent=1), encoding="utf-8")
    return rep


# ─────────────────────────────────────────────────────────────────────────────
# No-AI builders: visual hull from several photos, blade-aware relief from one
# ─────────────────────────────────────────────────────────────────────────────

def surface_nets(occ: np.ndarray, spacing: float, smooth: int = 4) -> tuple[np.ndarray, np.ndarray]:
    """Quad mesh of a boolean voxel grid (naive surface nets + relaxation). Returns (V, triangles), outward wound."""
    occ = np.pad(occ.astype(bool), 1)
    n0, n1, n2 = occ.shape
    corners = [occ[i:n0 - 1 + i, j:n1 - 1 + j, k:n2 - 1 + k] for i in (0, 1) for j in (0, 1) for k in (0, 1)]
    cnt = np.sum(corners, axis=0)
    active = (cnt > 0) & (cnt < 8)
    idx = -np.ones(active.shape, np.int64)
    ai = np.argwhere(active)
    idx[tuple(ai.T)] = np.arange(len(ai))
    V = ai.astype(np.float64) + 0.5
    quads = []
    for ax in range(3):
        u, v = [d for d in range(3) if d != ax]
        s0 = [slice(None)] * 3
        s1 = [slice(None)] * 3
        s0[ax] = slice(0, -1)
        s1[ax] = slice(1, None)
        o0, o1 = occ[tuple(s0)], occ[tuple(s1)]
        p = np.argwhere(o0 != o1)
        if len(p) == 0:
            continue
        cells = []
        for du, dv in ((0, 0), (1, 0), (1, 1), (0, 1)):
            c = p.copy()
            c[:, u] += du - 1
            c[:, v] += dv - 1
            cells.append(idx[c[:, 0], c[:, 1], c[:, 2]])
        q = np.stack(cells, 1)
        inside_first = o0[tuple(p.T)]
        flip = ~inside_first
        if ax == 1:
            flip = ~flip
        q[flip] = q[flip][:, ::-1]
        quads.append(q[(q >= 0).all(1)])
    Q = np.concatenate(quads) if quads else np.zeros((0, 4), np.int64)
    for _ in range(smooth):
        acc = np.zeros_like(V)
        c = np.zeros(len(V))
        for i in range(4):
            a, b = Q[:, i], Q[:, (i + 1) % 4]
            np.add.at(acc, a, V[b])
            np.add.at(c, a, 1)
        V = V * 0.5 + 0.5 * acc / np.maximum(c, 1)[:, None]
    T = np.concatenate([Q[:, [0, 1, 2]], Q[:, [0, 2, 3]]])
    return (V - 1.0) * spacing, T


def visual_hull(views: list[dict], res: int = 160) -> Mesh:
    """Carve a voxel block with the silhouette of every view (front / back / left / right / top).
    Two orthogonal photos of a weapon (face-on and edge-on) already give a proper solid."""
    front = next((v for v in views if v["view"] == "front"), views[0])
    fm = front["mask"]
    x0, y0, x1, y1 = _mask_bbox(fm)
    hgt = y1 - y0
    wid = x1 - x0
    side = next((v for v in views if v["view"] in ("left", "right")), None)
    if side is not None:
        sx0, sy0, sx1, sy1 = _mask_bbox(side["mask"])
        depth_ratio = (sx1 - sx0) / max(sy1 - sy0, 1)
    else:
        depth_ratio = 0.25 * wid / max(hgt, 1)
    sz = max(hgt, wid)
    nx = max(8, int(res * wid / sz))
    ny = max(8, int(res * hgt / sz))
    nz = max(6, int(res * depth_ratio * hgt / sz))
    xs = (np.arange(nx) + 0.5) / nx
    ys = (np.arange(ny) + 0.5) / ny
    zs = (np.arange(nz) + 0.5) / nz
    occ = np.ones((nx, ny, nz), bool)
    fm = fm > 0

    def carve(mask: np.ndarray, a_vals: np.ndarray, b_vals: np.ndarray, axes: tuple[int, int], flip_a: bool) -> None:
        mx0, my0, mx1, my1 = _mask_bbox(mask)
        av = (1 - a_vals) if flip_a else a_vals
        px = (mx0 + av * (mx1 - mx0)).astype(np.int64).clip(0, mask.shape[1] - 1)
        py = (my0 + (1 - b_vals) * (my1 - my0)).astype(np.int64).clip(0, mask.shape[0] - 1)
        sil = mask[np.ix_(py, px)].T > 0        # (a, b)
        arr = sil if axes[0] < axes[1] else sil.T
        shape = [1, 1, 1]
        shape[axes[0]], shape[axes[1]] = sil.shape
        occ[...] &= arr.reshape(shape)

    for v in views:
        if v["view"] == "front":
            carve(v["mask"], xs, ys, (0, 1), False)
        elif v["view"] == "back":
            carve(v["mask"], xs, ys, (0, 1), True)
        elif v["view"] == "right":
            carve(v["mask"], zs, ys, (2, 1), True)
        elif v["view"] == "left":
            carve(v["mask"], zs, ys, (2, 1), False)
    if side is None:
        # one photo: inflate with a distance-based thickness profile instead of a flat slab
        small = cv2.resize(fm[y0:y1, x0:x1].astype(np.uint8), (nx, ny), interpolation=cv2.INTER_NEAREST)
        dist = cv2.distanceTransform(np.pad(small, 1), cv2.DIST_L2, 5)[1:-1, 1:-1]
        prof = np.sqrt(np.clip(dist / max(dist.max(), 1e-6), 0, 1))
        half = (prof[::-1].T * (nz / 2.0))       # (nx, ny) half thickness in voxels
        zc = np.abs(np.arange(nz) + 0.5 - nz / 2.0)
        occ &= zc[None, None, :] <= half[:, :, None]
    spacing = 1.0 / max(nx, ny)
    V, T = surface_nets(occ, spacing)
    m = Mesh(V - (V.max(0) + V.min(0)) / 2.0, T.astype(np.int64), name="visual_hull")
    # colour: front picture on front-facing vertices, back picture (when given) on the rest
    m = orient_outward(m)
    lo, hi = m.V.min(0), m.V.max(0)
    u = (m.V[:, 0] - lo[0]) / max(hi[0] - lo[0], 1e-9)
    w = (m.V[:, 1] - lo[1]) / max(hi[1] - lo[1], 1e-9)
    vn = vertex_normals(m.V, m.F)
    cols = np.full((len(m.V), 3), 160, np.uint8)
    back = next((v for v in views if v["view"] == "back"), None)
    for v, sel, flip in ((front, np.ones(len(m.V), bool), False), (back, vn[:, 2] < -0.2, True)):
        if v is None or v.get("rgb") is None:
            continue
        bx0, by0, bx1, by1 = _mask_bbox(v["mask"] > 0)
        uu = (1 - u) if flip else u
        px = (bx0 + uu * (bx1 - bx0 - 1)).astype(np.float32)
        py = (by0 + (1 - w) * (by1 - by0 - 1)).astype(np.float32)
        col = remap_points(v["rgb"], px, py).reshape(-1, 3)
        cols[sel] = col[sel]
    m.VC = cols
    return m


def relief_mesh(view: dict, thickness_ratio: float = 0.12, res: int = 220) -> Mesh:
    """One picture -> solid with a rounded, blade-like thickness profile (no AI)."""
    return visual_hull([view], res=res) if thickness_ratio <= 0 else visual_hull([view], res=res)


    return orient_outward(m)


if __name__ == "__main__":  # pragma: no cover
    import argparse
    ap = argparse.ArgumentParser(description="QUALIA Mesh Forge")
    ap.add_argument("mesh")
    ap.add_argument("--image", action="append", default=[], help="view picture (front first); name:view=path also accepted")
    ap.add_argument("--mode", default="worn", choices=["worn", "isolated", "hard"])
    ap.add_argument("--slot", default="Outer_Top")
    ap.add_argument("--out", default="mesh_forge_out")
    ap.add_argument("--thickness-mm", type=float, default=2.5)
    ap.add_argument("--faces", type=int, default=0)
    a = ap.parse_args()
    vs = []
    for i, spec in enumerate(a.image):
        view = "front" if i == 0 else "back"
        if "=" in spec:
            view, spec = spec.split("=", 1)
        img = cv2.imread(spec, cv2.IMREAD_UNCHANGED)
        if img.ndim == 3 and img.shape[2] == 4:
            subj = (img[:, :, 3] > 127).astype(np.uint8) * 255
            img = img[:, :, :3]
        else:
            subj = np.full(img.shape[:2], 255, np.uint8)
        grey = (np.abs(img.astype(np.int16) - 128).max(2) <= 6) & (subj > 0)
        vs.append(make_view(f"v{i}", view, img, subj, skin=grey.astype(np.uint8)))
    name = Path(a.mesh).stem
    if a.mode == "hard":
        print(json.dumps(forge_hardsurface(a.mesh, vs, Path(a.out), name, target_faces=a.faces, log=print), indent=1))
    else:
        print(json.dumps(forge_garment(a.mesh, vs, Path(a.out), name, mode=a.mode, slot=a.slot, thickness_mm=a.thickness_mm,
                                       target_faces=a.faces, log=print), indent=1))
