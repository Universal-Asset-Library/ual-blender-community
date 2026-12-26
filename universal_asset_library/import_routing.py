# ##### BEGIN GPL LICENSE BLOCK #####
#  SPDX-License-Identifier: GPL-3.0-or-later
# ##### END GPL LICENSE BLOCK #####
"""Central import dispatcher (mirrors Houdini import_routing).

Material assignment follows BlenderKit's selected / drop-target pattern: when
``import.apply_material_to_selected`` is on, textures/materials go onto
``target_object`` (viewport raycast on Drop) at the hit face's material slot,
or onto selected mesh objects (UV automap via ``material_import_automap``).

Online mesh packages (Poly Haven, Fab, …): after geo import, sidecar PBR maps
are used for materials the file itself did not bring; materials that already have
working textures are kept.
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

import bpy

from . import collection_org
from . import geo_import
from . import material_builder
from . import material_reuse
from .indexer import TEXTURE_EXT, file_extension, resolve_asset_type
from .mesh_resolve import resolve_mesh_file
from .texture_match import (
    family_name,
    find_mesh_texture_sets,
    prepare_import_texture_set,
    texture_set_ready_for_principled,
)


def resolve_effective_asset_type(path: str, hint: Optional[str] = None) -> str:
    """Canonical mesh / material_set / texture / hdri for import.

    Online connectors do not share one enum: ambientCG uses ``Material``,
    GPUOpen/Fab/LazyTextures use ``material``, Poly Haven uses ``texture``.
    Passing those raw hints used to miss the Principled branch and drop
    with a fake success (unsupported type, nothing assigned).

    Library tiles can also be stored as ``mesh`` when a material ZIP landed
    under Models/ — if the folder has maps and no mesh, treat it as a material.
    """
    resolved = resolve_asset_type(path, hint)
    if resolved:
        return resolved
    if os.path.isdir(path):
        return "material_set"
    ext = file_extension(path)
    if ext in {".hdr", ".exr"}:
        return "hdri"
    return "mesh"


def _selected_mesh_objects() -> List:
    out = []
    for obj in bpy.context.selected_objects or []:
        if getattr(obj, "type", "") == "MESH" or hasattr(getattr(obj, "data", None), "materials"):
            out.append(obj)
    return out


def _resolve_material_targets(apply_selected: bool, target_object=None) -> List:
    """Prefer drop-hit mesh, else current selection (BlenderKit-style)."""
    if not apply_selected:
        return []
    if target_object is not None:
        if getattr(target_object, "type", "") == "MESH" or hasattr(
            getattr(target_object, "data", None), "materials"
        ):
            return [target_object]
    return _selected_mesh_objects()


def _resolve_target_slot(target_object, face_index: Optional[int], target_slot: Optional[int]) -> int:
    if target_slot is not None:
        try:
            return max(0, int(target_slot))
        except (TypeError, ValueError):
            return 0
    return material_builder.material_slot_from_face(target_object, face_index)


def _naming_profile(cfg: Dict[str, Any]) -> Optional[str]:
    profile = str((cfg.get("import") or {}).get("texture_naming_profile") or "auto")
    return None if profile == "auto" else profile


# These files carry complete materials; FBX / OBJ often only name a colour map
_SELF_CONTAINED = {".gltf", ".glb", ".usd", ".usda", ".usdc", ".usdz"}


def _sidecar_texture_sets(path: str, cfg: Dict[str, Any]) -> Dict[str, Dict[str, str]]:
    """PBR maps per material found with an online/local mesh: ``{set name: maps}``."""
    try:
        mesh_file = resolve_mesh_file(path)
    except Exception:
        mesh_file = path
    normal_space = str((cfg.get("import") or {}).get("normal_map_space") or "OPENGL")
    out: Dict[str, Dict[str, str]] = {}
    for family, files in find_mesh_texture_sets(path, mesh_file).items():
        maps, _audit = prepare_import_texture_set(
            files, profile=_naming_profile(cfg), normal_map_space=normal_space
        )
        if texture_set_ready_for_principled(maps):
            out[family] = {k: v for k, v in maps.items() if v}
    return out


def _best_set(names: List[str], sets: Dict[str, Dict[str, str]]) -> str:
    """Texture set whose name fits a material or object best; ``""`` when unclear."""
    keys = [k.split("_") for k in sets]
    # Words every set shares ("brass_candleholders_…") do not tell them apart
    common = set(keys[0]).intersection(*keys[1:]) if len(keys) > 1 else set()
    for name in names:
        words = set(family_name(name).split("_"))
        scores = []
        for family in sets:
            own = set(family.split("_"))
            special = own - common
            hit = len(words & special)
            exact = words == own or (not special and not (words - common))
            scores.append((2.0 if exact else hit / (len(special | (words - common)) or 1), family))
        scores.sort(reverse=True)
        if scores[0][0] > 0 and (len(scores) == 1 or scores[0][0] > scores[1][0]):
            return scores[0][1]
    return ""


def _apply_sidecar_materials(path: str, objects: List, cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Build materials from map files where the importer did not bring good ones."""
    mats = []
    for obj in objects:
        for mat in getattr(getattr(obj, "data", None), "materials", None) or ():
            if mat is not None and mat not in mats:
                mats.append(mat)
    textured = [m for m in mats if material_builder.material_has_images(m)]
    try:
        ext = file_extension(resolve_mesh_file(path))
    except Exception:
        ext = file_extension(path)
    if textured and (ext in _SELF_CONTAINED or len(mats) > 1 and len(textured) == len(mats)):
        return {}
    sets = _sidecar_texture_sets(path, cfg)
    if not sets:
        return {}
    built: Dict[str, Any] = {}

    def build(family: str):
        if family not in built:
            built[family] = material_builder.build_principled_material(
                family if len(sets) > 1 else os.path.splitext(os.path.basename(path))[0],
                sets[family],
                cfg=cfg,
            )
        return built[family]

    def new_for(old, object_name: str):
        if old is not None and len(mats) > 1 and old in textured:
            return None
        if len(sets) == 1:
            # A plain part (glass, chrome) next to textured ones is meant to be plain
            return None if textured and len(mats) > 1 else build(next(iter(sets)))
        family = _best_set([old.name] if old is not None else [], sets)
        if not family and not (old is not None and old in textured):
            family = _best_set([object_name], sets)
            if not family and len(mats) <= 1:
                family = next(iter(sets))
        return build(family) if family else None

    material_builder.replace_materials(objects, new_for, cfg=cfg)
    if not built:
        return {}
    family = next(iter(built))
    return {"material": built[family], "maps": sets[family]}


