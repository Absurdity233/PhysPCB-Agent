"""Regression tests for Day 1 official sign-off pipeline, pour-throat protection, and Case 3 rejection."""
from __future__ import annotations

import json
import math
from pathlib import Path
from types import SimpleNamespace

import pytest
from shapely.geometry import box

from physpcb.agent.optimizer import _hashes, optimize_project
from physpcb.lceda_bridge import LcedaBridge
from physpcb.models import (
    ComponentModel,
    ConstraintLock,
    LAYER_MULTI,
    LAYER_TOP,
    PadModel,
    PcbProjectModel,
    PourModel,
    PowerSpec,
    TrackModel,
)
from physpcb.operators import _corridor_max_width
from physpcb.parser import parse_epcb2
from physpcb.physics.corners import SearchOptions
from physpcb.physics.dfm_geom import analyze_dfm_geometry
from physpcb.project_config import ProjectConfig, load_project_config
from physpcb.tx_engine import HardwareTransactionManager, make_line_payload, sha256_file

ROOT = Path(__file__).resolve().parents[1]
CASE3_PROJECT = ROOT / "cases" / "case3_narrow_corridor_rollback" / "project"
CASE3_CONFIG = ROOT / "docs" / "physpcb.case3.json"
OFFICIAL_EXAMPLE = ROOT / "tests" / "fixtures" / "official_example"
ROBOT_POWER_LOCAL = ROOT / "tmp_out" / "community_raw" / "robot_power"
ROBOT_POWER_CONFIG = ROOT / "docs" / "physpcb.robot_power.json"


def test_exact_45deg_track_corner_not_flagged_as_acute_acid_trap() -> None:
    """An exact 45-degree corner must not trigger ACUTE_ACID_TRAP via float rounding."""
    board_45 = PcbProjectModel(
        "",
        "",
        tracks={
            "diag": TrackModel("diag", 1, "VCCIN", LAYER_TOP, 671.0648, -1255.0, 670.0, -1253.9352, 30.0),
            "vert": TrackModel("vert", 2, "VCCIN", LAYER_TOP, 670.0, -1253.9352, 670.0, -1515.0, 30.0),
        },
    )
    rep_45 = analyze_dfm_geometry(board_45, min_clearance_mil=4.0)
    assert rep_45.acid_trap_violations == 0

    # A genuine 30-degree acute corner must still be flagged.
    dx = 50.0 * math.sin(math.radians(30.0))
    dy = -50.0 * math.cos(math.radians(30.0))
    board_30 = PcbProjectModel(
        "",
        "",
        tracks={
            "a": TrackModel("a", 1, "VCCIN", LAYER_TOP, 0.0, 0.0, 0.0, -100.0, 10.0),
            "b": TrackModel("b", 2, "VCCIN", LAYER_TOP, 0.0, 0.0, dx, dy, 10.0),
        },
    )
    rep_30 = analyze_dfm_geometry(board_30, min_clearance_mil=4.0)
    assert rep_30.acid_trap_violations == 1
    assert rep_30.findings[0].code == "ACUTE_ACID_TRAP"


@pytest.mark.parametrize("hole_diameter, layer_id", [(0.0, LAYER_TOP), (63.0, LAYER_MULTI)])
def test_corridor_width_preserves_pour_fed_pad_throat(hole_diameter: float, layer_id: int) -> None:
    """Widening a power track must leave a pour-feed throat around pour-fed SMD and THT pads."""
    pad = PadModel(
        pad_id="c59:e16",
        component_id="c59",
        designator="C59",
        num="2",
        net_name="GND",
        layer_id=layer_id,
        x=500.0,
        y=-396.6,
        width=55.5,
        height=53.1,
        angle=0.0,
        hole_diameter=hole_diameter,
        pad_type="OVAL" if hole_diameter else "RECT",
    )
    tr = TrackModel("t1", 1, "VCCIN", LAYER_TOP, 300.0, -305.0, 700.0, -305.0, 30.0)
    ring = [(0.0, -600.0), (900.0, -600.0), (900.0, 0.0), (0.0, 0.0), (0.0, -600.0)]
    board = PcbProjectModel(
        "",
        "",
        free_pads=[pad],
        tracks={"t1": tr},
        pours={"gnd_l1": PourModel("gnd_l1", "GND", LAYER_TOP, "GND_TOP", filled_polygons=[ring])},
    )
    safe_w = _corridor_max_width(board, tr, min_clearance_mil=6.5)
    # Distance from pad top edge (-370.05) to track centerline (-305.0) is 65.05 mil.
    # With 22 mil pour throat + 6.5 mil clearance, half-width must be <= 36.55 mil (width <= 73.1 mil).
    assert 65.0 < safe_w <= 73.2


