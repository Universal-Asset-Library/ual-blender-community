# ##### BEGIN GPL LICENSE BLOCK #####
#  SPDX-License-Identifier: GPL-3.0-or-later
# ##### END GPL LICENSE BLOCK #####
"""Poly Haven connector."""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.parse
import urllib.request
from typing import Dict, List, Optional, Sequence, Tuple

from ..download_options import pick_resolution
from ..download_utils import stream_download_file
from ..http_ssl import urlopen
from .base import AssetResult, AssetSource, SearchResults

API_BASE = "https://api.polyhaven.com"
USER_AGENT = "UniversalAssetLibrary-Blender/0.1"

TYPE_MAP = {"0": "hdri", "1": "texture", "2": "mesh"}
# First one is what "Auto" uses
_FORMATS = {"hdri": ("hdr", "exr"), "texture": ("jpg", "png", "exr"), "mesh": ("gltf",)}

_CATALOG: Optional[dict] = None
_CATALOG_AT = 0.0
_CATALOG_TTL = 10 * 60
_CATALOG_LOCK = threading.Lock()


def _assets_catalog() -> dict:
    """Memoize GET /assets — Type/query changes stay client-side after first fetch."""
    global _CATALOG, _CATALOG_AT
    now = time.time()
    with _CATALOG_LOCK:
        if _CATALOG is not None and (now - _CATALOG_AT) < _CATALOG_TTL:
            return _CATALOG
    data = _http_json(f"{API_BASE}/assets")
    if isinstance(data, dict) and data:
        with _CATALOG_LOCK:
            _CATALOG = data
            _CATALOG_AT = time.time()
        return data
    with _CATALOG_LOCK:
        return _CATALOG if isinstance(_CATALOG, dict) else {}


def _http_json(url: str, params: Optional[Dict[str, str]] = None) -> dict:
    query = urllib.parse.urlencode(params or {})
    full = f"{url}?{query}" if query else url
    req = urllib.request.Request(full, headers={"User-Agent": USER_AGENT})
    with urlopen(req, timeout=30) as resp:
        raw = resp.read().decode("utf-8", errors="ignore")
    return json.loads(raw) if raw else {}


class PolyHavenSource(AssetSource):
    source_id = "polyhaven"
    display_name = "Poly Haven"

    def search(self, query: str, category: Optional[str] = None, page: int = 1, page_size: int = 50, **kwargs) -> SearchResults:
        from ..search_text import (
            asset_matches_query,
            normalize_search_query,
            sort_assets_by_query,
        )

        data = _assets_catalog()
        items: List[AssetResult] = []
        q = normalize_search_query(query)
        for asset_id, meta in (data or {}).items():
            if not isinstance(meta, dict):
                continue
            name = str(meta.get("name") or asset_id)
            tags = list(meta.get("tags") or [])
            cats = list(meta.get("categories") or [])
            if q and not asset_matches_query(
                q, name=name, asset_id=asset_id, tags=tags, categories=cats
            ):
                continue
            atype = TYPE_MAP.get(str(meta.get("type")), "mesh")
            cat = str(category or "").strip().lower()
            if cat in ("hdris", "hdri") and atype != "hdri":
                continue
            if cat in ("models", "mesh", "model") and atype != "mesh":
                continue
            if cat in ("textures", "texture", "material", "materials") and atype not in (
                "texture",
                "material",
                "material_set",
            ):
                continue
            # Bunny CDN optimizer — sized thumbs stay under the download cap
            # (full /thumbs/{id}.png is often >1–2 MiB and was silently rejected).
            thumb = (
                f"https://cdn.polyhaven.com/asset_img/thumbs/{asset_id}.png"
                f"?width=512&height=512"
            )
            items.append(
                AssetResult(
                    source_id=self.source_id,
                    asset_id=asset_id,
                    name=name,
                    asset_type=atype,
                    thumb_url=thumb,
                    license_name="CC0",
                    categories=cats,
                    tags=tags,
                    resolutions=["1k", "2k", "4k", "8k"],
                    formats=list(_FORMATS[atype]),
                )
            )
        if q:
            items = sort_assets_by_query(items, q)
        start = max(0, (page - 1) * page_size)
        page_items = items[start : start + page_size]
        return SearchResults(items=page_items, has_more=start + page_size < len(items), total_count=len(items))

    def download(self, asset: AssetResult, resolution: Optional[str], fmt: Optional[str], dest_folder: str, **kwargs) -> str:
        os.makedirs(dest_folder, exist_ok=True)
        files = _http_json(f"{API_BASE}/files/{asset.asset_id}") or {}
        if asset.asset_type == "hdri":
            tier, entry, got = _pick_file(files.get("hdri"), resolution, fmt, ("hdr", "exr"))
            if entry:
                out = os.path.join(dest_folder, _url_name(entry["url"], f"{asset.asset_id}.hdr"))
                stream_download_file(entry["url"], out)
                _note_delivered(asset, tier, got)
                return out
        elif asset.asset_type == "texture":
            delivered = None
            for map_name, tiers in files.items():
                # Two normal maps that differ only in the green channel: one is enough
                if map_name == "nor_dx" and isinstance(files.get("nor_gl"), dict):
                    continue
                tier, entry, got = _pick_file(tiers, resolution, fmt, ("jpg", "png", "exr"))
                if entry:
                    stream_download_file(
                        entry["url"], os.path.join(dest_folder, _url_name(entry["url"], map_name))
                    )
                    if delivered is None or map_name == "Diffuse":
                        delivered = (tier, got)
            if delivered:
                _note_delivered(asset, *delivered)
                return dest_folder
        else:
            tier, node, got = _pick_file(files.get("gltf"), resolution, "gltf", ("gltf",))
            if node:
                root = os.path.abspath(dest_folder)
                stream_download_file(
                    node["url"], os.path.join(root, _url_name(node["url"], f"{asset.asset_id}.gltf"))
                )
                for rel, meta in (node.get("include") or {}).items():
                    target = os.path.normpath(os.path.join(root, rel))
                    if not (isinstance(meta, dict) and meta.get("url")):
                        continue
                    if not target.startswith(root + os.sep):
                        continue
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    stream_download_file(meta["url"], target)
                _note_delivered(asset, tier, got)
                # Return the package folder so staging keeps glTF bins/textures together
                return dest_folder
        raise RuntimeError(f"No downloadable files for Poly Haven asset {asset.asset_id}")


def _url_name(url: str, fallback: str) -> str:
    return os.path.basename(urllib.parse.urlparse(url).path) or fallback


def _pick_file(
    tiers, resolution: Optional[str], fmt: Optional[str], formats: Sequence[str]
) -> Tuple[str, Optional[dict], str]:
    """``(size, file, format)`` closest to the wish from ``{size: {format: {url}}}``.

    The first entry of ``formats`` is used when the wish does not exist.
    """
    usable: Dict[str, Dict[str, dict]] = {}
    for tier, block in (tiers.items() if isinstance(tiers, dict) else ()):
        if not isinstance(block, dict):
            continue
        found = {
            f: block[f] for f in formats if isinstance(block.get(f), dict) and block[f].get("url")
        }
        if found:
            usable[str(tier)] = found
    tier = pick_resolution(list(usable), resolution or "1k")
    if not tier:
        return "", None, ""
    wish = (fmt or "").strip().lower()
    got = wish if wish in usable[tier] else next(iter(usable[tier]))
    return tier, usable[tier][got], got


def _note_delivered(asset: AssetResult, tier: str, fmt: str) -> None:
    asset.metadata["actual_quality"] = tier
    asset.metadata["actual_format"] = fmt
