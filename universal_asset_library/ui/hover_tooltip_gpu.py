# ##### BEGIN GPL LICENSE BLOCK #####
#  SPDX-License-Identifier: GPL-3.0-or-later
# ##### END GPL LICENSE BLOCK #####
"""GPU floating hover tooltip for N-panel browse (BlenderKit-style).

Draws over the 3D View WINDOW region via ``POST_PIXEL`` — never inserts
UILayout chrome into the N-panel (no grid shift / flicker).
"""

from __future__ import annotations

from typing import Optional, Tuple

import bpy

from ..hover_hit import fit_preview_size, npanel_tooltip_rect

_draw_handle = None


def _tooltip_size_px() -> float:
    try:
        from . import hover_preview

        return float(hover_preview._preview_size())
    except Exception:
        return 320.0


def _tile_center_y_ui(hover_index: int, hit: dict) -> Optional[float]:
    """Return hovered tile centre Y in UI-region coords, or None."""
    if not hit or int(hover_index) < 0:
        return None
    offset = max(0, int(hit.get("index_offset") or 0))
    local = int(hover_index) - offset
    count = int(hit.get("count") or 0)
    if local < 0 or local >= count:
        return None
    cols = max(1, int(hit.get("cols") or 1))
    cell_h = float(hit.get("cell_h") or 1.0)
    top = float(hit.get("first_row_top") or 0.0)
    mode = str(hit.get("mode") or "grid")
    if mode == "list":
        return top - (local + 0.5) * cell_h
    row = local // cols
    return top - (row + 0.5) * cell_h


def _find_view3d_regions(context) -> Tuple[Optional[object], Optional[object]]:
    """Return ``(window_region, ui_region)`` for the VIEW_3D under the cursor.

    Falls back to the first VIEW_3D when mouse position is unavailable.
    """
    screen = getattr(context, "screen", None)
    if screen is None:
        return None, None

    mouse_x = mouse_y = None
    try:
        from . import hover_preview

        if getattr(hover_preview, "_cursor_valid", False):
            mouse_x = int(getattr(hover_preview, "_cursor_x", 0) or 0)
            mouse_y = int(getattr(hover_preview, "_cursor_y", 0) or 0)
    except Exception:
        mouse_x = mouse_y = None

    first: Tuple[Optional[object], Optional[object]] = (None, None)
    for area in screen.areas:
        if area.type != "VIEW_3D":
            continue
        window_region = None
        ui_region = None
        for region in area.regions:
            if region.type == "WINDOW":
                window_region = region
            elif region.type == "UI":
                ui_region = region
        if window_region is None:
            continue
        if first[0] is None:
            first = (window_region, ui_region)
        if mouse_x is None or mouse_y is None:
            continue
        if (
            int(window_region.x) <= mouse_x < int(window_region.x) + int(window_region.width)
            and int(window_region.y) <= mouse_y < int(window_region.y) + int(window_region.height)
        ):
            return window_region, ui_region
        # Cursor may sit in the N-panel UI strip of this area
        if ui_region is not None and (
            int(ui_region.x) <= mouse_x < int(ui_region.x) + int(ui_region.width)
            and int(ui_region.y) <= mouse_y < int(ui_region.y) + int(ui_region.height)
        ):
            return window_region, ui_region
    return first


def _draw_callback():
    """POST_PIXEL: floating preview when N-panel hover is armed."""
    try:
        from . import hover_preview
        from . import gpu_overlay_draw as bar_draw
        from ..hover_preview_data import hover_tooltip_chrome_height
    except Exception:
        return

    if not hover_preview.hover_card_is_ready():
        return
    try:
        context = bpy.context
    except Exception:
        return

    window_region, ui_region = _find_view3d_regions(context)
    if window_region is None:
        return
    # The handler runs for every 3D View — draw only beside the hovered sidebar
    region = getattr(context, "region", None)
    if region is not None and region.as_pointer() != window_region.as_pointer():
        return
    if not hover_preview.cursor_is_in_window(context):
        return

    data = hover_preview.resolve_current_preview(context)
    if data is None:
        return

    hit = getattr(hover_preview, "_grid_hit", None) or {}
    hover_index = int(hover_preview._hover_index)
    if hover_index < 0:
        hover_index = int(data.get("index", -1))
    tile_cy = _tile_center_y_ui(hover_index, hit)
    if tile_cy is None:
        # Hovered absolute index is outside the visible window (e.g. mid-scroll
        # before remap) — do not draw a floating preview for a ghost tile.
        if hit:
            return
        tile_cy = float(ui_region.height) * 0.5 if ui_region else float(window_region.height) * 0.5

    details = list(data.get("details") or [])
    scale = hover_preview._ui_unit(context) / 20.0
    footer_h = float(hover_tooltip_chrome_height(len(details) or 1)) * scale
    chrome = footer_h + bar_draw.PREVIEW_STATUS_BAND * scale
    ui_x = float(ui_region.x) if ui_region else float(window_region.x + window_region.width)
    ui_y = float(ui_region.y) if ui_region else float(window_region.y)
    tx, ty, tw, th = npanel_tooltip_rect(
        region_width=float(window_region.width),
        region_height=float(window_region.height),
        ui_region_x=ui_x,
        window_region_x=float(window_region.x),
        window_region_y=float(window_region.y),
        ui_region_y=ui_y,
        tile_center_y_ui=float(tile_cy),
        size=fit_preview_size(
            _tooltip_size_px(),
            avail_w=ui_x - float(window_region.x) - 16.0,
            avail_h=float(window_region.height) - 16.0,
            chrome_height=chrome,
        ),
        chrome_height=chrome,
    )
    try:
        status = hover_preview.preview_status_label(context)
    except Exception:
        status = "Hover · click name to select"
    pin = "Pinned · " if hover_preview.is_pinned() else ""
    bar_draw.draw_preview_card(
        tx,
        ty,
        tw,
        th,
        image_path=(data.get("thumb_path") or "").strip(),
        name=pin + (data.get("name") or "Asset"),
        details=details,
        status=status,
        footer_h=footer_h,
        scale=scale,
        auth_gated=bool(data.get("auth_gated")),
    )


def ensure_handler() -> None:
    """Install the POST_PIXEL draw handler if missing."""
    global _draw_handle
    if _draw_handle is not None:
        return
    try:
        _draw_handle = bpy.types.SpaceView3D.draw_handler_add(
            _draw_callback, (), "WINDOW", "POST_PIXEL"
        )
    except Exception:
        _draw_handle = None


def remove_handler() -> None:
    """Remove the POST_PIXEL draw handler."""
    global _draw_handle
    if _draw_handle is None:
        return
    try:
        bpy.types.SpaceView3D.draw_handler_remove(_draw_handle, "WINDOW")
    except Exception:
        pass
    _draw_handle = None


def tag_window_redraw(context=None) -> None:
    """Redraw 3D View WINDOW regions so the tooltip appears/disappears."""
    try:
        ctx = context or bpy.context
        for area in ctx.screen.areas:
            if area.type == "VIEW_3D":
                area.tag_redraw()
    except Exception:
        pass