class _RepourDesktopBridge:
    """Offline mock of JLCEDA Pro that genuinely writes fresh POURED polygons on rebuild."""

    available = True

    def __init__(self) -> None:
        self.calls: list[tuple[str, bool]] = []

    def validate_file(self, path, **kwargs):
        return SimpleNamespace(ok=True)

    def verify_and_render_with_cli(self, project_dir, *, expected_pcb_uuid, rebuild_pour, save_after_rebuild, **kwargs):
        project_dir = Path(project_dir)
        self.calls.append((project_dir.name, bool(rebuild_pour)))
        assert save_after_rebuild == rebuild_pour
        if rebuild_pour:
            tx = HardwareTransactionManager(project_dir, pcb_uuid=expected_pcb_uuid)
            # Write fresh non-overlapping POURED polygons with a clean cutout above widened VBUS_PWR (y=860)
            # while staying strictly inside the board outline (0..1475, 0..940) and clear of all pads.
            updated = []
            for pid in sorted(tx.project.pours):
                rid = json.dumps(["POURED", pid], separators=(",", ":"))
                updated.append((
                    "POURED",
                    rid,
                    {"pourFill": [
                        {"id": "top_receded", "fill": True, "path": [["R", 10, 92.5, 110, 1.5]]},
                    ]},
                ))
            tx.append_records(updated)
        return {
            "pcb_uuid": expected_pcb_uuid,
            "cli_connected": True,
            "passed_all": True,
            "drc_state": "passed",
            "total_drc_errors": 0,
            "failed_items": 0,
            "physical_drc_errors": 0,
            "poured_groups": 2 if rebuild_pour else None,
        }


def _dynamic_pour_fixture(tmp_path: Path):
    src = tmp_path / "board_with_pour"
    tx = HardwareTransactionManager.create_sandbox(OFFICIAL_EXAMPLE, src)
    # Clear existing tracks and place a single narrow power track at y=860 (well inside board)
    deletes = [("LINE", tid, None) for tid in list(tx.project.tracks)]
    if deletes:
        tx.append_records(deletes)
    tx.append_records([
        ("LINE", "pwr_main", make_line_payload(
            net_name="VBUS_PWR", layer_id=LAYER_TOP, start_x=150.0, start_y=860.0, end_x=1050.0, end_y=860.0, width=8.0,
        )),
    ])
    # Move silk texts clear of pads so DFM is clean
    from physpcb.operators import op_fix_silkscreen_and_dfm
    op_fix_silkscreen_and_dfm(tx, min_edge_clearance_mil=12.0)
    # Stamp initial POURED AFTER track creation: sits at y=870..925 (6 mil clear of 8 mil track,
    # well inside y=940 board edge, and guaranteed to be intersected when VBUS_PWR widens!).
    for pid in sorted(tx.project.pours):
        rid = json.dumps(["POURED", pid], separators=(",", ":"))
        tx.append_records([("POURED", rid, {"pourFill": [
            {"id": "top_near", "fill": True, "path": [["R", 10, 92.5, 110, 5.5]]},
        ]})])
    tx.refresh(force=True)
    assert not any(p.connectivity_polygons == [] for p in tx.project.pours.values())

    src_hashes = _hashes(src.resolve())
    cfg = ProjectConfig(
        path=tmp_path / "cfg.json",
        pcb_uuid=tx.project.pcb_doc_uuid,
        stackup_code="JLC04161H-7628",
        power_spec=PowerSpec(
            net_name="VBUS_PWR",
            source_xy=(150.0, 860.0),
            source_layer_id=LAYER_TOP,
            loads=[{"xy": (1050.0, 860.0), "layer_id": LAYER_TOP, "current_a": 3.0}],
            nominal_voltage_v=12.0,
            max_drop_mv=60.0,
            max_temp_rise_c=25.0,
            thermal_model={"ambient_c": 25.0},
        ),
        lock=ConstraintLock(locked_designators=["C1", "R1"]),
        thresholds={"min_clearance_mil": 5.0, "min_edge_clearance_mil": 12.0, "impedance_tolerance_pct": 10.0},
        optimization=SearchOptions.parse({
            "workers": 1,
            "max_candidates": 2,
            "max_rounds": 1,
            "exploration": {"method": "hybrid", "seed": 7},
        }),
    )
    return src, src_hashes, cfg


def test_stale_foreign_pour_requires_official_repour_for_signoff(tmp_path: Path) -> None:
    """Offline mode must refuse stale pours; verify_cli=True repours via bridge and signs off."""
    src, src_hashes, cfg = _dynamic_pour_fixture(tmp_path)

    # 1. Offline mode must NEVER fake repouring -> cannot sign off
    off = optimize_project(src, tmp_path / "out_offline", cfg, verify_cli=False, autonomous=True)
    assert off["delivery"]["signed_off"] is False
    assert _hashes(src.resolve()) == src_hashes

    # 2. Live official mode repours via bridge, verifies locks/replay/reopen -> signed_off=True
    bridge = _RepourDesktopBridge()
    live = optimize_project(src, tmp_path / "out_live", cfg, verify_cli=True, bridge=bridge, autonomous=True)
    assert live["delivery"]["signed_off"] is True, live["official"]
    assert live["official"]["status"] == "passed"
    assert live["official"]["post_save_verified"] is True
    assert live["pcb_uuid"] == cfg.pcb_uuid
    assert live["best_sha256"] == live["official"]["verified_epcb2_sha256"]
    assert sha256_file(parse_epcb2(live["best_project"], pcb_uuid=cfg.pcb_uuid).epcb2_path) == live["best_sha256"]
    assert any(not rebuild for _, rebuild in bridge.calls)  # second reopen check ran
    assert _hashes(src.resolve()) == src_hashes


