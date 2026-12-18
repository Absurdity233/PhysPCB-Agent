"""Series-link tracing, bounded pitch tuning, continuous copper and readback gates."""

import itertools
from dataclasses import replace

import pytest
from shapely.geometry import LineString, box
from test_pair_joint import POLICY
from test_pair_sections import RULE, STACK, _board

from physpcb.agent.optimization_report import _link_section
from physpcb.agent.pair_bridge import bridge_opening, verify_bridge
from physpcb.agent.pair_corridor import _continuous, corridor_metrics, cross_bridges
from physpcb.agent.pair_ground import verify_extensions
from physpcb.agent.pair_link import _connector, complete_link
from physpcb.agent.pair_review import verify_pair
from physpcb.agent.paired_route import tune_pair_sections
from physpcb.agent.plane_repair import _trim_pours
from physpcb.copper import CopperModel
from physpcb.models import ComponentModel, PadModel, PcbProjectModel, TrackModel
from physpcb.physics.corners import Corner, SearchOptions
from physpcb.physics.impedance import JLCPCB_STACKUPS
from physpcb.physics.pair_link import link_check, shared_lines, trace_link
from physpcb.physics.pair_sections import axis, check_pairs
from physpcb.tx_engine import make_line_payload, sha256_file

LINK = {
    "nets": ["D_M", "D_P"],
    "source": ["U.1", "U.2"],
    "series_in": ["R1.1", "R2.1"],
    "series_out": ["R1.2", "R2.2"],
    "destinations": [["J.A7", "J.A6"], ["J.B7", "J.B6"]],
    "taps": [["ESD.1", "ESD.3"]],
    "reference_net": "GND",
    "max_width_step_mil": 16,
    "max_pitch_increase_mil": 8,
}
ROUTING = dict(POLICY, link=LINK)


@pytest.mark.parametrize(
    "bad",
    [
        {"series_out": ["R2.2", "R1.2"]},
        {"nets": ["USB_DM", "C"]},
        {"nets": ["GND", "V"]},
        {"taps": [["J.A7", "Z.7"]]},
        {"taps": [["*.8", "X.8"]]},
        {"destinations": []},
        {"source": ["U.1"]},
        {"reference_net": "5V"},
        {"max_width_step_mil": float("nan")},
        {"max_pitch_increase_mil": True},
        {"unknown": 0},
    ],
)
def test_invalid_link_policy(bad):
    with pytest.raises(ValueError):
        SearchOptions.parse({"pair_routing": dict(ROUTING, link=dict(LINK, **bad))})


def _tree_board():
    b = PcbProjectModel("", "", board_outline=[(0, 0), (900, 0), (900, 700), (0, 700)])
    for i, y in enumerate((300, 321.65)):
        net, other = POLICY["nets"][i], LINK["nets"][i]
        s = 1 if i else -1

        def track(key, n, x0, y0, x1, y1, i=i):
            k = key + str(i)
            b.tracks[k] = TrackModel(k, 0, n, 1, x0, y0, x1, y1, 8)

        def pin(label, n, x, v, y=y):
            ref, num = label.split(".")
            pad = PadModel(label, ref, ref, num, n, 1, x, v, 10, 10)
            if ref.startswith("R"):
                b.components.setdefault(
                    ref, ComponentModel(ref, ref, "22", "", "", "", "", "", "", 240, y, 0, 1)
                ).pads.append(pad)
            else:
                b.free_pads.append(pad)

        pin(LINK["source"][i], net, 100 - 30 * i, y)
        pin(LINK["series_in"][i], net, 210, y)
        track("source", net, 100 - 30 * i, y, 210, y)
        pin(LINK["series_out"][i], other, 270, y)
        track("entry", other, 270, y, 310, y)
        pin(LINK["taps"][0][i], other, 310, y + s * 50)
        track("tap", other, 310, y, 310, y + s * 50)
        track("main", other, 730, y, 310, y)
        for j, x in enumerate((780, 820)):
            pin(LINK["destinations"][j][i], other, x, y + s * 40 * j)
            track("end" + str(j), other, 730, y, x, y + s * 40 * j)
    return b


def test_trace_orientations_taps_and_series_dnp():
    b = _tree_board()
    trace = trace_link(b, ROUTING)
    assert [p["skew_mil"] for p in trace["paths"]] == pytest.approx([30, 30])
    assert [p["length_mil"] for p in trace["branches"]] == [50, 50]
    assert shared_lines(trace) == {"main0", "main1", "entry0", "entry1"}
    assert trace["paths"][0]["planar_mil"] == [620, 650]
    b.components["R1"].attrs["PhysPCB DNP"] = "yes"
    with pytest.raises(ValueError, match="series device"):
        trace_link(b, ROUTING)


