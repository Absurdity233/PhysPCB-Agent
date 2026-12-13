"""Independent thermal mesh resolution, local heat rejection and power accounting."""
import pytest
from physpcb.models import PcbProjectModel, PowerSpec, TrackModel, PadModel, ViaModel, ComponentModel
from physpcb.copper import CopperModel
from physpcb.physics.thermal_3d import LayeredBoard, validate_thermal_model
from physpcb.physics.ir_drop import solve_ir_drop


def _fixture():
    p = PcbProjectModel("", "", board_outline=[(0,0),(800,0),(800,800),(0,800),(0,0)],
                        tracks={"t": TrackModel("t",1,"VDD",1,100,300,700,300,15)})
    dev = ComponentModel("ic","U1","","","","","QFN","","",400,400,0,1)
    dev.pads = [PadModel("EP","ic","U1","EP","GND",1,400,400,80,80)]
    p.components["ic"] = dev
    p.vias = {str(i): ViaModel(str(i),1,"GND",x,400,12,24) for i,x in enumerate((360,400,440))}
    cfg = dict(grid_mm=1.27, devices=[dict(designator="U1", pad_ids=["EP"], power_w=0.05,
                                           theta_jb_k_w=12, max_junction_c=100)])
    s = PowerSpec("VDD",source_xy=(100,300),loads=[dict(xy=(700,300),current_a=0.4)],thermal_model=cfg)
    return p,s


def test_independent_adaptive_refinement_and_joule_deposition():
    p,s = _fixture()
    s.thermal_model["ac_heat"] = [dict(layer_id=1, xy=[300,300], power_w=.01, radius_mm=1.0)]
    d = solve_ir_drop(p,s).diagnostics
    assert d["verified"], d
    proof = d["thermal_convergence"]
    assert proof["converged"] and proof["fixed_electrical_cells"] == 0
    coarse, fine = proof["levels"][0], proof["levels"][-1]
    assert fine["min_pitch_mm"] < coarse["min_pitch_mm"] and fine["sources_resolved"]
    assert coarse["cells_per_layer"] < fine["cells_per_layer"] < coarse["cells_per_layer"]*4**(len(proof["levels"])-1)
    assert d["thermal_3d"]["device_temperatures_c"]["U1"] == d["thermal_3d"]["devices"][0]["junction_c"]
    assert d["thermal_3d"]["conductor_temperatures_c"]["t"] > 25
    assert sum(q["power_w"] for q in d["dc_heat"]) == pytest.approx(d["joule_w"])
    assert d["heat_rejected_w"] == pytest.approx(d["joule_w"] + 0.06)


def test_unresolved_grid_or_near_limit_requires_extra_mesh():
    p,s = _fixture()
    s.thermal_model["mesh"] = dict(max_levels=1)
    r = solve_ir_drop(p,s)
    assert not r.connectivity_verified and not r.diagnostics["thermal_convergence"]["converged"]
    s.thermal_model["mesh"] = dict(max_levels=2, absolute_c=10, relative=0.1)
    first = solve_ir_drop(p,s)
    assert first.connectivity_verified
    s.max_drop_mv = first.diagnostics["drop_mv"] * 1.01
    second = solve_ir_drop(p,s)
    assert not second.connectivity_verified
    assert second.diagnostics["thermal_convergence"]["levels"][-1]["near_limit"]
    s.thermal_model["mesh"]["max_levels"] = 6
    refined = solve_ir_drop(p,s)
    assert refined.connectivity_verified and refined.diagnostics["thermal_convergence"]["near_limit_refined"]
    assert len(refined.diagnostics["thermal_convergence"]["levels"]) > 2


def test_local_cooling_conserves_power_and_pad_resistance_matters():
    p,s = _fixture()
    area = dict(face="top",box_mil=[350,350,450,450])
    sink = dict(**area,theta_sa_k_w=5,pad_mm=0.2,pad_k_w_mk=3.0)
    def temp(**updates):
        b = LayeredBoard(p,CopperModel(p),1,dict(s.thermal_model, **updates),refinement=1)
        t = b.solve(b.heat)
        assert b.cooling@t == pytest.approx(0.05)
        if b.sinks:
            assert b.describe(t)["heat_sinks"][0]["rejected_w"] > 0
        return b.describe(t)["devices"][0]["junction_c"]
    # Use identical geometry and mesh with the default convection coefficient.
    base = temp(forced_convection=[dict(**area,h_w_m2k=14)])
    assert temp(forced_convection=[dict(**area,h_w_m2k=100)]) < base
    thin, thick = temp(heat_sinks=[sink]),temp(heat_sinks=[dict(sink,pad_mm=1.0)])
    assert thin < thick < base


@pytest.mark.parametrize("settings",[
    {"mesh":{"max_levels":False}}, {"mesh":{"relative":float("nan")}},
    {"ac_heat":[dict(xy=[1,1], layer_id=1, power_w=-1)]},
    {"heat_sinks":[dict(face="top",box_mil=[1,2,3,4],theta_sa_k_w=5,pad_mm=0,pad_k_w_mk=2)]},
    {"forced_convection":[dict(face="bottom",box_mil=[1,2,3,4],h_w_m2k=100)]*2},
])
def test_invalid_local_boundary_conditions(settings):
    with pytest.raises(ValueError):
        validate_thermal_model(settings)
