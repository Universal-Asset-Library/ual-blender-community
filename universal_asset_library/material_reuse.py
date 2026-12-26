# ##### BEGIN GPL LICENSE BLOCK #####
#  SPDX-License-Identifier: GPL-3.0-or-later
# ##### END GPL LICENSE BLOCK #####
"""Drop the same asset again: use the material it already has, unless it was edited.

UAL marks a material with what it was made from and how it looked then. It is
only used again while both still fit, so an artist's changes stay on the objects
they were made for. Marks are hashes: no folder names end up in shared files.
"""

from __future__ import annotations

import hashlib
import os
import re
from typing import Any, Dict, Iterable, List, Optional

import bpy

_FROM, _LOOK, _NAME = "ual_from", "ual_look", "ual_name"
_NUMBER_RE = re.compile(r"\.\d{3,}$")
# Where a node sits or how its box is drawn does not change the look
_LAYOUT = {
    "name", "label", "location", "location_absolute", "width", "width_hidden", "height",
    "dimensions", "hide", "select", "color", "use_custom_color", "color_tag",
}
_MATERIAL_SETTINGS = (
    "diffuse_color", "metallic", "roughness", "specular_intensity", "blend_method",
    "surface_render_method", "displacement_method", "alpha_threshold", "pass_index",
    "use_backface_culling", "use_screen_refraction", "use_raytrace_refraction",
    "use_transparent_shadow", "thickness_mode", "volume_intersection_method",
)


def base_name(name: str) -> str:
    """``Rock.002`` → ``Rock``."""
    return _NUMBER_RE.sub("", name or "")


def _hash(value: Any) -> str:
    return hashlib.sha256(repr(value).encode("utf-8")).hexdigest()[:24]


def _file_stamp(path: str) -> tuple:
    """Changes when the file is replaced, for example by another size."""
    full = os.path.normcase(os.path.abspath(path))
    try:
        info = os.stat(full.replace("<UDIM>", "1001").replace("<udim>", "1001"))
        return full, info.st_size, int(info.st_mtime)
    except OSError:
        return full, -1, 0


def key_for_maps(name: str, maps: Dict[str, str], settings: Any = "") -> str:
    rows = sorted((channel, _file_stamp(path)) for channel, path in maps.items() if path)
    return _hash(("maps", name, rows, settings))


def _plain(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return round(value, 5)
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    try:
        return [_plain(v) for v in value]
    except TypeError:
        return getattr(value, "name", "")


def _settings(item: Any) -> List[tuple]:
    rows = []
    for prop in item.bl_rna.properties:
        ident = prop.identifier
        if ident in ("texture_mapping", "color_mapping"):
            nested = getattr(item, ident, None)
            if nested is not None:
                rows.append((ident, _settings(nested)))
        elif not prop.is_readonly and ident not in _LAYOUT and ident != "image":
            if prop.type in ("POINTER", "COLLECTION"):
                rows.append((ident, base_name(getattr(getattr(item, ident, None), "name", ""))))
            else:
                rows.append((ident, _plain(getattr(item, ident, None))))
    return rows


def _image(image: Any) -> tuple:
    if image is None:
        return ()
    packed = image.packed_file
    where = packed.size if packed else os.path.normcase(
        os.path.normpath(bpy.path.abspath(image.filepath, library=image.library))
    )
    return (
        base_name(image.name), where, image.source, image.alpha_mode, bool(image.is_dirty),
        image.colorspace_settings.name,
    )


def look_of(mat: Any) -> str:
    """Fingerprint of the shader; ``""`` when it cannot be read (then never reused)."""
    try:
        tree = mat.node_tree
        if tree is None or mat.animation_data or tree.animation_data:
            return ""
        nodes = sorted(
            (
                node.name, node.bl_idname, _settings(node), _image(getattr(node, "image", None)),
                [_plain(getattr(s, "default_value", None)) for s in node.inputs],
                # RGB and Value nodes keep their setting in the output
                [_plain(getattr(s, "default_value", None)) for s in node.outputs],
            )
            for node in tree.nodes
        )
        links = sorted(
            (link.from_node.name, link.from_socket.identifier, link.to_node.name,
             link.to_socket.identifier, bool(link.is_muted))
            for link in tree.links
        )
        own = [(k, _plain(getattr(mat, k, None))) for k in _MATERIAL_SETTINGS]
        return _hash((nodes, links, own))
    except Exception:
        return ""


def find(key: str, look: str = "") -> Optional[bpy.types.Material]:
    """An unedited material with this origin (and look, when given)."""
    try:
        for mat in bpy.data.materials:
            if mat.library is not None or mat.get(_FROM) != key or mat.get(_NAME) != mat.name:
                continue
            now = look_of(mat)
            if now and now == mat.get(_LOOK) and look in ("", now):
                return mat
    except Exception:
        pass
    return None


def remember(mat: Any, key: str) -> None:
    look = look_of(mat)
    if not look:
        return
    try:
        mat[_FROM], mat[_LOOK], mat[_NAME] = key, look, mat.name
    except Exception:
        pass


def names_before_import() -> Dict[str, set]:
    return {
        "materials": {m.name for m in bpy.data.materials},
        "images": {i.name for i in bpy.data.images},
    }


def merge_imported(mesh_file: str, objects: Iterable, before: Dict[str, set], keep: Any = None) -> int:
    """Swap materials an importer made again for the first ones; returns how many.

    Only materials and images that this very import added are ever removed.
    """
    stamp = _file_stamp(mesh_file)
    swapped: Dict[str, Any] = {}
    seen = set()
    for obj in objects:
        slots = getattr(getattr(obj, "data", None), "materials", None)
        for index, mat in enumerate(list(slots or ())):
            if mat is None or mat.name in before["materials"] or mat.get(_FROM):
                continue
            if mat.name in swapped:
                slots[index] = swapped[mat.name]
            elif mat.name not in seen:
                seen.add(mat.name)
                look = look_of(mat)
                first = find(_hash(("file", stamp, base_name(mat.name))), look) if look else None
                if first is not None:
                    swapped[mat.name] = first
                    slots[index] = first
    for name in seen - set(swapped):
        mat = bpy.data.materials.get(name)
        if mat is not None:
            remember(mat, _hash(("file", stamp, base_name(name))))
    _remove_leftovers(before, keep)
    return len(swapped)


def _remove_leftovers(before: Dict[str, set], keep: Any) -> None:
    for store, kind in ((bpy.data.materials, "materials"), (bpy.data.images, "images")):
        for item in list(store):
            if item.name in before[kind] or item.users or item == keep:
                continue
            store.remove(item)
