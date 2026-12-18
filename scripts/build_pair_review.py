"""Rebuild the self-contained envmon viewer from a verified optimization directory."""

from __future__ import annotations

import argparse
from collections import defaultdict
import json
import math
from pathlib import Path
import re

from shapely.geometry import LineString, Point, box
from shapely.ops import unary_union

from physpcb.agent.optimizer import _hashes
from physpcb.agent.pair_chain import trace_chain, verify_chain
from physpcb.agent.pair_corridor import corridor_metrics
from physpcb.agent.pair_ground import verify_extensions
from physpcb.agent.pair_transfer import verify_transfers
from physpcb.copper import CopperModel, pad_shape, solid_components
from physpcb.parser import parse_epcb2
from physpcb.physics.field_2d_em import solve_2d_cross_section_impedance
from physpcb.physics.impedance import JLCPCB_STACKUPS, analyze_controlled_impedance
from physpcb.physics.loop_return import _ground_planes
from physpcb.physics.pair_return import return_geometry, return_review
from physpcb.physics.pair_sections import _runs, axis, check_pairs
from physpcb.project_config import load_project_config
from physpcb.tx_engine import sha256_file

if __package__:
    from .release_audit import check_envmon
else:
    from release_audit import check_envmon


DOCS = Path(__file__).resolve().parents[1] / "docs"
NETS = ("USB_DP", "USB_DM")


def _path(coords):
    return "M" + "L".join(f"{x:.2f},{1000-y:.2f}" for x, y in coords)


def _obstructions(copper, pads, ref, gap):
    """Show actual copper under this gap, without clearance inflation or DRC inference."""
    groups = {}
    for idx in copper.query(ref, gap):
        item = copper.items[idx]
        if item.kind in ("POUR", "FILL") and item.net_name == "GND":
            continue
        if item.shape.intersection(gap).length < 1e-5:
            continue
        label = item.net_name or "未命名铜"
        if item.kind == "PAD" and item.element_id in pads:
            p = pads[item.element_id]
            label += f" ({p.designator}.{p.num})"
        groups.setdefault(label, []).append(item.shape)
    parts = []
    for label, shapes in sorted(groups.items()):
        shape = unary_union(shapes)
        area = shape.intersection(gap.buffer(31))
        parts.append(dict(label=label, length=gap.intersection(shape).length,
                          d="".join(_path(r.coords)+"Z" for poly in solid_components(area)
                                    for r in (poly.exterior, *poly.interiors))))
    return parts


def _profile(board, copper, planes, width):
    """Project individual connected intervals onto arclength, starting at U1."""
    chains = trace_chain(board, NETS, 2)
    pads = {p.pad_id: p for p in board.all_pads()}
    tracks = [t for t in board.tracks.values() if t.net_name in NETS]
    metrics = corridor_metrics(tracks, planes, "GND", width)
    profiles = []
    for net in NETS:
        chain = chains[net]
        reverse = chain["terminals"][-1]["designator"] == "U1"
        order = -1 if reverse else 1
        ends = [p["designator"]+"."+p["pin"] for p in chain["terminals"][::order]]
        spans, gaps = [], []
        for span in chain["spans"][::order]:
            path = LineString(span["points"][::order])
            plane = planes[3-span["layer"]]["GND"]

            def intervals(area):
                return sorted(sorted([path.project(Point(p.coords[0])), path.project(Point(p.coords[-1]))])
                              for p in _runs(path.intersection(area)))

            spans.append(dict(layer=span["layer"], lines=span["lines"], length=path.length,
                              center=intervals(plane), wide=intervals(plane.buffer(-width/2))))
            gaps.extend((part.length, len(spans)-1, part) for part in _runs(path.difference(plane)))
        longest = [dict(length=length, index=i, path=_path(part.coords),
                        hits=_obstructions(copper, pads, 3-spans[i]["layer"], part))
                   for length, i, part in sorted(gaps, key=lambda row: -row[0])[:2]]
        measured = sum(b-a for s in spans for a, b in s["wide"])
        if abs(measured - metrics["supported_mil"][net]) > 1e-5:
            raise ValueError("Coverage bars disagree with connected ground geometry")
        profiles.append(dict(ends=ends, spans=spans, length=chain["length_mil"], longest=longest,
                             pct=metrics["supported_pct"][net], gap=metrics["longest_gap_mil"][net]))
    return profiles