def perform_typed_import(
    path: str,
    *,
    asset_type: Optional[str] = None,
    cfg: Optional[Dict[str, Any]] = None,
    target_object=None,
    face_index: Optional[int] = None,
    target_slot: Optional[int] = None,
    place_at_origin: bool = True,
    asset_name: str = "",
) -> Dict[str, Any]:
    """Import asset on the main thread. Returns a result dict.

    ``target_object`` / ``face_index`` — Drop raycast hit (material/texture assign).
    ``place_at_origin`` — meshes land at world origin with base on Z=0 (Import,
    Download & Import, and Drop when ``import.place_at_world_origin`` is on).
    ``asset_name`` — Outliner collection label (display name); path stem if empty.
    """
    cfg = cfg or {}
    path = os.path.normpath(path)
    atype = resolve_effective_asset_type(path, asset_type)
    result: Dict[str, Any] = {
        "ok": True,
        "asset_type": atype,
        "path": path,
        "objects": [],
        "material": None,
        "collection": None,
        "target_slot": 0,
        "maps": {},
    }
    apply_selected = bool((cfg.get("import") or {}).get("apply_material_to_selected", True))
    slot = _resolve_target_slot(target_object, face_index, target_slot)
    result["target_slot"] = slot

    if atype == "mesh":
        before = material_reuse.names_before_import()
        objects = geo_import.import_mesh(path)
        geo_import.maybe_apply_fab_scale(path, objects, cfg)
        # Must keep return value: strip deletes LOD2/billboard RNA (plant packs).
        objects = geo_import.strip_billboard_lods(objects, cfg, path)
        geo_import.apply_import_transforms(objects, cfg)
        # Panel Import / Download & Import / Drop (when enabled): world origin.
        if place_at_origin and bool((cfg.get("import") or {}).get("place_at_world_origin", True)):
            geo_import.place_at_world_origin(objects, snap_base=True)
        if bool((cfg.get("import") or {}).get("organize_into_collection", True)):
            coll_name = collection_org.resolve_asset_collection_name(asset_name, path)
            imp = cfg.get("import") or {}
            coll = collection_org.organize_imported_objects(
                objects,
                name=coll_name,
                path=path,
                group=bool(imp.get("group_in_ual_collection", True)),
                color=bool(imp.get("color_collections", True)),
            )
            result["collection"] = coll
        result["objects"] = objects
        result.update(_apply_sidecar_materials(path, objects, cfg))
        mat = result["material"]
        material_reuse.merge_imported(resolve_mesh_file(path), objects, before, keep=mat)
        if mat is not None:
            if apply_selected:
                extras = [
                    o
                    for o in _resolve_material_targets(True, target_object)
                    if o not in objects
                ]
                if extras:
                    material_builder.assign_material_to_objects(
                        extras, mat, cfg=cfg, target_slot=slot, all_slots=False
                    )
        return result

    if atype in ("material_set", "texture"):
        # .mtlx (GPUOpen) → scan the package folder for sibling image maps;
        # one texture → only the maps that belong to it
        source = path
        if os.path.isfile(path) and file_extension(path) not in TEXTURE_EXT:
            source = os.path.dirname(path)
        targets = _resolve_material_targets(apply_selected, target_object)
        mat = material_builder.build_from_folder(
            source,
            assign_to=(targets if targets else None),
            target_slot=slot,
            cfg=cfg,
        )
        result["material"] = mat
        # Surface which maps were used (for status / debug)
        try:
            maps, _ = material_builder.material_texture_set(
                source, profile=_naming_profile(cfg)
            )
            result["maps"] = {k: v for k, v in maps.items() if v}
        except Exception:
            pass
        return result

    if atype == "hdri":
        world = geo_import.import_hdri(path)
        result["world"] = world
        return result

    result["ok"] = False
    result["error"] = f"Unsupported asset type: {atype}"
    return result
