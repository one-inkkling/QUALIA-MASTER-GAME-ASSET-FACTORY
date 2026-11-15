#!/usr/bin/env python3
"""
Build blender_assets/qualia_human.npz from the CC0 MakeHuman asset set.

Only ASSETS are used (base mesh, morph targets, skeleton, skin weights, slider
definitions). All of them are released under CC0 1.0 by the MakeHuman project
(see blender_assets/LICENSE_ASSETS.txt). No MakeHuman program code is used: the
loader, morph engine and rig builder in qualia_twin_avatar_forge.py are QUALIA's own.

Usage:
    python tools/build_human_assets.py --targets path/to/targets.npz --data path/to/makehuman/data
    python tools/build_human_assets.py --download        # fetches everything (needs internet once)

Coordinate conversion: MakeHuman is Y-up, front +Z, decimetres.
Blender output is Z-up, front -Y, metres:  (x, y, z)_mh -> (x, -z, y) * 0.1
"""
from __future__ import annotations

import argparse
import io
import json
import os
import sys
import urllib.request
import zipfile
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "blender_assets" / "qualia_human.npz"
RAW = "https://raw.githubusercontent.com/makehumancommunity/makehuman/master/makehuman/data/"
DATA_FILES = ["3dobjs/base.obj", "rigs/default.mhskel", "rigs/default_weights.mhw", "modifiers/modeling_modifiers.json", "modifiers/measurement_modifiers.json"]
# target groups we ship (genitals are left out on purpose)
KEEP = ("macrodetails", "breast", "armslegs", "expression", "eyes", "asym", "ears", "mouth", "nose", "measure", "head", "bodyshapes",
        "torso", "cheek", "neck", "chin", "hip", "forehead", "stomach", "eyebrows", "pelvis", "buttocks")
# mesh parts kept in the final avatar
PARTS = {"body": "body", "helper-l-eye": "eyes", "helper-r-eye": "eyes", "helper-upper-teeth": "teeth", "helper-lower-teeth": "teeth",
         "helper-tongue": "teeth", "helper-l-eyelashes-1": "lashes", "helper-l-eyelashes-2": "lashes", "helper-r-eyelashes-1": "lashes",
         "helper-r-eyelashes-2": "lashes", "helper-hair": "scalp"}
PART_IDS = ["body", "eyes", "teeth", "lashes", "scalp"]
DELTA_SCALE = 1e-4  # int16 target unit -> metres (1/1000 dm * 0.1 m/dm)


def fetch(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=120) as r:
        return r.read()


def read_obj(text: str):
    co, uv, faces, fuv, fgroup = [], [], [], [], []
    group = ""
    for line in text.splitlines():
        if line.startswith("v "):
            co.append([float(t) for t in line.split()[1:4]])
        elif line.startswith("vt "):
            uv.append([float(t) for t in line.split()[1:3]])
        elif line.startswith("g "):
            group = line.split(maxsplit=1)[1].strip()
        elif line.startswith("f "):
            vs, ts = [], []
            for tok in line.split()[1:]:
                p = tok.split("/")
                vs.append(int(p[0]) - 1)
                ts.append(int(p[1]) - 1 if len(p) > 1 and p[1] else -1)
            faces.append(vs)
            fuv.append(ts)
            fgroup.append(group)
    return np.array(co, np.float64), np.array(uv, np.float32), faces, fuv, fgroup


