"""Layer-resolved physical copper and contact graph for a single PCB state."""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Iterable, List, Tuple

from shapely.affinity import rotate, scale, translate
from shapely.geometry import LineString, Point, Polygon, box
from shapely.geometry.base import BaseGeometry
from shapely.strtree import STRtree

from physpcb.native_paths import ring_area
from physpcb.models import (
    LAYER_BOTTOM, LAYER_MULTI, LAYER_TOP, FillRegionModel, PadModel,
    PcbProjectModel, PourModel, TrackModel, ViaModel,
)


def poured_copper(rings: list[list[tuple[float, float]]]) -> BaseGeometry:
    """Interpret nested closed rings by parity and keep separate copper islands."""
    return ring_area(tuple(tuple(tuple(xy) for xy in ring) for ring in rings))


def solid_components(geom: BaseGeometry) -> list[Polygon]:
    if isinstance(geom, Polygon):
        return [] if geom.is_empty else [geom]
    return [poly for part in getattr(geom, "geoms", ()) for poly in solid_components(part)]


def pad_shape(pad: PadModel) -> BaseGeometry:
    center = Point(pad.x, pad.y)
    w, h = pad.width, pad.height
    if pad.pad_type.upper() == "POLYGON":
        area = ring_area(pad.polygon_rings)
        if area.is_empty or not isinstance(area, Polygon):
            return Polygon()
        copper = translate(area, xoff=pad.x, yoff=pad.y)
    elif pad.pad_type.upper() in {"ELLIPSE", "CIRCLE"}:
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
        drill = center.buffer(pad.hole_diameter / 2.0)
        if pad.pad_type.upper() == "POLYGON" and not copper.contains(drill):
            return Polygon()
        copper = copper.difference(drill)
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


def _region_rings(region: PourModel | FillRegionModel):
    rings = region.connectivity_polygons
    if rings is None:
        rings = region.filled_polygons if isinstance(region, PourModel) else region.polygons
    return rings


def region_shape(region: PourModel | FillRegionModel) -> BaseGeometry:
    return poured_copper(_region_rings(region))


@dataclass(frozen=True)
class CopperItem:
    kind: str
    element_id: str
    net_name: str
    layer_id: int
    shape: BaseGeometry
    xy: tuple[float, float]


def _sources(project: PcbProjectModel):
    """Freeze geometric inputs, including the contents of mutable native rings."""
    pads = project.all_pads()
    active = {x.layer_id for group in (project.tracks.values(), project.pours.values(),
                                       project.fill_regions.values(), pads)
              for x in group if x.layer_id != LAYER_MULTI}
    active.update(lid for lid in project.layers if 15 <= lid <= 46)
    layers = tuple(ordered_active_copper_layers(project, active))
    records = []
    for tr in sorted(project.tracks.values(), key=lambda t: t.line_id):
        key = ("TRACK", tr.line_id, tr.net_name, tr.layer_id,
               tr.start_x, tr.start_y, tr.end_x, tr.end_y, tr.width)
        records.append((key, tr))
    for kind, group in (("POUR", project.pours), ("FILL", project.fill_regions)):
        for key, region in sorted(group.items()):
            rings = tuple(tuple(tuple(xy) for xy in ring) for ring in _region_rings(region))
            records.append(((kind, key, region.net_name, region.layer_id, rings), region))
    for pad in sorted(pads, key=lambda p: p.pad_id):
        key = ("PAD", pad.pad_id, pad.net_name, pad.layer_id, pad.x, pad.y, pad.width, pad.height,
               pad.angle, pad.hole_diameter, pad.pad_type, pad.polygon_rings,
               layers if pad.layer_id == LAYER_MULTI else ())
        records.append((key, pad))
    for via in sorted(project.vias.values(), key=lambda v: v.via_id):
        unused = {str(lid) for lid in via.raw.get("unusedInnerLayers") or []}
        key = ("VIA", via.via_id, via.net_name, via.x, via.y, via.hole_diameter, via.via_diameter,
               via.via_type, tuple(lid for lid in layers if str(lid) not in unused))
        records.append((key, via))
    return layers, records


def _build_items(key, record) -> Iterable[CopperItem]:
    kind, identifier, net = key[:3]
    if kind == "TRACK":
        yield CopperItem(kind, identifier, net, record.layer_id, track_shape(record), (record.start_x, record.start_y))
    elif kind in {"POUR", "FILL"}:
        for poly in solid_components(ring_area(key[-1])):
            point = poly.representative_point()
            yield CopperItem(kind, identifier, net, record.layer_id, poly, (point.x, point.y))
    else:
        if kind == "PAD":
            multi = record.layer_id == LAYER_MULTI
            if multi and record.hole_diameter <= 0:
                return
            shape = pad_shape(record)
            lids = key[-1] if multi else (record.layer_id,)
        else:
            if record.via_type.upper() != "NORMAL":
                return
            shape = via_shape(record)
            lids = key[-1]
        if not shape.is_empty:
            xy = (record.x, record.y)
            if kind == "PAD" and record.polygon_rings and not record.hole_diameter and not shape.covers(Point(xy)):
                xy = shape.representative_point().coords[0]
            for lid in lids:
                yield CopperItem(kind, identifier, net, lid, shape, xy)


