"""Numerical evidence must survive the public interfaces and signed delivery."""

import json
from pathlib import Path
from types import SimpleNamespace

from physpcb import cli, mcp_server, web_ui
from physpcb.certificate import solver_diagnostics
from physpcb.physics.pour_fdm import unverified_pour_fdm
from physpcb.report import _solver_section


def test_same_evidence_in_cli_mcp_ui_and_certificate(tmp_path, capsys):
    root = Path(__file__).resolve().parents[1]
    project = str(root / "cases" / "case3_narrow_corridor_rollback" / "project")
    config = str(root / "docs" / "physpcb.case3.json")
    args = {"project_path": project, "config_path": config}
    assert cli.main(["analyze", project, "--config", config]) == 0
    command = json.loads(capsys.readouterr().out)
    mcp = json.loads(mcp_server.call_tool("analyze_physics", args)["content"][0]["text"])
    status, ui = web_ui.dispatch_api("POST", "/api/heal", args, workspace_root=tmp_path)
    assert status == 200
    report = Path(ui["report_path"])
    cert = json.loads(report.with_name("signoff-certificate.json").read_text(encoding="utf-8"))
    assert ui["certificate_valid"]
    evidence = cert["solver_diagnostics"]
    assert evidence == ui["solver_diagnostics"]
    assert evidence["before"] == command["solver_diagnostics"] == mcp["solver_diagnostics"]
    assert evidence["before"]["ir_drop"]["verified"]
    assert evidence["after"]["ir_drop"]["net_name"] == "VBUS_PWR"
    assert "电热求解与守恒检查" in report.read_text(encoding="utf-8")


def test_report_distinguishes_partial_mesh_from_isothermal_reference():
    before = SimpleNamespace(
        ir_drop=SimpleNamespace(net_name="<VDD>", diagnostics={
            "verified": True, "isothermal_c": 20, "layer_depths_estimated": True,
        }),
        pour_fdm=unverified_pour_fdm("PLANE", "断路 <ab>"),
    )
    after = SimpleNamespace(
        ir_drop=SimpleNamespace(net_name="VDD", diagnostics={
            "verified": True, "thermal_boundary": "fixed_source", "ambient_c": 25,
            "drop_mv": 3.1, "temperature_rise_c": 0.24, "limits": {"mesh_drop_relative": 0.02},
        }),
        pour_fdm=SimpleNamespace(net_name="PLANE", verified=False),
        pour_diagnostics={
            "verified": False, "reason": "网格未收敛", "model": "1D + 2D FVM",
            "ambient_c": 25, "convection_w_m2k": 12, "substrate_k_w_mk": 0.3,
            "levels": [
                {"cells": 50},
                {"cells": 120, "mesh_drop_relative": 0.15, "mesh_temperature_relative": 0.05,
                 "thermal_boundary": "lumped_substrate", "kcl_relative": 1e-9,
                 "electrical_energy_relative": 2e-9, "thermal_energy_relative": 3e-9},
            ],
        },
    )
    assert solver_diagnostics(before)["pour"]["verified"] is False
    assert solver_diagnostics(after)["pour"]["levels"] == after.pour_diagnostics["levels"]
    section = _solver_section(SimpleNamespace(before=before, after=after))
    assert "原板电源 &lt;VDD&gt;" in section
    assert "等温 20 °C，未求解温升" in section and "层距" in section
    assert "断路 &lt;ab&gt;" in section
    assert "供电端固定为 25 °C" in section
    assert "压降 3.1 mV，峰值温升 0.24 °C" in section
    assert "压降网格变化 2.00%" in section
    assert "交付板覆铜 PLANE" in section and "网格未收敛" in section
    assert "双面各按 12 W/(m²·K)" in section
    assert "50 → 120" in section and "15.000% / 5.000%" in section
    assert "1.00e-09" in section and "2.00e-09 / 3.00e-09" in section
    assert solver_diagnostics(SimpleNamespace()) == {}
