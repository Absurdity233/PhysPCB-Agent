"""Resolve both polarities through explicit series devices and branched connector nets."""

from __future__ import annotations

import math
from collections import defaultdict

from shapely.geometry import Point

from physpcb.copper import pad_shape
from physpcb.physics.loop_return import _is_gnd_net
from physpcb.physics.pair_delay import link_delay, validate_delay
from physpcb.physics.pair_field import solve_pair_field
from physpcb.physics.pair_sections import (
    axis,
    longest_supported_strip,
    parallel_geometry,
    reference_metrics,
    sections,
)


def validate_link(policy):
    link = policy["link"]
    if (
        not policy.get("return_path")
        or not isinstance(link, dict)
        or set(link) - {"max_pitch_increase_mil", "matching"}
        != {
            "nets",
            "source",
            "series_in",
            "series_out",
            "destinations",
            "taps",
            "max_width_step_mil",
            "reference_net",
        }
    ):
        raise ValueError("Invalid pair_routing.link fields or missing full chain")
    nets, ground = link["nets"], link["reference_net"]
    pitch = link.get("max_pitch_increase_mil", 0)
    if type(pitch) not in (int, float) or not 0 <= pitch <= 40:
        raise ValueError("Invalid link pitch increase")
    if (
        not isinstance(nets, list)
        or len(nets) != 2
        or any(not isinstance(n, str) or not n or n.strip() != n or _is_gnd_net(n) for n in nets)
        or len({n.upper() for n in nets + policy["nets"] + policy["movable_nets"]})
        != 4 + len(policy["movable_nets"])
        or not isinstance(ground, str)
        or ground.strip() != ground
        or not _is_gnd_net(ground)
        or type(link["max_width_step_mil"]) not in (int, float)
        or not 0 < link["max_width_step_mil"] <= 100
    ):
        raise ValueError("Invalid link nets, reference or width allowance")
    ends, taps = link["destinations"], link["taps"]
    if not isinstance(ends, list) or not 1 <= len(ends) <= 8 or not isinstance(taps, list) or len(taps) > 8:
        raise ValueError("Invalid link destinations or taps")
    pairs = [link["source"], link["series_in"], link["series_out"], *ends, *taps]
    names = set()
    for pair in pairs:
        if not isinstance(pair, list) or len(pair) != 2:
            raise ValueError("Expected two pins per link terminal")
        for pin in pair:
            if (
                not isinstance(pin, str)
                or pin.count(".") != 1
                or "*" in pin
                or pin in names
                or not all(p and p.strip() == p for p in pin.split("."))
            ):
                raise ValueError("Expected distinct explicit link pins")
            names.add(pin)
    devices = [s.split(".")[0] for s in link["series_in"]]
    if len(set(devices)) != 2 or devices != [s.split(".")[0] for s in link["series_out"]]:
        raise ValueError("Series input and output pins must match two distinct devices")
    if "matching" in link:
        opts = link["matching"]
        bounds = {
            "max_via_shift_mil": 150,
            "max_skew_mil": 1000,
            "min_supported_in_band_mil": 10000,
            "max_reference_gap_mil": 10000,
        }
        if (
            len(ends) != 2
            or not isinstance(opts, dict)
            or set(opts) - {"ground_tie", "spread_only", "delay"} != {*bounds, "equal_via_count"}
            or type(opts.get("spread_only", False)) is not bool
            or (opts.get("spread_only") and (not pitch or (opts["equal_via_count"] and "delay" not in opts)))
            or type(opts["equal_via_count"]) is not bool
        ):
            raise ValueError("Invalid two-orientation link matching policy")
        if "delay" in opts:
            validate_delay(opts["delay"])
        for k, limit in bounds.items():
            if type(opts[k]) not in (int, float) or not 0 <= opts[k] <= limit:
                raise ValueError(f"Invalid link matching {k}")
        if "ground_tie" in opts:
            pins = opts["ground_tie"]
            if (
                not opts["equal_via_count"]
                or not isinstance(pins, list)
                or len(pins) != 2
                or any(
                    not isinstance(s, str)
                    or s.count(".") != 1
                    or "*" in s
                    or not all(p and p.strip() == p for p in s.split("."))
                    or s in names
                    for s in pins
                )
                or pins[0] == pins[1]
            ):
                raise ValueError("Expected two distinct ground tie pins")


