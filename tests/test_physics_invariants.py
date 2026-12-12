"""Metamorphic checks for geometry, topology and electrical stamp invariance."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import math
import random

import pytest
from shapely.ops import unary_union

from physpcb.copper import CopperModel, track_shape
from physpcb.models import (ComponentModel, PadModel, PcbProjectModel, PourModel,
                            PowerSpec, TrackModel, ViaModel)
from physpcb.physics.ir_drop import solve_ir_drop
from physpcb.physics.multiphysics import solve_multiphysics
from physpcb.physics.normalization import normalize_tracks, source_track_id
from physpcb.physics.pdn_revision import compare_pdn
from physpcb.physics.pour_fdm import solve_pour_fdm_2d


def _trace(tid, a, b, width=8, net="VDD", layer=1):
    return TrackModel(tid, 1, net, layer, *a, *b, width)


def _board(*traces):
    return PcbProjectModel("", "", pcb_doc_uuid="test", tracks={t.line_id: t for t in traces})


def _terminal_board():
    board = _board(_trace("VDD", (0, 0), (200, 0)), _trace("GND", (0, 100), (200, 100), net="GND"))
    for ref, x in (("J1", 0), ("C1", 50), ("U1", 200)):
        component = ComponentModel(ref, ref, "100nF" if ref == "C1" else "", "", "", "", "0402",
                                   "", "", x, 50, 0, 1)
        component.pads = [
            PadModel(f"{ref}.{pin}", ref, ref, pin, net, 1, x, y, 10, 10)
            for pin, net, y in (("1", "VDD", 0), ("2", "GND", 100))
        ]
        board.components[ref] = component
    spec = PowerSpec("VDD", source_pad_id="J1.1", loads=[{"pad_id": "U1.1", "current_a": 1}],
                     max_drop_mv=10)
    return board, spec


def test_original_contact_graph_survives_noop_and_normalization():
    board = _board(
        _trace("t", (0, 0), (200, 0)),
        _trace("split", (200, 0), (300, 0)),
        _trace("parallel", (10, 1), (190, 1)),
        _trace("branch", (100, -50), (100, 50)),
        _trace("other-layer", (0, 0), (200, 0), layer=2),
        _trace("other-net", (0, 0), (200, 0), net="VSS"),
    )
    assert normalize_tracks(board) is board
    board.tracks["dup"] = _trace("dup", (180, 0), (80, 0))
    before = deepcopy(board)
    view = normalize_tracks(board)
    assert board == before
    assert set(view.tracks) == set(board.tracks) - {"dup"}
    assert normalize_tracks(view) is view
    assert CopperModel(view).shorts


def test_fully_covered_offset_and_diagonal_strokes_add_no_conductance():
    main = _trace("bus", (0, 0), (300, 0), 30)
    p = _board(main, _trace("offset", (30, 5), (290, 5), 10),
               _trace("diagonal", (160, 3), (150, -4), 8),
               _trace("other", (30, 5), (290, 5), 10, net="VSS"))
    assert normalize_tracks(p, "VSS") is p
    assert set(normalize_tracks(p).tracks) == {"bus", "other"}
    spec = PowerSpec("VDD", source_xy=(0, 0), loads=[{"xy": (300, 0), "current_a": 1}])
    ref = solve_multiphysics(_board(main), spec)
    derived = solve_multiphysics(p, spec)
    assert ref.verified and derived.verified
    assert ref.max_drop_mv == pytest.approx(derived.max_drop_mv, rel=1e-8)


@pytest.mark.parametrize("reverse", [True, False])
def test_duplicate_copper_does_not_hide_an_overload_or_change_pdn(reverse):
    board, spec = _terminal_board()
    prior = solve_ir_drop(board, spec)
    duplicate = deepcopy(board)
    a, b = (0, 0), (200, 0)
    duplicate.tracks["copy"] = _trace("copy", b, a) if reverse else _trace("copy", a, b)
    match = solve_ir_drop(duplicate, spec, copper=CopperModel(duplicate))
    assert prior.connectivity_verified and match.connectivity_verified
    assert prior.max_drop_mv > spec.max_drop_mv
    assert (match.max_drop_mv, match.max_temp_rise_c) == (prior.max_drop_mv, prior.max_temp_rise_c)
    assert "IR_DROP_EXCEEDED" in {f.code for f in match.findings}
    pdn = compare_pdn(board, duplicate, spec, reparse=False)
    assert pdn["verified"] and not pdn["changed"], pdn["reason"]
    assert pdn["before_peak_mohm"] == pytest.approx(pdn["after_peak_mohm"], rel=1e-9)


def test_wider_middle_keeps_both_exposed_ends_and_original_ids():
    board = _board(
        _trace("through", (200, 0), (0, 0)),
        _trace("bulge", (150, 0), (60, 0), 16),
        _trace("through~1", (0, 100), (200, 100), net="GND"),
    )
    view = normalize_tracks(board)
    seen = sorted((t.start_x, t.end_x, t.width, source_track_id(t)) for t in view.tracks.values() if t.net_name == "VDD")
    assert seen == [(0, 60, 8, "through"), (60, 150, 16, "bulge"), (150, 200, 8, "through")]
    assert view.tracks["through~1"] == board.tracks["through~1"]
    spec = PowerSpec("VDD", source_xy=(0, 0), loads=[{"xy": (200, 0), "current_a": 1}])
    result = solve_ir_drop(board, spec, solver_options={"isothermal_c": 20})
    assert result.connectivity_verified
    assert {r.element_id for r in result.branch_metrics} == {"through", "bulge"}
    assert {r["element_id"] for r in result.diagnostics["adjoint"]["tracks"]} == {"through", "bulge"}
    assert result.diagnostics["drop_mv"] == pytest.approx(1e3 * 1.724e-8 / 35e-6 * (110/8 + 90/16))


@pytest.mark.parametrize("cut", [47, 50, 51, 198])
def test_split_at_or_near_landing_never_adds_an_extra_contact(cut):
    original, spec = _terminal_board()
    split = deepcopy(original)
    split.tracks["VDD"] = _trace("VDD", (0, 0), (cut, 0))
    split.tracks["b"] = _trace("b", (200, 0), (cut, 0))
    first, last = (solve_ir_drop(p, spec) for p in (original, split))
    assert first.connectivity_verified and last.connectivity_verified
    assert first.diagnostics["drop_mv"] == pytest.approx(last.diagnostics["drop_mv"], rel=1e-8)
    assert first.diagnostics["temperature_rise_c"] == pytest.approx(
        last.diagnostics["temperature_rise_c"], rel=1e-8)
    frequency = compare_pdn(original, split, spec, reparse=False)
    assert frequency["verified"] and not frequency["changed"], frequency["reason"]


def test_branch_tap_still_reaches_both_loads_after_deduplication():
    p = _board(_trace("trunk", (0, 0), (200, 0), 10),
               _trace("branch", (100, 0), (100, 100), 10))
    spec = PowerSpec("VDD", source_xy=(0, 0), loads=[
        {"xy": (100, 100), "current_a": 0.5}, {"xy": (200, 0), "current_a": 1},
    ])
    first = solve_ir_drop(p, spec)
    p.tracks["overlap"] = _trace("overlap", (170, 0), (60, 0), 10)
    last = solve_ir_drop(p, spec)
    assert first.connectivity_verified and last.connectivity_verified
    assert first.diagnostics["drop_mv"] == pytest.approx(last.diagnostics["drop_mv"], rel=1e-8)
    assert sorted(b.current_a for b in last.branch_metrics) == [0.5, 1.0, 1.5]


@pytest.mark.parametrize("cut", [50, 55, 58, 60, 80, 149, 153, 155])
def test_splits_near_a_width_transition_do_not_bypass_short_segments(cut):
    board = _board(_trace("first", (0, 0), (cut, 0)), _trace("rest", (200, 0), (cut, 0)),
                   _trace("bulge", (60, 0), (150, 0), 16))
    spec = PowerSpec("VDD", source_xy=(0, 0), loads=[{"xy": (200, 0), "current_a": 1}])
    report = solve_multiphysics(board, spec, isothermal_c=20)
    assert report.verified
    assert report.max_drop_mv == pytest.approx(1e3 * 1.724e-8 / 35e-6 * (110/8 + 90/16))


def test_random_overlapping_strokes_match_axial_width_integral():
    rng = random.Random(20261213)
    for _ in range(25):
        angle = rng.uniform(-math.pi, math.pi)
        dx, dy = rng.uniform(-2000, 2000), rng.uniform(-2000, 2000)

        def pt(x):
            return x * math.cos(angle) + dx, x * math.sin(angle) + dy

        strokes = [(0, 400, 8)]
        for _ in range(12):
            start, stop = sorted(rng.sample(range(0, 401, 20), 2))
            strokes.append((start, stop, rng.choice([4, 8, 12, 16])))
        tracks = []
        for ix, (a, b, w) in enumerate(strokes):
            if rng.randrange(2):
                a, b = b, a
            tracks.append(_trace(str(ix), pt(a), pt(b), w))
        rng.shuffle(tracks)
        board = _board(*tracks)
        normalized = normalize_tracks(board)
        original_shape = unary_union([track_shape(tr) for tr in tracks])
        view_shape = unary_union([track_shape(tr) for tr in normalized.tracks.values()])
        assert view_shape.symmetric_difference(original_shape).area < 1e-6
        squares = sum(20 / max(w for a, b, w in strokes if a < x < b) for x in range(10, 400, 20))
        spec = PowerSpec("VDD", source_xy=pt(0), loads=[{"xy": pt(400), "current_a": 1}])
        solved = solve_multiphysics(board, spec, isothermal_c=20)
        assert solved.verified, solved.diagnostics
        assert solved.max_drop_mv == pytest.approx(squares * 1e3 * 1.724e-8 / 35e-6, rel=1e-7)


def test_random_rigid_motion_subdivision_order_and_floating_islands():
    rng = random.Random(43211)
    reference = solve_multiphysics(_board(_trace("a", (0, 0), (600, 0), 24)),
                                   PowerSpec("VDD", source_xy=(0, 0), loads=[{"xy": (600, 0), "current_a": 0.5}]))
    assert reference.verified
    for _ in range(30):
        angle = rng.uniform(-math.pi, math.pi)
        dx, dy = rng.uniform(-5000, 5000), rng.uniform(-5000, 5000)

        def pt(x, y=0):
            return (dx + x*math.cos(angle) - y*math.sin(angle),
                    dy + x*math.sin(angle) + y*math.cos(angle))

        points = [0, *sorted(rng.sample(range(50, 600, 50), rng.randrange(1, 10))), 600]
        tracks = [_trace("floating", pt(100, 100), pt(300, 100), 10)]
        for ix, (a, b) in enumerate(zip(points, points[1:])):
            if rng.randrange(2):
                a, b = b, a
            tracks.append(_trace(f"split_{ix}", pt(a), pt(b), 24))
        rng.shuffle(tracks)
        spec = PowerSpec("VDD", source_xy=pt(0), loads=[{"xy": pt(600), "current_a": 0.5}])
        result = solve_multiphysics(_board(*tracks), spec)
        assert result.verified, result.diagnostics
        assert result.max_drop_mv == pytest.approx(reference.max_drop_mv, rel=1e-7)
        assert result.max_temp_rise_c == pytest.approx(reference.max_temp_rise_c, rel=1e-7)


def test_redundant_bottom_strap_does_not_lower_fdm_drop():
    board = _board(_trace("bridge", (70, 50), (130, 50), 12, layer=2))
    board.pours["p"] = PourModel("p", "VDD", 1, "", filled_polygons=[
        [(a, 0), (b, 0), (b, 100), (a, 100), (a, 0)] for a, b in ((0, 84), (116, 200))
    ])
    board.vias = {k: ViaModel(k, 1, "VDD", x, 50, 6, 20) for k, x in (("a", 70), ("b", 130))}
    kwargs = dict(net_name="VDD", source_xy=(20, 50), loads=[{"xy": (180, 50), "current_a": 2}])
    before = solve_pour_fdm_2d(board, **kwargs)
    board.tracks["redundant"] = _trace("redundant", (130, 50), (70, 50), 12, layer=2)
    after = solve_pour_fdm_2d(board, copper=CopperModel(board), **kwargs)
    assert before.verified and after.verified
    assert before.max_drop_mv == after.max_drop_mv
    assert before.peak_temp_rise_c == after.peak_temp_rise_c
    assert before.peak_current_density_a_mm2 == after.peak_current_density_a_mm2
