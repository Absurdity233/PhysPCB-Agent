"""Locally refined Cartesian finite volumes clipped to the copper domain.

Lengths are in mil. A sheet of unit sheet conductance has transmissibility
face_width / normal_distance at each interior face. Both incident volumes
share one face, including at transitions to a finer local grid.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Sequence

import numpy as np
import shapely as shp
from scipy.sparse import csr_matrix
from scipy.sparse.csgraph import connected_components
from shapely.geometry.base import BaseGeometry


@dataclass(frozen=True)
class Mesh:
    cells: np.ndarray
    centers: np.ndarray
    areas: np.ndarray
    edges: np.ndarray
    _tree: shp.STRtree = field(repr=False)

    def contact_weights(self, shape: BaseGeometry) -> dict[int, float]:
        """Actual area of contact within each control volume, in square mil."""
        if shape.is_empty:
            return {}
        ids = np.sort(self._tree.query(shape, predicate="intersects"))
        weights = shp.area(shp.intersection(self.cells[ids], shape))
        return {int(i): float(w) for i, w in zip(ids, weights) if w > 0.0}


def _faces(cells: np.ndarray, centers: np.ndarray, tree: shp.STRtree) -> np.ndarray:
    bounds = shp.bounds(cells)
    i, j = tree.query(cells)
    dx, dy = (np.minimum(bounds[i, 2:], bounds[j, 2:]) - np.maximum(bounds[i, :2], bounds[j, :2])).T
    # Keep only shared sides. Corner contacts carry no flux.
    vertical = (dx == 0) & (dy > 0)
    adjacent = (i < j) & (vertical | ((dy == 0) & (dx > 0)))
    i, j = i[adjacent], j[adjacent]
    axis = (~vertical[adjacent]).astype(int)
    width = np.maximum(dx[adjacent], dy[adjacent])
    # On cut faces a bounding box may span a void.
    full = shp.area(cells) == np.prod(bounds[:, 2:] - bounds[:, :2], axis=1)
    cut = ~full[i] | ~full[j]
    if np.any(cut):
        width[cut] = shp.length(shp.intersection(cells[i[cut]], cells[j[cut]]))
    distance = np.abs(centers[i, axis] - centers[j, axis])
    keep = width > 0
    if np.any(distance[keep] <= 0.0):
        raise ValueError("Degenerate finite-volume cell spacing")
    edges = np.column_stack((i, j, width, distance))[keep]
    return edges[np.lexsort((edges[:, 1], edges[:, 0]))]


def _clip(domain: BaseGeometry, bounds: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Clip a batch of boxes, with a separate volume for each disconnected piece."""
    boxes = shp.box(*bounds.T)
    full = shp.covers(domain, boxes)
    cut = np.flatnonzero(~full & shp.intersects(domain, boxes))
    if not len(cut):
        return boxes[full], bounds[full], np.zeros(full.sum(), dtype=bool)
    if len(cut) < 100 or shp.get_num_coordinates(domain) < 1000:
        parts = shp.intersection(boxes[cut], domain)
    else:
        # Localize expensive overlays on large planes perforated by via fields.
        # Leave a full cell of padding to avoid clipping an interior face twice.
        patches = bounds[cut]
        size = np.max(patches[:, 2:] - patches[:, :2])
        keys = np.floor((patches[:, :2] - patches[:, :2].min(axis=0)) / (16 * size))
        _, group = np.unique(keys, axis=0, return_inverse=True)
        group = group.reshape(-1)
        parts = np.empty(len(cut), dtype=object)
        for index in range(int(group.max()) + 1):
            ids = group == index
            a, b = patches[ids, :2].min(axis=0) - size
            c, d = patches[ids, 2:].max(axis=0) + size
            local = domain.intersection(shp.box(a, b, c, d))
            parts[ids] = shp.intersection(boxes[cut[ids]], local)
    pieces, parent = shp.get_parts(parts, return_index=True)
    # A geometry collection from a clipped polygon can itself include a MultiPolygon.
    while np.any(shp.get_type_id(pieces) >= 6):
        pieces, index = shp.get_parts(pieces, return_index=True)
        parent = parent[index]
    positive = shp.area(pieces) > 0.0
    parent = cut[parent[positive]]
    cells = np.concatenate((boxes[full], pieces[positive]))
    marked = np.arange(len(cells)) >= full.sum()
    return cells, np.concatenate((bounds[full], bounds[parent])), marked


def _children(bounds: np.ndarray) -> np.ndarray:
    left, bottom, right, top = np.unique(bounds, axis=0).T
    x = (left + right) / 2
    y = (bottom + top) / 2
    return np.concatenate([np.column_stack(coords) for coords in (
        (left, bottom, x, y), (x, bottom, right, y), (left, y, x, top), (x, y, right, top)
    )])


