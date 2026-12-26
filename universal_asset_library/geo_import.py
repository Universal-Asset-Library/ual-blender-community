# ##### BEGIN GPL LICENSE BLOCK #####
#  SPDX-License-Identifier: GPL-3.0-or-later
# ##### END GPL LICENSE BLOCK #####
"""Mesh / HDRI import via Blender operators (main thread only)."""

from __future__ import annotations

import math
import os
from typing import List, Optional

import bpy

from . import online_identity
from .drop_placement import UP, placement_matrix
from .indexer import file_extension
from .megascans_billboard import (
    filter_alive_objects,
    find_unsuffixed_lod_companion_names,
    is_megascans_billboard_material_name,
    is_megascans_billboard_object_name,
    object_rna_alive,
    should_strip_megascans_plant_object,
)
from .mesh_resolve import resolve_mesh_file

# Re-export pure helpers for callers that imported them from geo_import.
__all__ = [
    "filter_alive_objects",
    "footprint_radius",
    "import_hdri",
    "import_mesh",
    "is_megascans_billboard_material_name",
    "is_megascans_billboard_object_name",
    "maybe_apply_fab_scale",
    "object_rna_alive",
    "place_at_world_origin",
    "place_objects_at",
    "strip_billboard_lods",
]


def _selected_objects_before() -> set:
    return set(bpy.context.selected_objects)


def import_mesh(path: str, *, scale: float = 1.0) -> List[bpy.types.Object]:
    path = resolve_mesh_file(path)
    if not os.path.isfile(path):
        raise FileNotFoundError(path)
    before = _selected_objects_before()
    ext = file_extension(path)
    kwargs = {"filepath": path}
    if ext == ".fbx":
        bpy.ops.import_scene.fbx(**kwargs, global_scale=scale)
    elif ext in {".glb", ".gltf"}:
        bpy.ops.import_scene.gltf(**kwargs)
    elif ext == ".obj":
        if hasattr(bpy.ops.wm, "obj_import"):
            bpy.ops.wm.obj_import(**kwargs)
        else:
            bpy.ops.import_scene.obj(**kwargs)
    elif ext == ".stl":
        if hasattr(bpy.ops.wm, "stl_import"):
            bpy.ops.wm.stl_import(**kwargs)
        else:
            bpy.ops.import_mesh.stl(**kwargs)
    elif ext in {".usd", ".usda", ".usdc", ".usdz"}:
        bpy.ops.wm.usd_import(**kwargs)
    elif ext == ".ply":
        if hasattr(bpy.ops.wm, "ply_import"):
            bpy.ops.wm.ply_import(**kwargs)
        else:
            bpy.ops.import_mesh.ply(**kwargs)
    elif ext == ".abc":
        bpy.ops.wm.alembic_import(**kwargs)
    else:
        raise ValueError(f"Unsupported mesh format: {ext}")

    imported = [o for o in bpy.context.selected_objects if o not in before]
    if not imported:
        # Fallback: newly selected mesh objects
        imported = [o for o in bpy.context.selected_objects if o.type == "MESH"]
    if scale != 1.0 and ext not in {".fbx"}:
        for obj in imported:
            if not object_rna_alive(obj):
                continue
            obj.scale = (obj.scale[0] * scale, obj.scale[1] * scale, obj.scale[2] * scale)
    return imported


def maybe_apply_fab_scale(path: str, objects: List[bpy.types.Object], cfg: dict) -> None:
    """Optional ×0.01 for Fab files whose stored units are wrong.

    Blender's FBX / glTF / USD importers already convert to metres, so the default
    (``auto``) leaves the size alone.
    """
    if str((cfg.get("import") or {}).get("fab_unit_scale_mode") or "auto").lower() != "force_cm":
        return
    if online_identity.is_fab_or_megascans_asset(path, cfg):
        _scale_group(objects, 0.01)


