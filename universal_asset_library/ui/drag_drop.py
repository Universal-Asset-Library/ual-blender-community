# ##### BEGIN GPL LICENSE BLOCK #####
#  SPDX-License-Identifier: GPL-3.0-or-later
# ##### END GPL LICENSE BLOCK #####
"""Drag-into-scene (BlenderKit-inspired) + file browser drop import.

BlenderKit: GPU thumb follows cursor, Esc cancels, release to drop.
UAL: modal Drop into Scene with square cursor ghost + status text; Esc cancels;
LMB **release** confirms import. Materials/textures assign to the raycast-hit
mesh; meshes place at the hit / ground point under the mouse — the scene
**3D cursor is never moved** during drop. Online assets reuse a matching library
copy when present (else download with the shared progress bar). Grid captions
also start this modal after a short drag threshold (see ``ual.select_*_index``).
"""

from __future__ import annotations

import math
import os

import bpy
import gpu
from gpu_extras.batch import batch_for_shader

from .icons import ACTION_ICONS, MATERIAL_DROP_TYPES, canonical_import_type

from .. import download_progress
from .. import download_utils
from .. import import_routing
from .. import online_download
from .. import paths
from .. import tasks_queue
from .. import thumbnails
from ..drop_placement import (
    UP,
    facing_normal,
    fit_surface,
    ground_plane_intersection,
    snap_on_plane,
    surface_samples,
)
from ..indexer import classify_path
from ..sources import get_source
from .gpu_overlay_draw import draw_rect, draw_text, fit_text
from .operators import (
    _cfg,
    _ensure_progress_timer,
    _report_error,
    _set_status,
    _ui,
    sync_download_progress_to_ui,
)
from ..ui_strings import MSG_ONLINE_ACCESS, friendly_error, import_failure_message

try:
    import blf
except ImportError:  # pragma: no cover
    blf = None

# Active Drop modal (for cancel_all_interactions / unregister)
_active_drag_op = None
# Drops released while still downloading: they wait in the background for the file
_waiting_drops: list = []
# UNIFORM_COLOR builtin is stable for the drag ghost — look up once, not per frame.
_ghost_shader = None
# Progress markers for waiting drops (one shared draw handler)
_waiting_draw_handle = None
# Ground further than this many view distances away is "at the horizon"
_MAX_GROUND_DISTANCE = 20.0
_TURN_STEP = math.radians(45.0)
_DROP_KEYS = "Shift tilt/upright · Ctrl grid · R turn · Esc cancel"


def cancel_waiting_drops() -> None:
    """Stop background drops (add-on disable). Their modals end on the next event."""
    for op in list(_waiting_drops):
        try:
            op._cancelled = True
            if op._task_id:
                download_progress.request_cancel(op._task_id)
            op._cleanup(bpy.context)
        except Exception:
            pass
    _waiting_drops.clear()
    _sync_waiting_draw_handler()


def _can_place_now(context) -> bool:
    """False while the user is mid-transform or outside Object Mode.

    A waiting drop imports from a timer, so it must not interrupt other work.
    """
    if getattr(context, "mode", "OBJECT") != "OBJECT":
        return False
    try:
        running = [str(op.bl_idname) for op in context.window.modal_operators]
    except Exception:
        return True
    return not any(name.startswith("TRANSFORM_OT_") for name in running)


def force_cancel_active(context=None) -> None:
    """Idempotent cancel of the Drop-into-Scene modal if running."""
    global _active_drag_op
    op = _active_drag_op
    if op is None:
        return
    ctx = context
    if ctx is None:
        try:
            ctx = bpy.context
        except Exception:
            ctx = None
    try:
        op._cancelled = True
        if getattr(op, "_task_id", ""):
            download_progress.request_cancel(op._task_id)
        if ctx is not None:
            op._cleanup(ctx)
    except Exception:
        pass
    _active_drag_op = None


def _view3d_window_under_mouse(mouse_x: int, mouse_y: int):
    """VIEW_3D WINDOW region strictly under the cursor — no fallback to another area.

    ``Region.x`` / ``Region.y`` are window-relative — hit-test the WINDOW region
    itself (not merely the parent area, which also contains TOOLS/UI/HEADER).
    """
    context = bpy.context
    screen = getattr(context, "screen", None)
    if screen is None:
        return None, None
    for area in screen.areas:
        if area.type != "VIEW_3D":
            continue
        for region in area.regions:
            if region.type != "WINDOW":
                continue
            if (
                int(region.x) <= int(mouse_x) < int(region.x) + int(region.width)
                and int(region.y) <= int(mouse_y) < int(region.y) + int(region.height)
            ):
                return area, region
    return None, None


def mouse_over_eligible_drop_view3d(mouse_x: int, mouse_y: int) -> bool:
    """True when Drop release is over a VIEW_3D WINDOW (not Outliner / other editors)."""
    from ..drag_snapshot import drop_target_is_eligible_view3d

    area, region = _view3d_window_under_mouse(mouse_x, mouse_y)
    if area is None or region is None:
        return False
    return drop_target_is_eligible_view3d(
        area_type=area.type,
        region_type=region.type,
        mouse_x=mouse_x,
        mouse_y=mouse_y,
        area_x=area.x,
        area_y=area.y,
        area_width=area.width,
        area_height=area.height,
        region_x=region.x,
        region_y=region.y,
        region_width=region.width,
        region_height=region.height,
    )


def _place_at_cursor(objects) -> None:
    cursor = bpy.context.scene.cursor.location
    _place_at_location(objects, cursor)


def _place_at_location(objects, location) -> None:
    """Place imported mesh group at a world point (feet on the surface)."""
    if not objects or location is None:
        return
    from .. import geo_import

    geo_import.place_objects_at(objects, location, snap_base=True)


def _window_to_region(area, region, mouse_x: int, mouse_y: int):
    """Convert window pixel coords → VIEW_3D region-local coords.

    Blender ``Region.x`` / ``Region.y`` are **window-relative** (not area-relative).
    Subtracting ``area.x`` again pushed the drag ghost far from the cursor.
    """
    del area  # API uses window-relative region origin only
    return int(mouse_x) - int(region.x), int(mouse_y) - int(region.y)


def _view3d_space(area):
    for sp in area.spaces:
        if sp.type == "VIEW_3D":
            return sp
    return None