def _returns(board, geom, width):
    tracks = [t for t in board.tracks.values() if t.net_name in NETS]
    if geom is None:
        raise ValueError("Missing return copper for viewer")
    summary = return_review(board, tracks, geom, width)
    data = dict(summary=summary, cores=[], lands=[], holes=[])
    viewport = box(405, 430, 959, 985)
    for layer in (1, 2):
        core = geom.cores[layer].intersection(viewport).simplify(.08)
        data["cores"].append("".join(_path(ring.coords)+"Z" for p in solid_components(core)
                                     for ring in (p.exterior, *p.interiors)))
    for p in summary["pads"]:
        pad = geom.pads[p["pad"]][1]
        data["lands"].append(dict(layer=pad.layer_id, d=_path(pad.shape.exterior.coords)+"Z",
                                  hops=p["min_transfers"], xy=list(pad.xy)))
    for uid in sorted(geom.transfers):
        x, y = geom.transfers[uid]
        if viewport.covers(Point(x, y)):
            v = board.vias[uid]
            data["holes"].append(dict(x=x, y=y, h=v.hole_diameter, d=v.via_diameter))
    return data


def _geometry(board, detours, width, show_return):
    copper = CopperModel(board)
    planes = _ground_planes(copper, require_pad=True)[0]
    geom = return_geometry(board, copper, "GND", width) if show_return else None
    paths = []
    for layer in (1, 2):
        area = planes[layer]["GND"].intersection(box(405, 430, 959, 985)).simplify(.12)
        paths.append("".join(_path(ring.coords) + "Z" for poly in solid_components(area)
                             for ring in (poly.exterior, *poly.interiors)))
    lines = []
    for t in board.tracks.values():
        if t.net_name in NETS:
            uncovered = axis(t).difference(planes[3-t.layer_id]["GND"])
            missing = axis(t).difference(geom.cores[3-t.layer_id]) if geom else uncovered
            lines.append(dict(i=t.line_id, n=NETS.index(t.net_name), l=t.layer_id,
                              x=t.start_x, y=t.start_y, u=t.end_x, v=t.end_y, w=t.width,
                              returnGaps="".join(_path(part.coords) for part in _runs(missing)),
                              gaps="".join(_path(part.coords) for part in _runs(uncovered))))
    vias = [dict(x=v.x, y=v.y, d=v.via_diameter, h=v.hole_diameter, n=NETS.index(v.net_name))
            for v in board.vias.values() if v.net_name in NETS]
    neighbor = [dict(net=t.net_name, l=t.layer_id, x=t.start_x, y=t.start_y, u=t.end_x, v=t.end_y, w=t.width)
                for t in board.tracks.values() if any(t.net_name == d["net"] and t.layer_id == d["layer"]
                                                     for d in detours)]
    pads = [dict(n=NETS.index(p.net_name), label=f"{p.designator}.{p.num}", l=p.layer_id,
                 x=p.x, y=p.y, d=_path(pad_shape(p).exterior.coords)+"Z")
            for p in board.all_pads() if p.net_name in NETS]
    return dict(lines=lines, vias=vias, gnd=paths, neighbor=neighbor, pads=pads,
                returns=_returns(board, geom, width) if show_return else None,
                profiles=_profile(board, copper, planes, width) if width else [])


def _strict_review(board, config):
    """Recompute the stricter screen on the saved file, outside the original sign-off."""
    rows = []
    for corner in config.optimization.corners:
        trial, _, _ = corner.apply(board, config.power_spec, config.runtime_options)
        impedance = analyze_controlled_impedance(trial, stackup_code=config.stackup_code)
        check, = check_pairs(trial, CopperModel(trial), impedance, config, copper_scale=corner.copper_scale)
        sections = check["sections"]
        rows.append(dict(name=corner.name, failed=check["failed"], passed=check["passed"],
                         sections=len(sections), outside=sum(s["estimated_ohm"] is not None
                                                             and not s["within_target"] for s in sections),
                         unknown=sum(s["estimated_ohm"] is None for s in sections),
                         max_reference_gap_mil=check["max_reference_gap_mil"],
                         min_reference_pct=check["min_reference_pct"]))
    return rows


def _downstream(source, saved):
    """Report any edits outside the modelled pair, on the resistor-to-connector side."""
    nets = {n+"_C" for n in NETS}

    def geometry(board):
        widths = defaultdict(list)
        for track in board.tracks.values():
            if track.net_name in nets:
                a, b = sorted(axis(track).coords)
                widths[track.net_name, track.layer_id, a, b].append(track.width)
        vias = sorted((v.net_name, v.x, v.y, v.via_diameter, v.hole_diameter, v.via_type)
                      for v in board.vias.values() if v.net_name in nets)
        return widths, vias

    before, vias = geometry(source)
    after, final_vias = geometry(saved)
    if (not before or before.keys() != after.keys() or vias != final_vias
            or any(len(before[k]) != len(after[k]) for k in before)):
        return "电阻后支路的几何需要单独复核。"
    count = sum(map(len, before.values()))
    notes = [f"电阻后两网保留了 {count} 段走线的中心线和 {len(vias)} 个过孔。"]
    for key in sorted(before):
        net, layer, a, b = key
        for old, new in zip(sorted(before[key]), sorted(after[key]), strict=True):
            if old != new:
                notes.append(f"{net} 在第 {layer} 层有一段长 {math.dist(a,b):.3f} mil 的走线，"
                             f"宽度从 {old:g} 变为 {new:g} mil。")
    return "".join(notes)