def _tree(board, net, start, ends):
    pads = [p for p in board.all_pads() if p.net_name == net]
    by_pin = {f"{p.designator}.{p.num}": p for p in pads}
    if (
        set(by_pin) != {start, *ends}
        or len(pads) != len(by_pin)
        or any(p.hole_diameter or p.layer_id not in (1, 2) for p in pads)
        or any(p.net_name == net for p in (*board.pours.values(), *board.fill_regions.values()))
    ):
        raise ValueError(f"Unexpected pads or plane on link net {net}")
    graph = defaultdict(list)
    for t in board.tracks.values():
        if t.net_name == net:
            a, b = [(t.layer_id, *pt) for pt in axis(t).coords]
            if t.layer_id not in (1, 2) or a == b or t.width <= 0:
                raise ValueError("Invalid link segment")
            graph[a].append((b, t.line_id))
            graph[b].append((a, t.line_id))
    for v in board.vias.values():
        if v.net_name != net:
            continue
        a, b = (1, v.x, v.y), (2, v.x, v.y)
        if (
            not graph[a]
            or not graph[b]
            or v.via_type.upper() != "NORMAL"
            or v.raw.get("unusedInnerLayers")
            or not 0 < v.hole_diameter < v.via_diameter
        ):
            raise ValueError("Invalid link via")
        graph[a].append((b, None))
        graph[b].append((a, None))
    terminals = {}
    for pin, pad in by_pin.items():
        shape = pad_shape(pad)
        hits = sorted(
            (math.dist(key[1:], (pad.x, pad.y)), key)
            for key in graph
            if key[0] == pad.layer_id and shape.covers(Point(key[1:]))
        )
        if not hits or (len(hits) > 1 and abs(hits[0][0] - hits[1][0]) < 1e-7):
            raise ValueError(f"Missing or ambiguous link terminal {pin}")
        terminals[pin] = hits[0][1]
    root = terminals[start]
    if (
        len(set(terminals.values())) != len(pads)
        or len(graph[root]) != 1
        or any(len(edges) == 1 and u not in terminals.values() for u, edges in graph.items())
        or sum(map(len, graph.values())) != 2 * (len(graph) - 1)
    ):
        raise ValueError("Link contains a cycle, dangling stub or ambiguous pin")
    parent, todo = {root: (None, None)}, [root]
    for node in todo:
        for nxt, key in graph[node]:
            if nxt not in parent:
                parent[nxt] = node, key
                todo.append(nxt)
    if len(parent) != len(graph):
        raise ValueError("Disconnected link graph")
    paths = {}
    for pin in ends:
        node = terminals[pin]
        lines, vias = [], []
        while node != root:
            node, key = parent[node]
            if key is None:
                vias.append(list(node[1:]))
            else:
                lines.append(key)
        paths[pin] = {
            "lines": lines[::-1],
            "vias_mil": vias[::-1],
            "length_mil": math.fsum(board.tracks[k].length_mil for k in lines),
        }
    return paths