def strip_billboard_lods(
    objects: List[bpy.types.Object],
    cfg: dict,
    path: str,
) -> List[bpy.types.Object]:
    """Remove Fab/Megascans plant junk: billboard/LOD2+, collision/proxy, far LODs.

    Returns the **surviving** objects. Callers must use the return value (the
    list is also mutated in place to the same survivors) — deleted RNA refs must
    not be passed to place / material assign.
    """
    if not objects:
        return []
    if not (cfg.get("import") or {}).get("strip_megascans_billboard_lods", True):
        survivors = filter_alive_objects(objects)
        objects[:] = survivors
        return survivors
    if not online_identity.is_fab_or_megascans_asset(path, cfg):
        survivors = filter_alive_objects(objects)
        objects[:] = survivors
        return survivors

    alive = filter_alive_objects(objects)
    names: List[str] = []
    for obj in alive:
        try:
            names.append(obj.name or "")
        except ReferenceError:
            continue
    companions = find_unsuffixed_lod_companion_names(names)

    to_remove: List[bpy.types.Object] = []
    for obj in alive:
        try:
            name = obj.name or ""
        except ReferenceError:
            continue
        if should_strip_megascans_plant_object(name, companion_names=companions):
            to_remove.append(obj)
            continue
        # Clear billboard material slots on kept meshes (do not remove the object).
        try:
            data = getattr(obj, "data", None)
            if data is not None and hasattr(data, "materials"):
                for i, slot in enumerate(list(data.materials)):
                    if slot and is_megascans_billboard_material_name(slot.name):
                        data.materials[i] = None
        except ReferenceError:
            continue

    for obj in to_remove:
        try:
            bpy.data.objects.remove(obj, do_unlink=True)
        except (ReferenceError, RuntimeError):
            pass

    survivors = filter_alive_objects(alive)
    # Mutate caller's list in place so older callers that ignore the return
    # value still avoid dangling refs.
    objects[:] = survivors
    return survivors


def _update_view_layer() -> None:
    """Refresh ``matrix_world``: Blender leaves it stale after loc/rot/scale edits."""
    try:
        bpy.context.view_layer.update()
    except Exception:
        pass


def _transform_group(objects: List[bpy.types.Object], matrix) -> None:
    """Apply one world matrix to the whole import (roots only — children follow)."""
    from mathutils import Matrix

    matrix = Matrix(matrix)
    _update_view_layer()
    # Read every matrix first: writing one root must not disturb the next
    moved = [(root, matrix @ root.matrix_world) for root in _import_roots(objects)]
    for root, world in moved:
        root.matrix_world = world
    _update_view_layer()


def _scale_group(objects: List[bpy.types.Object], factor: float) -> None:
    objects = filter_alive_objects(objects)
    if objects and factor > 0.0 and abs(factor - 1.0) > 1e-9:
        origin = (0.0, 0.0, 0.0)
        _transform_group(objects, placement_matrix(origin, origin, scale=factor))


def group_size(objects: List[bpy.types.Object]):
    """World-space ``(x, y, z)`` size of the whole import, or ``None``."""
    _update_view_layer()
    corners = world_bbox_corners(objects)
    if not corners:
        return None
    return tuple(max(v[i] for v in corners) - min(v[i] for v in corners) for i in range(3))


def apply_import_transforms(objects: List[bpy.types.Object], cfg: dict) -> None:
    """Optional unit-scale / normalize / match-size / pivot-to-base.

    Sizes are for the asset as a whole, so multi-part assets keep their proportions.
    """
    imp = cfg.get("import") or {}
    objects = filter_alive_objects(objects)
    _scale_group(objects, float(imp.get("unit_scale") or 1.0))
    target = 0.0
    if imp.get("match_size_on_import"):
        target = max(0.01, float(imp.get("match_size_target") or 1.0))
    elif imp.get("normalize_scale"):
        target = 1.0
    if target:
        size = group_size(objects)
        if size and max(size) > 1e-6:
            _scale_group(objects, target / max(size))
    # Legacy pref: snap floor to Z=0 without XY centering (full origin placement is separate)
    if imp.get("pivot_to_base") and not imp.get("place_at_world_origin", True):
        _update_view_layer()
        corners = world_bbox_corners(objects)
        if corners:
            lowest = min(v[2] for v in corners)
            _transform_group(objects, placement_matrix((0.0, 0.0, lowest), (0.0, 0.0, 0.0)))


