"""Recompute, verify and visualize signed envmon series-link runs, entirely offline."""

import argparse
import json
import math
from dataclasses import replace
from functools import lru_cache
from pathlib import Path

from shapely.geometry import MultiLineString, box
from shapely.ops import linemerge

from physpcb.agent.optimizer import _hashes
from physpcb.agent.pair_review import pair_review, verify_pair
from physpcb.copper import CopperModel, pad_shape, solid_components
from physpcb.parser import parse_epcb2
from physpcb.physics.field_2d_em import C0_M_S, solve_2d_cross_section_impedance
from physpcb.physics.impedance import JLCPCB_STACKUPS, analyze_controlled_impedance
from physpcb.physics.loop_return import _ground_planes
from physpcb.physics.pair_delay import link_delay
from physpcb.physics.pair_link import trace_link
from physpcb.physics.pair_sections import _runs, axis, check_pairs
from physpcb.project_config import load_project_config
from physpcb.topology import compare_topology
from physpcb.tx_engine import sha256_file

if __package__:
    from .release_audit import check_official, require
else:
    from release_audit import check_official, require


DOCS = Path(__file__).resolve().parents[1] / "docs"


def drawing(shape):
    return "".join(
        "M" + "L".join(f"{x:.3f},{-y:.3f}" for x, y in r.coords) + "Z"
        for p in solid_components(shape)
        for r in (p.exterior, *p.interiors)
    )


@lru_cache(maxsize=512)
def field_ps_per_mil(width, h, er, t):
    section = solve_2d_cross_section_impedance(
        structure="MICROSTRIP", w_mil=width, h_mil=h, er=er, t_mil=t, render_svg=False
    )
    require(1 <= section.er_eff <= er, "Invalid effective permittivity")
    return 25.4e6 * math.sqrt(section.er_eff) / C0_M_S


def field_skews(board, trace, stack, delay):
    """Change only the effective dielectric model. Keep the same via assumptions."""
    result = []
    for path in delay["paths"]:
        totals = []
        for leg, pin, via in zip(trace["legs"], path["pins"], path["via_ps"], strict=True):
            parts = leg["upstream"]["lines"] + leg["destinations"][pin]["lines"]
            tracks = [board.tracks[k] for k in parts]
            totals.append(via + math.fsum(
                t.length_mil * field_ps_per_mil(t.width, stack.h_mil, stack.er, stack.t_mil) for t in tracks
            ))
        result.append(totals[0] - totals[1])
    return result


