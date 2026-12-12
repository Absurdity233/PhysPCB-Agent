"""Construct an electrical view of coincident straight copper in one PCB state."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace
from heapq import heappop, heappush
import math

from shapely import STRtree, box, linestrings
from shapely.geometry import LineString, Point

from physpcb.models import PcbProjectModel, TrackModel

# The electrical node coordinates are rounded to seven places in mil.
_EPS = 1e-7


@dataclass
class _Span(TrackModel):
    origin: str = ""


def source_track_id(track: TrackModel) -> str:
    """Operators and sensitivity reports need LINE IDs from the original board."""
    return track.origin if isinstance(track, _Span) else track.line_id


def _overlaps(a: TrackModel, b: TrackModel) -> bool:
    if a.net_name != b.net_name or a.layer_id != b.layer_id:
        return False
    # Work in the longer segment's frame to keep short duplicate strokes stable.
    if b.length_mil > a.length_mil:
        a, b = b, a
    length = a.length_mil
    ux = (a.end_x - a.start_x) / length
    uy = (a.end_y - a.start_y) / length
    projections = []
    for x, y in ((b.start_x, b.start_y), (b.end_x, b.end_y)):
        dx, dy = x - a.start_x, y - a.start_y
        if abs(dx * uy - dy * ux) > _EPS:
            return False
        projections.append(dx * ux + dy * uy)
    return min(length, max(projections)) - max(0.0, min(projections)) > _EPS


def _groups(tracks):
    """Group only overlapping axes. Intersections and touching ends are junctions."""
    if len(tracks) < 2:
        return
    axes = linestrings([[(t.start_x, t.start_y), (t.end_x, t.end_y)] for t in tracks])
    parent = list(range(len(tracks)))

    def root(i):
        while i != parent[i]:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    tree = STRtree(axes)
    # A non-collinear short stub can be entirely hidden inside a wider
    # stroke. Its two end disks must both fit in the wider convex capsule.
    covered = set()
    envelopes = box([min(t.start_x, t.end_x) - t.width / 2 for t in tracks],
                    [min(t.start_y, t.end_y) - t.width / 2 for t in tracks],
                    [max(t.start_x, t.end_x) + t.width / 2 for t in tracks],
                    [max(t.start_y, t.end_y) + t.width / 2 for t in tracks])
    pairs = tree.query(envelopes)
    for a, b in pairs.T:
        outer, inner = tracks[a], tracks[b]
        if outer.width <= inner.width or outer.net_name != inner.net_name or outer.layer_id != inner.layer_id:
            continue
        margin = (outer.width - inner.width) / 2
        if (axes[a].distance(Point(inner.start_x, inner.start_y)) <= margin and
                axes[a].distance(Point(inner.end_x, inner.end_y)) <= margin):
            covered.add(b)
    for a, b in pairs[:, pairs[0] < pairs[1]].T:
        if a not in covered and b not in covered and _overlaps(tracks[a], tracks[b]):
            parent[root(a)] = root(b)
    groups = defaultdict(list)
    for i, t in enumerate(tracks):
        if i in covered:
            yield [t]
        else:
            groups[root(i)].append(t)
    yield from (group for group in groups.values() if len(group) > 1)


def _envelope(group):
    """Sweep the axial intervals. The broadest trace owns each exposed span."""
    axis = max(group, key=lambda t: t.length_mil)
    index = int(abs(axis.end_y - axis.start_y) > abs(axis.end_x - axis.start_x))
    points = {}
    starts = defaultdict(list)
    for t in group:
        a, b = sorted(((t.start_x, t.start_y), (t.end_x, t.end_y)), key=lambda p: p[index])
        left, right = a[index], b[index]
        points[left], points[right] = a, b
        starts[left].append((-t.width, not t.locked, -t.length_mil, t.line_id, right, t))
    active = []
    spans = []
    cuts = sorted(points)
    for left, right in zip(cuts, cuts[1:]):
        for entry in starts[left]:
            heappush(active, entry)
        while active and active[0][-2] <= left:
            heappop(active)
        if not active:
            continue
        track = active[0][-1]
        if spans and spans[-1][0] is track and spans[-1][2] == points[left]:
            spans[-1] = track, spans[-1][1], points[right]
        else:
            spans.append((track, points[left], points[right]))
    return spans


def normalize_tracks(project: PcbProjectModel, net_name: str | None = None) -> PcbProjectModel:
    """Normalize same-net, same-layer LINE overlap without editing PCB records.

    Trim collinear spans at width transitions and retain the maximum copper width
    on each interval. Drop fully covered narrow strokes, even when offset.
    Partially overlapping non-collinear contacts remain in the contact graph.
    """
    tracks = sorted((t for t in project.tracks.values()
                     if t.net_name and (net_name is None or t.net_name == net_name)
                     and t.width > 0 and math.isfinite(t.length_mil)
                     and t.length_mil > _EPS), key=lambda t: t.line_id)
    result = None
    for group in _groups(tracks):
        if result is None:
            result = project.tracks.copy()
        for t in group:
            del result[t.line_id]
        if len(group) == 1:
            continue
        for t, a, b in _envelope(group):
            if t.line_id not in result:
                span = t
            else:
                # A narrow LINE extending beyond both ends of a wider one
                # needs multiple electrical spans with one editable source.
                serial = 1
                while f"{t.line_id}~{serial}" in result or f"{t.line_id}~{serial}" in project.tracks:
                    serial += 1
                span = _Span(**{**vars(t), "origin": source_track_id(t)})
                span.line_id = f"{t.line_id}~{serial}"
            result[span.line_id] = replace(span, start_x=a[0], start_y=a[1], end_x=b[0], end_y=b[1])
    return project if result is None else replace(project, tracks=result)


def redundant_contacts(model, net_name=None) -> set[tuple[int, int]]:
    """Keep one crossing or pad/barrel landing per pair of straight runs.

    A LINE split near a contact must not create another bond or short across
    a short intervening segment. Preserve all actual end-to-end connections.
    """
    tracks = {i: model.track_ends[item.element_id] for i, item in enumerate(model.items)
              if item.kind == "TRACK" and (net_name is None or item.net_name == net_name)}
    groups = {}
    unvisited = set(tracks)
    while unvisited:
        start = unvisited.pop()
        run = [start]
        a, b = tracks[start]
        ux, uy = b[0] - a[0], b[1] - a[1]
        length = math.hypot(ux, uy)
        if length <= _EPS:
            continue
        for current in run:
            for other in unvisited.intersection(model.neighbors[current]):
                if not any(math.dist(p, q) <= _EPS for p in tracks[other] for q in tracks[current]):
                    continue
                if all(abs(ux*(y-a[1]) - uy*(x-a[0])) <= _EPS*length for x, y in tracks[other]):
                    run.append(other)
                    unvisited.remove(other)
        if len(run) > 1:
            groups.update((j, start) for j in run)

    redundant = set()
    contacts = defaultdict(list)
    for i, group in groups.items():
        for j in model.neighbors[i]:
            if j in groups and i > j:
                continue
            if groups.get(j) == group:
                if not any(math.dist(p, q) <= _EPS for p in tracks[i] for q in tracks[j]):
                    redundant.add((i, j))
            elif j in tracks or model.items[j].kind in {"PAD", "VIA"}:
                other = groups.get(j, j)
                contacts[min(group, other), max(group, other)].append((min(i, j), max(i, j)))

    def distance(pair):
        first, second = (LineString(tracks[i]) if i in tracks else Point(model.items[i].xy)
                         for i in pair)
        return first.distance(second), pair

    for pairs in contacts.values():
        if len(pairs) > 1:
            closest = min(pairs, key=distance)
            redundant.update(pair for pair in pairs if pair != closest)
    return redundant