def trace_link(board, policy):
    """Trace a native tree per net. The series component is a logical edge, never copper."""
    link = policy["link"]
    legs, branches = [], []
    for i, net in enumerate(policy["nets"]):
        src, a, b = (link[k][i] for k in ("source", "series_in", "series_out"))
        devices = [c for c in board.components.values() if c.designator == a.split(".")[0]]
        if (
            len(devices) != 1
            or {f"{p.designator}.{p.num}" for p in devices[0].pads} != {a, b}
            or len(devices[0].pads) != 2
            or str(devices[0].attrs.get("PhysPCB DNP", "no")).lower() == "yes"
            or str(devices[0].attrs.get("Add into BOM", "yes")).lower() == "no"
        ):
            raise ValueError("Missing, unpopulated or ambiguous link series device")
        upstream = _tree(board, net, src, [a])[a]
        ends = [e[i] for e in link["destinations"]]
        taps = [e[i] for e in link["taps"]]
        paths = _tree(board, link["nets"][i], b, ends + taps)
        main = set().union(*(paths[k]["lines"] for k in ends))
        for pin in taps:
            ids = [k for k in paths[pin]["lines"] if k not in main]
            branches.append(
                {
                    "pin": pin,
                    "net": link["nets"][i],
                    "lines": ids,
                    "length_mil": math.fsum(board.tracks[k].length_mil for k in ids),
                }
            )
        legs.append(
            {
                "net": net,
                "source": src,
                "series": [a, b],
                "value": devices[0].value,
                "upstream": upstream,
                "downstream_net": link["nets"][i],
                "destinations": {p: paths[p] for p in ends},
            }
        )
    paths = []
    for pins in link["destinations"]:
        lengths = [
            leg["upstream"]["length_mil"] + leg["destinations"][pin]["length_mil"]
            for leg, pin in zip(legs, pins)
        ]
        vias = [
            len(leg["upstream"]["vias_mil"]) + len(leg["destinations"][pin]["vias_mil"])
            for leg, pin in zip(legs, pins)
        ]
        paths.append(
            {"pins": pins, "planar_mil": lengths, "via_counts": vias, "skew_mil": abs(lengths[0] - lengths[1])}
        )
    return {"legs": legs, "paths": paths, "branches": branches}


def shared_lines(trace):
    return set().union(
        *(set.intersection(*(set(p["lines"]) for p in leg["destinations"].values())) for leg in trace["legs"])
    )


def field_section(part, stack, target, tolerance):
    """Use the same matrix solver on both sides of a width change, even for equal widths."""
    try:
        result = solve_pair_field(
            part["width_mil"], part["mate_width_mil"], part["gap_mil"], stack.h_mil, stack.er, stack.t_mil
        )
    except (ArithmeticError, ValueError):
        return dict(
            part,
            method="matrix_fvm",
            estimated_ohm=None,
            error_pct=None,
            within_target=False,
            field_failed=True,
        )
    error = 100 * abs(result.zdiff_ohm / target - 1)
    return dict(
        part,
        method="matrix_fvm",
        estimated_ohm=result.zdiff_ohm,
        error_pct=error,
        within_target=error <= tolerance,
        mesh_delta_pct=result.mesh_delta_pct,
    )


def link_sections(board, trace, planes, ground, stack, target, tolerance):
    """Keep only same-stage overlaps. Exclude taps and cross-orientation projections."""
    result = {}
    for n, path in enumerate(trace["paths"]):
        for stage in ("upstream", "downstream"):
            arms = [
                leg["upstream"] if stage == "upstream" else leg["destinations"][pin]
                for leg, pin in zip(trace["legs"], path["pins"])
            ]
            tracks = [board.tracks[k] for arm in arms for k in arm["lines"]]
            for part in sections(tracks, planes, ground, stack, target, tolerance, field=False):
                key = tuple(part["lines"])
                if key not in result:
                    result[key] = dict(
                        field_section(part, stack, target, tolerance), stage=stage, orientations=[]
                    )
                result[key]["orientations"].append(n)
    return list(result.values())


def _unpaired(board, parts, trace):
    """Union overlap intervals per native track. Never count one trace twice for two mates."""
    for i, path in enumerate(trace["paths"]):
        intervals = defaultdict(list)
        for part in parts:
            if i not in part["orientations"] or part["estimated_ohm"] is None:
                continue
            a, b = (board.tracks[k] for k in part["lines"])
            for t, u in ((a, b), (b, a)):
                _, _, lo, hi, _ = parallel_geometry(t, u)
                intervals[t.line_id].append((lo, hi))
        path["unpaired_mil"] = []
        for pin, leg, total in zip(path["pins"], trace["legs"], path["planar_mil"]):
            lengths = []
            for k in leg["upstream"]["lines"] + leg["destinations"][pin]["lines"]:
                end = 0.0
                for lo, hi in sorted(intervals[k]):
                    lengths.append(max(0.0, hi - max(lo, end)))
                    end = max(hi, end)
            path["unpaired_mil"].append(max(0.0, total - math.fsum(lengths)))