def test_delivery_recovers_incomplete_candidate_repour_from_pristine_files(tmp_path, monkeypatch):
    """A timeout after the editor started saving must not taint the next attempt."""
    from physpcb.agent import optimizer

    src, src_hashes, cfg = _dynamic_pour_fixture(tmp_path)

    class TimeOutAfterWrite(_RepourDesktopBridge):
        def verify_and_render_with_cli(self, project_dir, **kwargs):
            super().verify_and_render_with_cli(project_dir, **kwargs)
            raise TimeoutError("Rebuild session lost")

    failed = tmp_path / "failed"
    first = optimize_project(src, failed, cfg, bridge=TimeOutAfterWrite(), autonomous=True)
    waiting = [r for r in first["candidates"] if r.get("retry_repour")]
    assert waiting and not first["delivery"]["signed_off"]
    for row in waiting:
        assert sha256_file(parse_epcb2(failed / "repour_inputs" / row["id"]).epcb2_path) == row["sha256"]
        assert sha256_file(parse_epcb2(failed / "candidates" / row["id"]).epcb2_path) != row["sha256"]
    frozen = _hashes(failed)
    monkeypatch.setattr(optimizer, "_run_search", lambda *a: pytest.fail("unexpected search"))
    bridge = _RepourDesktopBridge()
    retry = optimize_project(src, tmp_path / "retry", cfg, bridge=bridge, resume_delivery=failed)
    assert retry["delivery"]["signed_off"] and retry["official"]["post_save_verified"]
    assert retry["selected"] in {r["id"] for r in waiting}
    assert [rebuild for _, rebuild in bridge.calls] == [True] * (len(waiting) + 1) + [False]
    assert _hashes(failed) == frozen and _hashes(src.resolve()) == src_hashes


def test_live_cli_case3_official_rejection_regression(tmp_path: Path) -> None:
    """Case 3 must remain an official sign-off rejection regression (signed_off=False)."""
    br = LcedaBridge()
    if not (br.available and br.doctor().ok):
        pytest.skip("JLCEDA Pro desktop client is not running locally")
    before_hashes = _hashes(CASE3_PROJECT.resolve())
    cfg = load_project_config(CASE3_PROJECT, CASE3_CONFIG)
    res = optimize_project(CASE3_PROJECT, tmp_path / "case3_live", cfg, verify_cli=True, bridge=br, autonomous=True)
    assert _hashes(CASE3_PROJECT.resolve()) == before_hashes
    assert res["delivery"]["offline_passed"] is True
    assert res["delivery"]["official_drc"] == "failed"
    assert res["delivery"]["signed_off"] is False
    assert res["official"]["post_save_verified"] is False
    assert res["official"]["rebuild"]["total_drc_errors"] > 0
    chosen = next(c for c in res["candidates"] if c["id"] == res["selected"])
    assert chosen["lock_displacement_mm"] == 0


def test_live_cli_robot_power_official_signoff_positive(tmp_path: Path) -> None:
    """Reproducible baseline-DRC-clean real board must achieve signed_off=True end-to-end."""
    br = LcedaBridge()
    if not (br.available and br.doctor().ok):
        pytest.skip("JLCEDA Pro desktop client is not running locally")
    if not ROBOT_POWER_LOCAL.exists():
        pytest.skip("Optional upstream robot_power snapshot not staged under tmp_out/community_raw/robot_power")
    before_hashes = _hashes(ROBOT_POWER_LOCAL.resolve())
    cfg = load_project_config(ROBOT_POWER_LOCAL, ROBOT_POWER_CONFIG)
    res = optimize_project(ROBOT_POWER_LOCAL, tmp_path / "robot_live", cfg, verify_cli=True, bridge=br, autonomous=True)
    assert _hashes(ROBOT_POWER_LOCAL.resolve()) == before_hashes
    assert res["delivery"]["signed_off"] is True, res["official"]
    assert res["official"]["status"] == "passed"
    assert res["official"]["post_save_verified"] is True
    assert res["official"]["rebuild"]["total_drc_errors"] == 0
    assert res["official"]["reopen"]["total_drc_errors"] == 0
    best = parse_epcb2(res["best_project"], pcb_uuid=cfg.pcb_uuid)
    assert best.pcb_doc_uuid == res["pcb_uuid"] == cfg.pcb_uuid
    assert sha256_file(best.epcb2_path) == res["best_sha256"] == res["official"]["verified_epcb2_sha256"]
    html_text = Path(res["report_path"]).read_text(encoding="utf-8")
    assert res["pcb_uuid"] in html_text
    assert res["best_sha256"] in html_text
    assert "官方保存复验通过" in html_text
    chosen = next(c for c in res["candidates"] if c["id"] == res["selected"])
    assert chosen["lock_displacement_mm"] == 0
