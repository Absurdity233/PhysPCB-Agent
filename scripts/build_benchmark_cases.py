"""Build the 4 standalone reproducible PhysPCB-Bench .eprj3 benchmark cases under cases/."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from physpcb.lceda_bridge import LcedaBridge
from physpcb.models import LAYER_BOTTOM, LAYER_TOP, LAYER_TOP_SILK
from physpcb.tx_engine import HardwareTransactionManager, make_line_payload, make_via_payload

ROOT = Path(__file__).resolve().parent.parent
OFFICIAL = ROOT / "tests" / "fixtures" / "official_example"
CASES_DIR = ROOT / "cases"


def _clone_official(dst: Path) -> HardwareTransactionManager:
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(OFFICIAL, dst)
    eprj3 = sorted(dst.glob("*.eprj3"))[0]
    if eprj3.stem != dst.name:
        eprj3.rename(dst / f"{dst.name}.eprj3")
    return HardwareTransactionManager(dst)


def _silk_record(text: str, x: float, y: float) -> dict:
    return {
        "partitionId": "",
        "groupId": 0,
        "layerId": LAYER_TOP_SILK,
        "x": x,
        "y": y,
        "text": text,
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
    }


def _pour_record(pour_id: str, net: str, layer_id: int, outer_rect: list, cutout_rect: list | None = None) -> list:
    # Build POUR + POURED with an explicit necking cutout slot so 2D FDM reveals current crowding!
    fill_paths = [outer_rect]
    if cutout_rect:
        fill_paths.append(cutout_rect)
    return [
        (
            "POUR",
            pour_id,
            {
                "partitionId": "",
                "groupId": 0,
                "netName": net,
                "layerId": layer_id,
                "width": 0.2,
                "name": f"POUR_{net}",
                "order": 1,
                "path": [["R", 120, 910, 960, 110, 0, 0]],
                "pourType": {"pourType": "SOLID", "fineness": 8},
                "keepIsland": False,
                "locked": False,
                "zIndex": -1,
            },
        ),
        (
            "POURED",
            json.dumps(["POURED", pour_id], separators=(",", ":")),
            {"pourFill": [{"strokeWidth": 0, "fill": True, "path": fill_paths}]},
        ),
    ]


def build_all() -> None:
    CASES_DIR.mkdir(parents=True, exist_ok=True)
    br = LcedaBridge()

    # ------------------------------------------------------------------
    # Case 1: Power Buck Path + Irregular Slotted 2D Copper Pour + Silk DFM
    # ------------------------------------------------------------------
    c1 = CASES_DIR / "case1_power_pour_neck"
    tx1 = _clone_official(c1 / "project")
    tx1.append_records(
        [
            (
                "LINE",
                "c101000000000001",
                make_line_payload(net_name="VBUS_PWR", layer_id=LAYER_TOP, start_x=150.0, start_y=860.0, end_x=1050.0, end_y=860.0, width=10.0),
            ),
            ("STRING", "c101000000000009", _silk_record("J_IN", 490.0, 340.0)),
            # Slotted copper pour on Bottom layer for PWR_BUS with a narrow 35-mil neck at x=560..640!
            *_pour_record(
                "c101000000000010",
                "PWR_PLANE",
                LAYER_BOTTOM,
                [120.0, 810.0, "L", 1080.0, 810.0, 1080.0, 910.0, 120.0, 910.0, 120.0, 810.0],
                [560.0, 815.0, "L", 640.0, 815.0, 640.0, 882.0, 560.0, 882.0, 560.0, 815.0],
            ),
        ]
    )
    (c1 / "case_spec.json").write_text(
        json.dumps(
            {
                "case_id": "case1_power_pour_neck",
                "title": "大电流功率主干 + 异形挖空铜皮缩颈 2D FDM + 丝印 DFM 自愈",
                "category": "normal",
                "project_subdir": "project",
                "stackup_code": "JLC04161H-7628",
                "power_spec": {
                    "net_name": "VBUS_PWR",
                    "source_xy": [150.0, 860.0],
                    "loads": [{"xy": [1050.0, 860.0], "current_a": 3.5}],
                    "max_drop_mv": 60.0,
                    "max_temp_rise_c": 30.0,
                    "nominal_voltage_v": 12.0,
                },
                "pour_net": "PWR_PLANE",
                "pour_source_xy": [150.0, 860.0],
                "pour_loads": [{"xy": [1040.0, 860.0], "current_a": 5.0, "heat_w": 0.8}],
                "lock": {"locked_designators": ["C1", "R1"]},
                "contract": {"min_drop_reduction_pct": 60.0, "max_dfm_after": 0, "max_clearance_after": 0},
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    # ------------------------------------------------------------------
    # Case 2: High-Speed USB 90-ohm Impedance Tuning + 45-deg A* Clearance Reroute
    # ------------------------------------------------------------------
    c2 = CASES_DIR / "case2_highspeed_impedance_astar"
    tx2 = _clone_official(c2 / "project")
    tx2.append_records(
        [
            # Mildly thin power trace
            (
                "LINE",
                "c201000000000001",
                make_line_payload(net_name="VDD_3V3", layer_id=LAYER_TOP, start_x=150.0, start_y=900.0, end_x=650.0, end_y=900.0, width=10.0),
            ),
            # USB 90-ohm differential pair mis-routed at 4.5 mil (impedance ~118 Ohm vs 90 Ohm under JLC04161H-7628)
            (
                "LINE",
                "c201000000000002",
                make_line_payload(net_name="USB_DP", layer_id=LAYER_TOP, start_x=720.0, start_y=890.0, end_x=1220.0, end_y=890.0, width=4.5),
            ),
            (
                "LINE",
                "c201000000000003",
                make_line_payload(net_name="USB_DM", layer_id=LAYER_TOP, start_x=720.0, start_y=874.0, end_x=1220.0, end_y=874.0, width=4.5),
            ),
            # Foreign obstacle via at (900, 825) + colliding signal trace SPI_CLK directly crossing it -> must be A* rerouted!
            ("VIA", "c201000000000004", make_via_payload(net_name="GND", center_x=900.0, center_y=825.0, hole_diameter=12.0, via_diameter=26.0, locked=True)),
            (
                "LINE",
                "c201000000000005",
                make_line_payload(net_name="SPI_CLK", layer_id=LAYER_TOP, start_x=740.0, start_y=825.0, end_x=1080.0, end_y=825.0, width=8.0),
            ),
        ]
    )
    (c2 / "case_spec.json").write_text(
        json.dumps(
            {
                "case_id": "case2_highspeed_impedance_astar",
                "title": "高速 USB 90Ω 叠层阻抗自动调宽 + 45° A* 绕障重布线 + 跨分割回流修复",
                "category": "normal",
                "project_subdir": "project",
                "stackup_code": "JLC04161H-7628",
                "power_spec": {
                    "net_name": "VDD_3V3",
                    "source_xy": [150.0, 900.0],
                    "loads": [{"xy": [650.0, 900.0], "current_a": 1.2}],
                    "max_drop_mv": 50.0,
                    "max_temp_rise_c": 25.0,
                    "nominal_voltage_v": 3.3,
                },
                "lock": {"locked_designators": ["L1", "L2"]},
                "contract": {"max_impedance_violations_after": 0, "max_clearance_after": 0, "max_dfm_after": 0},
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    # ------------------------------------------------------------------
    # Case 3 (Anomaly A): Narrow Corridor Collision Rollback -> Tier-2 Opposite-Layer Shunt
    # ------------------------------------------------------------------
    c3 = CASES_DIR / "case3_narrow_corridor_rollback"
    tx3 = _clone_official(c3 / "project")
    tx3.append_records(
        [
            (
                "LINE",
                "c301000000000001",
                make_line_payload(net_name="VBUS_PWR", layer_id=LAYER_TOP, start_x=150.0, start_y=860.0, end_x=1050.0, end_y=860.0, width=10.0),
            ),
            (
                "LINE",
                "c301000000000002",
                make_line_payload(net_name="SIG_LOCK_A", layer_id=LAYER_TOP, start_x=180.0, start_y=878.0, end_x=1020.0, end_y=878.0, width=6.0, locked=True),
            ),
            (
                "LINE",
                "c301000000000003",
                make_line_payload(net_name="SIG_LOCK_B", layer_id=LAYER_TOP, start_x=180.0, start_y=842.0, end_x=1020.0, end_y=842.0, width=6.0, locked=True),
            ),
            ("STRING", "c301000000000009", _silk_record("J_PWR", 490.0, 340.0)),
        ]
    )
    (c3 / "case_spec.json").write_text(
        json.dumps(
            {
                "case_id": "case3_narrow_corridor_rollback",
                "title": "异常 A：窄走廊强加宽触发 DRC 碰撞 → O(1) 回滚 → Tier 2 异层并联分流自愈",
                "category": "anomaly_rollback",
                "project_subdir": "project",
                "stackup_code": "JLC04161H-7628",
                "demonstrate_rollback_probe": True,
                "power_spec": {
                    "net_name": "VBUS_PWR",
                    "source_xy": [150.0, 860.0],
                    "loads": [{"xy": [1050.0, 860.0], "current_a": 3.5}],
                    "max_drop_mv": 60.0,
                    "max_temp_rise_c": 30.0,
                    "nominal_voltage_v": 12.0,
                },
                "lock": {"locked_designators": ["C1", "R1"]},
                "contract": {"expect_rollback": True, "min_drop_reduction_pct": 80.0, "max_clearance_after": 0, "max_dfm_after": 0},
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    # ------------------------------------------------------------------
    # Case 4 (Anomaly B): Physically Infeasible Hard Lock -> 0-byte Rejection
    # ------------------------------------------------------------------
    c4 = CASES_DIR / "case4_infeasible_lock"
    tx4 = _clone_official(c4 / "project")
    tx4.append_records(
        [
            (
                "LINE",
                "c401000000000001",
                make_line_payload(net_name="VBUS_PWR", layer_id=LAYER_TOP, start_x=150.0, start_y=860.0, end_x=1050.0, end_y=860.0, width=10.0),
            ),
        ]
    )
    (c4 / "case_spec.json").write_text(
        json.dumps(
            {
                "case_id": "case4_infeasible_lock",
                "title": "异常 B：20A 硬塞 10mil 1oz 走线且锁死加宽换层 → 物理极限拒止且 0 字节改动",
                "category": "anomaly_infeasible",
                "project_subdir": "project",
                "stackup_code": "JLC04161H-7628",
                "power_spec": {
                    "net_name": "VBUS_PWR",
                    "source_xy": [150.0, 860.0],
                    "loads": [{"xy": [1050.0, 860.0], "current_a": 20.0}],
                    "max_drop_mv": 30.0,
                    "max_temp_rise_c": 20.0,
                    "nominal_voltage_v": 12.0,
                },
                "lock": {"forbid_trace_widening": True, "forbid_layer_change": True},
                "contract": {"expect_infeasible": True},
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    for case_dir in sorted(CASES_DIR.glob("case*")):
        epcb = case_dir / "project" / "pcb" / "PCB1.epcb2"
        if br.available:
            val = br.validate_file(epcb, lenient=True)
            print(f"[FORMAT_VALIDATE] {case_dir.name}: ok={val.ok} summary={(val.data.get('value') or {}).get('summary')}")
        else:
            print(f"[GENERATED] {case_dir.name}")


if __name__ == "__main__":
    build_all()
