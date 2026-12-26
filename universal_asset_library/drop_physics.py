# ##### BEGIN GPL LICENSE BLOCK #####
#  SPDX-License-Identifier: GPL-3.0-or-later
# ##### END GPL LICENSE BLOCK #####
"""Rigid-body drop of assets onto a still scene (pure — no bpy).

Only the dropped assets move, and each is reduced to about a hundred contact
points, so the cost does not depend on its detail and nothing is added to the
user's scene (no rigid body world, cache, keyframes or timeline).

``cast(start, end)`` is the only link to the scene: first surface between two
world points as ``(point, normal)``, or ``None``.
"""

from __future__ import annotations

import math
import random
from typing import Callable, List, Optional, Sequence, Tuple

Vec3 = Tuple[float, float, float]
Cast = Callable[[Vec3, Vec3], Optional[Tuple[Sequence[float], Sequence[float]]]]

STEP_S = 1.0 / 240.0
FRICTION = 0.6
BOUNCE = 0.3
_ROLL_DRAG = 0.03  # share of its weight that slows rolling, like soil or carpet
_ITERATIONS = 8
_MAX_CONTACTS = 16
_REST_S = 0.25
_CALM_AFTER_S = 5.0  # still moving by then: drain the energy faster
_MAX_S = 10.0


def _dot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _cross(a, b):
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def _add(a, b, k=1.0):
    return (a[0] + b[0] * k, a[1] + b[1] * k, a[2] + b[2] * k)


def _apply(m, v):
    return (_dot(m[0], v), _dot(m[1], v), _dot(m[2], v))


def _turned(rot, w, dt):
    """``rot`` after turning at angular velocity ``w`` for ``dt``."""
    speed = math.sqrt(_dot(w, w))
    angle = speed * dt
    if angle < 1e-9:
        return rot
    x, y, z = (c / speed for c in w)
    c, s = math.cos(angle), math.sin(angle)
    k = 1.0 - c
    turn = (
        (c + x * x * k, x * y * k - z * s, x * z * k + y * s),
        (y * x * k + z * s, c + y * y * k, y * z * k - x * s),
        (z * x * k - y * s, z * y * k + x * s, c + z * z * k),
    )
    # Work on the columns (body axes) and square them up, or rounding shears the asset
    ax, ay = (_apply(turn, (rot[0][i], rot[1][i], rot[2][i])) for i in (0, 1))
    n = math.sqrt(_dot(ax, ax))
    ax = (ax[0] / n, ax[1] / n, ax[2] / n)
    ay = _add(ay, ax, -_dot(ax, ay))
    n = math.sqrt(_dot(ay, ay))
    ay = (ay[0] / n, ay[1] / n, ay[2] / n)
    az = _cross(ax, ay)
    return tuple((ax[i], ay[i], az[i]) for i in range(3))