def _grid_lines(
    geom: BaseGeometry, contacts: Sequence[BaseGeometry], step: float, budget: int,
) -> tuple[np.ndarray, np.ndarray]:
    # Fit full-width end electrodes into the grid, including thin non-aligned
    # terminals, without refining full rows/columns for individual local pads.
    x0, y0, x1, y1 = geom.bounds
    xb, yb = {x0, x1}, {y0, y1}
    for contact in contacts:
        if contact.geom_type != "Polygon" or contact.is_empty:
            continue
        left, bottom, right, top = contact.bounds
        if contact.area != (right - left) * (top - bottom):
            continue
        if bottom <= y0 and top >= y1:
            xb.update(x for x in (left, right) if x0 < x < x1)
        if left <= x0 and right >= x1:
            yb.update(y for y in (bottom, top) if y0 < y < y1)

    def lines(breaks: set[float], cap: int) -> np.ndarray:
        points = sorted(breaks)
        intervals = np.diff(points) / step
        if not np.ceil(intervals).sum() <= cap:
            raise ValueError("Base finite-volume grid exceeds cell budget")
        spans = [np.linspace(a, b, math.ceil(size), endpoint=False)
                 for a, b, size in zip(points, points[1:], intervals)]
        return np.concatenate([*spans, points[-1:]])

    xs = lines(xb, budget)
    return xs, lines(yb, budget // (len(xs) - 1))


def build_mesh(
    geom: BaseGeometry,
    contacts: Sequence[BaseGeometry],
    *,
    step_mil: float,
    refinement: int = 1,
    max_cells: int = 50_000,
) -> Mesh:
    """Build a read-only mesh. Refinement is local to boundaries and contacts."""
    return _cached_mesh(geom, tuple(contacts), step_mil, refinement, max_cells)


@lru_cache(maxsize=3)
def _cached_mesh(geom: BaseGeometry, contacts: tuple[BaseGeometry, ...],
                 step_mil: float, refinement: int, max_cells: int) -> Mesh:
    if (not math.isfinite(step_mil) or step_mil <= 0
            or not isinstance(max_cells, (int, np.integer)) or max_cells < 1
            or not isinstance(refinement, (int, np.integer)) or refinement < 0):
        raise ValueError("Invalid finite-volume mesh controls")
    if geom.geom_type not in ("Polygon", "MultiPolygon") or not geom.is_valid or geom.is_empty:
        raise ValueError("Finite-volume domain must be valid polygonal copper")
    xs, ys = _grid_lines(geom, contacts, step_mil, max_cells)
    nx, ny = len(xs) - 1, len(ys) - 1
    bounds = np.column_stack((np.tile(xs[:-1], ny), np.repeat(ys[:-1], nx),
                              np.tile(xs[1:], ny), np.repeat(ys[1:], nx)))
    # GEOS preparation is mutable. Never share a prepared sheet across workers.
    geom = shp.from_wkb(geom.wkb)
    shp.prepare(geom)
    internal = geom.boundary.difference(geom.envelope.boundary)
    shp.prepare(internal)
    terminals = shp.STRtree(contacts)
    # Spend at most two extra levels around compact contacts (especially
    # plated lands) to aim for at least four samples across their diameter.
    contact_bounds = shp.bounds(contacts)
    contact_sizes = np.max(contact_bounds[:, 2:] - contact_bounds[:, :2], axis=1)
    leaves = []
    count = 0
    for level in range(refinement + (3 if refinement else 1)):
        cells, source, split = _clip(geom, bounds)
        if count + len(cells) > max_cells:
            raise ValueError("Adaptive finite-volume grid exceeds cell budget")
        if level < refinement and not internal.is_empty:
            split |= shp.intersects(internal, cells)
        if level >= refinement:
            split[:] = False
        if contacts and refinement and level < refinement + 2:
            ids, pads = terminals.query(cells, predicate="intersects")
            if level >= refinement:
                ids = ids[contact_sizes[pads] < 4.0 * step_mil / (2 ** level)]
                # Subdividing one cut piece reclips its entire parent box.
                # Mark all its siblings to avoid counting any portion twice.
                _, group = np.unique(source, axis=0, return_inverse=True)
                group = group.reshape(-1)
                split = np.isin(group, group[ids])
            else:
                split[ids] = True
        if not np.any(split):
            leaves.append(cells)
            break
        leaves.append(cells[~split])
        count += len(leaves[-1])
        bounds = _children(source[split])

    cells = np.concatenate(leaves)
    areas = shp.area(cells)
    if (not len(cells) or not np.all(np.isfinite(areas) & (areas > 0))
            or not math.isclose(float(areas.sum()), geom.area, rel_tol=1e-9)):
        raise ValueError("Finite-volume cells do not cover the copper area")
    center = shp.centroid(cells)
    outside = ~shp.covers(cells, center)
    center[outside] = shp.point_on_surface(cells[outside])
    centers = np.column_stack((shp.get_x(center), shp.get_y(center)))
    tree = shp.STRtree(cells)
    edges = _faces(cells, centers, tree)
    if not np.isfinite(edges).all() or not np.isfinite(centers).all():
        raise ValueError("Non-finite copper mesh coordinates")
    i, j, widths, _ = edges.T
    graph = csr_matrix((widths, (i.astype(int), j.astype(int))), shape=(len(cells), len(cells)))
    if connected_components(graph, directed=False, return_labels=False) != shp.get_num_geometries(geom):
        raise ValueError("Finite-volume mesh changed copper connectivity")
    for values in (cells, centers, areas, edges):
        values.setflags(write=False)
    return Mesh(cells, centers, areas, edges, tree)
