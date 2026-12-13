# SPDX-License-Identifier: GPL-3.0-or-later
"""
QUALIA Twin Avatar Forge  (Blender 4.2+)
========================================
Single-file add-on. Adds a `QUALIA FORGE` tab to the 3D Viewport N-panel with:

  Engine A  HUMAN FORGE     live Geometry Nodes body morphs, presets, viewport gizmos, amputee /
                            prosthetic limbs, omni-state procedural skin shader, 4-mode spline hair,
                            9-slot Trellis 3D wardrobe auto-snapper
  Engine B  CREATURE FORGE  procedural N-limb assembler (biped, quadruped, arachnid, centipede,
                            multi-torso nightmare chain) with live SDF skin bridging
  Engine C  RIG & ANIMATION every spawned part is pre-rigged and pre-weighted (UE5-style names);
                            1-click FBX animation retarget with phase-offset gait for extra limbs;
                            game-ready FBX / GLB export

It stays connected to the QUALIA Local Bridge (http://127.0.0.1:8717) through a background
socket thread drained by a `bpy.app.timers` callback, so sliders moved in the web dashboard and
freshly generated Trellis garments show up in Blender immediately.
"""

bl_info = {
    "name": "QUALIA Twin Avatar Forge",
    "author": "QUALIA",
    "version": (2, 0, 0),
    "blender": (4, 2, 0),
    "location": "3D Viewport > N-panel > QUALIA FORGE",
    "description": "Live Geometry Nodes human + creature forge, auto-rig, retargeter and ComfyUI/Trellis wardrobe bridge",
    "category": "3D View",
}

import base64
import json
import math
import os
import sys
import queue
import socket
import struct
import threading
import time
import urllib.request

import bpy
from bpy.props import (BoolProperty, CollectionProperty, EnumProperty, FloatProperty, FloatVectorProperty, IntProperty,
                       PointerProperty, StringProperty)
from mathutils import Matrix, Quaternion, Vector

ADDON_VERSION = "2.0.0"
SLOTS = ["Outer_Top", "Mid_Top", "Inner_Top", "Undergarments", "Outer_Bottom", "Inner_Bottom", "Footwear", "Masks_Neck", "Artifacts_Jewelry"]
MASKS = ["q_muscle", "q_fat", "q_bust", "q_waist", "q_hips", "q_thigh"]
MORPH_INPUTS = [  # (prop, socket label, mask attribute, strength)
    ("muscularity", "Muscularity", "q_muscle", 0.45),
    ("body_fat", "Body Fat", "q_fat", 0.7),
    ("waist", "Waist", "q_waist", 0.3),
    ("hips", "Hips", "q_hips", 0.35),
    ("thigh_mass", "Thigh Mass", "q_thigh", 0.7),
    ("bust", "Bust", "q_bust", 1.6),
]
SKIN_STATES = ["pores", "weathering", "zombie", "healing", "heal_phase", "ghost", "glow", "scales", "chrome", "stretch"]
GN_MORPH = "QUALIA_Human_GeoNode_Engine"
GN_SKIN = "QUALIA_SDF_Skin_Engine"
GN_HAIR = "QUALIA_Hair_GeoNodes"
MAT_SKIN = "QUALIA_OmniSkin_Shader"
MAT_PROS = "QUALIA_Prosthetic_Alloy"
MAT_HAIR = "QUALIA_Hair"
GN_VERSION = 11

_busy = {"lock": False}  # suppress property update cascades while we set many values


# ─────────────────────────────────────────────────────────────────────────────
# Small helpers
# ─────────────────────────────────────────────────────────────────────────────

def _sock(coll, name):
    for s in coll:
        if s.name == name and getattr(s, "enabled", True):
            return s
    for s in coll:
        if s.identifier == name:
            return s
    raise KeyError(f"socket '{name}' not found ({[s.name for s in coll]})")


def _collection(context):
    scn = context.scene if context else bpy.context.scene
    col = bpy.data.collections.get("QUALIA_FORGE")
    if col is None:
        col = bpy.data.collections.new("QUALIA_FORGE")
    if col.name not in scn.collection.children:
        try:
            scn.collection.children.link(col)
        except RuntimeError:
            pass
    return col


def _props(context=None):
    return (context or bpy.context).scene.qualia


def find_avatar(kind="human", context=None):
    scn = (context or bpy.context).scene
    for o in scn.objects:
        if o.type == "ARMATURE" and o.get("qualia_role") == "avatar" and o.get("qualia_kind") == kind:
            return o
    return None


def child_by_role(avatar, role):
    if avatar is None:
        return None
    for c in avatar.children:
        if c.get("qualia_role") == role:
            return c
    return None


def set_mod_input(obj, mod_name, socket_name, value):
    """Set a Geometry Nodes modifier input by its label and make the depsgraph notice."""
    mod = obj.modifiers.get(mod_name) if obj else None
    if mod is None or mod.node_group is None:
        return False
    for item in mod.node_group.interface.items_tree:
        if item.item_type == "SOCKET" and item.in_out == "INPUT" and item.name == socket_name:
            mod[item.identifier] = value
            obj.update_tag()
            return True
    return False


def _activate(obj, context=None):
    ctx = context or bpy.context
    for o in ctx.view_layer.objects:
        try:
            o.select_set(False)
        except RuntimeError:
            pass
    obj.hide_set(False)
    obj.select_set(True)
    ctx.view_layer.objects.active = obj


# ─────────────────────────────────────────────────────────────────────────────
# Procedural rig + pre-weighted mesh builder (shared by both engines)
# ─────────────────────────────────────────────────────────────────────────────

class MeshBuilder:
    def __init__(self):
        self.verts, self.faces, self.face_mat = [], [], []
        self.weights = []  # per vertex [(bone, w), ...]
        self.radial = []
        self.masks = {k: [] for k in MASKS}
        self.pros = []

    def _v(self, co, center, weights, masks, pros):
        self.verts.append(tuple(co))
        self.radial.append(tuple(Vector(co) - Vector(center)))
        self.weights.append(weights)
        for k in MASKS:
            self.masks[k].append(float(masks.get(k, 0.0)) if masks else 0.0)
        self.pros.append(1.0 if pros else 0.0)
        return len(self.verts) - 1

    def capsule(self, H, T, r0, r1, bone, parent=None, ref=(1, 0, 0), sx=1.0, sy=1.0, masks=None, pros=False,
                segs=10, rings=None, bulge=0.0, blend=True, tail_bone=None):
        H, T = Vector(H), Vector(T)
        axis = T - H
        L = axis.length
        if L < 1e-6:
            return
        a = axis / L
        refv = Vector(ref)
        u = refv - a * refv.dot(a)
        if u.length < 1e-4:
            u = Vector((0, 1, 0)) - a * a.y
            if u.length < 1e-4:
                u = Vector((0, 0, 1)) - a * a.z
        u.normalize()
        v = a.cross(u)
        rings = rings or max(2, min(8, int(round(L / max(0.035, (r0 + r1) * 0.45)))))
        mat = 1 if pros else 0
        loops = []

        def ring(center, rad, w, m, cx=None):
            idx = []
            for k in range(segs):
                th = 2 * math.pi * k / segs
                co = center + u * (math.cos(th) * rad * sx) + v * (math.sin(th) * rad * sy)
                idx.append(self._v(co, cx if cx is not None else center, w, m, pros))
            loops.append(idx)

        def w_at(t):
            if parent and blend and t < 0.3:
                wp = 0.5 * (1 - t / 0.3)
                return [(bone, 1 - wp), (parent, wp)]
            if tail_bone and t > 0.75:
                wt = 0.5 * (t - 0.75) / 0.25
                return [(bone, 1 - wt), (tail_bone, wt)]
            return [(bone, 1.0)]

        def m_at(t):
            if callable(masks):
                return masks(t)
            return masks or {}

        caps = 2
        pole0 = self._v(H - a * r0 * 0.98, H, w_at(0.0), m_at(0.0), pros)
        for j in range(caps, 0, -1):  # head hemisphere
            ph = (j / (caps + 1)) * math.pi / 2
            ring(H - a * (r0 * math.sin(ph)), r0 * math.cos(ph), w_at(0.0), m_at(0.0), H)
        for i in range(rings + 1):
            t = i / rings
            rad = (r0 + (r1 - r0) * t) * (1.0 + bulge * math.sin(math.pi * t))
            ring(H + a * (L * t), rad, w_at(t), m_at(t))
        for j in range(1, caps + 1):  # tail hemisphere
            ph = (j / (caps + 1)) * math.pi / 2
            ring(T + a * (r1 * math.sin(ph)), r1 * math.cos(ph), w_at(1.0), m_at(1.0), T)
        pole1 = self._v(T + a * r1 * 0.98, T, w_at(1.0), m_at(1.0), pros)
        first, last = loops[0], loops[-1]
        for k in range(segs):
            k2 = (k + 1) % segs
            self.faces.append((pole0, first[k2], first[k]))
            self.face_mat.append(mat)
            self.faces.append((pole1, last[k], last[k2]))
            self.face_mat.append(mat)
        for i in range(len(loops) - 1):
            A, B = loops[i], loops[i + 1]
            for k in range(segs):
                k2 = (k + 1) % segs
                self.faces.append((A[k], A[k2], B[k2], B[k]))
                self.face_mat.append(mat)

    def ellipsoid(self, C, radii, weights, masks=None, pros=False, segs=12, rings=7, frame=None):
        C = Vector(C)
        fr = frame.to_3x3() if frame is not None else Matrix.Identity(3)
        ax, ay, az = fr @ Vector((1, 0, 0)), fr @ Vector((0, 1, 0)), fr @ Vector((0, 0, 1))
        mat = 1 if pros else 0
        loops = []
        top = self._v(C + az * radii[2], C, weights, masks, pros)
        for j in range(1, rings):
            ph = math.pi * j / rings
            idx = []
            for k in range(segs):
                th = 2 * math.pi * k / segs
                co = C + ax * (math.sin(ph) * math.cos(th) * radii[0]) + ay * (math.sin(ph) * math.sin(th) * radii[1]) + az * (math.cos(ph) * radii[2])
                idx.append(self._v(co, C, weights, masks, pros))
            loops.append(idx)
        bot = self._v(C - az * radii[2], C, weights, masks, pros)
        for k in range(segs):
            k2 = (k + 1) % segs
            self.faces.append((top, loops[0][k], loops[0][k2]))
            self.face_mat.append(mat)
            self.faces.append((bot, loops[-1][k2], loops[-1][k]))
            self.face_mat.append(mat)
        for i in range(len(loops) - 1):
            A, B = loops[i], loops[i + 1]
            for k in range(segs):
                k2 = (k + 1) % segs
                self.faces.append((A[k], B[k], B[k2], A[k2]))
                self.face_mat.append(mat)

    def membrane(self, pts, weights_per_pt, pros=False):
        """Thin double-sided fan between points (wing skin)."""
        ids = [self._v(p, p, w, {}, pros) for p, w in zip(pts, weights_per_pt)]
        for i in range(1, len(ids) - 1):
            self.faces.append((ids[0], ids[i], ids[i + 1]))
            self.face_mat.append(1 if pros else 0)


class Rig:
    """Collects bones (with roll conventions), limb metadata and the weighted mesh."""

    def __init__(self, detail=10):
        self.bones = []
        self.names = set()
        self.mb = MeshBuilder()
        self.limbs = []
        self.M = Matrix.Identity(4)
        self.detail = detail
        self.min_r = 1.0  # thinnest limb radius, used to pick a skin resolution that keeps it

    def P(self, v):
        return self.M @ Vector(v)

    def D(self, v):
        return (self.M.to_3x3() @ Vector(v)).normalized()

    def uniq(self, base):
        if base not in self.names:
            return base
        stem, side = (base[:-2], base[-2:]) if base.endswith(("_l", "_r")) else (base, "")
        i = 2
        while f"{stem}_{i:02d}{side}" in self.names:
            i += 1
        return f"{stem}_{i:02d}{side}"

    def bone(self, name, head, tail, parent=None, fwd=(0, -1, 0), r0=None, r1=None, mesh=True, world=False, **kw):
        name = self.uniq(name)
        self.names.add(name)
        H, T = (Vector(head), Vector(tail)) if world else (self.P(head), self.P(tail))
        f = Vector(fwd).normalized() if world else self.D(fwd)
        self.bones.append({"name": name, "head": H, "tail": T, "parent": parent, "fwd": f})
        if mesh and r0:
            self.min_r = min(self.min_r, max(0.004, max(r0, r1 if r1 is not None else r0) * min(kw.get("sx", 1.0), kw.get("sy", 1.0))))
            ref = kw.pop("ref", (1, 0, 0))
            refw = Vector(ref) if world else self.D(ref)
            self.mb.capsule(H, T, r0, r1 if r1 is not None else r0, name, parent, ref=refw, segs=self.detail, **kw)
        return name

    def lift_sign(self, head, tail, fwd, world=False):
        H, T = (Vector(head), Vector(tail)) if world else (self.P(head), self.P(tail))
        y = (T - H).normalized()
        z = Vector(fwd) if world else self.D(fwd)
        z = (z - y * z.dot(y))
        if z.length < 1e-5:
            return 1.0
        x = y.cross(z.normalized())
        return 1.0 if -x.z > 0 else -1.0


def _torso_masks(part):
    table = {
        "pelvis": {"q_fat": 0.8, "q_hips": 1.0, "q_muscle": 0.15},
        "belly": {"q_fat": 1.0, "q_waist": 1.0, "q_muscle": 0.2},
        "ribs": {"q_fat": 0.6, "q_waist": 0.55, "q_muscle": 0.4},
        "chest": {"q_fat": 0.4, "q_muscle": 0.7},
        "neck": {"q_fat": 0.3, "q_muscle": 0.5},
        "shoulder": {"q_muscle": 0.9, "q_fat": 0.3},
        "upperarm": {"q_muscle": 1.0, "q_fat": 0.4},
        "forearm": {"q_muscle": 0.7, "q_fat": 0.2},
        "hand": {"q_fat": 0.1},
        "calf": {"q_muscle": 0.8, "q_fat": 0.3, "q_thigh": 0.25},
        "foot": {"q_fat": 0.1},
        "head": {"q_fat": 0.12},
    }
    return table.get(part, {})


def _thigh_mask(t):
    return {"q_muscle": 0.8, "q_fat": 0.6, "q_thigh": 1.0 - 0.45 * t, "q_hips": max(0.0, 0.6 - 1.5 * t)}


def add_torso(rig, parent, s=1.0, tag="", base=(0, 0, 0.94)):
    """Human torso chain (pelvis + 3 spine + neck), local Z up. Returns bone names."""
    bx, by, bz = base
    p = rig.bone("pelvis" + tag, (bx, by, bz), (bx, by, bz + 0.10 * s), parent, r0=0.118 * s, r1=0.108 * s, sx=1.32, sy=0.84, masks=_torso_masks("pelvis"), blend=False)
    s1 = rig.bone("spine_01" + tag, (bx, by, bz + 0.10 * s), (bx, by, bz + 0.21 * s), p, r0=0.104 * s, r1=0.094 * s, sx=1.16, sy=0.8, masks=_torso_masks("belly"))
    s2 = rig.bone("spine_02" + tag, (bx, by, bz + 0.21 * s), (bx, by, bz + 0.33 * s), s1, r0=0.094 * s, r1=0.112 * s, sx=1.24, sy=0.8, masks=_torso_masks("ribs"))
    s3 = rig.bone("spine_03" + tag, (bx, by, bz + 0.33 * s), (bx, by, bz + 0.48 * s), s2, r0=0.112 * s, r1=0.105 * s, sx=1.5, sy=0.8, masks=_torso_masks("chest"))
    return {"pelvis": p, "spine_01": s1, "spine_02": s2, "spine_03": s3, "top": (bx, by, bz + 0.48 * s), "base": base, "s": s}


def add_head(rig, parent, at, s=1.0, tag="", tilt=(0, 0, 1)):
    ax, ay, az = at
    d = Vector(tilt).normalized()
    n = rig.bone("neck_01" + tag, at, tuple(Vector(at) + d * 0.10 * s), parent, r0=0.05 * s, r1=0.045 * s, masks=_torso_masks("neck"))
    hb = tuple(Vector(at) + d * 0.10 * s)
    ht = tuple(Vector(at) + d * 0.32 * s)
    h = rig.bone("head" + tag, hb, ht, n, mesh=False)
    c = Vector(at) + d * 0.215 * s + Vector((0, -0.012 * s, 0))
    rig.mb.ellipsoid(rig.P(c), (0.092 * s, 0.108 * s, 0.125 * s), [(h, 1.0)], _torso_masks("head"), segs=max(10, rig.detail), frame=rig.M)
    return n, h


def add_arm(rig, parent, shoulder, side, s=1.0, index=0, mode="NATURAL", direction=None, kind="arm", clav=True, torso=0):
    """A-pose arm (clavicle, upperarm, lowerarm, hand). side = +1 (left, +X) / -1 (right)."""
    sfx = "_l" if side > 0 else "_r"
    sh = Vector(shoulder)
    d = Vector(direction).normalized() if direction else Vector((side * 0.72, 0, -0.69)).normalized()
    par = parent
    if clav:
        par = rig.bone("clavicle" + sfx, (side * 0.02 * s + sh.x - side * 0.165 * s, sh.y, sh.z), tuple(sh - Vector((side * 0.025 * s, 0, 0))), parent,
                       r0=0.045 * s, r1=0.05 * s, masks=_torso_masks("shoulder"))
    pros = mode == "PROSTHETIC"
    L1, L2, L3 = 0.28 * s, 0.26 * s, 0.09 * s
    e, w, h = sh + d * L1, sh + d * (L1 + L2), sh + d * (L1 + L2 + L3)
    fwd = (0, -1, 0)
    if mode == "AMPUTEE":
        ua = rig.bone("upperarm" + sfx, tuple(sh), tuple(e), par, fwd=fwd, mesh=False)
        rig.mb.capsule(rig.P(sh), rig.P(sh + d * L1 * 0.6), 0.05 * s, 0.043 * s, ua, par, segs=rig.detail, masks=_torso_masks("upperarm"))
        la = rig.bone("lowerarm" + sfx, tuple(e), tuple(w), ua, fwd=fwd, mesh=False)
        hd = rig.bone("hand" + sfx, tuple(w), tuple(h), la, fwd=fwd, mesh=False)
    else:
        ua = rig.bone("upperarm" + sfx, tuple(sh), tuple(e), par, fwd=fwd, r0=0.05 * s, r1=0.04 * s, bulge=0.12, masks=_torso_masks("upperarm"))
        if pros:
            la = rig.bone("lowerarm" + sfx, tuple(e), tuple(w), ua, fwd=fwd, r0=0.02 * s, r1=0.017 * s, pros=True, blend=False)
            rig.mb.ellipsoid(rig.P(e), (0.04 * s,) * 3, [(la, 1.0)], pros=True, segs=rig.detail, frame=rig.M)
            hd = rig.bone("hand" + sfx, tuple(w), tuple(h), la, fwd=fwd, r0=0.03 * s, r1=0.012 * s, pros=True, sy=0.5, blend=False)
        else:
            la = rig.bone("lowerarm" + sfx, tuple(e), tuple(w), ua, fwd=fwd, r0=0.04 * s, r1=0.03 * s, bulge=0.08, masks=_torso_masks("forearm"))
            hd = rig.bone("hand" + sfx, tuple(w), tuple(h), la, fwd=fwd, r0=0.032 * s, r1=0.024 * s, sy=0.55, masks=_torso_masks("hand"))
    rig.limbs.append({"kind": kind, "index": index, "side": "l" if side > 0 else "r", "bones": [ua, la, hd], "style": "upright", "lift": rig.lift_sign(sh, e, fwd), "torso": torso})
    return ua


def add_leg(rig, parent, hip, side, s=1.0, index=0, mode="NATURAL", torso=0):
    """Upright leg (thigh, calf, foot, ball). side = +1 left / -1 right / 0 centre."""
    sfx = "_l" if side > 0 else ("_r" if side < 0 else "_c")
    hp = Vector(hip)
    knee = hp + Vector((side * 0.005 * s, 0, -0.43 * s))
    ank = knee + Vector((0, 0, -0.41 * s))
    toe0 = ank + Vector((0, -0.15 * s, -0.07 * s))
    toe1 = toe0 + Vector((0, -0.07 * s, 0))
    fwd = (0, -1, 0)
    pros = mode == "PROSTHETIC"
    if mode == "AMPUTEE":
        th = rig.bone("thigh" + sfx, tuple(hp), tuple(knee), parent, fwd=fwd, mesh=False)
        rig.mb.capsule(rig.P(hp), rig.P(hp + (knee - hp) * 0.6), 0.076 * s, 0.062 * s, th, parent, segs=rig.detail, masks=_thigh_mask)
        ca = rig.bone("calf" + sfx, tuple(knee), tuple(ank), th, fwd=fwd, mesh=False)
        ft = rig.bone("foot" + sfx, tuple(ank), tuple(toe0), ca, fwd=(0, 0, 1), mesh=False)
        rig.bone("ball" + sfx, tuple(toe0), tuple(toe1), ft, fwd=(0, 0, 1), mesh=False)
    else:
        th = rig.bone("thigh" + sfx, tuple(hp), tuple(knee), parent, fwd=fwd, r0=0.076 * s, r1=0.052 * s, bulge=0.05, masks=_thigh_mask)
        if pros:
            ca = rig.bone("calf" + sfx, tuple(knee), tuple(ank), th, fwd=fwd, r0=0.022 * s, r1=0.018 * s, pros=True, blend=False)
            rig.mb.ellipsoid(rig.P(knee), (0.05 * s,) * 3, [(ca, 1.0)], pros=True, segs=rig.detail, frame=rig.M)
            ft = rig.bone("foot" + sfx, tuple(ank), tuple(toe0), ca, fwd=(0, 0, 1), r0=0.022 * s, r1=0.03 * s, pros=True, sy=0.45, blend=False)
            rig.bone("ball" + sfx, tuple(toe0), tuple(toe1), ft, fwd=(0, 0, 1), r0=0.03 * s, r1=0.012 * s, pros=True, sy=0.35, blend=False)
        else:
            ca = rig.bone("calf" + sfx, tuple(knee), tuple(ank), th, fwd=fwd, r0=0.052 * s, r1=0.034 * s, bulge=0.12, masks=_torso_masks("calf"))
            ft = rig.bone("foot" + sfx, tuple(ank), tuple(toe0), ca, fwd=(0, 0, 1), r0=0.04 * s, r1=0.036 * s, sy=0.7, ref=(1, 0, 0), masks=_torso_masks("foot"))
            rig.bone("ball" + sfx, tuple(toe0), tuple(toe1), ft, fwd=(0, 0, 1), r0=0.036 * s, r1=0.026 * s, sy=0.6, masks=_torso_masks("foot"))
    rig.limbs.append({"kind": "leg", "index": index, "side": "l" if side >= 0 else "r", "bones": [th, ca, ft], "style": "upright", "lift": 1.0, "torso": torso})
    return th


def add_sprawl_leg(rig, parent, base, out_dir, s=1.0, index=0, side=1, kind="leg", rad=0.035, lens=(0.42, 0.5, 0.3), torso=0):
    """Insect / spider style 3-segment leg that arcs up, out and down to the ground."""
    b = Vector(base)
    o = Vector(out_dir).normalized()
    up = Vector((0, 0, 1))
    k1 = b + (o * 0.75 + up * 0.66).normalized() * lens[0] * s
    k2 = k1 + (o * 0.8 - up * 0.6).normalized() * lens[1] * s
    k3 = k2 + (o * 0.15 - up * 0.99).normalized() * lens[2] * s
    sfx = "_l" if side > 0 else "_r"
    names = ("thigh", "calf", "foot") if kind == "leg" else ("upperarm", "lowerarm", "hand")
    fwd = (0, -1, 0)
    a = rig.bone(names[0] + sfx, tuple(b), tuple(k1), parent, fwd=fwd, r0=rad * 1.25 * s, r1=rad * s, blend=False)
    c = rig.bone(names[1] + sfx, tuple(k1), tuple(k2), a, fwd=fwd, r0=rad * s, r1=rad * 0.8 * s)
    d = rig.bone(names[2] + sfx, tuple(k2), tuple(k3), c, fwd=fwd, r0=rad * 0.8 * s, r1=rad * 0.35 * s)
    rig.limbs.append({"kind": kind, "index": index, "side": "l" if side > 0 else "r", "bones": [a, c, d], "style": "sprawl", "lift": rig.lift_sign(b, k1, fwd), "torso": torso})
    return a


def add_tail(rig, parent, base, s=1.0, index=0, segs=6, length=0.9, direction=(0, 1, -0.25)):
    d = Vector(direction).normalized()
    p = Vector(base)
    par = parent
    bones = []
    for i in range(segs):
        q = p + d * (length * s / segs)
        r0 = 0.07 * s * (1 - i / segs) + 0.012
        r1 = 0.07 * s * (1 - (i + 1) / segs) + 0.012
        par = rig.bone(f"tail_{index + 1:02d}_{i + 1:02d}", tuple(p), tuple(q), par, fwd=(0, 0, 1), r0=r0, r1=r1)
        bones.append(par)
        p = q
    rig.limbs.append({"kind": "tail", "index": index, "side": "c", "bones": bones, "style": "chain", "lift": 1.0, "torso": 0})


def add_wing(rig, parent, base, side, s=1.0, index=0):
    sfx = "_l" if side > 0 else "_r"
    b = Vector(base)
    p1 = b + Vector((side * 0.35, 0.1, 0.35)) * s
    p2 = p1 + Vector((side * 0.55, 0.05, 0.1)) * s
    p3 = p2 + Vector((side * 0.45, 0.1, -0.45)) * s
    w1 = rig.bone("wing_01" + sfx, tuple(b), tuple(p1), parent, fwd=(0, -1, 0), r0=0.03 * s, r1=0.025 * s, blend=False)
    w2 = rig.bone("wing_02" + sfx, tuple(p1), tuple(p2), w1, fwd=(0, -1, 0), r0=0.025 * s, r1=0.018 * s)
    w3 = rig.bone("wing_03" + sfx, tuple(p2), tuple(p3), w2, fwd=(0, -1, 0), r0=0.018 * s, r1=0.008 * s)
    low = b + Vector((side * 0.25, 0.12, -0.35)) * s
    rig.mb.membrane([rig.P(b), rig.P(p1), rig.P(p2), rig.P(p3), rig.P(low)], [[(w1, 1.0)], [(w1, 0.5), (w2, 0.5)], [(w2, 0.5), (w3, 0.5)], [(w3, 1.0)], [(w1, 1.0)]])
    rig.limbs.append({"kind": "wing", "index": index, "side": "l" if side > 0 else "r", "bones": [w1, w2, w3], "style": "chain", "lift": rig.lift_sign(b, p1, (0, -1, 0)), "torso": 0})


# ── specs ────────────────────────────────────────────────────────────────────

def human_spec(p):
    rig = Rig(detail=12)
    root = rig.bone("root", (0, 0, 0), (0, 0.12, 0), None, fwd=(0, 0, 1), mesh=False)
    t = add_torso(rig, root)
    add_head(rig, t["spine_03"], (0, 0, 1.44))
    # soft-tissue volumes driven by the morph masks
    for sd in (1, -1):
        rig.mb.ellipsoid((sd * 0.066, -0.082, 1.30), (0.05, 0.045, 0.05), [(t["spine_03"], 1.0)], {"q_bust": 1.0, "q_fat": 0.2}, segs=12)
        rig.mb.ellipsoid((sd * 0.072, 0.07, 0.94), (0.085, 0.075, 0.085), [(t["pelvis"], 1.0)], {"q_hips": 0.8, "q_fat": 0.7, "q_muscle": 0.3}, segs=12)
        rig.mb.ellipsoid((sd * 0.2, 0, 1.4), (0.06, 0.056, 0.06), [(t["spine_03"], 0.5), ("upperarm_l" if sd > 0 else "upperarm_r", 0.5)], {"q_muscle": 1.0, "q_fat": 0.3}, segs=12)
    add_arm(rig, t["spine_03"], (0.2, 0, 1.4), 1, mode=p.arm_l, index=0)
    add_arm(rig, t["spine_03"], (-0.2, 0, 1.4), -1, mode=p.arm_r, index=1)
    add_leg(rig, t["pelvis"], (0.1, 0, 0.92), 1, mode=p.leg_l, index=0)
    add_leg(rig, t["pelvis"], (-0.1, 0, 0.92), -1, mode=p.leg_r, index=1)
    return rig


