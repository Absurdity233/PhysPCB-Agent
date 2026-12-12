"""Check the V3 transaction view against a fresh parse of the sandbox bytes."""

import json
from pathlib import Path

import pytest

from physpcb.parser import parse_epcb2
from physpcb.tx_engine import HardwareTransactionManager, make_line_payload, serialize_v3_record, sha256_file


FIXTURE = Path(__file__).parent / "fixtures" / "official_example"


@pytest.fixture
def tx(tmp_path):
    return HardwareTransactionManager.create_sandbox(FIXTURE, tmp_path / "transaction")


def _check(tx):
    assert tx.project == parse_epcb2(tx.project_dir, pcb_uuid=tx.project.pcb_doc_uuid)


def _line(net):
    return make_line_payload(net_name=net, layer_id=1, start_x=20, start_y=80, end_x=200, end_y=80, width=10)


def test_replacements_filter_old_geometry_and_rebuild_nets(tx):
    cp = tx.begin()
    original = tx.project
    track = next(iter(original.tracks.values()))
    tx.append_records([
        ("LINE", track.line_id, {**track.raw, "layerId": 3}),
        ("LINE", "test", _line("NEW_NET")),
        ("STRING", "caption", {"layerId": 3, "text": "VCC\u2028GND"}),
        ("VIA", "new-via", {"netName": "TEST_VIA", "unusedInnerLayers": (15, 16)}),
    ])
    assert track.line_id in original.tracks and track.line_id not in tx.project.tracks
    assert {"NEW_NET", "TEST_VIA"} <= set(tx.project.nets)
    assert tx.project.silk_texts["caption"].font_size == 60
    _check(tx)
    tx.append_records([
        ("LINE", "test", {**_line("NEW_NET"), "width": 0}),
        ("LINE", "too-short", {**_line("SHORT"), "endX": 20.05}),
        ("STRING", "caption", {"layerId": 3, "text": ""}),
        ("VIA", "new-via", None),
    ])
    assert not {"NEW_NET", "TEST_VIA", "SHORT"} & set(tx.project.nets)
    assert "test" not in tx.project.tracks and "caption" not in tx.project.silk_texts
    _check(tx)
    tx.append_records([("LINE", "test", None), ("LINE", "test", _line("REPLACEMENT"))])
    _check(tx)
    tx.rollback(cp)
    assert sha256_file(tx.epcb2_path) == cp.sha256_before
    assert tx.project == original
    _check(tx)


def test_component_projection_and_metadata_survive_nested_rollback(tx):
    original = tx.project
    outer = tx.begin()
    component = next(comp for comp in original.components.values() if comp.pads and comp.silk_attr_ids)
    sid = component.silk_attr_ids[0]
    hidden = {**original.silk_texts[sid].raw, "keyVisible": False, "valueVisible": False}
    tx.append_records([
        ("ATTR", sid, hidden),
        ("COMPONENT", component.comp_id, {
            "layerId": 2, "angle": 17.12, "x": 800, "y": 600,
            "attrs": {"Footprint": component.footprint_uuid, "Value": "updated"},
        }),
        ("PAD", "hole", {"hole": {"width": 85}, "centerX": 600, "centerY": 750}),
        ("RULE_TEMPLATE", "test", {"name": "temporary"}),
        ("LAYER_PHYS", '["LAYER_PHYS",42]', {"thickness": 10}),
    ])
    assert sid not in tx.project.silk_texts
    assert tx.project.components[component.comp_id].layer_id == 2
    assert tx.project.mounting_holes[-1].pad_id == "hole"
    assert tx.project.rule_template == "temporary" and 42 in tx.project.layers
    _check(tx)
    inner = tx.begin()
    tx.append_records([
        ("ATTR", sid, None),
        ("COMPONENT", component.comp_id, None),
        ("PAD", "hole", None),
        ("LAYER_PHYS", '["LAYER_PHYS",42]', None),
    ])
    _check(tx)
    tx.rollback(inner)
    _check(tx)
    tx.rollback(outer)
    assert tx.project == original
    _check(tx)


@pytest.mark.parametrize("ending", [b"", b"|", b"|\n", b"|\r\n"])
def test_append_to_earlier_document_preserves_native_header_and_other_board(tx, ending):
    board = tx.project.pcb_doc_uuid
    original = tx.epcb2_path.read_bytes()
    header = original.splitlines()[tx.project.pcb_start_line - 1]
    other = header.replace(board.encode(), b"f0f0f0f0f0f0f0f0")
    other_line = serialize_v3_record("LINE", "test", 100000, _line("OTHER")).encode()
    tx.epcb2_path.write_bytes(original + b"|\n" + other + b"\n" + other_line + ending)
    cp = tx.begin()
    tx.append_records([("LINE", "test", _line("TARGET"))])
    assert tx.epcb2_path.read_bytes().splitlines().count(header) == 2
    copy = tx.record_payload("LINE", "test")
    assert copy["netName"] == "TARGET"
    copy["netName"] = "IGNORED"
    assert tx.project.tracks["test"].net_name == "TARGET"
    assert parse_epcb2(tx.project_dir, pcb_uuid="f0f0f0f0f0f0f0f0").tracks["test"].net_name == "OTHER"
    _check(tx)
    tx.append_records([("LINE", "test", None)])
    assert tx.record_payload("LINE", "test") is None
    _check(tx)
    tx.rollback(cp)
    assert sha256_file(tx.epcb2_path) == cp.sha256_before
    _check(tx)


def test_refresh_detects_same_length_rewrite_and_rejected_batch_is_atomic(tx):
    tx.append_records([("LINE", "test", _line("TEST_A"))])
    tx.epcb2_path.write_bytes(tx.epcb2_path.read_bytes().replace(b"TEST_A", b"TEST_B"))
    assert tx.refresh(force=False).tracks["test"].net_name == "TEST_B"
    digest = sha256_file(tx.epcb2_path)
    with pytest.raises(ValueError):
        tx.append_records([("LINE", "test", None), ("LINE", "bad", {"layerId": "abc"})])
    assert sha256_file(tx.epcb2_path) == digest
    tx.append_records([("NET", json.dumps(["NET", "NEW"]), {})])
    assert "NEW" in tx.project.nets
    _check(tx)


def test_older_checkpoint_replays_exact_log_after_snapshot_eviction(tx):
    initial = tx.begin()
    for i in range(9):
        tx.begin()
        tx.append_records([("LINE", "test", _line(f"NET_{i}"))])
    tx.rollback(initial)
    assert sha256_file(tx.epcb2_path) == initial.sha256_before
    _check(tx)


def test_rollback_rejects_stale_checkpoint_on_different_branch(tx):
    initial = tx.begin()
    tx.append_records([("LINE", "test", _line("BRANCH_A"))])
    stale = tx.begin()
    tx.rollback(initial)
    tx.append_records([("LINE", "test", _line("BRANCH_B")), ("LINE", "extra", _line("EXTRA"))])
    digest = sha256_file(tx.epcb2_path)
    with pytest.raises(ValueError, match="prefix"):
        tx.rollback(stale)
    assert sha256_file(tx.epcb2_path) == digest
    _check(tx)


def test_snapshot_does_not_share_mutable_track_payloads(tx):
    cp = tx.begin()
    track = next(iter(tx.project.tracks.values()))
    track.raw["width"] = track.width = 300
    tx.append_records([("LINE", "test", _line("VCC"))])
    _check(tx)
    tx.rollback(cp)
    _check(tx)
