"""Real saved component attributes and isolated assembly population variants."""
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from physpcb.agent.decoupling import apply_plan, plans, spec_for_plan, validate_decoupling, verify_plan
from physpcb.parser import parse_epcb2
from physpcb.physics.pdn_materials import resolve_capacitor
from physpcb.project_config import load_project_config
from physpcb.tx_engine import HardwareTransactionManager, sha256_file

ROOT = Path(__file__).resolve().parents[1]
PROJECT = ROOT / "cases/case5_official_4layer_ai_board/project"


def _config():
    config = load_project_config(PROJECT, ROOT / "docs/physpcb.case5.json")
    options = dict(sites=["C5", "C2"], values_f=[2.2e-6], allow_dnp=True, allow_relocate=True)
    config.optimization = replace(config.optimization, decoupling=options)
    return config


def _snap(board):
    c5 = board.component_by_designator("C5")
    loop = NS(cap_id=c5.comp_id, power_net="5V", ic_power_pad_xy=(2289, -1300), ic_gnd_pad_xy=(2300, -1300))
    return NS(loop_return=NS(decoupling_loops=[loop]))


def test_component_attributes_round_trip_and_population(tmp_path):
    cfg = _config()
    tx = HardwareTransactionManager.create_sandbox(PROJECT, tmp_path / "assembly", lock=cfg.lock)
    original = next(PROJECT.rglob("*.epcb2"))
    digest = sha256_file(original)
    cp = tx.begin()
    cfg.power_spec.pdn_model = {"capacitors": {"C5": {"part_number": "old", "esr_ohm": 0.02}}}
    choices = plans(tx.project, cfg, _snap(tx.project))
    assert any(c.get("move") and c["capacitance_f"] == 2.2e-6 for p in choices for c in p["changes"])
    pair = next(p for p in choices if len(p["changes"]) == 2 and p["changes"][1]["dnp"]
                and not p["changes"][0]["dnp"] and "move" not in p["changes"][0])
    assert apply_plan(tx, pair) == 2
    assert tx.verify_lock_integrity(cp)[:2] == (True, 0.0)
    parsed = parse_epcb2(tx.epcb2_path)
    verify_plan(parsed, pair)
    c5 = parsed.component_by_designator("C5")
    assert resolve_capacitor(c5, 5, {})[1]["nominal_f"] == pytest.approx(2.2e-6)
    assert parsed.component_by_designator("C2").attrs["PhysPCB DNP"] == "yes"
    spec = spec_for_plan(cfg.power_spec, pair)
    assert spec.pdn_model["dnp"] == ["C2"]
    assert spec.pdn_model["capacitors"]["C5"] == {"capacitance_f": 2.2e-6}
    assert cfg.power_spec.pdn_model["capacitors"]["C5"]["part_number"] == "old"
    cfg.power_spec = spec
    populate = next(p for p in plans(parsed, cfg, _snap(parsed)) if len(p["changes"]) == 1
                    and p["changes"][0]["designator"] == "C2" and p["changes"][0]["capacitance_f"] < 1e-6)
    assert not populate["changes"][0]["dnp"]
    assert apply_plan(tx, populate) == 1
    verify_plan(parse_epcb2(tx.epcb2_path), populate)
    with pytest.raises(ValueError, match="mismatch"):
        verify_plan(parse_epcb2(tx.epcb2_path), pair)
    assert sha256_file(original) == digest


def test_batch_rollback_respects_locks(tmp_path):
    cfg = _config()
    tx = HardwareTransactionManager.create_sandbox(PROJECT, tmp_path / "assembly", lock=cfg.lock)
    choices = plans(tx.project, cfg, _snap(tx.project))
    pair = next(p for p in choices if len(p["changes"]) == 2)
    digest = sha256_file(tx.epcb2_path)
    cfg.lock.locked_designators.append("C2")
    with pytest.raises(ValueError, match="Locked"):
        apply_plan(tx, pair)
    assert sha256_file(tx.epcb2_path) == digest
    with pytest.raises(ValueError, match="Locked"):
        plans(tx.project, cfg, _snap(tx.project))


@pytest.mark.parametrize("raw", [{"sites": []}, {"sites": ["C5", "c5"], "allow_dnp": True},
                                  {"sites": ["C5"], "values_f": [0]}, {"sites": ["C5"], "allow_dnp": 1}])
def test_rejects_bad_sites(raw):
    with pytest.raises(ValueError):
        validate_decoupling(raw)
