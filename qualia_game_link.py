"""QUALIA Game Link: studio assets straight into a running game (Unreal Engine 5, Unity, Godot 4) + a factory MCP
endpoint for VS Code / any MCP client.

How it works (zero setup in the game):
    1. Link a project once (studio Game Link panel, or POST /api/v1/game/link {"path": ...}, or auto-detect).
       The bridge writes a tiny live-link script into the project:
         Unreal  Content/Python/init_unreal.py   (runs when the editor starts; Python + Editor Scripting plugins enabled)
         Unity   Assets/Editor/QualiaLiveLink.cs + Assets/QualiaLive/QualiaSlot.cs (+ glTFast package for .glb)
         Godot   addons/qualia_live/ (plugin + autoload, loads .glb at runtime with GLTFDocument)
    2. Every forged / pushed asset is copied into the project and announced on /api/v1/game/poll.
    3. The live-link script imports it and swaps it onto the matching slot - also while the game is playing
       (UE: actors tagged QualiaSlot_<slot> or the player pawn; Unity: QualiaSlot components; Godot: group qualia_<slot>).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Optional

try:
    from fastapi import Body, HTTPException, Request
    from fastapi.responses import JSONResponse, Response
except ImportError:  # pragma: no cover
    Body = HTTPException = Request = JSONResponse = Response = None  # type: ignore

ENGINES = ("unreal", "unity", "godot")
_LOCK = threading.Lock()

# ─────────────────────────────────────────────────────────────────────────────
# Engine-side scripts (written into the linked project)
# ─────────────────────────────────────────────────────────────────────────────

UE_INIT = r'''# QUALIA live link (written by the QUALIA studio; safe to delete).
# Polls the studio bridge, imports new assets into /Game/Qualia/<slot>/ and swaps them in live:
#   - every actor tagged  QualiaSlot_<slot>  (editor level AND the running Play-In-Editor world)
#   - otherwise, during Play, the newest garment is attached to the player pawn's mesh
import json, os, threading, time, urllib.request, queue
import unreal

BRIDGE = os.environ.get("QUALIA_BRIDGE", "__BRIDGE__")
PROJECT_ID = "__PROJECT_ID__"
ATTACH_YAW = __ATTACH_YAW__          # turn garments to face the pawn's forward axis (UE5 Manny: -90)
ATTACH_TO_PAWN = True

_inbox = queue.Queue()
_state = {"since": 0, "busy": False, "next": 0.0}
_STATE_FILE = os.path.join(unreal.Paths.project_saved_dir(), "qualia_live_since.txt")
try:
    _state["since"] = int(open(_STATE_FILE).read().strip() or 0)
except Exception:
    pass


def _fetch():
    try:
        url = f"{BRIDGE}/api/v1/game/poll?project={PROJECT_ID}&since={_state['since']}"
        with urllib.request.urlopen(url, timeout=2) as r:
            _inbox.put(json.loads(r.read().decode("utf-8")))
    except Exception:
        pass
    finally:
        _state["busy"] = False


def _import(push):
    task = unreal.AssetImportTask()
    task.filename = push["file"]
    task.destination_path = "/Game/Qualia/" + push["slot"]
    task.destination_name = push["name"]
    task.automated = True
    task.replace_existing = True
    task.save = True
    unreal.AssetToolsHelpers.get_asset_tools().import_asset_tasks([task])
    meshes = []
    for p in list(task.imported_object_paths or []):
        a = unreal.EditorAssetLibrary.load_asset(p)
        if isinstance(a, (unreal.StaticMesh, unreal.SkeletalMesh)):
            meshes.append(a)
    if not meshes:  # Interchange may put the mesh in a sub-folder
        for p in unreal.EditorAssetLibrary.list_assets("/Game/Qualia/" + push["slot"], recursive=True):
            if push["name"].lower() in p.lower():
                a = unreal.EditorAssetLibrary.load_asset(p)
                if isinstance(a, (unreal.StaticMesh, unreal.SkeletalMesh)):
                    meshes.append(a)
    return meshes


def _swap_in_world(world, slot, mesh, spawn_on_pawn):
    if world is None:
        return 0
    n = 0
    for actor in unreal.GameplayStatics.get_all_actors_with_tag(world, "QualiaSlot_" + slot):
        if isinstance(mesh, unreal.StaticMesh):
            for c in actor.get_components_by_class(unreal.StaticMeshComponent):
                c.set_static_mesh(mesh)
                n += 1
        else:
            for c in actor.get_components_by_class(unreal.SkeletalMeshComponent):
                c.set_skeletal_mesh_asset(mesh) if hasattr(c, "set_skeletal_mesh_asset") else c.set_skeletal_mesh(mesh)
                n += 1
    if n == 0 and spawn_on_pawn and ATTACH_TO_PAWN and isinstance(mesh, unreal.StaticMesh):
        pawn = unreal.GameplayStatics.get_player_pawn(world, 0)
        if pawn is not None:
            tag = "QualiaLive_" + slot
            for c in pawn.get_components_by_class(unreal.StaticMeshComponent):
                if tag in [str(t) for t in c.component_tags]:
                    c.destroy_component(c)
            parent = pawn.get_component_by_class(unreal.SkeletalMeshComponent) or pawn.get_root_component()
            comp = pawn.add_component_by_class(unreal.StaticMeshComponent, True, unreal.Transform(), False)
            comp.set_static_mesh(mesh)
            comp.set_collision_enabled(unreal.CollisionEnabled.NO_COLLISION)
            comp.component_tags = [tag]
            comp.attach_to_component(parent, "", unreal.AttachmentRule.SNAP_TO_TARGET, unreal.AttachmentRule.SNAP_TO_TARGET,
                                     unreal.AttachmentRule.KEEP_WORLD, False)
            comp.set_relative_rotation(unreal.Rotator(0.0, 0.0, ATTACH_YAW), False, False)
            n += 1
    return n


def _handle(push):
    meshes = _import(push)
    if not meshes:
        unreal.log_warning(f"QUALIA live: imported {push['name']} but found no mesh")
        return
    mesh = meshes[0]
    sub = unreal.get_editor_subsystem(unreal.UnrealEditorSubsystem)
    n = _swap_in_world(sub.get_editor_world(), push["slot"], mesh, False)
    n += _swap_in_world(sub.get_game_world(), push["slot"], mesh, True)
    unreal.log(f"QUALIA live: {push['name']} -> {push['slot']} ({n} live swap(s))")


def _tick(delta):
    while not _inbox.empty():
        data = _inbox.get()
        for push in data.get("pushes", []):
            _state["since"] = max(_state["since"], int(push["seq"]))
            try:
                _handle(push)
            except Exception as e:
                unreal.log_warning(f"QUALIA live: {push.get('name')}: {e}")
        try:
            with open(_STATE_FILE, "w") as f:
                f.write(str(_state["since"]))
        except Exception:
            pass
    now = time.time()
    if not _state["busy"] and now >= _state["next"]:
        _state["busy"] = True
        _state["next"] = now + 1.0
        threading.Thread(target=_fetch, daemon=True).start()


if "_qualia_tick_handle" not in globals():
    _qualia_tick_handle = unreal.register_slate_post_tick_callback(_tick)
    unreal.log("QUALIA live link: listening to " + BRIDGE)
'''

UNITY_EDITOR = r'''// QUALIA live link (written by the QUALIA studio; safe to delete).
// Polls the studio bridge; new assets are imported from Assets/Qualia/<slot>/ and swapped onto every QualiaSlot
// component with the same slot name - in Edit mode and while playing.
#if UNITY_EDITOR
#pragma warning disable 0649
using System;
using System.Collections.Concurrent;
using System.Net.Http;
using System.Threading.Tasks;
using UnityEditor;
using UnityEngine;

[InitializeOnLoad]
public static class QualiaLiveLink
{
    const string Bridge = "__BRIDGE__";
    const string ProjectId = "__PROJECT_ID__";
    static readonly HttpClient Http = new HttpClient { Timeout = TimeSpan.FromSeconds(2) };
    static readonly ConcurrentQueue<string> Inbox = new ConcurrentQueue<string>();
    static double next;
    static volatile bool busy;

    [Serializable] class Push { public int seq; public string slot; public string name; public string project_path; }
    [Serializable] class PollResult { public Push[] pushes; }

    static QualiaLiveLink()
    {
        EditorApplication.update += Tick;
    }

    static int Since
    {
        get { return EditorPrefs.GetInt("QualiaLiveSince_" + ProjectId, 0); }
        set { EditorPrefs.SetInt("QualiaLiveSince_" + ProjectId, value); }
    }

    static void Tick()
    {
        string json;
        while (Inbox.TryDequeue(out json)) Handle(json);
        if (busy || EditorApplication.timeSinceStartup < next) return;
        next = EditorApplication.timeSinceStartup + 1.0;
        busy = true;
        string url = Bridge + "/api/v1/game/poll?project=" + ProjectId + "&since=" + Since;
        Task.Run(async () =>
        {
            try { Inbox.Enqueue(await Http.GetStringAsync(url)); }
            catch (Exception) { }
            finally { busy = false; }
        });
    }

    static void Handle(string json)
    {
        PollResult res;
        try { res = JsonUtility.FromJson<PollResult>(json); } catch (Exception) { return; }
        if (res == null || res.pushes == null) return;
        foreach (var p in res.pushes)
        {
            Since = Math.Max(Since, p.seq);
            AssetDatabase.ImportAsset(p.project_path, ImportAssetOptions.ForceUpdate | ImportAssetOptions.ForceSynchronousImport);
            var prefab = AssetDatabase.LoadAssetAtPath<GameObject>(p.project_path);
            if (prefab == null)
            {
                Debug.LogWarning("QUALIA live: " + p.project_path + " imported but no model found (is the glTFast package installed?)");
                continue;
            }
            int n = 0;
            foreach (var s in UnityEngine.Object.FindObjectsByType<QualiaSlot>(FindObjectsInactive.Include, FindObjectsSortMode.None))
            {
                if (string.Equals(s.slot, p.slot, StringComparison.OrdinalIgnoreCase)) { s.Swap(prefab); n++; }
            }
            Debug.Log("QUALIA live: " + p.name + " -> " + p.slot + " (" + n + " slot(s))");
        }
    }
}
#endif
'''

UNITY_SLOT = r'''// QUALIA live slot: put this on a child of your character (e.g. under the hips / root bone) and set the slot name
// (Outer_Top, Mid_Top, Footwear, Artifacts_Jewelry, ...). The newest asset for that slot appears here live.
using UnityEngine;

public class QualiaSlot : MonoBehaviour
{
    public string slot = "Outer_Top";
    public Vector3 rotationOffset = Vector3.zero;
    GameObject current;

    public void Swap(GameObject prefab)
    {
        if (current != null)
        {
            if (Application.isPlaying) Destroy(current); else DestroyImmediate(current);
        }
        for (int i = transform.childCount - 1; i >= 0; i--)
        {
            var c = transform.GetChild(i).gameObject;
            if (c.name.StartsWith("QUALIA_")) { if (Application.isPlaying) Destroy(c); else DestroyImmediate(c); }
        }
        current = Instantiate(prefab, transform);
        current.name = "QUALIA_" + prefab.name;
        current.transform.localPosition = Vector3.zero;
        current.transform.localRotation = Quaternion.Euler(rotationOffset);
        current.transform.localScale = Vector3.one;
#if UNITY_EDITOR
        if (!Application.isPlaying) UnityEditor.EditorUtility.SetDirty(gameObject);
#endif
    }
}
'''

GODOT_CFG = '''[plugin]

name="QUALIA Live Link"
description="Live garments, weapons and props from the QUALIA studio"
author="QUALIA"
version="1.0"
script="plugin.gd"
'''

GODOT_PLUGIN = '''@tool
extends EditorPlugin

func _enable_plugin() -> void:
	add_autoload_singleton("QualiaLive", "res://addons/qualia_live/qualia_live.gd")

func _disable_plugin() -> void:
	remove_autoload_singleton("QualiaLive")
'''

GODOT_RUNTIME = '''# QUALIA live link (written by the QUALIA studio; safe to delete).
# Add a node to the group  qualia_<slot>  (e.g. qualia_Outer_Top) under your character: the newest studio asset for
# that slot is loaded at runtime (GLTFDocument, no import step) and swapped in - while the game runs.
extends Node

const BRIDGE := "__BRIDGE__"
const PROJECT_ID := "__PROJECT_ID__"
var since := 0
var http: HTTPRequest
var busy := false

func _ready() -> void:
	http = HTTPRequest.new()
	http.timeout = 2.0
	add_child(http)
	http.request_completed.connect(_on_done)
	var t := Timer.new()
	t.wait_time = 1.0
	t.autostart = true
	t.timeout.connect(_poll)
	add_child(t)

func _poll() -> void:
	if busy:
		return
	busy = true
	if http.request("%s/api/v1/game/poll?project=%s&since=%d" % [BRIDGE, PROJECT_ID, since]) != OK:
		busy = false

func _on_done(result: int, code: int, _headers: PackedStringArray, body: PackedByteArray) -> void:
	busy = false
	if result != HTTPRequest.RESULT_SUCCESS or code != 200:
		return
	var data = JSON.parse_string(body.get_string_from_utf8())
	if typeof(data) != TYPE_DICTIONARY:
		return
	for push in data.get("pushes", []):
		since = max(since, int(push["seq"]))
		_apply(push)

func _apply(push: Dictionary) -> void:
	var doc := GLTFDocument.new()
	var state := GLTFState.new()
	if doc.append_from_file(String(push["file"]), state) != OK:
		push_warning("QUALIA live: could not read " + String(push["file"]))
		return
	var scene: Node = doc.generate_scene(state)
	var n := 0
	for holder in get_tree().get_nodes_in_group("qualia_" + String(push["slot"])):
		for c in holder.get_children():
			if String(c.name).begins_with("QUALIA_"):
				c.queue_free()
		var inst: Node = scene.duplicate()
		inst.name = "QUALIA_" + String(push["name"])
		holder.add_child(inst)
		n += 1
	scene.free()
	print("QUALIA live: %s -> %s (%d slot(s))" % [push["name"], push["slot"], n])
'''

# ─────────────────────────────────────────────────────────────────────────────
# Registry
# ─────────────────────────────────────────────────────────────────────────────


class GameLink:
    def __init__(self, B: Any) -> None:
        self.B = B
        self.file = Path(B.DATA) / "game_link.json"
        self.state: dict[str, Any] = {"projects": [], "seq": 0, "pushes": []}
        if self.file.exists():
            try:
                self.state.update(json.loads(self.file.read_text(encoding="utf-8")))
            except Exception:
                pass

    @property
    def bridge_url(self) -> str:
        port = int(self.B.CFG.get("port") or 8717)
        return f"http://127.0.0.1:{port}"

    def save(self) -> None:
        self.file.write_text(json.dumps(self.state, indent=1), encoding="utf-8")

    # ── detection ──
    @staticmethod
    def engine_of(path: Path) -> Optional[tuple[str, Path]]:
        """(engine, project root) for a project folder or project file."""
        p = Path(path)
        if p.is_file():
            if p.suffix.lower() == ".uproject":
                return "unreal", p.parent
            if p.name == "project.godot":
                return "godot", p.parent
            p = p.parent
        if not p.is_dir():
            return None
        if any(p.glob("*.uproject")):
            return "unreal", p
        if (p / "project.godot").exists():
            return "godot", p
        if (p / "ProjectSettings" / "ProjectVersion.txt").exists() and (p / "Assets").is_dir():
            return "unity", p
        return None

    def search_roots(self) -> list[Path]:
        home = Path.home()
        roots = [home / "Documents" / "Unreal Projects", home / "Documents", home / "Desktop", home / "Projects", home / "source" / "repos",
                 home / "Unity Projects", home / "Godot", home]
        for extra in self.B.CFG.get("game_search_roots") or []:
            roots.insert(0, Path(extra))
        if os.name == "nt":
            for d in "DEFGH":
                for sub in ("", "Unreal Projects", "Projects", "Games", "GameDev", "UnityProjects", "Godot"):
                    roots.append(Path(f"{d}:/") / sub)
        seen, out = set(), []
        for r in roots:
            try:
                rr = r.resolve()
            except OSError:
                continue
            if rr not in seen and rr.is_dir():
                seen.add(rr)
                out.append(rr)
        return out

    def detect(self, extra: Optional[str] = None, max_depth: int = 3, budget_s: float = 8.0) -> list[dict[str, Any]]:
        t0 = time.time()
        found: dict[str, dict[str, Any]] = {}
        roots = ([Path(extra)] if extra else []) + self.search_roots()
        skip = {"node_modules", ".git", "Library", "Intermediate", "Binaries", "DerivedDataCache", "Saved", ".godot", "Temp", "AppData", "$Recycle.Bin", "Windows", "Program Files", "Program Files (x86)"}

        def walk(d: Path, depth: int) -> None:
            if time.time() - t0 > budget_s or depth > max_depth:
                return
            hit = self.engine_of(d)
            if hit:
                eng, root = hit
                found[str(root)] = {"engine": eng, "path": str(root), "name": root.name}
                return
            try:
                kids = [k for k in d.iterdir() if k.is_dir() and k.name not in skip and not k.name.startswith(".")]
            except (OSError, PermissionError):
                return
            for k in kids[:400]:
                walk(k, depth + 1)

        for r in roots:
            walk(r, 0)
        linked = {p["path"] for p in self.state["projects"]}
        out = sorted(found.values(), key=lambda x: (x["engine"], x["name"].lower()))
        for o in out:
            o["linked"] = o["path"] in linked
        return out

    # ── linking ──
    def link(self, path: str, auto_push: bool = True, attach_yaw: float = -90.0) -> dict[str, Any]:
        hit = self.engine_of(Path(path))
        if not hit:
            raise ValueError(f"no Unreal (.uproject), Unity (Assets + ProjectSettings) or Godot (project.godot) project at {path}")
        eng, root = hit
        with _LOCK:
            proj = next((p for p in self.state["projects"] if p["path"] == str(root)), None)
            if proj is None:
                proj = {"id": uuid.uuid4().hex[:10], "engine": eng, "path": str(root), "name": root.name}
                self.state["projects"].append(proj)
            proj.update({"auto_push": bool(auto_push), "linked_at": time.time()})
            notes = getattr(self, f"_install_{eng}")(root, proj, attach_yaw)
            proj["notes"] = notes
            self.save()
        return proj

    def unlink(self, pid: str) -> bool:
        with _LOCK:
            n = len(self.state["projects"])
            self.state["projects"] = [p for p in self.state["projects"] if p["id"] != pid]
            self.save()
            return len(self.state["projects"]) < n

    def _fill(self, text: str, proj: dict[str, Any], **kw: Any) -> str:
        text = text.replace("__BRIDGE__", self.bridge_url).replace("__PROJECT_ID__", proj["id"])
        for k, v in kw.items():
            text = text.replace(f"__{k.upper()}__", str(v))
        return text

    @staticmethod
    def _write(path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def _install_unreal(self, root: Path, proj: dict[str, Any], attach_yaw: float) -> list[str]:
        notes = []
        init = root / "Content" / "Python" / "init_unreal.py"
        body = self._fill(UE_INIT, proj, attach_yaw=float(attach_yaw))
        if init.exists() and "QUALIA live link" not in init.read_text(encoding="utf-8", errors="ignore"):
            # the project already has its own init_unreal.py: add ours as a module and import it from there
            self._write(root / "Content" / "Python" / "qualia_live_link.py", body)
            txt = init.read_text(encoding="utf-8", errors="ignore")
            if "import qualia_live_link" not in txt:
                init.write_text(txt.rstrip() + "\n\nimport qualia_live_link  # QUALIA live link\n", encoding="utf-8")
            notes.append("added qualia_live_link.py next to your existing init_unreal.py")
        else:
            self._write(init, body)
            notes.append("wrote Content/Python/init_unreal.py")
        up = next(iter(sorted(root.glob("*.uproject"))))
        try:
            data = json.loads(up.read_text(encoding="utf-8"))
            plugins = data.setdefault("Plugins", [])
            changed = False
            for name in ("PythonScriptPlugin", "EditorScriptingUtilities"):
                ent = next((p for p in plugins if p.get("Name") == name), None)
                if ent is None:
                    plugins.append({"Name": name, "Enabled": True})
                    changed = True
                elif not ent.get("Enabled", False):
                    ent["Enabled"] = True
                    changed = True
            if changed:
                bak = up.with_suffix(".uproject.qualia_bak")
                if not bak.exists():
                    shutil.copyfile(up, bak)
                up.write_text(json.dumps(data, indent="\t"), encoding="utf-8")
                notes.append("enabled the Python Editor Script + Editor Scripting Utilities plugins (backup: .uproject.qualia_bak)")
        except Exception as e:
            notes.append(f"could not update {up.name} ({e}); enable the Python Editor Script plugin by hand")
        (root / "QualiaDrop").mkdir(exist_ok=True)
        notes.append("restart the Unreal editor once; after that assets appear live (tag actors QualiaSlot_<slot> to choose where)")
        return notes

    def _install_unity(self, root: Path, proj: dict[str, Any], attach_yaw: float) -> list[str]:
        self._write(root / "Assets" / "Editor" / "QualiaLiveLink.cs", self._fill(UNITY_EDITOR, proj))
        self._write(root / "Assets" / "QualiaLive" / "QualiaSlot.cs", UNITY_SLOT)
        notes = ["wrote Assets/Editor/QualiaLiveLink.cs and Assets/QualiaLive/QualiaSlot.cs"]
        man = root / "Packages" / "manifest.json"
        try:
            data = json.loads(man.read_text(encoding="utf-8"))
            deps = data.setdefault("dependencies", {})
            if not any(k in deps for k in ("com.unity.cloud.gltfast", "com.atteneder.gltfast")):
                bak = man.with_suffix(".json.qualia_bak")
                if not bak.exists():
                    shutil.copyfile(man, bak)
                deps["com.unity.cloud.gltfast"] = "6.10.1"
                man.write_text(json.dumps(data, indent=2), encoding="utf-8")
                notes.append("added the glTFast package (Unity's own .glb importer) to Packages/manifest.json")
        except Exception as e:
            notes.append(f"could not update Packages/manifest.json ({e}); add com.unity.cloud.gltfast in the Package Manager")
        notes.append("add a QualiaSlot component under your character and set its slot name")
        return notes

    def _install_godot(self, root: Path, proj: dict[str, Any], attach_yaw: float) -> list[str]:
        d = root / "addons" / "qualia_live"
        self._write(d / "plugin.cfg", GODOT_CFG)
        self._write(d / "plugin.gd", GODOT_PLUGIN)
        self._write(d / "qualia_live.gd", self._fill(GODOT_RUNTIME, proj))
        notes = ["wrote addons/qualia_live/"]
        pg = root / "project.godot"
        try:
            txt = pg.read_text(encoding="utf-8")
            new = txt
            entry = '"res://addons/qualia_live/plugin.cfg"'
            if "[editor_plugins]" in new:
                m = re.search(r"(\[editor_plugins\][^\[]*?enabled=PackedStringArray\()([^)]*)(\))", new, re.S)
                if m and entry not in m.group(2):
                    inner = (m.group(2).strip() + ", " if m.group(2).strip() else "") + entry
                    new = new[:m.start(2)] + inner + new[m.end(2):]
                elif not m:
                    new = new.replace("[editor_plugins]", f"[editor_plugins]\n\nenabled=PackedStringArray({entry})", 1)
            else:
                new = new.rstrip() + f"\n\n[editor_plugins]\n\nenabled=PackedStringArray({entry})\n"
            if "[autoload]" in new:
                if "QualiaLive=" not in new:
                    new = new.replace("[autoload]", '[autoload]\n\nQualiaLive="*res://addons/qualia_live/qualia_live.gd"', 1)
            else:
                new = new.rstrip() + '\n\n[autoload]\n\nQualiaLive="*res://addons/qualia_live/qualia_live.gd"\n'
            if new != txt:
                bak = pg.with_suffix(".godot.qualia_bak")
                if not bak.exists():
                    shutil.copyfile(pg, bak)
                pg.write_text(new, encoding="utf-8")
                notes.append("enabled the plugin and the QualiaLive autoload in project.godot")
        except Exception as e:
            notes.append(f"could not update project.godot ({e}); enable the plugin in Project Settings > Plugins")
        notes.append("add a node to the group qualia_<slot> (e.g. qualia_Outer_Top) under your character")
        return notes

    # ── pushes ──
    def resolve_asset(self, asset: str) -> Path:
        s = str(asset)
        if s.startswith("/assets/"):
            p = Path(self.B.ASSETS) / s[len("/assets/"):]
        else:
            p = Path(s)
        p = p.resolve()
        if not p.exists() or p.suffix.lower() not in (".glb", ".gltf", ".fbx", ".obj"):
            raise ValueError(f"not a model file: {asset}")
        return p

    def push(self, asset: str, slot: str = "Outer_Top", project_ids: Optional[list[str]] = None, name: str = "") -> list[dict[str, Any]]:
        src = self.resolve_asset(asset)
        name = re.sub(r"[^A-Za-z0-9_]+", "_", name or src.stem)[:60].strip("_") or "qualia_asset"
        slot = re.sub(r"[^A-Za-z0-9_]+", "_", slot or "Outer_Top")
        out = []
        with _LOCK:
            targets = [p for p in self.state["projects"] if (project_ids is None or p["id"] in project_ids)]
            for proj in targets:
                root = Path(proj["path"])
                eng = proj["engine"]
                if eng == "unreal":
                    dst = root / "QualiaDrop" / slot / f"{name}{src.suffix.lower()}"
                    rel = f"/Game/Qualia/{slot}/{name}"
                elif eng == "unity":
                    dst = root / "Assets" / "Qualia" / slot / f"{name}{src.suffix.lower()}"
                    rel = dst.relative_to(root).as_posix()
                else:
                    dst = root / "qualia" / slot / f"{name}{src.suffix.lower()}"
                    rel = "res://" + dst.relative_to(root).as_posix()
                try:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(src, dst)
                except OSError as e:
                    out.append({"project": proj["id"], "ok": False, "error": str(e)})
                    continue
                self.state["seq"] = int(self.state.get("seq", 0)) + 1
                ev = {"seq": self.state["seq"], "project": proj["id"], "engine": eng, "slot": slot, "name": name, "file": str(dst),
                      "project_path": rel, "source": str(src), "at": time.time()}
                self.state["pushes"] = (self.state.get("pushes", []) + [ev])[-300:]
                out.append({"ok": True, **ev})
            self.save()
        for ev in out:
            if ev.get("ok"):
                self.B.HUB.event({"type": "game_push", **ev})
        return out

    def poll(self, project: str, since: int) -> dict[str, Any]:
        pushes = [p for p in self.state.get("pushes", []) if p["project"] == project and int(p["seq"]) > int(since)]
        proj = next((p for p in self.state["projects"] if p["id"] == project), None)
        if proj is not None:
            proj["last_seen"] = time.time()
        return {"pushes": pushes, "seq": self.state.get("seq", 0), "linked": proj is not None}

    def status(self) -> dict[str, Any]:
        now = time.time()
        projs = []
        for p in self.state["projects"]:
            q = dict(p)
            q["online"] = bool(p.get("last_seen") and now - p["last_seen"] < 6)
            projs.append(q)
        return {"projects": projs, "seq": self.state.get("seq", 0), "recent": self.state.get("pushes", [])[-20:], "bridge": self.bridge_url}


# ─────────────────────────────────────────────────────────────────────────────
# Factory MCP (JSON-RPC 2.0 over HTTP) for VS Code agent mode / any MCP client
# ─────────────────────────────────────────────────────────────────────────────

MCP_PROTOCOL = "2025-06-18"


def _tool(name: str, desc: str, props: dict[str, Any], req: list[str]) -> dict[str, Any]:
    return {"name": name, "description": desc, "inputSchema": {"type": "object", "properties": props, "required": req}}


MCP_TOOLS = [
    _tool("factory_status", "QUALIA factory status: ComfyUI, Blender, linked game projects, wardrobe counts.", {}, []),
    _tool("forge_outfit", "Turn outfit photo(s) (dressed figure, mannequin or turnaround sheet; local file paths) into wearable 3D garment "
          "pieces with real cut-outs, a thin shell, a closed ZBrush copy and a game LOD. Returns a job id.",
          {"photos": {"type": "array", "items": {"type": "string"}}, "name": {"type": "string"}, "mode": {"type": "string", "enum": ["worn", "isolated"]},
           "quality": {"type": "string", "enum": ["draft", "high", "ultra"]}, "seeds": {"type": "integer"}, "thickness_mm": {"type": "number"},
           "game_faces": {"type": "integer"}, "retopo": {"type": "boolean"}, "model": {"type": "string", "description": "optional existing .glb/.obj to fix instead of running Trellis"}},
          ["photos"]),
    _tool("forge_weapon", "Turn weapon / prop photo(s) (face-on, optional edge-on) into a real-size, watertight textured model. Returns a job id.",
          {"photos": {"type": "array", "items": {"type": "string"}}, "name": {"type": "string"}, "length_m": {"type": "number"},
           "quality": {"type": "string", "enum": ["draft", "high", "ultra"]}, "game_faces": {"type": "integer"}}, ["photos"]),
    _tool("job_status", "Progress, log and result of a factory job.", {"job_id": {"type": "string"}}, ["job_id"]),
    _tool("list_wardrobe", "Every 3D asset in the wardrobe, by slot.", {}, []),
    _tool("game_projects", "Linked game projects (and, with detect=true, Unreal / Unity / Godot projects found on this PC).", {"detect": {"type": "boolean"}}, []),
    _tool("game_link", "Link an Unreal / Unity / Godot project folder for live asset updates.", {"path": {"type": "string"}}, ["path"]),
    _tool("game_push", "Send a wardrobe asset (path or /assets/ URL) to the linked game(s); it appears live in the running game.",
          {"asset": {"type": "string"}, "slot": {"type": "string"}, "project_id": {"type": "string"}}, ["asset"]),
]


def _mcp_call(B: Any, gl: GameLink, name: str, a: dict[str, Any]) -> Any:
    fp = __import__("qualia_forge_pipeline")
    if name == "factory_status":
        return {"comfy": B.COMFY.alive(), "comfy_url": B.COMFY.url, "blender": B.find_blender(), "game": gl.status(),
                "wardrobe": {k: len(v) for k, v in B.list_wardrobe().items()}}
    if name in ("forge_outfit", "forge_weapon"):
        photos = [Path(p).read_bytes() for p in a.get("photos", [])]
        mesh, ext = None, "glb"
        if a.get("model"):
            mesh, ext = Path(a["model"]).read_bytes(), Path(a["model"]).suffix.strip(".")
        job = B.new_job("outfit-forge" if name == "forge_outfit" else "weapon-forge", a.get("name", ""))
        if name == "forge_outfit":
            B.run_job(job, lambda j: fp.run_outfit_forge(B, j, photos, mesh_blob=mesh, mesh_ext=ext, name=a.get("name", ""), mode=a.get("mode", "worn"),
                                                         quality=a.get("quality", "high"), seeds=int(a.get("seeds", 1)), thickness_mm=float(a.get("thickness_mm", 2.5)),
                                                         game_faces=int(a.get("game_faces", 0)), retopo=bool(a.get("retopo", False))))
        else:
            B.run_job(job, lambda j: fp.run_weapon_forge(B, j, photos, name=a.get("name", ""), length_m=float(a.get("length_m", 1.0)),
                                                         quality=a.get("quality", "high"), game_faces=int(a.get("game_faces", 0))))
        return {"job_id": job["id"], "status": job["status"]}
    if name == "job_status":
        j = B.JOBS.get(a["job_id"])
        if j is None:
            raise ValueError("unknown job id")
        return {k: j.get(k) for k in ("id", "kind", "status", "progress", "message", "error", "result")} | {"log": j["log"][-15:]}
    if name == "list_wardrobe":
        return B.list_wardrobe()
    if name == "game_projects":
        return {"linked": gl.status()["projects"], "found": gl.detect() if a.get("detect") else None}
    if name == "game_link":
        return gl.link(a["path"])
    if name == "game_push":
        return gl.push(a["asset"], a.get("slot", "Outer_Top"), [a["project_id"]] if a.get("project_id") else None)
    raise ValueError(f"unknown tool {name}")


# ─────────────────────────────────────────────────────────────────────────────
# Routes
# ─────────────────────────────────────────────────────────────────────────────

def _asset_path_from_event(B: Any, e: dict[str, Any]) -> Optional[str]:
    if e.get("glb_path"):
        return e["glb_path"]
    if isinstance(e.get("glb"), str) and e["glb"].startswith("/assets/"):
        return str(Path(B.ASSETS) / e["glb"][len("/assets/"):])
    return None


def register(app: Any, B: Any) -> None:
    gl = GameLink(B)
    B.GAME_LINK = gl

    # auto-push: every new wardrobe / weapon asset goes to the projects that asked for it
    orig_event = B.HUB.event

    def event(e: dict[str, Any]) -> None:
        orig_event(e)
        try:
            if e.get("type") in ("wardrobe_asset", "weapon_asset"):
                auto = [p["id"] for p in gl.state["projects"] if p.get("auto_push")]
                path = _asset_path_from_event(B, e)
                if auto and path and Path(path).exists():
                    gl.push(path, e.get("slot") or "Artifacts_Jewelry", auto, e.get("name", ""))
        except Exception as ex:  # never break the studio's event stream
            print(f"[QUALIA game link] auto-push skipped: {ex}")

    B.HUB.event = event

    @app.get("/api/v1/game/status")
    def game_status():
        return gl.status()

    @app.get("/api/v1/game/detect")
    def game_detect(path: str = ""):
        return {"found": gl.detect(path or None)}

    @app.post("/api/v1/game/link")
    def game_link(payload: dict = Body(...)):
        try:
            return gl.link(str(payload.get("path", "")), bool(payload.get("auto_push", True)), float(payload.get("attach_yaw", -90.0)))
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.delete("/api/v1/game/link/{pid}")
    def game_unlink(pid: str):
        return {"removed": gl.unlink(pid)}

    @app.post("/api/v1/game/push")
    def game_push(payload: dict = Body(...)):
        try:
            ids = payload.get("projects")
            return {"pushed": gl.push(str(payload.get("asset", "")), str(payload.get("slot", "Outer_Top")), ids if ids else None, str(payload.get("name", "")))}
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.get("/api/v1/game/poll")
    def game_poll(project: str, since: int = 0):
        return gl.poll(project, since)

    # ── factory MCP ──
    sessions: set[str] = set()

    def handle(msg: dict[str, Any]) -> Optional[dict[str, Any]]:
        mid = msg.get("id")
        method = msg.get("method", "")
        if mid is None:
            return None  # notification

        def ok(r: Any) -> dict[str, Any]:
            return {"jsonrpc": "2.0", "id": mid, "result": r}

        if method == "initialize":
            return ok({"protocolVersion": MCP_PROTOCOL, "capabilities": {"tools": {"listChanged": False}},
                       "serverInfo": {"name": "qualia-factory", "version": getattr(B, "VERSION", "2")}})
        if method == "ping":
            return ok({})
        if method == "tools/list":
            return ok({"tools": MCP_TOOLS})
        if method == "tools/call":
            p = msg.get("params") or {}
            try:
                res = _mcp_call(B, gl, str(p.get("name")), p.get("arguments") or {})
                return ok({"content": [{"type": "text", "text": json.dumps(res, indent=1, default=str)[:60000]}], "isError": False})
            except Exception as e:
                return ok({"content": [{"type": "text", "text": f"error: {e}"}], "isError": True})
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}

    @app.post("/mcp")
    async def mcp(request: Request):
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}, status_code=400)
        headers = {}
        if isinstance(body, dict) and body.get("method") == "initialize":
            sid = uuid.uuid4().hex
            sessions.add(sid)
            headers["Mcp-Session-Id"] = sid
        if isinstance(body, list):
            out = [r for r in (handle(m) for m in body) if r is not None]
            return JSONResponse(out, headers=headers) if out else Response(status_code=202, headers=headers)
        r = handle(body)
        return JSONResponse(r, headers=headers) if r is not None else Response(status_code=202, headers=headers)

    @app.get("/mcp")
    def mcp_get():
        return Response(status_code=405)