def _import_roots(objects: List[bpy.types.Object]) -> List[bpy.types.Object]:
    """Top-level objects in the imported set (parents outside the set count as roots)."""
    objects = filter_alive_objects(objects)
    obj_set = set(objects)
    roots: List[bpy.types.Object] = []
    for o in objects:
        try:
            parent = o.parent
        except ReferenceError:
            roots.append(o)
            continue
        if parent is None or not object_rna_alive(parent) or parent not in obj_set:
            roots.append(o)
    return roots or list(objects)


def world_bbox_corners(objects: List[bpy.types.Object]):
    """World-space bound_box corners for mesh objects (empty list if none)."""
    from mathutils import Vector

    corners = []
    for obj in filter_alive_objects(objects):
        if getattr(obj, "type", "") != "MESH":
            continue
        try:
            for corner in obj.bound_box:
                corners.append(obj.matrix_world @ Vector(corner))
        except Exception:
            continue
    return corners


def placement_anchor(objects: List[bpy.types.Object], *, snap_base: bool = True):
    """Point used to align the import group (floor center, or first root location)."""
    from mathutils import Vector

    objects = filter_alive_objects(objects)
    corners = world_bbox_corners(objects)
    if corners:
        min_x = min(v.x for v in corners)
        max_x = max(v.x for v in corners)
        min_y = min(v.y for v in corners)
        max_y = max(v.y for v in corners)
        min_z = min(v.z for v in corners)
        max_z = max(v.z for v in corners)
        z = min_z if snap_base else (min_z + max_z) * 0.5
        return Vector(((min_x + max_x) * 0.5, (min_y + max_y) * 0.5, z))
    roots = _import_roots(objects)
    if not roots:
        return Vector((0.0, 0.0, 0.0))
    return roots[0].matrix_world.translation.copy()


def footprint_radius(objects: List[bpy.types.Object]) -> float:
    """Half of the asset's widest horizontal side (0 when it has no meshes)."""
    size = group_size(objects)
    return max(size[0], size[1]) * 0.5 if size else 0.0


def place_objects_at(
    objects: List[bpy.types.Object],
    location=(0.0, 0.0, 0.0),
    *,
    snap_base: bool = True,
    normal=UP,
    spin: float = 0.0,
) -> None:
    """Move the imported group so its anchor lands at ``location`` (world space).

    Default snap_base=True puts the lowest point on the target (sits on the ground).
    ``normal`` tilts the asset to stand on a slope or wall; ``spin`` turns it.
    """
    objects = filter_alive_objects(objects)
    if not objects:
        return
    _update_view_layer()
    anchor = placement_anchor(objects, snap_base=snap_base)
    _transform_group(objects, placement_matrix(tuple(anchor), tuple(location), normal, spin))


