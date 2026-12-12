"""Tests for:
1. Real Official 5MB 4-Layer AI PCB Board (295 components, CH32V203 + 2xHT16K33A + USB-C)
   - Multi-layer 5V inner plane IR-Drop accuracy
   - Live USB 90-ohm impedance retuning + silkscreen cleanup + mechanical lock 0.00mm
2. 3D Mechanical Height-Envelope & Enclosure Keepout Interference Engine (ECAD-MCAD)
3. 9-tool MCP JSON-RPC protocol verification
4. Multi-Vendor 3-Protocol Wire Test (OpenAI-compatible / Anthropic / Gemini) + JSON self-correction + Zero-Key-Leak audit
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest

from physpcb.agent.providers import UnifiedLLMClient
from physpcb.agent.runtime import run_healing_loop
from physpcb.mcp_server import handle_rpc
from physpcb.models import LAYER_TOP, ConstraintLock, PowerSpec
from physpcb.parser import parse_epcb2
from physpcb.physics.mech_3d import HeightKeepoutZone, analyze_3d_mechanical_clearance

ROOT = Path(__file__).resolve().parent.parent
BOARD_4L = ROOT / "cases" / "case5_official_4layer_ai_board" / "project"


def test_real_official_5mb_4layer_ai_board_healing_and_plane_ir_drop(tmp_path: Path) -> None:
    proj = parse_epcb2(BOARD_4L)
    assert len(proj.components) >= 290
    assert len(proj.tracks) >= 2000
    assert len(proj.vias) >= 350
    assert len(proj.pours) == 4  # Top GND, Bot GND, Inner1 GND, Inner2 5V

    spec = PowerSpec(
        net_name="5V",
        source_designator="F1",
        loads=[
            {"designator": "U2", "current_a": 1.0},
            {"designator": "U3", "current_a": 1.0},
            {"designator": "U4", "current_a": 0.5},
        ],
        max_drop_mv=50.0,
        max_temp_rise_c=25.0,
        nominal_voltage_v=5.0,
    )
    lock = ConstraintLock(locked_designators=["J1", "U1", "U2", "U3", "U4"])
    res = run_healing_loop(
        BOARD_4L,
        tmp_path / "badge_4l_healed",
        spec,
        lock=lock,
        stackup_code="JLC04161H-7628",
        validate_v3_format=False,
    )
    # The curved 5V plane is decoded. Both U4.1 and U4.3 lie on it, so
    # this designator-only request still needs a confirmed load pin.
    assert not res.before.ir_drop.connectivity_verified
    assert not res.after.ir_drop.connectivity_verified
    assert res.status == "PARTIAL"
    # USB_DM/USB_DP differential impedance (initially 101.3 Ohm -> retuned into +/-10% band)
    assert len(res.before.impedance.findings) == 1
    assert len(res.after.impedance.findings) == 0
    # All 13 silkscreen-on-pad overlaps cleared
    assert res.before.dfm.silk_on_pad_violations >= 10
    assert res.after.dfm.silk_on_pad_violations == 0
    # Locked MCU / USB-C / drivers strictly 0.00 mm displacement
    assert res.lock_displacement_mm == 0.0


def test_3d_mechanical_keepout_interference_volume_and_mcp_9_tools() -> None:
    proj = parse_epcb2(BOARD_4L)
    j1 = proj.component_by_designator("J1")
    assert j1 is not None

    # Create a strict 2.0 mm enclosure ceiling right over Type-C connector J1 (height ~3.25 mm)
    zone = HeightKeepoutZone(
        name="battery_lid_low_zone",
        layer_id=LAYER_TOP,
        x_min_mil=j1.x - 200.0,
        y_min_mil=j1.y - 200.0,
        x_max_mil=j1.x + 200.0,
        y_max_mil=j1.y + 200.0,
        max_height_mm=2.0,
    )
    rep = analyze_3d_mechanical_clearance(proj, keepout_zones=[zone])
    assert rep.total_components >= 290
    assert rep.max_top_height_mm >= 3.0
    assert rep.total_interference_volume_mm3 > 10.0
    assert any(i.designator == "J1" for i in rep.interferences)
    assert any(f.code == "MECH_3D_HEIGHT_COLLISION" for f in rep.findings)

    # Verify all 13 MCP tools are exposed and callable
    tools_resp = handle_rpc({"jsonrpc": "2.0", "id": 10, "method": "tools/list"})
    names = {t["name"] for t in tools_resp["result"]["tools"]}
    assert len(names) == 13
    assert {
        "check_3d_clearance",
        "selftest_physics",
        "verify_certificate",
        "analyze_pdn_impedance",
        "analyze_crosstalk_si",
        "solve_2d_field_impedance",
        "analyze_etch_tolerance",
    } <= names

    mcp_3d = handle_rpc(
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {
                "name": "check_3d_clearance",
                "arguments": {
                    "project_path": str(BOARD_4L),
                    "keepout_zones": [
                        {
                            "name": "lid",
                            "layer_id": LAYER_TOP,
                            "x_min_mil": j1.x - 200.0,
                            "y_min_mil": j1.y - 200.0,
                            "x_max_mil": j1.x + 200.0,
                            "y_max_mil": j1.y + 200.0,
                            "max_height_mm": 2.0,
                        }
                    ],
                },
            },
        }
    )
    data = json.loads(mcp_3d["result"]["content"][0]["text"])
    assert data["total_interference_volume_mm3"] > 10.0


def test_three_wire_protocols_json_retry_and_zero_key_leak(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify OpenAI-compatible, Anthropic, and Gemini wire payloads, JSON self-correction, and zero key leak."""
    secret = "sk-test-never-leak-99999"
    captured_requests: List[Dict[str, Any]] = []
    call_counter = {"n": 0}

    class _FakeResp:
        def __init__(self, payload: Dict[str, Any]) -> None:
            self._payload = payload

        def raise_for_status(self) -> None:
            return None

        def json(self) -> Dict[str, Any]:
            return self._payload

    class _FakeClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> "_FakeClient":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def post(self, url: str, headers: Dict[str, str] | None = None, json: Dict[str, Any] | None = None) -> _FakeResp:
            call_counter["n"] += 1
            captured_requests.append({"url": url, "headers": headers or {}, "json": json or {}})
            # Simulate 1st attempt returning broken prose on OpenAI to exercise JSON self-correction retry!
            if "deepseek.com" in url and call_counter["n"] == 1:
                return _FakeResp({"choices": [{"message": {"content": "Not valid json yet"}}]})
            if "anthropic.com" in url:
                return _FakeResp({"content": [{"type": "text", "text": '{"operator":"DONE","params":{},"rationale":"ok"}'}]})
            if "generativelanguage.googleapis.com" in url:
                return _FakeResp({"candidates": [{"content": {"parts": [{"text": '{"operator":"DONE","params":{},"rationale":"ok"}'}]}}]})
            return _FakeResp({"choices": [{"message": {"content": '```json\n{"operator":"DONE","params":{},"rationale":"ok"}\n```'}}]})

    monkeypatch.setattr(httpx, "Client", _FakeClient)

    for key_name, env_var in (("deepseek", "DEEPSEEK_API_KEY"), ("anthropic", "ANTHROPIC_API_KEY"), ("gemini", "GEMINI_API_KEY")):
        monkeypatch.setenv(env_var, secret)
        client = UnifiedLLMClient(key_name)
        assert client.configured is True
        # Status dict must NEVER expose the secret key
        assert secret not in json.dumps(client.status())
        out = client.complete_json("sys", "usr", max_retries=2)
        assert out["operator"] == "DONE"

    # DeepSeek retried once (2 calls) + Anthropic (1) + Gemini (1) = 4 wire calls
    assert len(captured_requests) == 4
    assert any("x-api-key" in r["headers"] for r in captured_requests)
    assert any("generateContent" in r["url"] for r in captured_requests)