class DropBody:
    """One falling asset. ``points`` are world-space surface points at the start."""

    def __init__(self, points: Sequence[Vec3], cast: Cast, *, gravity: float = 9.81):
        lo = [min(p[i] for p in points) for i in range(3)]
        hi = [max(p[i] for p in points) for i in range(3)]
        self.start: Vec3 = tuple((lo[i] + hi[i]) * 0.5 for i in range(3))
        self.size = max(max(hi[i] - lo[i] for i in range(3)), 1e-6)
        # Paper-thin assets still need a body to touch the ground with
        thin = 0.01 * self.size
        half = [max((hi[i] - lo[i]) * 0.5, thin) for i in range(3)]
        self._arms: List[Vec3] = []
        for p in points:
            arm = [p[i] - self.start[i] for i in range(3)]
            for i in range(3):
                if half[i] <= thin:
                    arm[i] = thin
                    self._arms.append(tuple(arm))
                    arm[i] = -thin
            self._arms.append(tuple(arm))
        self._cast = cast
        self.reach = max(math.sqrt(_dot(a, a)) for a in self._arms)
        self._gravity = gravity
        # Between a solid box and a solid ellipsoid of the same size; mass is 1
        sq = [(2.0 * h) ** 2 for h in half]
        self._inv_inertia = [16.0 / (sq[(i + 1) % 3] + sq[(i + 2) % 3]) for i in range(3)]
        self._calm = 0.05 * math.sqrt(gravity * self.size)
        self.pos: Vec3 = self.start
        self.rot = ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0))
        self.vel: Vec3 = (0.0, 0.0, 0.0)
        self.spin: Vec3 = (0.0, 0.0, 0.0)
        self.time = 0.0
        self.touched = False
        self.done = False
        self._still = 0.0
        self._leaning_on: List["DropBody"] = []
        # Other dropped assets close enough to touch: ``(body, cast)``
        self.neighbours: List[Tuple["DropBody", Cast]] = []
        # Many copies: test points in turns, except those that touched last time
        self.take_turns = False
        self._turn = 0
        self._touching: set = set()

    def matrix(self):
        """4x4 world move from the starting pose to the current one."""
        shift = _add(self.pos, _apply(self.rot, self.start), -1.0)
        return (
            *((*self.rot[i], shift[i]) for i in range(3)),
            (0.0, 0.0, 0.0, 1.0),
        )

    def _surface_speed(self, arm, other) -> Vec3:
        """Velocity of what is touched. Two moving assets meet halfway (equal weight)."""
        if other is None or other.done:
            return (0.0, 0.0, 0.0)
        mine = _add(self.vel, _cross(self.spin, arm))
        there = _add(_add(self.pos, arm), other.pos, -1.0)
        theirs = _add(other.vel, _cross(other.spin, there))
        return tuple((mine[i] + theirs[i]) * 0.5 for i in range(3))

    def _contacts(self, dt: float, every: bool = False) -> list:
        """Points inside something: ``(arm, normal, depth, its velocity)``."""
        found = []
        self._leaning_on = []
        speed = math.sqrt(_dot(self.vel, self.vel))
        touching, self._touching = self._touching, set()
        self._turn += 1
        turns = 4 if self.take_turns and not every and (not touching or speed * dt < 0.0125 * self.size) else 1
        for index, body_arm in enumerate(self._arms):
            if turns > 1 and (index + self._turn) % turns and index not in touching:
                continue
            arm = _apply(self.rot, body_arm)
            # Skip the far side: it cannot be touching anything new
            if arm[2] > 0.0 and _dot(arm, self.vel) <= 0.3 * speed * self.size * 0.5:
                continue
            end = _add(self.pos, arm)
            hits = [(self._cast(self.pos, end), None)]
            for other, cast in self.neighbours:
                gap = _add(end, other.pos, -1.0)
                if _dot(gap, gap) < other.reach**2:
                    hits.append((cast(self.pos, end), other))
            for hit, other in hits:
                if hit is None:
                    continue
                point, normal = hit
                if _dot(normal, arm) > 0.0:
                    normal = (-normal[0], -normal[1], -normal[2])
                depth = _dot(_add(point, end, -1.0), normal)
                if depth > 0.0:
                    self._touching.add(index)
                    found.append((arm, tuple(normal), depth, self._surface_speed(arm, other)))
                    if other is not None and other not in self._leaning_on:
                        self._leaning_on.append(other)
        if found and turns > 1 and not touching:
            return self._contacts(dt, every=True)  # first touch: now look at every point
        if len(found) > _MAX_CONTACTS:
            # Deepest first, then an even spread, so flat undersides stay supported
            found.sort(key=lambda c: -c[2])
            step = len(found) / _MAX_CONTACTS
            found = [found[int(i * step)] for i in range(_MAX_CONTACTS)]
        return found

    def step(self, dt: float = STEP_S) -> None:
        if self.done:
            return
        self.time += dt
        self.vel = (self.vel[0], self.vel[1], self.vel[2] - self._gravity * dt)
        contacts = self._contacts(dt)
        if contacts:
            self.touched = True
            self._solve(contacts, dt)
            self._drag(contacts, dt)
        self._move(dt)
        speed_sq = _dot(self.vel, self.vel) + _dot(self.spin, self.spin) * (self.size * 0.5) ** 2
        self._still = self._still + dt if contacts and speed_sq < self._calm**2 else 0.0
        # Never freeze on top of something that is still on the move
        settled = all(o.done or o._still >= _REST_S for o in self._leaning_on)
        self.done = (self._still >= _REST_S and settled) or self.time >= _MAX_S

    def _solve(self, contacts, dt) -> None:
        """Impulses that stop the asset sinking in, with friction and bounce."""
        rot, inv = self.rot, self._inv_inertia
        world_inv = [
            tuple(sum(rot[i][k] * inv[k] * rot[j][k] for k in range(3)) for j in range(3))
            for i in range(3)
        ]
        slop = 0.002 * self.size
        rows = []
        for arm, n, depth, ground in contacts:
            lever = _cross(arm, n)
            turn = _apply(world_inv, lever)
            hit_speed = _dot(_add(_add(self.vel, _cross(self.spin, arm)), ground, -1.0), n)
            target = -BOUNCE * hit_speed if hit_speed < -8.0 * self._calm else 0.0
            push = min(0.15 * max(depth - slop, 0.0) / dt, 4.0 * math.sqrt(self._gravity * self.size))
            rows.append([arm, n, turn, 1.0 / (1.0 + _dot(lever, turn)), max(target, push), 0.0, (0.0,) * 3, ground])
        vel, spin = self.vel, self.spin
        for _ in range(_ITERATIONS):
            for row in rows:
                arm, n, turn, mass, target, load, grip, ground = row
                at = _add(_add(vel, _cross(spin, arm)), ground, -1.0)
                new = max(0.0, load + (target - _dot(at, n)) * mass)
                change = new - load
                row[5] = new
                vel = _add(vel, n, change)
                spin = _add(spin, turn, change)
                # Friction: cancel sliding, up to what the load allows
                at = _add(_add(vel, _cross(spin, arm)), ground, -1.0)
                slide = _add(at, n, -_dot(at, n))
                rate = math.sqrt(_dot(slide, slide))
                if rate < 1e-9:
                    continue
                way = (slide[0] / rate, slide[1] / rate, slide[2] / rate)
                lever = _cross(arm, way)
                side_mass = 1.0 / (1.0 + _dot(lever, _apply(world_inv, lever)))
                wanted = _add(grip, way, -rate * side_mass)
                length = math.sqrt(_dot(wanted, wanted))
                limit = FRICTION * new
                if length > limit:
                    k = limit / length
                    wanted = (wanted[0] * k, wanted[1] * k, wanted[2] * k)
                delta = _add(wanted, grip, -1.0)
                row[6] = wanted
                vel = _add(vel, delta)
                spin = _add(spin, _apply(world_inv, _cross(arm, delta)))
        self.vel, self.spin = vel, spin

    def _drag(self, contacts, dt) -> None:
        """Rolling costs energy too, or a round asset would never stop."""
        calm = 1.0 + max(0.0, self.time - _CALM_AFTER_S) * 4.0
        rate = math.sqrt(_dot(self.spin, self.spin))
        if rate > 0.0:
            loss = _ROLL_DRAG * calm * self._gravity / (self.size * 0.5) * 2.5 * dt
            keep = max(0.0, 1.0 - loss / rate) * max(0.0, 1.0 - 0.4 * calm * dt)
            self.spin = tuple(c * keep for c in self.spin)
        keep = max(0.0, 1.0 - 0.2 * calm * dt)
        self.vel = tuple(c * keep for c in self.vel)

    def _move(self, dt) -> None:
        end = _add(self.pos, self.vel, dt)
        hit = self._cast(self.pos, end) if end != self.pos else None
        if hit is not None:
            # Too fast for the contact points: never let the middle pass a surface
            point, n = hit
            if _dot(n, self.vel) > 0.0:
                n = (-n[0], -n[1], -n[2])
            end = _add(point, n, 0.005 * self.size)
            self.vel = _add(self.vel, n, -min(0.0, _dot(self.vel, n)))
        self.pos = end
        self.rot = _turned(self.rot, self.spin, dt)

    def run(self, out_of_time: Callable[[], bool] = lambda: False) -> None:
        """Skip ahead to the end."""
        while not self.done and not out_of_time():
            self.step()

    def land(self, casts: Sequence[Cast] = ()) -> None:
        """Out of time: straight down onto whatever is below, never left in the air.

        ``casts`` are the copies that already lie there.
        """
        x, y, z = self.pos
        gap = None
        for body_arm in self._arms:
            at = _add(self.pos, _apply(self.rot, body_arm))
            for cast in (self._cast, *casts):
                hit = cast((at[0], at[1], z), (at[0], at[1], z - 1000.0 * self.size))
                if hit is not None:
                    here = at[2] - hit[0][2]
                    gap = here if gap is None else min(gap, here)
        self.pos = (x, y, z - (gap or 0.0))
        self.vel = self.spin = (0.0, 0.0, 0.0)
        self.done = True

    def seat(self, fine_points: Sequence[Vec3]) -> None:
        """Close the last tiny gap or overlap, using many more surface points."""
        reach = 0.03 * self.size
        gap = None
        for p in fine_points:
            at = _add(self.pos, _apply(self.rot, _add(p, self.start, -1.0)))
            hit = self._cast(_add(at, (0.0, 0.0, reach)), _add(at, (0.0, 0.0, -reach)))
            if hit is not None:
                here = at[2] - hit[0][2]
                gap = here if gap is None else min(gap, here)
        if gap is not None:
            self.pos = _add(self.pos, (0.0, 0.0, -gap))