@pytest.mark.parametrize("kind", ["stub", "loop", "wrong_polarity", "missing", "wrong_land"])
def test_invalid_chain_is_not_silently_shortened(kind):
    b = _tree_board()
    if kind == "stub":
        b.tracks["spur"] = replace(b.tracks["tap0"], line_id="spur", end_y=248)
    if kind == "loop":
        b.tracks["loop"] = replace(b.tracks["tap0"], line_id="loop")
    if kind == "wrong_polarity":
        b.components["R1"].pads[-1].net_name = "D_P"
    if kind == "missing":
        del b.tracks["main1"]
    if kind == "wrong_land":
        b.free_pads[-1].x += 20
    with pytest.raises(ValueError):
        trace_link(b, ROUTING)


def test_downstream_gate_checks_width_and_slot_without_crossing_taps():
    b = _tree_board()
    plane = box(0, 0, 900, 700).difference(box(450, 306, 470, 314))
    result = link_check(b, ROUTING, {2: {"GND": plane}}, JLCPCB_STACKUPS[STACK], 90, 10, RULE)
    assert (
        not result["passed"] and "strip_gap" in result["failed"] and "max_section_error_pct" in result["failed"]
    )
    assert all("tap" not in k for p in result["sections"] for k in p["lines"])
    main = next(p for p in result["sections"] if "main0" in p["lines"])
    assert main["orientations"] == [0, 1] and main["supported_mil"] == pytest.approx(394)
    assert "unpaired_path" in result["failed"]
    assert main["method"] == "matrix_fvm"
    edge = box(0, 0, 900, 700).difference(box(450, 301, 470, 303))
    result = link_check(b, ROUTING, {2: {"GND": edge}}, JLCPCB_STACKUPS[STACK], 90, 10, RULE)
    assert "max_reference_gap_mil" in result["failed"]


def test_link_constraint_blocks_bad_input_and_rollback(tmp_path):
    tx, cfg = _board(tmp_path / "pcb")
    cfg = replace(cfg, optimization=replace(cfg.optimization, pair_routing=ROUTING))
    from physpcb.physics.impedance import analyze_controlled_impedance

    checks = check_pairs(
        tx.project, CopperModel(tx.project), analyze_controlled_impedance(tx.project, stackup_code=STACK), cfg
    )
    assert checks[-1]["failed"] == ["invalid_link"] and not checks[-1]["passed"]
    digest = sha256_file(tx.epcb2_path)
    route = {
        "after_mil": dict.fromkeys(POLICY["nets"]),
        "reference_preview": {"reference_net": "GND"},
        "clearance_mil": 6,
    }
    with pytest.raises(ValueError):
        complete_link(tx, tx.project, cfg, route, 100)
    assert sha256_file(tx.epcb2_path) == digest


def test_fixed_endpoints_and_multi_corner_pitch_tuning(tmp_path):
    _, cfg = _board(tmp_path / "pcb")
    cfg = replace(
        cfg,
        optimization=replace(
            cfg.optimization,
            pair_routing=ROUTING,
            corners=(
                Corner("nominal"),
                Corner("thin", width_delta_mil=-0.5, copper_scale=0.9),
                Corner("wide", width_delta_mil=0.5),
            ),
        ),
    )
    b = _tree_board()
    trace = trace_link(b, ROUTING)
    rows, tuning = _connector(b, CopperModel(b), cfg, trace, 6, 100, 90)
    assert tuning["spread"]["net"] == "D_M"
    assert all(abs(z - 90) < 9 for z in tuning["spread"]["after_ohm"])
    changed = replace(b, tracks={**b.tracks, **{t.line_id: t for t in rows}})
    after = trace_link(changed, ROUTING)
    for p, q in zip(trace["paths"], after["paths"]):
        assert q["skew_mil"] < p["skew_mil"]
    assert all(
        axis(t).distance(axis(u)) - (t.width + u.width) / 2 >= 6.5
        for t in rows
        for u in rows
        if t.net_name != u.net_name
    )
    route = {"after_mil": dict.fromkeys(POLICY["nets"]), "link": {"policy": ROUTING, "trace": after}}
    verify_pair(changed, changed, route)
    with pytest.raises(ValueError, match="continuation"):
        verify_pair(changed, b, route)
    locked = replace(cfg, lock=replace(cfg.lock, locked_nets=["D_M"]))
    assert not _connector(b, CopperModel(b), locked, trace, 6, 100, 90)[0]


