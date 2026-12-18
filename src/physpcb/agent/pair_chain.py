"""Trace and rebuild both terminal escapes of a two-transition differential link."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import replace
from itertools import product
import math

from shapely.geometry import LineString, Point, Polygon

from physpcb.agent.dfm_repair import width_extremes
from physpcb.agent.pair_fanout import clear_path
from physpcb.copper import pad_shape
from physpcb.physics.loop_return import _ground_planes
from physpcb.physics.pair_sections import axis
from physpcb.tx_engine import new_element_id


def trace_chain(board, nets, inner):
    """Follow native line endpoints and plated transitions between real pad lands."""
    chains = {}
    for net in sorted(nets):
        graph = defaultdict(list)
        pads = [p for p in board.all_pads() if p.net_name == net]
        vias = [v for v in board.vias.values() if v.net_name == net]
        if (len(pads) != 2 or len(vias) != 2 or any(p.layer_id != 3-inner for p in pads)
                or any(v.via_type.upper() != "NORMAL" or v.raw.get("unusedInnerLayers") for v in vias)
                or any(p.net_name == net for p in (*board.pours.values(), *board.fill_regions.values()))):
            raise ValueError("Full chain requires two terminal pads and two ordinary vias per net")
        for t in board.tracks.values():
            if t.net_name != net:
                continue
            a, b = [(t.layer_id, *xy) for xy in axis(t).coords]
            if a == b or t.layer_id not in (1, 2):
                raise ValueError("Invalid full-chain segment")
            graph[a].append((b, t.line_id))
            graph[b].append((a, t.line_id))
        for v in vias:
            a, b = (1, v.x, v.y), (2, v.x, v.y)
            if len(graph[a]) != 1 or len(graph[b]) != 1:
                raise ValueError("Ambiguous chain transition")
            graph[a].append((b, None))
            graph[b].append((a, None))
        ends = [u for u, adjacent in graph.items() if len(adjacent) == 1]
        if len(ends) != 2 or any(len(entries) > 2 for entries in graph.values()):
            raise ValueError("Branched or incomplete full chain")
        terminals = {}
        for u in ends:
            matches = [p for p in pads if p.layer_id == u[0] and pad_shape(p).covers(Point(u[1:]))]
            if len(matches) != 1:
                raise ValueError("Chain endpoint is outside its terminal pad")
            terminals[u] = matches[0]
        if len({p.pad_id for p in terminals.values()}) != 2:
            raise ValueError("Both endpoints terminate on the same pad")
        start, end = sorted(ends, key=lambda u: (terminals[u].designator, terminals[u].pad_id))
        spans = [dict(layer=start[0], points=[list(start[1:])], lines=[])]
        seen, node = set(), start
        while node != end:
            seen.add(node)
            choices = [(v, key) for v, key in graph[node] if v not in seen]
            if len(choices) != 1:
                raise ValueError("Full chain contains a loop")
            node, key = choices[0]
            if key is None:
                spans.append(dict(layer=node[0], points=[list(node[1:])], lines=[]))
            else:
                spans[-1]["points"].append(list(node[1:]))
                spans[-1]["lines"].append(key)
        if len(seen) + 1 != len(graph) or len(spans) != 3:
            raise ValueError("Disconnected full chain")
        paths = [LineString(span["points"]) for span in spans]
        if any(not path.is_simple for path in paths) or paths[0].intersects(paths[-1]):
            raise ValueError("Full chain crosses itself")
        for span, path in zip(spans, paths):
            span["length_mil"] = path.length
        terminals_in_order = ((start, terminals[start]), (end, terminals[end]))
        chains[net] = dict(terminals=[dict(pad=p.pad_id, designator=p.designator, pin=p.num,
                                          center_mil=[p.x, p.y], width_mil=p.width, height_mil=p.height,
                                          angle=p.angle, xy_mil=list(u[1:])) for u, p in terminals_in_order],
                           spans=spans, length_mil=math.fsum(p.length for p in paths))
    return chains


def verify_chain(board, route):
    expected = route.get("chain")
    if expected:
        actual = trace_chain(board, route["after_mil"], route["layer"])
        for net, chain in actual.items():
            if (chain["terminals"] != expected[net]["terminals"]
                    or [s["points"] for s in chain["spans"]] != [s["points"] for s in expected[net]["spans"]]):
                raise ValueError("Saved terminal or full-chain path changed")


def _paths(points):
    """Two 45-degree offsets separated by a movable straight segment in a local frame."""
    start, end = points[0], points[-1]
    major, minor = sorted((0, 1), key=lambda k: -abs(end[k] - start[k]))
    sign = 1 if end[major] > start[major] else -1
    run = abs(end[major] - start[major])
    cross = end[minor] - start[minor]
    if run <= 0:
        return

    def xy(along, offset):
        u, v = round(start[major] + along * sign, 4), round(start[minor] + offset, 4)
        return (u, v) if major == 0 else (v, u)

    positions = [(round((p[major]-start[major])*sign, 4), round(p[minor]-start[minor], 4)) for p in points]
    entry = next((a for (a, _), (_, b) in zip(positions, positions[1:]) if b), 0.)
    shelves = {round(b, 4) for _, b in positions}
    shelves.update((round(cross, 4), round(cross / 2, 4)))
    if abs(cross) < 1e-6:
        shelves.update((-4., 4.))
    starts = {0., round((run - abs(cross)) / 2, 4), *(entry + d for d in (-12, -5, -3, 0, 3, 5, 12))}
    old = LineString(points)
    seen = set()
    for offset, s, tail in product(sorted(shelves), sorted(starts), (0., 6., 12.)):
        mid, back = s + abs(offset), run - tail - abs(cross - offset)
        if s < 0 or mid > back + 1e-6:
            continue
        pts = [start]
        for p in (xy(s, 0), xy(mid, offset), xy(back, offset), xy(run-tail, cross), end):
            if p == pts[-1]:
                continue
            if len(pts) >= 2:
                a, b = pts[-2:]
                if abs((p[0]-b[0])*(b[1]-a[1]) - (p[1]-b[1])*(b[0]-a[0])) < 1e-7:
                    pts.pop()
            pts.append(p)
        path = tuple(pts)
        if path in seen or any(math.dist(a, b) < 4 for a, b in zip(path, path[1:])):
            continue
        seen.add(path)
        line = LineString(path)
        # Do not discard the topology guard's existing contact locations.
        if line.equals(old) or any(line.distance(Point(p)) > 6. for p in points[1:-1]):
            continue
        yield line


def terminal_trials(board, copper, config, chains, gap, ground):
    """Build a bounded set of joint pad escapes for the inner skew solver."""
    high = width_extremes(config)[-1]
    plane = _ground_planes(copper, require_pad=True)[0]
    border = Polygon(board.board_outline).buffer(-config.runtime_options.get("min_edge_clearance_mil", 12.))
    groups = []
    for net, chain in sorted(chains.items()):
        for i in (0, 2):
            span = chain["spans"][i]
            points = [tuple(p) for p in span["points"]]
            if i == 0:
                points.reverse()
            terminal = chain["terminals"][i // 2]
            via = next(v for v in board.vias.values() if v.net_name == net and (v.x, v.y) == points[0])
            ignore = {("TRACK", k) for k in span["lines"]} | {("VIA", via.via_id), ("PAD", terminal["pad"])}
            ref = plane.get(3-span["layer"], {}).get(ground)
            radius = (max(board.tracks[k].width for k in span["lines"]) + high) / 2
            choices = []
            land = pad_shape(next(p for p in board.all_pads() if p.pad_id == terminal["pad"]))
            for path in _paths(points):
                if len(path.coords) > 2 and land.covers(LineString(path.coords[-2:])):
                    continue
                if not clear_path(copper, border, path, span["layer"], radius, net, gap, high, ignore):
                    continue
                covered = path.intersection(ref).length if ref is not None else 0.
                score = round(path.length-covered, 4), len(path.coords), path.hausdorff_distance(LineString(points))
                choices.append((score, tuple(path.coords)))
            if choices:
                groups.append((terminal["designator"], terminal["pad"], span, sorted(choices)[:4]))
    # Try synchronous changes first, then isolate each escape so a blocked
    # pad cannot veto a useful change on the opposite end.
    proposals = [dict.fromkeys(range(len(groups)), j) for j in range(4)]
    # Treat a shared device as one launch. Try the receiver escapes
    # together, both with and without moving the launch elbows.
    for device in sorted({g[0] for g in groups}):
        launch = [i for i, group in enumerate(groups) if group[0] == device]
        if len(launch) != 2:
            continue
        receiver = {i: 0 for i in range(len(groups)) if i not in launch}
        proposals.append(receiver)
        for j in (1, 2):
            proposals.append({**receiver, **{i: j for i in launch if len(groups[i][2]["lines"]) > 1}})
    proposals += [{i: 0} for i in range(len(groups))]
    seen = set()
    for plan in proposals:
        updates, removed, pads = [], [], []
        for i, j in plan.items():
            _, pad, span, choices = groups[i]
            points = choices[j % len(choices)][1]
            keys = span["lines"]
            old = board.tracks[keys[0]]
            width = max(board.tracks[k].width for k in keys)
            for pos, (a, b) in enumerate(zip(points, points[1:])):
                key = keys[pos] if pos < len(keys) else new_element_id()
                updates.append(replace(old, line_id=key, start_x=a[0], start_y=a[1],
                                       end_x=b[0], end_y=b[1], width=width))
            removed.extend(keys[len(points)-1:])
            pads.append(pad)
        signature = tuple((t.net_name, *axis(t).coords) for t in updates)
        if signature and signature not in seen:
            seen.add(signature)
            yield updates, removed, pads
