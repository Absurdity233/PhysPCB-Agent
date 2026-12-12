"""Layer-resolved physical copper and contact graph for a single PCB state."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Iterable, List, Tuple

from shapely.affinity import rotate, scale
from shapely.geometry import LineString, Point, Polygon, box
from shapely.geometry.base import BaseGeometry
from shapely.strtree import STRtree

from physpcb.models import (
    LAYER_BOTTOM, LAYER_MULTI, LAYER_TOP, FillRegionModel, PadModel,
    PcbProjectModel, PourModel, TrackModel, ViaModel,
)


def poured_copper(rings: list[list[tuple[float, float]]]) -> BaseGeometry:
    """Interpret nested closed rings by parity and keep separate copper islands."""
    shells = [Polygon(ring) for ring in rings if len(ring) >= 3]
    if any(not shell.is_valid for shell in shells):
        # A guessed repair to an invalid contour can close a real gap.
        return Polygon()
    copper = Polygon()
    for shell in sorted(shells, key=lambda geom: geom.area, reverse=True):
        if shell.area > 0.0:
            copper = copper.symmetric_difference(shell)
    return copper


def solid_components(geom: BaseGeometry) -> list[Polygon]:
    if isinstance(geom, Polygon):
        return [] if geom.is_empty else [geom]
    return [poly for part in getattr(geom, "geoms", ()) for poly in solid_components(part)]


def pad_shape(pad: PadModel) -> BaseGeometry:
    center = Point(pad.x, pad.y)
    w, h = pad.width, pad.height
    if pad.pad_type.upper() in {"ELLIPSE", "CIRCLE"}:
        copper = scale(center.buffer(1.0), w / 2.0, h / 2.0)
    elif pad.pad_type.upper() == "OVAL" and w != h:
        span = abs(w - h) / 2.0
        if w >= h:
            axis = LineString([(pad.x - span, pad.y), (pad.x + span, pad.y)])
        else:
            axis = LineString([(pad.x, pad.y - span), (pad.x, pad.y + span)])
        copper = axis.buffer(min(w, h) / 2.0)
    elif pad.pad_type.upper() == "OVAL":
        copper = center.buffer(w / 2.0)
    elif pad.pad_type.upper() == "RECT":
        copper = box(pad.x - w / 2.0, pad.y - h / 2.0, pad.x + w / 2.0, pad.y + h / 2.0)
    else:
        return Polygon()
    copper = rotate(copper, pad.angle, origin=(pad.x, pad.y))
    if pad.hole_diameter > 0:
        copper = copper.difference(center.buffer(pad.hole_diameter / 2.0))
    return copper


def ordered_active_copper_layers(project: PcbProjectModel, layer_ids: set[int]) -> List[int]:
    """Order copper layers by stack position, falling back to layer IDs."""
    active = set(layer_ids) | {LAYER_TOP, LAYER_BOTTOM}

    def stack_key(layer_id: int) -> Tuple[int, int, int]:
        if layer_id == LAYER_TOP:
            return (0, 0, layer_id)
        if layer_id == LAYER_BOTTOM:
            return (2, 0, layer_id)
        layer = project.layers.get(layer_id)
        return (1, int(layer.z_index) if layer is not None else int(layer_id), layer_id)

    return sorted(active, key=stack_key)


def track_shape(track: TrackModel) -> BaseGeometry:
    return LineString([(track.start_x, track.start_y), (track.end_x, track.end_y)]).buffer(track.width / 2)


def via_shape(via: ViaModel) -> BaseGeometry:
    center = Point(via.x, via.y)
    if not via.via_diameter > via.hole_diameter > 0:
        return Polygon()
    return center.buffer(via.via_diameter / 2).difference(center.buffer(via.hole_diameter / 2))


def region_shape(region: PourModel | FillRegionModel) -> BaseGeometry:
    rings = region.connectivity_polygons
    if rings is None:
        rings = region.filled_polygons if isinstance(region, PourModel) else region.polygons
    return poured_copper(rings)


@dataclass(frozen=True)
class CopperItem:
    kind: str
    element_id: str
    net_name: str
    layer_id: int
    shape: BaseGeometry
    xy: tuple[float, float]


class CopperModel:
    """Immutable geometry snapshot. Different islands of one POUR stay distinct."""

    def __init__(self, project: PcbProjectModel):
        pads = project.all_pads()
        layers = {x.layer_id for group in (project.tracks.values(), project.pours.values(),
                                            project.fill_regions.values(), pads)
                  for x in group if x.layer_id != LAYER_MULTI}
        layers.update(lid for lid in project.layers if 15 <= lid <= 46)
        self.layers = tuple(ordered_active_copper_layers(project, layers))
        items: list[CopperItem] = []
        plated: dict[tuple[str, str], list[int]] = defaultdict(list)
        uncertain: list[str] = []
        self.track_ends = {}
        for tr in sorted(project.tracks.values(), key=lambda t: t.line_id):
            xy = tr.start_x, tr.start_y
            self.track_ends[tr.line_id] = (xy, (tr.end_x, tr.end_y))
            items.append(CopperItem("TRACK", tr.line_id, tr.net_name, tr.layer_id, track_shape(tr), xy))

        for kind, group in (("POUR", project.pours), ("FILL", project.fill_regions)):
            for key, region in sorted(group.items()):
                parts = solid_components(region_shape(region))
                if not parts:
                    uncertain.append(f"{region.net_name} L{region.layer_id} {kind} {key}")
                for poly in parts:
                    point = poly.representative_point()
                    items.append(CopperItem(kind, key, region.net_name, region.layer_id, poly, (point.x, point.y)))

        for pad in sorted(pads, key=lambda p: p.pad_id):
            shape = pad_shape(pad)
            multi = pad.layer_id == LAYER_MULTI
            if shape.is_empty or (multi and pad.hole_diameter <= 0):
                uncertain.append(f"{pad.net_name} PAD {pad.pad_id}")
                continue
            for lid in self.layers if multi else (pad.layer_id,):
                if multi:
                    plated["PAD", pad.pad_id].append(len(items))
                items.append(CopperItem("PAD", pad.pad_id, pad.net_name, lid, shape, (pad.x, pad.y)))

        for via in sorted(project.vias.values(), key=lambda v: v.via_id):
            shape = via_shape(via)
            if via.via_type.upper() != "NORMAL" or shape.is_empty:
                uncertain.append(f"{via.net_name} VIA {via.via_id}")
                continue
            unused = {str(lid) for lid in via.raw.get("unusedInnerLayers") or []}
            for lid in self.layers:
                if str(lid) not in unused:
                    plated["VIA", via.via_id].append(len(items))
                    items.append(CopperItem("VIA", via.via_id, via.net_name, lid, shape, (via.x, via.y)))

        self.items = tuple(items)
        self.unverified = tuple(sorted(uncertain))
        neighbors: tuple[set[int], ...] = tuple(set() for _ in items)
        shorts: set[tuple[int, str, str]] = set()
        self._trees: dict[int, tuple[STRtree, list[int]]] = {}
        for lid in self.layers:
            indices = [i for i, item in enumerate(items) if item.layer_id == lid]
            geometries = [items[i].shape for i in indices]
            tree = STRtree(geometries)
            self._trees[lid] = tree, indices
            if not indices:
                continue
            for a, b in tree.query(geometries, predicate="intersects").T:
                if a >= b:
                    continue
                i, j = indices[a], indices[b]
                first, second = items[i], items[j]
                if not first.net_name or not second.net_name:
                    continue
                if first.net_name != second.net_name:
                    # tree.query already proved intersection. Keep shorts separate
                    # from intended connectivity even for a pre-existing DFM pair.
                    ids = sorted(f"{x.net_name} {x.kind} {x.element_id}" for x in (first, second))
                    shorts.add((lid, ids[0], ids[1]))
                    continue
                # Touching only at a boundary gives no positive contact area.
                if not first.shape.relate_pattern(second.shape, "2********"):
                    continue
                neighbors[i].add(j)
                neighbors[j].add(i)

        for column in plated.values():
            for i, j in zip(column, column[1:]):
                neighbors[i].add(j)
                neighbors[j].add(i)
        self.neighbors = tuple(frozenset(row) for row in neighbors)
        self.shorts = frozenset(shorts)
        labels = [-1] * len(items)
        for origin in range(len(items)):
            if labels[origin] != -1:
                continue
            labels[origin] = origin
            todo = [origin]
            while todo:
                for j in neighbors[todo.pop()]:
                    if labels[j] == -1:
                        labels[j] = origin
                        todo.append(j)
        self.components = tuple(labels)

    def query(self, layer_id: int, geometry: BaseGeometry) -> Iterable[int]:
        if layer_id in self._trees:
            tree, indices = self._trees[layer_id]
            for idx in tree.query(geometry):
                yield indices[idx]