def creature_spec(p):
    bt = p.body_type
    s = p.creature_scale
    rig = Rig(detail=8 if (p.leg_count + p.arm_count) > 24 else 10)
    root = rig.bone("root", (0, 0, 0), (0, 0.12 * s, 0), None, fwd=(0, 0, 1), mesh=False)
    arms, legs, heads = p.arm_count, p.leg_count, p.head_count

    def heads_on(parent, at, spread=0.17, tilt=(0, 0, 1), axis=(1, 0, 0)):
        for j in range(heads):
            off = (j - (heads - 1) / 2.0) * spread * s
            tl = Vector(tilt) + Vector(axis) * (off * 1.2)
            add_head(rig, parent, tuple(Vector(at) + Vector(axis) * off), s, tilt=tuple(tl))

    if bt == "BIPEDAL":
        t = add_torso(rig, root, s, base=(0, 0, 0.94 * s))
        heads_on(t["spine_03"], (0, 0, 1.44 * s))
        for i in range(arms):
            pair, side = i // 2, (1 if i % 2 == 0 else -1)
            z = max(1.0, 1.41 - pair * 0.11) * s
            y = 0.05 * s * max(0, pair - 3)
            parent = t["spine_03"] if pair < 2 else (t["spine_02"] if pair < 3 else t["spine_01"])
            add_arm(rig, parent, (side * 0.185 * s, y, z), side, s, index=i, clav=(pair == 0))
        par = t["pelvis"]
        for i in range(legs):
            pair, side = i // 2, (1 if i % 2 == 0 else -1)
            if legs == 1:
                side = 0
            y = pair * 0.2 * s
            if pair > 0 and i % 2 == 0:  # taur-style pelvis extension for every extra pair
                par = rig.bone("pelvis_ext", (0, y - 0.2 * s, 0.94 * s), (0, y, 0.94 * s), par, fwd=(0, 0, 1), r0=0.12 * s, r1=0.115 * s, sx=1.2, sy=0.9)
            add_leg(rig, par, (side * 0.09 * s, y, 0.93 * s), side, s, index=i)
        tail_base, tail_parent, wing_parent, wing_at = (0, 0.1 * s + (max(0, (legs - 1) // 2)) * 0.2 * s, 0.98 * s), par, t["spine_03"], (0, 0.09 * s, 1.36 * s)
    elif bt == "QUADRUPED":
        L = 1.0 * s
        zb = 0.82 * s
        hind = rig.bone("pelvis", (0, L / 2, zb), (0, L / 4, zb), root, fwd=(0, 0, 1), r0=0.19 * s, r1=0.18 * s, sx=1.0, sy=1.1, blend=False)
        mid1 = rig.bone("spine_01", (0, L / 4, zb), (0, 0, zb), hind, fwd=(0, 0, 1), r0=0.18 * s, r1=0.185 * s)
        mid2 = rig.bone("spine_02", (0, 0, zb), (0, -L / 4, zb), mid1, fwd=(0, 0, 1), r0=0.185 * s, r1=0.2 * s)
        chest = rig.bone("spine_03", (0, -L / 4, zb), (0, -L / 2, zb), mid2, fwd=(0, 0, 1), r0=0.2 * s, r1=0.19 * s)
        heads_on(chest, (0, -L / 2 - 0.02 * s, zb + 0.1 * s), tilt=(0, -0.75, 0.66))
        pairs = max(1, math.ceil(legs / 2))
        for i in range(legs):
            pair, side = i // 2, (1 if i % 2 == 0 else -1)
            y = (-L / 2 + 0.08 * s) + (L - 0.16 * s) * (pair / max(1, pairs - 1)) if pairs > 1 else 0.0
            parent = chest if y < -L / 4 else (mid2 if y < 0 else (mid1 if y < L / 4 else hind))
            add_leg(rig, parent, (side * 0.15 * s, y, zb - 0.06 * s), side, s * 0.9, index=i)
        for i in range(arms):
            pair, side = i // 2, (1 if i % 2 == 0 else -1)
            add_arm(rig, chest, (side * 0.2 * s, -L / 2 + 0.05 * s + pair * 0.1 * s, zb + 0.12 * s), side, s, index=i, clav=False, direction=(side * 0.55, -0.45, -0.7))
        tail_base, tail_parent, wing_parent, wing_at = (0, L / 2 + 0.1 * s, zb + 0.05 * s), hind, mid2, (0, -0.1 * s, zb + 0.18 * s)
    elif bt == "ARACHNID":
        zc = 0.5 * s
        ceph = rig.bone("pelvis", (0, 0.1 * s, zc), (0, -0.3 * s, zc), root, fwd=(0, 0, 1), mesh=False)
        rig.mb.ellipsoid(rig.P((0, -0.1 * s, zc)), (0.3 * s, 0.36 * s, 0.2 * s), [(ceph, 1.0)], segs=14, frame=rig.M)
        abd = rig.bone("spine_01", (0, 0.15 * s, zc), (0, 0.95 * s, zc + 0.1 * s), ceph, fwd=(0, 0, 1), mesh=False)
        rig.mb.ellipsoid(rig.P((0, 0.6 * s, zc + 0.08 * s)), (0.4 * s, 0.52 * s, 0.36 * s), [(abd, 1.0)], segs=14, frame=rig.M)
        heads_on(ceph, (0, -0.4 * s, zc + 0.02 * s), spread=0.14, tilt=(0, -0.9, 0.3))
        per = max(1, math.ceil(legs / 2))
        for i in range(legs):
            k, side = i // 2, (1 if i % 2 == 0 else -1)
            ang = math.radians(-55 + 110 * (k / max(1, per - 1))) if per > 1 else 0.0
            out = (side * math.cos(ang), math.sin(ang), 0)
            base = (side * 0.24 * s * math.cos(ang), -0.1 * s + 0.3 * s * math.sin(ang), zc)
            add_sprawl_leg(rig, ceph, base, out, s, index=i, side=side)
        for i in range(arms):
            pair, side = i // 2, (1 if i % 2 == 0 else -1)
            add_sprawl_leg(rig, ceph, (side * (0.08 + 0.05 * pair) * s, -0.42 * s, zc), (side * 0.35, -1, 0), s * 0.55, index=i, side=side, kind="arm", rad=0.03)
        tail_base, tail_parent, wing_parent, wing_at = (0, 1.0 * s, zc + 0.12 * s), abd, abd, (0, 0.35 * s, zc + 0.3 * s)
    elif bt == "CENTIPEDE":
        nseg = max(2, math.ceil(max(2, legs) / 2))
        seg_l, zc = 0.3 * s, 0.32 * s
        par = root
        segs = []
        for i in range(nseg):
            y0 = i * seg_l
            name = "pelvis" if i == 0 else f"spine_{i:02d}"
            par = rig.bone(name, (0, y0, zc), (0, y0 + seg_l, zc), par, fwd=(0, 0, 1), r0=0.15 * s, r1=0.15 * s, sy=0.8, bulge=0.12, blend=(i > 0))
            segs.append(par)
        heads_on(segs[0], (0, -0.06 * s, zc + 0.03 * s), spread=0.14, tilt=(0, -0.92, 0.25))
        for i in range(legs):
            k, side = i // 2, (1 if i % 2 == 0 else -1)
            add_sprawl_leg(rig, segs[min(k, nseg - 1)], (side * 0.13 * s, k * seg_l + seg_l * 0.5, zc), (side, 0, 0), s * 0.6, index=i, side=side, rad=0.03, lens=(0.3, 0.42, 0.32))
        for i in range(arms):
            pair, side = i // 2, (1 if i % 2 == 0 else -1)
            add_sprawl_leg(rig, segs[0], (side * (0.07 + 0.05 * pair) * s, -0.05 * s, zc), (side * 0.5, -1, 0), s * 0.45, index=i, side=side, kind="arm", rad=0.028)
        tail_base, tail_parent, wing_parent, wing_at = (0, nseg * seg_l, zc), segs[-1], segs[min(1, nseg - 1)], (0, seg_l * 1.2, zc + 0.14 * s)
    else:  # NIGHTMARE: N fused human torsos
        T = max(2, p.torso_count)
        par = root
        last = None
        li = ai = 0
        arms_per = max(0, math.ceil(arms / T))
        legs_per = max(0, math.ceil(legs / T))
        hub = None
        for i in range(T):
            tag = "" if i == 0 else f"_t{i + 1:02d}"
            if p.chain_mode == "END_TO_END":
                # torsos lie along +Y, chest toward -Y: each pelvis is fused into the next torso's shoulders
                rig.M = Matrix.Translation((0, i * 0.56 * s, 0.62 * s)) @ Matrix.Rotation(math.radians(90), 4, "X") @ Matrix.Translation((0, 0, -1.42 * s))
            else:
                # back-to-back: torsos stand upright around a shared spine, backs fused together
                ang = 2 * math.pi * i / T
                rig.M = Matrix.Rotation(ang, 4, "Z") @ Matrix.Translation((0, -0.085 * s, 0))
            t = add_torso(rig, par if p.chain_mode == "END_TO_END" else (hub or root), s, tag=tag, base=(0, 0, 0.94 * s))
            if hub is None:
                hub = t["pelvis"]
            if p.chain_mode == "END_TO_END" and last is not None:
                # SDF bridge volume between consecutive torsos
                rig.mb.capsule(rig.P((0, 0, 1.36 * s)), rig.P((0, 0, 1.6 * s)), 0.11 * s, 0.12 * s, t["spine_03"], last["pelvis"], segs=rig.detail)
            if i < heads:
                add_head(rig, t["spine_03"], (0, 0, 1.44 * s), s, tag=tag)
            for k in range(arms_per):
                for side in (1, -1):
                    if ai >= arms:
                        break
                    z = (1.41 - (k // 1) * 0.12) * s
                    if p.chain_mode == "END_TO_END":
                        add_arm(rig, t["spine_03"], (side * 0.185 * s, 0, z), side, s, index=ai, direction=(side * 0.45, -0.85, 0.25), clav=(k == 0), kind="leg", torso=i)
                    else:
                        add_arm(rig, t["spine_03"], (side * 0.185 * s, 0, z), side, s, index=ai, clav=(k == 0), torso=i)
                    ai += 1
            for k in range(legs_per):
                for side in (1, -1):
                    if li >= legs:
                        break
                    if p.chain_mode == "END_TO_END":
                        hipv = Vector((side * 0.11 * s, 0, 0.95 * s))
                        kn = hipv + Vector((side * 0.3 * s, -0.25 * s, 0))
                        an = kn + Vector((side * 0.05 * s, -0.36 * s, 0.05 * s))
                        th = rig.bone("thigh" + ("_l" if side > 0 else "_r"), tuple(hipv), tuple(kn), t["pelvis"], fwd=(0, 0, 1), r0=0.08 * s, r1=0.055 * s, masks=_thigh_mask)
                        ca = rig.bone("calf" + ("_l" if side > 0 else "_r"), tuple(kn), tuple(an), th, fwd=(0, 0, 1), r0=0.055 * s, r1=0.035 * s)
                        ft = rig.bone("foot" + ("_l" if side > 0 else "_r"), tuple(an), tuple(an + Vector((0, -0.1 * s, 0.12 * s))), ca, fwd=(0, 0, 1), r0=0.04 * s, r1=0.03 * s, sy=0.7)
                        rig.limbs.append({"kind": "leg", "index": arms + li, "side": "l" if side > 0 else "r", "bones": [th, ca, ft], "style": "upright", "lift": 1.0, "torso": i})
                    else:
                        add_leg(rig, t["pelvis"], (side * 0.1 * s, -0.02 * s, 0.93 * s), side, s, index=li, torso=i)
                    li += 1
            if p.chain_mode == "END_TO_END":
                par = t["pelvis"]
            last = t
        rig.M = Matrix.Identity(4)
        if p.chain_mode == "END_TO_END":
            tail_base, tail_parent = (0, (T - 1) * 0.56 * s + 0.55 * s, 0.62 * s), last["pelvis"]
            wing_parent, wing_at = hub, (0, 0.1 * s, 0.75 * s)
        else:
            tail_base, tail_parent, wing_parent, wing_at = (0, 0, 0.9 * s), hub, hub, (0, 0, 1.3 * s)
    for i in range(p.tails):
        ang = (i - (p.tails - 1) / 2.0) * 0.35
        add_tail(rig, tail_parent, tail_base, s, index=i, direction=(math.sin(ang), math.cos(ang), -0.2))
    for i in range(p.wings):
        pair, side = i // 2, (1 if i % 2 == 0 else -1)
        add_wing(rig, wing_parent, (wing_at[0] + side * 0.08 * s, wing_at[1] + pair * 0.18 * s, wing_at[2]), side, s * (1.0 - 0.12 * pair), index=i)
    return rig


# ── realise a Rig spec as Blender objects ─────────────────────────────────────

def build_avatar(context, rig, kind, name):
    col = _collection(context)
    arm_obj = find_avatar(kind, context)
    if arm_obj is None:
        arm_obj = bpy.data.objects.new(name, bpy.data.armatures.new(name + "_Rig"))
        col.objects.link(arm_obj)
        arm_obj["qualia_role"] = "avatar"
        arm_obj["qualia_kind"] = kind
        arm_obj.show_in_front = True
        arm_obj.data.display_type = "STICK"
    if context.view_layer.objects.active and context.view_layer.objects.active.mode != "OBJECT":
        try:
            bpy.ops.object.mode_set(mode="OBJECT")
        except RuntimeError:
            pass
    arm_obj.animation_data_clear()
    _activate(arm_obj, context)
    bpy.ops.object.mode_set(mode="EDIT")
    eb = arm_obj.data.edit_bones
    for b in list(eb):
        eb.remove(b)
    made = {}
    for b in rig.bones:
        e = eb.new(b["name"])
        e.head, e.tail = b["head"], b["tail"]
        if (e.tail - e.head).length < 1e-4:
            e.tail = e.head + Vector((0, 0, 0.02))
        if b["parent"] and b["parent"] in made:
            e.parent = made[b["parent"]]
        e.align_roll(b["fwd"])
        made[b["name"]] = e
    bpy.ops.object.mode_set(mode="OBJECT")
    for pb in arm_obj.pose.bones:
        pb.rotation_mode = "QUATERNION"
    arm_obj["qualia_limbs"] = json.dumps(rig.limbs)

    mb = rig.mb
    mesh = bpy.data.meshes.new(name + "_BodyMesh")
    mesh.from_pydata(mb.verts, [], mb.faces)
    mesh.polygons.foreach_set("material_index", mb.face_mat)
    mesh.polygons.foreach_set("use_smooth", [True] * len(mb.faces))
    a = mesh.attributes.new("q_radial", "FLOAT_VECTOR", "POINT")
    a.data.foreach_set("vector", [c for v in mb.radial for c in v])
    for k in MASKS:
        at = mesh.attributes.new(k, "FLOAT", "POINT")
        at.data.foreach_set("value", mb.masks[k])
    at = mesh.attributes.new("q_prosthetic", "FLOAT", "POINT")
    at.data.foreach_set("value", mb.pros)
    mesh.update()

    skin, pros = ensure_skin_material(), ensure_prosthetic_material()
    objs = {}
    for role, oname in (("body", name + "_Body"), ("cage", name + "_Cage")):
        o = child_by_role(arm_obj, role)
        if o is None:
            o = bpy.data.objects.new(oname, mesh)
            col.objects.link(o)
            o.parent = arm_obj
            o["qualia_role"] = role
        else:
            old = o.data
            o.data = mesh
            if old.users == 0:
                bpy.data.meshes.remove(old)
        o.vertex_groups.clear()
        groups = {}
        for vi, ws in enumerate(mb.weights):
            for bone, w in ws:
                groups.setdefault(bone, {}).setdefault(round(w, 2), []).append(vi)
        for b in rig.bones:  # keep group order identical on body and cage
            vg = o.vertex_groups.new(name=b["name"])
            for w, idx in groups.get(b["name"], {}).items():
                if w > 0:
                    vg.add(idx, w, "REPLACE")
        o.modifiers.clear()
        objs[role] = o
    while len(mesh.materials) < 2:
        mesh.materials.append(None)
    mesh.materials[0], mesh.materials[1] = skin, pros

    body, cage = objs["body"], objs["cage"]
    m = body.modifiers.new(GN_MORPH, "NODES")
    m.node_group = ensure_morph_group()
    am = body.modifiers.new("QUALIA_Armature", "ARMATURE")
    am.object = arm_obj
    sk = body.modifiers.new(GN_SKIN, "NODES")
    sk.node_group = ensure_skin_group()
    set_mod_input(body, GN_SKIN, "Skin Material", skin)
    set_mod_input(body, GN_SKIN, "Prosthetic Material", pros)
    mc = cage.modifiers.new(GN_MORPH, "NODES")
    mc.node_group = ensure_morph_group()
    cage.hide_render = True
    cage.display_type = "WIRE"
    cage.hide_set(True)
    return arm_obj, body, cage


def _measure_height(A, p, h):
    old = p.h_height
    _busy["lock"] = True
    try:
        p.h_height = h
        co, _ = compute_human_coords(A, p)
    finally:
        p.h_height = old
        _busy["lock"] = False
    z = co[A.objects["body"]["verts_full"], 2]
    return float(z.max() - z.min())


def _match_height(context=None):
    """Translate the 'height in metres' control into the anatomical height morph (no fake scaling)."""
    p = _props(context)
    A = human_assets()
    if A is None or p.height_mode != "METRES":
        return
    h0, hmid, h1 = _measure_height(A, p, 0.0), _measure_height(A, p, 0.5), _measure_height(A, p, 1.0)
    if p.height <= hmid:
        t = 0.5 * (p.height - h0) / max(1e-4, hmid - h0)
    else:
        t = 0.5 + 0.5 * (p.height - hmid) / max(1e-4, h1 - hmid)
    t = max(0.0, min(1.0, t))
    _busy["lock"] = True
    try:
        p.h_height = t
    finally:
        _busy["lock"] = False
    av = find_avatar("human", context)
    if av is not None:
        hm = h0 + (hmid - h0) * (t / 0.5) if t <= 0.5 else hmid + (h1 - hmid) * ((t - 0.5) / 0.5)
        f = p.height / hm if hm > 0 else 1.0  # beyond the anatomical range (giants / tiny folk): uniform scale for the rest
        av.scale = (f, f, f) if abs(f - 1) > 0.01 else (1, 1, 1)


def apply_human_params(context=None):
    p = _props(context)
    av = find_avatar("human", context)
    if av is None:
        return
    if av.get("qualia_mh"):
        apply_mh_morphs(context)
        return
    body, cage = child_by_role(av, "body"), child_by_role(av, "cage")
    for prop, label, _attr, _k in MORPH_INPUTS:
        for o in (body, cage):
            set_mod_input(o, GN_MORPH, label, float(getattr(p, prop)))
    for o in (body, cage):
        set_mod_input(o, GN_MORPH, "Bust Shape", float(p.bust_shape))
    sc = p.height / 1.76
    av.scale = (sc, sc, sc)
    set_mod_input(body, GN_SKIN, "Enable", bool(p.sdf_skin))
    set_mod_input(body, GN_SKIN, "Voxel Size", float(p.sdf_voxel))
    set_mod_input(body, GN_SKIN, "Smooth", 4)
    hair = child_by_role(av, "hair")
    if hair is not None:
        hair.update_tag()


def apply_creature_params(context=None):
    p = _props(context)
    av = find_avatar("creature", context)
    if av is None:
        return
    body = child_by_role(av, "body")
    set_mod_input(body, GN_SKIN, "Enable", bool(p.creature_sdf))
    set_mod_input(body, GN_SKIN, "Voxel Size", float(p.creature_voxel))


# ─────────────────────────────────────────────────────────────────────────────
# Geometry Node trees
# ─────────────────────────────────────────────────────────────────────────────

def _new_group(name, sockets):
    """sockets: [(label, in_out, type, default, min, max)]"""
    old = bpy.data.node_groups.get(name)
    if old is not None and old.get("qualia_version") == GN_VERSION:
        return old, False
    if old is not None:
        old.name = name + "_old"
    ng = bpy.data.node_groups.new(name, "GeometryNodeTree")
    ng["qualia_version"] = GN_VERSION
    ng.is_modifier = True
    for label, io, typ, default, lo, hi in sockets:
        s = ng.interface.new_socket(name=label, in_out=io, socket_type=typ)
        if default is not None and hasattr(s, "default_value"):
            s.default_value = default
        if lo is not None and hasattr(s, "min_value"):
            s.min_value, s.max_value = lo, hi
    return ng, True


def ensure_morph_group():
    socks = [("Geometry", "INPUT", "NodeSocketGeometry", None, None, None), ("Geometry", "OUTPUT", "NodeSocketGeometry", None, None, None)]
    for _prop, label, _attr, _k in MORPH_INPUTS:
        lo = -1.0 if label in ("Waist", "Hips") else 0.0
        socks.append((label, "INPUT", "NodeSocketFloat", 0.0, lo, 1.0))
    socks.append(("Bust Shape", "INPUT", "NodeSocketFloat", 0.5, 0.0, 1.0))
    ng, fresh = _new_group(GN_MORPH, socks)
    if not fresh:
        return ng
    N, Lk = ng.nodes, ng.links
    gin, gout = N.new("NodeGroupInput"), N.new("NodeGroupOutput")
    gin.location, gout.location = (-900, 0), (700, 0)
    total = None
    for i, (_prop, label, attr, k) in enumerate(MORPH_INPUTS):
        na = N.new("GeometryNodeInputNamedAttribute")
        na.data_type = "FLOAT"
        na.inputs["Name"].default_value = attr
        na.location = (-700, -120 * i)
        mul = N.new("ShaderNodeMath")
        mul.operation = "MULTIPLY"
        mul.location = (-500, -120 * i)
        Lk.new(_sock(na.outputs, "Attribute"), mul.inputs[0])
        Lk.new(gin.outputs[label], mul.inputs[1])
        mk = N.new("ShaderNodeMath")
        mk.operation = "MULTIPLY"
        mk.inputs[1].default_value = k
        mk.location = (-330, -120 * i)
        Lk.new(mul.outputs[0], mk.inputs[0])
        if total is None:
            total = mk.outputs[0]
        else:
            add = N.new("ShaderNodeMath")
            add.operation = "ADD"
            add.location = (-160, -120 * i)
            Lk.new(total, add.inputs[0])
            Lk.new(mk.outputs[0], add.inputs[1])
            total = add.outputs[0]
    rad = N.new("GeometryNodeInputNamedAttribute")
    rad.data_type = "FLOAT_VECTOR"
    rad.inputs["Name"].default_value = "q_radial"
    rad.location = (-160, 200)
    scale = N.new("ShaderNodeVectorMath")
    scale.operation = "SCALE"
    scale.location = (40, 120)
    Lk.new(_sock(rad.outputs, "Attribute"), scale.inputs[0])
    Lk.new(total, scale.inputs["Scale"])
    # bust projection + shape (teardrop drop)
    bm = N.new("GeometryNodeInputNamedAttribute")
    bm.data_type = "FLOAT"
    bm.inputs["Name"].default_value = "q_bust"
    bm.location = (-700, 420)
    b1 = N.new("ShaderNodeMath")
    b1.operation = "MULTIPLY"
    b1.location = (-500, 420)
    Lk.new(_sock(bm.outputs, "Attribute"), b1.inputs[0])
    Lk.new(gin.outputs["Bust"], b1.inputs[1])
    fwd = N.new("ShaderNodeMath")
    fwd.operation = "MULTIPLY"
    fwd.inputs[1].default_value = -0.05
    fwd.location = (-330, 470)
    Lk.new(b1.outputs[0], fwd.inputs[0])
    drop = N.new("ShaderNodeMath")
    drop.operation = "MULTIPLY"
    drop.location = (-330, 330)
    Lk.new(b1.outputs[0], drop.inputs[0])
    Lk.new(gin.outputs["Bust Shape"], drop.inputs[1])
    drop2 = N.new("ShaderNodeMath")
    drop2.operation = "MULTIPLY"
    drop2.inputs[1].default_value = -0.06
    drop2.location = (-160, 330)
    Lk.new(drop.outputs[0], drop2.inputs[0])
    comb = N.new("ShaderNodeCombineXYZ")
    comb.location = (40, 380)
    Lk.new(fwd.outputs[0], comb.inputs["Y"])
    Lk.new(drop2.outputs[0], comb.inputs["Z"])
    addv = N.new("ShaderNodeVectorMath")
    addv.operation = "ADD"
    addv.location = (220, 200)
    Lk.new(scale.outputs[0], addv.inputs[0])
    Lk.new(comb.outputs[0], addv.inputs[1])
    sp = N.new("GeometryNodeSetPosition")
    sp.location = (400, 0)
    Lk.new(gin.outputs["Geometry"], sp.inputs["Geometry"])
    Lk.new(addv.outputs[0], sp.inputs["Offset"])
    st = N.new("GeometryNodeStoreNamedAttribute")
    st.data_type = "FLOAT"
    st.domain = "POINT"
    st.inputs["Name"].default_value = "q_stretch"
    st.location = (560, 0)
    Lk.new(sp.outputs[0], st.inputs["Geometry"])
    Lk.new(total, _sock(st.inputs, "Value"))
    Lk.new(st.outputs[0], gout.inputs["Geometry"])
    return ng


def ensure_skin_group():
    ng, fresh = _new_group(GN_SKIN, [
        ("Geometry", "INPUT", "NodeSocketGeometry", None, None, None), ("Geometry", "OUTPUT", "NodeSocketGeometry", None, None, None),
        ("Enable", "INPUT", "NodeSocketBool", True, None, None), ("Voxel Size", "INPUT", "NodeSocketFloat", 0.014, 0.004, 0.2),
        ("Smooth", "INPUT", "NodeSocketInt", 6, 0, 40),
        ("Skin Material", "INPUT", "NodeSocketMaterial", None, None, None), ("Prosthetic Material", "INPUT", "NodeSocketMaterial", None, None, None),
    ])
    if not fresh:
        return ng
    N, Lk = ng.nodes, ng.links
    gin, gout = N.new("NodeGroupInput"), N.new("NodeGroupOutput")
    gin.location, gout.location = (-900, 0), (1100, 0)
    pa = N.new("GeometryNodeInputNamedAttribute")
    pa.data_type = "FLOAT"
    pa.inputs["Name"].default_value = "q_prosthetic"
    pa.location = (-900, -220)
    cmp_ = N.new("FunctionNodeCompare")
    cmp_.data_type = "FLOAT"
    cmp_.operation = "GREATER_THAN"
    cmp_.location = (-720, -220)
    Lk.new(_sock(pa.outputs, "Attribute"), _sock(cmp_.inputs, "A"))
    _sock(cmp_.inputs, "B").default_value = 0.5
    sep = N.new("GeometryNodeSeparateGeometry")
    sep.domain = "POINT"
    sep.location = (-540, 0)
    Lk.new(gin.outputs["Geometry"], sep.inputs["Geometry"])
    Lk.new(cmp_.outputs[0], sep.inputs["Selection"])
    # organic part: SDF-style remesh so every overlapping limb fuses into one skin
    m2v = N.new("GeometryNodeMeshToVolume")
    m2v.resolution_mode = "VOXEL_SIZE"
    m2v.location = (-340, 160)
    Lk.new(sep.outputs["Inverted"], m2v.inputs["Mesh"])
    Lk.new(gin.outputs["Voxel Size"], m2v.inputs["Voxel Size"])
    # a thin interior band + low threshold keeps the fused surface on the original silhouette
    band = N.new("ShaderNodeMath")
    band.operation = "MULTIPLY"
    band.inputs[1].default_value = 3.0
    band.location = (-540, 300)
    Lk.new(gin.outputs["Voxel Size"], band.inputs[0])
    Lk.new(band.outputs[0], m2v.inputs["Interior Band Width"])
    v2m = N.new("GeometryNodeVolumeToMesh")
    v2m.resolution_mode = "VOXEL_SIZE"
    v2m.location = (-140, 160)
    Lk.new(m2v.outputs[0], v2m.inputs["Volume"])
    Lk.new(gin.outputs["Voxel Size"], v2m.inputs["Voxel Size"])
    v2m.inputs["Threshold"].default_value = 0.08
    v2m.inputs["Adaptivity"].default_value = 0.08
    pos = N.new("GeometryNodeInputPosition")
    pos.location = (-140, 360)
    blur = N.new("GeometryNodeBlurAttribute")
    blur.data_type = "FLOAT_VECTOR"
    blur.location = (60, 340)
    Lk.new(pos.outputs[0], _sock(blur.inputs, "Value"))
    Lk.new(gin.outputs["Smooth"], blur.inputs["Iterations"])
    sp = N.new("GeometryNodeSetPosition")
    sp.location = (260, 160)
    Lk.new(v2m.outputs[0], sp.inputs["Geometry"])
    Lk.new(_sock(blur.outputs, "Value"), sp.inputs["Position"])
    sw = N.new("GeometryNodeSwitch")
    sw.input_type = "GEOMETRY"
    sw.location = (460, 60)
    Lk.new(gin.outputs["Enable"], sw.inputs["Switch"])
    Lk.new(sep.outputs["Inverted"], sw.inputs["False"])
    Lk.new(sp.outputs[0], sw.inputs["True"])
    ss = N.new("GeometryNodeSetShadeSmooth")
    ss.location = (640, 60)
    Lk.new(sw.outputs[0], ss.inputs["Geometry"])
    sm = N.new("GeometryNodeSetMaterial")
    sm.location = (800, 60)
    Lk.new(ss.outputs[0], sm.inputs["Geometry"])
    Lk.new(gin.outputs["Skin Material"], sm.inputs["Material"])
    pm = N.new("GeometryNodeSetMaterial")
    pm.location = (460, -200)
    Lk.new(sep.outputs["Selection"], pm.inputs["Geometry"])
    Lk.new(gin.outputs["Prosthetic Material"], pm.inputs["Material"])
    jn = N.new("GeometryNodeJoinGeometry")
    jn.location = (960, 0)
    Lk.new(sm.outputs[0], jn.inputs[0])
    Lk.new(pm.outputs[0], jn.inputs[0])
    Lk.new(jn.outputs[0], gout.inputs["Geometry"])
    return ng


HAIR_INPUTS = [
    ("Head Radius", "NodeSocketFloat", 0.1, 0.02, 1.0), ("Mode", "NodeSocketInt", 0, 0, 3), ("Density", "NodeSocketInt", 60, 1, 20000),
    ("Length", "NodeSocketFloat", 0.28, 0.01, 2.0), ("Thickness", "NodeSocketFloat", 0.02, 0.0002, 0.2), ("Taper", "NodeSocketFloat", 0.85, 0.0, 1.0),
    ("Curl Radius", "NodeSocketFloat", 0.0, 0.0, 0.1), ("Curl Turns", "NodeSocketFloat", 3.0, 0.0, 30.0), ("Frizz", "NodeSocketFloat", 0.0, 0.0, 0.1),
    ("Gravity", "NodeSocketFloat", 0.8, 0.0, 3.0), ("Sweep", "NodeSocketFloat", 0.25, -1.0, 1.0), ("Sides", "NodeSocketInt", 6, 3, 16),
    ("Braid", "NodeSocketFloat", 0.0, 0.0, 0.05), ("Buns", "NodeSocketInt", 0, 0, 2), ("Stiffness", "NodeSocketFloat", 0.18, 0.01, 1.0),
    ("Damping", "NodeSocketFloat", 0.12, 0.0, 1.0), ("Seed", "NodeSocketInt", 1, 0, 9999), ("Material", "NodeSocketMaterial", None, None, None),
    ("Use Input Scalp", "NodeSocketBool", False, None, None), ("Head Center", "NodeSocketVector", (0.0, 0.0, 0.0), None, None),
    ("Bangs", "NodeSocketFloat", 0.85, 0.0, 1.0), ("Volume", "NodeSocketFloat", 0.3, 0.0, 1.0), ("Flatness", "NodeSocketFloat", 1.0, 0.05, 1.0),
]
HAIR_MODES = {  # preset values per generator mode
    "ANIME": {"Mode": 0, "Flatness": 0.55, "Density": 260, "Thickness": 0.012, "Taper": 0.92, "Curl Radius": 0.0, "Frizz": 0.0, "Sides": 8, "Braid": 0.0, "Buns": 0, "Gravity": 1.4},
    "SALON": {"Mode": 1, "Flatness": 0.8, "Density": 160, "Thickness": 0.006, "Taper": 0.35, "Curl Radius": 0.018, "Curl Turns": 5.0, "Frizz": 0.0, "Sides": 6, "Braid": 0.0, "Buns": 0, "Gravity": 1.0},
    "STRANDS": {"Mode": 2, "Flatness": 1.0, "Density": 2600, "Thickness": 0.0012, "Taper": 0.6, "Curl Radius": 0.0, "Frizz": 0.006, "Sides": 3, "Braid": 0.0, "Buns": 0, "Gravity": 1.1},
    "PHYSICS": {"Mode": 3, "Flatness": 0.55, "Density": 260, "Thickness": 0.012, "Taper": 0.9, "Curl Radius": 0.0, "Frizz": 0.0, "Sides": 5, "Braid": 0.0, "Buns": 0, "Gravity": 0.9},
}


def ensure_hair_group():
    socks = [("Geometry", "INPUT", "NodeSocketGeometry", None, None, None), ("Geometry", "OUTPUT", "NodeSocketGeometry", None, None, None)]
    socks += [(n, "INPUT", t, d, lo, hi) for n, t, d, lo, hi in HAIR_INPUTS]
    ng, fresh = _new_group(GN_HAIR, socks)
    if not fresh:
        return ng
    N, Lk = ng.nodes, ng.links
    gin, gout = N.new("NodeGroupInput"), N.new("NodeGroupOutput")

    def math_(op, a=None, b=None, c=None):
        n = N.new("ShaderNodeMath")
        n.operation = op
        for i, v in enumerate((a, b, c)):
            if v is None:
                continue
            if isinstance(v, (int, float)):
                n.inputs[i].default_value = v
            else:
                Lk.new(v, n.inputs[i])
        return n.outputs[0]

    def vmath(op, a=None, b=None, scale=None):
        n = N.new("ShaderNodeVectorMath")
        n.operation = op
        for i, v in enumerate((a, b)):
            if v is None:
                continue
            if isinstance(v, (tuple, list)):
                n.inputs[i].default_value = v
            else:
                Lk.new(v, n.inputs[i])
        if scale is not None:
            if isinstance(scale, (int, float)):
                n.inputs["Scale"].default_value = scale
            else:
                Lk.new(scale, n.inputs["Scale"])
        return n.outputs[0]

    G = gin.outputs
    # scalp: upper/back cap of a sphere
    sph = N.new("GeometryNodeMeshUVSphere")
    sph.inputs["Segments"].default_value = 24
    sph.inputs["Rings"].default_value = 14
    Lk.new(G["Head Radius"], sph.inputs["Radius"])
    pos = N.new("GeometryNodeInputPosition")
    sx = N.new("ShaderNodeSeparateXYZ")
    Lk.new(pos.outputs[0], sx.inputs[0])
    # keep where z > 0.15R, and drop the face area (front = -Y, lower half)
    zlim = math_("MULTIPLY", G["Head Radius"], 0.12)
    below = N.new("FunctionNodeCompare")
    below.data_type, below.operation = "FLOAT", "LESS_THAN"
    Lk.new(sx.outputs["Z"], _sock(below.inputs, "A"))
    Lk.new(zlim, _sock(below.inputs, "B"))
    front = N.new("FunctionNodeCompare")
    front.data_type, front.operation = "FLOAT", "LESS_THAN"
    Lk.new(sx.outputs["Y"], _sock(front.inputs, "A"))
    Lk.new(math_("MULTIPLY", G["Head Radius"], -0.55), _sock(front.inputs, "B"))
    low = N.new("FunctionNodeCompare")
    low.data_type, low.operation = "FLOAT", "LESS_THAN"
    Lk.new(sx.outputs["Z"], _sock(low.inputs, "A"))
    Lk.new(math_("MULTIPLY", G["Head Radius"], 0.62), _sock(low.inputs, "B"))
    face = N.new("FunctionNodeBooleanMath")
    face.operation = "AND"
    Lk.new(front.outputs[0], face.inputs[0])
    Lk.new(low.outputs[0], face.inputs[1])
    kill = N.new("FunctionNodeBooleanMath")
    kill.operation = "OR"
    Lk.new(below.outputs[0], kill.inputs[0])
    Lk.new(face.outputs[0], kill.inputs[1])
    dele = N.new("GeometryNodeDeleteGeometry")
    dele.domain = "POINT"
    Lk.new(sph.outputs[0], dele.inputs["Geometry"])
    Lk.new(kill.outputs[0], dele.inputs["Selection"])
    # roots
    dist = N.new("GeometryNodeDistributePointsOnFaces")
    dist.distribute_method = "RANDOM"
    scalp_sw = N.new("GeometryNodeSwitch")
    scalp_sw.input_type = "GEOMETRY"
    Lk.new(G["Use Input Scalp"], scalp_sw.inputs["Switch"])
    Lk.new(dele.outputs[0], scalp_sw.inputs["False"])
    Lk.new(G["Geometry"], scalp_sw.inputs["True"])
    Lk.new(scalp_sw.outputs[0], dist.inputs["Mesh"])
    Lk.new(G["Seed"], dist.inputs["Seed"])
    area = math_("MULTIPLY", math_("MULTIPLY", G["Head Radius"], G["Head Radius"]), 4.2)  # ~ scalp area
    Lk.new(math_("DIVIDE", G["Density"], area), dist.inputs["Density"])
    line = N.new("GeometryNodeCurvePrimitiveLine")
    line.inputs["End"].default_value = (0, 0, 1)
    rootpos = N.new("GeometryNodeInputPosition")
    sroot = N.new("GeometryNodeStoreNamedAttribute")
    sroot.data_type, sroot.domain = "FLOAT_VECTOR", "POINT"
    sroot.inputs["Name"].default_value = "q_root"
    Lk.new(dist.outputs["Points"], sroot.inputs["Geometry"])
    Lk.new(rootpos.outputs[0], _sock(sroot.inputs, "Value"))
    inst = N.new("GeometryNodeInstanceOnPoints")
    Lk.new(sroot.outputs[0], inst.inputs["Points"])
    Lk.new(line.outputs[0], inst.inputs["Instance"])
    Lk.new(dist.outputs["Rotation"], inst.inputs["Rotation"])
    idx = N.new("GeometryNodeInputIndex")
    sid = N.new("GeometryNodeStoreNamedAttribute")
    sid.data_type, sid.domain = "INT", "INSTANCE"
    sid.inputs["Name"].default_value = "strand_id"
    Lk.new(inst.outputs[0], sid.inputs["Geometry"])
    Lk.new(idx.outputs[0], _sock(sid.inputs, "Value"))
    real = N.new("GeometryNodeRealizeInstances")
    Lk.new(sid.outputs[0], real.inputs["Geometry"])
    # braid: triple every strand
    is_braid = N.new("FunctionNodeCompare")
    is_braid.data_type, is_braid.operation = "FLOAT", "GREATER_THAN"
    Lk.new(G["Braid"], _sock(is_braid.inputs, "A"))
    _sock(is_braid.inputs, "B").default_value = 0.0001
    amt = N.new("GeometryNodeSwitch")
    amt.input_type = "INT"
    Lk.new(is_braid.outputs[0], amt.inputs["Switch"])
    amt.inputs["False"].default_value = 1
    amt.inputs["True"].default_value = 3
    dup = N.new("GeometryNodeDuplicateElements")
    dup.domain = "SPLINE"
    Lk.new(real.outputs[0], dup.inputs["Geometry"])
    Lk.new(amt.outputs[0], dup.inputs["Amount"])
    sdi = N.new("GeometryNodeStoreNamedAttribute")
    sdi.data_type, sdi.domain = "INT", "CURVE"
    sdi.inputs["Name"].default_value = "ply"
    Lk.new(dup.outputs["Geometry"], sdi.inputs["Geometry"])
    Lk.new(dup.outputs["Duplicate Index"], _sock(sdi.inputs, "Value"))
    res = N.new("GeometryNodeResampleCurve")
    res.mode = "COUNT"
    res.inputs["Count"].default_value = 14
    Lk.new(sdi.outputs[0], res.inputs["Curve"])
    # per-strand random length
    strand = N.new("GeometryNodeInputNamedAttribute")
    strand.data_type = "INT"
    strand.inputs["Name"].default_value = "strand_id"
    rnd = N.new("FunctionNodeRandomValue")
    rnd.data_type = "FLOAT"
    _sock(rnd.inputs, "Min").default_value = 0.7
    _sock(rnd.inputs, "Max").default_value = 1.15
    Lk.new(_sock(strand.outputs, "Attribute"), rnd.inputs["ID"])
    Lk.new(G["Seed"], rnd.inputs["Seed"])
    slen = math_("MULTIPLY", G["Length"], _sock(rnd.outputs, "Value"))
    par = N.new("GeometryNodeSplineParameter")
    t = par.outputs["Factor"]
    t2 = math_("MULTIPLY", t, t)
    # the unit line is scaled to strand length along its own direction: p = root + (p - root) * len
    tang = N.new("GeometryNodeInputTangent")
    nrm = N.new("GeometryNodeInputNormal")
    # combed strand: lifts off the scalp a little, flows outward around the head, then falls.
    # front strands are shortened into bangs so they frame the face instead of covering it.
    rootn = N.new("GeometryNodeInputNamedAttribute")
    rootn.data_type = "FLOAT_VECTOR"
    rootn.inputs["Name"].default_value = "q_root"
    rel = vmath("SUBTRACT", _sock(rootn.outputs, "Attribute"), G["Head Center"])
    rsep = N.new("ShaderNodeSeparateXYZ")
    Lk.new(rel, rsep.inputs[0])
    front = math_("MINIMUM", math_("MAXIMUM", math_("DIVIDE", math_("MULTIPLY", rsep.outputs["Y"], -1.0), G["Head Radius"]), 0.0), 1.0)
    slen = math_("MULTIPLY", slen, math_("MAXIMUM", math_("SUBTRACT", 1.0, math_("MULTIPLY", math_("POWER", front, 1.5), G["Bangs"])), 0.12))
    hz = N.new("ShaderNodeCombineXYZ")
    Lk.new(rsep.outputs["X"], hz.inputs["X"])
    Lk.new(rsep.outputs["Y"], hz.inputs["Y"])
    outh = vmath("NORMALIZE", hz.outputs[0])
    lift = vmath("SCALE", tang.outputs[0], scale=math_("MULTIPLY", math_("MULTIPLY", math_("SQRT", t), slen), 0.1))
    spread = vmath("SCALE", outh, scale=math_("MULTIPLY", math_("MULTIPLY", math_("MINIMUM", math_("MULTIPLY", t, 2.5), 1.0), slen), G["Volume"]))
    grow = vmath("ADD", vmath("SCALE", tang.outputs[0], scale=math_("MULTIPLY", t, -1.0)), vmath("ADD", lift, spread))
    grav = vmath("SCALE", (0, 0, -1), scale=math_("MULTIPLY", math_("MULTIPLY", math_("ADD", math_("MULTIPLY", t, 0.55), math_("MULTIPLY", t2, 0.45)), slen), math_("DIVIDE", G["Gravity"], 1.4)))
    sweep = vmath("SCALE", (0, 1, 0), scale=math_("MULTIPLY", math_("MULTIPLY", t, slen), G["Sweep"]))
    # curl / braid helix in the strand's normal frame
    binorm = vmath("CROSS_PRODUCT", tang.outputs[0], nrm.outputs[0])
    ply = N.new("GeometryNodeInputNamedAttribute")
    ply.data_type = "INT"
    ply.inputs["Name"].default_value = "ply"
    rph = N.new("FunctionNodeRandomValue")
    rph.data_type = "FLOAT"
    _sock(rph.inputs, "Max").default_value = 6.283
    Lk.new(_sock(strand.outputs, "Attribute"), rph.inputs["ID"])
    phase = math_("ADD", math_("MULTIPLY", t, math_("MULTIPLY", G["Curl Turns"], 6.2832)), math_("ADD", _sock(rph.outputs, "Value"), math_("MULTIPLY", _sock(ply.outputs, "Attribute"), 2.0944)))
    amp = math_("ADD", math_("MULTIPLY", G["Curl Radius"], math_("MINIMUM", math_("MULTIPLY", t, 4.0), 1.0)), G["Braid"])
    hel = vmath("ADD", vmath("SCALE", nrm.outputs[0], scale=math_("MULTIPLY", math_("COSINE", phase), amp)),
                vmath("SCALE", binorm, scale=math_("MULTIPLY", math_("SINE", phase), amp)))
    noise = N.new("ShaderNodeTexNoise")
    noise.inputs["Scale"].default_value = 30.0
    frz = vmath("SCALE", vmath("SUBTRACT", noise.outputs[1], (0.5, 0.5, 0.5)), scale=math_("MULTIPLY", G["Frizz"], math_("MULTIPLY", t, 2.0)))
    off = vmath("ADD", vmath("ADD", grow, grav), vmath("ADD", vmath("ADD", sweep, hel), frz))
    shape = N.new("GeometryNodeSetPosition")
    Lk.new(res.outputs[0], shape.inputs["Geometry"])
    Lk.new(off, shape.inputs["Offset"])
    rest = shape.outputs[0]

    # ── mode 3: spring physics in a simulation zone (hair lags behind head motion, then settles) ──
    sim_ok = True
    try:
        sim_in, sim_out = N.new("GeometryNodeSimulationInput"), N.new("GeometryNodeSimulationOutput")
        sim_in.pair_with_output(sim_out)
        sim_out.state_items.new("VECTOR", "Velocity")
        selfo = N.new("GeometryNodeSelfObject")
        oinfo = N.new("GeometryNodeObjectInfo")
        oinfo.transform_space = "ORIGINAL"
        Lk.new(selfo.outputs[0], oinfo.inputs[0])
        inv = N.new("FunctionNodeInvertMatrix")
        Lk.new(oinfo.outputs["Transform"], inv.inputs[0])
        # rest shape in world space, sampled by point index
        rp = N.new("GeometryNodeInputPosition")
        ridx = N.new("GeometryNodeInputIndex")
        samp = N.new("GeometryNodeSampleIndex")
        samp.data_type, samp.domain = "FLOAT_VECTOR", "POINT"
        Lk.new(rest, samp.inputs["Geometry"])
        Lk.new(rp.outputs[0], _sock(samp.inputs, "Value"))
        Lk.new(ridx.outputs[0], samp.inputs["Index"])
        tw = N.new("FunctionNodeTransformPoint")
        Lk.new(_sock(samp.outputs, "Value"), tw.inputs["Vector"])
        Lk.new(oinfo.outputs["Transform"], tw.inputs["Transform"])
        # first frame: move rest geometry into world space
        init = N.new("GeometryNodeSetPosition")
        Lk.new(rest, init.inputs["Geometry"])
        itw = N.new("FunctionNodeTransformPoint")
        ip = N.new("GeometryNodeInputPosition")
        Lk.new(ip.outputs[0], itw.inputs["Vector"])
        Lk.new(oinfo.outputs["Transform"], itw.inputs["Transform"])
        Lk.new(itw.outputs[0], init.inputs["Position"])
        Lk.new(init.outputs[0], sim_in.inputs["Geometry"])
        cur = N.new("GeometryNodeInputPosition")
        to_rest = vmath("SUBTRACT", tw.outputs[0], cur.outputs[0])
        vel = vmath("SCALE", vmath("ADD", sim_in.outputs["Velocity"], vmath("SCALE", to_rest, scale=G["Stiffness"])), scale=math_("SUBTRACT", 1.0, G["Damping"]))
        par2 = N.new("GeometryNodeSplineParameter")
        pin = math_("MINIMUM", math_("MULTIPLY", par2.outputs["Factor"], 3.0), 1.0)  # roots stay glued to the scalp
        newp = N.new("ShaderNodeMix")
        newp.data_type = "VECTOR"
        Lk.new(pin, newp.inputs[0])
        Lk.new(tw.outputs[0], newp.inputs[4])
        Lk.new(vmath("ADD", cur.outputs[0], vel), newp.inputs[5])
        step = N.new("GeometryNodeSetPosition")
        Lk.new(sim_in.outputs["Geometry"], step.inputs["Geometry"])
        Lk.new(newp.outputs[1], step.inputs["Position"])
        Lk.new(step.outputs[0], sim_out.inputs["Geometry"])
        Lk.new(vel, sim_out.inputs["Velocity"])
        back = N.new("GeometryNodeSetPosition")
        btw = N.new("FunctionNodeTransformPoint")
        bp = N.new("GeometryNodeInputPosition")
        Lk.new(bp.outputs[0], btw.inputs["Vector"])
        Lk.new(inv.outputs[0], btw.inputs["Transform"])
        Lk.new(sim_out.outputs["Geometry"], back.inputs["Geometry"])
        Lk.new(btw.outputs[0], back.inputs["Position"])
        is_phys = N.new("FunctionNodeCompare")
        is_phys.data_type, is_phys.operation = "INT", "EQUAL"
        Lk.new(G["Mode"], _sock(is_phys.inputs, "A"))
        _sock(is_phys.inputs, "B").default_value = 3
        psw = N.new("GeometryNodeSwitch")
        psw.input_type = "GEOMETRY"
        Lk.new(is_phys.outputs[0], psw.inputs["Switch"])
        Lk.new(rest, psw.inputs["False"])
        Lk.new(back.outputs[0], psw.inputs["True"])
        strands = psw.outputs[0]
    except Exception as e:  # keep the other three modes alive on Blender builds without these nodes
        print("[QUALIA] hair physics zone unavailable:", e)
        sim_ok = False
        strands = rest
    ng["qualia_sim"] = sim_ok

    # strand -> mesh
    par3 = N.new("GeometryNodeSplineParameter")
    taper = math_("SUBTRACT", 1.0, math_("MULTIPLY", G["Taper"], math_("POWER", par3.outputs["Factor"], 1.6)))
    srad = N.new("GeometryNodeSetCurveRadius")
    Lk.new(strands, srad.inputs["Curve"])
    Lk.new(math_("MULTIPLY", G["Thickness"], taper), srad.inputs["Radius"])
    prof = N.new("GeometryNodeCurvePrimitiveCircle")
    Lk.new(G["Sides"], prof.inputs["Resolution"])
    prof.inputs["Radius"].default_value = 1.0
    flat = N.new("GeometryNodeTransform")
    Lk.new(prof.outputs[0], flat.inputs["Geometry"])
    fsc = N.new("ShaderNodeCombineXYZ")
    fsc.inputs["X"].default_value = 1.0
    Lk.new(G["Flatness"], fsc.inputs["Y"])
    fsc.inputs["Z"].default_value = 1.0
    Lk.new(fsc.outputs[0], flat.inputs["Scale"])
    c2m = N.new("GeometryNodeCurveToMesh")
    Lk.new(srad.outputs[0], c2m.inputs["Curve"])
    Lk.new(flat.outputs[0], c2m.inputs["Profile Curve"])
    c2m.inputs["Fill Caps"].default_value = True
    # salon buns: coiled spirals on the crown
    spir = N.new("GeometryNodeCurveSpiral")
    spir.inputs["Resolution"].default_value = 24
    spir.inputs["Rotations"].default_value = 5.0
    Lk.new(math_("MULTIPLY", G["Head Radius"], 0.42), spir.inputs["Start Radius"])
    Lk.new(math_("MULTIPLY", G["Head Radius"], 0.08), spir.inputs["End Radius"])
    Lk.new(math_("MULTIPLY", G["Head Radius"], 0.5), spir.inputs["Height"])
    brad = N.new("GeometryNodeSetCurveRadius")
    Lk.new(spir.outputs[0], brad.inputs["Curve"])
    Lk.new(math_("MULTIPLY", G["Head Radius"], 0.17), brad.inputs["Radius"])
    bprof = N.new("GeometryNodeCurvePrimitiveCircle")
    bprof.inputs["Resolution"].default_value = 8
    bmesh_ = N.new("GeometryNodeCurveToMesh")
    Lk.new(brad.outputs[0], bmesh_.inputs["Curve"])
    Lk.new(bprof.outputs[0], bmesh_.inputs["Profile Curve"])
    bmesh_.inputs["Fill Caps"].default_value = True
    pts = N.new("GeometryNodeMeshLine")
    pts.mode = "OFFSET"
    Lk.new(G["Buns"], pts.inputs["Count"])
    half = math_("MULTIPLY", math_("SUBTRACT", G["Buns"], 1.0), -0.5)
    spacing = math_("MULTIPLY", G["Head Radius"], 1.25)
    cst = N.new("ShaderNodeCombineXYZ")
    Lk.new(math_("MULTIPLY", half, spacing), cst.inputs["X"])
    Lk.new(math_("MULTIPLY", G["Head Radius"], 0.25), cst.inputs["Y"])
    Lk.new(math_("MULTIPLY", G["Head Radius"], 0.82), cst.inputs["Z"])
    Lk.new(cst.outputs[0], pts.inputs["Start Location"])
    cof = N.new("ShaderNodeCombineXYZ")
    Lk.new(spacing, cof.inputs["X"])
    Lk.new(cof.outputs[0], pts.inputs["Offset"])
    binst = N.new("GeometryNodeInstanceOnPoints")
    Lk.new(pts.outputs[0], binst.inputs["Points"])
    Lk.new(bmesh_.outputs[0], binst.inputs["Instance"])
    breal = N.new("GeometryNodeRealizeInstances")
    Lk.new(binst.outputs[0], breal.inputs["Geometry"])
    jn = N.new("GeometryNodeJoinGeometry")
    Lk.new(c2m.outputs[0], jn.inputs[0])
    Lk.new(breal.outputs[0], jn.inputs[0])
    ss = N.new("GeometryNodeSetShadeSmooth")
    Lk.new(jn.outputs[0], ss.inputs["Geometry"])
    sm = N.new("GeometryNodeSetMaterial")
    Lk.new(ss.outputs[0], sm.inputs["Geometry"])
    Lk.new(G["Material"], sm.inputs["Material"])
    Lk.new(sm.outputs[0], gout.inputs["Geometry"])
    for i, n in enumerate(N):  # tidy grid so the tree is readable when opened
        n.location = (-1800 + (i % 14) * 220, 600 - (i // 14) * 190)
    return ng


def ensure_hair(context, avatar):
    p = _props(context)
    hair = child_by_role(avatar, "hair")
    if hair is None:
        mesh = bpy.data.meshes.new("QUALIA_HairSeed")
        mesh.from_pydata([(0, 0, 0)], [], [])
        hair = bpy.data.objects.new("QUALIA_Hair", mesh)
        _collection(context).objects.link(hair)
        hair["qualia_role"] = "hair"
    head = avatar.pose.bones.get("head")
    hair.parent = avatar
    if hair.get("qualia_mh"):
        pass  # the scalp mesh is skinned to the head bone and follows every morph
    elif head is not None:
        hair.parent_type = "BONE"
        hair.parent_bone = "head"
        # bone parenting attaches at the bone TAIL in bone space: counter it so the scalp sits on the skull
        bone = avatar.data.bones["head"]
        desired = bone.matrix_local @ Matrix.Translation((0, bone.length * 0.52, 0))
        tail_space = bone.matrix_local @ Matrix.Translation((0, bone.length, 0))
        hair.matrix_parent_inverse = Matrix.Identity(4)
        hair.matrix_basis = tail_space.inverted() @ desired @ bone.matrix_local.to_3x3().inverted().to_4x4()
    m = hair.modifiers.get(GN_HAIR) or hair.modifiers.new(GN_HAIR, "NODES")
    m.node_group = ensure_hair_group()
    if hair.get("qualia_mh"):
        set_mod_input(hair, GN_HAIR, "Use Input Scalp", True)
    mat = ensure_hair_material()
    if not hair.data.materials:
        hair.data.materials.append(mat)
    set_mod_input(hair, GN_HAIR, "Material", mat)
    apply_hair_params(context)
    return hair


def apply_hair_params(context=None, preset=False):
    p = _props(context)
    av = find_avatar("human", context)
    hair = child_by_role(av, "hair")
    if hair is None:
        return
    if preset:
        _busy["lock"] = True
        try:
            v = HAIR_MODES[p.hair_mode]
            p.hair_density, p.hair_thickness, p.hair_curl, p.hair_frizz = v["Density"], v["Thickness"], v["Curl Radius"], v["Frizz"]
        finally:
            _busy["lock"] = False
    v = dict(HAIR_MODES[p.hair_mode])
    v.update({"Density": int(p.hair_density), "Thickness": float(p.hair_thickness), "Curl Radius": float(p.hair_curl), "Frizz": float(p.hair_frizz),
              "Length": float(p.hair_length), "Gravity": float(p.hair_gravity), "Stiffness": float(p.hair_stiffness), "Damping": float(p.hair_damping),
              "Seed": int(p.hair_seed), "Head Radius": 0.105})
    if hair.get("qualia_mh") and len(hair.data.vertices):
        cs = [vv.co for vv in hair.data.vertices]
        xs = [c.x for c in cs]
        v["Head Radius"] = max(0.05, (max(xs) - min(xs)) * 0.5)
        hc = Vector((0, sum(c.y for c in cs) / len(cs), max(c.z for c in cs) - v["Head Radius"] * 1.05))
        v["Head Center"] = hc
    if p.hair_mode == "SALON":
        v["Braid"] = 0.014 if p.salon_style == "BRAIDS" else 0.0
        v["Buns"] = 2 if p.salon_style == "BUNS" else 0
        if p.salon_style == "BRAIDS":
            v.update({"Density": max(4, int(p.hair_density) // 12), "Curl Radius": 0.0, "Curl Turns": 7.0, "Thickness": max(0.012, float(p.hair_thickness))})
        elif p.salon_style == "BUNS":
            v.update({"Curl Radius": 0.0, "Length": min(float(p.hair_length), 0.12)})
    for k, val in v.items():
        set_mod_input(hair, GN_HAIR, k, val)
    mat = bpy.data.materials.get(MAT_HAIR)
    if mat and mat.node_tree:
        bsdf = mat.node_tree.nodes.get("Principled BSDF")
        if bsdf:
            bsdf.inputs["Base Color"].default_value = (*p.hair_color, 1.0)


# ─────────────────────────────────────────────────────────────────────────────
# Materials
# ─────────────────────────────────────────────────────────────────────────────

def ensure_hair_material():
    mat = bpy.data.materials.get(MAT_HAIR)
    if mat is None:
        mat = bpy.data.materials.new(MAT_HAIR)
        mat.use_nodes = True
        b = mat.node_tree.nodes.get("Principled BSDF")
        b.inputs["Base Color"].default_value = (0.05, 0.03, 0.08, 1)
        b.inputs["Roughness"].default_value = 0.35
        try:
            b.inputs["Anisotropic"].default_value = 0.6
            b.inputs["Sheen Weight"].default_value = 0.3
        except KeyError:
            pass
    return mat


def ensure_prosthetic_material():
    mat = bpy.data.materials.get(MAT_PROS)
    if mat is None:
        mat = bpy.data.materials.new(MAT_PROS)
        mat.use_nodes = True
        b = mat.node_tree.nodes.get("Principled BSDF")
        b.inputs["Base Color"].default_value = (0.55, 0.57, 0.6, 1)
        b.inputs["Metallic"].default_value = 1.0
        b.inputs["Roughness"].default_value = 0.22
    return mat


def skin_map_files(build_if_missing=True):
    """Realistic skin maps (albedo detail, normal, cavity/roughness/SSS) for the AAA human's UV layout.
    Built once by qualia_skin_maps.py (the studio does it at install); built here at 2K if they are missing."""
    npz = human_asset_path()
    if not npz:
        return None
    root = os.path.dirname(os.path.dirname(npz))
    cands = [os.path.join(os.path.dirname(npz), "skin_maps")]
    try:
        cands.append(bpy.utils.user_resource("DATAFILES", path="qualia_skin_maps", create=True))
    except Exception:
        pass
    for d in cands:
        j = os.path.join(d, "skin_maps.json")
        if os.path.exists(j):
            try:
                info = json.load(open(j, encoding="utf-8"))
                files = {k: os.path.join(d, os.path.basename(v)) for k, v in info["files"].items()}
                if all(os.path.exists(f) for f in files.values()):
                    return files
            except Exception:
                pass
    if not build_if_missing:
        return None
    if root not in sys.path:
        sys.path.insert(0, root)
    try:
        import qualia_skin_maps as qsm
    except Exception as e:
        print("QUALIA: skin map generator not found:", e)
        return None
    for d in cands:
        try:
            os.makedirs(d, exist_ok=True)
            info = qsm.build_maps(2048, qsm.Path(d), qsm.Path(npz))
            return {k: os.path.join(d, os.path.basename(v)) for k, v in info["files"].items()}
        except Exception as e:
            print("QUALIA: could not build skin maps in", d, e)
    return None


def ensure_skin_material():
    """One procedural material; every state is a slider (Value node `Q_<state>`)."""
    mat = bpy.data.materials.get(MAT_SKIN)
    if mat is not None and mat.get("qualia_version") == GN_VERSION:
        return mat
    if mat is None:
        mat = bpy.data.materials.new(MAT_SKIN)
    mat["qualia_version"] = GN_VERSION
    mat.use_nodes = True
    nt = mat.node_tree
    nt.nodes.clear()
    N, Lk = nt.nodes, nt.links
    col = {"x": -1600, "y": 600}

    def node(t, **kw):
        n = N.new(t)
        n.location = (col["x"], col["y"])
        col["y"] -= 170
        if col["y"] < -900:
            col["y"] = 600
            col["x"] += 230
        for k, v in kw.items():
            setattr(n, k, v)
        return n

    def val(name, default=0.0):
        n = node("ShaderNodeValue")
        n.name = n.label = "Q_" + name
        n.outputs[0].default_value = default
        return n.outputs[0]

    def math_(op, a, b=None, clamp=False):
        n = node("ShaderNodeMath", operation=op)
        n.use_clamp = clamp
        for i, v in enumerate((a, b)):
            if v is None:
                continue
            if isinstance(v, (int, float)):
                n.inputs[i].default_value = v
            else:
                Lk.new(v, n.inputs[i])
        return n.outputs[0]

    def mix(fac, a, b):
        n = node("ShaderNodeMix", data_type="RGBA")
        for i, v in ((0, fac), (6, a), (7, b)):
            if isinstance(v, (int, float)):
                n.inputs[i].default_value = v
            elif isinstance(v, tuple):
                n.inputs[i].default_value = v
            else:
                Lk.new(v, n.inputs[i])
        return n.outputs[2]

    S = {k: val(k, 0.5 if k in ("pores", "heal_phase") else 0.0) for k in SKIN_STATES}
    tone = node("ShaderNodeRGB")
    tone.name = tone.label = "Q_tone"
    tone.outputs[0].default_value = (0.78, 0.52, 0.42, 1.0)
    # realistic skin maps (UV space): tone x detail, pores / micro-wrinkle normal map, roughness, SSS thickness
    maps = skin_map_files()
    tex = {}
    if maps:
        uvn = node("ShaderNodeUVMap")
        uvn.uv_map = "UVMap"
        for key, colorspace in (("detail", "sRGB"), ("normal", "Non-Color"), ("rgs", "Non-Color")):
            img = bpy.data.images.get("QUALIA_skin_" + key)
            if img is None or bpy.path.abspath(img.filepath) != maps[key]:
                try:
                    img = bpy.data.images.load(maps[key], check_existing=True)
                    img.name = "QUALIA_skin_" + key
                except Exception:
                    img = None
            if img is None:
                tex = {}
                break
            img.colorspace_settings.name = colorspace
            tn = node("ShaderNodeTexImage")
            tn.image = img
            tn.interpolation = "Cubic" if key == "normal" else "Linear"
            Lk.new(uvn.outputs[0], tn.inputs["Vector"])
            tex[key] = tn
    base_tone = tone.outputs[0]
    if tex:
        mul = node("ShaderNodeMix", data_type="RGBA", blend_type="MULTIPLY")
        mul.inputs[0].default_value = 1.0
        Lk.new(tone.outputs[0], mul.inputs[6])
        Lk.new(tex["detail"].outputs["Color"], mul.inputs[7])
        x2 = node("ShaderNodeVectorMath", operation="SCALE")
        Lk.new(mul.outputs[2], x2.inputs[0])
        x2.inputs["Scale"].default_value = 2.0
        base_tone = x2.outputs[0]
        rgs = node("ShaderNodeSeparateColor")
        Lk.new(tex["rgs"].outputs["Color"], rgs.inputs[0])
    tc = node("ShaderNodeTexCoord")
    obj = tc.outputs["Object"]
    geo = node("ShaderNodeNewGeometry")
    sep = node("ShaderNodeSeparateXYZ")
    Lk.new(geo.outputs["Position"], sep.inputs[0])

    def noise(scale, detail=4.0, rough=0.55):
        n = node("ShaderNodeTexNoise")
        Lk.new(obj, n.inputs["Vector"])
        n.inputs["Scale"].default_value = scale
        n.inputs["Detail"].default_value = detail
        n.inputs["Roughness"].default_value = rough
        return n.outputs[0]

    def voronoi(scale, feature="F1"):
        n = node("ShaderNodeTexVoronoi", feature=feature)
        Lk.new(obj, n.inputs["Vector"])
        n.inputs["Scale"].default_value = scale
        return n

    pore = noise(420.0, 2.0)
    blotch = noise(9.0, 5.0)
    patches = noise(5.0, 6.0, 0.7)
    scar = voronoi(11.0, "DISTANCE_TO_EDGE").outputs["Distance"]
    veins = voronoi(7.0, "DISTANCE_TO_EDGE").outputs["Distance"]
    scale_v = voronoi(60.0, "F1")
    scale_edge = voronoi(60.0, "DISTANCE_TO_EDGE").outputs["Distance"]
    wave = node("ShaderNodeTexWave")
    Lk.new(obj, wave.inputs["Vector"])
    wave.inputs["Scale"].default_value = 26.0
    wave.inputs["Distortion"].default_value = 3.0
    nebula = noise(3.0, 8.0, 0.65)
    # healing wave: a front that sweeps up the body; below it damage is repaired
    front = math_("MULTIPLY", S["heal_phase"], 2.2)
    healed = math_("MULTIPLY", math_("SUBTRACT", front, sep.outputs["Z"], clamp=True), S["healing"], clamp=True)
    healed = math_("MINIMUM", math_("MULTIPLY", healed, 6.0), 1.0)
    band = math_("MULTIPLY", math_("SUBTRACT", 1.0, math_("MULTIPLY", math_("ABSOLUTE", math_("SUBTRACT", front, sep.outputs["Z"])), 9.0), clamp=True), S["healing"])
    keep = math_("SUBTRACT", 1.0, healed, clamp=True)
    weather = math_("MULTIPLY", S["weathering"], keep)
    zombie = math_("MULTIPLY", S["zombie"], keep)
    # colour stack
    c = mix(math_("MULTIPLY", math_("SUBTRACT", pore, 0.5), math_("MULTIPLY", S["pores"], 0.25 if not tex else 0.05)), base_tone, (0.45, 0.25, 0.2, 1))
    c = mix(math_("MULTIPLY", weather, math_("MULTIPLY", blotch, 0.9), clamp=True), c, (0.36, 0.22, 0.17, 1))
    scar_line = math_("MULTIPLY", math_("LESS_THAN", scar, 0.035), weather)
    c = mix(scar_line, c, (0.86, 0.66, 0.62, 1))
    c = mix(math_("MULTIPLY", zombie, 0.85), c, (0.36, 0.43, 0.31, 1))
    sinew_mask = math_("MULTIPLY", math_("GREATER_THAN", patches, math_("SUBTRACT", 0.92, math_("MULTIPLY", zombie, 0.5))), zombie, clamp=True)
    sinew = mix(wave.outputs[1], (0.32, 0.02, 0.02, 1), (0.72, 0.16, 0.12, 1))
    c = mix(sinew_mask, c, sinew)
    scale_tint = mix(scale_v.outputs["Color"], (0.07, 0.25, 0.14, 1), (0.34, 0.5, 0.2, 1))
    c = mix(math_("MULTIPLY", S["scales"], 0.9), c, scale_tint)
    stretch_attr = node("ShaderNodeAttribute")
    stretch_attr.attribute_name = "q_stretch"
    stretch = math_("MULTIPLY", S["stretch"], math_("ADD", 0.6, math_("MULTIPLY", stretch_attr.outputs["Fac"], 2.0)), clamp=True)
    c = mix(math_("MULTIPLY", stretch, 0.6), c, (0.96, 0.78, 0.76, 1))
    c = mix(S["chrome"], c, (0.92, 0.93, 0.95, 1))
    # bump
    h = math_("MULTIPLY", pore, math_("MULTIPLY", S["pores"], 0.25))
    h = math_("ADD", h, math_("MULTIPLY", math_("LESS_THAN", scar, 0.035), math_("MULTIPLY", weather, 0.6)))
    h = math_("ADD", h, math_("MULTIPLY", wave.outputs[1], math_("MULTIPLY", sinew_mask, 0.8)))
    h = math_("ADD", h, math_("MULTIPLY", math_("MINIMUM", math_("MULTIPLY", scale_edge, 14.0), 1.0), S["scales"]))
    h = math_("MULTIPLY", h, math_("SUBTRACT", 1.0, S["chrome"], clamp=True))
    bump = node("ShaderNodeBump")
    bump.inputs["Strength"].default_value = 0.6
    bump.inputs["Distance"].default_value = 0.004
    Lk.new(h, bump.inputs["Height"])
    if tex:
        nm = node("ShaderNodeNormalMap")
        nm.uv_map = "UVMap"
        Lk.new(tex["normal"].outputs["Color"], nm.inputs["Color"])
        # pores slider drives the real normal map; the procedural pore bump is kept tiny
        Lk.new(math_("MULTIPLY", math_("ADD", 0.35, math_("MULTIPLY", S["pores"], 1.3)), math_("SUBTRACT", 1.0, S["chrome"], clamp=True)), nm.inputs["Strength"])
        Lk.new(nm.outputs[0], bump.inputs["Normal"])
    # emission: glowing veins + healing band + nebula
    vein_line = math_("MULTIPLY", math_("LESS_THAN", veins, 0.02), S["glow"])
    em = mix(vein_line, (0, 0, 0, 1), (0.1, 0.9, 1.0, 1))
    em = mix(band, em, (1.0, 0.55, 0.75, 1))
    neb = mix(nebula, (0.25, 0.05, 0.6, 1), (0.05, 0.5, 1.0, 1))
    em = mix(math_("MULTIPLY", S["ghost"], 0.8), em, neb)
    em_strength = math_("ADD", math_("ADD", math_("MULTIPLY", vein_line, 9.0), math_("MULTIPLY", band, 5.0)), math_("MULTIPLY", S["ghost"], 1.4))
    lw = node("ShaderNodeLayerWeight")
    lw.inputs["Blend"].default_value = 0.35
    alpha = math_("SUBTRACT", 1.0, math_("MULTIPLY", S["ghost"], math_("SUBTRACT", 0.92, math_("MULTIPLY", lw.outputs["Facing"], 0.6))), clamp=True)
    bsdf = node("ShaderNodeBsdfPrincipled")
    bsdf.name = "Principled BSDF"
    out = node("ShaderNodeOutputMaterial")
    # facial colour zones (masks baked from the anatomy targets, so they follow every face shape)
    def attr(name):
        a = node("ShaderNodeAttribute")
        a.attribute_name = name
        return a.outputs["Fac"]
    lips_m = math_("MULTIPLY", math_("POWER", attr("q_lips"), 0.6), val("lip_tint", 0.55))
    lip_col = node("ShaderNodeMix", data_type="RGBA", blend_type="MULTIPLY")
    lip_col.inputs[0].default_value = 1.0
    Lk.new(c, lip_col.inputs[6])
    lip_col.inputs[7].default_value = (0.82, 0.42, 0.42, 1)
    c = mix(math_("MINIMUM", math_("MULTIPLY", lips_m, 1.6), 1.0), c, lip_col.outputs[2])
    c = mix(math_("MULTIPLY", attr("q_blush"), math_("MULTIPLY", val("blush", 0.25), 0.4)), c, (0.86, 0.42, 0.4, 1))
    bmap = node("ShaderNodeMapping")
    Lk.new(obj, bmap.inputs["Vector"])
    bmap.inputs["Scale"].default_value = (0.35, 9.0, 9.0)
    bnoise = node("ShaderNodeTexNoise")
    Lk.new(bmap.outputs[0], bnoise.inputs["Vector"])
    bnoise.inputs["Scale"].default_value = 230.0
    bnoise.inputs["Detail"].default_value = 2.0
    strokes = math_("GREATER_THAN", bnoise.outputs[0], 0.44)
    brows_v = val("brows", 0.7)
    brow_zone = math_("POWER", attr("q_brows"), 1.6 if tex else 0.7)
    brow_m = math_("MULTIPLY", math_("MULTIPLY", strokes, brow_zone), brows_v)
    brow_rgb = node("ShaderNodeRGB")
    brow_rgb.name = brow_rgb.label = "Q_brow_color"
    brow_rgb.outputs[0].default_value = (0.03, 0.02, 0.02, 1)
    c = mix(math_("MINIMUM", math_("ADD", math_("MULTIPLY", brow_m, 0.9), math_("MULTIPLY", brow_zone, math_("MULTIPLY", brows_v, 0.18 if tex else 0.55))), 1.0), c, brow_rgb.outputs[0])
    hair_rgb = node("ShaderNodeRGB")
    hair_rgb.name = hair_rgb.label = "Q_hair_color"
    hair_rgb.outputs[0].default_value = (0.05, 0.03, 0.08, 1)
    c = mix(math_("MULTIPLY", math_("POWER", attr("q_scalp"), 1.5), 0.85), c, hair_rgb.outputs[0])
    Lk.new(c, bsdf.inputs["Base Color"])
    Lk.new(bump.outputs[0], bsdf.inputs["Normal"])
    Lk.new(S["chrome"], bsdf.inputs["Metallic"])
    rough_base = rgs.outputs["Green"] if tex else 0.42
    rough = math_("MULTIPLY", math_("ADD", rough_base, math_("MULTIPLY", weather, 0.25)), math_("SUBTRACT", 1.0, math_("MULTIPLY", S["chrome"], 0.9)), clamp=True)
    if tex and "Specular IOR Level" in bsdf.inputs:
        # cavity: pores and creases catch less specular light
        Lk.new(math_("MULTIPLY", rgs.outputs["Red"], 0.55), bsdf.inputs["Specular IOR Level"])
    Lk.new(rough, bsdf.inputs["Roughness"])
    Lk.new(alpha, bsdf.inputs["Alpha"])
    for key, value in (("Subsurface Weight", None), ("Subsurface Scale", 0.012), ("Emission Color", None), ("Emission Strength", None)):
        if key not in bsdf.inputs:
            continue
        if key == "Subsurface Weight":
            sss_w = math_("MULTIPLY", math_("ADD", 0.25, math_("MULTIPLY", stretch, 0.6)), math_("SUBTRACT", 1.0, S["chrome"], clamp=True), clamp=True)
            if tex:
                sss_w = math_("MULTIPLY", sss_w, math_("ADD", 0.45, math_("MULTIPLY", rgs.outputs["Blue"], 0.9)), clamp=True)
            Lk.new(sss_w, bsdf.inputs[key])
        elif key == "Emission Color":
            Lk.new(em, bsdf.inputs[key])
        elif key == "Emission Strength":
            Lk.new(em_strength, bsdf.inputs[key])
        else:
            bsdf.inputs[key].default_value = value
    if "Subsurface Radius" in bsdf.inputs:
        bsdf.inputs["Subsurface Radius"].default_value = (1.0, 0.35, 0.2)
    Lk.new(bsdf.outputs[0], out.inputs["Surface"])
    return mat


HERITAGE_TONES = {"african": (0.085, 0.042, 0.026), "asian": (0.56, 0.36, 0.25), "caucasian": (0.66, 0.42, 0.33)}  # linear RGB


def auto_skin_tone(p):
    """Skin colour follows the heritage mix until the user picks one by hand."""
    if not p.skin_auto:
        return tuple(p.skin_tone)
    w = {"african": p.h_african, "asian": p.h_asian, "caucasian": p.h_caucasian}
    tot = sum(w.values()) or 1.0
    # blend in log space: perceptually even steps between very light and very dark skin
    return tuple(math.exp(sum(math.log(HERITAGE_TONES[k][i]) * w[k] / tot for k in w)) for i in range(3))


def apply_skin_params(context=None):
    p = _props(context)
    mat = ensure_skin_material()
    nt = mat.node_tree
    for k in SKIN_STATES:
        n = nt.nodes.get("Q_" + k)
        if n is not None:
            n.outputs[0].default_value = float(getattr(p, "skin_" + k))
    tone = nt.nodes.get("Q_tone")
    if tone is not None:
        tone.outputs[0].default_value = (*auto_skin_tone(p), 1.0)
    for nm, v in (("Q_lip_tint", p.lip_tint), ("Q_blush", p.blush), ("Q_brows", p.brow_density)):
        n = nt.nodes.get(nm)
        if n is not None:
            n.outputs[0].default_value = float(v)
    hn = nt.nodes.get("Q_hair_color")
    if hn is not None:
        hn.outputs[0].default_value = (*[max(0.0, x * 0.8) for x in p.hair_color], 1.0)
    bn = nt.nodes.get("Q_brow_color")
    if bn is not None:
        # brows: the hair colour pulled toward a natural dark brown, so stylised hair colours still give believable brows
        nat = (0.028, 0.016, 0.010)
        bn.outputs[0].default_value = (*[0.5 * x * 0.7 + 0.5 * n for x, n in zip(p.hair_color, nat)], 1.0)
    em = bpy.data.materials.get("QUALIA_Eyes")
    if em is not None and em.node_tree.nodes.get("Q_eye_color") is not None:
        em.node_tree.nodes["Q_eye_color"].outputs[0].default_value = (*p.eye_color, 1.0)
    ghost = p.skin_ghost > 0.001
    try:
        mat.surface_render_method = "BLENDED" if ghost else "DITHERED"
    except Exception:
        pass
    try:
        mat.blend_method = "BLEND" if ghost else "OPAQUE"
    except Exception:
        pass



# ─────────────────────────────────────────────────────────────────────────────
# Engine A (AAA path): artist-modelled CC0 human with 1,274 live morph targets
# ─────────────────────────────────────────────────────────────────────────────
# Assets: MakeHuman base mesh, targets, skeleton and weights (CC0 1.0), packed by
# tools/build_human_assets.py into qualia_human.npz. Everything below (loader,
# macro blending, morph engine, rig fitting, sculpt tool, shaders) is QUALIA code.

HUMAN_ASSET = "qualia_human.npz"
_HA = {"obj": None, "path": None}
_upd = {"refit_pending": False, "last_weights": None}


def human_asset_path():
    here = os.path.dirname(os.path.abspath(__file__))
    cands = [os.path.join(here, HUMAN_ASSET), os.path.join(here, "blender_assets", HUMAN_ASSET), os.path.join(os.path.dirname(here), "blender_assets", HUMAN_ASSET)]
    if os.environ.get("QUALIA_HOME"):
        cands.insert(0, os.path.join(os.environ["QUALIA_HOME"], "blender_assets", HUMAN_ASSET))
    for c in cands:
        if os.path.exists(c):
            return c
    return None


class HumanAssets:
    def __init__(self, path):
        import numpy as np
        self.np = np
        z = np.load(path, allow_pickle=False)
        self.meta = json.loads(bytes(z["meta"]).decode("utf-8"))
        self.co = z["co"].astype(np.float32)
        self.used = z["used"].astype(np.int64)
        self.loop_start = z["loop_start"].astype(np.int64)
        self.loops = z["loops"].astype(np.int64)
        self.loop_uv = z["loop_uv"]
        self.face_part = z["face_part"].astype(np.int64)
        self.t_off = z["t_off"].astype(np.int64)
        self.t_idx = z["t_idx"]
        self.t_vec = z["t_vec"]
        self.w_bone, self.w_vert, self.w_val = z["w_bone"].astype(np.int64), z["w_vert"].astype(np.int64), z["w_val"]
        self.scale = float(self.meta["delta_scale"])
        self.names = self.meta["targets"]
        self.index = {n: i for i, n in enumerate(self.names)}
        self.by_base = {}
        for n in self.names:
            if not n.startswith(("macrodetails", "expression", "breast/female", "breast/male")):
                self.by_base.setdefault(n.split("/")[-1], n)
        self._cache = {}
        self.parts = self.meta["parts"]
        nf = len(self.loop_start)
        self.loop_total = np.diff(np.append(self.loop_start, len(self.loops)))
        # split faces into the body object (skin/eyes/teeth/lashes) and the scalp emitter
        self.objects = {}
        self.index = {n: i for i, n in enumerate(self.names)}
        hairline = self._hairline_faces()
        for key, parts in (("body", (0, 1, 2, 3)), ("scalp", (4,))):
            fsel = np.isin(self.face_part, parts)
            if key == "scalp":
                fsel &= hairline
            lsel = np.repeat(fsel, self.loop_total)
            lverts = self.loops[lsel]
            uniq, inv = np.unique(lverts, return_inverse=True)
            self.objects[key] = {
                "faces": np.nonzero(fsel)[0], "loops": inv.astype(np.int64), "uv": self.loop_uv[lsel], "totals": self.loop_total[fsel],
                "verts_in_used": uniq, "verts_full": self.used[uniq], "face_part": self.face_part[fsel],
            }
        self.full_to_used = -np.ones(len(self.co), np.int64)
        self.full_to_used[self.used] = np.arange(len(self.used))
        self.joints = {k: np.array(v, np.int64) for k, v in self.meta["skeleton"]["joints"].items()}
        self.bones = self.meta["skeleton"]["bones"]
        self.bone_names = self.meta["bone_names"]

    def _hairline_faces(self):
        """Hair-helper faces that lie on the real scalp: above the brows, or behind the ears."""
        np = self.np
        lc = self.loop_start
        cent = np.add.reduceat(self.co[self.used[self.loops]], lc, axis=0) / self.loop_total[:, None]

        def region(name):
            i = self.index.get(name)
            if i is None:
                return None
            idx = self.t_idx[self.t_off[i]:self.t_off[i + 1]].astype(np.int64)
            return self.co[idx].mean(axis=0) if len(idx) else None
        brow = region("eyebrows/eyebrows-trans-up")
        ear = region("ears/l-ear-scale-incr")
        keep = np.ones(len(cent), bool)
        if brow is not None and ear is not None:
            # natural hairline: ~5.5 cm above the brows at the centre, receding at the temples
            temple = np.clip((np.abs(cent[:, 0]) - 0.02) / 0.05, 0, 1)
            above_brow = cent[:, 2] > brow[2] + 0.052 - 0.012 * temple
            back_sides = (cent[:, 1] > ear[1] - 0.012) & (cent[:, 2] > ear[2] - 0.02)
            keep = above_brow | back_sides
        return keep

    def has(self, name):
        return name in self.index

    def delta(self, name):
        c = self._cache.get(name)
        if c is None:
            i = self.index[name]
            a, b = self.t_off[i], self.t_off[i + 1]
            c = (self.t_idx[a:b].astype(self.np.int64), self.t_vec[a:b].astype(self.np.float32) * self.scale)
            self._cache[name] = c
        return c

    def resolve(self, base):
        return self.by_base.get(base)


def human_assets():
    if _HA["obj"] is None:
        path = human_asset_path()
        if path is None:
            return None
        _HA["obj"], _HA["path"] = HumanAssets(path), path
    return _HA["obj"]


# ── macro variables (multilinear blend between the sampled body grid) ─────────

def _tri(v, a, b, c):
    """Weights for three samples placed at 0, 0.5, 1."""
    v = max(0.0, min(1.0, v))
    if v < 0.5:
        return {a: 1 - v / 0.5, b: v / 0.5}
    return {b: 1 - (v - 0.5) / 0.5, c: (v - 0.5) / 0.5}


def _age(v):
    v = max(0.0, min(1.0, v))
    pts = [(0.0, "baby"), (0.1875, "child"), (0.5, "young"), (1.0, "old")]
    for (x0, n0), (x1, n1) in zip(pts, pts[1:]):
        if v <= x1:
            t = (v - x0) / (x1 - x0)
            return {n0: 1 - t, n1: t}
    return {"old": 1.0}


def macro_weights(A, p):
    W = {}

    def add(name, w):
        if w > 1e-4 and A.has(name):
            W[name] = W.get(name, 0.0) + w

    g = {"female": 1 - p.h_gender, "male": p.h_gender}
    ag = _age(p.h_age)
    mu = _tri(p.h_muscle, "minmuscle", "averagemuscle", "maxmuscle")
    we = _tri(p.h_weight, "minweight", "averageweight", "maxweight")
    races = {"african": p.h_african, "asian": p.h_asian, "caucasian": p.h_caucasian}
    tot = sum(races.values()) or 1.0
    races = {k: v / tot for k, v in races.items()}
    cup = _tri(p.h_cup, "mincup", "averagecup", "maxcup")
    firm = _tri(p.h_firmness, "minfirmness", "averagefirmness", "maxfirmness")
    hgt = p.h_height
    for G, gw in g.items():
        if gw < 1e-4:
            continue
        for A_, aw in ag.items():
            if aw < 1e-4:
                continue
            for R, rw in races.items():
                add(f"macrodetails/{R}-{G}-{A_}", gw * aw * rw)
            for M, mw in mu.items():
                for Wt, ww in we.items():
                    base = gw * aw * mw * ww
                    if base < 1e-4:
                        continue
                    add(f"macrodetails/universal-{G}-{A_}-{M}-{Wt}", base)
                    if hgt < 0.5:
                        add(f"macrodetails/height/{G}-{A_}-{M}-{Wt}-minheight", base * (0.5 - hgt) * 2)
                    else:
                        add(f"macrodetails/height/{G}-{A_}-{M}-{Wt}-maxheight", base * (hgt - 0.5) * 2)
                    if p.h_proportions >= 0.5:
                        add(f"macrodetails/proportions/{G}-{A_}-{M}-{Wt}-idealproportions", base * (p.h_proportions - 0.5) * 2)
                    else:
                        add(f"macrodetails/proportions/{G}-{A_}-{M}-{Wt}-uncommonproportions", base * (0.5 - p.h_proportions) * 2)
                    if G == "female":
                        for C, cw in cup.items():
                            for F, fw in firm.items():
                                if C == "averagecup" and F == "averagefirmness":
                                    continue
                                add(f"breast/{G}-{A_}-{M}-{Wt}-{C}-{F}", base * cw * fw)
    return W, races


# ── detail sliders ────────────────────────────────────────────────────────────

CATEGORY_ORDER = ["Body Shape", "Torso", "Breast", "Hips & Legs", "Arms & Hands", "Head", "Forehead", "Eyebrows", "Eyes", "Nose", "Mouth",
                  "Ears", "Chin & Jaw", "Cheeks", "Neck", "Asymmetry", "Expression"]
FACE_CATEGORIES = {"Head", "Forehead", "Eyebrows", "Eyes", "Nose", "Mouth", "Ears", "Chin & Jaw", "Cheeks", "Asymmetry", "Expression"}
_WORDS = {"trans": "position", "scale": "size", "horiz": "width", "vert": "height", "depth": "depth", "circ": "girth", "dist": "spacing",
          "incr": "more", "decr": "less", "l": "left", "r": "right", "ext": "outer", "fwd": "forward", "elvs": "", "fem": "female", "man": "male"}


def _pretty(base, lo=None, hi=None):
    parts = [w for w in base.replace("measure-", "").split("-") if w]
    words = [_WORDS.get(w, w) for w in parts]
    lab = " ".join(w for w in words if w).strip().capitalize()
    if lo and hi:
        lab += f"  ({_WORDS.get(lo, lo)} ↔ {_WORDS.get(hi, hi)})"
    return lab


def _category(group, base):
    if group == "armslegs" or group == "measure":
        if any(k in base for k in ("hand", "finger", "arm", "wrist", "shoulder")):
            return "Arms & Hands"
        if any(k in base for k in ("bust", "underbust", "waist", "frontchest", "neck")):
            return "Torso" if "neck" not in base else "Neck"
        return "Hips & Legs"
    return {"torso": "Torso", "stomach": "Torso", "breast": "Breast", "hip": "Hips & Legs", "buttocks": "Hips & Legs", "pelvis": "Hips & Legs",
            "head": "Head", "forehead": "Forehead", "eyebrows": "Eyebrows", "eyes": "Eyes", "nose": "Nose", "mouth": "Mouth", "ears": "Ears",
            "chin": "Chin & Jaw", "cheek": "Cheeks", "neck": "Neck", "bodyshapes": "Body Shape", "asym": "Asymmetry"}.get(group, group.title())


def slider_specs(A):
    """[(key, label, category, lo_target, hi_target)] - bipolar when lo_target is set."""
    out, seen = [], set()
    groups = list(A.meta["modifiers"]) + list(A.meta["measurements"])
    for g in groups:
        grp = g["group"]
        if grp.startswith("macrodetails") or grp == "genitals":
            continue
        for m in g["modifiers"]:
            t = m.get("target")
            if not t:
                continue
            if m.get("min") and m.get("max"):
                lo, hi = A.resolve(f"{t}-{m['min']}"), A.resolve(f"{t}-{m['max']}")
                key = f"{t}|{m['min']}|{m['max']}"
                if (lo or hi) and key not in seen:
                    seen.add(key)
                    out.append((key, _pretty(t, m["min"], m["max"]), _category(grp, t), lo or "", hi or ""))
            else:
                hi = A.resolve(t)
                if hi and t not in seen:
                    seen.add(t)
                    out.append((t, _pretty(t), _category(grp, t), "", hi))
    for n in A.names:
        grp, base = n.split("/")[0], n.split("/")[-1]
        if grp in ("bodyshapes", "asym") and base not in seen:
            seen.add(base)
            out.append((base, _pretty(base), _category(grp, base), "", n))
    for n in A.names:
        if n.startswith("expression/units/caucasian/"):
            base = n.split("/")[-1]
            key = "expr:" + base
            if key not in seen:
                seen.add(key)
                out.append((key, _pretty(base), "Expression", "", "expr:" + base))
    return out


def _mirror_key(key):
    for a, b in (("l-", "r-"), ("r-", "l-")):
        if key.startswith(a):
            return b + key[2:]
    for a, b in (("-l|", "-r|"), ("-r|", "-l|"), ("-left-", "-right-"), ("-right-", "-left-")):
        if a in key:
            return key.replace(a, b)
    if key.endswith("-l"):
        return key[:-2] + "-r"
    if key.endswith("-r"):
        return key[:-2] + "-l"
    return None


def ensure_morph_items(p, A):
    if len(p.morphs) and p.morphs[0].key and p.get("qualia_morph_version") == 2:
        return
    _busy["lock"] = True
    try:
        p.morphs.clear()
        for key, label, cat, lo, hi in slider_specs(A):
            it = p.morphs.add()
            it.key, it.label, it.category, it.lo, it.hi = key, label, cat, lo, hi
            it.bipolar = bool(lo)
        p["qualia_morph_version"] = 2
    finally:
        _busy["lock"] = False


def detail_weights(A, p, races):
    W = {}

    def add(name, w):
        if w > 1e-4 and name:
            W[name] = W.get(name, 0.0) + w

    for it in p.morphs:
        v = it.value if it.bipolar else it.uvalue
        if abs(v) < 1e-4:
            continue
        if it.hi.startswith("expr:"):
            unit = it.hi[5:]
            for R, rw in races.items():
                n = f"expression/units/{R}/{unit}"
                if A.has(n):
                    add(n, v * rw)
        elif v > 0:
            add(it.hi, v)
        else:
            add(it.lo, -v)
    # legacy dashboard / bridge sliders map onto real anatomy targets
    leg = {"measure-waist-circ": p.waist, "measure-hips-circ": p.hips * 0.8, "hip-scale-horiz": p.hips * 0.5, "measure-thigh-circ": p.thigh_mass * 2 - 0.4}
    for base, v in leg.items():
        if abs(v) > 1e-3:
            add(A.resolve(base + ("-incr" if v > 0 else "-decr")), abs(v))
    return W


def compute_human_coords(A, p):
    np = A.np
    W, races = macro_weights(A, p)
    W.update({k: W.get(k, 0.0) + v for k, v in detail_weights(A, p, races).items()})
    co = A.co.copy()
    for name, w in W.items():
        idx, d = A.delta(name)
        co[idx] += w * d
    co[:, 2] -= co[A.objects["body"]["verts_full"], 2].min()  # feet on the floor for every body shape
    return co, W


# ── objects ───────────────────────────────────────────────────────────────────

def _mask_from_targets(A, names, power=1.0):
    np = A.np
    m = np.zeros(len(A.co), np.float32)
    for n in names:
        if n and A.has(n):
            idx, d = A.delta(n)
            m[idx] = np.maximum(m[idx], np.linalg.norm(d, axis=1))
    if m.max() > 0:
        m /= m.max()
    return np.clip(m, 0, 1) ** power


def _face_detail_attributes(A, mesh, vco, eye_verts, co_full):
    """Brow arcs, eyelash strands and the scalp under the hair, as mesh attributes the shaders read."""
    import numpy as np
    from mathutils.kdtree import KDTree
    n = len(vco)
    brows = np.zeros(n, np.float32)
    lash_t = np.zeros(n, np.float32)
    lash_a = np.zeros(n, np.float32)
    lash_loops = np.repeat(A.objects["body"]["face_part"] == 3, A.objects["body"]["totals"])
    lash_verts = np.unique(A.objects["body"]["loops"][lash_loops])
    skin_loops = np.repeat(A.objects["body"]["face_part"] == 0, A.objects["body"]["totals"])
    skin_verts = np.unique(A.objects["body"]["loops"][skin_loops])
    for side in (1, -1):
        ev = eye_verts[(vco[eye_verts, 0] * side) > 0]
        if not len(ev):
            continue
        c = vco[ev].mean(axis=0)
        r = float(np.linalg.norm(vco[ev] - c, axis=1).max())
        sv = skin_verts
        # lashes: distance from the lid edge (0 root .. 1 tip) and angle around the eye
        lv = lash_verts[(vco[lash_verts, 0] * side) > 0]
        if len(lv):
            kd = KDTree(len(sv))
            for i, vi in enumerate(sv):
                kd.insert(vco[vi], i)
            kd.balance()
            d = np.array([kd.find(vco[vi])[2] for vi in lv], np.float32)
            lash_t[lv] = np.clip(d / max(1e-5, float(d.max())), 0, 1)
            rel = vco[lv] - c
            lash_a[lv] = np.arctan2(rel[:, 2], rel[:, 0] * side)
    # brows: the brow-ridge region of the anatomy (peak of the brow-forward target), tapering outward
    ridge = _mask_from_targets(A, [A.resolve("eyebrows-trans-forward")], 1.0)[A.objects["body"]["verts_full"]]
    xs = np.abs(vco[:, 0])
    brows = np.clip((ridge - 0.3) / 0.35, 0, 1) ** 0.8 * (1 - 0.65 * np.clip((xs - 0.03) / 0.026, 0, 1)) * (xs > 0.008)
    brows[np.setdiff1d(np.arange(n), skin_verts)] = 0
    # scalp: skin within 1.5 cm of the hair emitter gets the hair colour underneath the strands
    scalp = np.zeros(n, np.float32)
    ssel = A.objects["scalp"]["verts_full"]
    if len(ssel):
        kd = KDTree(len(ssel))
        for i, vi in enumerate(ssel):
            kd.insert(co_full[vi], i)
        kd.balance()
        for vi in skin_verts:
            if vco[vi, 2] > co_full[ssel, 2].min() - 0.01:
                d = kd.find(vco[vi])[2]
                scalp[vi] = max(0.0, 1.0 - d / 0.012)
    for name, arr in (("q_brows", brows), ("q_lash_t", lash_t), ("q_lash_a", lash_a), ("q_scalp", scalp)):
        a = mesh.attributes.get(name) or mesh.attributes.new(name, "FLOAT", "POINT")
        a.data.foreach_set("value", arr)


def _make_mesh(A, key, name):
    np = A.np
    o = A.objects[key]
    mesh = bpy.data.meshes.new(name)
    nv = len(o["verts_in_used"])
    nl, nf = len(o["loops"]), len(o["totals"])
    mesh.vertices.add(nv)
    mesh.vertices.foreach_set("co", A.co[o["verts_full"]].ravel())
    mesh.loops.add(nl)
    mesh.loops.foreach_set("vertex_index", o["loops"])
    mesh.polygons.add(nf)
    starts = np.concatenate([[0], np.cumsum(o["totals"])[:-1]])
    mesh.polygons.foreach_set("loop_start", starts)
    mesh.update(calc_edges=True)
    mesh.validate(verbose=False)
    uvl = mesh.uv_layers.new(name="UVMap")
    uvl.data.foreach_set("uv", o["uv"].ravel())
    mesh.polygons.foreach_set("use_smooth", [True] * len(mesh.polygons))
    return mesh


def _write_coords(A, co):
    av = find_avatar("human")
    if av is None:
        return
    for role, key in (("body", "body"), ("hair", "scalp")):
        ob = child_by_role(av, role)
        if ob is None or ob.type != "MESH" or ob.get("qualia_mh") != key:
            continue
        sel = A.objects[key]["verts_full"]
        if len(ob.data.vertices) != len(sel):
            continue
        ob.data.vertices.foreach_set("co", co[sel].ravel())
        ob.data.update()
        ob.update_tag()


def joint_positions(A, co):
    return {k: co[v].mean(axis=0) for k, v in A.joints.items()}


def fit_skeleton(context, av, A, co):
    """Re-place all 163 bones on the morphed body (rest pose)."""
    np = A.np
    J = joint_positions(A, co)
    planes = A.meta["skeleton"]["planes"]
    view = context.view_layer
    prev_active = view.objects.active
    prev_mode = prev_active.mode if prev_active else "OBJECT"
    if prev_active and prev_mode != "OBJECT":
        bpy.ops.object.mode_set(mode="OBJECT")
    hidden = av.hide_get()
    av.hide_set(False)
    view.objects.active = av
    bpy.ops.object.mode_set(mode="EDIT")
    eb = av.data.edit_bones
    fresh = len(eb) == 0
    made = {}
    for name in A.bone_names:
        b = A.bones[name]
        e = eb.get(name) or eb.new(name)
        h, t = Vector(J[b["head"]]), Vector(J[b["tail"]])
        if (t - h).length < 1e-4:
            t = h + Vector((0, 0, 0.01))
        e.head, e.tail = h, t
        made[name] = e
    for name in A.bone_names:
        b = A.bones[name]
        e = made[name]
        if fresh and b["parent"]:
            e.parent = made[b["parent"]]
            e.use_connect = False
        pl = planes.get(b.get("rotation_plane") or "")
        if pl and all(q in J for q in pl):
            p0, p1, p2 = (Vector(J[q]) for q in pl)
            n = (p1 - p0).cross(p2 - p0)
            if n.length > 1e-8:
                n.normalize()
                e.align_roll(-n if name.endswith(".R") else n)
    bpy.ops.object.mode_set(mode="OBJECT")
    for pb in av.pose.bones:
        pb.rotation_mode = "QUATERNION"
    av.hide_set(hidden)
    if prev_active and prev_active.name in bpy.data.objects:
        view.objects.active = prev_active
        if prev_mode not in ("OBJECT", "EDIT"):
            try:
                bpy.ops.object.mode_set(mode=prev_mode)
            except Exception:
                pass


def build_mh_human(context):
    """Spawn (or rebuild) the AAA human avatar from the CC0 asset pack."""
    import numpy as np
    A = human_assets()
    if A is None:
        return None
    p = _props(context)
    ensure_morph_items(p, A)
    col = _collection(context)
    old = find_avatar("human", context)
    if old is not None:  # full rebuild keeps the user's sliders, wardrobe is re-attached by the caller
        for c in list(old.children):
            if c.get("qualia_role") in ("body", "cage", "hair", "prosthetics", "game_mesh"):
                bpy.data.objects.remove(c, do_unlink=True)
        arm_data = old.data
        bpy.data.objects.remove(old, do_unlink=True)
        if arm_data.users == 0:
            bpy.data.armatures.remove(arm_data)
    if context.view_layer.objects.active and context.view_layer.objects.active.mode != "OBJECT":
        bpy.ops.object.mode_set(mode="OBJECT")
    arm = bpy.data.objects.new("QUALIA_Human", bpy.data.armatures.new("QUALIA_Human_Rig"))
    col.objects.link(arm)
    arm["qualia_role"], arm["qualia_kind"], arm["qualia_mh"] = "avatar", "human", 1
    arm.show_in_front = True
    arm.data.display_type = "OCTAHEDRAL"
    arm.data.show_axes = False
    co, W = compute_human_coords(A, p)
    fit_skeleton(context, arm, A, co)
    # body
    mesh = _make_mesh(A, "body", "QUALIA_Human_BodyMesh")
    body = bpy.data.objects.new("QUALIA_Human_Body", mesh)
    col.objects.link(body)
    body.parent = arm
    body["qualia_role"], body["qualia_mh"] = "body", "body"
    sel = A.objects["body"]["verts_full"]
    mesh.vertices.foreach_set("co", co[sel].ravel())
    mesh.polygons.foreach_set("material_index", A.objects["body"]["face_part"])
    # skin masks + eye directions as point attributes
    for nm, names, pw in (("q_lips", [A.resolve("mouth-upperlip-volume-incr"), A.resolve("mouth-lowerlip-volume-incr")], 0.7),
                          ("q_blush", [A.resolve("l-cheek-volume-incr"), A.resolve("r-cheek-volume-incr")], 1.0)):
        at = mesh.attributes.new(nm, "FLOAT", "POINT")
        at.data.foreach_set("value", _mask_from_targets(A, names, pw)[sel])
    eye_dir = np.zeros((len(sel), 3), np.float32)
    epart = A.objects["body"]["face_part"]
    loops_v = A.objects["body"]["loops"]
    eye_loops = np.repeat(epart == 1, A.objects["body"]["totals"])
    eye_verts = np.unique(loops_v[eye_loops])
    vco = co[sel]
    for side in (1, -1):
        vs = eye_verts[(vco[eye_verts, 0] * side) > 0]
        if len(vs):
            c = vco[vs].mean(axis=0)
            d = vco[vs] - c
            eye_dir[vs] = d / (np.linalg.norm(d, axis=1, keepdims=True) + 1e-9)
    at = mesh.attributes.new("q_eye_dir", "FLOAT_VECTOR", "POINT")
    at.data.foreach_set("vector", eye_dir.ravel())
    _face_detail_attributes(A, mesh, vco, eye_verts, co)
    at = mesh.attributes.new("q_prosthetic", "FLOAT", "POINT")
    at.data.foreach_set("value", [0.0] * len(sel))
    # skin weights
    vmap = -np.ones(len(A.co), np.int64)
    vmap[sel] = np.arange(len(sel))
    used_to_body = vmap[A.used]
    for bi, bname in enumerate(A.bone_names):
        body.vertex_groups.new(name=bname)
    wb = A.w_bone
    wv = used_to_body[A.w_vert]
    ok = wv >= 0
    for bi in np.unique(wb[ok]):
        m = ok & (wb == bi)
        vg = body.vertex_groups[A.bone_names[bi]]
        vals = np.round(A.w_val[m], 3)
        verts = wv[m]
        for val in np.unique(vals):
            vg.add(verts[vals == val].tolist(), float(val), "REPLACE")
    # materials: skin, eyes, teeth, lashes
    for mat in (ensure_skin_material(), ensure_eye_material(), ensure_teeth_material(), ensure_lash_material()):
        mesh.materials.append(mat)
    am = body.modifiers.new("QUALIA_Armature", "ARMATURE")
    am.object = arm
    mk = body.modifiers.new("QUALIA_LimbMask", "MASK")
    mk.vertex_group = "q_hide"
    mk.invert_vertex_group = True
    body.vertex_groups.new(name="q_hide")
    sub = body.modifiers.new("QUALIA_Subdivision", "SUBSURF")
    sub.levels, sub.render_levels = 1, 2
    # cage: same mesh data, no subdivision, for garment binding and the sculpt ray-cast
    cage = bpy.data.objects.new("QUALIA_Human_Cage", mesh)
    col.objects.link(cage)
    cage.parent = arm
    cage["qualia_role"], cage["qualia_mh"] = "cage", "body"
    cage.modifiers.new("QUALIA_Armature", "ARMATURE").object = arm
    cm = cage.modifiers.new("QUALIA_LimbMask", "MASK")
    cm.vertex_group, cm.invert_vertex_group = "q_hide", True
    cage.hide_render = True
    cage.display_type = "WIRE"
    cage.hide_set(True)
    # scalp (hair emitter)
    smesh = _make_mesh(A, "scalp", "QUALIA_ScalpMesh")
    ssel = A.objects["scalp"]["verts_full"]
    smesh.vertices.foreach_set("co", co[ssel].ravel())
    scalp = bpy.data.objects.new("QUALIA_Hair", smesh)
    col.objects.link(scalp)
    scalp.parent = arm
    scalp["qualia_role"], scalp["qualia_mh"] = "hair", "scalp"
    hv = scalp.vertex_groups.new(name="head")
    hv.add(list(range(len(smesh.vertices))), 1.0, "REPLACE")
    scalp.modifiers.new("QUALIA_Armature", "ARMATURE").object = arm
    _upd["last_weights"] = W
    update_limbs(context)
    return arm


def apply_mh_morphs(context=None, refit="debounce"):
    context = context or bpy.context
    A = human_assets()
    av = find_avatar("human", context)
    if A is None or av is None or not av.get("qualia_mh"):
        return False
    p = _props(context)
    co, W = compute_human_coords(A, p)
    _write_coords(A, co)
    _upd["last_weights"] = W
    _upd["co"] = co
    if refit == "now":
        fit_skeleton(context, av, A, co)
        update_limbs(context)
    elif refit == "debounce":
        _upd["refit_pending"] = True
        if not bpy.app.timers.is_registered(_refit_timer):
            bpy.app.timers.register(_refit_timer, first_interval=0.35)
    av["qualia_height_m"] = round(float(co[A.objects["body"]["verts_full"], 2].max() - co[A.objects["body"]["verts_full"], 2].min()), 3)
    return True


def _refit_timer():
    if not _upd.get("refit_pending"):
        return None
    _upd["refit_pending"] = False
    try:
        av = find_avatar("human")
        A = human_assets()
        if av is not None and A is not None and _upd.get("co") is not None:
            fit_skeleton(bpy.context, av, A, _upd["co"])
            update_limbs(bpy.context)
    except Exception as e:
        print("[QUALIA] skeleton refit deferred:", e)
        _upd["refit_pending"] = True
        return 0.5
    return None


LIMB_BONES = {
    "arm_l": ["lowerarm01.L", "lowerarm02.L", "wrist.L", "metacarpal1.L", "metacarpal2.L", "metacarpal3.L", "metacarpal4.L"] + [f"finger{i}-{j}.L" for i in range(1, 6) for j in range(1, 4)],
    "leg_l": ["lowerleg01.L", "lowerleg02.L", "foot.L"] + [f"toe{i}-{j}.L" for i in range(1, 6) for j in range(1, 4)],
}
LIMB_BONES["arm_r"] = [b.replace(".L", ".R") for b in LIMB_BONES["arm_l"]]
LIMB_BONES["leg_r"] = [b.replace(".L", ".R") for b in LIMB_BONES["leg_l"]]


def update_limbs(context=None):
    """Amputee / prosthetic limbs on the AAA body: hide the limb below the elbow/knee by weight,
    then add a rigidly-skinned stump cap or a machined prosthetic on the same bones."""
    context = context or bpy.context
    p = _props(context)
    av = find_avatar("human", context)
    body = child_by_role(av, "body")
    if av is None or body is None or not av.get("qualia_mh"):
        return
    vg = body.vertex_groups.get("q_hide")
    nverts = len(body.data.vertices)
    vg.remove(list(range(nverts)))
    hide = set()
    modes = {k: getattr(p, k) for k in ("arm_l", "arm_r", "leg_l", "leg_r")}
    gi = {g.index: g.name for g in body.vertex_groups}
    want = {k: set(LIMB_BONES[k]) for k, m in modes.items() if m != "NATURAL"}
    if want:
        allb = set().union(*want.values())
        for v in body.data.vertices:
            s = sum(g.weight for g in v.groups if gi.get(g.group) in allb)
            if s > 0.5:
                hide.add(v.index)
    if hide:
        vg.add(sorted(hide), 1.0, "REPLACE")
    old = child_by_role(av, "prosthetics")
    if old is not None:
        bpy.data.objects.remove(old, do_unlink=True)
    if not want:
        return
    mb = MeshBuilder()
    bones = av.data.bones
    for limb, mode in modes.items():
        if mode == "NATURAL":
            continue
        is_arm = limb.startswith("arm")
        s = ".L" if limb.endswith("_l") else ".R"
        upper = bones.get(("upperarm02" if is_arm else "upperleg02") + s)
        lower1 = bones.get(("lowerarm01" if is_arm else "lowerleg01") + s)
        lower2 = bones.get(("lowerarm02" if is_arm else "lowerleg02") + s)
        end = bones.get(("wrist" if is_arm else "foot") + s)
        if not (upper and lower1 and lower2 and end):
            continue
        r = 0.035 if is_arm else 0.05
        if mode == "AMPUTEE":
            mb.ellipsoid(lower1.head_local, (r * 1.05, r * 1.05, r * 1.15), [(upper.name, 1.0)], segs=16, rings=8)
        else:
            mb.ellipsoid(lower1.head_local, (r * 0.9,) * 3, [(lower1.name, 1.0)], pros=True, segs=16, rings=8)
            mb.capsule(lower1.head_local, lower2.tail_local, r * 0.55, r * 0.42, lower1.name, None, pros=True, segs=12, blend=False)
            mb.capsule(lower1.head_local + (lower2.tail_local - lower1.head_local) * 0.2, lower1.head_local + (lower2.tail_local - lower1.head_local) * 0.55,
                       r * 0.75, r * 0.6, lower1.name, None, pros=True, segs=12, blend=False)
            if is_arm:
                mb.capsule(end.head_local, end.tail_local + (end.tail_local - end.head_local) * 0.6, r * 0.6, r * 0.35, end.name, None, pros=True, segs=10, blend=False, sy=0.45)
            else:
                mb.capsule(end.head_local, end.tail_local + (end.tail_local - end.head_local) * 0.2, r * 0.5, r * 0.4, end.name, None, pros=True, segs=10, blend=False, sy=0.5)
    if not mb.verts:
        return
    mesh = bpy.data.meshes.new("QUALIA_Prosthetics")
    mesh.from_pydata(mb.verts, [], mb.faces)
    mesh.polygons.foreach_set("use_smooth", [True] * len(mb.faces))
    mesh.materials.append(ensure_skin_material())
    mesh.materials.append(ensure_prosthetic_material())
    mesh.polygons.foreach_set("material_index", mb.face_mat)
    ob = bpy.data.objects.new("QUALIA_Prosthetics", mesh)
    _collection(context).objects.link(ob)
    ob.parent = av
    ob["qualia_role"] = "prosthetics"
    groups = {}
    for vi, ws in enumerate(mb.weights):
        for bn, w in ws:
            groups.setdefault(bn, []).append(vi)
    for bn, vs in groups.items():
        ob.vertex_groups.new(name=bn).add(vs, 1.0, "REPLACE")
    ob.modifiers.new("QUALIA_Armature", "ARMATURE").object = av
    sub = ob.modifiers.new("QUALIA_Subdivision", "SUBSURF")
    sub.levels, sub.render_levels = 1, 2


# ── extra materials for the AAA head ──────────────────────────────────────────

def _simple_mat(name, version_key="qualia_version"):
    mat = bpy.data.materials.get(name)
    if mat is not None and mat.get(version_key) == GN_VERSION:
        return mat, False
    if mat is None:
        mat = bpy.data.materials.new(name)
    mat[version_key] = GN_VERSION
    mat.use_nodes = True
    mat.node_tree.nodes.clear()
    return mat, True


def ensure_eye_material():
    mat, fresh = _simple_mat("QUALIA_Eyes")
    if not fresh:
        return mat
    N, L = mat.node_tree.nodes, mat.node_tree.links
    attr = N.new("ShaderNodeAttribute")
    attr.attribute_name = "q_eye_dir"
    sep = N.new("ShaderNodeSeparateXYZ")
    L.new(attr.outputs["Vector"], sep.inputs[0])
    fwd = N.new("ShaderNodeMath")
    fwd.operation = "MULTIPLY"
    fwd.inputs[1].default_value = -1.0
    L.new(sep.outputs["Y"], fwd.inputs[0])
    def ramp(stops, inp):
        r = N.new("ShaderNodeValToRGB")
        cr = r.color_ramp
        cr.interpolation = "EASE"
        for i, (pos, col) in enumerate(stops):
            el = cr.elements[i] if i < 2 else cr.elements.new(pos)
            el.position, el.color = pos, col
        L.new(inp, r.inputs[0])
        return r.outputs[0]
    iris_col = N.new("ShaderNodeRGB")
    iris_col.name = iris_col.label = "Q_eye_color"
    iris_col.outputs[0].default_value = (0.18, 0.32, 0.12, 1.0)
    # radial fibres in the iris
    vor = N.new("ShaderNodeTexNoise")
    vor.inputs["Scale"].default_value = 45.0
    vor.inputs["Detail"].default_value = 6.0
    L.new(attr.outputs["Vector"], vor.inputs["Vector"])
    fib = N.new("ShaderNodeMix")
    fib.data_type = "RGBA"
    fib.blend_type = "MULTIPLY"
    fib.inputs[0].default_value = 0.6
    L.new(iris_col.outputs[0], fib.inputs[6])
    L.new(vor.outputs["Color"], fib.inputs[7])
    # bands: sclera -> limbal ring -> iris -> pupil (forward component of the eye direction)
    band = ramp([(0.0, (0.93, 0.9, 0.88, 1)), (0.86, (0.92, 0.88, 0.86, 1)), (0.885, (0.03, 0.03, 0.035, 1)), (0.9, (1, 1, 1, 1)), (0.968, (1, 1, 1, 1)), (0.975, (0.0, 0.0, 0.0, 1))], fwd.outputs[0])
    is_iris = ramp([(0.0, (0, 0, 0, 1)), (0.888, (0, 0, 0, 1)), (0.9, (1, 1, 1, 1))], fwd.outputs[0])
    mx = N.new("ShaderNodeMix")
    mx.data_type = "RGBA"
    L.new(is_iris, mx.inputs[0])
    L.new(band, mx.inputs[6])
    mul = N.new("ShaderNodeMix")
    mul.data_type = "RGBA"
    mul.blend_type = "MULTIPLY"
    mul.inputs[0].default_value = 1.0
    L.new(fib.outputs[2], mul.inputs[6])
    L.new(band, mul.inputs[7])
    L.new(mul.outputs[2], mx.inputs[7])
    bsdf = N.new("ShaderNodeBsdfPrincipled")
    L.new(mx.outputs[2], bsdf.inputs["Base Color"])
    bsdf.inputs["Roughness"].default_value = 0.04
    for k, v in (("Coat Weight", 1.0), ("Coat Roughness", 0.0), ("Subsurface Weight", 0.15)):
        if k in bsdf.inputs:
            bsdf.inputs[k].default_value = v
    out = N.new("ShaderNodeOutputMaterial")
    L.new(bsdf.outputs[0], out.inputs["Surface"])
    return mat


def ensure_teeth_material():
    mat, fresh = _simple_mat("QUALIA_Teeth")
    if fresh:
        N, L = mat.node_tree.nodes, mat.node_tree.links
        b = N.new("ShaderNodeBsdfPrincipled")
        b.inputs["Base Color"].default_value = (0.86, 0.82, 0.74, 1)
        b.inputs["Roughness"].default_value = 0.25
        if "Subsurface Weight" in b.inputs:
            b.inputs["Subsurface Weight"].default_value = 0.3
        L.new(b.outputs[0], N.new("ShaderNodeOutputMaterial").inputs["Surface"])
    return mat


def ensure_lash_material():
    mat, fresh = _simple_mat("QUALIA_Lashes")
    if fresh:
        N, L = mat.node_tree.nodes, mat.node_tree.links
        ta, aa = N.new("ShaderNodeAttribute"), N.new("ShaderNodeAttribute")
        ta.attribute_name, aa.attribute_name = "q_lash_t", "q_lash_a"

        def m(op, a, b=None):
            n = N.new("ShaderNodeMath")
            n.operation = op
            for i, v in enumerate((a, b)):
                if v is None:
                    continue
                if isinstance(v, (int, float)):
                    n.inputs[i].default_value = v
                else:
                    L.new(v, n.inputs[i])
            return n.outputs[0]
        # individual tapered lashes: thin wedges in angle, narrowing towards the tip
        frac = m("FRACT", m("MULTIPLY", aa.outputs["Fac"], 38.0))
        width = m("MULTIPLY", m("SUBTRACT", 1.0, ta.outputs["Fac"]), 0.55)
        lash = m("LESS_THAN", m("ABSOLUTE", m("SUBTRACT", frac, 0.5)), width)
        tip = m("LESS_THAN", ta.outputs["Fac"], 0.92)
        b = N.new("ShaderNodeBsdfPrincipled")
        b.name = "Principled BSDF"
        b.inputs["Base Color"].default_value = (0.01, 0.008, 0.008, 1)
        b.inputs["Roughness"].default_value = 0.4
        L.new(m("MULTIPLY", lash, tip), b.inputs["Alpha"])
        L.new(b.outputs[0], N.new("ShaderNodeOutputMaterial").inputs["Surface"])
        for attr, val in (("surface_render_method", "DITHERED"), ("blend_method", "HASHED")):
            try:
                setattr(mat, attr, val)
            except Exception:
                pass
    return mat


# ── BDO-style direct sculpt: click a feature on the body, drag to reshape ─────

def _morph_candidates(A, p, vid_full, face_scope):
    np = A.np
    out = []
    for i, it in enumerate(p.morphs):
        if it.category == "Expression" or (face_scope is not None and ((it.category in FACE_CATEGORIES) != face_scope)):
            continue
        for sign, tname in ((1, it.hi), (-1, it.lo)):
            if not tname or tname.startswith("expr:"):
                continue
            idx, d = A.delta(tname)
            k = np.searchsorted(idx, vid_full)
            if k < len(idx) and idx[k] == vid_full:
                vec = d[k]
                mag = float(np.linalg.norm(vec))
                if mag > 1e-5:
                    out.append((i, sign, Vector(vec.tolist()), mag))
    if not out:
        return out
    top = max(c[3] for c in out)
    return [c for c in out if c[3] > top * 0.2]


class QUALIA_OT_sculpt(bpy.types.Operator):
    """Click on the face or body and drag: the matching anatomy slider follows your mouse (Esc / right-click to finish)"""
    bl_idname = "qualia.sculpt"
    bl_label = "Sculpt Avatar (click & drag)"
    bl_options = {"REGISTER", "UNDO", "BLOCKING"}

    def invoke(self, context, event):
        if context.area is None or context.area.type != "VIEW_3D":
            self.report({"WARNING"}, "Run this from the 3D viewport")
            return {"CANCELLED"}
        av = find_avatar("human", context)
        if av is None or not av.get("qualia_mh") or human_assets() is None:
            self.report({"WARNING"}, "Spawn the AAA human first")
            return {"CANCELLED"}
        self.av, self.A = av, human_assets()
        self.drag = None
        context.window_manager.modal_handler_add(self)
        context.area.header_text_set("QUALIA SCULPT: click a feature and drag  |  Shift = fine  |  Esc / Right-click = done")
        return {"RUNNING_MODAL"}

    def _hit(self, context, event):
        from bpy_extras import view3d_utils
        from mathutils.bvhtree import BVHTree
        region, rv3d = context.region, context.region_data
        co = (event.mouse_region_x, event.mouse_region_y)
        origin = view3d_utils.region_2d_to_origin_3d(region, rv3d, co)
        direction = view3d_utils.region_2d_to_vector_3d(region, rv3d, co)
        cage = child_by_role(self.av, "cage")
        dg = context.evaluated_depsgraph_get()
        tree = BVHTree.FromObject(cage, dg)
        mw = cage.matrix_world
        inv = mw.inverted()
        loc, nrm, fidx, dist = tree.ray_cast(inv @ origin, (inv.to_3x3() @ direction).normalized())
        if loc is None:
            return None
        poly = cage.data.polygons[fidx]
        vbest = min(poly.vertices, key=lambda v: (cage.data.vertices[v].co - loc).length)
        full = int(self.A.objects["body"]["verts_full"][vbest])
        return full, mw @ loc

    def modal(self, context, event):
        from bpy_extras import view3d_utils
        p = _props(context)
        if event.type in {"ESC", "RIGHTMOUSE"} and event.value == "PRESS":
            context.area.header_text_set(None)
            apply_mh_morphs(context, refit="now")
            return {"FINISHED"}
        if event.type in {"MIDDLEMOUSE", "WHEELUPMOUSE", "WHEELDOWNMOUSE", "NUMPAD_1", "NUMPAD_3", "NUMPAD_7"} or event.alt:
            return {"PASS_THROUGH"}
        if event.type == "LEFTMOUSE" and event.value == "PRESS":
            hit = self._hit(context, event)
            if hit is None:
                return {"RUNNING_MODAL"}
            vid, wpos = hit
            neck = self.av.matrix_world @ self.av.data.bones["neck02"].head_local
            face = wpos.z > neck.z
            cands = _morph_candidates(self.A, p, vid, face)
            self.drag = {"vid": vid, "pos": wpos, "cands": cands, "mouse": (event.mouse_region_x, event.mouse_region_y), "last": None}
            return {"RUNNING_MODAL"}
        if event.type == "LEFTMOUSE" and event.value == "RELEASE":
            self.drag = None
            apply_mh_morphs(context, refit="debounce")
            return {"RUNNING_MODAL"}
        if event.type == "MOUSEMOVE" and self.drag and self.drag["cands"]:
            mx, my = event.mouse_region_x, event.mouse_region_y
            dx, dy = mx - self.drag["mouse"][0], my - self.drag["mouse"][1]
            self.drag["mouse"] = (mx, my)
            if abs(dx) + abs(dy) < 1:
                return {"RUNNING_MODAL"}
            region, rv3d = context.region, context.region_data
            mw3 = self.av.matrix_world.to_3x3()
            p0 = view3d_utils.location_3d_to_region_2d(region, rv3d, self.drag["pos"])
            best = None
            md = Vector((dx, dy))
            for i, sign, vec, mag in self.drag["cands"]:
                p1 = view3d_utils.location_3d_to_region_2d(region, rv3d, self.drag["pos"] + mw3 @ vec)
                if p0 is None or p1 is None:
                    continue
                s = Vector((p1.x - p0.x, p1.y - p0.y))
                if s.length < 0.5:
                    continue
                along = md.dot(s) / s.length
                score = along * min(1.0, s.length / 25.0)
                if along > 0 and (best is None or score > best[0]):
                    best = (score, i, sign, along / s.length)
            if best:
                _, i, sign, dv = best
                it = p.morphs[i]
                gain = 0.25 if event.shift else 1.0
                _busy["lock"] = True
                try:
                    if it.bipolar:
                        it.value = max(-1.0, min(1.0, it.value + sign * dv * gain))
                    else:
                        it.uvalue = max(0.0, min(1.0, it.uvalue + dv * gain))
                    if p.symmetry:
                        _mirror_item(p, it)
                finally:
                    _busy["lock"] = False
                p.morph_category = it.category if it.category in CATEGORY_ORDER else p.morph_category
                apply_mh_morphs(context, refit="none")
                v = it.value if it.bipolar else it.uvalue
                context.area.header_text_set(f"QUALIA SCULPT  ▸  {it.category} · {it.label}  {v:+.2f}     (Esc / right-click = done)")
            return {"RUNNING_MODAL"}
        return {"RUNNING_MODAL"} if self.drag else {"PASS_THROUGH"}


def _mirror_item(p, it):
    mk = _mirror_key(it.key)
    if not mk:
        return
    for o in p.morphs:
        if o.key == mk:
            o.value, o.uvalue = it.value, it.uvalue
            return


def randomize_face(p, amount=0.45, seed=None):
    import random
    rnd = random.Random(seed)
    _busy["lock"] = True
    try:
        for it in p.morphs:
            if it.category in FACE_CATEGORIES and it.category not in ("Expression", "Asymmetry"):
                if it.bipolar:
                    it.value = max(-1, min(1, rnd.gauss(0, amount / 2)))
                else:
                    it.uvalue = max(0, min(1, abs(rnd.gauss(0, amount / 3))))
        if p.symmetry:
            for it in p.morphs:
                if it.key.startswith(("r-",)) or "-r|" in it.key:
                    _mirror_item(p, it)
    finally:
        _busy["lock"] = False


def character_to_dict(p):
    keys = ["h_gender", "h_age", "h_muscle", "h_weight", "h_height", "h_proportions", "h_african", "h_asian", "h_caucasian", "h_cup", "h_firmness",
            "arm_l", "arm_r", "leg_l", "leg_r", "eye_color", "skin_tone", "skin_auto", "hair_mode", "salon_style", "hair_color", "hair_length", "hair_density",
            "hair_thickness", "hair_curl", "hair_frizz", "hair_gravity"] + ["skin_" + s for s in SKIN_STATES]
    d = {"qualia_character": 2, "params": {}, "morphs": {}}
    for k in keys:
        v = getattr(p, k)
        d["params"][k] = list(v) if hasattr(v, "__len__") and not isinstance(v, str) else v
    for it in p.morphs:
        v = it.value if it.bipolar else it.uvalue
        if abs(v) > 1e-4:
            d["morphs"][it.key] = round(v, 4)
    return d


def character_from_dict(context, d):
    p = _props(context)
    A = human_assets()
    if A is not None:
        ensure_morph_items(p, A)
    _busy["lock"] = True
    try:
        for k, v in (d.get("params") or {}).items():
            if hasattr(p, k):
                try:
                    setattr(p, k, v)
                except Exception:
                    pass
        mv = d.get("morphs") or {}
        for it in p.morphs:
            v = float(mv.get(it.key, 0.0))
            if it.bipolar:
                it.value = v
            else:
                it.uvalue = v
    finally:
        _busy["lock"] = False


# ─────────────────────────────────────────────────────────────────────────────
# Engine A / B entry points
# ─────────────────────────────────────────────────────────────────────────────

BODY_PRESETS = {
    "ATHLETIC_HERO": dict(height=1.82, muscularity=0.6, body_fat=0.1, bust=0.3, bust_shape=0.4, waist=-0.25, hips=0.1, thigh_mass=0.3,
                          h_gender=1.0, h_age=0.5, h_muscle=0.78, h_weight=0.45, h_proportions=0.85, h_cup=0.5, h_firmness=0.5),
    "HEAVY_BODYBUILDER": dict(height=1.86, muscularity=1.0, body_fat=0.2, bust=0.25, bust_shape=0.3, waist=-0.1, hips=0.15, thigh_mass=0.65,
                              h_gender=1.0, h_age=0.52, h_muscle=1.0, h_weight=0.85, h_proportions=0.7, h_cup=0.5, h_firmness=0.5),
    "SLENDER_RUNWAY": dict(height=1.8, muscularity=0.1, body_fat=0.0, bust=0.25, bust_shape=0.45, waist=-0.6, hips=-0.2, thigh_mass=0.0,
                           h_gender=0.0, h_age=0.45, h_muscle=0.4, h_weight=0.12, h_proportions=1.0, h_cup=0.3, h_firmness=0.7),
    "CURVY_THICK": dict(height=1.68, muscularity=0.2, body_fat=0.45, bust=0.8, bust_shape=0.65, waist=-0.45, hips=0.75, thigh_mass=0.85,
                        h_gender=0.0, h_age=0.47, h_muscle=0.5, h_weight=0.75, h_proportions=0.75, h_cup=0.9, h_firmness=0.55),
    "PETITE_CHIBI": dict(height=1.42, muscularity=0.05, body_fat=0.2, bust=0.2, bust_shape=0.5, waist=-0.2, hips=0.15, thigh_mass=0.25,
                         h_gender=0.0, h_age=0.36, h_muscle=0.4, h_weight=0.4, h_proportions=0.3, h_cup=0.35, h_firmness=0.6),
    "CYBER_BRUTE": dict(height=2.02, muscularity=0.95, body_fat=0.3, bust=0.2, bust_shape=0.3, waist=0.2, hips=0.25, thigh_mass=0.7, arm_r="PROSTHETIC", leg_l="PROSTHETIC", skin_chrome=0.15, skin_weathering=0.5,
                        h_gender=1.0, h_age=0.6, h_muscle=0.95, h_weight=0.8, h_proportions=0.6, h_cup=0.5, h_firmness=0.5),
}
CREATURE_PRESETS = {
    "QUADRUPED_STALKER": dict(body_type="QUADRUPED", arm_count=0, leg_count=4, head_count=1, tails=1, wings=0),
    "ARACHNID": dict(body_type="ARACHNID", arm_count=2, leg_count=8, head_count=1, tails=0, wings=0),
    "MULTI_ARMED_ASURA": dict(body_type="BIPEDAL", arm_count=6, leg_count=2, head_count=3, tails=0, wings=0),
    "CENTIPEDE": dict(body_type="CENTIPEDE", arm_count=2, leg_count=40, head_count=1, tails=2, wings=0),
    "NIGHTMARE_CHAIN": dict(body_type="NIGHTMARE", chain_mode="END_TO_END", torso_count=5, arm_count=10, leg_count=10, head_count=1, tails=0, wings=0),
    "FUSED_CHOIR": dict(body_type="NIGHTMARE", chain_mode="BACK_TO_BACK", torso_count=4, arm_count=8, leg_count=4, head_count=4, tails=0, wings=2),
}


def create_human(context=None, with_hair=True):
    context = context or bpy.context
    p = _props(context)
    if human_assets() is not None and p.use_aaa_human:
        old = find_avatar("human", context)
        worn = [(c, c.get("qualia_slot")) for c in (old.children if old else []) if c.get("qualia_role") == "garment" and c.get("qualia_worn")]
        for c, _s in worn:  # keep worn garments, re-snap them to the rebuilt body
            mw = c.matrix_world.copy()
            c.parent = None
            c.matrix_world = mw
        arm = build_mh_human(context)
        _match_height(context)
        apply_mh_morphs(context, refit="now")
        apply_skin_params(context)
        if with_hair:
            ensure_hair(context, arm)
        for c, slot in worn:
            if c.name in bpy.data.objects:
                snap_garment(context, c, arm, slot, refit=False)
        return arm
    arm, body, cage = build_avatar(context, human_spec(p), "human", "QUALIA_Human")
    apply_human_params(context)
    apply_skin_params(context)
    if with_hair:
        ensure_hair(context, arm)
    return arm


def create_creature(context=None):
    context = context or bpy.context
    p = _props(context)
    rig = creature_spec(p)
    arm, body, cage = build_avatar(context, rig, "creature", "QUALIA_Creature")
    if find_avatar("human", context) is not None and abs(arm.location.x) < 1e-6:
        arm.location.x = 2.5
    # resolution fine enough for the thinnest leg, so no limb dissolves in the fused skin
    _busy["lock"] = True
    try:
        p.creature_voxel = max(0.012, min(0.04, rig.min_r * 0.6))
    finally:
        _busy["lock"] = False
    set_mod_input(body, GN_SKIN, "Smooth", 2)
    arm["qualia_body_type"] = p.body_type
    apply_creature_params(context)
    apply_skin_params(context)
    return arm


def set_many(p, values):
    _busy["lock"] = True
    structural = False
    try:
        for k, v in values.items():
            if not hasattr(p, k):
                continue
            try:
                cur = getattr(p, k)
                if isinstance(cur, bool):
                    v = bool(v)
                elif isinstance(cur, int):
                    v = int(round(float(v)))
                elif isinstance(cur, float):
                    v = float(v)
                if cur != v:
                    setattr(p, k, v)
                    structural |= k in STRUCTURAL_HUMAN
            except Exception as e:
                print(f"[QUALIA] could not set {k}={v!r}: {e}")
    finally:
        _busy["lock"] = False
    return structural


STRUCTURAL_HUMAN = {"arm_l", "arm_r", "leg_l", "leg_r"}
CREATURE_KEYS = {"body_type", "arm_count", "leg_count", "head_count", "tails", "wings", "torso_count", "chain_mode", "creature_scale"}


# ─────────────────────────────────────────────────────────────────────────────
# 9-slot wardrobe auto-snapper
# ─────────────────────────────────────────────────────────────────────────────

MH_ALIAS = {"upperarm_l": "upperarm01.L", "upperarm_r": "upperarm01.R", "thigh_l": "upperleg01.L", "thigh_r": "upperleg01.R",
            "calf_l": "lowerleg01.L", "calf_r": "lowerleg01.R", "foot_l": "foot.L", "foot_r": "foot.R", "neck_01": "neck01",
            "pelvis": "root", "spine_01": "spine04", "spine_02": "spine03", "spine_03": "spine01", "head": "head",
            "lowerarm_l": "lowerarm01.L", "lowerarm_r": "lowerarm01.R", "hand_l": "wrist.L", "hand_r": "wrist.R"}


def bname(av, name):
    if av is not None and av.get("qualia_mh") and name in MH_ALIAS:
        return MH_ALIAS[name]
    return name


def _bone_z(av, name, tail=False):
    b = av.data.bones.get(bname(av, name))
    if b is None:
        return None
    v = b.tail_local if tail else b.head_local
    return (av.matrix_world @ v)


def slot_anchor(av, slot):
    """World-space box (centre, size) on the avatar where a slot's garment belongs."""
    def z(name, tail=False, default=0.0):
        v = _bone_z(av, name, tail)
        return v.z if v is not None else default * av.scale.z
    sh_l, sh_r = _bone_z(av, "upperarm_l"), _bone_z(av, "upperarm_r")
    span = (sh_l - sh_r).length if (sh_l is not None and sh_r is not None) else 0.37 * av.scale.x
    hip_l, hip_r = _bone_z(av, "thigh_l"), _bone_z(av, "thigh_r")
    hip_w = ((hip_l - hip_r).length if (hip_l is not None and hip_r is not None) else 0.18 * av.scale.x) + 0.2 * av.scale.x
    neck, pelvis_top, crotch = z("neck_01", False, 1.44), z("pelvis", True, 1.04), z("thigh_l", False, 0.93)
    knee, ankle, top = z("calf_l", False, 0.5), z("foot_l", False, 0.09), z("head", True, 1.76)
    cx = av.matrix_world.translation.x
    cy = av.matrix_world.translation.y
    table = {
        "Outer_Top": (pelvis_top - 0.1 * av.scale.z, neck + 0.03 * av.scale.z, span * 1.9),
        "Mid_Top": (pelvis_top - 0.02 * av.scale.z, neck - 0.02 * av.scale.z, span * 1.25),
        "Inner_Top": (pelvis_top, neck - 0.03 * av.scale.z, span * 1.15),
        "Undergarments": (crotch - 0.08 * av.scale.z, neck - 0.1 * av.scale.z, hip_w * 1.05),
        "Outer_Bottom": (knee - 0.1 * av.scale.z, pelvis_top + 0.03 * av.scale.z, hip_w * 1.35),
        "Inner_Bottom": (ankle, pelvis_top, hip_w * 1.1),
        "Footwear": (0.0 + av.matrix_world.translation.z, ankle + 0.22 * av.scale.z, hip_w * 1.15),
        "Masks_Neck": (neck - 0.04 * av.scale.z, top - 0.08 * av.scale.z, span * 0.62),
        "Artifacts_Jewelry": (neck - 0.14 * av.scale.z, neck + 0.05 * av.scale.z, span * 0.6),
    }
    z0, z1, w = table.get(slot, table["Outer_Top"])
    return Vector((cx, cy, (z0 + z1) / 2)), Vector((w, w, max(0.02, z1 - z0)))


def _world_bbox(objs):
    lo, hi = Vector((1e9,) * 3), Vector((-1e9,) * 3)
    for o in objs:
        for c in o.bound_box:
            w = o.matrix_world @ Vector(c)
            lo = Vector((min(lo.x, w.x), min(lo.y, w.y), min(lo.z, w.z)))
            hi = Vector((max(hi.x, w.x), max(hi.y, w.y), max(hi.z, w.z)))
    return lo, hi


def import_garment(context, filepath, slot, attach=True):
    """Import a Trellis .glb/.fbx/.obj, fit it to the slot on the human avatar and bind it."""
    context = context or bpy.context
    if not os.path.exists(filepath):
        raise FileNotFoundError(filepath)
    before = set(bpy.data.objects)
    ext = os.path.splitext(filepath)[1].lower()
    if context.view_layer.objects.active and context.view_layer.objects.active.mode != "OBJECT":
        bpy.ops.object.mode_set(mode="OBJECT")
    if ext in (".glb", ".gltf"):
        bpy.ops.import_scene.gltf(filepath=filepath)
    elif ext == ".fbx":
        bpy.ops.import_scene.fbx(filepath=filepath)
    elif ext == ".obj":
        bpy.ops.wm.obj_import(filepath=filepath)
    else:
        raise ValueError("unsupported mesh format: " + ext)
    new = [o for o in bpy.data.objects if o not in before]
    meshes = [o for o in new if o.type == "MESH"]
    if not meshes:
        for o in new:
            bpy.data.objects.remove(o, do_unlink=True)
        raise RuntimeError("the file contains no mesh")
    col = _collection(context)
    for o in new:
        for c in list(o.users_collection):
            c.objects.unlink(o)
        col.objects.link(o)
    context.view_layer.update()
    main = meshes[0]
    if len(meshes) > 1:
        with context.temp_override(active_object=main, object=main, selected_objects=meshes, selected_editable_objects=meshes):
            bpy.ops.object.join()
    # bake transforms into the mesh, drop helper empties
    mw = main.matrix_world.copy()
    main.parent = None
    main.data.transform(mw)
    main.matrix_world = Matrix.Identity(4)
    for o in new:
        if o is not main and o.name in bpy.data.objects and o.type != "MESH":
            bpy.data.objects.remove(o, do_unlink=True)
    name = os.path.splitext(os.path.basename(filepath))[0]
    main.name = f"QW_{slot}_{name}"[:60]
    main["qualia_role"] = "garment"
    main["qualia_slot"] = slot
    main["qualia_source"] = filepath
    try:
        main.asset_mark()  # shows up in the Asset Browser (Current File)
        main.asset_data.tags.new(slot)
        main.asset_data.catalog_id = "00000000-0000-0000-0000-000000000000"
    except Exception:
        pass
    av = find_avatar("human", context)
    if attach and av is not None:
        snap_garment(context, main, av, slot)
    return main


def snap_garment(context, garment, av, slot, refit=True):
    # replace whatever was in this slot before
    for c in list(av.children):
        if c is not garment and c.get("qualia_role") == "garment" and c.get("qualia_slot") == slot and c.get("qualia_worn"):
            c["qualia_worn"] = False
            c.hide_set(True)
            c.hide_render = True
    context.view_layer.update()
    if refit:
        lo, hi = _world_bbox([garment])
        size = hi - lo
        centre, target = slot_anchor(av, slot)
        sc = min(target.z / max(size.z, 1e-5), target.x / max(size.x, 1e-5))
        T = Matrix.Translation(centre) @ Matrix.Scale(sc, 4) @ Matrix.Translation(-(lo + hi) / 2)
        garment.data.transform(T)
        garment.data.update()
        garment.matrix_world = Matrix.Identity(4)
    else:  # already placed: bake its world transform, then rebind
        garment.data.transform(garment.matrix_world)
        garment.matrix_world = Matrix.Identity(4)
    cage, body = child_by_role(av, "cage"), child_by_role(av, "body")
    garment.modifiers.clear()
    garment.vertex_groups.clear()
    garment.parent = av
    garment.matrix_parent_inverse = av.matrix_world.inverted()
    garment["qualia_worn"] = True
    report = {"surface_deform": False, "weights": False}
    # 1) Surface Deform to the morph cage: the garment follows every live body slider
    if cage is not None:
        cage.hide_set(False)
        context.view_layer.update()
        sd = garment.modifiers.new("QUALIA_SurfaceDeform", "SURFACE_DEFORM")
        sd.target = cage
        try:
            with context.temp_override(object=garment, active_object=garment, selected_objects=[garment]):
                bpy.ops.object.surfacedeform_bind(modifier=sd.name)
            context.view_layer.update()
            report["surface_deform"] = bool(sd.is_bound)
        except Exception as e:
            print("[QUALIA] surface deform bind failed:", e)
        if not report["surface_deform"]:
            garment.modifiers.remove(sd)
    # 2) bone weights copied from the body (nearest surface), then a normal Armature modifier
    src = cage or body
    if src is not None:
        dt = garment.modifiers.new("QUALIA_WeightTransfer", "DATA_TRANSFER")
        dt.object = src
        dt.use_vert_data = True
        dt.data_types_verts = {"VGROUP_WEIGHTS"}
        dt.vert_mapping = "POLYINTERP_NEAREST"
        try:
            with context.temp_override(object=garment, active_object=garment, selected_objects=[garment]):
                bpy.ops.object.datalayout_transfer(modifier=dt.name)
                bpy.ops.object.modifier_move_to_index(modifier=dt.name, index=0)
                bpy.ops.object.modifier_apply(modifier=dt.name)
            report["weights"] = len(garment.vertex_groups) > 0
        except Exception as e:
            print("[QUALIA] weight transfer failed:", e)
            if garment.modifiers.get(dt.name):
                garment.modifiers.remove(dt)
        am = garment.modifiers.new("QUALIA_Armature", "ARMATURE")
        am.object = av
    if cage is not None:
        cage.hide_set(True)
    garment["qualia_bind"] = json.dumps(report)
    return report


def wardrobe_state(av):
    out = {}
    if av is None:
        return out
    for c in av.children:
        if c.get("qualia_role") == "garment" and c.get("qualia_worn"):
            out[c.get("qualia_slot")] = c.name
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Engine C: retargeter + export
# ─────────────────────────────────────────────────────────────────────────────

CANON = {
    "hips": ["hips", "pelvis", "hip"], "spine": ["spine", "spine01"], "spine1": ["spine1", "spine02", "chest"], "spine2": ["spine2", "spine03", "upperchest"],
    "neck": ["neck", "neck01"], "head": ["head"],
    "l_shoulder": ["leftshoulder", "claviclel", "shoulderl", "lclavicle", "lshoulder"], "r_shoulder": ["rightshoulder", "clavicler", "shoulderr", "rclavicle", "rshoulder"],
    "l_upperarm": ["leftarm", "upperarml", "lupperarm", "leftupperarm"], "r_upperarm": ["rightarm", "upperarmr", "rupperarm", "rightupperarm"],
    "l_forearm": ["leftforearm", "lowerarml", "forearml", "llowerarm", "leftlowerarm"], "r_forearm": ["rightforearm", "lowerarmr", "forearmr", "rlowerarm", "rightlowerarm"],
    "l_hand": ["lefthand", "handl", "lhand"], "r_hand": ["righthand", "handr", "rhand"],
    "l_thigh": ["leftupleg", "thighl", "lthigh", "leftupperleg", "leftthigh"], "r_thigh": ["rightupleg", "thighr", "rthigh", "rightupperleg", "rightthigh"],
    "l_calf": ["leftleg", "calfl", "shinl", "lcalf", "leftlowerleg", "leftshin"], "r_calf": ["rightleg", "calfr", "shinr", "rcalf", "rightlowerleg", "rightshin"],
    "l_foot": ["leftfoot", "footl", "lfoot"], "r_foot": ["rightfoot", "footr", "rfoot"],
    "l_toe": ["lefttoebase", "balll", "toel", "lefttoe"], "r_toe": ["righttoebase", "ballr", "toer", "righttoe"],
}


def _norm(name):
    n = name.lower().split(":")[-1].replace("mixamorig", "")
    return "".join(ch for ch in n if ch.isalnum())


MH_CANON = {"hips": "root", "spine": "spine04", "spine1": "spine03", "spine2": "spine01", "neck": "neck01", "head": "head",
            "l_shoulder": "clavicle.L", "r_shoulder": "clavicle.R", "l_upperarm": "upperarm01.L", "r_upperarm": "upperarm01.R",
            "l_forearm": "lowerarm01.L", "r_forearm": "lowerarm01.R", "l_hand": "wrist.L", "r_hand": "wrist.R",
            "l_thigh": "upperleg01.L", "r_thigh": "upperleg01.R", "l_calf": "lowerleg01.L", "r_calf": "lowerleg01.R",
            "l_foot": "foot.L", "r_foot": "foot.R"}


def canon_map(arm_obj):
    """canonical key -> bone name for any humanoid naming scheme (Mixamo / UE / Rigify-like / ours)."""
    if "spine05" in arm_obj.data.bones and "upperleg01.L" in arm_obj.data.bones:
        return {k: v for k, v in MH_CANON.items() if v in arm_obj.data.bones}
    out = {}
    names = {_norm(b.name): b.name for b in arm_obj.data.bones}
    for key, aliases in CANON.items():
        for a in aliases:
            if a in names:
                out[key] = names[a]
                break
    return out


def _signed_angle(d, fwd, up):
    return math.atan2(d.dot(fwd), -d.dot(up))


def retarget_animation(context, fbx_path, target=None, keep_source=False, action_name=None):
    """Apply a humanoid FBX animation to a QUALIA avatar (human or any creature).

    Primary humanoid bones get a world-space rotation retarget (rest-pose corrected). Every
    other limb is driven by the gait signals extracted from the source legs/arms with a phase
    offset of index * (2*pi / total_limbs), so spiders, centipedes and nightmare chains walk too."""
    context = context or bpy.context
    scn = context.scene
    target = target or find_avatar("human", context) or find_avatar("creature", context)
    if target is None:
        raise RuntimeError("create a Human or Creature first")
    if not os.path.exists(fbx_path):
        raise FileNotFoundError(fbx_path)
    before = set(bpy.data.objects)
    actions_before = set(bpy.data.actions)
    bpy.ops.import_scene.fbx(filepath=fbx_path, automatic_bone_orientation=False)
    new = [o for o in bpy.data.objects if o not in before]
    src = next((o for o in new if o.type == "ARMATURE"), None)
    if src is None:
        for o in new:
            bpy.data.objects.remove(o, do_unlink=True)
        raise RuntimeError("the FBX contains no armature")
    act = src.animation_data.action if src.animation_data else None
    if act is None:
        cands = [a for a in bpy.data.actions if a not in actions_before]
        act = cands[0] if cands else None
        if act:
            src.animation_data_create().action = act
    if act is None:
        for o in new:
            bpy.data.objects.remove(o, do_unlink=True)
        raise RuntimeError("the FBX contains no animation")
    f0, f1 = int(math.floor(act.frame_range[0])), int(math.ceil(act.frame_range[1]))
    nfr = max(2, f1 - f0 + 1)
    smap, tmap = canon_map(src), canon_map(target)
    if "hips" not in smap or "l_thigh" not in smap:
        for o in new:
            bpy.data.objects.remove(o, do_unlink=True)
        raise RuntimeError("could not recognise a humanoid skeleton in the FBX (expected hips / legs)")
    limbs = json.loads(target.get("qualia_limbs", "[]"))
    kind = target.get("qualia_kind", "human")
    # only upright bodies take the world-space humanoid retarget; everything else walks on gait signals
    humanoid = kind == "human" or (target.get("qualia_body_type") == "BIPEDAL" and "thigh_l" in target.data.bones and "upperarm_l" in target.data.bones)
    # source frame of reference
    sw = src.matrix_world
    s_rest = {k: sw @ src.data.bones[b].matrix_local for k, b in smap.items()}
    hips0 = s_rest["hips"].translation
    head0 = s_rest.get("head", s_rest["hips"]).translation
    up = (head0 - hips0).normalized() if (head0 - hips0).length > 1e-4 else Vector((0, 0, 1))
    lat = (s_rest["l_thigh"].translation - s_rest["r_thigh"].translation).normalized() if "r_thigh" in s_rest else Vector((1, 0, 0))
    fwd = lat.cross(up).normalized()
    if "l_foot" in smap and "l_toe" in smap:
        toe = s_rest["l_toe"].translation - s_rest["l_foot"].translation
        if toe.dot(fwd) < 0:
            fwd = -fwd
    src_h = max(1e-4, (hips0 - Vector((hips0.x, hips0.y, 0))).length if abs(up.z) > 0.7 else hips0.length)
    tw = target.matrix_world
    t_hip_bone = target.data.bones.get(tmap.get("hips", "pelvis")) or target.data.bones[0]
    tgt_h = max(1e-4, (tw @ t_hip_bone.head_local).z - tw.translation.z)
    ratio = tgt_h / src_h
    # sample the source
    sig = {k: [0.0] * nfr for k in ("l_hip", "r_hip", "l_knee", "r_knee", "l_sh", "r_sh", "l_el", "r_el")}
    hips_pos, world = [], []
    for i in range(nfr):
        scn.frame_set(f0 + i)
        pose = {k: sw @ src.pose.bones[b].matrix for k, b in smap.items()}
        world.append(pose)
        hips_pos.append(pose["hips"].translation.copy())

        def direction(key):
            pb = src.pose.bones[smap[key]]
            return ((sw @ pb.tail) - (sw @ pb.head)).normalized()
        for sd in ("l", "r"):
            if f"{sd}_thigh" in smap:
                d = direction(f"{sd}_thigh")
                sig[f"{sd}_hip"][i] = _signed_angle(d, fwd, up)
                if f"{sd}_calf" in smap:
                    sig[f"{sd}_knee"][i] = d.angle(direction(f"{sd}_calf"), 0.0)
            if f"{sd}_upperarm" in smap:
                d = direction(f"{sd}_upperarm")
                sig[f"{sd}_sh"][i] = _signed_angle(d, fwd, up)
                if f"{sd}_forearm" in smap:
                    sig[f"{sd}_el"][i] = d.angle(direction(f"{sd}_forearm"), 0.0)
    for k in ("l_hip", "r_hip", "l_sh", "r_sh"):
        m = sum(sig[k]) / nfr
        sig[k] = [v - m for v in sig[k]]
    for k in ("l_knee", "r_knee", "l_el", "r_el"):
        m = min(sig[k])
        sig[k] = [v - m for v in sig[k]]
    # target action
    target.animation_data_create()
    name = action_name or ("QUALIA_" + os.path.splitext(os.path.basename(fbx_path))[0])
    action = bpy.data.actions.new(name)
    target.animation_data.action = action
    for pb in target.pose.bones:
        pb.rotation_mode = "QUATERNION"
        pb.rotation_quaternion = Quaternion()
        pb.location = Vector()
    tinv = tw.inverted()
    tinv_q = tinv.to_quaternion()
    order = [b.name for b in target.data.bones]  # parents first
    primary = {v: k for k, v in tmap.items()} if humanoid else {}
    t_rest_w = {b.name: (tw @ b.matrix_local) for b in target.data.bones}
    corr = {}
    for bname, key in primary.items():
        if key not in s_rest:
            continue
        ys = (s_rest[key].to_3x3() @ Vector((0, 1, 0))).normalized()
        yt = (t_rest_w[bname].to_3x3() @ Vector((0, 1, 0))).normalized()
        corr[bname] = yt.rotation_difference(ys) if key not in ("hips",) else Quaternion()
    driven = set()
    for l in limbs:
        if humanoid and l["kind"] in ("arm", "leg") and l["index"] < 2 and l.get("torso", 0) == 0 and l["style"] == "upright":
            continue  # primary pair handled by the humanoid retarget
        driven.update(l["bones"])
    totals = {}
    for l in limbs:
        totals[l["kind"]] = totals.get(l["kind"], 0) + 1
    scale_t = 1.0 / max(1e-6, target.scale.z)
    for i in range(nfr):
        frame = f0 + i
        pose_m = {}
        for bname in order:
            bone = target.data.bones[bname]
            pb = target.pose.bones[bname]
            if bone.parent is not None:
                base = pose_m[bone.parent.name] @ bone.parent.matrix_local.inverted() @ bone.matrix_local
            else:
                base = bone.matrix_local.copy()
            key = primary.get(bname)
            if key is not None and key in world[i] and bname not in driven:
                dq = world[i][key].to_quaternion() @ s_rest[key].to_quaternion().inverted()
                want_w = dq @ corr[bname] @ t_rest_w[bname].to_quaternion()
                want = (tinv_q @ want_w).to_matrix().to_4x4()
                loc = base.translation.copy()
                if key == "hips":
                    delta = (hips_pos[i] - hips0) * ratio
                    loc = loc + (tinv.to_3x3() @ delta)
                want.translation = loc
                basis = base.inverted() @ want
                pb.rotation_quaternion = basis.to_quaternion()
                pb.keyframe_insert("rotation_quaternion", frame=frame)
                if key == "hips":
                    pb.location = basis.translation
                    pb.keyframe_insert("location", frame=frame)
                pose_m[bname] = want
            else:
                pose_m[bname] = base
        # gait signals for every additional limb
        for l in limbs:
            if not set(l["bones"]) & driven:
                continue
            total = max(1, totals.get(l["kind"], 1))
            off = int(round((l["index"] / total) * nfr)) % nfr  # phase = index * (2*pi / total)
            j = (i + off) % nfr
            b = l["bones"]
            if l["kind"] in ("leg", "arm"):
                is_leg = l["kind"] == "leg"
                swing = sig["l_hip" if is_leg else "l_sh"][j]
                flex = sig["l_knee" if is_leg else "l_el"][j]
                if l["style"] == "sprawl":
                    rots = [Quaternion((1, 0, 0), swing * 0.8) @ Quaternion((0, 0, 1), l["lift"] * flex * 0.45), Quaternion((0, 0, 1), -l["lift"] * flex * 0.35), Quaternion()]
                else:
                    rots = [Quaternion((1, 0, 0), swing), Quaternion((1, 0, 0), -flex if is_leg else flex * 0.7), Quaternion((1, 0, 0), 0.0)]
            elif l["kind"] == "tail":
                rots = [Quaternion((0, 0, 1), 0.18 * math.sin(2 * math.pi * (j / nfr) - 0.5 * k)) for k in range(len(b))]
            else:  # wings
                flap = 0.35 * math.sin(2 * math.pi * (j / nfr))
                rots = [Quaternion((0, 0, 1), l["lift"] * flap), Quaternion((0, 0, 1), l["lift"] * flap * 0.6), Quaternion()]
            for bn, q in zip(b, rots):
                pb = target.pose.bones.get(bn)
                if pb is None:
                    continue
                pb.rotation_quaternion = q
                pb.keyframe_insert("rotation_quaternion", frame=frame)
        if not humanoid:  # body bob + travel on the root for non-humanoids
            rb = target.pose.bones.get("root") or target.pose.bones[0]
            delta = (hips_pos[i] - hips0) * ratio
            rb.location = rb.bone.matrix_local.to_3x3().inverted() @ (tinv.to_3x3() @ Vector((0, 0, delta.dot(up)))) * 1.0
            rb.keyframe_insert("location", frame=frame)
    scn.frame_start, scn.frame_end = f0, f1
    scn.frame_set(f0)
    if not keep_source:
        for o in new:
            if o.name in bpy.data.objects:
                bpy.data.objects.remove(o, do_unlink=True)
        if act.name in bpy.data.actions:
            bpy.data.actions.remove(act)
    target["qualia_action"] = action.name
    return {"action": action.name, "frames": nfr, "humanoid": humanoid, "mapped": len(primary), "gait_limbs": sum(1 for l in limbs if set(l["bones"]) & driven)}


def bake_game_mesh(context, av):
    """Freeze the live body (morphs + SDF skin) into one skinned, UV-unwrapped game mesh."""
    context = context or bpy.context
    body, cage = child_by_role(av, "body"), child_by_role(av, "cage")
    if body is None:
        raise RuntimeError("avatar has no body")
    old = child_by_role(av, "game_mesh")
    if old is not None:
        bpy.data.objects.remove(old, do_unlink=True)
    saved = av.data.pose_position
    av.data.pose_position = "REST"
    context.view_layer.update()
    dg = context.evaluated_depsgraph_get()
    mesh = bpy.data.meshes.new_from_object(body.evaluated_get(dg), preserve_all_data_layers=True, depsgraph=dg)
    av.data.pose_position = saved
    mesh.name = av.name + "_GameMesh"
    obj = bpy.data.objects.new(av.name + "_GameMesh", mesh)
    _collection(context).objects.link(obj)
    obj.parent = av
    obj["qualia_role"] = "game_mesh"
    for vg in list(obj.vertex_groups):
        obj.vertex_groups.remove(vg)
    context.view_layer.update()
    src = cage or body
    dt = obj.modifiers.new("QUALIA_WeightTransfer", "DATA_TRANSFER")
    dt.object = src
    dt.use_vert_data = True
    dt.data_types_verts = {"VGROUP_WEIGHTS"}
    dt.vert_mapping = "POLYINTERP_NEAREST"
    was_hidden = src.hide_get()
    src.hide_set(False)
    try:
        with context.temp_override(object=obj, active_object=obj, selected_objects=[obj]):
            bpy.ops.object.datalayout_transfer(modifier=dt.name)
            bpy.ops.object.modifier_apply(modifier=dt.name)
    finally:
        src.hide_set(was_hidden)
    try:
        _activate(obj, context)
        bpy.ops.object.mode_set(mode="EDIT")
        bpy.ops.mesh.select_all(action="SELECT")
        bpy.ops.uv.smart_project(island_margin=0.02)
        bpy.ops.object.mode_set(mode="OBJECT")
    except Exception as e:
        print("[QUALIA] UV unwrap skipped:", e)
        try:
            bpy.ops.object.mode_set(mode="OBJECT")
        except Exception:
            pass
    am = obj.modifiers.new("QUALIA_Armature", "ARMATURE")
    am.object = av
    return obj


def bake_skin_to_game_mesh(context, body, game, size=2048):
    """Bake the live skin shader (tone x detail maps, pores normal, roughness, every skin state) onto the game mesh's
    own UVs, so GLB / FBX exports carry real skin textures. Cycles selected-to-active, CPU friendly."""
    mat = bpy.data.materials.get(MAT_SKIN)
    if mat is None or not any(n.type == "TEX_IMAGE" for n in mat.node_tree.nodes):
        return None
    scene = context.scene
    saved = (scene.render.engine, scene.cycles.samples if hasattr(scene, "cycles") else None)
    sel = [(o, o.select_get()) for o in context.view_layer.objects]
    hid = [(o, o.hide_get()) for o in (body, game)]
    out = {}
    try:
        scene.render.engine = "CYCLES"
        scene.cycles.samples = 4
        scene.cycles.device = "CPU"
        bk = scene.render.bake
        bk.use_selected_to_active = True
        bk.cage_extrusion = 0.004
        bk.max_ray_distance = 0.02
        bk.margin = 16
        gm = bpy.data.materials.new("QUALIA_Skin_Game")
        gm.use_nodes = True
        nt = gm.node_tree
        bsdf = nt.nodes.get("Principled BSDF")
        game.data.materials.clear()
        game.data.materials.append(gm)
        for o in (body, game):
            o.hide_set(False)
        for o in context.view_layer.objects:
            o.select_set(False)
        body.select_set(True)
        game.select_set(True)
        context.view_layer.objects.active = game
        for key, btype, cs in (("color", "DIFFUSE", "sRGB"), ("normal", "NORMAL", "Non-Color"), ("roughness", "ROUGHNESS", "Non-Color")):
            img = bpy.data.images.new(f"QUALIA_game_skin_{key}", size, size, alpha=False, float_buffer=False)
            img.colorspace_settings.name = cs
            tn = nt.nodes.new("ShaderNodeTexImage")
            tn.image = img
            tn.location = (-600, {"color": 300, "normal": -300, "roughness": 0}[key])
            nt.nodes.active = tn
            if btype == "DIFFUSE":
                bk.use_pass_direct = False
                bk.use_pass_indirect = False
                bk.use_pass_color = True
            bpy.ops.object.bake(type=btype, normal_space="TANGENT") if btype == "NORMAL" else bpy.ops.object.bake(type=btype)
            img.pack()
            out[key] = tn
        nt.links.new(out["color"].outputs["Color"], bsdf.inputs["Base Color"])
        sep = nt.nodes.new("ShaderNodeSeparateColor")
        sep.location = (-300, 0)
        nt.links.new(out["roughness"].outputs["Color"], sep.inputs[0])
        nt.links.new(sep.outputs["Green"], bsdf.inputs["Roughness"])
        nm = nt.nodes.new("ShaderNodeNormalMap")
        nm.location = (-300, -300)
        nt.links.new(out["normal"].outputs["Color"], nm.inputs["Color"])
        nt.links.new(nm.outputs["Normal"], bsdf.inputs["Normal"])
        if "Subsurface Weight" in bsdf.inputs:
            bsdf.inputs["Subsurface Weight"].default_value = 0.2
        return {k: v.image.name for k, v in out.items()}
    except Exception as e:
        print("[QUALIA] skin bake skipped:", e)
        return None
    finally:
        scene.render.engine = saved[0]
        if saved[1] is not None:
            scene.cycles.samples = saved[1]
        for o, h in hid:
            o.hide_set(h)
        for o, v in sel:
            try:
                o.select_set(v)
            except Exception:
                pass


def export_avatar(context, av, filepath, fmt="GLB"):
    """Game-ready export: armature + baked skinned mesh + worn garments (+ baked hair) + animation."""
    context = context or bpy.context
    game = bake_game_mesh(context, av)
    body = child_by_role(av, "body")
    skin_baked = bake_skin_to_game_mesh(context, body, game, int(getattr(_props(context), "skin_bake_size", 2048) or 2048)) if body is not None else None
    objs = [av, game]
    temp = []
    for c in av.children:
        if c.get("qualia_role") == "garment" and c.get("qualia_worn"):
            objs.append(c)
        elif c.get("qualia_role") == "hair":
            dg = context.evaluated_depsgraph_get()
            hm = bpy.data.meshes.new_from_object(c.evaluated_get(dg), depsgraph=dg)
            if len(hm.vertices) == 0:
                bpy.data.meshes.remove(hm)
                continue
            ho = bpy.data.objects.new("QUALIA_Hair_Baked", hm)
            _collection(context).objects.link(ho)
            ho.matrix_world = c.matrix_world.copy()
            context.view_layer.update()
            ho.parent = av
            ho.matrix_parent_inverse = av.matrix_world.inverted()
            vg = ho.vertex_groups.new(name="head")
            vg.add(list(range(len(hm.vertices))), 1.0, "REPLACE")
            ho.modifiers.new("QUALIA_Armature", "ARMATURE").object = av
            temp.append(ho)
            objs.append(ho)
    hidden = [(o, o.hide_get()) for o in objs]
    for o in context.view_layer.objects:
        o.select_set(False)
    for o in objs:
        o.hide_set(False)
        o.select_set(True)
    context.view_layer.objects.active = av
    os.makedirs(os.path.dirname(os.path.abspath(filepath)), exist_ok=True)
    try:
        if fmt.upper() == "FBX":
            bpy.ops.export_scene.fbx(filepath=filepath, use_selection=True, add_leaf_bones=False, bake_anim=True, mesh_smooth_type="FACE",
                                     path_mode="COPY", embed_textures=True, use_mesh_modifiers=True, object_types={"ARMATURE", "MESH"})
        else:
            try:
                bpy.ops.export_scene.gltf(filepath=filepath, export_format="GLB", use_selection=True, export_apply=False, export_animations=True,
                                          export_animation_mode="ACTIVE_ACTIONS")
            except TypeError:  # older exporter without animation modes
                bpy.ops.export_scene.gltf(filepath=filepath, export_format="GLB", use_selection=True, export_apply=False, export_animations=True)
    finally:
        for o, h in hidden:
            if o.name in bpy.data.objects:
                o.hide_set(h)
        for o in temp:
            bpy.data.objects.remove(o, do_unlink=True)
    return {"file": filepath, "objects": len(objs), "format": fmt.upper(), "skin_textures": bool(skin_baked)}


def convert_glb_to_fbx(context, glb, fbx):
    before = set(bpy.data.objects)
    bpy.ops.import_scene.gltf(filepath=glb)
    new = [o for o in bpy.data.objects if o not in before]
    for o in context.view_layer.objects:
        o.select_set(False)
    for o in new:
        o.select_set(True)
    try:
        bpy.ops.export_scene.fbx(filepath=fbx, use_selection=True, add_leaf_bones=False, path_mode="COPY", embed_textures=True)
    finally:
        for o in new:
            bpy.data.objects.remove(o, do_unlink=True)
    return os.path.exists(fbx)


# ─────────────────────────────────────────────────────────────────────────────
# Bridge client (background socket thread + bpy.app.timers pump)
# ─────────────────────────────────────────────────────────────────────────────

class BridgeClient(threading.Thread):
    """Minimal RFC 6455 WebSocket client on the standard library (Blender ships no websocket
    package), with an HTTP polling fallback. Never touches bpy: it only fills queues."""

    def __init__(self, host="127.0.0.1", port=8717):
        super().__init__(daemon=True, name="qualia-bridge")
        self.host, self.port = host, port
        self.inbox, self.outbox = queue.Queue(), queue.Queue()
        self.stop_flag = threading.Event()
        self.status = "connecting"
        self.mode = ""
        self.seq = 0

    # public -----------------------------------------------------------------
    def send(self, msg):
        self.outbox.put(msg)

    def close(self):
        self.stop_flag.set()

    # thread -----------------------------------------------------------------
    def run(self):
        while not self.stop_flag.is_set():
            try:
                self._ws_session()
            except Exception as e:
                self.status = f"offline ({e.__class__.__name__})"
            if self.stop_flag.is_set():
                break
            try:
                self._http_session()
            except Exception as e:
                self.status = f"offline ({e.__class__.__name__})"
            self.stop_flag.wait(2.0)
        self.status = "stopped"

    def _ws_session(self):
        s = socket.create_connection((self.host, self.port), timeout=3)
        key = base64.b64encode(os.urandom(16)).decode()
        s.sendall((f"GET /api/v1/blender-live HTTP/1.1\r\nHost: {self.host}:{self.port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                   f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = s.recv(4096)
            if not chunk:
                raise ConnectionError("closed during handshake")
            buf += chunk
        head, buf = buf.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            s.close()
            raise ConnectionError("websocket upgrade refused")
        self.status, self.mode = "connected", "websocket"
        s.settimeout(0.2)
        self._send_frame(s, json.dumps({"type": "hello", "role": "blender", "name": f"Blender {bpy.app.version_string}", "addon": ADDON_VERSION}))
        last_ping = time.time()
        frag = b""
        try:
            while not self.stop_flag.is_set():
                try:
                    while True:
                        self._send_frame(s, json.dumps(self.outbox.get_nowait()))
                except queue.Empty:
                    pass
                if time.time() - last_ping > 15:
                    self._send_frame(s, b"", opcode=9)
                    last_ping = time.time()
                try:
                    chunk = s.recv(65536)
                    if not chunk:
                        raise ConnectionError("bridge closed the socket")
                    buf += chunk
                except socket.timeout:
                    pass
                while True:
                    frame, buf = self._parse(buf)
                    if frame is None:
                        break
                    fin, op, payload = frame
                    if op == 8:
                        raise ConnectionError("bridge closed")
                    if op == 9:
                        self._send_frame(s, payload, opcode=10)
                        continue
                    if op in (0, 1):
                        frag += payload
                        if fin:
                            try:
                                self.inbox.put(json.loads(frag.decode("utf-8")))
                            except Exception:
                                pass
                            frag = b""
        finally:
            self.status = "offline"
            try:
                s.close()
            except Exception:
                pass

    @staticmethod
    def _send_frame(s, data, opcode=1):
        if isinstance(data, str):
            data = data.encode("utf-8")
        mask = os.urandom(4)
        n = len(data)
        head = bytes([0x80 | opcode])
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", n)
        s.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    @staticmethod
    def _parse(buf):
        if len(buf) < 2:
            return None, buf
        fin, op = bool(buf[0] & 0x80), buf[0] & 0x0F
        masked, n = bool(buf[1] & 0x80), buf[1] & 0x7F
        i = 2
        if n == 126:
            if len(buf) < 4:
                return None, buf
            n = struct.unpack(">H", buf[2:4])[0]
            i = 4
        elif n == 127:
            if len(buf) < 10:
                return None, buf
            n = struct.unpack(">Q", buf[2:10])[0]
            i = 10
        mk = b""
        if masked:
            if len(buf) < i + 4:
                return None, buf
            mk = buf[i:i + 4]
            i += 4
        if len(buf) < i + n:
            return None, buf
        payload = buf[i:i + n]
        if masked:
            payload = bytes(b ^ mk[j % 4] for j, b in enumerate(payload))
        return (fin, op, payload), buf[i + n:]

    def _http_session(self):
        """Fallback when a proxy blocks websockets: poll the bridge over plain HTTP."""
        base = f"http://{self.host}:{self.port}"
        fails = 0
        while not self.stop_flag.is_set() and fails < 3:
            try:
                with urllib.request.urlopen(f"{base}/api/v1/blender/poll?after={self.seq}", timeout=3) as r:
                    data = json.loads(r.read().decode("utf-8"))
                self.status, self.mode = "connected", "http-poll"
                fails = 0
                if self.seq == 0 and data.get("params"):
                    self.inbox.put({"type": "sync", "params": data["params"]})
                for m in data.get("messages", []):
                    self.seq = max(self.seq, int(m.get("seq", 0)))
                    self.inbox.put(m)
                self.seq = max(self.seq, int(data.get("seq", 0))) if not data.get("messages") else self.seq
                try:
                    while True:
                        body = json.dumps(self.outbox.get_nowait()).encode("utf-8")
                        req = urllib.request.Request(f"{base}/api/v1/blender/report", data=body, headers={"Content-Type": "application/json"})
                        urllib.request.urlopen(req, timeout=3).read()
                except queue.Empty:
                    pass
            except Exception:
                fails += 1
            self.stop_flag.wait(0.4)
        raise ConnectionError("bridge unreachable")


_client = {"obj": None}


def bridge_connect(context=None):
    p = _props(context)
    bridge_disconnect()
    port = p.bridge_port
    if port == 8765:  # .blend files saved before the engine moved to its ecosystem port
        port = 8717
        try:
            p.bridge_port = port
        except Exception:  # read-only context: connect to the new port anyway
            pass
    c = BridgeClient(p.bridge_host, port)
    c.start()
    _client["obj"] = c
    if not bpy.app.timers.is_registered(_pump):
        bpy.app.timers.register(_pump, first_interval=0.3, persistent=True)


def bridge_disconnect():
    c = _client.get("obj")
    if c is not None:
        c.close()
    _client["obj"] = None


def bridge_status():
    c = _client.get("obj")
    return (c.status + (f" ({c.mode})" if c.status == "connected" else "")) if c else "disconnected"


def collect_state(context=None):
    context = context or bpy.context
    p = _props(context)
    hu, cr = find_avatar("human", context), find_avatar("creature", context)
    st = {"blender": bpy.app.version_string, "addon": ADDON_VERSION, "human": hu.name if hu else None, "creature": cr.name if cr else None,
          "wardrobe": wardrobe_state(hu), "params": {}}
    for k in ("height", "muscularity", "body_fat", "bust", "bust_shape", "waist", "hips", "thigh_mass", "arm_l", "arm_r", "leg_l", "leg_r", "hair_mode",
              "h_gender", "h_age", "h_muscle", "h_weight", "h_proportions", "h_african", "h_asian", "h_caucasian", "h_cup", "h_firmness",
              "lip_tint", "blush", "brow_density", "salon_style", "hair_length", "hair_density", "hair_gravity", "hair_stiffness", "hair_damping",
              "body_type", "arm_count", "leg_count", "head_count", "tails", "wings", "torso_count", "chain_mode") + tuple("skin_" + s for s in SKIN_STATES):
        v = getattr(p, k)
        st["params"][k] = list(v) if hasattr(v, "__len__") and not isinstance(v, str) else v
    for k in ("skin_tone", "eye_color", "hair_color"):
        st["params"][k] = list(getattr(p, k))
    if cr:
        st["creature_bones"] = len(cr.data.bones)
    if hu:
        st["human_bones"] = len(hu.data.bones)
    return st


def handle_message(msg, context=None):
    """Runs on Blender's main thread (called from the timer)."""
    context = context or bpy.context
    p = _props(context)
    t = msg.get("type")
    res = {"ok": True}
    if t in ("welcome", "pong", "job", "night_shift", "blender_connected", "blender_disconnected"):
        return None
    if t == "sync":
        for slot, items in (msg.get("wardrobe") or {}).items():
            for it in items:
                _wardrobe_add(p, slot, it.get("name", ""), it.get("glb_path", ""))
        if msg.get("params") and find_avatar("human", context):
            if set_many(p, msg["params"]):
                create_human(context)
            apply_human_params(context)
            apply_skin_params(context)
        return None
    if t == "set_param":
        vals = {msg.get("name"): msg.get("value")}
    elif t == "set_params":
        vals = dict(msg.get("values") or {})
    else:
        vals = None
    if vals is not None:
        structural = set_many(p, vals)
        if not any(k.startswith("h_") for k in vals):
            sync_legacy(p, [k for k in vals if k in LEGACY_TO_MACRO])
        if "skin_tone" in vals and "skin_auto" not in vals:
            p.skin_auto = False
        if "height" in vals:
            p.height_mode = "METRES"
            _match_height(context)
        if find_avatar("human", context) is None and any(k in vals for k in ("height", "muscularity", "body_fat", "bust", "waist", "hips", "thigh_mass")):
            create_human(context)
        elif structural:
            av0 = find_avatar("human", context)
            update_limbs(context) if (av0 is not None and av0.get("qualia_mh")) else create_human(context)
        apply_human_params(context)
        apply_skin_params(context)
        apply_hair_params(context)
        if any(k in CREATURE_KEYS for k in vals) and (find_avatar("creature", context) or msg.get("build")):
            create_creature(context)
    elif t in ("create_human", "ensure_avatar", "human_forge"):
        if msg.get("values"):
            set_many(p, msg["values"])
        if t != "ensure_avatar" or find_avatar("human", context) is None:
            create_human(context)
        apply_human_params(context)
    elif t == "apply_preset":
        name = str(msg.get("name", "")).upper().replace(" ", "_").replace("/", "_").replace("-", "_")
        if name in BODY_PRESETS:
            set_many(p, BODY_PRESETS[name])
            create_human(context)
        elif name in CREATURE_PRESETS:
            set_many(p, CREATURE_PRESETS[name])
            create_creature(context)
        else:
            res = {"ok": False, "message": f"unknown preset {name}"}
    elif t == "create_creature":
        set_many(p, {k: v for k, v in msg.items() if k in CREATURE_KEYS or k in ("creature_sdf", "creature_voxel")})
        create_creature(context)
    elif t == "set_hair":
        set_many(p, {k: v for k, v in msg.items() if k.startswith("hair_") or k == "salon_style"})
        av = find_avatar("human", context)
        if av:
            ensure_hair(context, av)
            apply_hair_params(context, preset="hair_mode" in msg and "hair_density" not in msg)
    elif t == "wardrobe_asset":
        _wardrobe_add(p, msg.get("slot", ""), msg.get("name", ""), msg.get("glb_path", ""))
        if p.auto_attach and find_avatar("human", context) and os.path.exists(msg.get("glb_path", "")):
            g = import_garment(context, msg["glb_path"], msg["slot"])
            res["garment"] = g.name
    elif t == "attach_wardrobe":
        if find_avatar("human", context) is None:
            create_human(context)
        done = []
        for it in msg.get("items", []):
            path = it.get("glb_path") or it.get("path", "")
            if os.path.exists(path):
                g = import_garment(context, path, it.get("slot", "Outer_Top"))
                done.append({"slot": it.get("slot"), "object": g.name, "bind": json.loads(g.get("qualia_bind", "{}"))})
            else:
                done.append({"slot": it.get("slot"), "error": "file not found: " + path})
        res["attached"] = done
    elif t == "retarget":
        target = find_avatar(msg.get("target", "human"), context) or find_avatar("creature", context)
        res.update(retarget_animation(context, msg["fbx_path"], target))
    elif t == "export":
        av = find_avatar(msg.get("target", "human"), context) or find_avatar("creature", context)
        if av is None:
            res = {"ok": False, "message": "nothing to export"}
        else:
            res.update(export_avatar(context, av, msg["path"], msg.get("format", "GLB")))
    elif t == "convert_fbx":
        res["converted"] = convert_glb_to_fbx(context, msg["glb_path"], msg["fbx_path"])
        res["fbx_path"] = msg["fbx_path"]
    elif t == "set_morphs":
        A = human_assets()
        if A is not None:
            ensure_morph_items(p, A)
            vals = msg.get("values") or {}
            _busy["lock"] = True
            try:
                for it in p.morphs:
                    if it.key in vals:
                        if it.bipolar:
                            it.value = max(-1.0, min(1.0, float(vals[it.key])))
                        else:
                            it.uvalue = max(0.0, min(1.0, float(vals[it.key])))
            finally:
                _busy["lock"] = False
            apply_mh_morphs(context, refit="now")
    elif t == "randomize_face":
        randomize_face(p, float(msg.get("amount", 0.45)), msg.get("seed"))
        apply_mh_morphs(context, refit="now")
    elif t == "load_character":
        character_from_dict(context, msg.get("character") or {})
        create_human(context) if find_avatar("human", context) is None else (update_limbs(context), apply_mh_morphs(context, refit="now"), apply_skin_params(context))
    elif t == "save_character":
        res["character"] = character_to_dict(p)
    elif t == "get_state":
        pass
    else:
        return None
    return res


def _wardrobe_add(p, slot, name, path):
    if not path or slot not in SLOTS:
        return
    for it in p.wardrobe:
        if it.path == path:
            return
    it = p.wardrobe.add()
    it.name, it.slot, it.path = name or os.path.basename(path), slot, path


def _pump():
    c = _client.get("obj")
    if c is None:
        return None  # timer ends
    handled = 0
    last_state = False
    try:
        while handled < 40:
            msg = c.inbox.get_nowait()
            handled += 1
            try:
                res = handle_message(msg)
            except Exception as e:
                res = {"ok": False, "message": f"{e.__class__.__name__}: {e}"}
                print("[QUALIA] command failed:", msg.get("type"), e)
            if res is not None:
                c.send({"type": "ack", "of": msg.get("seq"), "cmd": msg.get("type"), **res})
                last_state = True
    except queue.Empty:
        pass
    if last_state:
        try:
            c.send({"type": "state", "state": collect_state()})
        except Exception:
            pass
        for w in bpy.context.window_manager.windows if bpy.context.window_manager else []:
            for a in w.screen.areas:
                if a.type == "VIEW_3D":
                    a.tag_redraw()
    return 0.1


# ─────────────────────────────────────────────────────────────────────────────
# Properties
# ─────────────────────────────────────────────────────────────────────────────

LEGACY_TO_MACRO = {"muscularity": ("h_muscle", lambda v: 0.3 + 0.7 * v), "body_fat": ("h_weight", lambda v: 0.25 + 0.75 * v),
                   "bust": ("h_cup", lambda v: v), "bust_shape": ("h_firmness", lambda v: 1.0 - v)}


def sync_legacy(p, keys):
    """Dashboard / bridge sliders (muscularity, body fat, bust ...) drive the AAA macros."""
    _busy["lock"] = True
    try:
        for k in keys:
            if k in LEGACY_TO_MACRO:
                tgt, f = LEGACY_TO_MACRO[k]
                setattr(p, tgt, max(0.0, min(1.0, f(getattr(p, k)))))
    finally:
        _busy["lock"] = False


def _upd_morph(self, context):
    if not _busy["lock"]:
        av = find_avatar("human", context)
        if av is not None and av.get("qualia_mh"):
            sync_legacy(self, LEGACY_TO_MACRO.keys())
        apply_human_params(context)


def _upd_limb(self, context):
    if _busy["lock"]:
        return
    av = find_avatar("human", context)
    if av is not None and av.get("qualia_mh"):
        update_limbs(context)
    elif av is not None:
        create_human(context)


def _upd_mh(self, context):
    if not _busy["lock"]:
        apply_mh_morphs(context)
        if self.skin_auto:
            apply_skin_params(context)


def _upd_height(self, context):
    if _busy["lock"]:
        return
    av = find_avatar("human", context)
    if av is not None and av.get("qualia_mh"):
        _match_height(context)
        apply_mh_morphs(context)
    else:
        apply_human_params(context)


def _upd_h_height(self, context):
    if _busy["lock"]:
        return
    _busy["lock"] = True
    try:
        self.height_mode = "MORPH"
    finally:
        _busy["lock"] = False
    av = find_avatar("human", context)
    if av is not None:
        av.scale = (1, 1, 1)
    apply_mh_morphs(context)


def _upd_morph_item(self, context):
    if _busy["lock"]:
        return
    p = _props(context)
    if p.symmetry:
        _busy["lock"] = True
        try:
            _mirror_item(p, self)
        finally:
            _busy["lock"] = False
    apply_mh_morphs(context)


def _upd_skin_tone(self, context):
    if not _busy["lock"]:
        self.skin_auto = False  # the user picked a colour: stop following heritage
        apply_skin_params(context)


def _upd_skin(self, context):
    if not _busy["lock"]:
        apply_skin_params(context)


def _upd_hair(self, context):
    if not _busy["lock"]:
        apply_hair_params(context)


def _upd_hair_mode(self, context):
    if not _busy["lock"]:
        apply_hair_params(context, preset=True)


def _upd_creature(self, context):
    if not _busy["lock"] and self.creature_live and find_avatar("creature", context):
        create_creature(context)


def _upd_creature_skin(self, context):
    if not _busy["lock"]:
        apply_creature_params(context)


LIMB_MODES = [("NATURAL", "Natural", ""), ("AMPUTEE", "Amputee", ""), ("PROSTHETIC", "Prosthetic", "")]


class QualiaMorph(bpy.types.PropertyGroup):
    key: StringProperty()
    label: StringProperty()
    category: StringProperty()
    lo: StringProperty()
    hi: StringProperty()
    bipolar: BoolProperty()
    value: FloatProperty(name="Value", default=0.0, min=-1.0, max=1.0, update=_upd_morph_item)
    uvalue: FloatProperty(name="Value", default=0.0, min=0.0, max=1.0, update=_upd_morph_item)


def _cat_items(self, context):
    return [(c, c, "") for c in CATEGORY_ORDER]


class QualiaWardrobeItem(bpy.types.PropertyGroup):
    slot: StringProperty()
    path: StringProperty(subtype="FILE_PATH")


class QualiaProps(bpy.types.PropertyGroup):
    bridge_host: StringProperty(name="Host", default="127.0.0.1")
    bridge_port: IntProperty(name="Port", default=8717, min=1, max=65535)
    auto_attach: BoolProperty(name="Auto-wear new Trellis garments", default=True)
    show_gizmos: BoolProperty(name="Viewport grab gizmos", default=True)
    # human
    height: FloatProperty(name="Height (m)", default=1.72, min=1.2, max=2.3, update=_upd_height)
    height_mode: EnumProperty(items=[("METRES", "Metres", ""), ("MORPH", "Morph", "")], default="METRES")
    use_aaa_human: BoolProperty(name="AAA sculpted base body", default=True, description="Use the artist-modelled CC0 human with 1,274 morph targets (falls back to the procedural body if the asset pack is missing)")
    h_gender: FloatProperty(name="Gender", description="0 = female, 1 = male", default=0.0, min=0, max=1, update=_upd_mh)
    h_age: FloatProperty(name="Age", description="0 = 1 yr, 0.5 = 25 yrs, 1 = 90 yrs", default=0.5, min=0, max=1, update=_upd_mh)
    h_muscle: FloatProperty(name="Muscle", default=0.5, min=0, max=1, update=_upd_mh)
    h_weight: FloatProperty(name="Weight", default=0.5, min=0, max=1, update=_upd_mh)
    h_height: FloatProperty(name="Height", default=0.5, min=0, max=1, update=_upd_h_height)
    h_proportions: FloatProperty(name="Proportions", description="0 = uncommon, 1 = idealised heroic proportions", default=0.6, min=0, max=1, update=_upd_mh)
    h_african: FloatProperty(name="African", default=0.333, min=0, max=1, update=_upd_mh)
    h_asian: FloatProperty(name="Asian", default=0.333, min=0, max=1, update=_upd_mh)
    h_caucasian: FloatProperty(name="Caucasian", default=0.334, min=0, max=1, update=_upd_mh)
    h_cup: FloatProperty(name="Breast Size", default=0.5, min=0, max=1, update=_upd_mh)
    h_firmness: FloatProperty(name="Breast Firmness", default=0.5, min=0, max=1, update=_upd_mh)
    morphs: CollectionProperty(type=QualiaMorph)
    morph_category: EnumProperty(name="Feature", items=_cat_items)
    morph_search: StringProperty(name="Search", default="", options={"TEXTEDIT_UPDATE"})
    symmetry: BoolProperty(name="Symmetry", default=True)
    eye_color: FloatVectorProperty(name="Iris", subtype="COLOR", size=3, min=0, max=1, default=(0.18, 0.32, 0.12), update=_upd_skin)
    lip_tint: FloatProperty(name="Lip Tint", default=0.55, min=0, max=1, update=_upd_skin)
    blush: FloatProperty(name="Blush", default=0.25, min=0, max=1, update=_upd_skin)
    brow_density: FloatProperty(name="Brow Density", default=0.7, min=0, max=1, update=_upd_skin)
    muscularity: FloatProperty(name="Muscularity", default=0.25, min=0, max=1, update=_upd_morph)
    body_fat: FloatProperty(name="Body Fat", default=0.15, min=0, max=1, update=_upd_morph)
    bust: FloatProperty(name="Bust Cup", default=0.35, min=0, max=1, update=_upd_morph)
    bust_shape: FloatProperty(name="Bust Shape", default=0.5, min=0, max=1, update=_upd_morph)
    waist: FloatProperty(name="Waist", default=-0.2, min=-1, max=1, update=_upd_morph)
    hips: FloatProperty(name="Hips", default=0.2, min=-1, max=1, update=_upd_morph)
    thigh_mass: FloatProperty(name="Heavy-G Thigh Mass", default=0.2, min=0, max=1, update=_upd_morph)
    arm_l: EnumProperty(name="Left Arm", items=LIMB_MODES, update=_upd_limb)
    arm_r: EnumProperty(name="Right Arm", items=LIMB_MODES, update=_upd_limb)
    leg_l: EnumProperty(name="Left Leg", items=LIMB_MODES, update=_upd_limb)
    leg_r: EnumProperty(name="Right Leg", items=LIMB_MODES, update=_upd_limb)
    sdf_skin: BoolProperty(name="Fused SDF skin", default=True, update=_upd_morph)
    sdf_voxel: FloatProperty(name="Skin resolution (m)", default=0.014, min=0.005, max=0.06, precision=3, update=_upd_morph)
    # skin
    skin_tone: FloatVectorProperty(name="Skin Tone", subtype="COLOR", size=3, min=0, max=1, default=(0.6, 0.38, 0.29), update=_upd_skin_tone)
    skin_auto: BoolProperty(name="Skin tone from heritage", default=True, update=_upd_skin)
    skin_pores: FloatProperty(name="Flawless Pore SSS", default=0.5, min=0, max=1, update=_upd_skin)
    skin_weathering: FloatProperty(name="Weathering / Scars", default=0, min=0, max=1, update=_upd_skin)
    skin_zombie: FloatProperty(name="Zombie / Decay / Sinew", default=0, min=0, max=1, update=_upd_skin)
    skin_healing: FloatProperty(name="Cellular Healing Wave", default=0, min=0, max=1, update=_upd_skin)
    skin_heal_phase: FloatProperty(name="Healing Front", default=0.5, min=0, max=1, update=_upd_skin)
    skin_ghost: FloatProperty(name="Ethereal Ghost / Nebula", default=0, min=0, max=1, update=_upd_skin)
    skin_glow: FloatProperty(name="Glowing Veins", default=0, min=0, max=1, update=_upd_skin)
    skin_scales: FloatProperty(name="Reptilian Scales", default=0, min=0, max=1, update=_upd_skin)
    skin_chrome: FloatProperty(name="Liquid Chrome", default=0, min=0, max=1, update=_upd_skin)
    skin_stretch: FloatProperty(name="Elastic Stretch", default=0, min=0, max=1, update=_upd_skin)
    # hair
    hair_mode: EnumProperty(name="Hair Mode", items=[("ANIME", "Anime / Game Chunks", ""), ("SALON", "Salon Styled", ""), ("STRANDS", "Realistic Strands", ""), ("PHYSICS", "Auto-Spring Physics", "")], update=_upd_hair_mode)
    salon_style: EnumProperty(name="Salon Style", items=[("CURLS", "Curls", ""), ("BRAIDS", "Braids", ""), ("BUNS", "Space Buns", "")], update=_upd_hair)
    hair_color: FloatVectorProperty(name="Hair Colour", subtype="COLOR", size=3, min=0, max=1, default=(0.05, 0.03, 0.08), update=_upd_hair)
    hair_length: FloatProperty(name="Length", default=0.24, min=0.02, max=1.6, update=_upd_hair)
    hair_density: IntProperty(name="Clumps / Strands", default=260, min=1, max=20000, update=_upd_hair)
    hair_thickness: FloatProperty(name="Thickness", default=0.012, min=0.0003, max=0.12, precision=4, update=_upd_hair)
    hair_curl: FloatProperty(name="Curl", default=0.0, min=0, max=0.06, precision=3, update=_upd_hair)
    hair_frizz: FloatProperty(name="Frizz", default=0.0, min=0, max=0.05, precision=3, update=_upd_hair)
    hair_gravity: FloatProperty(name="Gravity", default=1.4, min=0, max=3, update=_upd_hair)
    hair_stiffness: FloatProperty(name="Spring Stiffness", default=0.18, min=0.01, max=1, update=_upd_hair)
    hair_damping: FloatProperty(name="Spring Damping", default=0.12, min=0, max=1, update=_upd_hair)
    hair_seed: IntProperty(name="Seed", default=1, min=0, max=9999, update=_upd_hair)
    # creature
    body_type: EnumProperty(name="Body", items=[("BIPEDAL", "Bipedal", ""), ("QUADRUPED", "Quadruped Beast", ""), ("ARACHNID", "8-Legged Arachnid / Spider", ""),
                                               ("CENTIPEDE", "Segmented Centipede", ""), ("NIGHTMARE", "Multi-Torso Fused Nightmare Chain", "")], default="QUADRUPED", update=_upd_creature)
    chain_mode: EnumProperty(name="Fusion", items=[("END_TO_END", "End-to-End", ""), ("BACK_TO_BACK", "Back-to-Back", "")], update=_upd_creature)
    torso_count: IntProperty(name="Torso Count", default=4, min=2, max=24, update=_upd_creature)
    arm_count: IntProperty(name="Arm Count", default=0, min=0, max=16, update=_upd_creature)
    leg_count: IntProperty(name="Leg Count", default=4, min=0, max=100, update=_upd_creature)
    head_count: IntProperty(name="Head Count", default=1, min=1, max=7, update=_upd_creature)
    tails: IntProperty(name="Tails", default=1, min=0, max=9, update=_upd_creature)
    wings: IntProperty(name="Wings", default=0, min=0, max=8, update=_upd_creature)
    creature_scale: FloatProperty(name="Scale", default=1.0, min=0.2, max=6.0, update=_upd_creature)
    creature_live: BoolProperty(name="Rebuild live while dragging", default=True)
    creature_sdf: BoolProperty(name="Fused SDF skin", default=True, update=_upd_creature_skin)
    creature_voxel: FloatProperty(name="Skin resolution (m)", default=0.02, min=0.006, max=0.2, precision=3, update=_upd_creature_skin)
    # animation / export
    anim_target: EnumProperty(name="Target", items=[("human", "Human", ""), ("creature", "Creature", "")])
    export_format: EnumProperty(name="Format", items=[("GLB", ".glb", ""), ("FBX", ".fbx", "")])
    wardrobe: CollectionProperty(type=QualiaWardrobeItem)
    wardrobe_index: IntProperty()
    last_message: StringProperty()


# ─────────────────────────────────────────────────────────────────────────────
# Operators
# ─────────────────────────────────────────────────────────────────────────────

class QUALIA_OT_connect(bpy.types.Operator):
    bl_idname = "qualia.connect"
    bl_label = "Connect to QUALIA Bridge"
    bl_description = "Connect to the local bridge (START_QUALIA_STUDIO.bat) for live sliders and Trellis garments"

    def execute(self, context):
        bridge_connect(context)
        return {"FINISHED"}


class QUALIA_OT_disconnect(bpy.types.Operator):
    bl_idname = "qualia.disconnect"
    bl_label = "Disconnect"

    def execute(self, context):
        bridge_disconnect()
        return {"FINISHED"}


class QUALIA_OT_create_human(bpy.types.Operator):
    bl_idname = "qualia.create_human"
    bl_label = "Spawn / Rebuild Human"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        create_human(context)
        return {"FINISHED"}


class QUALIA_OT_body_preset(bpy.types.Operator):
    bl_idname = "qualia.body_preset"
    bl_label = "Body Preset"
    bl_options = {"REGISTER", "UNDO"}
    preset: StringProperty()

    def execute(self, context):
        p = _props(context)
        set_many(p, {"arm_l": "NATURAL", "arm_r": "NATURAL", "leg_l": "NATURAL", "leg_r": "NATURAL", "skin_chrome": 0.0, "skin_weathering": 0.0})
        set_many(p, BODY_PRESETS[self.preset])
        p.height_mode = "METRES"
        av = find_avatar("human", context)
        if av is not None and av.get("qualia_mh"):
            _match_height(context)
            update_limbs(context)
            apply_mh_morphs(context, refit="now")
            apply_skin_params(context)
        else:
            create_human(context)
        return {"FINISHED"}


class QUALIA_OT_creature_preset(bpy.types.Operator):
    bl_idname = "qualia.creature_preset"
    bl_label = "Creature Preset"
    bl_options = {"REGISTER", "UNDO"}
    preset: StringProperty()

    def execute(self, context):
        set_many(_props(context), CREATURE_PRESETS[self.preset])
        create_creature(context)
        return {"FINISHED"}


class QUALIA_OT_build_creature(bpy.types.Operator):
    bl_idname = "qualia.build_creature"
    bl_label = "Assemble Creature"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        av = create_creature(context)
        self.report({"INFO"}, f"{len(av.data.bones)} pre-weighted bones")
        return {"FINISHED"}


class QUALIA_OT_hair(bpy.types.Operator):
    bl_idname = "qualia.hair"
    bl_label = "Grow / Refresh Hair"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        av = find_avatar("human", context)
        if av is None:
            self.report({"WARNING"}, "Spawn a human first")
            return {"CANCELLED"}
        ensure_hair(context, av)
        apply_hair_params(context, preset=True)
        return {"FINISHED"}


class QUALIA_OT_import_garment(bpy.types.Operator):
    bl_idname = "qualia.import_garment"
    bl_label = "Import & Wear Garment"
    bl_options = {"REGISTER", "UNDO"}
    filepath: StringProperty(subtype="FILE_PATH")
    slot: EnumProperty(name="Slot", items=[(s, s.replace("_", " "), "") for s in SLOTS])
    filter_glob: StringProperty(default="*.glb;*.gltf;*.fbx;*.obj", options={"HIDDEN"})

    def execute(self, context):
        try:
            g = import_garment(context, self.filepath, self.slot)
        except Exception as e:
            self.report({"ERROR"}, str(e))
            return {"CANCELLED"}
        self.report({"INFO"}, f"{g.name} bound: {g.get('qualia_bind', '')}")
        return {"FINISHED"}

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}


class QUALIA_OT_wear_item(bpy.types.Operator):
    bl_idname = "qualia.wear_item"
    bl_label = "Wear"
    bl_options = {"REGISTER", "UNDO"}
    index: IntProperty(default=-1)
    all_items: BoolProperty(default=False)

    def execute(self, context):
        p = _props(context)
        if find_avatar("human", context) is None:
            create_human(context)
        items = list(p.wardrobe) if self.all_items else ([p.wardrobe[self.index]] if 0 <= self.index < len(p.wardrobe) else [])
        latest = {}
        for it in items:
            latest[it.slot] = it  # newest per slot wins when wearing everything
        n = 0
        for it in (latest.values() if self.all_items else items):
            if os.path.exists(it.path):
                import_garment(context, it.path, it.slot)
                n += 1
        self.report({"INFO"}, f"{n} garment(s) snapped and bound")
        return {"FINISHED"}


class QUALIA_OT_retarget(bpy.types.Operator):
    bl_idname = "qualia.retarget"
    bl_label = "Attach & Retarget Animation"
    bl_description = "Apply any humanoid .fbx animation to the Human or the multi-limb Creature"
    bl_options = {"REGISTER", "UNDO"}
    filepath: StringProperty(subtype="FILE_PATH")
    filter_glob: StringProperty(default="*.fbx", options={"HIDDEN"})

    def execute(self, context):
        p = _props(context)
        try:
            r = retarget_animation(context, self.filepath, find_avatar(p.anim_target, context))
        except Exception as e:
            self.report({"ERROR"}, str(e))
            return {"CANCELLED"}
        self.report({"INFO"}, f"{r['frames']} frames, {r['mapped']} humanoid bones, {r['gait_limbs']} phase-offset limbs")
        return {"FINISHED"}

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}


class QUALIA_OT_export(bpy.types.Operator):
    bl_idname = "qualia.export"
    bl_label = "Export Game-Ready"
    filepath: StringProperty(subtype="FILE_PATH")

    def execute(self, context):
        p = _props(context)
        av = find_avatar(p.anim_target, context)
        if av is None:
            self.report({"WARNING"}, "Nothing to export")
            return {"CANCELLED"}
        path = bpy.path.ensure_ext(self.filepath, "." + p.export_format.lower())
        try:
            export_avatar(context, av, path, p.export_format)
        except Exception as e:
            self.report({"ERROR"}, str(e))
            return {"CANCELLED"}
        self.report({"INFO"}, "Exported " + path)
        return {"FINISHED"}

    def invoke(self, context, event):
        p = _props(context)
        self.filepath = "qualia_" + p.anim_target + "." + p.export_format.lower()
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}


class QUALIA_OT_randomize_face(bpy.types.Operator):
    bl_idname = "qualia.randomize_face"
    bl_label = "Randomize Face"
    bl_options = {"REGISTER", "UNDO"}
    amount: FloatProperty(name="Amount", default=0.45, min=0.05, max=1.0)

    def execute(self, context):
        randomize_face(_props(context), self.amount)
        apply_mh_morphs(context, refit="now")
        return {"FINISHED"}


class QUALIA_OT_reset_category(bpy.types.Operator):
    bl_idname = "qualia.reset_category"
    bl_label = "Reset Feature Sliders"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        p = _props(context)
        _busy["lock"] = True
        try:
            for it in p.morphs:
                if it.category == p.morph_category:
                    it.value, it.uvalue = 0.0, 0.0
        finally:
            _busy["lock"] = False
        apply_mh_morphs(context, refit="now")
        return {"FINISHED"}


class QUALIA_OT_save_character(bpy.types.Operator):
    bl_idname = "qualia.save_character"
    bl_label = "Save Character"
    filepath: StringProperty(subtype="FILE_PATH")
    filter_glob: StringProperty(default="*.json", options={"HIDDEN"})

    def execute(self, context):
        path = bpy.path.ensure_ext(self.filepath, ".json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(character_to_dict(_props(context)), f, indent=1)
        self.report({"INFO"}, "Saved " + path)
        return {"FINISHED"}

    def invoke(self, context, event):
        self.filepath = "qualia_character.json"
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}


class QUALIA_OT_load_character(bpy.types.Operator):
    bl_idname = "qualia.load_character"
    bl_label = "Load Character"
    bl_options = {"REGISTER", "UNDO"}
    filepath: StringProperty(subtype="FILE_PATH")
    filter_glob: StringProperty(default="*.json", options={"HIDDEN"})

    def execute(self, context):
        with open(self.filepath, encoding="utf-8") as f:
            character_from_dict(context, json.load(f))
        if find_avatar("human", context) is None:
            create_human(context)
        else:
            update_limbs(context)
            apply_mh_morphs(context, refit="now")
            apply_skin_params(context)
        return {"FINISHED"}

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}


# ─────────────────────────────────────────────────────────────────────────────
# Viewport grab gizmos
# ─────────────────────────────────────────────────────────────────────────────

GIZMO_SPECS = [  # (prop, bone, axis, side offset, colour, value->distance scale, base)
    ("height", "head", (0, 0, 1), (0, 0, 0.16), (1.0, 0.82, 0.25), 1.0, 1.76),
    ("bust", "spine_03", (0, -1, 0), (0, -0.16, 0.0), (0.96, 0.45, 0.7), 0.25, 0.0),
    ("waist", "spine_01", (1, 0, 0), (0.2, 0, 0.05), (0.31, 0.82, 1.0), 0.2, 0.0),
    ("hips", "pelvis", (1, 0, 0), (0.24, 0, 0.0), (0.49, 0.9, 0.53), 0.2, 0.0),
    ("thigh_mass", "thigh_l", (1, 0, 0), (0.16, 0, -0.15), (1.0, 0.6, 0.24), 0.25, 0.0),
    ("muscularity", "upperarm_l", (0, 0, 1), (0.05, 0, 0.12), (1.0, 0.35, 0.43), 0.25, 0.0),
]


class QUALIA_GGT_body(bpy.types.GizmoGroup):
    bl_idname = "QUALIA_GGT_body"
    bl_label = "QUALIA Body Grab Gizmos"
    bl_space_type = "VIEW_3D"
    bl_region_type = "WINDOW"
    bl_options = {"3D", "PERSISTENT"}

    @classmethod
    def poll(cls, context):
        p = getattr(context.scene, "qualia", None)
        av = find_avatar("human", context) if p else None
        return bool(p and p.show_gizmos and av is not None and not av.get("qualia_mh"))

    def setup(self, context):
        self.items = []
        for prop, bone, axis, off, colour, scale, base in GIZMO_SPECS:
            gz = self.gizmos.new("GIZMO_GT_arrow_3d")
            gz.draw_style = "BOX" if prop != "height" else "NORMAL"
            gz.color = colour
            gz.alpha = 0.9
            gz.color_highlight = (1.0, 1.0, 1.0)
            gz.alpha_highlight = 1.0
            gz.scale_basis = 0.12
            gz.use_draw_modal = True

            def getter(prop=prop, scale=scale, base=base):
                return (getattr(bpy.context.scene.qualia, prop) - base) * scale

            def setter(value, prop=prop, scale=scale, base=base):
                p = bpy.context.scene.qualia
                rna = p.bl_rna.properties[prop]
                setattr(p, prop, max(rna.hard_min, min(rna.hard_max, value / scale + base)))

            gz.target_set_handler("offset", get=getter, set=setter)
            self.items.append((gz, bone, axis, off))

    def refresh(self, context):
        av = find_avatar("human", context)
        if av is None:
            return
        for gz, bone, axis, off in self.items:
            b = av.pose.bones.get(bname(av, bone))
            if b is None:
                continue
            origin = av.matrix_world @ (b.head + Vector(off))
            z = Vector(axis).normalized()
            x = z.orthogonal().normalized()
            y = z.cross(x)
            m = Matrix((x, y, z)).transposed().to_4x4()
            m.translation = origin
            gz.matrix_basis = m

    def draw_prepare(self, context):
        self.refresh(context)


# ─────────────────────────────────────────────────────────────────────────────
# N-panel
# ─────────────────────────────────────────────────────────────────────────────

class QUALIA_UL_wardrobe(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        row = layout.row(align=True)
        row.label(text=item.slot.replace("_", " "), icon="MOD_CLOTH")
        row.label(text=item.name)
        op = row.operator("qualia.wear_item", text="", icon="IMPORT")
        op.index = index
        op.all_items = False


class _Base:
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "QUALIA FORGE"


class QUALIA_PT_bridge(_Base, bpy.types.Panel):
    bl_label = "Bridge"
    bl_idname = "QUALIA_PT_bridge"

    def draw(self, context):
        p = _props(context)
        l = self.layout
        st = bridge_status()
        row = l.row(align=True)
        row.label(text=st, icon="LINKED" if st.startswith("connected") else "UNLINKED")
        if _client.get("obj") is None:
            row.operator("qualia.connect", text="Connect")
        else:
            row.operator("qualia.disconnect", text="Disconnect")
        col = l.column(align=True)
        col.prop(p, "bridge_host")
        col.prop(p, "bridge_port")
        l.prop(p, "auto_attach")


class QUALIA_PT_human(_Base, bpy.types.Panel):
    bl_label = "Engine A  -  Human Forge"
    bl_idname = "QUALIA_PT_human"

    def draw(self, context):
        p = _props(context)
        l = self.layout
        av = find_avatar("human", context)
        aaa = av is not None and av.get("qualia_mh")
        row = l.row(align=True)
        row.scale_y = 1.3
        row.operator("qualia.create_human", text="Rebuild Human" if av else "Spawn Human", icon="OUTLINER_OB_ARMATURE")
        if human_assets() is None:
            l.label(text="AAA asset pack missing: procedural body in use", icon="ERROR")
        else:
            l.prop(p, "use_aaa_human")
        box = l.box()
        box.label(text="Presets", icon="PRESET")
        grid = box.grid_flow(columns=2, align=True)
        for key, label in (("ATHLETIC_HERO", "Athletic Hero"), ("HEAVY_BODYBUILDER", "Heavy Bodybuilder"), ("SLENDER_RUNWAY", "Slender / Runway"),
                           ("CURVY_THICK", "Curvy / Thick"), ("PETITE_CHIBI", "Petite / Chibi"), ("CYBER_BRUTE", "Cyber-Brute")):
            grid.operator("qualia.body_preset", text=label).preset = key
        row = box.row(align=True)
        row.operator("qualia.save_character", icon="FILE_TICK")
        row.operator("qualia.load_character", icon="FILE_FOLDER")
        if not aaa:
            box = l.box()
            box.label(text="Live Body Morphs (Geometry Nodes)")
            col = box.column(align=True)
            for k in ("height", "muscularity", "body_fat", "bust", "bust_shape", "waist", "hips", "thigh_mass"):
                col.prop(p, k, slider=True)
            box.prop(p, "show_gizmos")
            row = box.row(align=True)
            row.prop(p, "sdf_skin")
            row.prop(p, "sdf_voxel", text="")
        else:
            row = l.row()
            row.scale_y = 1.5
            row.operator("qualia.sculpt", text="Sculpt: click & drag on the body", icon="SCULPTMODE_HLT")
            box = l.box()
            box.label(text=f"Identity  \u00b7  {av.get('qualia_height_m', 0):.2f} m", icon="USER")
            col = box.column(align=True)
            col.prop(p, "h_gender", slider=True)
            col.prop(p, "h_age", slider=True)
            col.prop(p, "height", text="Height (m)")
            col.prop(p, "h_proportions", slider=True)
            col.separator()
            col.label(text="Heritage")
            col.prop(p, "h_african", slider=True)
            col.prop(p, "h_asian", slider=True)
            col.prop(p, "h_caucasian", slider=True)
            box = l.box()
            box.label(text="Physique", icon="MOD_ARMATURE")
            col = box.column(align=True)
            col.prop(p, "h_muscle", slider=True)
            col.prop(p, "h_weight", slider=True)
            col.prop(p, "h_cup", slider=True)
            col.prop(p, "h_firmness", slider=True)
            box = l.box()
            row = box.row(align=True)
            row.prop(p, "morph_category", text="")
            row.prop(p, "symmetry", text="", icon="MOD_MIRROR")
            row.operator("qualia.reset_category", text="", icon="LOOP_BACK")
            box.prop(p, "morph_search", text="", icon="VIEWZOOM")
            row = box.row(align=True)
            row.operator("qualia.randomize_face", text="Randomize Face", icon="FILE_REFRESH")
            col = box.column(align=True)
            q = p.morph_search.strip().lower()
            shown = 0
            for it in p.morphs:
                if q:
                    if q not in it.label.lower() and q not in it.category.lower():
                        continue
                elif it.category != p.morph_category:
                    continue
                if p.symmetry and (it.key.startswith("r-") or "-r|" in it.key or it.key.endswith("-r") or "-right-" in it.key):
                    continue
                lab = it.label.replace("Left ", "").replace("left ", "") if p.symmetry else it.label
                col.prop(it, "value" if it.bipolar else "uvalue", text=lab, slider=True)
                shown += 1
                if shown >= 80:
                    col.label(text="... refine the search to see more")
                    break
        box = l.box()
        box.label(text="Amputee / Prosthetic Limbs")
        g = box.grid_flow(columns=2, align=True)
        for k in ("arm_l", "arm_r", "leg_l", "leg_r"):
            g.prop(p, k, text=k.replace("_l", " L").replace("_r", " R").title())


class QUALIA_PT_skin(_Base, bpy.types.Panel):
    bl_label = "Omni-State Skin Shader"
    bl_idname = "QUALIA_PT_skin"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        p = _props(context)
        col = self.layout.column(align=True)
        col.prop(p, "skin_auto")
        col.prop(p, "skin_tone")
        col.prop(p, "eye_color")
        col.prop(p, "lip_tint", slider=True)
        col.prop(p, "blush", slider=True)
        col.prop(p, "brow_density", slider=True)
        col.separator()
        for k in SKIN_STATES:
            col.prop(p, "skin_" + k, slider=True)


class QUALIA_PT_hair(_Base, bpy.types.Panel):
    bl_label = "4-Mode Spline Hair"
    bl_idname = "QUALIA_PT_hair"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        p = _props(context)
        l = self.layout
        l.operator("qualia.hair", icon="OUTLINER_OB_CURVES")
        l.prop(p, "hair_mode", text="")
        if p.hair_mode == "SALON":
            l.prop(p, "salon_style", expand=True)
        col = l.column(align=True)
        for k in ("hair_color", "hair_length", "hair_density", "hair_thickness", "hair_curl", "hair_frizz", "hair_gravity", "hair_seed"):
            col.prop(p, k)
        if p.hair_mode == "PHYSICS":
            col.prop(p, "hair_stiffness", slider=True)
            col.prop(p, "hair_damping", slider=True)
            l.label(text="Press Play: hair springs with head motion", icon="INFO")


class QUALIA_PT_wardrobe(_Base, bpy.types.Panel):
    bl_label = "9-Slot Trellis 3D Wardrobe"
    bl_idname = "QUALIA_PT_wardrobe"

    def draw(self, context):
        p = _props(context)
        l = self.layout
        l.template_list("QUALIA_UL_wardrobe", "", p, "wardrobe", p, "wardrobe_index", rows=4)
        row = l.row(align=True)
        op = row.operator("qualia.wear_item", text="Wear Newest Of Every Slot", icon="MOD_CLOTH")
        op.all_items = True
        row.operator("qualia.import_garment", text="", icon="FILEBROWSER")
        worn = wardrobe_state(find_avatar("human", context))
        if worn:
            col = l.column(align=True)
            for s in SLOTS:
                if s in worn:
                    col.label(text=f"{s.replace('_', ' ')}: {worn[s]}", icon="CHECKMARK")


class QUALIA_PT_creature(_Base, bpy.types.Panel):
    bl_label = "Engine B  -  Creature & Nightmare Forge"
    bl_idname = "QUALIA_PT_creature"

    def draw(self, context):
        p = _props(context)
        l = self.layout
        l.operator("qualia.build_creature", icon="ARMATURE_DATA")
        grid = l.grid_flow(columns=2, align=True)
        for key, label in (("QUADRUPED_STALKER", "Quadruped Stalker"), ("ARACHNID", "8-Leg Arachnid"), ("MULTI_ARMED_ASURA", "Multi-Armed Asura"),
                           ("CENTIPEDE", "Centipede"), ("NIGHTMARE_CHAIN", "Nightmare Chain"), ("FUSED_CHOIR", "Fused Choir")):
            grid.operator("qualia.creature_preset", text=label).preset = key
        col = l.column(align=True)
        col.prop(p, "body_type", text="")
        if p.body_type == "NIGHTMARE":
            col.prop(p, "chain_mode", expand=True)
            col.prop(p, "torso_count")
        for k in ("arm_count", "leg_count", "head_count", "tails", "wings", "creature_scale"):
            col.prop(p, k)
        l.prop(p, "creature_live")
        row = l.row(align=True)
        row.prop(p, "creature_sdf")
        row.prop(p, "creature_voxel", text="")
        av = find_avatar("creature", context)
        if av:
            l.label(text=f"{len(av.data.bones)} bones, all pre-weighted", icon="CHECKMARK")


class QUALIA_PT_anim(_Base, bpy.types.Panel):
    bl_label = "Engine C  -  Rig, Retarget & Export"
    bl_idname = "QUALIA_PT_anim"

    def draw(self, context):
        p = _props(context)
        l = self.layout
        l.prop(p, "anim_target", expand=True)
        l.operator("qualia.retarget", icon="ANIM")
        row = l.row(align=True)
        row.prop(p, "export_format", expand=True)
        l.operator("qualia.export", icon="EXPORT")


CLASSES = [QualiaMorph, QualiaWardrobeItem, QualiaProps, QUALIA_OT_sculpt, QUALIA_OT_randomize_face, QUALIA_OT_reset_category, QUALIA_OT_save_character, QUALIA_OT_load_character, QUALIA_OT_connect, QUALIA_OT_disconnect, QUALIA_OT_create_human, QUALIA_OT_body_preset, QUALIA_OT_creature_preset,
           QUALIA_OT_build_creature, QUALIA_OT_hair, QUALIA_OT_import_garment, QUALIA_OT_wear_item, QUALIA_OT_retarget, QUALIA_OT_export, QUALIA_GGT_body,
           QUALIA_UL_wardrobe, QUALIA_PT_bridge, QUALIA_PT_human, QUALIA_PT_skin, QUALIA_PT_hair, QUALIA_PT_wardrobe, QUALIA_PT_creature, QUALIA_PT_anim]


@bpy.app.handlers.persistent
def _on_load(_dummy):
    try:
        bridge_connect()
    except Exception as e:
        print("[QUALIA] bridge auto-connect skipped:", e)


def _first_connect():
    try:
        bridge_connect()
    except Exception as e:
        print("[QUALIA] bridge auto-connect skipped:", e)
    return None


def register():
    for c in CLASSES:
        bpy.utils.register_class(c)
    bpy.types.Scene.qualia = PointerProperty(type=QualiaProps)
    if _on_load not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(_on_load)
    if not bpy.app.background:
        bpy.app.timers.register(_first_connect, first_interval=1.0)


def unregister():
    bridge_disconnect()
    if bpy.app.timers.is_registered(_pump):
        bpy.app.timers.unregister(_pump)
    if _on_load in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_on_load)
    del bpy.types.Scene.qualia
    for c in reversed(CLASSES):
        bpy.utils.unregister_class(c)


if __name__ == "__main__":
    register()
