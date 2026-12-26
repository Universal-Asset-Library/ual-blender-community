# ##### BEGIN GPL LICENSE BLOCK #####
#  SPDX-License-Identifier: GPL-3.0-or-later
# ##### END GPL LICENSE BLOCK #####
"""Pure drop-placement math (no bpy) — unit-testable.

These helpers never write Blender's 3D cursor; callers must not mutate
``scene.cursor`` from drop preview either.
"""

from __future__ import annotations

import math
from typing import List, Optional, Sequence, Tuple

Vec3 = Tuple[float, float, float]
UP: Vec3 = (0.0, 0.0, 1.0)


def _dot(a: Sequence[float], b: Sequence[float]) -> float:
    return float(a[0]) * b[0] + float(a[1]) * b[1] + float(a[2]) * b[2]


def _sub(a: Sequence[float], b: Sequence[float]) -> Vec3:
    return (float(a[0]) - b[0], float(a[1]) - b[1], float(a[2]) - b[2])


def _cross(a: Sequence[float], b: Sequence[float]) -> Vec3:
    return (
        float(a[1]) * b[2] - float(a[2]) * b[1],
        float(a[2]) * b[0] - float(a[0]) * b[2],
        float(a[0]) * b[1] - float(a[1]) * b[0],
    )


def _unit(v: Sequence[float], fallback: Vec3 = UP) -> Vec3:
    length = _dot(v, v) ** 0.5
    if length < 1e-12:
        return fallback
    return (float(v[0]) / length, float(v[1]) / length, float(v[2]) / length)


def ground_plane_intersection(
    ray_origin: Sequence[float],
    ray_direction: Sequence[float],
    *,
    z: float = 0.0,
) -> Optional[Vec3]:
    """Intersect a view ray with the horizontal plane at ``z`` (world).

    Returns ``(x, y, z)`` when the hit is in front of the ray origin, else None.
    """
    ox, oy, oz = float(ray_origin[0]), float(ray_origin[1]), float(ray_origin[2])
    dx, dy, dz = float(ray_direction[0]), float(ray_direction[1]), float(ray_direction[2])
    if abs(dz) < 1e-8:
        return None
    t = (z - oz) / dz
    if t <= 0.0:
        return None
    return (ox + dx * t, oy + dy * t, oz + dz * t)


def facing_normal(normal: Sequence[float], view_direction: Sequence[float]) -> Vec3:
    """Unit normal on the side the user sees (meshes can have flipped faces)."""
    n = _unit(normal)
    if _dot(n, view_direction) > 0.0:
        return (-n[0], -n[1], -n[2])
    return n


def snap_on_plane(point: Sequence[float], normal: Sequence[float], step: float) -> Vec3:
    """Round ``point`` to the grid without leaving the surface plane.

    The axis the surface faces most is solved from the plane, so a snapped floor
    drop keeps its height and a snapped wall drop stays on the wall.
    """
    p = [float(c) for c in point]
    if step <= 0.0:
        return (p[0], p[1], p[2])
    n = _unit(normal)
    axis = max(range(3), key=lambda i: abs(n[i]))
    moved = 0.0
    for i in range(3):
        if i == axis:
            continue
        snapped = round(p[i] / step) * step
        moved += n[i] * (snapped - p[i])
        p[i] = snapped
    p[axis] -= moved / n[axis]
    return (p[0], p[1], p[2])


def tangent_axes(normal: Sequence[float]) -> Tuple[Vec3, Vec3]:
    """Two unit axes on the surface; ``t1 x t2`` points along ``normal``."""
    n = _unit(normal)
    helper = (1.0, 0.0, 0.0) if abs(n[0]) < 0.9 else (0.0, 1.0, 0.0)
    t1 = _unit(_cross(_cross(n, helper), n))
    return t1, _cross(n, t1)


def surface_samples(
    center: Sequence[float], normal: Sequence[float], radius: float, count: int = 8
) -> List[Vec3]:
    """Points in a ring around ``center`` on the surface plane."""
    t1, t2 = tangent_axes(normal)
    out = []
    for i in range(count):
        c, s = math.cos(math.tau * i / count), math.sin(math.tau * i / count)
        out.append(tuple(float(center[k]) + radius * (c * t1[k] + s * t2[k]) for k in range(3)))
    return out


def fit_surface(
    center: Sequence[float],
    normal: Sequence[float],
    ring: Sequence[Optional[Sequence[float]]],
) -> Tuple[Vec3, Vec3]:
    """Average the surface under an asset: ``(location, normal)``.

    ``ring`` holds the surface points found around ``center`` in order, ``None``
    where there is no surface (table edge). One face of a rough terrain can point
    anywhere; the average follows the slope the asset really sits on. On a bump the
    location sinks to the average height so the asset does not float at its edges.
    """
    n = _unit(normal)
    c = (float(center[0]), float(center[1]), float(center[2]))
    total = [0.0, 0.0, 0.0]
    for i, point in enumerate(ring):
        nxt = ring[(i + 1) % len(ring)]
        if point is None or nxt is None:
            continue
        part = _cross(_sub(point, c), _sub(nxt, c))
        total = [total[k] + part[k] for k in range(3)]
    fitted = _unit(total, n)
    if _dot(fitted, n) < 0.2:
        fitted = n
    found = [p for p in ring if p is not None]
    if not found:
        return c, fitted
    sink = min(0.0, sum(_dot(_sub(p, c), fitted) for p in found) / len(found))
    return tuple(c[k] + fitted[k] * sink for k in range(3)), fitted


# Assets much taller than wide (trees, lamps, people) would fall over
_TALL_RATIO = 1.5


def is_tall(size: Sequence[float]) -> bool:
    return float(size[2]) > _TALL_RATIO * max(float(size[0]), float(size[1]), 1e-9)


def placement_matrix(
    anchor: Sequence[float],
    location: Sequence[float],
    normal: Sequence[float] = UP,
    spin: float = 0.0,
    scale: float = 1.0,
) -> Tuple[Tuple[float, float, float, float], ...]:
    """World matrix that moves ``anchor`` to ``location`` with +Z along ``normal``.

    Uses the shortest turn from +Z, so an asset on flat ground keeps its heading.
    ``spin`` (radians) turns the asset around its own up axis first.
    """
    x, y, z = _unit(normal)
    if z < -0.999999:
        tilt = ((1.0, 0.0, 0.0), (0.0, -1.0, 0.0), (0.0, 0.0, -1.0))
    else:
        k = 1.0 / (1.0 + z)
        tilt = (
            (1.0 - x * x * k, -x * y * k, x),
            (-x * y * k, 1.0 - y * y * k, y),
            (-x, -y, z),
        )
    c, s = math.cos(spin), math.sin(spin)
    rows = []
    for i in range(3):
        r = tilt[i]
        row = [(r[0] * c + r[1] * s) * scale, (r[1] * c - r[0] * s) * scale, r[2] * scale]
        rows.append((*row, float(location[i]) - _dot(row, anchor)))
    rows.append((0.0, 0.0, 0.0, 1.0))
    return tuple(rows)


# Public API — never includes cursor writes
__all__ = (
    "is_tall",
    "UP",
    "facing_normal",
    "fit_surface",
    "ground_plane_intersection",
    "placement_matrix",
    "snap_on_plane",
    "surface_samples",
    "tangent_axes",
)
