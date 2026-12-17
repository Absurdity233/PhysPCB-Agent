"""Tests for the frozen unfamiliar real-PCB holdout benchmark suite."""
from __future__ import annotations

from dataclasses import asdict, replace
from hashlib import sha256
from io import BytesIO
import importlib.util
import json
from pathlib import Path
import pytest

from physpcb.agent.ablation import _digest
from physpcb.models import ComponentModel, LAYER_TOP, PadModel, PcbProjectModel, PowerSpec
from physpcb.project_config import ProjectConfig, load_project_config

ROOT = Path(__file__).resolve().parents[1]
HOLDOUT_DIR = ROOT / "docs" / "holdout"


def _load_holdout_module():
    spec = importlib.util.spec_from_file_location("holdout_bench", ROOT / "scripts" / "holdout_bench.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _synthetic_board_and_cfg():
    pads_u1 = [
        PadModel(pad_id="U1:1", component_id="U1", designator="U1", num="1", net_name="3V3", layer_id=LAYER_TOP, x=100.0, y=100.0, width=20.0, height=20.0),
        PadModel(pad_id="U1:2", component_id="U1", designator="U1", num="2", net_name="GND", layer_id=LAYER_TOP, x=140.0, y=100.0, width=20.0, height=20.0),
    ]
    pads_u2 = [
        PadModel(pad_id="U2:1", component_id="U2", designator="U2", num="1", net_name="3V3", layer_id=LAYER_TOP, x=500.0, y=100.0, width=20.0, height=20.0),
        PadModel(pad_id="U2:2", component_id="U2", designator="U2", num="2", net_name="GND", layer_id=LAYER_TOP, x=540.0, y=100.0, width=20.0, height=20.0),
    ]
    board = PcbProjectModel(
        project_dir=".",
        epcb2_path="synthetic.epcb2",
        components={
            "U1": ComponentModel(comp_id="U1", designator="U1", value="", device_name="", device_uuid="", footprint_uuid="", footprint_name="", lcsc_part="", jlc_part_class="", x=120.0, y=100.0, angle=0.0, layer_id=LAYER_TOP, pads=pads_u1),
            "U2": ComponentModel(comp_id="U2", designator="U2", value="", device_name="", device_uuid="", footprint_uuid="", footprint_name="", lcsc_part="", jlc_part_class="", x=520.0, y=100.0, angle=0.0, layer_id=LAYER_TOP, pads=pads_u2),
        },
    )
    cfg = load_project_config(ROOT, HOLDOUT_DIR / "rs485.json")
    assert cfg is not None
    spec = PowerSpec(
        net_name="3V3",
        source_designator="U1",
        source_pin="1",
        source_return={"designator": "U1", "pin": "2"},
        loads=[{"designator": "U2", "pin": "1", "current_a": 0.5, "return_pad": {"designator": "U2", "pin": "2"}}],
        nominal_voltage_v=3.3,
        max_drop_mv=100.0,
        max_temp_rise_c=30.0,
    )
    lock = replace(cfg.lock, locked_designators=["U1", "U2"])
    return board, replace(cfg, power_spec=spec, lock=lock)


@pytest.mark.parametrize("policy,expected", [("raw", b"line\n"), ("crlf", b"line\r\n")])
def test_fetch_requires_exact_pinned_bytes_and_publishes_only_complete_snapshots(
        tmp_path, monkeypatch, policy, expected):
    hb = _load_holdout_module()
    dst = tmp_path / "board"
    digest = sha256(expected).hexdigest()
    pin = dict(repository="org/board", commit="abc", subdir="eda", checkout_eol=policy,
               files={"first.txt": digest, "sub/second.txt": digest})
    responses = iter((b"line\n", b"changed\n", b"line\n", b"line\n"))
    monkeypatch.setattr(hb, "urlopen", lambda *a, **kw: BytesIO(next(responses)))
    with pytest.raises(ValueError, match="Unexpected bytes"):
        hb.fetch(pin, dst)
    assert not dst.exists()
    hb.fetch(pin, dst)
    assert (dst / "sub/second.txt").read_bytes() == expected
    with pytest.raises(FileExistsError):
        hb.fetch(pin, dst)


@pytest.mark.parametrize("extra, workers", [([], 1), (["--seed-workers", "3"], 3)])
def test_resume_handles_unstarted_boards_without_reusing_missing_receipts(tmp_path, monkeypatch, extra, workers):
    hb = _load_holdout_module()
    manifest = json.loads((HOLDOUT_DIR / "manifest.json").read_text(encoding="utf-8"))
    names = list(manifest["boards"])
    (tmp_path / "sources" / names[0]).mkdir(parents=True)
    (tmp_path / f"run-{names[0]}").mkdir()
    downloads, calls = [], {}
    monkeypatch.setattr(hb, "fetch", lambda pin, dst: downloads.append(dst.name))
    monkeypatch.setattr(hb, "evaluate", lambda name, src, out, manifest, resume, *, seed_workers:
                        (calls.update({name: (resume, seed_workers)}) or {"methods": {}}))
    monkeypatch.setattr("sys.argv", ["holdout_bench", "--out", str(tmp_path), "--resume", *extra])
    hb.main()
    assert downloads == names[1:]
    assert calls == {name: (i == 0, workers) for i, name in enumerate(names)}


def test_frozen_holdout_manifest_and_configs_match_hashes_with_zero_experience():
    manifest = json.loads((HOLDOUT_DIR / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["schema"] == 1
    assert manifest["seeds"] == [17, 29, 41]
    boards = manifest["boards"]
    assert len(boards) >= 6
    topologies = {pin["topology"] for pin in boards.values()}
    assert len(topologies) >= 5
    uuids = [pin["pcb_uuid"] for pin in boards.values()]
    assert len(set(uuids)) == len(uuids)

    for name, pin in boards.items():
        cfg_path = HOLDOUT_DIR / f"{name}.json"
        assert cfg_path.exists(), f"Missing frozen config for {name}"
        cfg = load_project_config(ROOT, cfg_path)
        assert isinstance(cfg, ProjectConfig)
        assert cfg.pcb_uuid == pin["pcb_uuid"]
        assert not cfg.optimization.exploration.get("experience"), f"Holdout {name} must not use experience"
        settings = asdict(cfg)
        settings.pop("path")
        assert _digest(settings) == pin["config_sha256"], f"Config digest drift on {name}"
        assert len(pin["files"]) >= 1
        assert pin["pcb_file"] in pin["files"]
        assert pin["files"][pin["pcb_file"]] == pin["pcb_sha256"]


def test_holdout_port_checks_and_all_four_hard_negative_controls():
    hb = _load_holdout_module()
    board, cfg = _synthetic_board_and_cfg()
    measured = hb.check_ports(board, cfg)
    assert set(measured) == {"U1.1", "U1.2", "U2.1", "U2.2"}

    rejected = hb.controls(board, cfg)
    assert set(rejected) == {"source", "loads", "load_current", "return"}
    for info in rejected.values():
        assert info["signed_off"] is False
        assert info["error"]

    # Unlocked source component must also fail closed
    unlocked_cfg = replace(cfg, lock=replace(cfg.lock, locked_designators=["U2"]))
    with pytest.raises(ValueError, match="unlocked"):
        hb.check_ports(board, unlocked_cfg)


def test_holdout_audit_run_enforces_no_experience_and_classifies_three_outcomes():
    hb = _load_holdout_module()
    pin = {"pcb_uuid": "deadbeef", "pcb_sha256": "a" * 64, "project_sha256": "b" * 64}
    corners = ["nominal", "peak_thin"]

    def _arm(mode, verified, passed, failed, failure_code=None):
        return {
            "mode": mode,
            "provider": None,
            "retrieved": [],
            "llm_decisions": 0,
            "fallback_count": 0,
            "input_sha256": pin["pcb_sha256"],
            "output_sha256": "c" * 64,
            "comparable": True,
            "state": "COMPLETED",
            "offline_passed": passed,
            "failed": failed,
            "selected": "cand_1" if passed else "original",
            "worst": {"drop_mv": 12.5, "temp_c": 2.1},
            "disturbance": {"changed_copper_mm2": 1.2, "via_changes": 2},
            "pdn_ratio": None,
            "corners": [
                {"name": c, "verified": verified, "dfm": 0 if passed else 2, "impedance": 0, "failure_code": failure_code}
                for c in corners
            ],
        }

    run = {
        "memory_sha256": [],
        "signed_off": False,
        "official_drc": "not_requested",
        "search_seed": 17,
        "pcb_uuid": pin["pcb_uuid"],
        "original_sha256": pin["pcb_sha256"],
        "project_sha256": pin["project_sha256"],
        "config_sha256": "cfg123",
        "benchmark_sha256": "fp123",
        "arms": [
            _arm("rules", True, False, ["dfm"]),
            _arm("hybrid", True, True, []),
            _arm("bayesian", True, True, []),
            _arm("nsga2", False, False, ["physics_unverified"], "NET_OPEN"),
            _arm("autonomous", True, True, []),
        ],
    }

    rows = hb.audit_run(run, pin, 17, "fp123", "cfg123", corners)
    assert rows["rules"]["state"] == "REJECTED"
    assert rows["hybrid"]["state"] == "OFFLINE_PASS"
    assert rows["nsga2"]["state"] == "PHYSICS_UNVERIFIED"
    assert rows["nsga2"]["errors"] == ["NET_OPEN"]

    # Experience leakage must be rejected
    leaked = dict(run, memory_sha256=["x" * 64])
    with pytest.raises(ValueError, match="Leaked experience"):
        hb.audit_run(leaked, pin, 17, "fp123", "cfg123", corners)

    # Experience transfer payload must be rejected
    leaked_et = dict(run, experience_transfer={"entries": []})
    with pytest.raises(ValueError, match="Leaked experience"):
        hb.audit_run(leaked_et, pin, 17, "fp123", "cfg123", corners)

    # Claiming signed_off on offline holdout must be rejected
    bad_signoff = dict(run, signed_off=True)
    with pytest.raises(ValueError, match="Leaked experience"):
        hb.audit_run(bad_signoff, pin, 17, "fp123", "cfg123", corners)


def test_holdout_results_summary_if_present_matches_manifest_and_zero_leakage():
    summary_path = HOLDOUT_DIR / "results-summary.json"
    if not summary_path.exists():
        pytest.skip("results-summary.json not generated yet")
    manifest = json.loads((HOLDOUT_DIR / "manifest.json").read_text(encoding="utf-8"))
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    assert summary["seeds"] == manifest["seeds"]
    assert set(summary["boards"]) == set(manifest["boards"])
    outcome_classes = set()
    for name, pin in manifest["boards"].items():
        rec = summary["boards"][name]
        assert rec["pcb_uuid"] == pin["pcb_uuid"]
        assert rec["original_sha256"] == pin["pcb_sha256"]
        assert rec["config_sha256"] == pin["config_sha256"]
        assert rec["memory_sha256"] == []
        assert rec["signed_off"] is False
        assert rec["official_drc"] == "not_requested"
        assert set(rec["rejected_controls"]) == {"source", "loads", "load_current", "return"}
        assert len(rec["receipts"]) == len(manifest["seeds"])
        for mode_data in rec["methods"].values():
            for trial in mode_data["trials"]:
                outcome_classes.add(trial["state"])
    assert outcome_classes == {"OFFLINE_PASS", "REJECTED", "PHYSICS_UNVERIFIED"}
