"""End-to-end tests covering:
1. Official JLCEDA Pro .eprj3 / .epcb2 V3 log parsing & official `lceda-pro format validate`
2. Append-Only V3 transaction checkpoint & byte-exact O(1) rollback
3. 2D nodal admittance IR-Drop & IPC-2152 thermal solver accuracy
4. Case 2 (Power trace widening + silkscreen DFM healing)
5. Case 4 (Narrow corridor DRC collision -> O(1) rollback -> Tier-2 opposite-layer shunt self-healing)
6. Case 5 (Physically infeasible constraint lock -> 0-byte REJECTED_INFEASIBLE)
7. Offline interactive curtain-slider HTML report & MCP JSON-RPC protocol
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from physpcb.agent.runtime import analyze_project, run_healing_loop
from physpcb.lceda_bridge import LcedaBridge
from physpcb.mcp_server import handle_rpc
from physpcb.models import LAYER_BOTTOM, LAYER_TOP, LAYER_TOP_SILK, ConstraintLock, PowerSpec
from physpcb.parser import parse_epcb2
from physpcb.report import generate_html_report
from physpcb.tx_engine import (
    HardwareTransactionManager,
    make_line_payload,
    new_element_id,
    sha256_file,
)

OFFICIAL_EXAMPLE = Path(__file__).parent / "fixtures" / "official_example"


def _make_power_board_from_official(dst_dir: Path, *, narrow_corridor: bool = False) -> Path:
    """Clone official .eprj3 fixture and append realistic power-stage tracks & DFM defects."""
    if dst_dir.exists():
        shutil.rmtree(dst_dir)
    shutil.copytree(OFFICIAL_EXAMPLE, dst_dir)
    tx = HardwareTransactionManager(dst_dir)

    records = [
        # Thin 10-mil, 900-mil-long VBUS power trunk in clean upper corridor y=860 (severe IR-Drop & thermal hotspot at 3.5A)
        (
            "LINE",
            "aa11000000000001",
            make_line_payload(
                net_name="VBUS_PWR",
                layer_id=LAYER_TOP,
                start_x=150.0,
                start_y=860.0,
                end_x=1050.0,
                end_y=860.0,
                width=10.0,
            ),
        ),
        # Silkscreen label directly overlapping standalone pad at (499.2, 348.6)
        (
            "STRING",
            "aa11000000000009",
            {
                "partitionId": "",
                "groupId": 0,
                "layerId": LAYER_TOP_SILK,
                "x": 490.0,
                "y": 340.0,
                "text": "J_PWR",
                "fontFamily": "default",
                "fontSize": 50,
                "strokeWidth": 6,
                "bold": False,
                "italic": False,
                "origin": "LEFT_BOTTOM",
                "angle": 0,
                "reverse": False,
                "expansion": 0,
                "mirror": False,
                "locked": False,
                "zIndex": -1,
            },
        ),
    ]

    if narrow_corridor:
        # Place two locked foreign signal tracks only 18 mil above & below VBUS_PWR centerline
        # (prevents widening beyond ~13 mil on Top layer, forcing Tier-2 Bottom shunt after rollback!)
        records.extend(
            [
                (
                    "LINE",
                    "aa11000000000002",
                    make_line_payload(
                        net_name="USB_DP",
                        layer_id=LAYER_TOP,
                        start_x=180.0,
                        start_y=878.0,
                        end_x=1020.0,
                        end_y=878.0,
                        width=6.0,
                        locked=True,
                    ),
                ),
                (
                    "LINE",
                    "aa11000000000003",
                    make_line_payload(
                        net_name="USB_DM",
                        layer_id=LAYER_TOP,
                        start_x=180.0,
                        start_y=842.0,
                        end_x=1020.0,
                        end_y=842.0,
                        width=6.0,
                        locked=True,
                    ),
                ),
            ]
        )

    tx.append_records(records)
    return dst_dir


def test_parse_official_eprj3_and_o1_rollback(tmp_path: Path) -> None:
    proj = parse_epcb2(OFFICIAL_EXAMPLE)
    assert proj.copper_oz == 1.0
    assert len(proj.components) == 12
    assert len(proj.tracks) > 0
    assert len(proj.pours) == 2
    assert len(proj.board_outline) >= 4

    sandbox = tmp_path / "rollback_sb"
    tx = HardwareTransactionManager.create_sandbox(OFFICIAL_EXAMPLE, sandbox)
    sha0 = sha256_file(tx.epcb2_path)
    cp = tx.begin("test_append")
    appended = tx.append_records(
        [
            (
                "LINE",
                new_element_id(),
                make_line_payload(
                    net_name="VCC",
                    layer_id=LAYER_TOP,
                    start_x=200.0,
                    start_y=500.0,
                    end_x=400.0,
                    end_y=500.0,
                    width=20.0,
                ),
            )
        ]
    )
    assert len(appended) == 1
    assert sha256_file(tx.epcb2_path) != sha0

    # Verify official CLI format validate accepts our appended record with 0 errors when available
    br = LcedaBridge()
    if br.available:
        val = br.validate_file(tx.epcb2_path, lenient=True)
        assert val.ok is True, f"Official format validate failed: {val.data}"

    # Byte-exact O(1) rollback
    tx.rollback(cp)
    assert sha256_file(tx.epcb2_path) == sha0


def test_create_sandbox_rejects_source_or_nested_destination(tmp_path: Path) -> None:
    """A sandbox copy must never be allowed to delete or recurse into its source."""
    source = tmp_path / "source"
    shutil.copytree(OFFICIAL_EXAMPLE, source)
    source_hash = sha256_file(source / "pcb" / "PCB1.epcb2")

    for destination in (source, source / "nested", source.parent):
        with pytest.raises(ValueError):
            HardwareTransactionManager.create_sandbox(source, destination)

    assert source.is_dir()
    assert sha256_file(source / "pcb" / "PCB1.epcb2") == source_hash


def test_case2_power_ir_drop_and_dfm_healing(tmp_path: Path) -> None:
    src = _make_power_board_from_official(tmp_path / "case2_src", narrow_corridor=False)
    spec = PowerSpec(
        net_name="VBUS_PWR",
        source_xy=(150.0, 860.0),
        loads=[{"xy": (1050.0, 860.0), "current_a": 3.5}],
        max_drop_mv=60.0,
        max_temp_rise_c=30.0,
        nominal_voltage_v=12.0,
    )
    lock = ConstraintLock(locked_designators=["C1", "R1"])

    res = run_healing_loop(
        src,
        tmp_path / "case2_out",
        spec,
        lock=lock,
        validate_v3_format=False,
    )
    assert res.before.ir_drop.max_drop_mv > 120.0
    assert res.after.ir_drop.max_drop_mv < res.before.ir_drop.max_drop_mv * 0.4
    assert res.after.ir_drop.max_temp_rise_c < res.before.ir_drop.max_temp_rise_c - 20.0
    assert res.after.dfm.silk_on_pad_violations == 0
    assert res.lock_displacement_mm == 0.0

    html_path = generate_html_report(res, tmp_path / "case2_report.html")
    content = html_path.read_text(encoding="utf-8")
    assert "curtain" in content and res.sha256_before in content


def test_case4_narrow_corridor_rollback_and_tier2_shunt_self_healing(tmp_path: Path) -> None:
    src = _make_power_board_from_official(tmp_path / "case4_src", narrow_corridor=True)
    spec = PowerSpec(
        net_name="VBUS_PWR",
        source_xy=(150.0, 860.0),
        loads=[{"xy": (1050.0, 860.0), "current_a": 3.5}],
        max_drop_mv=60.0,
        max_temp_rise_c=30.0,
        nominal_voltage_v=12.0,
    )

    res = run_healing_loop(
        src,
        tmp_path / "case4_out",
        spec,
        lock=ConstraintLock(),
        validate_v3_format=True,
        demonstrate_rollback_probe=True,
    )
    # Must show Round 1 forced widening caught by clearance gate & rolled back, then Tier 2 shunt committed!
    statuses = [(s.operator, s.status) for s in res.timeline]
    assert ("force_widen_probe", "ROLLED_BACK") in statuses
    assert ("add_parallel_layer_shunt", "COMMITTED") in statuses
    assert res.after.dfm.clearance_violations == 0
    assert res.after.ir_drop.max_drop_mv < res.before.ir_drop.max_drop_mv * 0.4


def test_case5_infeasible_constraint_guard_zero_byte_change(tmp_path: Path) -> None:
    src = _make_power_board_from_official(tmp_path / "case5_src", narrow_corridor=False)
    spec = PowerSpec(
        net_name="VBUS_PWR",
        source_xy=(150.0, 860.0),
        loads=[{"xy": (1050.0, 860.0), "current_a": 20.0}],
        max_drop_mv=30.0,
        max_temp_rise_c=20.0,
        nominal_voltage_v=12.0,
    )
    lock = ConstraintLock(forbid_trace_widening=True, forbid_layer_change=True)
    res = run_healing_loop(src, tmp_path / "case5_out", spec, lock=lock, validate_v3_format=False)
    assert res.status == "REJECTED_INFEASIBLE"
    assert res.sha256_before == res.sha256_after
    assert len(res.feasibility_notes) >= 3


def test_mcp_jsonrpc_interface() -> None:
    init_resp = handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert init_resp["result"]["serverInfo"]["name"] == "physpcb-agent"
    tools_resp = handle_rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    names = {t["name"] for t in tools_resp["result"]["tools"]}
    assert {"inspect_project", "analyze_physics", "heal_pcb", "validate_format", "provider_status", "doctor_cli"} <= names
    ins = handle_rpc(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "inspect_project", "arguments": {"project_path": str(OFFICIAL_EXAMPLE)}},
        }
    )
    data = json.loads(ins["result"]["content"][0]["text"])
    assert data["components"] == 12
    assert handle_rpc({"jsonrpc": "2.0", "method": "notifications/initialized"}) == {}
    assert handle_rpc({"jsonrpc": "2.0", "id": 4, "method": "ping"})["result"] == {}


def test_live_cli_closed_loop_rebuild_drc_and_render(tmp_path: Path) -> None:
    """Real desktop JLCEDA Pro closed-loop test: edit .epcb2 -> rebuild pours -> checkDetailed DRC -> render PNG."""
    br = LcedaBridge()
    if not (br.available and br.doctor().ok):
        pytest.skip("JLCEDA Pro desktop client is not running locally")

    src = _make_power_board_from_official(tmp_path / "case4_cli_src", narrow_corridor=True)
    spec = PowerSpec(
        net_name="VBUS_PWR",
        source_xy=(150.0, 860.0),
        loads=[{"xy": (1050.0, 860.0), "current_a": 3.5}],
        max_drop_mv=60.0,
        max_temp_rise_c=30.0,
        nominal_voltage_v=12.0,
    )
    res = run_healing_loop(
        src,
        tmp_path / "case4_cli_healed",
        spec,
        lock=ConstraintLock(locked_designators=["C1", "R1"]),
        bridge=br,
        verify_with_cli_drc=True,
        validate_v3_format=True,
        demonstrate_rollback_probe=True,
    )
    # This fixture has schematic/PCB connectivity violations even after the
    # physical spacing repair. It must not pass the official DRC gate.
    assert res.status == "PARTIAL"
    assert res.cli_drc_verified is False
    assert res.cli_drc_errors is not None and res.cli_drc_errors > 0
    assert res.cli_before is not None and res.cli_after is not None
    assert res.cli_after["pcb_uuid"] == res.pcb_uuid
    assert not res.cli_after["passed_all"]
    assert not res.cli_after["post_save_verified"]
    assert res.cli_after["poured_groups"] >= 2
    assert res.cli_before["render_png"] and Path(res.cli_before["render_png"]).exists()

    html_path = generate_html_report(res, tmp_path / "live_cli_report.html")
    html_text = html_path.read_text(encoding="utf-8")
    assert "PCB_Drc.checkDetailed" in html_text

