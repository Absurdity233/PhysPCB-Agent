"""Manufacturing repairs must preserve real copper, locks and independent delivery gates."""
from dataclasses import replace
from pathlib import Path

import pytest
from shapely.geometry import Polygon

from physpcb.agent import dfm_repair as dfm
from physpcb.agent.optimizer import _sandbox, _hashes, _require_locks, optimize_project
from physpcb.copper import CopperModel
from physpcb.models import ConstraintLock, PadModel, PcbProjectModel, SilkTextModel, TrackModel
from physpcb.physics.dfm_geom import analyze_dfm_geometry
from physpcb.physics.uncertainty import draws
from physpcb.project_config import load_project_config
from physpcb.topology import compare_topology
from physpcb.tx_engine import make_line_payload, sha256_file


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "cases/case3_narrow_corridor_rollback/project"
CFG = ROOT / "docs/physpcb.seed_case3.json"


def _board():
    return PcbProjectModel("", "", tracks={
        "entry": TrackModel("entry", 1, "SCL", 1, 40, 0, 0, 0, 8),
        "stub": TrackModel("stub", 2, "SCL", 1, 0, 0, 1.5, .25, 8),
        "thin": TrackModel("thin", 3, "SDA", 1, 30, 90, 100, 90, 5),
    }, free_pads=[PadModel("p", None, "R3", "2", "SCL", 1, 0, 0, 20, 20)])


def _edits(board, lock=ConstraintLock(), low=-.5):
    findings = analyze_dfm_geometry(board).findings
    assert any(f.code == "ACUTE_ACID_TRAP" for f in findings)
    return {k: v for _, k, v in dfm._line_edits(board, CopperModel(board), findings, lock, low, .5)}


def test_widest_stub_must_be_entirely_redundant_and_on_the_same_net_and_layer():
    assert _edits(_board()) == {"stub": None, "thin": {"width": 5.5}}
    for kw in (dict(width=11.2), dict(net_name="GND"), dict(layer_id=2)):
        b = _board()
        b.free_pads[0] = replace(b.free_pads[0], **kw)
        assert "stub" not in _edits(b)


def test_entry_can_supply_the_part_of_a_pad_jog_outside_the_pad():
    b = _board()
    b.tracks["stub"] = TrackModel("stub", 1, "SCL", 1, 1.482, -.4685, .6, .1, 16)
    b.tracks["entry"] = TrackModel("entry", 2, "SCL", 1, 13.293, -12.2795, 1.482, -.4685, 16)
    b.free_pads[0] = replace(b.free_pads[0], x=.57, y=.094, width=19.882, height=16.535)
    assert _edits(b)["stub"] is None
    # A thinner feed leaves exposed copper outside the pad at the join.
    b.tracks["entry"] = replace(b.tracks["entry"], width=12)
    assert "stub" not in _edits(b)


def test_track_lock_net_lock_and_widening_prohibition():
    b = _board()
    b.tracks["stub"].locked = b.tracks["thin"].locked = True
    assert not _edits(b)
    assert not _edits(_board(), ConstraintLock(locked_nets=[" scl ", "SDA"]))
    assert _edits(_board(), ConstraintLock(forbid_trace_widening=True)) == {"stub": None}


def test_sampled_thin_limit_rounds_outward():
    cfg = load_project_config(SRC, CFG)
    cfg.optimization = replace(cfg.optimization, sampling=dict(
        method="latin_hypercube", samples=5, seed=23, ranges={"width_delta_mil": [-.97, -.6]}))
    low = min(c.width_delta_mil for c in draws(cfg.optimization))
    assert dfm.width_extremes(cfg) == [low, 0., .5]
    new = _edits(_board(), low=low)["thin"]["width"]
    assert 5. <= new + low < 5.0001