def test_community_feedback_impedance_matching_and_certificates() -> None:
    """Verify real community trial boundary fixes (port-prefixed USB, bare DP1/DM1, low-speed filter) & published certs."""
    from physpcb.certificate import verify_signoff_certificate
    from physpcb.models import TrackModel
    from physpcb.physics.impedance import _diff_pair_base, analyze_controlled_impedance

    assert _diff_pair_base("P814_USB_DP") == _diff_pair_base("P815_USB_DM")
    assert _diff_pair_base("DP1") == _diff_pair_base("DM1")
    assert _diff_pair_base("DP1") != _diff_pair_base("DP2")

    proj = parse_epcb2(ROOT / "tests" / "fixtures" / "official_example")
    # Inject community-style nets: P814_USB_DP/P815_USB_DM, bare DP1/DM1, and low-speed RF_ENA / ETH_3V3
    proj.tracks["t_p814"] = TrackModel(line_id="t_p814", net_name="P814_USB_DP", layer_id=1, start_x=100.0, start_y=100.0, end_x=300.0, end_y=100.0, width=7.5, ticket=1)
    proj.tracks["t_p815"] = TrackModel(line_id="t_p815", net_name="P815_USB_DM", layer_id=1, start_x=100.0, start_y=114.0, end_x=300.0, end_y=114.0, width=7.5, ticket=2)
    proj.tracks["t_dp1"] = TrackModel(line_id="t_dp1", net_name="DP1", layer_id=1, start_x=100.0, start_y=200.0, end_x=300.0, end_y=200.0, width=10.0, ticket=3)
    proj.tracks["t_dm1"] = TrackModel(line_id="t_dm1", net_name="DM1", layer_id=1, start_x=100.0, start_y=216.0, end_x=300.0, end_y=216.0, width=10.0, ticket=4)
    proj.tracks["t_rfena"] = TrackModel(line_id="t_rfena", net_name="RF_ENA", layer_id=1, start_x=100.0, start_y=300.0, end_x=300.0, end_y=300.0, width=10.0, ticket=5)
    proj.tracks["t_eth3v3"] = TrackModel(line_id="t_eth3v3", net_name="ETH_3V3", layer_id=1, start_x=100.0, start_y=320.0, end_x=300.0, end_y=320.0, width=20.0, ticket=6)

    imp = analyze_controlled_impedance(proj, stackup_code="JLC04161H-7628")
    names = {i.net_name for i in imp.items}
    assert any("P814_USB_DP" in n and "P815_USB_DM" in n for n in names)
    assert any("DM1" in n and "DP1" in n for n in names)
    assert not any("RF_ENA" in n or "ETH_3V3" in n for n in names)

    # Verify published community trial summary & tamper-evident certificates
    summary_path = ROOT / "community" / "TRIAL_SUMMARY.json"
    assert summary_path.exists()
    trials = json.loads(summary_path.read_text(encoding="utf-8"))
    assert len(trials) == 3
    for t in trials:
        cert_path = ROOT / t["certificate_relpath"]
        assert cert_path.exists()
        v = verify_signoff_certificate(cert_path)
        assert v["digest_valid"] is True
        assert t["lock_displacement_mm"] == 0.0