def raycast_viewport_object(context, mouse_x: int, mouse_y: int, *, area=None, region=None):
    """Mesh under the mouse (material-drop target), or ``None``."""
    hit = raycast_viewport_surface(context, mouse_x, mouse_y, area=area, region=region)
    if hit is None or getattr(hit["object"], "type", "") != "MESH":
        return None
    return hit


def raycast_viewport_surface(context, mouse_x: int, mouse_y: int, *, area=None, region=None):
    """Raycast from the mouse onto any visible surface (mesh, curve, text, instance).

    Returns ``{"object", "location", "normal", "face_index", "matrix"}`` or ``None``;
    ``normal`` points at the viewer.
    Pass ``area``/``region`` when the caller already resolved the VIEW_3D WINDOW
    under the cursor (avoids a second ``screen.areas`` scan per MOUSEMOVE).
    """
    try:
        from bpy_extras import view3d_utils
    except ImportError:
        return None
    if area is None or region is None:
        area, region = _view3d_window_under_mouse(mouse_x, mouse_y)
    if area is None or region is None:
        return None
    space = _view3d_space(area)
    if space is None or space.region_3d is None:
        return None
    rx, ry = _window_to_region(area, region, mouse_x, mouse_y)
    if rx < 0 or ry < 0 or rx >= region.width or ry >= region.height:
        return None
    coord = (float(rx), float(ry))
    rv3d = space.region_3d
    view_vector = view3d_utils.region_2d_to_vector_3d(region, rv3d, coord)
    ray_origin = view3d_utils.region_2d_to_origin_3d(region, rv3d, coord)
    try:
        depsgraph = context.evaluated_depsgraph_get()
        result, location, normal, index, obj, matrix = context.scene.ray_cast(
            depsgraph, ray_origin, view_vector
        )
    except Exception:
        return None
    if not result or obj is None:
        return None
    return {
        "object": obj,
        "location": location,
        "normal": facing_normal(normal, view_vector),
        "face_index": index,
        "matrix": matrix,
    }


def _ground_plane_intersection(ray_origin, ray_direction, *, z: float = 0.0):
    """Intersect a view ray with the horizontal plane at ``z`` (world)."""
    hit = ground_plane_intersection(ray_origin, ray_direction, z=z)
    if hit is None:
        return None
    try:
        from mathutils import Vector

        return Vector(hit)
    except ImportError:
        return hit


def resolve_drop_location(context, mouse_x: int, mouse_y: int):
    """World position under the mouse for mesh placement.

    The surface under the mouse wins at any angle: falling back to Z=0 on grazing
    hits put assets under hilly terrain at eye level. Empty space uses the ground,
    unless that point is near the horizon or the view is side-on; then the asset
    lands at the depth of the view centre, where the user is looking.
    Returns ``(location_vector_or_None, hit_dict_or_None)``.
    """
    try:
        from bpy_extras import view3d_utils
        from mathutils import Vector
    except ImportError:
        return None, None
    area, region = _view3d_window_under_mouse(mouse_x, mouse_y)
    if area is None or region is None:
        return None, None
    space = _view3d_space(area)
    if space is None or space.region_3d is None:
        return None, None
    rx, ry = _window_to_region(area, region, mouse_x, mouse_y)
    if rx < 0 or ry < 0 or rx >= region.width or ry >= region.height:
        return None, None
    coord = (float(rx), float(ry))
    rv3d = space.region_3d
    view_vector = view3d_utils.region_2d_to_vector_3d(region, rv3d, coord)
    ray_origin = view3d_utils.region_2d_to_origin_3d(region, rv3d, coord)

    hit = raycast_viewport_surface(
        context, mouse_x, mouse_y, area=area, region=region
    )
    if hit and hit.get("location") is not None:
        return hit["location"], hit

    center = Vector(rv3d.view_location)
    ground = _ground_plane_intersection(ray_origin, view_vector, z=0.0)
    if ground is not None:
        far = _MAX_GROUND_DISTANCE * max(float(rv3d.view_distance), 1.0)
        if (ground - center).length <= far:
            return ground, None
    return view3d_utils.region_2d_to_location_3d(region, rv3d, coord, center), None


def _grid_step(context, area) -> float:
    """Size of one viewport grid square in Blender units."""
    try:
        space = _view3d_space(area)
        unit = float(context.scene.unit_settings.scale_length) or 1.0
        step = float(space.overlay.grid_scale_unit) / unit
        if step > 0.0:
            return step
    except Exception:
        pass
    return 1.0


def _blender_grid_snap_on(context) -> bool:
    """True when Blender's own snapping (magnet) is on and set to the grid."""
    try:
        tools = context.scene.tool_settings
        return bool(tools.use_snap) and bool({"INCREMENT", "GRID"} & set(tools.snap_elements))
    except Exception:
        return False


def _surface_under_asset(context, target: dict, radius: float):
    """``(location, normal)`` averaged over the asset's footprint on the hit object."""
    location, normal = target["location"], target["normal"]
    obj = context.scene.objects.get(target["object"]) if target["object"] else None
    if obj is None or radius <= 0.0 or not target.get("matrix"):
        return location, normal
    try:
        from mathutils import Matrix, Vector

        depsgraph = context.evaluated_depsgraph_get()
        to_world = Matrix(target["matrix"])
        to_local = to_world.inverted()
        up = Vector(normal)
        reach = radius * 0.7

        def on_surface(point):
            start = to_local @ (Vector(point) + up * reach)
            end = to_local @ (Vector(point) - up * reach)
            ray = end - start
            # The object alone is tested, so the new asset is never hit
            found, spot, _n, _i = obj.ray_cast(
                start, ray, distance=ray.length, depsgraph=depsgraph
            )
            return tuple(to_world @ spot) if found else None

        ring = [on_surface(p) for p in surface_samples(location, normal, reach)]
        middle = on_surface(location) or location  # grid snap moved it off the hit
        return fit_surface(middle, normal, ring)
    except Exception as exc:  # noqa: BLE001 — the single hit is still a good answer
        print(f"[UAL] surface fit skipped: {exc}")
        return location, normal


def _task_text(task_id: str) -> tuple:
    """``(factor, text)`` for a running download."""
    for task in download_progress.snapshot_tasks():
        if task["task_id"] == task_id:
            return download_progress.task_bar_target_factor(task)[0], download_progress.bar_text(task)
    return 1.0, "Placing…"


