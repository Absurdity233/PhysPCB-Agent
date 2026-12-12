"""Decode V3 contour paths and derived POURED layers in PCB coordinates (mil)."""

from __future__ import annotations

import math
from functools import lru_cache

from shapely import build_area
from shapely.errors import GEOSException
from shapely.geometry import LineString, MultiLineString, Polygon
from shapely.geometry.base import BaseGeometry
from shapely.ops import unary_union

XY = tuple[float, float]
Ring = tuple[XY, ...]
CHORD_ERROR_MIL = 0.01
CLOSE_TOL_MIL = 1e-7


def _number(value) -> float:
    if type(value) not in (float, int) or not math.isfinite(value):
        raise ValueError("Expected finite coordinate")
    return float(value)


def _arc(start: XY, end: XY, sweep: float) -> list[XY]:
    """Signed central angle in degrees, positive counterclockwise in PCB Y-up."""
    if not 0 < abs(sweep) < 360 or start == end:
        raise ValueError("Ambiguous circular arc")
    theta = math.radians(sweep)
    dx, dy = end[0] - start[0], end[1] - start[1]
    k = 0.5 / math.tan(theta / 2)
    cx, cy = start[0] + dx / 2 - k * dy, start[1] + dy / 2 + k * dx
    r = math.hypot(start[0] - cx, start[1] - cy)
    # Sagitta bound, with an additional angular limit for very small radii.
    angle = min(math.pi / 12, 4 * math.asin(math.sqrt(min(1, CHORD_ERROR_MIL / (2 * r)))))
    count = max(1, math.ceil(abs(theta) / angle))
    if count > 8192:
        raise ValueError("Arc exceeds supported resolution")
    a0 = math.atan2(start[1] - cy, start[0] - cx)
    return [(cx + r * math.cos(a0 + theta * i / count),
             cy + r * math.sin(a0 + theta * i / count)) for i in range(1, count)] + [end]


def path_points(seq, *, scale: float = 1.0, closed: bool = True) -> Ring:
    def point(index):
        return _number(seq[index]) * scale, _number(seq[index + 1]) * scale

    if seq[0] == "R":
        if len(seq) not in (5, 7) or not closed:
            raise ValueError("Unsupported rectangle")
        x, y = point(1)
        w, h = point(3)
        angle, radius = point(5) if len(seq) == 7 else (0, 0)
        if angle or radius < 0 or radius * 2 > min(w, h):
            raise ValueError("Unsupported rectangle orientation or radius")
        if radius == 0:
            return ((x, y), (x + w, y), (x + w, y - h), (x, y - h), (x, y))
        left, right, top, bottom = x, x + w, y, y - h
        seq = [left + radius, top, "L", right - radius, top, "ARC", -90, right, top - radius,
               "L", right, bottom + radius, "ARC", -90, right - radius, bottom,
               "L", left + radius, bottom, "ARC", -90, left, bottom + radius,
               "L", left, top - radius, "ARC", -90, left + radius, top]
        scale = 1.0

    points = [point(0)]
    i = 2
    while i < len(seq):
        if seq[i] == "ARC":
            points.extend(_arc(points[-1], point(i + 2), _number(seq[i + 1])))
            i += 4
        else:
            if seq[i] == "L":
                i += 1
            p = point(i)
            if p != points[-1]:
                points.append(p)
            i += 2
    if closed:
        if len(points) < 4 or math.dist(points[0], points[-1]) > CLOSE_TOL_MIL:
            raise ValueError("Open pour contour")
        points[-1] = points[0]
    elif len(points) < 2:
        raise ValueError("Empty thermal spoke")
    return tuple(points)


@lru_cache(maxsize=64)
def ring_area(rings: tuple[Ring, ...]) -> BaseGeometry:
    """Build nested rings by parity. Never repair invalid contours into copper."""
    if not rings:
        return Polygon()
    if any(len(ring) < 4 or ring[0] != ring[-1] for ring in rings):
        return Polygon()
    try:
        lines = MultiLineString(rings)
        if not lines.is_simple or any(not line.is_ring for line in lines.geoms):
            return Polygon()
        area = build_area(lines)
    except (GEOSException, ValueError):
        return Polygon()
    return area if area.is_valid else Polygon()


def _sequences(path):
    if not isinstance(path, list) or not path:
        raise ValueError("Empty path")
    return path if isinstance(path[0], list) else [path]


def _rings(geom: BaseGeometry) -> tuple[Ring, ...]:
    polys = (geom,) if isinstance(geom, Polygon) else geom.geoms
    return tuple(tuple(ring.coords) for poly in polys for ring in (poly.exterior, *poly.interiors))


@lru_cache(maxsize=32)
def _decode(fills: tuple, scale: float) -> tuple[Ring, ...]:
    parts = []
    for solid, width, path in fills:
        if solid is True:
            area = ring_area(tuple(path_points(seq, scale=scale) for seq in path))
            if area.is_empty:
                raise ValueError("Invalid solid pour")
            parts.append(area)
        elif solid is False and width > 0:
            for seq in path:
                spoke = LineString(path_points(seq, scale=scale, closed=False))
                parts.append(spoke.buffer(width * scale / 2))
        else:
            raise ValueError("Unsupported pour primitive")
    if not parts:
        return ()
    return _rings(unary_union(parts))


def decode_poured(entries: list[dict]) -> list[list[XY]]:
    """Native ID-bearing pourFill uses 10 mil per unit, explicit fixture paths use mil."""
    if not entries:
        return []
    try:
        units = {10.0 if entry.get("id") else 1.0 for entry in entries}
        if len(units) != 1:
            return []
        fills = tuple((e.get("fill"), _number(e.get("strokeWidth", 0)),
                       tuple(tuple(seq) for seq in _sequences(e.get("path")))) for e in entries)
        return [list(ring) for ring in _decode(fills, units.pop())]
    except (GEOSException, ValueError, TypeError, IndexError, ArithmeticError, AttributeError):
        return []
