"""Mesh Forge checks on synthetic figures (no AI, no GPU): run with  python -m pytest tests/test_mesh_forge.py -q"""
from __future__ import annotations

import sys
from pathlib import Path

import cv2
import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import qualia_mesh_forge as mf  # noqa: E402
import synthetic_figures as sf  # noqa: E402


@pytest.fixture(scope="module")
def figure():
    m, gt = sf.build_figure(textured=True, tex_size=1536)
    views = [sf.render_photo(m, gt, v) for v in ("front", "back", "right")]
    return m, gt, views


def test_alignment_and_classification(figure):
    m, gt, views = figure
    tm = sf.as_trellis(m)                     # rotated, scaled and shifted like an image-to-3D export
    c = mf.orient_outward(mf.clean(tm, 0.001))
    T, cams, scores = mf.align_to_views(c, views)
    assert min(scores.values()) > 0.95
    c = mf.apply_T(c, T)
    cls = mf.classify_faces(c, mf.view_votes(c, cams, views), mf.Topo(c))
    acc = ((cls == mf.GARMENT) == gt).mean()
    assert acc > 0.99, acc


def test_worn_garment_outputs(figure, tmp_path):
    m, gt, views = figure
    rep = mf.forge_garment(sf.as_trellis(m), views, tmp_path, "t", mode="worn")
    slots = sorted(p["slot"] for p in rep["pieces"])
    assert slots.count("Footwear") == 2
    top = max(rep["pieces"], key=lambda p: p["faces"])
    # neck, waist, two sleeves, chest window, back window, two waist side cut-outs (+ shoulder seams)
    assert top["openings"] >= 8
    for p in rep["pieces"]:
        for key in ("shell_glb", "closed_obj"):
            mm = mf.load_mesh(p["files"][key])
            t = mf.Topo(mm)
            assert int((t.ecount != 2).sum()) == 0, (p["name"], key)        # watertight
            assert t.inconsistent_fraction() == 0.0
        surf = mf.load_mesh(p["files"]["surface_glb"])
        assert len(mf.boundary_loops(surf)) == p["openings"]                 # single layer keeps its real openings
    # the chest window must be open: no garment face inside it
    s = mf.load_mesh(rep["outputs"]["outfit_surface_glb"])
    cen = s.V[s.F].mean(1)
    H = 1.7
    x_ok = np.abs(cen[:, 0]) < 0.02
    y_ok = (cen[:, 1] > (120 - (-2)) / 178 * H) & (cen[:, 1] < (127 - (-2)) / 178 * H)
    front = cen[:, 2] > 0.03
    assert int((x_ok & y_ok & front).sum()) == 0


def test_mannequin_and_pedestal():
    H, W = 900, 500
    img = np.full((H, W, 3), 235, np.uint8)
    sub = np.zeros((H, W), np.uint8)

    def rect(a, b, col):
        cv2.rectangle(img, a, b, col, -1)
        cv2.rectangle(sub, a, b, 255, -1)

    g = (150, 150, 150)
    cv2.ellipse(img, (250, 90), (40, 52), 0, 0, 360, g, -1)
    cv2.ellipse(sub, (250, 90), (40, 52), 0, 0, 360, 255, -1)
    rect((235, 135), (265, 170), g)
    rect((150, 170), (350, 330), g)
    rect((175, 560), (220, 800), g)
    rect((280, 560), (325, 800), g)
    rect((120, 180), (150, 470), g)
    rect((350, 180), (380, 470), g)
    dress = np.zeros_like(sub)
    cv2.rectangle(dress, (160, 170), (340, 580), 255, -1)
    pat = ((np.indices((H, W)).sum(0) // 9) % 2).astype(bool)
    img[(dress > 0) & pat] = (40, 40, 200)
    img[(dress > 0) & ~pat] = (30, 30, 150)
    sub |= dress
    rect((100, 800), (400, 880), (90, 90, 95))
    lab, info = mf.photo_labels(img, sub)
    assert (lab[dress > 0] == mf.GARMENT).mean() > 0.99
    assert (lab[60:120, 230:270] == mf.SKIN).mean() > 0.95
    assert (lab[620:780, 180:215] == mf.SKIN).mean() > 0.95
    assert (lab[820:870, 110:390] == 0).mean() > 0.99
    assert "pedestal_from_row" in info


def test_visual_hull_weapon():
    """Sword silhouettes from two views -> closed mesh with the right proportions."""
    H, W = 600, 200
    front = np.zeros((H, W), np.uint8)
    cv2.fillPoly(front, [np.array([[90, 40], [110, 40], [108, 430], [100, 460], [92, 430]])], 255)   # blade
    cv2.rectangle(front, (60, 430), (140, 445), 255, -1)                                             # guard
    cv2.rectangle(front, (94, 445), (106, 540), 255, -1)                                             # grip
    side = np.zeros((H, W), np.uint8)
    cv2.rectangle(side, (96, 40), (104, 540), 255, -1)
    views = [{"view": "front", "mask": front > 0}, {"view": "right", "mask": side > 0}]
    m = mf.visual_hull(views, res=128)
    t = mf.Topo(m)
    assert int((t.ecount != 2).sum()) == 0
    ext = np.ptp(m.V, axis=0)
    assert ext[1] > 4 * ext[0] and ext[0] > 3 * ext[2]