def _draw_target_ring(op, region) -> None:
    """Circle and up-line on the surface: shows where and at what tilt it lands."""
    target = getattr(op, "_target", None)
    if not target:
        return
    from bpy_extras import view3d_utils
    from mathutils import Vector

    rv3d = bpy.context.region_data
    if rv3d is None:
        return
    location, normal = target["location"], op._up_axis(target)
    # Constant size on screen, whatever the zoom
    size = 0.06 * float(rv3d.view_distance)
    if rv3d.is_perspective:
        eye = rv3d.view_matrix.inverted().translation
        size = 0.06 * (eye - Vector(location)).length
    tip = tuple(location[i] + normal[i] * size for i in range(3))
    points = surface_samples(location, normal, size, 32)

    def screen(point):
        return view3d_utils.location_3d_to_region_2d(region, rv3d, Vector(point))

    ring = [screen(p) for p in points]
    axis = [screen(location), screen(tip)]
    # Heading mark, so R (turn) is visible
    turn = int(round(op._spin / math.tau * 32)) % 32
    heading = [axis[0], ring[turn]]
    gpu.state.blend_set("ALPHA")
    gpu.state.line_width_set(2.0)
    shader = gpu.shader.from_builtin("UNIFORM_COLOR")
    shader.bind()
    shader.uniform_float("color", (0.89, 0.44, 0.12, 0.95))
    for line in (ring + ring[:1], axis, heading):
        if all(p is not None for p in line):
            batch_for_shader(shader, "LINE_STRIP", {"pos": [tuple(p) for p in line]}).draw(shader)
    gpu.state.line_width_set(1.0)
    gpu.state.blend_set("NONE")


def _draw_waiting_markers() -> None:
    """Name and progress at each spot where a downloading asset will appear."""
    from bpy_extras import view3d_utils
    from mathutils import Vector

    region, rv3d = bpy.context.region, bpy.context.region_data
    if region is None or rv3d is None:
        return
    for op in list(_waiting_drops):
        try:
            spot = op._placed["location"]
            pos = view3d_utils.location_3d_to_region_2d(region, rv3d, Vector(spot))
            if pos is None:
                continue
            factor, text = _task_text(op._task_id)
            x, y, w = float(pos[0]) - 80.0, float(pos[1]) + 10.0, 160.0
            draw_rect(x, y, w, 38.0, (0.1, 0.1, 0.1, 0.9))
            draw_rect(x + 6, y + 5, w - 12, 5.0, (0.25, 0.25, 0.25, 1.0))
            draw_rect(x + 6, y + 5, (w - 12) * factor, 5.0, (0.89, 0.44, 0.12, 1.0))
            draw_text(fit_text(op._asset_name, w - 12, size=11), x + 6, y + 25, size=11)
            draw_text(text, x + 6, y + 13, size=10, color=(0.75, 0.75, 0.75, 1.0))
        except Exception:
            continue


def _sync_waiting_draw_handler() -> None:
    """Draw markers only while something is waiting."""
    global _waiting_draw_handle
    if _waiting_drops and _waiting_draw_handle is None:
        _waiting_draw_handle = bpy.types.SpaceView3D.draw_handler_add(
            _draw_waiting_markers, (), "WINDOW", "POST_PIXEL"
        )
    elif not _waiting_drops and _waiting_draw_handle is not None:
        try:
            bpy.types.SpaceView3D.draw_handler_remove(_waiting_draw_handle, "WINDOW")
        except Exception:
            pass
        _waiting_draw_handle = None


def _tag_view3d_redraw(context) -> None:
    try:
        for window in context.window_manager.windows:
            for area in window.screen.areas:
                if area.type == "VIEW_3D":
                    area.tag_redraw()
    except Exception:
        pass


def _draw_drag_ghost(op) -> None:
    """POST_PIXEL: square thumb ghost stuck to the cursor (BlenderKit-style)."""
    if getattr(op, "_state", "") not in {"ready", "downloading"}:
        return
    mx = int(getattr(op, "_mouse_x", 0) or 0)
    my = int(getattr(op, "_mouse_y", 0) or 0)

    # Draw only in the VIEW_3D WINDOW currently being painted *and* under the cursor
    # (SpaceView3D handlers fire for every 3D view).
    ctx_area = getattr(bpy.context, "area", None)
    ctx_region = getattr(bpy.context, "region", None)
    if (
        ctx_area is None
        or getattr(ctx_area, "type", "") != "VIEW_3D"
        or ctx_region is None
        or getattr(ctx_region, "type", "") != "WINDOW"
    ):
        return
    if not (
        int(ctx_region.x) <= mx < int(ctx_region.x) + int(ctx_region.width)
        and int(ctx_region.y) <= my < int(ctx_region.y) + int(ctx_region.height)
    ):
        return

    try:
        _draw_target_ring(op, ctx_region)
    except Exception:
        pass
    x = mx - int(ctx_region.x)
    y = my - int(ctx_region.y)
    size = int(getattr(op, "_ghost_size", 72) or 72)
    # Keep the thumb glued to the cursor tip (small pad so the tip stays visible).
    pad = 6
    ox, oy = x + pad, y - pad - size

    try:
        gpu.state.blend_set("ALPHA")
        global _ghost_shader
        shader = _ghost_shader
        if shader is None:
            shader = gpu.shader.from_builtin("UNIFORM_COLOR")
            _ghost_shader = shader
        # Vertex coords include ox/oy (POST_PIXEL pixel space). Caching the
        # 8-vertex batches would need gpu.matrix.translate every frame and is
        # not cheaper than rebaking; the hot cost was shader.from_builtin.
        coords = (
            (ox - 2, oy - 2),
            (ox + size + 2, oy - 2),
            (ox + size + 2, oy + size + 2),
            (ox - 2, oy + size + 2),
        )
        batch = batch_for_shader(shader, "TRI_FAN", {"pos": coords})
        shader.bind()
        accent = (0.89, 0.44, 0.12, 0.95) if op._state == "ready" else (0.35, 0.55, 0.9, 0.9)
        shader.uniform_float("color", accent)
        batch.draw(shader)
        inner = (
            (ox, oy),
            (ox + size, oy),
            (ox + size, oy + size),
            (ox, oy + size),
        )
        batch = batch_for_shader(shader, "TRI_FAN", {"pos": inner})
        shader.bind()
        shader.uniform_float("color", (0.12, 0.12, 0.13, 0.92))
        batch.draw(shader)
        gpu.state.blend_set("NONE")
    except Exception:
        pass

    if blf is None:
        return
    try:
        label = getattr(op, "_asset_name", "") or "Asset"
        hint = (
            "Release to drop"
            if op._state == "ready"
            else f"{_task_text(op._task_id)[1]} · release to place here when ready"
        )
        font_id = 0
        blf.size(font_id, 12)
        blf.color(font_id, 0.95, 0.95, 0.95, 1.0)
        blf.position(font_id, ox, oy - 16, 0)
        blf.draw(font_id, label[:40])
        blf.size(font_id, 11)
        blf.color(font_id, 0.75, 0.75, 0.75, 1.0)
        blf.position(font_id, ox, oy - 32, 0)
        blf.draw(font_id, hint)
        if getattr(op, "_target", None):
            blf.position(font_id, ox, oy - 47, 0)
            blf.draw(font_id, _DROP_KEYS)
    except Exception:
        pass