def build(folder):
    report = json.loads((folder / "optimization.json").read_text("utf-8"))
    original = folder.resolve() / "original"
    routing = report["settings"].get("pair_routing", {})
    profile = "physpcb.envmon-fanout.json" if routing else "holdout/envmon.json"
    strict_profile = "physpcb.envmon-strict.json"
    if routing.get("full_chain"):
        profile, strict_profile = "physpcb.envmon-chain.json", "physpcb.envmon-chain-strict.json"
    if routing.get("return_path"):
        profile, strict_profile = "physpcb.envmon-return.json", "physpcb.envmon-return-strict.json"
        if routing["return_path"].get("max_bevel_trials") == 8:
            profile = "physpcb.envmon-bevel.json"
    if routing.get("joint"):
        profile, strict_profile = "physpcb.envmon-joint.json", "physpcb.envmon-joint-strict.json"
        if routing["return_path"].get("max_bevel_trials", 4) == 4:
            profile = "physpcb.envmon-joint-coverage.json"
    config = load_project_config(original, DOCS / profile)
    if report["settings"].get("pair_routing", {}) != config.optimization.pair_routing:
        raise ValueError("Mismatched routing profile")
    source = parse_epcb2(original, pcb_uuid=config.pcb_uuid)
    if (_hashes(original) != report["original_files"]
            or sha256_file(source.epcb2_path) != report["original_sha256"]):
        raise ValueError("Original snapshot changed")
    proof = check_envmon(report, config)
    saved = parse_epcb2(proof["best_project"], pcb_uuid=config.pcb_uuid)
    route = proof["route"]
    verify_extensions(saved, route["ground_extensions"])
    verify_chain(saved, route)
    verify_transfers(saved, route)
    stack = JLCPCB_STACKUPS[config.stackup_code]
    review = report["pair_review"]
    if review["constraints_required"]:
        raise ValueError("Expected a verified aggregate-impedance profile")
    fields = [s["estimated_ohm"] if s.get("method") == "matrix_fvm" else solve_2d_cross_section_impedance(
        structure="MICROSTRIP_DIFF", w_mil=s["width_mil"], spacing_or_gap_mil=s["gap_mil"],
        h_mil=stack.h_mil, er=stack.er, t_mil=stack.t_mil, render_svg=False,
    ).z0_or_zdiff_ohm for s in review["parallel_sections"]]

    def measured(corner):
        return next(i["measured_ohm"] for i in corner["impedance_checks"] if i["net"] == route["pair"])

    corners = [[b["name"], measured(a), measured(b), b["drop_mv"], b["temp_c"]] for a, b in
               zip(report["candidates"][0]["corners"], report["official"]["verified_corners"], strict=True)]
    width = review.get("corridor", {}).get("width_mil")
    detours = [p for p in [route.get("reference_detour"), *route.get("additional_detours", [])] if p]
    boards = [_geometry(board, detours, width, routing.get("return_path")) for board in (source, saved)]
    if routing.get("return_path") and boards[1]["returns"]["summary"] != review["return_path"]:
        raise ValueError("Saved return geometry disagrees with report")
    strict = _strict_review(saved, load_project_config(original, DOCS / strict_profile))
    payload = dict(boards=boards, proof=proof["best_sha256"],
                   source=report["original_sha256"], uuid=config.pcb_uuid, review=review, route=route,
                   fields=fields, delta=report["decision"]["delivered_disturbance"], corners=corners,
                   strict_review=strict, downstream=_downstream(source, saved))
    html = DOCS / "envmon-pair-review.html"
    text = html.read_text("utf-8")
    data = json.dumps(payload, separators=(",", ":"), ensure_ascii=False, allow_nan=False).replace("<", "\\u003c")
    text, count = re.subn(r'(?<=id="data">).*?(?=</script>)', lambda _: data, text, flags=re.S)
    if count != 1:
        raise ValueError("Expected one data element in viewer")
    html.write_text(text, encoding="utf-8")
    print(html, proof["best_sha256"], fields)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    build(parser.parse_args().folder)
