"""The offline comparison report must keep ranking and verification separate."""
from html.parser import HTMLParser

import pytest

from physpcb.agent.optimization_report import render_optimization


class _Tags(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = []

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)


def test_report_compares_candidates_and_labels_model_limits():
    report = render_optimization({
        "status": "IMPROVED", "selected": "c01", "pareto": ["original", "c01"],
        "limits": {"max_drop_mv": 50, "max_temp_rise_c": 25},
        "settings": {"corners": [{"name": "heavy", "current_scale": 1.2, "heat_scale": 1.1,
                                  "copper_scale": 0.9, "width_delta_mil": -0.6}]},
        "candidates": [
            {"id": "original", "eligible": True, "strategy": "original", "lock_displacement_mm": 0,
             "objectives": {"drop_mv": 52, "temp_c": 26, "dfm": 1, "edits": 0}},
            {"id": "c01", "eligible": True, "strategy": "widen_trace_in_corridor", "lock_displacement_mm": 0,
             "parameters": {"target_width_mil": 33.5},
             "objectives": {"drop_mv": 48, "temp_c": 24, "dfm": 1, "edits": 2, "pdn_mohm": 340},
             "corners": [
                 {"name": "nominal", "verified": True, "drop_mv": 39, "temp_c": 22, "dfm": 1, "within_limits": True},
                 {"name": "heavy", "verified": True, "drop_mv": 48, "temp_c": 24, "dfm": 1, "within_limits": False,
                  "pour_drop_mv": 55, "pour_temp_c": 28, "peak_j_a_mm2": 30, "pour_findings": ["POUR_FVM_VOLTAGE_DROP"]},
             ]},
            {"id": "c02", "eligible": False, "reasons": ["锁区位移"], "lock_displacement_mm": 1e-7},
        ],
        "adjoint": {
            "verified": True, "adjoint_residual": 2.11e-12, "reciprocity_relative": 3.41e-12,
            "tracks": [{"element_id": "T1", "layer_id": 1, "width_mil": 8, "d_drop_mv_per_mil": -0.812345}],
            "via_segments": [{"element_id": "V1", "layer_id": 1, "to_layer_id": 15, "r_ohm": 0.0001,
                              "d_drop_mv_per_ohm": 2080}],
        },
        "pdn": {"verified": True, "changed": True, "improved": True, "before_peak_mohm": 400,
                "after_peak_mohm": 340, "reason": "已重新求解"},
        "original_sha256": "a" * 64, "best_sha256": "b" * 64, "pcb_uuid": "board-4",
    })
    assert 'class="chosen"><th scope="row">c01' in report
    for token in ("找到更优方案", "Pareto 前沿", "压降上限 50 mV", "达标", "超限", "未入选",
                  "未请求官方 DRC", "走廊内加宽", "33.5 mil", "线宽偏差 -0.6 mil", "POUR_FVM_VOLTAGE_DROP",
                  "0.0000", "1e-07", "峰值降低", "400.000", "340.000", "互感", "频变导体损耗", "厂家实测",
                  "固定温度", "-0.812345", "1 → 15", "2080", "a" * 64, "b" * 64, "board-4"):
        assert token in report


def test_report_escapes_board_data_and_hides_unverified_readings():
    attack = '<script>alert("x")</script>'
    report = render_optimization({
        "status": "UNVERIFIED", "pcb_uuid": attack, "selected": attack,
        "candidates": [{"id": attack, "strategy": attack, "reasons": [attack], "eligible": False},
                       {"id": "b", "corners": [{"name": attack, "verified": False, "within_limits": True,
                                                "drop_mv": 99999, "temp_c": 88888}]}],
        "adjoint": {"verified": False, "reason": attack, "tracks": [{"element_id": "should_be_hidden"}]},
        "pdn": {"verified": False, "reason": attack, "improved": True, "after_peak_mohm": float("nan")},
    })
    parser = _Tags()
    parser.feed(report)
    assert "table" in parser.tags and {"script", "img", "link", "iframe"}.isdisjoint(parser.tags)
    assert "&lt;script&gt;" in report and "优化结果未验证" in report
    for token in ("should_be_hidden", "99999", "88888", "峰值降低", "达标", ">nan<"):
        assert token not in report


def test_report_displays_each_active_design_limit_and_result():
    report = render_optimization({
        "status": "IMPROVED",
        "delivery": {"offline_passed": False, "checks": {"design_limits": False}},
        "design_limits": {"passed": False, "failed": ["max_via_changes"], "checks": {
            "drop_headroom_pct": {"actual": 58.2, "limit": 58.8, "unit": "mV",
                                  "passed": True, "verified": True, "worst_corner": "peak"},
            "max_via_changes": {"actual": 18, "limit": 16, "unit": "count",
                                "passed": False, "verified": True},
        }},
    })
    assert "设计裕量与改版预算未通过" in report
    assert "最终方案的设计约束" in report
    for token in ("压降裕量", "peak", "58.200", "58.800", "过孔变化数", "18.000", "16.000", "未通过"):
        assert token in report


@pytest.mark.parametrize("data, expected", [({}, "优化结果未验证"),
                                          ({"status": "UNCHANGED", "selected": "original"}, "保留原板")])
def test_partial_report_is_self_contained(data, expected):
    report = render_optimization(data)
    assert expected in report and "暂无可验证数据" in report
    assert "http" not in report and "<script" not in report