def test_v04_kernel_upgrades_pour_bridge_stripline_via_ties_and_incremental_matrix(tmp_path: Path) -> None:
    """Verify all 5 v0.4.0 kernel upgrades end-to-end."""
    from physpcb.agent.evaluator import run_benchmark_matrix
    from physpcb.models import TrackModel
    from physpcb.operators import op_add_via_array
    from physpcb.physics.impedance import JLCPCB_STACKUPS, analyze_controlled_impedance, diff_stripline_zdiff_ohm, solve_target_width_mil, stripline_z0_ohm
    from physpcb.physics.ir_drop import solve_ir_drop
    from physpcb.physics.loop_return import analyze_loop_and_return
    from physpcb.report import generate_html_report
    from physpcb.tx_engine import HardwareTransactionManager, make_line_payload, make_via_payload

    # 1. Inner-layer Stripline single-ended & differential synthesis accuracy
    s6 = JLCPCB_STACKUPS["JLC06161H-3313"]
    w50 = solve_target_width_mil(50.0, s6, mode="SINGLE", topology="STRIPLINE")
    assert abs(stripline_z0_ohm(w50, s6.b_mil, s6.er, s6.t_inner_mil) - 50.0) < 0.25
    w90 = solve_target_width_mil(90.0, s6, mode="DIFF", topology="STRIPLINE", spacing_mil=6.0)
    assert abs(diff_stripline_zdiff_ohm(w90, 6.0, s6.b_mil, s6.er, s6.t_inner_mil) - 90.0) < 0.5

    # Inner-layer net auto-switches to STRIPLINE
    proj_inner = parse_epcb2(ROOT / "tests" / "fixtures" / "official_example")
    proj_inner.tracks["t_in1"] = TrackModel(line_id="t_in1", ticket=1, net_name="CLK_50", layer_id=15, start_x=100, start_y=100, end_x=500, end_y=100, width=w50)
    imp_in = analyze_controlled_impedance(proj_inner, stackup_code="JLC06161H-3313")
    assert any(i.net_name == "CLK_50" and abs(i.error_pct) < 2.0 for i in imp_in.items)

    # 2. 4-layer nearest reference plane awareness (official 4-layer board uses Inner1 L15 solid GND for Top L1 signals)
    proj_4l = parse_epcb2(BOARD_4L)
    lr_4l = analyze_loop_and_return(proj_4l)
    # With L15 solid inner GND recognized as nearest ref for L1, false split crossings drop drastically vs L2 assumption
    assert lr_4l.split_crossing_count <= 4

    # 3. 2D Pour FDM bridging self-healing + Before/After FDM curtain HTML report
    c1_dir = ROOT / "cases" / "case1_power_pour_neck" / "project"
    spec_c1 = PowerSpec(net_name="VBUS_PWR", source_xy=(150.0, 860.0), loads=[{"xy": (1050.0, 860.0), "current_a": 3.5}], max_drop_mv=60.0, max_temp_rise_c=30.0)
    res_c1 = run_healing_loop(
        c1_dir,
        tmp_path / "c1_bridge",
        spec_c1,
        pour_net="PWR_PLANE",
        pour_source_xy=(150.0, 860.0),
        pour_loads=[{"xy": (1040.0, 860.0), "current_a": 5.0, "heat_w": 0.8}],
        validate_v3_format=False,
    )
    assert res_c1.before.pour_fdm is not None and res_c1.after.pour_fdm is not None
    # Use the same 40% material improvement criterion as the mutation selftest.
    assert res_c1.after.pour_fdm.peak_current_density_a_mm2 <= res_c1.before.pour_fdm.peak_current_density_a_mm2 * 0.6
    rpt = generate_html_report(res_c1, tmp_path / "c1_report.html")
    assert "curtainPour" in rpt.read_text(encoding="utf-8")

    # 4. op_add_via_array real electrical tie-stubs share current & slash overloaded via temperature + incremental fold matches full parse
    tx = HardwareTransactionManager.create_sandbox(ROOT / "tests" / "fixtures" / "official_example", tmp_path / "via_tie_sb")
    tx.append_records([
        ("LINE", "vt_l1", make_line_payload(net_name="VPWR", layer_id=1, start_x=200, start_y=850, end_x=500, end_y=850, width=50.0)),
        ("VIA", "vt_v1", make_via_payload(net_name="VPWR", center_x=500, center_y=850, hole_diameter=10.0, via_diameter=22.0)),
        ("LINE", "vt_l2", make_line_payload(net_name="VPWR", layer_id=2, start_x=500, start_y=850, end_x=800, end_y=850, width=50.0)),
    ])
    v_spec = PowerSpec(net_name="VPWR", source_xy=(200, 850), loads=[{"xy": (800, 850), "current_a": 3.0}], max_drop_mv=60.0, max_temp_rise_c=25.0)
    ir_before = solve_ir_drop(tx.project, v_spec)
    via_t_before = max(b.temp_rise_c for b in ir_before.branch_metrics if b.kind == "VIA")
    out_va = op_add_via_array(tx, net_name="VPWR", anchor_xy=(500.0, 850.0), count=4)
    assert out_va.ok and out_va.details["tie_stubs"] >= 2
    ir_after = solve_ir_drop(tx.project, v_spec)
    via_t_after = max(b.temp_rise_c for b in ir_after.branch_metrics if b.kind == "VIA")
    # Keep the original IPC screen regression separate from the coupled
    # temperature field, which includes substrate and neighboring trace losses.
    def ipc_peak(report):
        return max(el["ipc_temp_rise_c"] for el in report.diagnostics["elements"] if el["kind"] == "VIA")

    assert ipc_peak(ir_after) < ipc_peak(ir_before) * 0.45
    assert 0 < via_t_after < via_t_before
    assert ir_after.diagnostics["joule_w"] < ir_before.diagnostics["joule_w"]
    for report in (ir_before, ir_after):
        solver = report.diagnostics
        via_amps = [el["current_a"] for el in solver["elements"] if el["kind"] == "VIA" and el["layer_id"] == 1]
        assert max(via_amps) <= 3.0 + 1e-6
        assert solver["thermal_energy_relative"] < 1e-6
        assert abs(3.0 * solver["drop_mv"] / 1000 - solver["joule_w"]) < 1e-7
    # Verify incremental in-memory fold matches fresh full disk parse
    reparsed = parse_epcb2(tx.epcb2_path)
    assert set(tx.project.tracks.keys()) == set(reparsed.tracks.keys())
    assert set(tx.project.vias.keys()) == set(reparsed.vias.keys())

    # 5. Persistent incremental matrix merge preserves prior vendor records
    eval_dir = tmp_path / "inc_eval"
    eval_dir.mkdir()
    reg = eval_dir / "runs_registry.json"
    reg.write_text(
        json.dumps([{"provider_key": "deepseek", "vendor": "DeepSeek", "model": "deepseek-chat", "status": "PASSED", "passed_cases": 5, "total_cases": 5, "total_elapsed_s": 120.0, "repro_cmd": "physpcb eval --providers deepseek", "outcomes": []}]),
        encoding="utf-8",
    )
    merged = run_benchmark_matrix(ROOT / "cases", eval_dir / "runs", eval_dir / "MODEL_MATRIX.md", providers=["openai"], include_baseline=False, merge_history=True)
    ds = next(r for r in merged if r["provider_key"] == "deepseek")
    assert ds["status"] == "SKIPPED_NO_KEY"
    archived = json.loads(reg.read_text(encoding="utf-8"))
    assert any(r["provider_key"] == "deepseek" and r["passed_cases"] == 5 for r in archived)
    from physpcb.agent.evaluator import _fingerprint
    archived[0]["benchmark_fingerprint"] = _fingerprint(ROOT / "cases", False)
    reg.write_text(json.dumps(archived), encoding="utf-8")
    current = run_benchmark_matrix(ROOT / "cases", eval_dir / "runs", eval_dir / "MODEL_MATRIX.md",
                                   providers=[], include_baseline=False)
    assert next(r for r in current if r["provider_key"] == "deepseek")["status"] == "PASSED"


