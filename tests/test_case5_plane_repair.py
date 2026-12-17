"""Regression tests for bottom-layer pad mirroring and Case 5 multi-constraint plane repair."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from physpcb.agent.optimizer import optimize_project
from physpcb.agent.plane_repair import apply_plane_plan, plane_plans
from physpcb.copper import CopperModel
from physpcb.models import LAYER_BOTTOM, LAYER_TOP
from physpcb.parser import _local_to_global, parse_epcb2
from physpcb.physics.dfm_geom import analyze_dfm_geometry
from physpcb.physics.impedance import analyze_controlled_impedance
from physpcb.physics.loop_return import analyze_loop_and_return
from physpcb.physics.pdn_revision import _assemble
from physpcb.project_config import load_project_config
from physpcb.topology import compare_topology
from physpcb.tx_engine import HardwareTransactionManager, candidate_ids
import numpy as np


ROOT = Path(__file__).resolve().parents[1]
CASE5_SRC = ROOT / "cases/case5_official_4layer_ai_board/project"
CASE5_CFG = ROOT / "docs/physpcb.case5.json"


def test_bottom_layer_local_to_global_mirrors_local_y_before_rotation():
    # EasyEDA Pro mirrors bottom-layer components across the local X-axis (ly -> -ly)
    # before rotating counter-clockwise by angle_deg.
    assert _local_to_global(100.0, 200.0, 0.0, LAYER_TOP, 16.5, 5.0) == (116.5, 205.0)
    assert _local_to_global(100.0, 200.0, 0.0, LAYER_BOTTOM, 16.5, 5.0) == (116.5, 195.0)
    assert _local_to_global(100.0, 200.0, 90.0, LAYER_BOTTOM, 16.5, 5.0) == (105.0, 216.5)
    assert _local_to_global(100.0, 200.0, 180.0, LAYER_BOTTOM, 16.5, 5.0) == (83.5, 205.0)
    assert _local_to_global(100.0, 200.0, 270.0, LAYER_BOTTOM, 16.5, 5.0) == (95.0, 183.5)


def test_plane_bridge_capacitor_does_not_trigger_spurious_ic_decoupling_loop():
    """A 2-pin plane-bridging capacitor beside a signal transition via serves that via, not a distant IC."""
    from physpcb.models import ComponentModel, PadModel, PcbProjectModel, PourModel, TrackModel, ViaModel

    rect = [(50, 50), (1950, 50), (1950, 1150), (50, 1150), (50, 50)]
    board = PcbProjectModel(
        project_dir=".",
        epcb2_path="bridge_cap.epcb2",
        board_outline=[(0, 0), (2000, 0), (2000, 1200), (0, 1200)],
        board_thickness_mm=1.6,
        pours={
            "g": PourModel("g", "GND", 15, "GND", filled_polygons=[rect], connectivity_polygons=[rect]),
            "p": PourModel("p", "5V", 16, "5V", filled_polygons=[rect], connectivity_polygons=[rect]),
        },
        tracks={
            "t1": TrackModel(line_id="t1", net_name="USB_DP", layer_id=LAYER_TOP, start_x=500, start_y=600, end_x=1000, end_y=600, width=8.0, ticket=1),
            "t2": TrackModel(line_id="t2", net_name="USB_DP", layer_id=LAYER_BOTTOM, start_x=1000, start_y=600, end_x=1500, end_y=600, width=8.0, ticket=2),
        },
        vias={"v1": ViaModel(via_id="v1", net_name="USB_DP", x=1000.0, y=600.0, hole_diameter=10.0, via_diameter=20.0, ticket=3)},
        components={
            "u1": ComponentModel(
                "u1", "U1", "", "", "", "", "", "", "", 200.0, 200.0, 0.0, LAYER_TOP,
                pads=[
                    PadModel("u1:1", "u1", "U1", "1", "5V", LAYER_TOP, 200.0, 200.0, 20.0, 20.0),
                    PadModel("u1:2", "u1", "U1", "2", "GND", LAYER_TOP, 240.0, 200.0, 20.0, 20.0),
                ],
            ),
            "c_bridge": ComponentModel(
                "c_bridge", "C99", "100nF", "", "", "", "", "", "", 1040.0, 600.0, 0.0, LAYER_TOP,
                pads=[
                    PadModel("c:1", "c_bridge", "C99", "1", "5V", LAYER_TOP, 1024.0, 600.0, 20.0, 20.0),
                    PadModel("c:2", "c_bridge", "C99", "2", "GND", LAYER_TOP, 1056.0, 600.0, 20.0, 20.0),
                ],
            ),
        },
    )
    lr = analyze_loop_and_return(board, max_return_via_dist_mm=3.0)
    assert not any(f.code == "LAYER_TRANSITION_NO_RETURN_VIA" for f in lr.findings)
    assert not any(f.code == "DECOUPLING_LOOP_TOO_LARGE" for f in lr.findings)


def test_case5_plane_repair_clears_all_offline_constraints(tmp_path):
    """Case 5 four-layer AI board must clear DFM, impedance, return, element limits, and PDN on all 3 corners."""
    cfg = load_project_config(CASE5_SRC, CASE5_CFG)
    out = tmp_path / "case5_repaired"
    tx = HardwareTransactionManager.create_sandbox(CASE5_SRC, out, lock=cfg.lock, pcb_uuid=cfg.pcb_uuid)
    cp = tx.begin("case5_check")
    before_copper = CopperModel(tx.project)
    snap = SimpleNamespace(
        impedance=analyze_controlled_impedance(tx.project, stackup_code=cfg.stackup_code),
        loop_return=analyze_loop_and_return(tx.project, copper=before_copper),
        dfm=analyze_dfm_geometry(tx.project, copper=before_copper),
    )
    plans = plane_plans(tx.project, cfg, snap)
    assert plans and plans[0][0] == "plane_repair"
    params = dict(plans[0][1])
    with candidate_ids("test_case5", [k[1] for k in tx._log.records]):
        edits = apply_plane_plan(tx, cfg, params, snap)
    assert edits > 0
    assert tx.verify_lock_integrity(cp)[:2] == (True, 0.0)

    repaired = parse_epcb2(out, pcb_uuid=cfg.pcb_uuid)
    after_copper = CopperModel(repaired)
    assert compare_topology(before_copper, after_copper).preserved is True
    lr_after = analyze_loop_and_return(repaired, copper=after_copper)
    assert not any(f.code in cfg.optimization.required_return_checks for f in lr_after.findings)

    hz = np.geomspace(1e5, 1e8, 101)
    for corner in cfg.optimization.corners:
        pb, ps, _ = corner.apply(repaired, cfg.power_spec, cfg.runtime_options)
        dfm = analyze_dfm_geometry(pb, copper=after_copper.updated(pb))
        assert dfm.total_violations == 0, f"{corner.name}: {dfm.findings[:3]}"
        imp = analyze_controlled_impedance(pb, stackup_code=cfg.stackup_code)
        assert all(abs(item.error_pct) <= 10.0 for item in imp.items), f"{corner.name}: {imp.items}"
        z_fn, details = _assemble(pb, ps)
        peaks = np.array([z_fn(f) for f in hz]).max(axis=0)
        target = details["targets"][0][0][1]
        assert float(peaks.max()) < target, f"{corner.name}: {peaks} >= {target}"
