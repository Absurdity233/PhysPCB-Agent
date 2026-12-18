"""Width-qualified return paths through planes, pads, traces and plated transitions."""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
import math

from shapely.geometry import Point, Polygon
from shapely.ops import unary_union
from shapely.strtree import STRtree

from physpcb.copper import solid_components
from physpcb.physics.loop_return import _ground_planes
from physpcb.physics.pair_sections import axis, reference_metrics


@dataclass
class ReturnGeometry:
    ground: str
    planes: dict
    copper: dict
    cores: dict
    pads: dict
    transfers: dict
    depth: dict


def _regions(layers, cores, vias, radius):
    """Join eroded islands only at plated vias with a real landing on both sides."""
    nodes, seeds, contacts = {}, [], defaultdict(dict)
    for lid, core in cores.items():
        parts = solid_components(core)
        anchors = solid_components(layers[lid].buffer(-radius))
        if not parts:
            continue
        seed = max(anchors, key=lambda a: a.area, default=None)
        for i, part in enumerate(parts):
            nodes[lid, i] = part
            if seed is not None and part.relate_pattern(seed, "2********"):
                seeds.append((lid, i))
        tree = STRtree(parts)
        for key, sides in vias.items():
            if set(sides) != {1, 2}:
                continue
            ring = sides[lid].shape
            # A radius-wide probe centred inside the core must overlap the
            # annulus with positive area. A tangent does not conduct.
            hits = tree.query(ring.buffer(radius))
            contacts[key][lid] = [(lid, int(i)) for i in hits if parts[i].distance(ring) < radius-1e-7]
    graph = defaultdict(set)
    for sides in contacts.values():
        for a in sides.get(1, ()):
            for b in sides.get(2, ()):
                graph[a].add(b)
                graph[b].add(a)
    depth = dict.fromkeys(seeds, 0)
    todo = deque(seeds)
    while todo:
        node = todo.popleft()
        for other in graph[node]:
            if other not in depth:
                depth[other] = depth[node]+1
                todo.append(other)
    transfers = {key: vias[key][1].xy for key, sides in contacts.items()
                 if all(any(n in depth for n in sides.get(lid, ())) for lid in (1, 2))}
    return nodes, depth, transfers


def return_geometry(board, copper, ground, width):
    """Return an independent support model. It never changes the reference-plane gate."""
    roots = {}
    planes = _ground_planes(copper, require_pad=True, main_roots=roots)[0]
    if (not ground or ground not in roots or copper.unverified or set(copper.layers) != {1, 2}
            or not math.isfinite(width) or width <= 0):
        return None
    radius = width / 2
    pads = {p.pad_id: p for p in board.all_pads()}
    holes = [Point(p.x, p.y).buffer(p.hole_diameter / 2) for p in (*board.vias.values(), *pads.values())
             if p.hole_diameter > 0]
    drills = unary_union(holes)
    layers = {lid: planes.get(lid, {}).get(ground, Polygon()).difference(drills) for lid in (1, 2)}
    pieces = {lid: [layer] for lid, layer in layers.items()}
    lands, vias = {}, defaultdict(dict)
    for i, item in enumerate(copper.items):
        if item.net_name != ground or copper.components[i] != roots[ground]:
            continue
        lid = item.layer_id
        if item.kind in ("FILL", "POUR"):
            continue
        pieces[lid].append(item.shape)
        if item.kind == "PAD":
            pad = pads[item.element_id]
            if not pad.hole_diameter and pad.layer_id == lid:
                lands[item.element_id] = (f"{pad.designator}.{pad.num}", item)
        if item.kind == "VIA" and any(copper.items[j].layer_id == lid and copper.items[j].kind != "VIA"
                                      for j in copper.neighbors[i]):
            v = board.vias[item.element_id]
            if v.via_type.upper() == "NORMAL" and 0 < v.hole_diameter < v.via_diameter:
                vias[item.element_id][lid] = item
    full = {lid: unary_union(parts).difference(drills) for lid, parts in pieces.items()}
    cores = {lid: area.buffer(-radius) for lid, area in full.items()}
    nodes, depth, transfers = _regions(layers, cores, vias, radius)
    qualified = {lid: unary_union([nodes[n] for n in depth if n[0] == lid]) for lid in layers}
    pad_depth = {}
    for key, (_, land) in lands.items():
        pad_depth[key] = min((d for n, d in depth.items()
                              if n[0] == land.layer_id and nodes[n].relate_pattern(land.shape, "2********")),
                             default=None)
    return ReturnGeometry(ground, layers, full, qualified, lands, transfers, pad_depth)


def path_metrics(tracks, geom):
    def measure(areas):
        return reference_metrics(tracks, {lid: {geom.ground: area} for lid, area in areas.items()}, geom.ground)

    return dict(connected=measure(geom.copper), reachable=measure(geom.cores))


def return_review(board, tracks, geom, width):
    """Summarize pad incursions, available return vias and width-qualified support."""
    if geom is None:
        return dict(verified=False, reason="unverified_ground_geometry")
    result = path_metrics(tracks, geom)
    gaps, pads = [], []
    for tr in tracks:
        ref = 3-tr.layer_id
        line = axis(tr)
        absent = line.difference(geom.planes[ref])
        gaps.append((tr, absent))
    for key, (label, pad) in sorted(geom.pads.items()):
        for net in sorted({t.net_name for t in tracks}):
            length = math.fsum(gap.intersection(pad.shape).length for tr, gap in gaps
                               if tr.net_name == net and tr.layer_id != pad.layer_id)
            if length <= 1e-7:
                continue
            pads.append(dict(pad=key, pin=label, net=net, layer=pad.layer_id,
                             projected_mil=length, min_transfers=geom.depth[key]))
    transitions = []
    for v in sorted(board.vias.values(), key=lambda v: (v.net_name, v.x, v.y)):
        if v.net_name not in {t.net_name for t in tracks}:
            continue
        pos = (v.x, v.y)
        closest = min(geom.transfers.values(), key=lambda p: (math.dist(pos, p), p), default=None)
        transitions.append(dict(net=v.net_name, signal_mil=list(pos),
                                return_mil=list(closest) if closest else None,
                                distance_mil=math.dist(pos, closest) if closest else None))
    return dict(verified=True, width_mil=width, pads=pads, transitions=transitions,
                transfer_count=len(geom.transfers), **result)