class CopperModel:
    """Immutable geometry snapshot. Different islands of one POUR stay distinct."""

    def updated(self, project: PcbProjectModel) -> CopperModel:
        """Return a new snapshot reusing unmodified objects and their mutual contacts."""
        return CopperModel(project, _previous=self)

    def matches(self, project: PcbProjectModel) -> bool:
        """A caller may hold an earlier snapshot of an in-place-edited project."""
        layers, records = _sources(project)
        return layers == self.layers and tuple(key for key, _ in records) == self._keys

    def rail_key(self, net_name: str) -> tuple:
        return self.layers, tuple(key for key in self._keys if key[2] == net_name)

    def board_key(self) -> tuple:
        return self.layers, self._keys

    def __init__(self, project: PcbProjectModel, *, _previous: CopperModel | None = None):
        self.layers, records = _sources(project)
        self._keys = tuple(key for key, _ in records)
        self._ranges: list[range] = []
        old_ranges = defaultdict(deque)
        if _previous is not None:
            for key, span in zip(_previous._keys, _previous._ranges):
                old_ranges[key].append(span)
        remap: dict[int, int] = {}
        items: list[CopperItem] = []
        plated: dict[tuple[str, str], list[int]] = defaultdict(list)
        uncertain: list[str] = []
        self.track_ends = {}
        for key, record in records:
            kind, identifier, net = key[:3]
            start = len(items)
            if _previous is not None and old_ranges.get(key):
                for index in old_ranges[key].popleft():
                    remap[index] = len(items)
                    items.append(_previous.items[index])
            else:
                items.extend(_build_items(key, record))
            self._ranges.append(range(start, len(items)))
            if kind == "TRACK":
                self.track_ends[identifier] = ((record.start_x, record.start_y), (record.end_x, record.end_y))
            if start == len(items):
                prefix = f"{net} L{record.layer_id}" if kind in {"POUR", "FILL"} else net
                uncertain.append(f"{prefix} {kind} {identifier}")
            elif kind == "VIA" or (kind == "PAD" and record.layer_id == LAYER_MULTI):
                plated[kind, identifier].extend(self._ranges[-1])

        self.items = tuple(items)
        self.unverified = tuple(sorted(uncertain))
        neighbors: tuple[set[int], ...] = tuple(set() for _ in items)
        shorts: set[tuple[int, str, str]] = set()
        self._trees: dict[int, tuple[STRtree, list[int]]] = {}
        retained = set(remap.values())
        # Preserve contacts by item index, not by element ID. One pour can
        # contain multiple disconnected islands touching different neighbours.
        pairs = [] if _previous is None else [
            (remap[i], remap[j]) for i, j in _previous._pairs if i in remap and j in remap
        ]
        self.cache_stats = dict(items_reused=len(retained), items_rebuilt=len(items) - len(retained),
                                contacts_reused=len(pairs), layers_reused=0)
        for lid in self.layers:
            indices = [i for i, item in enumerate(items) if item.layer_id == lid]
            if _previous is not None and lid in _previous._trees:
                old_tree, old_indices = _previous._trees[lid]
                if [remap.get(i) for i in old_indices] == indices:
                    self._trees[lid] = old_tree, indices
                    self.cache_stats["layers_reused"] += 1
                    continue
            tree = STRtree([items[i].shape for i in indices])
            self._trees[lid] = tree, indices
            dirty = [i for i in indices if i not in retained]
            if not dirty:
                continue
            for a, b in tree.query([items[i].shape for i in dirty], predicate="intersects").T:
                i, j = dirty[a], indices[b]
                if j not in retained and i >= j:
                    continue
                first, second = items[i], items[j]
                if not first.net_name or not second.net_name:
                    continue
                # Boundary contact counts as a clearance problem but cannot prove conduction.
                if first.net_name != second.net_name or first.shape.relate_pattern(second.shape, "2********"):
                    pairs.append((i, j))
        self._pairs = tuple(pairs)
        for i, j in pairs:
            first, second = items[i], items[j]
            if first.net_name == second.net_name:
                neighbors[i].add(j)
                neighbors[j].add(i)
            else:
                ids = sorted(f"{x.net_name} {x.kind} {x.element_id}" for x in (first, second))
                shorts.add((first.layer_id, ids[0], ids[1]))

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