def to_blender(a: np.ndarray) -> np.ndarray:
    return np.stack([a[:, 0], -a[:, 2], a[:, 1]], axis=1)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--targets", help="MakeHuman targets.npz (from the makehuman 1.3.x wheel)")
    ap.add_argument("--data", help="folder containing 3dobjs/, rigs/, modifiers/")
    ap.add_argument("--download", action="store_true")
    a = ap.parse_args()

    files: dict[str, bytes] = {}
    if a.download:
        for f in DATA_FILES:
            print("download", f)
            files[f] = fetch(RAW + f)
        print("download makehuman wheel (targets)")
        import subprocess
        tmp = ROOT / ".mh_wheel"
        tmp.mkdir(exist_ok=True)
        subprocess.check_call([sys.executable, "-m", "pip", "download", "makehuman==1.3.2", "--no-deps", "-d", str(tmp)])
        whl = next(tmp.glob("makehuman-*.whl"))
        targets_bytes = zipfile.ZipFile(whl).read("makehuman/data/targets.npz")
    else:
        for f in DATA_FILES:
            files[f] = (Path(a.data) / f).read_bytes()
        targets_bytes = Path(a.targets).read_bytes()

    co, uv, faces, fuv, fgroup = read_obj(files["3dobjs/base.obj"].decode("utf-8"))
    print(f"base mesh: {len(co)} verts, {len(faces)} faces, {len(uv)} uvs")
    # joint groups (cube markers) are not faces we keep, but the skeleton uses vertex lists from the .mhskel
    keep_faces = [i for i, g in enumerate(fgroup) if g in PARTS]
    used = sorted({v for i in keep_faces for v in faces[i]})
    remap = -np.ones(len(co), np.int64)
    remap[used] = np.arange(len(used))
    loop_start, loops, loop_uv, face_part = [], [], [], []
    for i in keep_faces:
        loop_start.append(len(loops))
        loops.extend(int(remap[v]) for v in faces[i])
        loop_uv.extend(fuv[i])
        face_part.append(PART_IDS.index(PARTS[fgroup[i]]))
    loop_uv_arr = np.array([uv[t] if t >= 0 else (0.0, 0.0) for t in loop_uv], np.float32)
    co_b = (to_blender(co) * 0.1).astype(np.float32)

    # morph targets (sparse int16 deltas over the FULL vertex array so joints move too)
    z = np.load(io.BytesIO(targets_bytes), allow_pickle=False)
    names = sorted({k[len("targets/"):].rsplit(".", 1)[0] for k in z.files if k.endswith(".index")})
    names = [n for n in names if n.split("/")[0] in KEEP]
    t_off, t_idx, t_vec = [0], [], []
    for n in names:
        idx = z[f"targets/{n}.index"].astype(np.uint32)
        vec = z[f"targets/{n}.vector"].astype(np.int16)
        if len(idx):
            vec = np.stack([vec[:, 0], -vec[:, 2], vec[:, 1]], axis=1).astype(np.int16)
        t_idx.append(idx)
        t_vec.append(vec.reshape(-1, 3))
        t_off.append(t_off[-1] + len(idx))
    print(f"targets: {len(names)} kept, {t_off[-1]} sparse deltas")

    skel = json.loads(files["rigs/default.mhskel"])
    weights = json.loads(files["rigs/default_weights.mhw"])
    bone_names = list(skel["bones"].keys())
    w_bone, w_vert, w_val = [], [], []
    for b, pairs in weights["weights"].items():
        if b not in bone_names:
            continue
        for v, w in pairs:
            if remap[v] >= 0:
                w_bone.append(bone_names.index(b))
                w_vert.append(int(remap[v]))
                w_val.append(float(w))
    meta = {
        "version": 1,
        "source": "MakeHuman 1.x assets (CC0 1.0)",
        "parts": PART_IDS,
        "delta_scale": DELTA_SCALE,
        "targets": names,
        "skeleton": {"bones": skel["bones"], "joints": skel["joints"], "planes": skel["planes"]},
        "modifiers": json.loads(files["modifiers/modeling_modifiers.json"]),
        "measurements": json.loads(files["modifiers/measurement_modifiers.json"]),
        "bone_names": bone_names,
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(
        OUT,
        meta=np.frombuffer(json.dumps(meta).encode("utf-8"), np.uint8),
        co=co_b, used=np.array(used, np.uint32),
        loop_start=np.array(loop_start, np.uint32), loops=np.array(loops, np.uint32), loop_uv=loop_uv_arr, face_part=np.array(face_part, np.uint8),
        t_off=np.array(t_off, np.uint64), t_idx=np.concatenate(t_idx), t_vec=np.concatenate(t_vec),
        w_bone=np.array(w_bone, np.uint16), w_vert=np.array(w_vert, np.uint32), w_val=np.array(w_val, np.float32),
    )
    print(f"wrote {OUT} ({OUT.stat().st_size / 1e6:.1f} MB)")


if __name__ == "__main__":
    main()
