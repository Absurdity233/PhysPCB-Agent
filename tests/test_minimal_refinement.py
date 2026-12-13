"""Minimum-change selection, retained geometry and upstream handoff."""
from dataclasses import replace
import json
from pathlib import Path

import pytest

from physpcb.agent.disturbance import measure, select
from physpcb.agent.optimizer import optimize_project
from physpcb.agent.search_experience import load_memory, remember
from physpcb.mcp_server import call_tool
from physpcb.models import PcbProjectModel, TrackModel, PowerSpec
from physpcb.project_config import load_project_config
from physpcb.tx_engine import sha256_file


ROOT = Path(__file__).resolve().parents[1]
PROJECT = ROOT / "cases/case3_narrow_corridor_rollback/project"
CONFIG = ROOT / "docs/physpcb.case3.json"


def test_copper_delta_is_physical_and_partitioned():
    track = TrackModel("t", 0, "V", 1, 0, 0, 100, 0, 10)
    base = PcbProjectModel("", "", tracks={"t": track})
    reverse = replace(track, start_x=100, end_x=0, line_id="r")
    dup = replace(base, tracks={"t":track,"r":reverse})
    assert measure(base, dup)["cost"] == 0
    for other in (replace(reverse, layer_id=2), replace(reverse, net_name="A")):
        d = measure(base, replace(base,tracks={"r":other}))
        assert d["retained_pct"] == 0
        assert d["removed_copper_mm2"] == d["added_copper_mm2"] > 0
    wide = replace(base,tracks={"t":replace(track, width=20)})
    widened = measure(base, wide)
    assert widened["retained_pct"] == 100
    assert widened["added_copper_mm2"] > 0
    assert measure(wide,base)["cost"] == pytest.approx(2*widened["cost"])


def test_compliance_beats_cost_and_cost_beats_excess_margin():
    def row(key, cost, drop):
        return dict(id=key, disturbance=dict(cost=cost), objectives=dict(drop_mv=drop,temp_c=5),
                    eligible=True, file_verified=True, fidelity="full", edits=1, reasons=[],
                    corners=[dict(verified=True, within_limits=drop <= 50, dfm=0, impedance=0,
                                  element_violations=[])])
    orig, small, large = row("original",0,60), row("small",3,45), row("large",7,15)
    spec = PowerSpec("V")
    assert select([orig,large,small],orig,spec)[0] is small
    for bad in (dict(fidelity="adaptive"),dict(file_verified=False),dict(pdn_required=True)):
        assert select([orig,large,dict(small,**bad)],orig,spec)[0] is large
    assert select([orig],orig,spec)[1]["outcome"] == "REFUSED"
    orig["corners"][0]["within_limits"] = True
    assert select([orig,small],orig,spec)[1]["outcome"] == "ALREADY_COMPLIANT"


def test_refusal_keeps_snapshot_and_skips_official(tmp_path):
    config = load_project_config(PROJECT, CONFIG)
    config.lock.locked_nets.append(config.power_spec.net_name)
    data = optimize_project(PROJECT,tmp_path/"locked",config,autonomous=True,verify_cli=True,bridge=object())
    assert data["decision"]["outcome"] == "REFUSED"
    assert data["decision"]["advice"] and data["selected"] == "original"
    assert not data["delivery"]["signed_off"] and data["status"] == "UNVERIFIED"
    assert data["original_sha256"] == data["best_sha256"]
    assert data["exploration"]["agent"]["events"][-1]["phase"] == "delivery"


def test_inspect_to_mcp_handoff_and_transferable_memory(tmp_path):
    def invoke(name, args):
        return json.loads(call_tool(name,args)["content"][0]["text"])
    args = dict(project_path=str(PROJECT), config_path=str(CONFIG))
    inspected = invoke("inspect_project",args)
    args.update(expected_sha256=inspected["sha256"], expected_pcb_uuid=inspected["pcb_uuid"],
                output_dir=str(tmp_path/"run"),autonomous=True,handoff=True,verify_cli=False,
                memory_dir=str(tmp_path/"memory"))
    for key in ("expected_sha256","expected_pcb_uuid"):
        bad = dict(args, output_dir=str(tmp_path/key))
        bad[key] = "0"*len(args[key])
        with pytest.raises(ValueError, match="mismatch"):
            invoke("heal_pcb",bad)
    summary = invoke("heal_pcb",args)
    assert not summary["can_release"] and summary["delivery"]["offline_passed"]
    assert summary["decision"]["outcome"] == "REPAIRED"
    assert sha256_file(inspected["epcb2_path"]) == summary["original_sha256"]
    assert "最小扰动精修" in Path(summary["report_path"]).read_text(encoding="utf-8")
    memory = tmp_path/"memory"
    record, = load_memory(memory, 8)
    assert not remember(memory, record)
    assert inspected["pcb_uuid"] not in json.dumps(record)
    assert not remember(memory, dict(record,wins=[]))
    assert load_memory(memory,0) == []
    assert summary["decision"]["delivered_disturbance"] == summary["decision"]["disturbance"]
    with pytest.raises(ValueError, match="outside"):
        optimize_project(PROJECT, tmp_path/"other", load_project_config(PROJECT,CONFIG),
                         autonomous=True,memory_dir=PROJECT/"memory")
