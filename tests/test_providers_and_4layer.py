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
        source_designator="J1",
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
    # Realistic 4-layer 5V plane drop (no island overflow!)
    assert 1.0 <= res.before.ir_drop.max_drop_mv <= 60.0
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

    # Verify all 9 MCP tools are exposed and callable
    tools_resp = handle_rpc({"jsonrpc": "2.0", "id": 10, "method": "tools/list"})
    names = {t["name"] for t in tools_resp["result"]["tools"]}
    assert len(names) == 9
    assert {"check_3d_clearance", "selftest_physics", "verify_certificate"} <= names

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
    assert res_c1.after.pour_fdm.peak_current_density_a_mm2 < res_c1.before.pour_fdm.peak_current_density_a_mm2 * 0.5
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
    assert via_t_after < via_t_before * 0.45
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
    assert ds["status"] == "PASSED" and ds["passed_cases"] == 5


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