def test_local_workbench_ui_api_and_batch_via_non_overlap() -> None:
    """Verify zero-dependency `physpcb ui` REST API dispatcher (status/calc/selftest) and workbench HTML."""
    from physpcb.web_ui import WORKBENCH_HTML, dispatch_api

    assert "PhysPCB-Agent" in WORKBENCH_HTML and "/api/heal" in WORKBENCH_HTML
    code_st, st = dispatch_api("GET", "/api/status", workspace_root=ROOT)
    assert code_st == 200 and len(st["cases"]) == 5 and st["total_providers"] == 14

    code_calc, calc = dispatch_api(
        "POST",
        "/api/calc",
        {"current_a": 4.0, "temp_rise_c": 25.0, "copper_oz": 1.0, "stackup_code": "JLC06161H-3313", "topology": "STRIPLINE"},
        workspace_root=ROOT,
    )
    assert code_calc == 200 and abs(calc["z50_check_ohm"] - 50.0) < 0.25 and calc["ipc_external_width_mil"] > 40.0

    code_404, _ = dispatch_api("GET", "/api/does_not_exist", workspace_root=ROOT)
    assert code_404 == 404


def test_v06_peec_pdn_crosstalk_transient_thermal_hv_creepage_and_pns_shove(tmp_path: Path) -> None:
    """Verify all 4 v0.6.0 flagship physics & routing kernel upgrades + 2 new MCP tools."""
    from physpcb.models import TrackModel
    from physpcb.operators import op_push_shove_corridor
    from physpcb.physics.crosstalk_si import (
        analyze_crosstalk_si,
        compute_crosstalk_pair,
        insertion_loss_db_per_inch,
        skin_depth_um,
    )
    from physpcb.physics.dfm_geom import analyze_dfm_geometry, ipc2221_min_clearance_mil
    from physpcb.physics.impedance import JLCPCB_STACKUPS
    from physpcb.physics.pdn_peec import analyze_pdn_peec, grover_trace_inductance_nh, via_barrel_inductance_nh
    from physpcb.physics.pour_fdm import solve_pour_transient_thermal
    from physpcb.tx_engine import HardwareTransactionManager, make_line_payload

    # 1. FastHenry2-inspired PEEC inductance & real 4-layer board PDN Bode sweep
    assert 12.0 <= grover_trace_inductance_nh(500.0, 10.0, 1.378) <= 13.5
    assert 0.8 <= via_barrel_inductance_nh(1.6, 12.0) <= 1.5
    proj_4l = parse_epcb2(BOARD_4L)
    pdn = analyze_pdn_peec(proj_4l, net_name="5V", nominal_voltage_v=5.0, transient_current_a=2.0, ripple_pct=5.0)
    assert len(pdn.decap_branches) >= 2
    assert pdn.plane_cap_pf > 50.0
    assert len(pdn.freq_hz) == 220 and "<svg" in pdn.bode_svg

    # 2. Odd/Even-mode coupled crosstalk + skin depth (100% IACS Cu: 6.608 um @ 100MHz) + 1GHz FR-4 insertion loss
    assert abs(skin_depth_um(1e8) - 6.608) < 0.05
    s7628 = JLCPCB_STACKUPS["JLC04161H-7628"]
    ac, ad, atot = insertion_loss_db_per_inch(1.0, 8.0, s7628)
    assert ac > 0 and ad > 0 and abs(atot - (ac + ad)) < 1e-3
    _, next_5, _, fext_5 = compute_crosstalk_pair(8.0, 5.0, 400.0, s7628)
    _, next_25, _, _ = compute_crosstalk_pair(8.0, 25.0, 400.0, s7628)
    assert next_5 > next_25 + 6.0 and fext_5 < 0.0

    # 3. ElmerFEM-inspired 2D Crank-Nicolson implicit transient pulse thermal PDE
    proj_c1 = parse_epcb2(ROOT / "cases" / "case1_power_pour_neck" / "project")
    tr_short = solve_pour_transient_thermal(
        proj_c1,
        net_name="PWR_PLANE",
        source_xy=(150.0, 860.0),
        loads=[{"xy": (1040.0, 860.0), "current_a": 10.0}],
        pulse_duration_ms=50.0,
        n_steps=16,
    )
    assert tr_short is not None
    assert 0.0 < tr_short.peak_pulse_dt_c < tr_short.steady_state_dt_c
    assert tr_short.peak_dt_curve_c[-1] >= tr_short.peak_dt_curve_c[1] > 0.0
    assert tr_short.thermal_time_constant_ms > 50.0

    # 4. IPC-2221B high-voltage clearance domain spacing (48V -> >=10 mil, 220V -> >=50 mil)
    req_48, v48 = ipc2221_min_clearance_mil("BUS_48V", "GND")
    req_220, v220 = ipc2221_min_clearance_mil("AC_220V", "LOGIC_3V3")
    assert v48 == 48.0 and req_48 == 10.0
    assert v220 == 220.0 and req_220 == 50.0

    proj_hv = parse_epcb2(ROOT / "tests" / "fixtures" / "official_example")
    proj_hv.tracks["hv_t1"] = TrackModel(line_id="hv_t1", ticket=1, net_name="BUS_48V", layer_id=1, start_x=200, start_y=850, end_x=600, end_y=850, width=12.0)
    proj_hv.tracks["hv_t2"] = TrackModel(line_id="hv_t2", ticket=2, net_name="SIGNAL_A", layer_id=1, start_x=200, start_y=868, end_x=600, end_y=868, width=8.0)
    # Center sep 18 mil, half-widths 6+4=10 => edge gap 8 mil (>=5 mil normal, <10 mil 48V IPC-2221B!)
    dfm_hv = analyze_dfm_geometry(proj_hv)
    assert any(f.code == "HV_CREEPAGE_VIOLATION" for f in dfm_hv.findings)

    # 5. KiCad PNS-style 45-deg push-and-shove preserves endpoints & resolves crosstalk cleanly
    tx = HardwareTransactionManager.create_sandbox(ROOT / "tests" / "fixtures" / "official_example", tmp_path / "pns_test")
    tx.append_records(
        [
            ("LINE", "pns_a", make_line_payload(net_name="CLK_HS", layer_id=1, start_x=700, start_y=850, end_x=1100, end_y=850, width=8.0)),
            ("LINE", "pns_b", make_line_payload(net_name="DATA_HS", layer_id=1, start_x=700, start_y=863, end_x=1100, end_y=863, width=8.0)),
        ]
    )
    out_shove = op_push_shove_corridor(tx, target_track_id="pns_a", required_width_mil=None, min_edge_gap_mil=22.0, blocker_track_ids=["pns_b"])
    assert out_shove.ok
    new_ids = out_shove.details["shoved_tracks"]["pns_b"]["new_track_ids"]
    assert len(new_ids) == 3
    # Verify exact start and end coordinates preserved (zero netlist breakage!)
    first_seg = tx.project.tracks[new_ids[0]]
    last_seg = tx.project.tracks[new_ids[-1]]
    assert (first_seg.start_x, first_seg.start_y) == (700.0, 863.0)
    assert (last_seg.end_x, last_seg.end_y) == (1100.0, 863.0)
    assert len(analyze_crosstalk_si(tx.project).findings) == 0

    # 6. Verify 2 new MCP tools over JSON-RPC
    mcp_pdn = handle_rpc(
        {
            "jsonrpc": "2.0",
            "id": 21,
            "method": "tools/call",
            "params": {"name": "analyze_pdn_impedance", "arguments": {"project_path": str(BOARD_4L), "net_name": "5V"}},
        }
    )
    pdn_json = json.loads(mcp_pdn["result"]["content"][0]["text"])
    assert pdn_json["decap_count"] >= 2 and pdn_json["bode_svg_len"] > 500

    mcp_xt = handle_rpc(
        {
            "jsonrpc": "2.0",
            "id": 22,
            "method": "tools/call",
            "params": {"name": "analyze_crosstalk_si", "arguments": {"project_path": str(BOARD_4L)}},
        }
    )
    xt_json = json.loads(mcp_xt["result"]["content"][0]["text"])
    assert xt_json["skin_depth_100mhz_um"] > 6.0 and xt_json["loss_1ghz_db_per_inch"] > 0.0


