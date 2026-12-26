# ##### BEGIN GPL LICENSE BLOCK #####
#  SPDX-License-Identifier: GPL-3.0-or-later
# ##### END GPL LICENSE BLOCK #####
"""Cached update-check state for Preferences UI (mirrors online_health)."""

from __future__ import annotations

import time
from typing import Any, Dict, Optional

from .release_client import UpdateCheckResult

_STATE: Dict[str, Any] = {
    "checking": False,
    "installing": False,
    "checked_at": 0.0,
    "result": None,  # dict snapshot of UpdateCheckResult
    "summary": "",
    "installed_version": "",  # applied this session, waiting for a restart
    "install_error": "",
}


def get_cached_state() -> Dict[str, Any]:
    return {
        "checking": bool(_STATE.get("checking")),
        "installing": bool(_STATE.get("installing")),
        "checked_at": float(_STATE.get("checked_at") or 0),
        "result": dict(_STATE["result"]) if isinstance(_STATE.get("result"), dict) else None,
        "summary": str(_STATE.get("summary") or ""),
        "installed_version": str(_STATE.get("installed_version") or ""),
        "install_error": str(_STATE.get("install_error") or ""),
    }


def clear_cached_state() -> None:
    _STATE["checking"] = False
    _STATE["installing"] = False
    _STATE["checked_at"] = 0.0
    _STATE["result"] = None
    _STATE["summary"] = ""
    _STATE["installed_version"] = ""
    _STATE["install_error"] = ""


def set_checking(active: bool) -> None:
    _STATE["checking"] = bool(active)


def store_result(result: UpdateCheckResult) -> None:
    _STATE["checking"] = False
    _STATE["checked_at"] = time.time()
    _STATE["result"] = {
        "product": result.product,
        "channel": result.channel,
        "current_version": result.current_version,
        "latest_version": result.latest_version,
        "update_available": result.update_available,
        "download_available": result.download_available,
        "force_update": result.force_update,
        "message": result.message,
        "release_notes": result.release_notes,
        "download_page_url": result.download_page_url,
        "ok": result.ok,
        "error": result.error,
        "artifact_url": result.artifact_url,
        "artifact_filename": result.artifact_filename,
        "artifact_sha256": result.artifact_sha256 or result.release_sha256,
    }
    if not result.ok:
        _STATE["summary"] = result.message
    elif result.force_update or result.update_available:
        _STATE["summary"] = result.message or f"Update available: {result.latest_version}"
    else:
        _STATE["summary"] = result.message or "Up to date"


def set_installing(active: bool) -> None:
    _STATE["installing"] = bool(active)


def finish_install(version: str = "", error: str = "") -> None:
    """Record how an install ended; the new version loads after a restart."""
    _STATE["installing"] = False
    _STATE["installed_version"] = str(version or "")
    _STATE["install_error"] = str(error or "")


def is_installing() -> bool:
    return bool(_STATE.get("installing"))


def set_summary(text: str) -> None:
    _STATE["summary"] = str(text or "")


def summarize_cached() -> str:
    return str(_STATE.get("summary") or "")


def update_install_offered(state: Optional[Dict[str, Any]] = None) -> bool:
    """True when cached check found a newer version and install may proceed."""
    st = state if isinstance(state, dict) else get_cached_state()
    if st.get("checking") or st.get("installing") or st.get("installed_version"):
        return False
    result = st.get("result")
    if not isinstance(result, dict) or not result.get("ok"):
        return False
    return bool(result.get("update_available"))


DEFAULT_AUTO_CHECK_INTERVAL_SEC = 6 * 3600  # 6 hours
RETRY_FAILED_CHECK_SEC = 15 * 60  # started offline: do not wait 6 hours
_auto_check_scheduled_at = 0.0


def update_check_is_stale(min_interval_sec: float = DEFAULT_AUTO_CHECK_INTERVAL_SEC) -> bool:
    checked = float(_STATE.get("checked_at") or 0)
    if checked <= 0:
        return True
    result = _STATE.get("result")
    if not (isinstance(result, dict) and result.get("ok")):
        min_interval_sec = min(float(min_interval_sec), RETRY_FAILED_CHECK_SEC)
    return (time.time() - checked) >= float(min_interval_sec)