def test_sweep_over_multiple_ground_slots_needs_a_real_anchor():
    line = LineString([(10, 30), (200, 30)])
    free = box(0, 0, 225, 75)
    plane = box(0, 0, 65, 60).union(box(85, 0, 90, 60)).union(box(170, 0, 225, 60))
    [ribbon] = _continuous([line], plane, free, 3)
    assert ribbon.buffer(-3).covers(line) and free.covers(ribbon)
    assert not list(_continuous([line], box(0, 60, 200, 70), free, 3))


def test_cross_bridge_requires_whole_width_and_budget(tmp_path):
    tx, _cfg = _board(tmp_path / "pcb")
    cp = tx.begin()
    slot = box(425, 490, 490, 500)
    tx.append_records(_trim_pours(tx.project, [("cut", 2, slot)], 1, CopperModel(tx.project)))
    tracks = [t for t in tx.project.tracks.values() if t.net_name in RULE["nets"]]
    spread = {"net": "USB_DM", "width_mil": 50, "mate_width_mil": 50, "overlap_mil": 120}
    assert cross_bridges(tx.project, tracks, "GND", spread, 6, 6, 0.5, 0.001) == ([], [])
    records, patches = cross_bridges(tx.project, tracks, "GND", spread, 6, 6, 0.5, 1)
    assert len(patches) == 1 and patches[0]["length_mil"] > 100
    before = tx.project
    tx.append_records(records)
    verify_extensions(tx.refresh(), patches)
    assert tx.verify_lock_integrity(cp)[:2] == (True, 0.0)
    with pytest.raises(ValueError, match="transverse"):
        verify_extensions(before, patches)


def test_annotate_unsolved_paths_and_escape_pin_labels_in_report():
    board = _tree_board()
    planes = {2: {"GND": box(0, 0, 900, 700)}}
    link = link_check(board, ROUTING, planes, JLCPCB_STACKUPS[STACK], 90, 10)
    assert link["passed"] and not link["uniform_impedance_verified"] and not link["constraints_required"]
    tracks = [t for t in board.tracks.values() if t.net_name in LINK["nets"]]
    link["corridor"] = corridor_metrics(tracks, planes, "GND", 6)
    link["trace"]["legs"][0]["source"] = "<unsafe>"
    report = _link_section(link)
    assert "&lt;unsafe&gt;" in report and "J.A7" in report and "无可估平行投影" in report


@pytest.mark.parametrize("span", [150, 310])
def test_two_landing_bridge_saved_geometry_and_budget(tmp_path, span):
    tx, cfg = _board(tmp_path / "pcb")
    tune_pair_sections(tx, cfg)
    cp = tx.begin()
    left, right = 530 - span / 2, 530 + span / 2
    walls = [(left, 375), (right, 375), (right, 518), (left, 518), (left, 375)]
    records = [
        (
            "LINE",
            f"guard{k}",
            make_line_payload(net_name="guard", layer_id=2, start_x=x, start_y=y, end_x=u, end_y=v, width=8),
        )
        for k, ((x, y), (u, v)) in enumerate(itertools.pairwise(walls))
    ]
    tx.append_records(
        records + _trim_pours(tx.project, [("guard", 2, box(364, 364, 696, 529))], 1, CopperModel(tx.project))
    )
    options = dict(
        POLICY,
        corridor={"width_mil": 6, "max_area_mm2": 3, "bridge_via": True},
        return_path={"pad_anchors": [], "max_detours": 0, "max_transfer_vias": 1},
    )
    options.pop("joint")
    cfg = replace(cfg, optimization=replace(cfg.optimization, pair_routing=options))
    before = tx.project
    route = {"reference_preview": {"reference_net": "GND"}, "ground_extensions": []}
    assert not bridge_opening(tx, before, cfg, dict(route, return_transfers=[{}]), 6)
    locked = replace(cfg, lock=replace(cfg.lock, locked_nets=["GND"]))
    assert not bridge_opening(tx, before, locked, route, 6)
    digest = sha256_file(tx.epcb2_path)
    result = bridge_opening(tx, before, cfg, route, 6)
    if span == 310:
        # This creates a new 3H edge exposure on both long lines.
        assert result is None and sha256_file(tx.epcb2_path) == digest
        return
    patches, site = result
    assert len(patches) == 2 and site["length_mil"] > 100
    saved = tx.refresh()
    verify_extensions(saved, patches)
    verify_bridge(saved, site)
    with pytest.raises(ValueError, match="bridge"):
        verify_bridge(replace(saved, vias=before.vias), site)
    assert tx.verify_lock_integrity(cp)[:2] == (True, 0.0)
