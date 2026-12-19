"""Two-layer differential screening on the actual connected reference copper."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import replace
from itertools import combinations
import math

from shapely.geometry import LineString, MultiLineString, Polygon
from shapely.ops import linemerge

from physpcb.copper import solid_components
from physpcb.physics.impedance import JLCPCB_STACKUPS, diff_microstrip_zdiff_ohm
from physpcb.physics.loop_return import _ground_planes, _is_gnd_net
from physpcb.physics.pair_field import solve_pair_field


def validate_pair_routing(options):
    required = {"nets", "max_via_shift_mil", "movable_nets"}
    if (not isinstance(options, dict) or not required <= options.keys()
            or options.keys() - required - {"full_chain", "corridor", "return_path", "joint", "link"}
            or type(options.get("full_chain", False)) is not bool):
        raise ValueError("Invalid optimization.pair_routing fields")
    if "return_path" in options:
        policy = options["return_path"]
        if (not isinstance(policy, dict)
                or set(policy) - {"max_transfer_vias", "max_bevel_trials"} != {"pad_anchors", "max_detours"}
                or not options.get("full_chain") or "corridor" not in options
                or type(policy["max_detours"]) is not int or not 0 <= policy["max_detours"] <= 3
                or type(policy.get("max_transfer_vias", 0)) is not int
                or not 0 <= policy.get("max_transfer_vias", 0) <= 3
                or type(policy.get("max_bevel_trials", 4)) is not int
                or not 1 <= policy.get("max_bevel_trials", 4) <= 8
                or not isinstance(policy["pad_anchors"], list)
                or any(not isinstance(s, str) or s.count(".") != 1 or "*" in s
                       or any(not x or x.strip() != x for x in s.split(".")) for s in policy["pad_anchors"])
                or len(set(policy["pad_anchors"])) != len(policy["pad_anchors"])):
            raise ValueError("Invalid pair_routing.return_path anchors, chain or search budget")
    if "joint" in options:
        limits = options["joint"]
        if (not isinstance(limits, dict)
                or set(limits) - {"parallel_relief"} != {"max_offset_mil", "max_added_length_mil", "max_plans"}
                or type(limits.get("parallel_relief", False)) is not bool
                or (limits.get("parallel_relief") and not options.get("link"))
                or not options.get("return_path", {}).get("max_detours") or not options["movable_nets"]
                or type(limits["max_plans"]) is not int or not 1 <= limits["max_plans"] <= 8
                or any(type(limits[k]) not in (int, float) or not 0 < limits[k] <= 100
                       for k in ("max_offset_mil", "max_added_length_mil"))):
            raise ValueError("Invalid pair_routing.joint clearance or search budget")
    if "corridor" in options:
        bounds = options["corridor"]
        if (not isinstance(bounds, dict) or bounds.keys() - {"stitch", "bridge_via"} != {"width_mil", "max_area_mm2"}
                or type(bounds.get("stitch", False)) is not bool
                or type(bounds.get("bridge_via", False)) is not bool
                or (bounds.get("bridge_via") and not options.get("return_path", {}).get("max_transfer_vias"))
                or any(type(v) not in (int, float) or not math.isfinite(v)
                       for k,v in bounds.items() if k not in ("stitch", "bridge_via"))
                or not 6 <= bounds["width_mil"] <= 100 or not bounds["max_area_mm2"] > 0):
            raise ValueError("Invalid pair_routing.corridor geometry or area")
    nets, movable, shift = (options[k] for k in ("nets", "movable_nets", "max_via_shift_mil"))
    if (not isinstance(nets, list) or len(nets) != 2 or not isinstance(movable, list)
            or any(not isinstance(n, str) or not n or n != n.strip() or _is_gnd_net(n) for n in nets + movable)
            or len(set(n.upper() for n in nets + movable)) != len(nets + movable)
            or type(shift) not in (int, float) or not 0 <= shift <= 100):
        raise ValueError("Invalid pair_routing nets or maximum displacement")
    if "link" in options:
        from physpcb.physics.pair_link import validate_link
        validate_link(options)


def validate_pair_constraints(rules):
    """Each explicitly named pair has one ground, shared by both legs on all layers."""
    if not isinstance(rules, list):
        raise ValueError("optimization.pair_constraints must be a list")
    seen = set()
    limits = {"min_reference_pct", "max_reference_gap_mil", "max_section_error_pct"}
    for rule in rules:
        if not isinstance(rule, dict) or rule.keys() != limits | {"nets", "reference_net"}:
            raise ValueError("Invalid pair_constraints fields")
        nets, ground = rule["nets"], rule["reference_net"]
        if (not isinstance(nets, list) or len(nets) != 2
                or not all(isinstance(n, str) and n and n == n.strip() for n in nets)
                or len(set(nets)) != 2 or seen.intersection(nets)
                or not isinstance(ground, str) or not _is_gnd_net(ground) or ground != ground.strip() or ground in nets):
            raise ValueError("Expected distinct signal nets and a ground reference in pair_constraints")
        seen.update(nets)
        for name in limits:
            x = rule[name]
            if (type(x) not in (float, int) or not math.isfinite(x) or x < 0
                    or (name.endswith("_pct") and x > 100)):
                raise ValueError(f"Invalid pair_constraints.{name}")


def axis(t):
    return LineString([(t.start_x, t.start_y), (t.end_x, t.end_y)])


def _runs(geom):
    if geom.geom_type == "LineString":
        if geom.length:
            yield geom
    else:
        for part in getattr(geom, "geoms", ()):
            yield from _runs(part)


def _coverage(line, plane):
    if plane is None:
        return 0., line.length
    gaps = [part.length for part in _runs(line.difference(plane))]
    return max(0., line.length - math.fsum(gaps)), max(gaps, default=0.)


def reference_metrics(tracks, planes, ground=None):
    """Join touching legs before measuring gaps, so a bend cannot hide a long break."""
    paths = defaultdict(list)
    for t in tracks:
        paths[t.net_name, 3 - t.layer_id].append(axis(t))
    chains = []
    for (net, layer), lines in sorted(paths.items()):
        for line in _runs(linemerge(MultiLineString(lines))):
            chains.append((net, layer, line))
    choices = {ground} if ground else {g for _, layer, _ in chains for g in planes.get(layer, {})}

    def measure(gnd):
        totals, covered, worst = defaultdict(float), defaultdict(float), 0.
        for net, layer, line in chains:
            length, gap = _coverage(line, planes.get(layer, {}).get(gnd))
            totals[net] += line.length
            covered[net] += length
            worst = max(worst, gap)
        pct = {n: 100 * (covered[n] / length) for n, length in totals.items()}
        return dict(reference_net=gnd, reference_pct=pct, min_reference_pct=min(pct.values(), default=0.),
                    max_reference_gap_mil=worst)

    return max((measure(g) for g in sorted(choices) or [None]),
               key=lambda m: (m["min_reference_pct"], -m["max_reference_gap_mil"]))


def _strip_gaps(strip, plane, project):
    """Project every uncovered polygon, including internal slots, onto the pair axis."""
    intervals = []
    for part in solid_components(strip.difference(plane)):
        positions = [project(x, y) for x, y in part.exterior.coords]
        intervals.append((min(positions), max(positions)))
    merged = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1] = merged[-1][0], max(end, merged[-1][1])
        else:
            merged.append((start, end))
    return merged


def _strip_metrics(strip, plane, project, lo, hi):
    gaps = [end - start for start, end in _strip_gaps(strip, plane, project)]
    return max(0., hi - lo - sum(gaps)), max(gaps, default=0.)


def longest_supported_strip(a, b, plane):
    """Longest contiguous interval with ground across the whole pair."""
    geom = parallel_geometry(a, b)
    if not geom or plane is None:
        return 0.
    strip, project, lo, hi, _ = geom
    start, longest = lo, 0.
    for x, y in _strip_gaps(strip, plane, project):
        longest = max(longest, x - start)
        start = max(start, y)
    return max(longest, hi - start)


def parallel_geometry(a, b):
    """Shared projection for the routing envelope and independently measured slots."""
    if a.net_name == b.net_name or a.layer_id != b.layer_id or min(a.length_mil, b.length_mil) <= 0:
        return None
    dx, dy = (a.end_x - a.start_x) / a.length_mil, (a.end_y - a.start_y) / a.length_mil
    if abs(dx * (b.end_y - b.start_y) - dy * (b.end_x - b.start_x)) > 1e-6:
        return None

    def project(x, y):
        return dx * (x - a.start_x) + dy * (y - a.start_y)

    def point(s, offset):
        return a.start_x + dx * s - dy * offset, a.start_y + dy * s + dx * offset

    lo, hi = sorted((project(b.start_x, b.start_y), project(b.end_x, b.end_y)))
    lo, hi = max(lo, 0.), min(hi, a.length_mil)
    if hi - lo <= 1e-8:
        return None
    offset = dx * (b.start_y - a.start_y) - dy * (b.start_x - a.start_x)
    strip = Polygon([point(lo, 0), point(hi, 0), point(hi, offset), point(lo, offset)])
    return strip, project, lo, hi, abs(offset)


def parallel_section(a, b, stack, plane=None, *, field=False):
    """Clip to overlap. Defer expensive asymmetric solves during layout enumeration."""
    geometry = parallel_geometry(a, b)
    if not geometry:
        return None
    strip, project, lo, hi, offset = geometry
    gap = abs(offset) - (a.width + b.width) / 2
    supported, worst = 0., hi - lo
    if plane is not None and gap > 0:
        supported, worst = _strip_metrics(strip, plane, project, lo, hi)
    z, diagnostics = None, {}
    if abs(a.width - b.width) <= 1e-6 and gap >= 2. and a.width >= 1.:
        z = diff_microstrip_zdiff_ohm(a.width, gap, stack.h_mil, stack.er, stack.t_mil)
    elif field and gap >= 2. and min(a.width, b.width) >= 1.:
        try:
            result = solve_pair_field(a.width, b.width, gap, stack.h_mil, stack.er, stack.t_mil)
            z = result.zdiff_ohm
            diagnostics.update(method="matrix_fvm", mesh_delta_pct=result.mesh_delta_pct)
        except (ValueError, ArithmeticError):
            diagnostics.update(field_failed=True)
    return dict(lines=[a.line_id, b.line_id], layer=a.layer_id, overlap_mil=round(hi - lo, 4),
                width_mil=a.width, mate_width_mil=b.width, gap_mil=round(gap, 4),
                supported_mil=round(supported, 4), max_strip_gap_mil=worst, estimated_ohm=z, **diagnostics)


def sections(tracks, planes, ground, stack, target, tolerance, *, field=True):
    results = []
    for a, b in combinations(tracks, 2):
        section = parallel_section(a, b, stack, planes.get(3 - a.layer_id, {}).get(ground), field=field)
        if section:
            z = section["estimated_ohm"]
            error = None if z is None else abs(z - target) * 100 / target
            section.update(error_pct=error, within_target=error is not None and error <= tolerance + 1e-10)
            results.append(section)
    return results


def check_pairs(board, copper, impedance, config, *, copper_scale=1.):
    """Rebuild from each corner, including originals, alternate strategies and editor saves."""
    rules = config.optimization.pair_constraints
    planes = _ground_planes(copper, require_pad=True)[0]
    stack = JLCPCB_STACKUPS[config.stackup_code]
    stack = replace(stack, outer_copper_oz=stack.outer_copper_oz * copper_scale)
    checks = []
    for rule in rules:
        nets, ground = set(rule["nets"]), rule["reference_net"]
        tracks = [t for t in board.tracks.values() if t.net_name in nets]
        item = next((i for i in impedance.items if i.mode == "DIFF"
                     and {board.tracks[k].net_name for k in i.track_ids} == nets), None)
        check = dict(pair="/".join(sorted(nets)), passed=False, reference_net=ground, failed=[])
        checks.append(check)
        failed = check["failed"]
        if not item or any(t.length_mil <= 0 for t in tracks):
            failed.append("missing_pair")
            continue
        if stack.layers != 2 or any(layer not in (1, 2) for layer in copper.layers):
            failed.append("unsupported_stackup")
            continue
        if copper.unverified or any(ground not in planes.get(3 - t.layer_id, {}) for t in tracks):
            failed.append("unverified_reference")
        metrics = reference_metrics(tracks, planes, ground)
        parts = sections(tracks, planes, ground, stack, item.target_ohm, rule["max_section_error_pct"])
        check.update(metrics, target_ohm=item.target_ohm, copper_mil=stack.t_mil, sections=parts)
        if metrics["min_reference_pct"] < rule["min_reference_pct"]:
            failed.append("min_reference_pct")
        if metrics["max_reference_gap_mil"] > rule["max_reference_gap_mil"]:
            failed.append("max_reference_gap_mil")
        if any(p["max_strip_gap_mil"] > rule["max_reference_gap_mil"] for p in parts):
            failed.append("strip_gap")
        if not parts or any(p["estimated_ohm"] is None for p in parts):
            failed.append("unmodelled_section")
        if any(p["estimated_ohm"] is not None and not p["within_target"] for p in parts):
            failed.append("max_section_error_pct")
        check["passed"] = not failed
    policy = config.optimization.pair_routing
    if link := policy.get("link"):
        from physpcb.physics.pair_link import link_check
        rule = next((r for r in rules if set(r["nets"]) == set(policy["nets"])), None)
        item = next((i for i in impedance.items if i.mode == "DIFF"
                     and {board.tracks[k].net_name for k in i.track_ids} == set(policy["nets"])), None)
        try:
            if (not item or stack.layers != 2 or copper.unverified or set(copper.layers) != {1,2}
                    or any(link["reference_net"] not in planes.get(layer, {}) for layer in (1,2))):
                raise ValueError("Missing verified two-layer link reference or source pair")
            tolerance = rule["max_section_error_pct"] if rule else config.thresholds.get("impedance_tolerance_pct",10.)
            checks.append(link_check(board, policy, planes, stack, item.target_ohm, tolerance, rule))
        except ValueError as exc:
            checks.append(dict(pair="/".join(link["nets"]), reference_net=link["reference_net"],
                               passed=False, failed=["invalid_link"], reason=str(exc)))
    return checks
