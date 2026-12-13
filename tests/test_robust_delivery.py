"""The delivered PCB must survive all draws, including a second official open."""
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from physpcb.agent.optimizer import _assess, optimize_project
from physpcb.agent.robustness import corner_pdn
from physpcb.agent.runtime import analyze_project
from physpcb.models import ConstraintLock
from physpcb.physics.corners import SearchOptions
from physpcb.physics.uncertainty import draws, statistics
from physpcb.project_config import ProjectConfig, load_project_config
from physpcb.tx_engine import HardwareTransactionManager
from test_pdn_revision import _board
from test_pdn_operating import _dual

ROOT = Path(__file__).resolve().parents[1]
PROJECT = ROOT / "cases/case3_narrow_corridor_rollback/project"


def test_unfavorable_impedance_corner_blocks_nominal_pass():
    board, spec = _board()
    spec.loads[0]["current_a"] = .011
    config = ProjectConfig(ROOT, "board", spec, ConstraintLock())
    checked = _assess(board,config,None,dict(reasons=[],edits=0))
    pdn, required = corner_pdn(board,board,config,checked,checked)
    assert required and pdn["verified"]
    assert pdn["nominal_meets_target"] and not pdn["meets_target"]
    assert pdn["worst_corner"] == "peak_thin" and pdn["worst_ratio"] > 1
    assert pdn["corners"][0]["refined"]


def test_shared_thermal_operating_point_and_real_rms_feedback():
    p,s = _dual()
    p.board_outline = [(-50,-50),(250,-50),(250,250),(-50,250),(-50,-50)]
    s.thermal_model = dict(grid_mm=.7)
    s.pdn_model["spectrum"] = [dict(frequency_hz=5e6,rms_a=.2)]
    snap = analyze_project(p,s)
    d = snap.ir_drop.diagnostics
    assert d["verified"], d.get("reason")
    feedback = d["feedback"]
    assert feedback["converged"] and len(feedback["rails"]) == 2
    final = feedback["iterations"][-1]
    assert final["power_change"] <= .001 and final["max_delta_c"] <= .05
    assert final["ac_w"] > 0 and final["ground_w"] > 0
    assert all(r["loop_bound_mv"] > r["drop_mv"] for r in feedback["rails"])
    assert d["heat_rejected_w"] == pytest.approx(sum(final["dc_w"])+final["ac_w"]+final["ground_w"],rel=.002)


@pytest.mark.parametrize("method",["monte_carlo","latin_hypercube"])
def test_replicable_samples_and_percentiles(method):
    opts = SearchOptions(sampling=dict(method=method,samples=100,seed=41,
                                       ranges=dict(copper_scale=[.9,1.1],width_delta_mil=[0,1])))
    samples = draws(opts)
    assert samples == draws(opts)
    if method == "latin_hypercube":
        assert sorted(int(x.width_delta_mil*100) for x in samples) == list(range(100))
    rows = [dict(name=c.name,verified=True,drop_mv=i,temp_c=2*i,within_limits=True,
                 element_violations=[],dfm=0,impedance=0) for i,c in enumerate(samples)]
    data = statistics(opts,[{}]*len(opts.corners)+rows)
    assert data["drop_mv"]["p95"] == pytest.approx(np.quantile(np.arange(100),.95))
    assert data["temp_c"]["p99"] == pytest.approx(196.02)
    rows[0]["verified"] = False
    incomplete = statistics(opts,[{}]*len(opts.corners)+rows)
    assert not incomplete["complete"] and "drop_mv" not in incomplete


class Editor:
    available = True
    def __init__(self, fault):
        self.calls, self.fault = [], fault

    def validate_file(self, path, **kwargs):
        return SimpleNamespace(ok=True)

    def verify_and_render_with_cli(self, path, expected_pcb_uuid, rebuild_pour, save_after_rebuild, **opts):
        self.calls.append(rebuild_pour)
        assert save_after_rebuild == rebuild_pour
        fail = self.fault == "reopen" and not rebuild_pour
        if ((self.fault == "worse" and rebuild_pour) or (self.fault == "rewrite" and not rebuild_pour)):
            tx = HardwareTransactionManager(path, pcb_uuid=expected_pcb_uuid)
            cp = tx.begin("simulate_editor")
            track = next(t for t in tx.project.tracks.values() if t.net_name == "VBUS_PWR" and not t.locked)
            tx.append_records([("LINE", track.line_id, dict(tx.record_payload("LINE",track.line_id),width=1.0))])
            assert tx.verify_lock_integrity(cp)[0]
        return dict(pcb_uuid=expected_pcb_uuid,cli_connected=True,passed_all=not fail,
                    drc_state="failed" if fail else "passed",failed_items=0,
                    total_drc_errors=int(fail),poured_groups=2)


@pytest.mark.parametrize("fault",[None,"reopen","rewrite","worse"])
def test_official_replay_uses_saved_file_and_every_draw(tmp_path, fault):
    config = load_project_config(PROJECT,ROOT/"docs/physpcb.case3.json")
    config.optimization = replace(config.optimization,sampling=dict(method="latin_hypercube",samples=2,
                                  ranges={"current_scale":[.92,1.01]},seed=1))
    editor = Editor(fault)
    result = optimize_project(PROJECT,tmp_path/"out",config,bridge=editor)
    assert editor.calls == [True,False]
    proof = result["official"]
    assert len(proof["verified_corners"]) == 5 and proof["uncertainty"]["requested"] == 2
    assert result["delivery"]["signed_off"] == (fault is None), proof.get("reason")
    if fault is None:
        assert result["best_sha256"] == proof["verified_epcb2_sha256"]
    if fault == "worse":
        assert not proof["delivery"]["offline_passed"]
    if fault == "rewrite":
        assert proof["changed_files"]
