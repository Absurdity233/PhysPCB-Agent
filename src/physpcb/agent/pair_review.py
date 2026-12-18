"""Read back a routed pair and describe the limits of its aggregate impedance estimate."""

from __future__ import annotations

import math

from physpcb.agent.pair_ground import verify_extensions
from physpcb.agent.pair_bridge import verify_bridge
from physpcb.agent.pair_chain import verify_chain
from physpcb.agent.pair_corridor import corridor_metrics
from physpcb.agent.pair_transfer import verify_transfers
from physpcb.agent.paired_route import _lengths, _min_gap
from physpcb.agent.signal_repair import _axis
from physpcb.copper import CopperModel
from physpcb.physics.impedance import JLCPCB_STACKUPS
from physpcb.physics.pair_link import trace_link, link_check
from physpcb.physics.pair_return import return_geometry, return_review
from physpcb.physics.pair_sections import reference_metrics, sections
from physpcb.physics.loop_return import _ground_planes


def _geometry(board, nets):
    lines = sorted((t.net_name, t.layer_id, t.width, sorted(_axis(t).coords))
                   for t in board.tracks.values() if t.net_name in nets)
    vias = sorted((v.net_name, v.x, v.y, v.via_diameter, v.hole_diameter, v.via_type)
                  for v in board.vias.values() if v.net_name in nets)
    return lines, vias


def _verify_matching(board, link):
    opts = link["policy"]["link"].get("matching")
    if not opts:
        return
    move = link.get("tuning", {}).get("matching")
    if not move or math.dist(move["from_mil"], move["to_mil"]) > opts["max_via_shift_mil"]:
        raise ValueError("Unverified link via migration")
    locations = {(v.x, v.y) for v in board.vias.values() if v.net_name == move["net"]}
    if (tuple(move["from_mil"]) in locations
            or any(tuple(pt) not in locations for pt in [move["to_mil"], *move["added_vias_mil"]])):
        raise ValueError("Saved link via migration changed")
    ground = link["policy"]["link"]["reference_net"]
    tie = move.get("ground_tie")
    if opts.get("ground_tie") and move["added_vias_mil"] and not tie:
        raise ValueError("Missing ground tie")
    if tie:
        if tie["ground"] != ground or sorted(tie["tie_pins"].values()) != sorted(opts["ground_tie"]):
            raise ValueError("Saved launch ground tie changed")
        verify_extensions(board,[tie])


def verify_pair(candidate, saved, route):
    """Ignore log order and record IDs, but reject even a length-preserving edit."""
    verify_extensions(saved, route.get("ground_extensions"))
    verify_transfers(saved, route)
    verify_bridge(saved, route.get("bridge"))
    if link := route.get("link"):
        policy = link["policy"]
        continuation = set(policy["link"]["nets"])
        if _geometry(candidate, continuation) != _geometry(saved, continuation):
            raise ValueError("Saved link continuation changed")
        def pins(board):
            return {p.pad_id: p for p in board.all_pads() if p.net_name in continuation}
        if pins(candidate) != pins(saved):
            raise ValueError("Saved link terminal changed")
        _verify_matching(saved, link)
        trace = trace_link(saved, policy)
        if trace["paths"] != link["trace"]["paths"] or [p["value"] for p in trace["legs"]] != [
                p["value"] for p in link["trace"]["legs"]]:
            raise ValueError("Saved link changed series elements or signal paths")
    nets = set(route["after_mil"])
    if len(nets) != 2 or _geometry(candidate, nets) != _geometry(saved, nets):
        raise ValueError("Saved differential pair geometry differs from the selected candidate")
    verify_detour(candidate, saved, route.get("reference_detour"))
    for change in route.get("additional_detours", []):
        verify_detour(candidate, saved, change)
    anchors = {key for p in route.get("ground_extensions", []) for attr in ("pad_anchors","tie_pins")
               for key in p.get(attr, {})}
    if anchors:
        def lands(board):
            return {p.pad_id: p for p in board.all_pads() if p.pad_id in anchors}
        if lands(candidate) != lands(saved):
            raise ValueError("Saved ground pad geometry changed")
    verify_chain(saved, route)


def verify_detour(candidate, saved, detour):
    if detour:
        nets = {detour["net"]}
        if _geometry(candidate, nets) != _geometry(saved, nets):
            raise ValueError("Saved reference detour differs from the selected candidate")


def pair_review(board, route, config):
    tracks = [t for t in board.tracks.values() if t.net_name in route["after_mil"]]
    lengths = _lengths(tracks)
    copper = CopperModel(board)
    planes, _, _ = _ground_planes(copper, require_pad=True)
    stack = JLCPCB_STACKUPS[config.stackup_code]
    rule = next((r for r in config.optimization.pair_constraints if set(r["nets"]) == set(lengths)), {})
    metrics = reference_metrics(tracks, planes, rule.get("reference_net"))
    ground = metrics["reference_net"]
    tolerance = rule.get("max_section_error_pct", config.thresholds.get("impedance_tolerance_pct", 10.0))
    parts = sections(tracks, planes, ground, stack, route["target_ohm"], tolerance)
    modelled = [s for s in parts if s["estimated_ohm"] is not None]
    segments = []
    for tr in tracks:
        axis = _axis(tr)
        ref = 3 - tr.layer_id
        plane = planes.get(ref, {}).get(ground)
        coverage = axis.intersection(plane).length / axis.length if plane is not None else 0.
        segments.append(dict(line=tr.line_id, net=tr.net_name, layer=tr.layer_id,
                             width_mil=tr.width, length_mil=round(axis.length, 4),
                             start_mil=list(axis.coords[0]), end_mil=list(axis.coords[-1]),
                             reference_layer=ref, reference_net=ground,
                             ground_overlap_pct=round(100 * coverage, 3)))
    trunk = [s for s in segments if s["layer"] == route["layer"] and s["width_mil"] == route["trunk_width_mil"]]
    extra = {}
    routing = config.optimization.pair_routing
    if set(routing.get("nets", [])) == set(lengths) and routing.get("corridor"):
        extra["corridor"] = corridor_metrics(tracks, planes, ground, routing["corridor"]["width_mil"])
        if route.get("bridge"):
            extra["bridge"] = route["bridge"]
        if link := routing.get("link"):
            extra["link"] = link_check(board, routing, planes, stack, route["target_ohm"], tolerance, rule)
            continuation = [t for t in board.tracks.values() if t.net_name in link["nets"]]
            extra["link"]["corridor"] = corridor_metrics(continuation, planes, ground, routing["corridor"]["width_mil"])
        if routing.get("return_path"):
            width = routing["corridor"]["width_mil"]
            geom = return_geometry(board, copper, ground, width)
            extra["return_path"] = return_review(board, tracks, geom, width)
    return dict(pair=route["pair"], lengths_mil=lengths, skew_mm=(max(lengths.values()) - min(lengths.values())) * 0.0254,
                min_gap_mil=round(_min_gap(tracks), 4), segments=segments,
                trunk_reference_pct=[s["ground_overlap_pct"] for s in trunk],
                out_of_target_sections=sum(not s["within_target"] for s in modelled),
                unmodelled_sections=[s for s in parts if s["estimated_ohm"] is None],
                reference=metrics, section_tolerance_pct=tolerance, constraints_required=bool(rule),
                uniform_impedance_verified=False,
                parallel_sections=modelled, scope="nominal_geometry_screening", **extra)