class UAL_OT_drop_import(bpy.types.Operator):
    """Import filesystem path(s) via file browser."""

    bl_idname = "ual.drop_import"
    bl_label = "UAL Import From Disk"
    bl_options = {"REGISTER", "UNDO"}

    directory: bpy.props.StringProperty(subtype="DIR_PATH")
    files: bpy.props.CollectionProperty(type=bpy.types.OperatorFileListElement)
    filepath: bpy.props.StringProperty(subtype="FILE_PATH")

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        file_paths = []
        if self.files and self.directory:
            for entry in self.files:
                file_paths.append(os.path.join(self.directory, entry.name))
        elif self.filepath:
            file_paths.append(self.filepath)
        if not file_paths:
            return {"CANCELLED"}
        cfg = _cfg()
        for path in file_paths:
            try:
                result = import_routing.perform_typed_import(
                    path,
                    asset_type=classify_path(path) or None,
                    cfg=cfg,
                    place_at_origin=False,
                )
                failed = import_failure_message(result)
                if failed:
                    self.report({"ERROR"}, failed)
                    return {"CANCELLED"}
                _place_at_cursor(result.get("objects") or [])
            except Exception as exc:  # noqa: BLE001
                _report_error(self, exc)
                return {"CANCELLED"}
        return {"FINISHED"}