def link_check(board, policy, planes, stack, target, tolerance, rule=None):
    """A named upstream constraint also governs the continuation after the series elements."""
    link = policy["link"]
    ground = link["reference_net"]
    trace = trace_link(board, policy)
    nets = set(link["nets"])
    tracks = [t for t in board.tracks.values() if t.net_name in nets]
    width = policy["corridor"]["width_mil"]
    cores = {
        lid: {ground: layer[ground].buffer(-width / 2)} for lid, layer in planes.items() if ground in layer
    }
    parts = link_sections(board, trace, cores, ground, stack, target, tolerance)
    _unpaired(board, parts, trace)
    metrics = reference_metrics(tracks, cores, ground)
    source = reference_metrics(
        [t for t in board.tracks.values() if t.net_name in policy["nets"]], cores, ground
    )
    failed = []
    downstream = [s for s in parts if s["stage"] == "downstream"]
    extra = {}
    if opts := link.get("matching"):
        # Check whole paths separately. At a branch, linemerge on the entire
        # net could otherwise hide a gap by ending the run at the T junction.
        worst = 0.0
        for path in trace["paths"]:
            ids = [
                k
                for pin, leg in zip(path["pins"], trace["legs"])
                for k in leg["upstream"]["lines"] + leg["destinations"][pin]["lines"]
            ]
            m = reference_metrics([board.tracks[k] for k in ids], cores, ground)
            path["max_reference_gap_mil"] = m["max_reference_gap_mil"]
            worst = max(worst, path["max_reference_gap_mil"])
        skew = max(p["skew_mil"] for p in trace["paths"])
        equal = all(a == b for a, b in (p["via_counts"] for p in trace["paths"]))
        # Require support on ONE shared section, never a sum over multiple
        # projections, branches or orientations.
        supported = max(
            (
                longest_supported_strip(
                    *(board.tracks[k] for k in s["lines"]), cores.get(3 - s["layer"], {}).get(ground)
                )
                for s in downstream
                if s["within_target"] and len(s["orientations"]) == len(trace["paths"])
            ),
            default=0.0,
        )
        checks = {
            "max_skew_mil": skew <= opts["max_skew_mil"],
            "equal_via_count": equal or not opts["equal_via_count"],
            "max_reference_gap_mil": worst <= opts["max_reference_gap_mil"],
            "min_supported_in_band_mil": supported >= opts["min_supported_in_band_mil"],
        }
        if "delay" in opts:
            extra["delay"] = link_delay(board, trace, stack, target, opts["delay"])
            checks["max_skew_ps"] = extra["delay"]["passed"]
        failed.extend(k for k, ok in checks.items() if not ok)
        extra["matching"] = {
            "limits": opts,
            "checks": checks,
            "max_skew_mil": skew,
            "equal_via_count": equal,
            "max_reference_gap_mil": worst,
            "supported_in_band_mil": supported,
        }
    if rule:
        if ground != rule["reference_net"] or any(ground not in planes.get(3 - t.layer_id, {}) for t in tracks):
            failed.append("unverified_reference")
        if min(source["min_reference_pct"], metrics["min_reference_pct"]) < rule["min_reference_pct"]:
            failed.append("min_reference_pct")
        if (
            max(source["max_reference_gap_mil"], metrics["max_reference_gap_mil"])
            > rule["max_reference_gap_mil"]
        ) and "max_reference_gap_mil" not in failed:
            failed.append("max_reference_gap_mil")
        if any(p["max_strip_gap_mil"] > rule["max_reference_gap_mil"] for p in parts):
            failed.append("strip_gap")
        if any(not any(i in s["orientations"] for s in downstream) for i in range(len(trace["paths"]))) or any(
            p["estimated_ohm"] is None for p in parts
        ):
            failed.append("unmodelled_section")
        if any(p["estimated_ohm"] is not None and not p["within_target"] for p in parts):
            failed.append("max_section_error_pct")
        if any(max(p["unpaired_mil"]) > 1e-6 for p in trace["paths"]):
            failed.append("unpaired_path")
    return dict(
        pair="/".join(link["nets"]),
        target_ohm=target,
        width_mil=width,
        **metrics,
        failed=failed,
        passed=not failed,
        sections=downstream,
        trace=trace,
        source_reference=source,
        upstream_sections=[s for s in parts if s["stage"] == "upstream"],
        uniform_impedance_verified=False,
        constraints_required=bool(rule or extra),
        **extra,
    )