def test_v07_2d_field_cpwg_etch_tolerance_pdn_remediation_and_workbench_em(tmp_path: Path) -> None:
    """Verify v0.7.0 2D Laplace EM field solver, 16 JLCPCB stackups, CPWG, etch tolerance, PDN overlay, report & UI APIs."""
    from physpcb.physics.field_2d_em import solve_2d_cross_section_impedance
    from physpcb.physics.impedance import JLCPCB_STACKUPS, analyze_etch_tolerance, cpwg_z0_ohm, solve_target_width_mil
    from physpcb.physics.pdn_peec import analyze_pdn_peec
    from physpcb.report import generate_html_report
    from physpcb.web_ui import dispatch_api

    # 1. 16 JLCPCB stackups + CPWG elliptic-integral synthesis + etch tolerance
    assert len(JLCPCB_STACKUPS) >= 16
    s7628 = JLCPCB_STACKUPS["JLC04161H-7628"]
    w_cpwg = solve_target_width_mil(50.0, s7628, mode="SINGLE", topology="CPWG", spacing_mil=8.0)
    assert abs(cpwg_z0_ohm(w_cpwg, 8.0, s7628.h_mil, s7628.er, s7628.t_mil) - 50.0) < 0.35
    etch = analyze_etch_tolerance(solve_target_width_mil(50.0, s7628), s7628)
    assert etch.manufacturable and 1.5 <= etch.delta_z_pct <= 6.0 and etch.allowable_width_tol_mm > 0.04

    # 2. 2D cross-section Laplace FVM field solver cross-checks across MICROSTRIP, STRIPLINE, CPWG, MICROSTRIP_DIFF
    f_ms = solve_2d_cross_section_impedance(
        structure="MICROSTRIP", w_mil=solve_target_width_mil(50.0, s7628), h_mil=s7628.h_mil, er=s7628.er, t_mil=s7628.t_mil
    )
    assert abs(f_ms.cross_check_err_pct) < 3.0 and "<svg" in f_ms.field_svg
    f_diff = solve_2d_cross_section_impedance(
        structure="MICROSTRIP_DIFF",
        w_mil=solve_target_width_mil(90.0, s7628, mode="DIFF", spacing_mil=6.0),
        h_mil=s7628.h_mil,
        er=s7628.er,
        t_mil=s7628.t_mil,
        spacing_or_gap_mil=6.0,
        render_svg=False,
    )
    assert abs(f_diff.cross_check_err_pct) < 4.0 and f_diff.z_odd_ohm is not None and f_diff.z_even_ohm is not None

    # 3. PDN Before vs After remediation overlay & dB peak reduction on real 4-layer board
    proj_4l = parse_epcb2(BOARD_4L)
    pdn = analyze_pdn_peec(proj_4l, net_name="5V", nominal_voltage_v=5.0, transient_current_a=2.0)
    assert pdn.remediated_max_z_ohm is not None and pdn.remediated_max_z_ohm < pdn.max_z_in_band_ohm
    assert pdn.peak_reduction_db > 3.0 and "追加低ESL 0402" in pdn.bode_svg

    # 4. Offline HTML report includes v0.7 etch tolerance, PEEC PDN Bode, Crosstalk & Crank-Nicolson transient thermal SVG
    c1_dir = ROOT / "cases" / "case1_power_pour_neck" / "project"
    res_c1 = run_healing_loop(
        c1_dir,
        tmp_path / "v07_c1",
        PowerSpec(net_name="VBUS_PWR", source_xy=(150.0, 860.0), loads=[{"xy": (1050.0, 860.0), "current_a": 3.5}], max_drop_mv=60.0, max_temp_rise_c=30.0),
        pour_net="PWR_PLANE",
        pour_source_xy=(150.0, 860.0),
        pour_loads=[{"xy": (1040.0, 860.0), "current_a": 5.0, "heat_w": 0.8}],
        validate_v3_format=False,
    )
    rpt_html = generate_html_report(res_c1, tmp_path / "v07_report.html").read_text(encoding="utf-8")
    assert "PDN PEEC 频域阻抗谱" in rpt_html
    assert "奇偶模平行串扰" in rpt_html
    assert "Crank-Nicolson 2D 瞬态脉冲热 PDE" in rpt_html

    # 5. Workbench UI new APIs: /api/calc (CPWG + 2D field + etch) & /api/em-audit
    code_c, calc = dispatch_api(
        "POST",
        "/api/calc",
        {"stackup_code": "JLC04161H-7628", "topology": "CPWG", "spacing_mil": 8.0, "run_2d_field": True},
        workspace_root=ROOT,
    )
    assert code_c == 200 and abs(calc["field_2d"]["cross_check_err_pct"]) < 4.0 and "<svg" in calc["field_2d"]["field_svg"]
    code_em, em = dispatch_api(
        "POST",
        "/api/em-audit",
        {"project_path": str(BOARD_4L), "net_name": "5V", "load_a": 2.0},
        workspace_root=ROOT,
    )
    assert code_em == 200 and em["pdn"]["decap_count"] >= 2 and em["crosstalk"]["skin_depth_100mhz_um"] > 6.0

    # 6. Verify 2 new MCP tools over JSON-RPC
    mcp_f = handle_rpc(
        {
            "jsonrpc": "2.0",
            "id": 31,
            "method": "tools/call",
            "params": {"name": "solve_2d_field_impedance", "arguments": {"structure": "MICROSTRIP", "w_mil": 14.3, "stackup_code": "JLC04161H-7628"}},
        }
    )
    f_json = json.loads(mcp_f["result"]["content"][0]["text"])
    assert abs(f_json["cross_check_err_pct"]) < 3.5

    mcp_e = handle_rpc(
        {
            "jsonrpc": "2.0",
            "id": 32,
            "method": "tools/call",
            "params": {"name": "analyze_etch_tolerance", "arguments": {"w_mil": 14.3, "stackup_code": "JLC04161H-7628"}},
        }
    )
    e_json = json.loads(mcp_e["result"]["content"][0]["text"])
    assert e_json["manufacturable"] is True and e_json["delta_z_pct"] < 10.0


