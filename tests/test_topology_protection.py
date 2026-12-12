"""Topology regression with unchanged power rail and a routed signal branch."""
from pathlib import Path
from types import SimpleNamespace

import pytest
from shapely.geometry import LineString

from physpcb.agent import runtime
from physpcb.certificate import build_signoff_certificate
from physpcb.copper import CopperModel
from physpcb.models import PcbProjectModel, PowerSpec, TrackModel
from physpcb.operators import OperatorOutput
from physpcb.parser import parse_epcb2
from physpcb.physics.astar_router import astar_route_45deg
from physpcb.report import generate_html_report
from physpcb.topology import compare_topology
from physpcb.tx_engine import HardwareTransactionManager, make_line_payload, sha256_file


FIXTURE = Path(__file__).parent.parent / "cases" / "case2_highspeed_impedance_astar" / "project"
MAIN = "c201000000000005"
SPEC = PowerSpec(net_name="VDD_3V3", source_xy=(150, 900), loads=[{"xy": (650, 900), "current_a": 1.2}])


def _line(a, b):
    return make_line_payload(net_name="SPI_CLK", layer_id=1, start_x=a[0], start_y=a[1],
                             end_x=b[0], end_y=b[1], width=8)


@pytest.fixture
def source(tmp_path):
    tx = HardwareTransactionManager.create_sandbox(FIXTURE, tmp_path / "source")
    tx.append_records([("LINE", "tee", _line((940, 825), (940, 740)))])
    return tx


def _cut_branch(tx):
    # New path avoids the obstacle but misses the tee.
    pts = [(740, 825), (765, 850), (1055, 850), (1080, 825)]
    lines = tx.append_records([("LINE", MAIN, None)] +
                              [("LINE", f"bad{i}", _line(a, b)) for i, (a, b) in enumerate(zip(pts, pts[1:]))])
    return OperatorOutput(True, "local_astar_reroute", len(lines), lines, "forced disconnect", {})


def test_astar_preserves_intermediate_branch(source, tmp_path):
    res = runtime.run_healing_loop(source.project_dir, tmp_path / "delivery", SPEC, max_rounds=1, validate_v3_format=False)
    assert res.timeline[0].operator == "local_astar_reroute"
    assert res.timeline[0].status == "COMMITTED"
    board = parse_epcb2(res.epcb2_path)
    assert MAIN not in board.tracks
    assert any((t.end_x, t.end_y) == (940, 825) for t in board.tracks.values() if t.net_name == "SPI_CLK")
    assert res.topology["preserved"]
    assert len(res.topology["resolved_shorts"]) == 1
    assert compare_topology(CopperModel(source.project), CopperModel(board)).preserved
    assert build_signoff_certificate(res)["topology"] == res.topology


def test_false_clean_result_is_rolled_back_and_reported(source, tmp_path, monkeypatch):
    before = sha256_file(source.epcb2_path)
    monkeypatch.setattr(runtime, "_dispatch_operator", lambda tx, *args: _cut_branch(tx))
    res = runtime.run_healing_loop(source.project_dir, tmp_path / "delivery", SPEC, max_rounds=1, validate_v3_format=False)
    step = res.timeline[0]
    assert step.status == "ROLLED_BACK"
    assert step.reasoning_trace["topology"]["lost"][0]["net"] == "SPI_CLK"
    assert "拓扑保护" in step.reason
    assert res.sha256_after == before == sha256_file(source.epcb2_path)
    report = generate_html_report(res, tmp_path / "report.html").read_text(encoding="utf-8")
    assert "原板与交付板的拓扑差异" in report and "第 1 轮已回滚" in report and "tee" in report


def test_official_save_cannot_destroy_the_branch(source, tmp_path):
    class Desktop:
        available = True

        def validate_file(self, *args, **kwargs):
            return SimpleNamespace(ok=True)

        def verify_and_render_with_cli(self, project_dir, *, expected_pcb_uuid, rebuild_pour, **kwargs):
            if rebuild_pour:
                _cut_branch(HardwareTransactionManager(project_dir))
            return {"pcb_uuid": expected_pcb_uuid, "cli_connected": True, "passed_all": True,
                    "drc_state": "passed", "total_drc_errors": 0, "failed_items": 0}

    res = runtime.run_healing_loop(source.project_dir, tmp_path / "delivery", SPEC, bridge=Desktop(),
                                   verify_with_cli_drc=True, max_rounds=0)
    assert not res.cli_drc_verified
    assert res.cli_after["rejected_topology"]["lost"][0]["net"] == "SPI_CLK"
    assert res.sha256_before == res.sha256_after


def test_astar_checks_between_grid_points():
    obstacle = TrackModel("foreign", 1, "GND", 1, 100, -40, 100, 40, 5)
    project = PcbProjectModel("", "", tracks={"foreign": obstacle})
    route = astar_route_45deg(project, net_name="CLK", layer_id=1, start_xy=(0, 0),
                              end_xy=(200, 0), trace_width_mil=5, min_clearance_mil=5,
                              grid_step_mil=40, margin_mil=120)
    assert route.ok
    assert LineString(route.waypoints).distance(LineString([(100, -40), (100, 40)])) >= 10


def test_same_component_count_does_not_hide_swapped_connections():
    def model(mid):
        return CopperModel(PcbProjectModel("", "", tracks={
            "left": TrackModel("left", 1, "BUS", 1, 0, 0, 50, 0, 6),
            "right": TrackModel("right", 1, "BUS", 1, 0, 100, 50, 100, 6),
            "link": TrackModel("link", 1, "BUS", 1, 25, mid, 25, 50, 6),
        }))
    diff = compare_topology(model(0), model(100))
    assert diff.components_before == diff.components_after
    assert not diff.preserved and diff.lost and diff.joined


def test_same_pair_clearance_violation_must_not_become_a_short():
    def model(width):
        return CopperModel(PcbProjectModel("", "", tracks={
            "a": TrackModel("a", 1, "A", 1, 0, 0, 100, 0, width),
            "b": TrackModel("b", 1, "B", 1, 0, 10, 100, 10, 8),
        }))
    diff = compare_topology(model(8), model(14))
    assert not diff.preserved
    assert diff.new_shorts == [(1, "A TRACK a", "B TRACK b")]