def scatter_layout(
    count: int, size: float, spread: float, vary: float, rng: random.Random, *, turn: bool = True
):
    """Where each copy starts: ``(x, y, turn, scale)`` around the drop point.

    A jittered sunflower spiral: even cover, no visible rows, first copy in the middle.
    ``vary`` 0 keeps one size; ``turn`` False keeps one direction.
    """
    gap = 0.62 * 1.1 * (1.0 + 0.5 * vary) * size * spread
    out = []
    for i in range(max(1, count)):
        away, angle = gap * math.sqrt(i), i * 2.399963
        jitter = 0.25 * gap if i else 0.0
        out.append((
            away * math.cos(angle) + rng.uniform(-jitter, jitter),
            away * math.sin(angle) + rng.uniform(-jitter, jitter),
            rng.uniform(0.0, math.tau) if turn else 0.0,
            1.0 + rng.uniform(-vary, vary),
        ))
    return out


def stack_heights(places: Sequence[Tuple[float, float, float]], lifts: Sequence[float]):
    """Raise copies that would start inside an earlier one: ``places`` is (x, y, radius)."""
    done: List[Tuple[float, float, float, float]] = []
    for (x, y, radius), z in zip(places, lifts):
        moved = True
        while moved:
            moved = False
            for ox, oy, oz, other in done:
                need = (radius + other) ** 2 - (x - ox) ** 2 - (y - oy) ** 2
                if need > 0.0 and (z - oz) ** 2 < need * 0.999:
                    z = oz + math.sqrt(need)
                    moved = True
        done.append((x, y, z, radius))
    return [d[2] for d in done]


def link_neighbours(bodies: Sequence[DropBody], cast_for: Callable[[DropBody], Cast], margin: float):
    """Refresh who can touch whom during the next few steps."""
    for body in bodies:
        body.neighbours = []
        if body.done:
            continue
        for other in bodies:
            if other is not body:
                gap = _add(body.pos, other.pos, -1.0)
                if _dot(gap, gap) < (body.reach + other.reach + margin) ** 2:
                    body.neighbours.append((other, cast_for(other)))
