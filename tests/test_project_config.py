"""Verify shared configuration through the three public entry points."""

import json
import shutil
from pathlib import Path

import pytest

from physpcb import cli, mcp_server, web_ui
from physpcb.parser import parse_epcb2
from physpcb.project_config import load_project_config


@pytest.fixture
def configured_board(tmp_path):
    fixture = Path(__file__).resolve().parent.parent / "cases" / "case2_highspeed_impedance_astar" / "project"
    project = tmp_path / "project"
    shutil.copytree(fixture, project)
    selected = parse_epcb2(project)
    pcb_uuid = selected.pcb_doc_uuid
    selected_path = Path(selected.epcb2_path)
    unselected = selected_path.with_name("A_unselected.epcb2")
    unselected.write_bytes(selected_path.read_bytes().replace(pcb_uuid.encode("ascii"), b"0f0f0f0f0f0f0f0f"))
    config_path = project / "physpcb.json"
    config_path.write_text(json.dumps({
        "pcb_uuid": pcb_uuid,
        "power_spec": {
            "net_name": "VDD_3V3", "source_xy": [150, 900],
            "loads": [{"xy": [650, 900], "current_a": 1.2}],
            "nominal_voltage_v": 3.3, "max_drop_mv": 71.0, "max_temp_rise_c": 33.0,
        },
        "lock": {"locked_designators": ["L1", "L2"], "forbid_layer_change": True},
        "thresholds": {"min_clearance_mil": 4.5, "impedance_tolerance_pct": 9.0},
    }), encoding="utf-8")
    return project, config_path, pcb_uuid


def test_shared_config_resolves_same_board_and_endpoints(configured_board, tmp_path, capsys):
    project, config_path, pcb_uuid = configured_board
    assert cli.main(["analyze", str(project), "--config", str(config_path), "--net", "IGNORED"]) == 0
    cli_result = json.loads(capsys.readouterr().out)
    response = mcp_server.call_tool("analyze_physics", {"project_path": str(project), "net_name": "IGNORED"})
    mcp_result = json.loads(response["content"][0]["text"])
    status, ui_result = web_ui.dispatch_api("POST", "/api/heal", {
        "project_path": str(project), "config_path": str(config_path), "net_name": "IGNORED",
    }, workspace_root=tmp_path)

    assert status == 200
    assert cli_result["pcb_uuid"] == mcp_result["pcb_uuid"] == ui_result["pcb_uuid"] == pcb_uuid
    assert cli_result["power_connectivity_verified"] and mcp_result["power_connectivity_verified"]
    assert ui_result["power_connectivity_after"]
    assert cli_result["power_endpoints"] == mcp_result["power_endpoints"]
    assert [row["xy_mil"] for row in ui_result["power_endpoints"]] == [(150.0, 900.0), (650.0, 900.0)]
    assert [row["current_a"] for row in ui_result["power_endpoints"]] == [1.2, 1.2]
    assert ui_result["official_drc"]["status"] == "not_requested"
    assert ui_result["file_integrity"]["status"] == "matched"
    assert ui_result["effective_limits"]["min_clearance_mil"] == 4.5
    assert ui_result["effective_limits"]["impedance_tolerance_pct"] == 9.0
    assert ui_result["effective_limits"]["max_drop_mv"] == 71.0
    assert ui_result["effective_limits"]["max_temp_rise_c"] == 33.0


def test_malformed_config_does_not_fall_back_to_total_current(configured_board, tmp_path):
    project, config_path, _ = configured_board
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["lock"]["forbid_layer_change"] = "false"
    config_path.write_text(json.dumps(config), encoding="utf-8")

    with pytest.raises(ValueError, match=r"lock\.forbid_layer_change"):
        load_project_config(project)
    status, result = web_ui.dispatch_api("POST", "/api/heal", {
        "project_path": str(project), "net_name": "VDD_3V3", "load_a": 1.2,
    }, workspace_root=tmp_path)
    assert status == 400
    assert "lock.forbid_layer_change" in result["error"]