class UAL_OT_asset_drag_drop(bpy.types.Operator):
    """Modal drop-into-scene with BlenderKit-style cursor ghost.

    Drag from a grid tile or the toolbar drag icon, move in the 3D View,
    **release LMB** to import. Materials/textures assign to the mesh under the
    mouse (raycast). Releasing while an online asset is still downloading keeps
    that spot and frees Blender; the asset is placed when the file is ready.
    Meshes land on the surface under the cursor and follow its slope (Shift:
    upright, Ctrl: grid, R: turn), or at the world origin when that is set in
    Preferences. The scene 3D cursor is **not** moved. Esc cancels.
    """

    bl_idname = "ual.asset_drag_drop"
    bl_label = "Drop into Scene"
    bl_description = (
        "Download (if online) and drop the asset. Materials apply to the object "
        "under the mouse; meshes land on the surface you point at. "
        "Shift: tilt or upright. Ctrl: snap to grid. R: turn. Esc: cancel."
    )
    bl_options = {"REGISTER", "UNDO"}

    target_index: bpy.props.IntProperty(default=-1, options={"SKIP_SAVE", "HIDDEN"})
    target_key: bpy.props.StringProperty(default="", options={"SKIP_SAVE", "HIDDEN"})

    _timer = None
    _draw_handle = None
    _task_id = ""
    _state = "idle"  # idle | downloading | ready | done
    _local_path = ""
    _asset_type = ""
    _asset_name = ""
    _error = ""
    _cancelled = False
    _header = ""
    _mouse_x = 0
    _mouse_y = 0
    _ghost_size = 72
    _icon_id = 0
    _skip_releases = 0
    _snap = None  # immutable drag_snapshot dict
    _target = None  # where a mesh would land now (see _find_target)
    _spin = 0.0
    _shift = False
    _ctrl = False
    _align = True
    _at_origin = False
    _note = ""  # "raw isn't offered, used high"
    _last_ghost_area = None
    _placed = None  # drop target frozen on release while still downloading
    _told_waiting = False

    def invoke(self, context, event):
        global _active_drag_op
        from .. import drag_snapshot

        ui = _ui(context)
        cfg = _cfg()
        self._state = "idle"
        self._local_path = ""
        self._error = ""
        self._cancelled = False
        self._snap = None
        self._mouse_x = event.mouse_x
        self._mouse_y = event.mouse_y
        self._ghost_size = max(56, min(int((cfg.get("ui") or {}).get("thumb_size", 88) or 88), 128))
        imp = cfg.get("import") or {}
        self._target = None
        self._spin = 0.0
        self._shift = self._ctrl = False
        self._align = bool(imp.get("drop_align_to_surface", True))
        self._at_origin = imp.get("drop_placement") == "origin"
        self._note = ""
        self._last_ghost_area = None
        self._placed = None
        self._told_waiting = False
        # Toolbar button: invoke on LMB PRESS — ignore that click's RELEASE so we
        # do not instantly drop. Grid drag hands off on MOUSEMOVE — drop on RELEASE.
        self._skip_releases = (
            1 if event.type == "LEFTMOUSE" and event.value == "PRESS" else 0
        )

        if ui.scope == "online":
            if not getattr(bpy.app, "online_access", True):
                self.report({"ERROR"}, MSG_ONLINE_ACCESS)
                return {"CANCELLED"}
            if not ui.online_results:
                self.report({"ERROR"}, "Select an online asset first — click the name under the preview")
                return {"CANCELLED"}
            from .. import selection_keys

            resolved = selection_keys.resolve_online_target(
                ui,
                target_key=str(self.target_key or ""),
                target_index=int(self.target_index),
            )
            if resolved is None:
                self.report(
                    {"ERROR"},
                    "Selected online asset is no longer in results — select it again",
                )
                return {"CANCELLED"}
            _idx, item, _key = resolved
            del _idx, _key
            snap = drag_snapshot.snapshot_online_item(
                item, source_fallback=str(ui.online_source or "")
            )
            if not drag_snapshot.snapshot_is_complete(snap):
                self.report({"ERROR"}, "This result is missing download info. Search again.")
                return {"CANCELLED"}
            from ..ui_strings import source_auth_configured

            sid = (snap.get("source_id") or "").strip().lower()
            if sid in ("sketchfab", "polypizza", "fab") and not source_auth_configured(
                sid, cfg
            ):
                self.report(
                    {"WARNING"},
                    f"{sid}: sign-in required — Preferences → Online",
                )
                return {"CANCELLED"}
            self._snap = snap
            self._asset_type = snap["asset_type"]
            self._asset_name = snap["name"]
            self._icon_id = int(snap.get("icon_id") or 0) or thumbnails.placeholder_icon_id()

            # BlenderKit-style: reuse Online Downloads / cache before CDN
            from ..download_options import (
                format_is_auto,
                preferred_format_from_ui,
                preferred_resolution_from_ui,
                resolve_download_resolution,
            )

            formats_snap = list(snap.get("formats") or [])
            preferred_res = preferred_resolution_from_ui(ui, cfg)
            preferred_fmt = preferred_format_from_ui(ui, formats_snap)
            try:
                src_probe = get_source(sid)
                from ..sources.base import AssetResult

                probe = AssetResult(
                    source_id=sid,
                    asset_id=str(snap.get("asset_id") or ""),
                    name=str(snap.get("name") or ""),
                    asset_type=str(snap.get("asset_type") or "mesh"),
                    formats=list(formats_snap),
                    resolutions=list(snap.get("resolutions") or []),
                    license_name=str(snap.get("license_name") or ""),
                )
                resolved_res = resolve_download_resolution(
                    sid,
                    probe,
                    preferred_res,
                    source=src_probe,
                    fmt=preferred_fmt,
                )
            except Exception:
                resolved_res = preferred_res
            reused_path, reused_origin = online_download.find_reusable_online_asset(
                cfg,
                source_id=sid,
                asset_id=str(snap.get("asset_id") or ""),
                asset_name=str(snap.get("name") or ""),
                asset_type=str(snap.get("asset_type") or "mesh"),
                resolution=str(resolved_res or ""),
                format=str(preferred_fmt or ""),
                any_format=format_is_auto(ui),
            )
            if reused_path:
                try:
                    path = online_download.prepare_reusable_asset_for_import(
                        reused_path,
                        reused_origin,
                        cfg,
                        source_id=sid,
                        asset_name=str(snap.get("name") or ""),
                        asset_type=str(snap.get("asset_type") or "mesh"),
                        asset_id=str(snap.get("asset_id") or ""),
                        thumb_url=str(snap.get("thumb_url") or ""),
                        resolution=str(resolved_res or ""),
                        format=str(preferred_fmt or ""),
                        preview_image=str(snap.get("thumb_path") or ""),
                    )
                except Exception as exc:  # noqa: BLE001
                    _report_error(self, exc)
                    return {"CANCELLED"}
                self._local_path = path
                self._state = "ready"
                where = "already in library" if reused_origin == "library" else "cached"
                self._header = (
                    f"UAL Drop: {snap['name']} ({where}) — release LMB to drop, Esc cancel"
                )
            else:
                key = download_progress.asset_key(sid, str(snap.get("asset_id") or ""))
                if download_progress.is_downloading(key):
                    self.report({"INFO"}, f"{snap['name']} is already downloading")
                    return {"CANCELLED"}
                if not download_progress.can_start_download():
                    self.report(
                        {"WARNING"},
                        "Too many downloads at once (max 3). Wait or cancel one.",
                    )
                    return {"CANCELLED"}
                self._header = f"UAL Drop: {snap['name']} (downloading… release LMB to place when ready, Esc cancel)"
                self._start_online_download(context, cfg, snap)
        else:
            if not ui.assets:
                self.report({"ERROR"}, "Select a library asset first — click the name under the preview")
                return {"CANCELLED"}
            from .. import selection_keys

            resolved = selection_keys.resolve_library_target(
                ui,
                target_key=str(self.target_key or ""),
                target_index=int(self.target_index),
            )
            if resolved is None:
                self.report(
                    {"ERROR"},
                    "Selected library asset is missing — select it again",
                )
                return {"CANCELLED"}
            _idx, item, _key = resolved
            del _idx, _key
            snap = drag_snapshot.snapshot_library_item(item)
            if not drag_snapshot.snapshot_is_complete(snap):
                self.report({"ERROR"}, "This asset has no file path. Select it again.")
                return {"CANCELLED"}
            if not drag_snapshot.library_path_ready_for_import(snap["path"]):
                self.report({"ERROR"}, "This file is missing. Rebuild Index or download it again.")
                return {"CANCELLED"}
            self._snap = snap
            self._local_path = snap["path"]
            self._asset_type = snap["asset_type"]
            self._asset_name = snap["name"]
            self._icon_id = int(snap.get("icon_id") or 0) or thumbnails.placeholder_icon_id()
            self._state = "ready"
            self._header = f"UAL Drop: {snap['name']} — release LMB to drop, Esc cancel"

        _active_drag_op = self
        context.window_manager.modal_handler_add(self)
        self._timer = context.window_manager.event_timer_add(0.1, window=context.window)
        try:
            from . import hover_preview

            hover_preview.set_drag_modal_active(True)
        except Exception:
            pass
        self._draw_handle = bpy.types.SpaceView3D.draw_handler_add(
            _draw_drag_ghost, (self,), "WINDOW", "POST_PIXEL"
        )
        context.workspace.status_text_set(self._header)
        # Force redraw so ghost appears immediately
        for area in context.screen.areas:
            if area.type == "VIEW_3D":
                area.tag_redraw()
        return {"RUNNING_MODAL"}

    def _start_online_download(self, context, cfg, snap: dict) -> None:
        from ..online_auth import token_kwargs_for_source

        source_id = str(snap.get("source_id") or "")
        asset_id = str(snap.get("asset_id") or "")
        asset_name = str(snap.get("name") or asset_id or "Online asset")
        cache_dest = paths.source_cache_dir(cfg["cache_dir"], source_id, asset_id)
        paths.ensure_dir(cache_dest)

        token_kwargs = token_kwargs_for_source(source_id, cfg)

        task_id = download_progress.start_task(
            asset_name, phase="download", key=download_progress.asset_key(source_id, asset_id)
        )
        self._task_id = task_id
        self._state = "downloading"
        ui = _ui(context)
        ui.download_active = True
        ui.download_task_id = task_id
        _set_status(context, f"Downloading {asset_name}…", 0)
        _ensure_progress_timer()

        copy_to_library = bool((cfg.get("online") or {}).get("copy_to_library", True))
        holder = {"path": "", "error": "", "cancelled": False, "index_error": "", "note": ""}
        # Snapshot N-panel overrides on the main thread (worker must not touch RNA)
        from ..download_options import (
            preferred_format_from_ui,
            preferred_resolution_from_ui,
            resolve_download_resolution,
        )

        formats_snap = list(snap.get("formats") or [])
        preferred_res = preferred_resolution_from_ui(ui, cfg)
        preferred_fmt = preferred_format_from_ui(ui, formats_snap)
        asset_type = str(snap.get("asset_type") or "mesh")
        license_name = str(snap.get("license_name") or "")
        thumb_url = str(snap.get("thumb_url") or "")
        thumb_path = str(snap.get("thumb_path") or "")
        resolutions_snap = list(snap.get("resolutions") or [])
        asset_key = str(snap.get("key") or "")

        def work():
            download_progress.set_active_task(task_id)
            try:
                from ..sources.base import AssetResult

                asset = AssetResult(
                    source_id=source_id,
                    asset_id=asset_id,
                    name=asset_name,
                    asset_type=asset_type,
                    formats=list(formats_snap),
                    resolutions=list(resolutions_snap),
                    license_name=license_name,
                )
                src = get_source(source_id)
                fmt = preferred_fmt
                res = resolve_download_resolution(
                    source_id,
                    asset,
                    preferred_res,
                    source=src,
                    fmt=fmt,
                )
                local = src.download(asset, res, fmt, cache_dest, **token_kwargs)
                res, fmt, extras, holder["note"] = online_download.delivered_options(
                    asset.metadata, res, fmt
                )
                if download_progress.is_cancelled(task_id):
                    holder["cancelled"] = True
                    return
                if copy_to_library and local:
                    download_progress.set_phase(task_id, "save", progress=90.0)
                    preview_src = ""
                    if thumb_url:
                        from .. import thumbnails as thumbs

                        preview_src = thumbs.fetch_online_thumb_to_disk(
                            cfg["cache_dir"],
                            source_id,
                            asset_id,
                            thumb_url,
                        ) or thumb_path or ""
                    local = online_download.register_and_stage_online_download(
                        local,
                        cfg,
                        source_id=source_id,
                        asset_name=asset_name,
                        asset_type=asset_type or "mesh",
                        preview_image=preview_src,
                        asset_id=asset_id,
                        thumb_url=thumb_url,
                        resolution=str(res or ""),
                        format=str(fmt or ""),
                        extra_manifest=extras,
                    )
                holder["path"] = local
                if (cfg.get("online") or {}).get("index_downloads", True) and holder["path"]:
                    try:
                        from .. import indexer

                        indexer.scan_filesystem(
                            cfg["library_roots"],
                            cfg["cache_dir"],
                            force=True,
                            fetch_thumbs=False,
                        )
                    except Exception as exc:  # noqa: BLE001
                        # Worker-safe: do not touch bpy here. Surface on done().
                        holder["index_error"] = friendly_error(exc)
            except download_utils.DownloadCancelled:
                holder["cancelled"] = True
            except Exception as exc:  # noqa: BLE001
                holder["error"] = str(exc)
            finally:
                download_progress.set_active_task(None)

            def done():
                download_progress.finish_task(task_id)
                sync_download_progress_to_ui()
                try:
                    cancelled = holder["cancelled"] or self._cancelled
                except ReferenceError:
                    return  # Esc already ended this drag and Blender freed it
                if cancelled:
                    self._state = "done"
                    self._error = "cancelled"
                    return
                if holder["error"]:
                    self._state = "done"
                    self._error = holder["error"]
                    return
                # Reject if the user switched away from this online asset mid-download
                try:
                    live_ui = _ui(bpy.context)
                    from .. import drag_snapshot as ds

                    if live_ui is not None and asset_key and not ds.online_key_still_in_results(
                        live_ui.online_results, asset_key
                    ):
                        # Asset gone from results (new Search) — still allow drop of
                        # the downloaded file, but keep using the frozen snapshot path.
                        pass
                except Exception:
                    pass
                self._local_path = holder["path"] or ""
                self._note = holder["note"]
                self._state = "ready"
                self._header = f"UAL Drop: {asset_name} — release LMB to drop, Esc cancel"
                if self._placed is None:
                    try:
                        bpy.context.workspace.status_text_set(self._header)
                    except Exception:
                        pass
                index_msg = str(holder.get("index_error") or "").strip()
                if index_msg:
                    # Download+drop still proceed; Library grid may be stale until Rebuild Index.
                    note = "Downloaded, but the Library list didn't update. Rebuild Index."
                    try:
                        self.report({"WARNING"}, note)
                    except Exception:
                        pass
                    try:
                        _set_status(bpy.context, note, -1)
                    except Exception:
                        pass
                else:
                    try:
                        from .operators import _fill_library_list

                        _fill_library_list(bpy.context)
                    except Exception:
                        pass

            tasks_queue.add_task(done)

        tasks_queue.run_in_background(work)

    def _tag_ghost_areas(self, context) -> None:
        """Redraw only the 3D view under the cursor (and the previous one to clear)."""
        area, _region = _view3d_window_under_mouse(self._mouse_x, self._mouse_y)
        prev = self._last_ghost_area
        if prev is not None and prev != area:
            try:
                prev.tag_redraw()
            except Exception:
                pass
        if area is not None:
            try:
                area.tag_redraw()
            except Exception:
                pass
        self._last_ghost_area = area

    def _up_axis(self, target: dict):
        """Direction the asset's top points: the surface normal, or straight up."""
        upright = self._shift if self._align else not self._shift
        return UP if upright else target["normal"]

    def _find_target(self, context):
        """Where a mesh would land for the current mouse position and keys."""
        if self._at_origin or canonical_import_type(self._asset_type) != "mesh":
            return None
        location, hit = resolve_drop_location(context, self._mouse_x, self._mouse_y)
        if location is None:
            return None
        normal = tuple(hit["normal"]) if hit else UP
        location = tuple(location)
        if self._ctrl != _blender_grid_snap_on(context):
            area, _region = _view3d_window_under_mouse(self._mouse_x, self._mouse_y)
            location = snap_on_plane(location, normal, _grid_step(context, area))
        return {
            # Names / plain copies only: the object may be deleted or undone meanwhile
            "object": hit["object"].name if hit else "",
            "matrix": tuple(tuple(row) for row in hit["matrix"]) if hit else None,
            "location": location,
            "normal": normal,
        }

    def _refresh_target(self, context) -> None:
        self._target = self._find_target(context)
        self._tag_ghost_areas(context)

    def _place_mesh(self, context, objs, target) -> None:
        """Stand the imported meshes on ``target`` (its tilt and turn included)."""
        from .. import geo_import

        up = self._up_axis(target)
        location = target["location"]
        fitted, normal = _surface_under_asset(
            context, target, geo_import.footprint_radius(objs)
        )
        if up is not UP:
            location, up = fitted, normal
        geo_import.place_objects_at(objs, location, normal=up, spin=self._spin)

    def _modal_waiting(self, context, event):
        """Already released: never block input, just place the asset when it is ready."""
        if self._cancelled:
            self._cleanup(context)
            return {"CANCELLED"}
        if event.type != "TIMER":
            return {"PASS_THROUGH"}
        if self._state == "downloading":
            _tag_view3d_redraw(context)  # move the progress marker
            return {"PASS_THROUGH"}
        if self._state == "done":
            self._cleanup(context)
            if self._error and self._error != "cancelled":
                msg = friendly_error(self._error)
                _set_status(context, msg)
                self.report({"ERROR"}, msg)
            return {"CANCELLED"}
        if not _can_place_now(context):
            if not self._told_waiting:
                self._told_waiting = True
                _set_status(
                    context, f"{self._asset_name} is ready — return to Object Mode to place it"
                )
            return {"PASS_THROUGH"}
        return self._confirm_import(context)

    def _place_when_ready(self, context) -> None:
        """Freeze the drop target under the mouse and give the viewport back."""
        hit = raycast_viewport_object(context, self._mouse_x, self._mouse_y)
        location, _hit = resolve_drop_location(context, self._mouse_x, self._mouse_y)
        target = self._find_target(context)
        if target:
            location = target["location"]
        elif self._at_origin and canonical_import_type(self._asset_type) == "mesh":
            location = (0.0, 0.0, 0.0)
        # Names / plain copies only: the object may be deleted or undone meanwhile
        self._placed = {
            "object": hit["object"].name if hit else "",
            "face_index": hit.get("face_index") if hit else None,
            "location": tuple(location) if location is not None else None,
            "target": target,
        }
        _waiting_drops.append(self)
        _sync_waiting_draw_handler()
        self._end_drag_ui(context)

    def modal(self, context, event):
        if self._placed is not None:
            return self._modal_waiting(context, event)

        keys = (bool(getattr(event, "shift", False)), bool(getattr(event, "ctrl", False)))
        if keys != (self._shift, self._ctrl):
            self._shift, self._ctrl = keys
            self._refresh_target(context)
        if event.type == "R" and self._target:
            if event.value == "PRESS":
                self._spin = (self._spin + _TURN_STEP) % math.tau
                self._tag_ghost_areas(context)
            return {"RUNNING_MODAL"}

        if event.type == "MOUSEMOVE":
            self._mouse_x = event.mouse_x
            self._mouse_y = event.mouse_y
            # Preview drop point via ghost only — do not move scene.cursor
            self._refresh_target(context)
            return {"RUNNING_MODAL"}

        if event.type == "ESC" and event.value == "PRESS":
            self._cancelled = True
            if self._task_id:
                download_progress.request_cancel(self._task_id)
            self._cleanup(context)
            self.report({"WARNING"}, "Drop cancelled")
            return {"CANCELLED"}

        if event.type == "TIMER":
            if self._state == "downloading":
                sync_download_progress_to_ui()
            if self._state == "done":
                self._cleanup(context)
                if self._error and self._error != "cancelled":
                    self.report({"ERROR"}, friendly_error(self._error))
                    return {"CANCELLED"}
                if self._error == "cancelled":
                    return {"CANCELLED"}
            return {"PASS_THROUGH"}

        # BlenderKit-style: drop on button release (works after drag-from-grid)
        if event.type == "LEFTMOUSE" and event.value == "RELEASE":
            if self._skip_releases > 0:
                self._skip_releases -= 1
                return {"RUNNING_MODAL"}
            if self._state in {"ready", "downloading"}:
                if not mouse_over_eligible_drop_view3d(self._mouse_x, self._mouse_y):
                    self._cancelled = True
                    if self._task_id:
                        download_progress.request_cancel(self._task_id)
                    self._cleanup(context)
                    self.report(
                        {"WARNING"},
                        "Drop cancelled — release over a 3D View (not Outliner/Properties)",
                    )
                    return {"CANCELLED"}
                if self._state == "ready":
                    return self._confirm_import(context)
                self._place_when_ready(context)
                return {"RUNNING_MODAL"}

        # Orbit / zoom / keys stay live while downloading; only the drop click is ours
        if self._state == "downloading" and event.type == "LEFTMOUSE":
            return {"RUNNING_MODAL"}

        return {"PASS_THROUGH"}

    def _confirm_import(self, context):
        from .. import drag_snapshot
        from .. import geo_import

        cfg = _cfg()
        snap = self._snap or {}
        path = self._local_path or str(snap.get("path") or "")
        if not path:
            self._cleanup(context)
            self.report({"ERROR"}, "Nothing to drop — select an asset first")
            return {"CANCELLED"}
        if not drag_snapshot.library_path_ready_for_import(path):
            self._cleanup(context)
            self.report({"ERROR"}, "This file is missing. Rebuild Index or download it again.")
            return {"CANCELLED"}
        # Online: allow drop even if a new Search cleared the grid — we already
        # downloaded using the frozen snapshot. Library keys must still match path.
        try:
            atype_hint = import_routing.resolve_effective_asset_type(
                path,
                self._asset_type or snap.get("asset_type") or "",
            )
            if not atype_hint:
                atype_hint = canonical_import_type(classify_path(path) or "")
            is_material = atype_hint in MATERIAL_DROP_TYPES
            placed = self._placed
            if placed is not None:
                target = None
                face_index = None
                spot = placed["target"]
                if is_material and placed["object"]:
                    target = context.scene.objects.get(placed["object"])
                    face_index = placed["face_index"] if target is not None else None
                if target is None:
                    # The selection may have changed while waiting — never assign to it
                    cfg = {
                        **cfg,
                        "import": {
                            **(cfg.get("import") or {}),
                            "apply_material_to_selected": False,
                        },
                    }
            elif is_material:
                hit = raycast_viewport_object(context, self._mouse_x, self._mouse_y)
                target = hit.get("object") if hit else None
                face_index = hit.get("face_index") if hit else None
                spot = None
            else:
                target = None
                face_index = None
                spot = self._find_target(context)
            result = import_routing.perform_typed_import(
                path,
                asset_type=atype_hint or None,
                cfg=cfg,
                target_object=target if is_material else None,
                face_index=face_index if is_material else None,
                place_at_origin=False,
                asset_name=str(
                    self._asset_name or snap.get("name") or ""
                ),
            )
            if not result.get("ok"):
                self._cleanup(context)
                err = result.get("error") or "Drop import failed"
                _set_status(context, err)
                self.report({"ERROR"}, err)
                return {"CANCELLED"}
            objs = result.get("objects") or []
            if objs and not is_material:
                from ..megascans_billboard import filter_alive_objects

                objs = filter_alive_objects(objs)
                if spot:
                    self._place_mesh(context, objs, spot)
                else:
                    geo_import.place_at_world_origin(objs, snap_base=True)
            atype = canonical_import_type(
                result.get("asset_type") or atype_hint or self._asset_type
            )
            if atype in MATERIAL_DROP_TYPES:
                if result.get("material") is None:
                    _set_status(context, "No PBR maps found in this package", -1)
                    self.report(
                        {"WARNING"},
                        "No PBR maps found — check the download folder / source",
                    )
                elif target is not None:
                    _set_status(context, f"Material applied to {target.name}", -1)
                    self.report({"INFO"}, f"Material applied to {target.name}")
                else:
                    _set_status(context, "Material built (select a mesh to assign)", -1)
                    self.report({"INFO"}, "Material built — select a mesh or drop onto one")
            else:
                if not spot:
                    where = "at the world origin"
                elif spot["object"]:
                    where = f"on {spot['object']}"
                else:
                    where = "on the ground"
                msg = f"Placed {self._asset_name or 'asset'} {where}"
                if self._note:
                    msg += f" ({self._note})"
                _set_status(context, msg, -1)
                self.report({"INFO"}, msg)
        except Exception as exc:  # noqa: BLE001
            self._cleanup(context)
            _report_error(self, exc)
            return {"CANCELLED"}
        self._cleanup(context)
        return {"FINISHED"}

    def _cleanup(self, context):
        """End the gesture: timer, ghost, hover state, status text."""
        if self._timer is not None:
            try:
                context.window_manager.event_timer_remove(self._timer)
            except Exception:
                pass
            self._timer = None
        if self in _waiting_drops:
            # Drag UI already ended on release; a newer drag may own it now
            _waiting_drops.remove(self)
            _sync_waiting_draw_handler()
            _tag_view3d_redraw(context)
            return
        self._end_drag_ui(context)

    def _end_drag_ui(self, context):
        global _active_drag_op
        if self._draw_handle is not None:
            try:
                bpy.types.SpaceView3D.draw_handler_remove(self._draw_handle, "WINDOW")
            except Exception:
                pass
            self._draw_handle = None
        try:
            from . import hover_preview

            # Always clear on teardown (cancel / success / error) — ending drag
            # must not unmask a selection-armed GPU tooltip over the viewport.
            hover_preview.set_drag_modal_active(False)
            hover_preview.clear_hover_target()
        except Exception:
            pass
        try:
            context.workspace.status_text_set(None)
        except Exception:
            pass
        try:
            for area in context.screen.areas:
                if area.type == "VIEW_3D":
                    area.tag_redraw()
        except Exception:
            pass
        if _active_drag_op is self:
            _active_drag_op = None