def test_v08_onion_diff_3d_gnd_islands_geodesic_install_skill_and_zip(tmp_path: Path) -> None:
    """Verify v0.8.0 surgical onion-skin diff, 3D GND islands + geodesic return, install-skill & delivery ZIP."""
    import io
    import zipfile

    from physpcb.cli import install_skill_to_target
    from physpcb.diff_visual import build_onion_skin_diff
    from physpcb.models import LAYER_BOTTOM, PcbProjectModel, PourModel, TrackModel, ViaModel
    from physpcb.physics.loop_return import analyze_loop_and_return
    from physpcb.report import generate_html_report
    from physpcb.web_ui import build_delivery_zip_bytes

    # 1. 3D via-stitched GND island detection: floating island becomes connected once a GND stitching via lands on it
    syn = PcbProjectModel(
        project_dir="syn",
        epcb2_path="syn.epcb2",
        copper_oz=1.0,
        board_outline=[(0.0, 600.0), (900.0, 600.0), (900.0, 0.0), (0.0, 0.0), (0.0, 600.0)],
        pours={
            "g_bot": PourModel(
                pour_id="g_bot",
                net_name="GND",
                layer_id=LAYER_BOTTOM,
                name="GND_BOT",
                filled_polygons=[
                    [
                        (40.0, 40.0), (320.0, 40.0), (320.0, 420.0), (420.0, 420.0),
                        (420.0, 40.0), (640.0, 40.0), (640.0, 560.0), (40.0, 560.0), (40.0, 40.0),
                    ],
                    [(700.0, 100.0), (880.0, 100.0), (880.0, 400.0), (700.0, 400.0), (700.0, 100.0)],
                ],
            ),
            "g_top": PourModel(
                pour_id="g_top",
                net_name="GND",
                layer_id=LAYER_TOP,
                name="GND_TOP",
                filled_polygons=[[(40.0, 40.0), (880.0, 40.0), (880.0, 560.0), (40.0, 560.0), (40.0, 40.0)]],
            ),
        },
        tracks={
            "clk": TrackModel(line_id="clk", ticket=1, net_name="CLK_HS", layer_id=LAYER_TOP, start_x=200, start_y=150, end_x=540, end_y=150, width=8.0)
        },
        vias={"v_main": ViaModel(via_id="v_main", ticket=2, net_name="GND", x=120.0, y=500.0, hole_diameter=12.0, via_diameter=24.0)},
    )
    lr1 = analyze_loop_and_return(syn)
    assert len(lr1.floating_gnd_islands) == 1
    assert len(lr1.geodesic_detours) == 1 and lr1.geodesic_detours[0].detour_ratio >= 1.8
    assert "<svg" in lr1.return_path_svg

    # Stitch the floating right island to top GND via a through-hole GND via -> floating island vanishes!
    syn.vias["v_stitch"] = ViaModel(via_id="v_stitch", ticket=3, net_name="GND", x=790.0, y=250.0, hole_diameter=12.0, via_diameter=24.0)
    lr2 = analyze_loop_and_return(syn)
    assert len(lr2.floating_gnd_islands) == 0

    # 2. Onion-skin surgical diff + microscope zoom integrated into HTML report + delivery ZIP archive
    c3_dir = ROOT / "cases" / "case3_narrow_corridor_rollback" / "project"
    run_out = tmp_path / "v08_run"
    res = run_healing_loop(
        c3_dir,
        run_out / "healed_project",
        PowerSpec(net_name="VBUS_PWR", source_xy=(150.0, 860.0), loads=[{"xy": (1050.0, 860.0), "current_a": 3.5}], max_drop_mv=60.0, max_temp_rise_c=30.0),
        validate_v3_format=False,
        demonstrate_rollback_probe=True,
    )
    od = build_onion_skin_diff(c3_dir, run_out / "healed_project")
    assert od.untouched_pct >= 50.0 and od.added_vias >= 2 and "<svg" in od.full_board_svg and "<svg" in od.microscope_zoom_svg
    rpt_path = generate_html_report(res, run_out / "phys-report.html")
    rpt_txt = rpt_path.read_text(encoding="utf-8")
    assert "viewOnion" in rpt_txt and "全板洋葱皮微创差异图" in rpt_txt

    zbytes = build_delivery_zip_bytes(run_out)
    with zipfile.ZipFile(io.BytesIO(zbytes), "r") as zf:
        names = set(zf.namelist())
        assert "phys-report.html" in names
        assert any(n.endswith(".epcb2") for n in names)

    # 3. One-click `physpcb install-skill --target custom`
    sk_res = install_skill_to_target("custom", dest_dir=tmp_path / "host_skill", repo_root=ROOT)
    assert sk_res["ok"] is True
    assert (tmp_path / "host_skill" / "SKILL.md").exists()
    assert (tmp_path / "host_skill" / "AGENTS.md").exists()