def _shape_samples(obj):
    """World-space points covering a mesh: its vertices, plus its faces when low-poly."""
    import numpy as np

    mesh = obj.data
    co = np.empty(len(mesh.vertices) * 3, dtype=np.float32)
    mesh.vertices.foreach_get("co", co)
    co = co.reshape(-1, 3)
    if len(co) < 5000 and len(mesh.polygons):
        # A plank has 8 corners and nothing in between to rest on
        mesh.calc_loop_triangles()
        tris = np.empty(len(mesh.loop_triangles) * 3, dtype=np.int32)
        mesh.loop_triangles.foreach_get("vertices", tris)
        a, b, c = (co[tris.reshape(-1, 3)[:, i]] for i in range(3))
        area = np.linalg.norm(np.cross(b - a, c - a), axis=1)
        if area.sum() > 0.0:
            rng = np.random.default_rng(0)  # the same drop always settles the same way
            pick = rng.choice(len(area), 6000, p=area / area.sum())
            u, v = rng.random((2, 6000, 1), dtype=np.float32)
            flip = u + v > 1.0
            u, v = np.where(flip, 1.0 - u, u), np.where(flip, 1.0 - v, v)
            inside = a[pick] + u * (b[pick] - a[pick]) + v * (c[pick] - a[pick])
            co = np.concatenate([co, inside])
    co = co[:: max(1, len(co) // 50_000)]  # plenty for contact points
    world = np.array(obj.matrix_world, dtype=np.float64)
    return co @ world[:3, :3].T + world[:3, 3]


def contact_points(objects: List[bpy.types.Object], *, directions: int = 96, cells: int = 4):
    """``(few, many)`` world-space points where the asset can touch something.

    Its outline from every direction plus the outermost point of each cell of a
    grid on all six sides, so the cost does not depend on how detailed the mesh is.
    """
    import numpy as np

    chunks = [
        _shape_samples(obj)
        for obj in filter_alive_objects(objects)
        if getattr(obj, "type", "") == "MESH" and len(obj.data.vertices)
    ]
    if not chunks:
        return [], []
    verts = np.concatenate(chunks)
    # Relative to the middle: far from the origin, rounding would hide the shape
    local = (verts - verts.mean(axis=0)).astype(np.float32)
    low, size = local.min(axis=0), np.maximum(np.ptp(local, axis=0), 1e-9)

    def pick(directions: int, cells: int) -> list:
        i = np.arange(directions)
        z = 1.0 - (2.0 * i + 1.0) / directions
        r = np.sqrt(1.0 - z * z)
        turn = i * math.pi * (3.0 - math.sqrt(5.0))
        dirs = np.stack([r * np.cos(turn), r * np.sin(turn), z], axis=1).astype(np.float32)
        chosen = [np.argmax(dirs @ local.T, axis=1)]
        grid = np.minimum(((local - low) / size * cells).astype(int), cells - 1)
        for axis in range(3):
            cell = grid[:, (axis + 1) % 3] * cells + grid[:, (axis + 2) % 3]
            order = np.lexsort((local[:, axis], cell))
            first = np.unique(cell[order], return_index=True)[1]
            last = np.append(first[1:], len(order)) - 1
            chosen += [order[first], order[last]]
        return [tuple(float(c) for c in v) for v in verts[np.unique(np.concatenate(chosen))]]

    return pick(directions, cells), pick(256, 16)


def root_matrices(objects: List[bpy.types.Object]) -> dict:
    """World matrix of every top-level object, by name."""
    _update_view_layer()
    return {root.name: root.matrix_world.copy() for root in _import_roots(objects)}


def duplicate_import(objects: List[bpy.types.Object]) -> List[bpy.types.Object]:
    """Linked copy of a whole import: same meshes and materials, so it costs no memory."""
    originals = filter_alive_objects(objects)
    copies = {obj: obj.copy() for obj in originals}
    for obj, copy in copies.items():
        if obj.parent in copies:
            copy.parent = copies[obj.parent]
            copy.matrix_parent_inverse = obj.matrix_parent_inverse
        for modifier in copy.modifiers:
            if getattr(modifier, "object", None) in copies:  # its own rig, not the first one's
                modifier.object = copies[modifier.object]
        for collection in obj.users_collection or (bpy.context.scene.collection,):
            collection.objects.link(copy)
    return list(copies.values())


def move_roots(objects: List[bpy.types.Object], start: dict, matrix) -> None:
    """Put the import at ``matrix`` relative to its ``root_matrices`` in ``start``."""
    from mathutils import Matrix

    matrix = Matrix(matrix)
    for root in _import_roots(objects):
        if root.name in start:
            root.matrix_world = matrix @ start[root.name]


def place_at_world_origin(objects: List[bpy.types.Object], *, snap_base: bool = True) -> None:
    """Place imported meshes properly at the world origin (0, 0, 0)."""
    place_objects_at(objects, (0.0, 0.0, 0.0), snap_base=snap_base)


def import_hdri(path: str) -> Optional[bpy.types.World]:
    """Assign a World HDRI with the Node Wrangler Ctrl+T chain (built-in nodes).

    Texture Coordinate (Generated) → Mapping → Environment Texture
    → Background → World Output.

    Node Wrangler is **not** required and is never invoked.
    """
    from .hdri_world import (
        HDRI_LINKS,
        HDRI_LOCATIONS,
        HDRI_NODE_TYPES,
        pick_hdri_colorspace,
        resolve_hdri_file,
    )

    path = resolve_hdri_file(path)
    if not os.path.isfile(path):
        raise FileNotFoundError(path)

    try:
        image = bpy.data.images.load(path, check_existing=True)
    except RuntimeError as exc:
        raise RuntimeError(f"Failed to load HDRI: {exc}") from exc
    try:
        image.alpha_mode = "PREMUL"
    except Exception:
        pass
    _apply_hdri_colorspace(image)

    name = os.path.splitext(os.path.basename(path))[0][:60]
    scene = getattr(bpy.context, "scene", None)
    world = _swap_world_image(scene, image, name)
    if world is not None:
        _use_world(scene, world)
        return world

    world = bpy.data.worlds.new(name)
    world.use_nodes = True
    tree = world.node_tree
    if tree is None:
        bpy.data.worlds.remove(world)
        raise RuntimeError("World node tree was not created")
    nodes = tree.nodes
    links = tree.links
    nodes.clear()

    created = {}
    try:
        for key, bl_idname in HDRI_NODE_TYPES.items():
            node = nodes.new(bl_idname)
            loc = HDRI_LOCATIONS.get(key) or (0.0, 0.0)
            node.location = loc
            created[key] = node

        env = created["env"]
        mapping = created["mapping"]
        bg = created["bg"]
        output = created["output"]

        try:
            mapping.vector_type = "POINT"
        except Exception:
            pass
        try:
            env.projection = "EQUIRECTANGULAR"
        except Exception:
            pass
        try:
            env.interpolation = "Linear"
        except Exception:
            pass
        try:
            bg.inputs["Strength"].default_value = 1.0
        except Exception:
            pass
        try:
            output.target = "ALL"
        except Exception:
            pass

        env.name, mapping.name, bg.name = _HDRI_NODE, _TURN_NODE, _LIGHT_NODE
        env.image = image
        for src_key, src_sock, dst_key, dst_sock in HDRI_LINKS:
            src = created[src_key].outputs.get(src_sock)
            dst = created[dst_key].inputs.get(dst_sock)
            if src is None or dst is None:
                raise RuntimeError(
                    f"HDRI socket missing: {src_key}.{src_sock} → {dst_key}.{dst_sock}"
                )
            links.new(src, dst)
    except Exception:
        try:
            bpy.data.worlds.remove(world)
        except Exception:
            pass
        raise

    world[_HDRI_TAG] = world.name
    _use_world(scene, world)
    return world


_HDRI_TAG, _PREVIOUS, _SETTINGS = "ual_hdri", "ual_previous_world", "ual_hdri_settings"
_HDRI_NODE, _TURN_NODE, _LIGHT_NODE = "UAL HDRI", "UAL HDRI Mapping", "UAL HDRI Light"


def previous_world(scene) -> Optional[bpy.types.World]:
    """The world that was active before the last HDRI (or restore)."""
    world = scene.get(_PREVIOUS) if scene is not None else None
    return world if isinstance(world, bpy.types.World) and world != scene.world else None


def restore_previous_world(scene) -> Optional[bpy.types.World]:
    """Swap back; a second call returns to the HDRI."""
    world = previous_world(scene)
    if world is not None:
        _use_world(scene, world)
    return world


def _use_world(scene, world) -> None:
    if scene is not None and scene.world != world:
        old = scene.world
        if old is not None:
            if old.library is None and not _is_plain_hdri(old):
                old.use_fake_user = True  # Blender drops unused worlds when it saves
            scene[_PREVIOUS] = old
        scene.world = world
    _enable_viewport_scene_world()


def _is_plain_hdri(world) -> bool:
    """Made by UAL and not renamed, animated or extended: safe to use for the next HDRI."""
    tree = world.node_tree
    if tree is None or world.library is not None or world.get(_HDRI_TAG) != world.name:
        return False
    names = {node.name for node in tree.nodes}
    return (
        len(names) == 5
        and {_HDRI_NODE, _TURN_NODE, _LIGHT_NODE} <= names
        and tree.nodes[_HDRI_NODE].outputs["Color"].is_linked
        and not world.animation_data
        and not tree.animation_data
    )


def _hdri_settings(world) -> list:
    turn, light = world.node_tree.nodes[_TURN_NODE], world.node_tree.nodes[_LIGHT_NODE]
    return [
        *(float(v) for key in ("Location", "Rotation", "Scale") for v in turn.inputs[key].default_value),
        float(light.inputs["Strength"].default_value),
    ]


def _apply_hdri_settings(world, values) -> None:
    turn, light = world.node_tree.nodes[_TURN_NODE], world.node_tree.nodes[_LIGHT_NODE]
    for index, key in enumerate(("Location", "Rotation", "Scale")):
        turn.inputs[key].default_value = values[index * 3 : index * 3 + 3]
    light.inputs["Strength"].default_value = values[9]


def _swap_world_image(scene, image, name: str) -> Optional[bpy.types.World]:
    """Show another HDRI in the world UAL made, so trying ten does not leave ten worlds.

    Sun position and brightness differ per HDRI, so each starts clean. What the
    artist set for one is kept on its image and returns when it is dropped again.
    """
    for world in (scene.world, previous_world(scene)) if scene is not None else ():
        if world is None or not _is_plain_hdri(world):
            continue
        env = world.node_tree.nodes[_HDRI_NODE]
        if env.image == image:
            return world
        if env.image is not None:
            env.image[_SETTINGS] = _hdri_settings(world)
        if any(other != scene and other.world == world for other in bpy.data.scenes):
            world = world.copy()  # another scene keeps its light
        world.node_tree.nodes[_HDRI_NODE].image = image
        saved = list(image.get(_SETTINGS) or ())
        _apply_hdri_settings(world, saved if len(saved) == 10 else [0.0] * 6 + [1.0] * 4)
        world.name = name
        world[_HDRI_TAG] = world.name
        return world
    return None


def _apply_hdri_colorspace(image) -> str:
    from .hdri_world import pick_hdri_colorspace

    names: List[str] = []
    try:
        prop = image.colorspace_settings.bl_rna.properties["name"]
        names = [item.identifier for item in prop.enum_items]
    except Exception:
        names = []
    chosen = pick_hdri_colorspace(names)
    try:
        image.colorspace_settings.name = chosen
    except Exception:
        for fallback in ("Linear Rec.709", "Linear", "Non-Color"):
            try:
                image.colorspace_settings.name = fallback
                return fallback
            except Exception:
                continue
    return chosen


def _enable_viewport_scene_world() -> None:
    """Show the new World in Material/Rendered 3D Views (do not change Solid)."""
    wm = getattr(bpy.context, "window_manager", None)
    if wm is None:
        return
    for window in wm.windows:
        screen = getattr(window, "screen", None)
        if screen is None:
            continue
        for area in screen.areas:
            if area.type != "VIEW_3D":
                continue
            for space in area.spaces:
                if space.type != "VIEW_3D":
                    continue
                shading = getattr(space, "shading", None)
                if shading is None:
                    continue
                if getattr(shading, "type", "") in {"MATERIAL", "RENDERED"}:
                    try:
                        shading.use_scene_world = True
                    except Exception:
                        pass