class UAL_MT_pie(bpy.types.Menu):
    bl_label = "UAL"
    bl_idname = "UAL_MT_pie"

    def draw(self, context):
        layout = self.layout
        pie = layout.menu_pie()
        pie.operator("ual.import_selected", icon=ACTION_ICONS["import"])
        pie.operator("ual.asset_drag_drop", icon=ACTION_ICONS["drop"])
        pie.operator("ual.material_blend_create", icon=ACTION_ICONS.get("material_blend", "NODE_MATERIAL"))
        pie.operator("ual.online_search", icon=ACTION_ICONS["search"])
        pie.operator("ual.drop_import", icon=ACTION_ICONS["drop_from_disk"])
        pie.operator("ual.download_cancel", icon=ACTION_ICONS["cancel"])


addon_keymaps = []


def register():
    bpy.utils.register_class(UAL_OT_drop_import)
    bpy.utils.register_class(UAL_OT_asset_drag_drop)
    bpy.utils.register_class(UAL_MT_pie)
    wm = bpy.context.window_manager
    kc = wm.keyconfigs.addon
    if kc:
        km = kc.keymaps.new(name="3D View", space_type="VIEW_3D")
        kmi = km.keymap_items.new("wm.call_menu_pie", "A", "PRESS", ctrl=True, shift=True)
        kmi.properties.name = "UAL_MT_pie"
        addon_keymaps.append((km, kmi))


def unregister():
    force_cancel_active(None)
    cancel_waiting_drops()
    for km, kmi in addon_keymaps:
        km.keymap_items.remove(kmi)
    addon_keymaps.clear()
    bpy.utils.unregister_class(UAL_MT_pie)
    bpy.utils.unregister_class(UAL_OT_asset_drag_drop)
    bpy.utils.unregister_class(UAL_OT_drop_import)