def evidence(folder, profile, *, field_delay=False):
    folder = folder.resolve()
    result = json.loads((folder / "optimization.json").read_text("utf-8"))
    root = folder / "original"
    cfg = load_project_config(root, DOCS / profile)
    policy = cfg.optimization.pair_routing
    require(
        result["settings"]["pair_routing"] == policy
        and result["settings"]["design_limits"] == cfg.optimization.design_limits,
        "Changed routing or budget",
    )
    proof = check_official(result, cfg.pcb_uuid, True)
    board = parse_epcb2(proof["best_project"], pcb_uuid=cfg.pcb_uuid)
    source = parse_epcb2(root, pcb_uuid=cfg.pcb_uuid)
    selected = next(r for r in result["candidates"] if r["id"] == result["selected"])
    candidate = parse_epcb2(folder / "candidates" / selected["id"], pcb_uuid=cfg.pcb_uuid)
    require(
        _hashes(root) == result["original_files"]
        and sha256_file(source.epcb2_path) == result["original_sha256"]
        and sha256_file(candidate.epcb2_path) == selected["sha256"],
        "Modified input or candidate",
    )
    route = selected["pair_route"]
    verify_pair(candidate, board, route)
    move = route["link"]["tuning"].get("matching")
    if policy["link"].get("matching"):
        require(move is not None, "Missing launch record")
        via = source.vias[move["via"]]
        require(
            via.net_name == move["net"]
            and [via.x, via.y] == move["from_mil"]
            and board.vias[move["via"]].net_name == move["net"]
            and [board.vias[move["via"]].x, board.vias[move["via"]].y] == move["to_mil"],
            "Launch did not follow the original signal via",
        )
    review = pair_review(board, route, cfg)
    require(review == result["pair_review"], "Review differs from official save")
    copper = CopperModel(board)
    require(compare_topology(CopperModel(source), copper).preserved, "Topology changed")
    checks = result["official"]["design_limits"]["checks"]
    for key, limit in cfg.optimization.design_limits.items():
        require(
            checks[key]["verified"] and checks[key]["actual"] <= limit,
            "Saved project exceeds configured budget",
        )
    corners = []
    timing = policy["link"].get("matching", {}).get("delay")
    stack = JLCPCB_STACKUPS[cfg.stackup_code]
    strict = load_project_config(root, DOCS / "physpcb.envmon-link-strict.json")
    for corner, record in zip(cfg.optimization.corners, result["official"]["verified_corners"], strict=True):
        view, _, _ = corner.apply(board, cfg.power_spec, cfg.runtime_options)
        imp = analyze_controlled_impedance(view, stackup_code=cfg.stackup_code)
        model = CopperModel(view)
        actual = check_pairs(view, model, imp, cfg, copper_scale=corner.copper_scale)
        require(
            corner.name == record["name"]
            and record["dfm"] == record["return_path_violations"] == 0
            and actual == record["pair_checks"]
            and all(g["passed"] for g in actual),
            "Mismatch in saved corner",
        )
        gates = check_pairs(view, model, imp, strict, copper_scale=corner.copper_scale)
        # Recompute the legacy runs too. They had no delay acceptance limit.
        layer = replace(stack, outer_copper_oz=stack.outer_copper_oz * corner.copper_scale)
        trace = trace_link(view, policy)
        delay = link_delay(view, trace, layer, route["target_ohm"], timing or {"max_skew_ps": 0})
        if timing:
            require(delay == actual[-1]["delay"] and delay["passed"], "Saved timing discrepancy")
        sections = actual[-1]["upstream_sections"] + actual[-1]["sections"]
        corners.append(
            {
                "name": corner.name,
                "failed": sorted({code for g in gates for code in g["failed"]}),
                "values": [s["estimated_ohm"] for s in sections],
                "timing": delay["paths"],
                "field_skew_ps": field_skews(view, trace, layer, delay) if field_delay else None,
            }
        )
    planes = _ground_planes(copper, require_pad=True)[0]
    nets = policy["nets"] + policy["link"]["nets"]
    tracks = {
        t.line_id: [nets.index(t.net_name), t.layer_id, t.width, *[list(p) for p in axis(t).coords]]
        for t in board.tracks.values()
        if t.net_name in nets
    }
    region = box(285, 90, 975, 990)
    links = review["link"]
    sections = links["upstream_sections"] + links["sections"]
    gaps = []
    for i, net in enumerate(nets):
        corridor = (review if i < 2 else links)["corridor"]
        candidates = []
        for layer in (1, 2):
            lines = [axis(t) for t in board.tracks.values() if t.net_name == net and t.layer_id == layer]
            if not lines:
                continue
            core = planes[3 - layer]["GND"].buffer(-corridor["width_mil"] / 2)
            for path in _runs(linemerge(MultiLineString(lines))):
                for segment in _runs(path.difference(core)):
                    candidates.append({"length": segment.length, "layer": layer, "path": list(segment.coords)})
        gap = max(candidates, key=lambda g: g["length"], default=None)
        require(
            abs((gap["length"] if gap else 0) - corridor["longest_gap_mil"][net]) < 0.0001,
            "Cannot reproduce longest ground opening",
        )
        gaps.append(gap)
    return {
        "sha": proof["best_sha256"],
        "move": move,
        "matching": links.get("matching"),
        "delay": links.get("delay"),
        "parallel_move": next((m for m in route.get("additional_detours", []) if "after_gap_mil" in m), None),
        "gaps": gaps,
        "ground_pins": [
            drawing(o.shape)
            for o in copper.items
            if o.layer_id == 1
            and o.kind == "PAD"
            and o.net_name == "GND"
            and o.shape.intersects(box(490, 245, 570, 342))
        ],
        "pins": [
            [p.num, p.x, p.y, drawing(pad_shape(p))]
            for p in board.all_pads()
            if p.designator == "J1" and p.net_name in nets
        ],
        "source": result["original_sha256"],
        "tracks": tracks,
        "nets": nets,
        "ground": [drawing(planes[l]["GND"].intersection(region)) for l in (1, 2)],
        "vias": [
            [v.x, v.y, v.via_diameter, v.hole_diameter] for v in board.vias.values() if v.net_name in nets
        ],
        "trace": links["trace"],
        "original_paths": trace_link(source, policy)["paths"],
        "corners": corners,
        "sections": sections,
        "corridors": [review["corridor"], links["corridor"]],
        "bridge": review["bridge"],
        "strips": [s["cross_strip_mil"] for s in route["ground_extensions"] if "cross_strip_mil" in s],
        "area": checks["max_changed_copper_mm2"]["actual"],
        "budget": cfg.optimization.design_limits["max_changed_copper_mm2"],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("main", type=Path)
    parser.add_argument("wide", type=Path)
    parser.add_argument("--planar", type=Path)
    parser.add_argument("--balanced", type=Path)
    parser.add_argument("--delay", type=Path)
    parser.add_argument("--field-delay", action="store_true", help="Compare delay with single-line 2D FVM")
    args = parser.parse_args()
    records = []
    for key in ("main", "wide", "planar", "balanced", "delay"):
        folder = getattr(args, key)
        if folder:
            suffix = "" if key == "main" else "-" + key
            records.append(evidence(folder, f"physpcb.envmon-link{suffix}.json", field_delay=args.field_delay))
    require(len({r["source"] for r in records}) == 1, "Different input boards")
    data = json.dumps(records, ensure_ascii=False, allow_nan=False, separators=(",", ":")).replace(
        "<", "\\u003c"
    )
    template = Path(__file__).with_name("link_review.html").read_text("utf-8")
    (DOCS / "envmon-link-review.html").write_text(template.replace("__LINK_DATA__", data), encoding="utf-8")
    for r in records:
        print(r["budget"], r["area"], r["sha"], r["corners"][0]["failed"])


if __name__ == "__main__":
    main()