def maybe_schedule_update_check(
    *,
    min_interval_sec: float = DEFAULT_AUTO_CHECK_INTERVAL_SEC,
) -> bool:
    """Background Check for Updates at most once per interval (no modal / no toast spam)."""
    global _auto_check_scheduled_at
    if _STATE.get("checking") or _STATE.get("installing") or _STATE.get("installed_version"):
        return False
    if not update_check_is_stale(min_interval_sec):
        return False
    now = time.time()
    if now - float(_auto_check_scheduled_at or 0) < 30.0:
        return False
    try:
        import bpy
    except Exception:
        return False
    if not getattr(bpy.app, "online_access", True):
        return False

    try:
        from . import preferences
        from . import release_client
        from . import tasks_queue
        from .ui_strings import ADDON_VERSION, friendly_error
    except Exception:
        return False

    prefs = preferences._get_prefs()
    api_base = ""
    channel = "stable"
    if prefs:
        api_base = str(getattr(prefs, "releases_api_base_url", "") or "").strip()
        channel = str(getattr(prefs, "release_channel", "stable") or "stable")
    if not api_base:
        try:
            from . import config as ual_config

            api_base = str(ual_config.DEFAULT_UPDATES_API_BASE or "").strip()
        except Exception:
            return False
    if not api_base:
        return False

    _auto_check_scheduled_at = now
    set_checking(True)

    def work() -> None:
        result = None
        err = ""
        try:
            result = release_client.check_for_update(api_base, ADDON_VERSION, channel)
        except Exception as exc:  # noqa: BLE001
            err = friendly_error(exc)

        def done() -> None:
            if err:
                set_checking(False)
                _STATE["checked_at"] = time.time()
                set_summary(err[:120])
            elif result is not None:
                store_result(result)
            try:
                for window in bpy.context.window_manager.windows:
                    for area in window.screen.areas:
                        area.tag_redraw()
            except Exception:
                pass

        try:
            tasks_queue.add_task(done)
        except Exception:
            done()

    try:
        tasks_queue.run_in_background(work)
        return True
    except Exception:
        set_checking(False)
        return False


# --- Telling the user (sidebar button + one message a day) ---

_NOTICE_FIRST_SEC = 20.0  # let Blender's splash screen and the file load first
_NOTICE_TICK_SEC = 30.0
# Never pop up over something the user is dragging or painting
_BUSY_OPERATORS = (
    "TRANSFORM_OT", "SCULPT_OT", "PAINT_OT", "GPENCIL_OT", "GREASE_PENCIL_OT", "MESH_OT",
    "CURVE_OT", "VIEW3D_OT", "VIEW2D_OT", "WM_OT", "NODE_OT", "UAL_OT_asset_drag_drop", "UAL_OT_drop_import",
)


def highlights(notes: str, limit: int = 4) -> list:
    """The first plain lines of the release notes, without Markdown."""
    out = []
    skipping = False
    for raw in str(notes or "").splitlines():
        line = raw.strip()
        if line.startswith("#"):
            skipping = "compatib" in line.lower()
            continue
        if skipping or not line or line.startswith(("<!--", "**Full Changelog", "**Note")):
            continue
        text = line.lstrip("-*• ").replace("**", "").replace("`", "").strip()
        if text:
            out.append(text if len(text) <= 80 else text[:79].rstrip() + "…")
        if len(out) >= limit:
            break
    return out


def notice_version(cfg: Optional[Dict[str, Any]]) -> str:
    """New version the user wants to hear about, else ''."""
    if not update_install_offered():
        return ""
    cfg = cfg or {}
    result = _STATE["result"]
    version = str(result.get("latest_version") or "")
    if not (cfg.get("releases") or {}).get("notify", True):
        return ""
    if (cfg.get("ui") or {}).get("update_skipped_version") == version:
        return ""
    return version


def prompt_due(cfg: Optional[Dict[str, Any]], today: str) -> str:
    """Version to show a message for now, else '' (at most once a day)."""
    version = notice_version(cfg)
    if version and ((cfg or {}).get("ui") or {}).get("update_prompted") != f"{version} {today}":
        return version
    return ""


def remember(**values: str) -> None:
    """Main thread: store notice choices in settings.json."""
    from . import config as ual_config
    from . import preferences

    cfg = preferences.prefs_to_config()
    cfg.setdefault("ui", {}).update(values)
    ual_config.save_config(cfg, cfg["cache_dir"])
    preferences.invalidate_active_config_cache()


def _user_is_busy(window: Any) -> bool:
    import bpy

    try:
        if bpy.app.is_job_running("RENDER") or window.screen.is_animation_playing:
            return True
        return any(
            str(op.bl_idname).startswith(_BUSY_OPERATORS)
            for op in getattr(window, "modal_operators", ())
        )
    except Exception:
        return True


def show_notice() -> bool:
    """Main thread: open the update message over a 3D View. False when it cannot now."""
    import bpy

    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type != "VIEW_3D":
                continue
            region = next((r for r in area.regions if r.type == "WINDOW"), None)
            if region is None or _user_is_busy(window):
                continue
            try:
                with bpy.context.temp_override(window=window, area=area, region=region):
                    bpy.ops.ual.update_notice("INVOKE_DEFAULT")
                return True
            except Exception:
                return False
    return False


def _notice_tick() -> float:
    """Keeps checking while Blender stays open, and shows the message when one is due."""
    try:
        from . import preferences

        maybe_schedule_update_check()
        today = time.strftime("%Y-%m-%d")
        version = prompt_due(preferences.load_active_config(), today)
        if version and show_notice():
            remember(update_prompted=f"{version} {today}")
    except Exception as exc:  # noqa: BLE001 - never stop the timer
        from .diagnostics_redact import format_logged_error

        print(format_logged_error(exc, label="update notice"))
    return _NOTICE_TICK_SEC


def register() -> None:
    import bpy

    if bpy.app.background:
        return
    if not bpy.app.timers.is_registered(_notice_tick):
        bpy.app.timers.register(_notice_tick, first_interval=_NOTICE_FIRST_SEC, persistent=True)


def unregister() -> None:
    import bpy

    if bpy.app.timers.is_registered(_notice_tick):
        bpy.app.timers.unregister(_notice_tick)
