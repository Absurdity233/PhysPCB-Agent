"""Read back a routed pair and describe the limits of its aggregate impedance estimate."""

from __future__ import annotations

from physpcb.agent.paired_route import _lengths, _min_gap
from physpcb.agent.signal_repair import _axis
from physpcb.copper import CopperModel
from physpcb.physics.impedance import JLCPCB_STACKUPS, diff_microstrip_zdiff_ohm
from physpcb.physics.loop_return import _ground_planes


def _geometry(board, nets):
    lines = sorted((t.net_name, t.layer_id, t.width, sorted(_axis(t).coords))
                   for t in board.tracks.values() if t.net_name in nets)
    vias = sorted((v.net_name, v.x, v.y, v.via_diameter, v.hole_diameter, v.via_type)
                  for v in board.vias.values() if v.net_name in nets)
    return lines, vias


def verify_pair(candidate, saved, route):
    """Ignore log order and record IDs, but reject even a length-preserving edit."""
    nets = set(route["after_mil"])
    if len(nets) != 2 or _geometry(candidate, nets) != _geometry(saved, nets):
        raise ValueError("Saved differential pair geometry differs from the selected candidate")


def _parallel(a, b, stack):
    # A symmetric microstrip approximation only makes sense for equal-width
    # tracks with actual parallel overlap. Do not extrapolate across fanouts.
    if a.layer_id != b.layer_id or a.net_name == b.net_name or abs(a.width - b.width) > 1e-6:
        return None
    dx, dy = (a.end_x - a.start_x) / a.length_mil, (a.end_y - a.start_y) / a.length_mil
    x, y = b.start_x - a.start_x, b.start_y - a.start_y
    u, v = b.end_x - a.start_x, b.end_y - a.start_y
    if abs(dx * (v - y) - dy * (u - x)) > 1e-6:
        return None
    lo, hi = sorted((x * dx + y * dy, u * dx + v * dy))
    overlap = min(hi, a.length_mil) - max(lo, 0.0)
    if overlap < 0.001:
        return None
    gap = abs(dx * y - dy * x) - a.width
    return dict(lines=[a.line_id, b.line_id], layer=a.layer_id, overlap_mil=round(overlap, 4),
                width_mil=a.width, gap_mil=round(gap, 4),
                estimated_ohm=diff_microstrip_zdiff_ohm(a.width, gap, stack.h_mil, stack.er, stack.t_mil))


def pair_review(board, route, config):
    tracks = [t for t in board.tracks.values() if t.net_name in route["after_mil"]]
    lengths = _lengths(tracks)
    planes, _, _ = _ground_planes(CopperModel(board))
    stack = JLCPCB_STACKUPS[config.stackup_code]
    sections, segments = [], []
    for idx, tr in enumerate(tracks):
        for mate in tracks[idx + 1:]:
            if section := _parallel(tr, mate, stack):
                sections.append(section)
        axis = _axis(tr)
        ref = 3 - tr.layer_id
        coverage = {net: axis.intersection(shape).length / axis.length
                    for net, shape in planes.get(ref, {}).items()}
        ground = max(coverage, key=coverage.get, default=None)
        segments.append(dict(line=tr.line_id, net=tr.net_name, layer=tr.layer_id,
                             width_mil=tr.width, length_mil=round(axis.length, 4),
                             start_mil=list(axis.coords[0]), end_mil=list(axis.coords[-1]),
                             reference_layer=ref, reference_net=ground,
                             ground_overlap_pct=round(100 * coverage.get(ground, 0), 3)))
    tolerance = config.thresholds.get("impedance_tolerance_pct", 10.0)
    for s in sections:
        s["within_target"] = abs(s["estimated_ohm"] / route["target_ohm"] - 1) * 100 <= tolerance
    trunk = [s for s in segments if s["layer"] == route["layer"] and s["width_mil"] == route["trunk_width_mil"]]
    return dict(pair=route["pair"], lengths_mil=lengths, skew_mm=(max(lengths.values()) - min(lengths.values())) * 0.0254,
                min_gap_mil=round(_min_gap(tracks), 4), segments=segments,
                trunk_reference_pct=[s["ground_overlap_pct"] for s in trunk],
                out_of_target_sections=sum(not s["within_target"] for s in sections),
                uniform_impedance_verified=False,
                parallel_sections=sections, scope="nominal_geometry_screening")
