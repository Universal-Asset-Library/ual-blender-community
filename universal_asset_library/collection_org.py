# ##### BEGIN GPL LICENSE BLOCK #####
#  SPDX-License-Identifier: GPL-3.0-or-later
# ##### END GPL LICENSE BLOCK #####
"""Outliner collection helpers for imported 3D assets (BlenderKit-style naming).

Pure naming helpers are bpy-free for unit tests. ``organize_imported_objects``
must run on the main Blender thread only.
"""

from __future__ import annotations

import hashlib
import os
import random
import re
from typing import Any, List, Optional, Sequence

ROOT_NAME = "UAL Assets"
ROOT_PROP = "ual_root"
ASSET_PROP = "ual_asset"
# All the Outliner colours Blender has
COLOR_TAGS = tuple(f"COLOR_0{i}" for i in range(1, 9))

_INVALID_CHARS = re.compile(r'[\\/:\*\?"<>\|]')
_MULTI_SPACE = re.compile(r"\s+")


def sanitize_collection_name(name: str) -> str:
    """Make a Blender-safe collection label; fallback ``Asset`` when empty."""
    text = str(name or "").strip()
    text = os.path.basename(text.replace("\\", "/"))
    text = os.path.splitext(text)[0] if text else ""
    text = _INVALID_CHARS.sub(" ", text)
    text = _MULTI_SPACE.sub(" ", text).strip(" .")
    # Blender rejects empty names; keep short but readable
    if not text:
        return "Asset"
    return text[:63]


def resolve_asset_collection_name(asset_name: str = "", path: str = "") -> str:
    """Prefer display name; else package folder / file stem."""
    if (asset_name or "").strip():
        return sanitize_collection_name(asset_name)
    raw = (path or "").strip()
    if not raw:
        return "Asset"
    norm = os.path.normpath(raw)
    # Online Downloads/<source>/<Type>/<Name>/… → Name
    parts = [p for p in norm.replace("\\", "/").split("/") if p]
    lower = [p.lower() for p in parts]
    if "online downloads" in lower:
        try:
            idx = lower.index("online downloads")
            if len(parts) >= idx + 4:
                return sanitize_collection_name(parts[idx + 3])
        except ValueError:
            pass
    if os.path.isdir(norm):
        return sanitize_collection_name(os.path.basename(norm.rstrip("\\/")))
    stem = os.path.splitext(os.path.basename(norm))[0]
    parent = os.path.basename(os.path.dirname(norm))
    if parent and parent.lower() not in (
        "online downloads",
        "meshes",
        "models",
        "geo",
        "geometry",
        "fbx",
        "gltf",
        "glb",
    ):
        if stem.lower() in ("scene", "mesh", "model", "asset", "root") or stem.lower().startswith(
            "lod"
        ):
            return sanitize_collection_name(parent)
    return sanitize_collection_name(stem)


def _active_parent_collection():
    """View-layer active collection, else scene master collection."""
    import bpy

    try:
        layer = bpy.context.view_layer
        if layer is not None and layer.active_layer_collection is not None:
            return layer.active_layer_collection.collection
    except Exception:
        pass
    try:
        scene = bpy.context.scene
        if scene is not None:
            return scene.collection
    except Exception:
        pass
    return None


def asset_key(name: str, path: str = "") -> str:
    """Same asset, same key, so it always returns to its own collection.

    A hash: folder names from the user's computer must not end up in shared .blend files.
    """
    norm = os.path.normpath(path).replace("\\", "/") if path else ""
    parts = norm.split("/")
    lower = [p.lower() for p in parts]
    if "online downloads" in lower:
        # One package folder, whichever file or quality inside it was imported
        folder = "/".join(lower[: lower.index("online downloads") + 4])
    elif os.path.splitext(norm)[1]:
        folder = "/".join(lower[:-1])
    else:
        folder = "/".join(lower)
    text = f"{folder}|{sanitize_collection_name(name).lower()}"
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def pick_color(used: Sequence[str], rng: Any = random) -> str:
    """Random colour among the least used ones: the first eight are all different."""
    counts = {tag: list(used).count(tag) for tag in COLOR_TAGS}
    fewest = min(counts.values())
    return rng.choice([tag for tag, count in counts.items() if count == fewest])


def _layer_collection(layer: Any, coll: Any) -> Optional[Any]:
    if layer.collection == coll:
        return layer
    for child in layer.children:
        found = _layer_collection(child, coll)
        if found is not None:
            return found
    return None


def _is_shown(coll: Any) -> bool:
    """False when hidden or excluded: a new asset in there would be invisible."""
    import bpy

    if coll.hide_viewport:
        return False
    layer = _layer_collection(bpy.context.view_layer.layer_collection, coll)
    return bool(
        layer is not None
        and not layer.exclude
        and not layer.hide_viewport
        and getattr(layer, "is_visible", True)
    )


def _find_tagged(collections: Any, prop: str, value: Any) -> Optional[Any]:
    """Found by tag, not by name, so renaming a collection is fine."""
    for coll in collections:
        if coll.library is None and coll.get(prop) == value and _is_shown(coll):
            return coll
    return None


def _ual_root() -> Any:
    """This scene's ``UAL Assets`` collection, created when needed."""
    import bpy

    scene = bpy.context.scene.collection
    root = _find_tagged(scene.children_recursive, ROOT_PROP, True)
    if root is None:
        root = bpy.data.collections.new(ROOT_NAME)
        root[ROOT_PROP] = True
        scene.children.link(root)
    return root


def organize_imported_objects(
    objects: Sequence[Any],
    *,
    name: str,
    path: str = "",
    group: bool = True,
    color: bool = True,
) -> Optional[Any]:
    """Move imported objects into the collection of their asset.

    ``group``: ``UAL Assets`` > asset name, and the same asset goes back to the same
    collection. Off: a new collection under the active one, every time.
    ``color``: give a new collection its own Outliner colour.

    Returns the collection, or None when there is nothing to organize.
    Main-thread only (touches ``bpy.data.collections``).
    """
    import bpy

    from .megascans_billboard import filter_alive_objects

    survivors: List[Any] = filter_alive_objects(list(objects or []))
    if not survivors:
        return None

    parent = _ual_root() if group else _active_parent_collection()
    if parent is None:
        parent = bpy.context.scene.collection
    key = asset_key(name, path)
    coll = _find_tagged(parent.children_recursive, ASSET_PROP, key) if group else None
    if coll is None:
        coll = bpy.data.collections.new(sanitize_collection_name(name))
        coll[ASSET_PROP] = key
        if color:
            coll.color_tag = pick_color([c.color_tag for c in parent.children])
        try:
            parent.children.link(coll)
        except RuntimeError:  # e.g. the active collection comes from a linked file
            bpy.context.scene.collection.children.link(coll)

    for obj in survivors:
        try:
            # Link first: an object must never be left without any collection
            if obj.name not in coll.objects:
                coll.objects.link(obj)
            for other in list(obj.users_collection):
                if other != coll:
                    other.objects.unlink(obj)
        except Exception:
            continue
    return coll