def test_silk_placement_keeps_labels_on_board_and_clears_locked_text():
    b = _board()
    b.board_outline = [(-80, -80), (150, -80), (150, 160), (-80, 160)]
    b.silk_texts = {k: SilkTextModel(k, "ATTR", i, None, 3, k, x, 0, 25, 3, angle=ang,
                                   locked=locked, raw={"origin": "LEFT_BOTTOM"})
                    for i, (k, x, ang, locked) in enumerate([
                        ("A", 0, 90, False), ("B", 0, 180, False), ("C", 30, 0, True)])}
    edits = list(dfm._silk_edits(b, CopperModel(b), 12.))
    assert {key for _, key, _ in edits} == {"A", "B"}
    for _, key, data in edits:
        b.silk_texts[key] = replace(b.silk_texts[key], x=data["x"], y=data["y"], angle=data["angle"])
    boxes = [dfm._label_bounds(s) for s in b.silk_texts.values()]
    for i, shape in enumerate(boxes):
        assert Polygon(b.board_outline).buffer(-12).covers(shape)
        assert not any(shape.intersects(other) for other in boxes[:i])
    assert analyze_dfm_geometry(b).silk_on_pad_violations == 0


def test_local_route_clears_wide_corner_without_touching_locked_neighbor(tmp_path):
    cfg = load_project_config(SRC, CFG)
    tx = _sandbox(SRC, tmp_path / "trial", cfg)
    cp = tx.begin("clearance fixture")
    tx.append_records([("LINE", key, make_line_payload(net_name=key, layer_id=1, start_x=x1, start_y=y,
                       end_x=x2, end_y=y, width=6., locked=locked))
                       for key, x1, x2, y, locked in [
                           ("test_a", 200, 500, 500, False), ("test_b", 310, 370, 510, True)]])
    _require_locks(tx, cp)
    before = tx.project
    changes = dfm.apply_dfm_repair(tx, cfg)
    tx.refresh(force=True)
    _require_locks(tx, cp)
    assert changes["rerouted"] == ["test_a"]
    assert tx.project.tracks["test_b"] == before.tracks["test_b"]
    for c in cfg.optimization.corners:
        a, b = (c.apply(p, cfg.power_spec, {})[0] for p in (before, tx.project))
        assert compare_topology(CopperModel(a), CopperModel(b)).preserved
        assert analyze_dfm_geometry(b).clearance_violations == 0


def test_failed_independent_geometry_check_restores_exact_input(tmp_path, monkeypatch):
    cfg = load_project_config(SRC, CFG)
    tx = _sandbox(SRC, tmp_path / "trial", cfg)
    cp = tx.begin("failure")
    before = _hashes(tx.project_dir)

    def fail(before_screens, after_screens):
        assert sha256_file(tx.epcb2_path) != cp.sha256_before
        return False

    monkeypatch.setattr(dfm, "_improved", fail)
    with pytest.raises(ValueError, match="No safe DFM improvement"):
        dfm.apply_dfm_repair(tx, cfg)
    _require_locks(tx, cp)
    assert _hashes(tx.project_dir) == before


@pytest.mark.parametrize("method", ["hybrid", "bayesian", "nsga2"])
def test_power_trial_can_finish_remaining_etch_violation_in_next_round(tmp_path, method):
    cfg = load_project_config(SRC, CFG).with_search(method)
    tx = _sandbox(SRC, tmp_path / "source", cfg)
    cp = tx.begin("thin return fixture")
    line = next(t for t in tx.project.tracks.values() if t.net_name == "GND" and not t.locked)
    tx.append_records([("LINE", line.line_id, dict(line.raw, width=5.))])
    _require_locks(tx, cp)
    before = _hashes(tx.project_dir)
    out = tmp_path / "optimized"
    data = optimize_project(tx.project_dir, out, cfg, verify_cli=False, autonomous=True)
    rows = {r["id"]: r for r in data["candidates"]}
    chosen = rows[data["selected"]]
    assert chosen["strategy"] == "dfm_repair"
    parent = rows[chosen["parameters"]["parent"]]
    assert chosen["round"] == parent["round"] + 1
    assert parent["objectives"]["overloads"] == 0 and parent["objectives"]["dfm"] > 0
    assert parent["adaptive"]["residual"]["dfm"] > 0
    assert chosen["dfm_repair"]["widened"][line.line_id] == 5.5
    assert chosen["file_verified"] and chosen["lock_displacement_mm"] == 0
    assert all(c["dfm"] == 0 and c["verified"] for c in data["verified_corners"])
    assert data["delivery"]["offline_passed"] and not data["delivery"]["signed_off"]
    assert "多工况 DFM 联合修复" in (out / "optimization.html").read_text(encoding="utf-8")
    assert _hashes(tx.project_dir) == before
