"""Run the release regressions in fresh sandboxes. See docs/RELEASE_AUDIT.md."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from importlib.metadata import version
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from xml.etree import ElementTree

import physpcb
from physpcb.agent.ablation import _digest, compare_repeated
from physpcb.agent.delivery_checkpoint import settings, solver_digest
from physpcb.agent.optimizer import _hashes, optimize_project
from physpcb.agent.pair_review import pair_review
from physpcb.agent.runtime import _official_drc_passed, run_healing_loop
from physpcb.agent.seed_checkpoint import _tree_digest, write_atomic_text
from physpcb.certificate import verify_signoff_certificate, write_signoff_certificate
from physpcb.lceda_bridge import LcedaBridge
from physpcb.parser import parse_epcb2
from physpcb.project_config import load_project_config
from physpcb.tx_engine import sha256_file

if __package__:
    from . import holdout_bench as holdout
else:
    import holdout_bench as holdout

ROOT = Path(__file__).resolve().parents[1]
CASE3 = ROOT / "cases/case3_narrow_corridor_rollback/project"
HOLDOUTS = ("example_car", "aht20")
REPORT = "release-audit.json"


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def save(path, data):
    write_atomic_text(path, json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2) + "\n")


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def fingerprints():
    files = [ROOT / "pyproject.toml", ROOT / "scripts/release_inputs.json"]
    for pattern in ("scripts/*.py", "tests/**/*.py", "src/physpcb/**/*.py",
                    "docs/physpcb.*.json", "docs/holdout/*.json"):
        files.extend(ROOT.glob(pattern))
    return dict(source_sha256=_digest({p.relative_to(ROOT).as_posix(): sha256_file(p) for p in files}),
                solver_sha256=solver_digest(), cases_sha256=_tree_digest(ROOT / "cases"),
                version=physpcb.__version__, installed_version=version("physpcb-agent"))


def check_inputs(projects, pins):
    result = {}
    for name, src in projects.items():
        pin = pins[name]
        config = ROOT / "docs" / pin["config"] if "config" in pin else holdout.FROZEN / f"{name}.json"
        require(src.is_dir(), f"Missing project {name} in {src.parent}")
        cfg = load_project_config(src, config)
        record = dict(pcb_uuid=cfg.pcb_uuid, project_sha256=_digest(_hashes(src)),
                      config_sha256=_digest(settings(cfg)))
        require(all(pin[k] == v for k, v in record.items()), f"{name} input or configuration changed")
        result[name] = record
    return result


def run_json(out, name, *args):
    path = out / f"{name}.json"
    with path.open("xb") as stream:
        subprocess.run([sys.executable, "-X", "utf8", *args], cwd=ROOT, stdout=stream, check=True)
    return read(path)


def tests(out):
    xml = out / "pytest.xml"
    with (out / "pytest.log").open("xb") as stream:
        subprocess.run([sys.executable, "-X", "utf8", "-m", "pytest", "-v", "-k", "not test_live_cli",
                        f"--junitxml={xml}"], cwd=ROOT, env=dict(os.environ, PYTEST_ADDOPTS=""),
                       stdout=stream, stderr=subprocess.STDOUT, check=True)
    cases = ElementTree.parse(xml).findall(".//testcase")
    require(cases and not any(c.find(k) is not None for c in cases for k in ("failure", "error", "skipped")),
            "Offline tests missing, skipped or failed")
    return dict(passed=len(cases))


def showcase(out):
    data = run_json(out, "build", "scripts/build_showcase_and_facts.py", "--work-dir", str(out / "build"))
    require(data["version"] == physpcb.__version__ and data["selftest_score"] == "20/20"
            and data["bench_score"] == "5/5" and data["validation_ok"] is True, "Incomplete showcase")
    docs = out / "documents"
    docs.mkdir()
    for name in ("FACTS.md", "index.html", "multiphysics-validation.json"):
        shutil.copyfile(ROOT / "docs" / name, docs / name)
        require(sha256_file(docs / name) == data["document_sha256"][name], f"{name} changed after build")
    return {k: data[k] for k in ("bench_score", "thermal_ok", "spice_ok", "document_sha256")}


def certificate(out, config):
    run = run_healing_loop(CASE3, out / "healed", config.power_spec, config.lock,
                           expected_pcb_uuid=config.pcb_uuid, validate_v3_format=False, **config.runtime_options)
    path = write_signoff_certificate(run, out / "signoff-certificate.json")
    board = parse_epcb2(out / "healed", pcb_uuid=config.pcb_uuid)
    proof = verify_signoff_certificate(path, board.epcb2_path)
    ids = read(path)["fingerprints"]
    original = parse_epcb2(CASE3, pcb_uuid=config.pcb_uuid)
    require(proof["digest_valid"] and proof["file_hash_valid"] and ids["pcb_uuid"] == config.pcb_uuid
            and ids["epcb2_before_sha256"] == sha256_file(original.epcb2_path)
            and ids["lock_displacement_mm"] == 0, "Certificate or PCB identity mismatch")
    return dict(**proof, **ids)


def check_batch(name, batch, limits, seeds):
    require(batch["complete"] and batch["reused_seeds"] == seeds and batch["seeds"] == seeds
            and batch["signed_off"] is False and batch["official_drc"] == "not_requested",
            f"{name} failed seed replay")
    arms = {arm["mode"]: arm for arm in batch["arms"]}
    require(set(arms) == set(holdout.MODES) and len(batch["arms"]) == len(arms),
            f"{name} missing or duplicate search methods")
    for mode, arm in arms.items():
        require(arm["comparable_seeds"] == len(seeds) and [r["seed"] for r in arm["seeds"]] == seeds,
                f"{name} incomplete {mode}")
        for row in arm["seeds"]:
            if name == "aht20" and mode == "rules":
                require(row["offline_passed"] is False and row["failed"] == ["dfm"]
                        and (row["worst"] or {}).get("drop_mv") is not None
                        and row["worst"]["dfm"] > 0, "Expected verified DFM rejection")
            elif mode != "rules":
                checks = row["design_limits"]
                if name == "aht20":
                    require(row["selected"] not in (None, "original") and not row["failed"]
                            and (row["worst"] or {}).get("dfm") == 0
                            and row["disturbance"]["moved_components"] == row["disturbance"]["via_changes"] == 0,
                            f"{mode} did not clear DFM on the USB-C board")
                require(row["offline_passed"] is True and checks["passed"] is True
                        and set(checks["checks"]) == set(limits)
                        and all(c["verified"] and c["passed"] and c["actual"] <= c["limit"]
                                for c in checks["checks"].values()), f"{name} {mode} missed design limits")
    return dict(passed={mode: arm["passed_seeds"] for mode, arm in arms.items()},
                design_limits=limits, reused_seeds=batch["reused_seeds"], runs=batch["runs"])


def polygon_control(src, config):
    """Strip the actual USB-C source contour in memory. No input file is written."""
    from physpcb.copper import pad_shape
    from physpcb.physics.ir_drop import solve_ir_drop

    board = parse_epcb2(src, pcb_uuid=config.pcb_uuid)
    spec = config.power_spec
    pads = [p for p in board.all_pads() if (p.designator, p.num) == (spec.source_designator, spec.source_pin)]
    require(len(pads) == 1 and pads[0].net_name == spec.net_name and pads[0].polygon_rings,
            "Expected one polygon source")
    area = pad_shape(pads[0]).area
    require(area > 0, "USB-C source contour could not be resolved")
    pads[0].polygon_rings = ()
    broken = solve_ir_drop(board, spec, lock=config.lock)
    code = broken.diagnostics.get("code")
    require(not broken.connectivity_verified and code == "POWER_SOURCE_UNRESOLVED",
            "Unresolved polygon accepted as a source")
    return dict(source_area_mil2=area, missing_contour=code)


def paired(out, name, src, config, manifest):
    folder = out / name
    seeds = manifest["seeds"]
    if name in HOLDOUTS:
        result = holdout.evaluate(name, src, folder, manifest, False, seed_workers=2)
        save(out / f"{name}.result.json", result)
        for mode, method in result["methods"].items():
            expected = "REJECTED" if name == "aht20" and mode == "rules" else "OFFLINE_PASS"
            require(all(t["state"] == expected for t in method["trials"]),
                    f"{name} {mode} holdout outcome changed")
    else:
        compare_repeated(src, folder, config, seeds=seeds, seed_workers=2)
    first = read(folder / "repeated-ablation.json")
    compare_repeated(src, folder, config, seeds=seeds, resume=True)
    resumed = read(folder / "repeated-ablation.json")
    require(first["reused_seeds"] == [] and dict(first, reused_seeds=seeds) == resumed,
            f"{name} paired summaries changed during resume")
    checked = check_batch(name, resumed, config.optimization.design_limits, seeds)
    if name == "aht20":
        checked["polygon_control"] = polygon_control(src, config)
    return checked


def check_official(result, uuid, positive):
    proof, gate = result["official"], result["delivery"]
    require(gate["offline_passed"] is True and result["pcb_uuid"] == proof["pcb_uuid"] == uuid,
            "Official verification did not reach the intended PCB")
    selected = next(c for c in result["candidates"] if c["id"] == result["selected"])
    require(selected["lock_displacement_mm"] == 0, "Lock displacement")
    board = parse_epcb2(result["best_project"], pcb_uuid=uuid)
    digest = sha256_file(board.epcb2_path)
    require(digest == result["best_sha256"] and _hashes(Path(result["best_project"])) == result["best_files"],
            "Delivered files changed")
    phases = [proof["rebuild"], proof["reopen"]]
    if positive:
        require(gate["signed_off"] is True and gate["official_drc"] == proof["status"] == "passed"
                and proof["post_save_verified"] is True and proof["files_stable"] is True
                and proof["format_valid"] is True and digest == proof["verified_epcb2_sha256"]
                and all(_official_drc_passed(r, uuid) for r in phases), "Missing positive sign-off evidence")
    else:
        require(gate["signed_off"] is False and gate["official_drc"] == proof["status"] == "failed"
                and proof["post_save_verified"] is False
                and all(r["pcb_uuid"] == uuid and r["cli_connected"] is True and r["drc_state"] == "failed"
                        and r["passed_all"] is False and type(r["failed_items"]) is int and r["failed_items"] == 0
                        and type(r["total_drc_errors"]) is int and r["total_drc_errors"] > 0 for r in phases),
                "Expected a real DRC rejection on both checks")
    return dict(pcb_uuid=uuid, delivery=gate, best_sha256=digest, best_project=result["best_project"],
                rebuild_errors=phases[0]["total_drc_errors"], reopen_errors=phases[1]["total_drc_errors"],
                changed_files=proof["changed_files"], lock_displacement_mm=selected["lock_displacement_mm"])


def check_envmon(result, cfg):
    proof = check_official(result, cfg.pcb_uuid, True)
    selected = next(c for c in result["candidates"] if c["id"] == result["selected"])
    route = selected.get("pair_route")
    require(selected["strategy"] == "pair_route" and route and route["pair"] == "USB_DM/USB_DP",
            "Missing differential pair repair")
    saved = parse_epcb2(result["best_project"], pcb_uuid=cfg.pcb_uuid)
    review = pair_review(saved, route, cfg)
    require(review == result.get("pair_review") and review["skew_mm"] < 0.0001
            and route["wide_gap_mil"] >= route["clearance_mil"] >= 6
            and any(s["layer"] == route["layer"] and s["width_mil"] == route["trunk_width_mil"]
                    and s["overlap_mil"] >= route["parallel_mil"] - 0.001
                    and 81 <= s["estimated_ohm"] <= 99 for s in review["parallel_sections"]),
            "Saved differential route failed geometry check")
    corners = result["official"]["verified_corners"]
    require([c["name"] for c in corners] == [c.name for c in cfg.optimization.corners]
            and all(c["verified"] and c["within_limits"] and c["dfm"] == c["return_path_violations"] == 0
                    and any(i["net"] == route["pair"] and 81 <= i["measured_ohm"] <= 99
                            for i in c["impedance_checks"]) for c in corners),
            "Missing envmon saved corner checks")
    limits = result["official"]["design_limits"]["checks"]
    require(limits["max_changed_copper_mm2"]["actual"] <= 60 and limits["max_via_changes"]["actual"] <= 16,
            "Saved envmon exceeds frozen budgets")
    return dict(proof, design_limits=limits, skew_mm=review["skew_mm"], route=route,
                parallel_sections=review["parallel_sections"],
                impedance_checks={c["name"]: c["impedance_checks"] for c in corners})


def official(out, sources, pins):
    bridge = LcedaBridge()
    doctor = bridge.doctor()
    value = (doctor.data or {}).get("value") or {}
    require(doctor.ok and value.get("connected") is True, "Official CLI unavailable")
    robot = (sources or out / "sources") / "robot_power"
    if sources is None:
        holdout.fetch(pins["robot_power"], robot)
    inputs = check_inputs({"robot_power": robot}, pins)
    cfg = load_project_config(robot, ROOT / "docs" / pins["robot_power"]["config"])
    evidence = dict(bridge_version=value.get("bridgeVersion"), inputs=inputs)
    print("Official verification: robot_power", flush=True)
    initial = optimize_project(robot, out / "robot", cfg, autonomous=True, bridge=bridge)
    evidence["robot"] = check_official(initial, cfg.pcb_uuid, True)
    digest = initial["delivery_checkpoint"]["sha256"]
    print("Official verification: resume delivery", flush=True)
    retry = optimize_project(robot, out / "retry", cfg, bridge=bridge, resume_delivery=out / "robot",
                             expected_checkpoint_sha256=digest)
    receipt = retry["delivery_checkpoint"]
    require(receipt["resumed_from_sha256"] == digest and receipt["search_reused"] is True
            and retry["telemetry"]["timings_s"]["search_s"] == 0
            and retry["selected"] == initial["selected"] and retry["search_rounds"] == initial["search_rounds"]
            and retry["official"]["original_candidate_sha256"] == initial["official"]["original_candidate_sha256"],
            "Delivery retry did not reuse the same search")
    evidence["retry"] = dict(check_official(retry, cfg.pcb_uuid, True), checkpoint=receipt,
                             search_s=retry["telemetry"]["timings_s"]["search_s"])
    print("Official verification: interrupt and resume Case 3 before rejection", flush=True)
    negative_cfg = load_project_config(CASE3, ROOT / "docs/physpcb.case3.json")
    stopped = out / "interrupted"

    class StopAtFirstSolve(Exception):
        pass

    def interrupt(event):
        if event["phase"] == "full":
            raise StopAtFirstSolve

    try:
        optimize_project(CASE3, stopped, negative_cfg, autonomous=True, bridge=bridge,
                         checkpoint_search=True, on_event=interrupt)
    except StopAtFirstSolve:
        require(not (stopped / "delivery-checkpoint.json").exists(), "Expected a mid-search interruption")
    else:
        raise ValueError("Did not exercise mid-search recovery")
    before = _tree_digest(stopped)
    checkpoint = sha256_file(stopped / "search-checkpoint.json")
    negative = optimize_project(CASE3, out / "negative", negative_cfg, bridge=bridge,
                                resume_search=stopped, expected_checkpoint_sha256=checkpoint)
    resumed = negative["search_checkpoint"]
    require(resumed["resumed_from_sha256"] == checkpoint and resumed["reused"]["full"] == 1
            and _tree_digest(stopped) == before, "Search recovery changed the interrupted run")
    evidence["case3"] = dict(check_official(negative, negative_cfg.pcb_uuid, False), search_checkpoint=resumed)
    print("Official verification: USB-C multi-corner DFM repair", flush=True)
    usb = (sources or out / "sources") / "aht20"
    usb_cfg = load_project_config(usb, holdout.FROZEN / "aht20.json")
    repaired = optimize_project(usb, out / "aht20-live", usb_cfg, autonomous=True, bridge=bridge)
    selected = next(c for c in repaired["candidates"] if c["id"] == repaired["selected"])
    require(selected["strategy"] == "dfm_repair" and selected["dfm_repair"]["widened"]
            and selected["dfm_repair"]["removed_stubs"] and selected["dfm_repair"]["moved_labels"]
            and selected["disturbance"]["moved_components"] == selected["disturbance"]["via_changes"] == 0
            and all(c["verified"] and c["dfm"] == 0 for c in repaired["verified_corners"]),
            "Missing DFM repair evidence")
    evidence["aht20"] = dict(check_official(repaired, usb_cfg.pcb_uuid, True),
                              repair=selected["dfm_repair"], disturbance=selected["disturbance"])
    print("Official verification: envmon differential routing", flush=True)
    envmon = (sources or out / "sources") / "envmon"
    env_cfg = load_project_config(envmon, holdout.FROZEN / "envmon.json")
    routed = optimize_project(envmon, out / "envmon-live", env_cfg, autonomous=True, bridge=bridge,
                              checkpoint_search=True)
    evidence["envmon"] = check_envmon(routed, env_cfg)
    require(inputs == check_inputs({"robot_power": robot}, pins), "Official verification changed the input")
    return dict(evidence, status="passed")


def run(out, sources, live):
    out, sources = out.resolve(), sources.resolve() if sources else None
    for src in (ROOT / "cases", ROOT / "tests", ROOT / "docs", ROOT / "src", ROOT / "scripts", sources):
        if src:
            require(not out.is_relative_to(src), "Keep audit output separate from sources")
    out.mkdir(parents=True, exist_ok=False)
    report = dict(schema=1, started_utc=datetime.now(timezone.utc).isoformat(), offline_passed=False, ok=False,
                  input_mode="sources" if sources else "fetch", verify_cli=live,
                  official=dict(status="pending" if live else "not_requested"), steps={}, errors={})
    report_path = out / REPORT
    save(report_path, report)
    work = out / "evidence"
    work.mkdir()
    stage = "inputs"
    try:
        report["fingerprints"] = fingerprints()
        require(Path(physpcb.__file__).resolve().parent == ROOT / "src/physpcb"
                and report["fingerprints"]["installed_version"] == physpcb.__version__,
                "Install the current checkout with pip install -e .")
        manifest = read(holdout.FROZEN / "manifest.json")
        pins = {**read(ROOT / "scripts/release_inputs.json"), **manifest["boards"]}
        projects = {"case3": CASE3}
        for name in (*HOLDOUTS, "envmon") if live else HOLDOUTS:
            src = (sources or work / "sources") / name
            if sources is None:
                holdout.fetch(pins[name], src)
            projects[name] = src
        report["inputs"] = check_inputs(projects, pins)
        stage = "selftest"
        data = run_json(work, "selftest", "-m", "physpcb.cli", "selftest")
        require(data["ok"] and data["passed"] == data["total"] == 20, "Physics selftest failed")
        report["steps"]["selftest"] = dict(passed=data["passed"], total=data["total"])
        cfg = load_project_config(CASE3, ROOT / "docs" / pins["case3"]["config"])
        stage = "certificate"
        report["steps"][stage] = certificate(work, cfg)
        stage = "regressions"
        # Only one worker talks to the desktop. Each other task owns a fresh directory.
        with ThreadPoolExecutor(max_workers=6) as pool:
            if live:
                report["official"]["status"] = "running"
                live_job = pool.submit(official, work, sources, pins)
            jobs = {pool.submit(tests, work): "pytest", pool.submit(showcase, work): "showcase"}
            for name in ("case3", *HOLDOUTS):
                config = cfg if name == "case3" else load_project_config(projects[name], holdout.FROZEN / f"{name}.json")
                jobs[pool.submit(paired, work, name, projects[name], config, manifest)] = name
            for job in as_completed(jobs):
                name = jobs[job]
                try:
                    report["steps"][name] = job.result()
                except Exception as exc:
                    report["errors"][name] = f"{type(exc).__name__}: {exc}"
                print(name, report["errors"].get(name, "passed"), flush=True)
                save(report_path, report)
            report["offline_passed"] = not report["errors"]
            save(report_path, report)
            if live:
                stage = "official"
                report["official"] = live_job.result()
    except Exception as exc:
        report["errors"][stage] = f"{type(exc).__name__}: {exc}"
    finally:
        try:
            if "fingerprints" in report:
                require(report["fingerprints"] == fingerprints(), "Source, benchmark or solver changed")
            if "inputs" in report:
                require(report["inputs"] == check_inputs(projects, pins), "Input snapshots changed")
            if "inputs" in report["official"]:
                robot = (sources or work / "sources") / "robot_power"
                require(report["official"]["inputs"] == check_inputs({"robot_power": robot}, pins),
                        "Official board changed after verification")
            for name, digest in report["steps"].get("showcase", {}).get("document_sha256", {}).items():
                require(sha256_file(ROOT / "docs" / name) == digest, f"{name} changed after generation")
            report["evidence_sha256"] = _tree_digest(work)
        except Exception as exc:
            report["errors"]["integrity"] = f"{type(exc).__name__}: {exc}"
            report["offline_passed"] = False
        if live and report["official"]["status"] != "passed":
            report["official"]["status"] = "unverified" if report["official"]["status"] == "running" else "not_run"
        report["finished_utc"] = datetime.now(timezone.utc).isoformat()
        report["ok"] = report["offline_passed"] and not report["errors"] and (
            not live or report["official"]["status"] == "passed")
        save(report_path, report)
    return report


def check(out, expected):
    out = out.resolve()
    path = out / REPORT
    require(sha256_file(path) == expected.lower(), "Release report SHA-256 mismatch")
    report = read(path)
    work = out / "evidence"
    require(report["schema"] == 1 and work.resolve() == work and work.is_dir()
            and report.get("evidence_sha256") == _tree_digest(work),
            "Audit evidence changed")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--sources", type=Path, help="Parent directory of pinned board snapshots")
    mode.add_argument("--fetch", action="store_true", help="Download pinned boards from GitHub")
    mode.add_argument("--check", metavar="SHA256", help="Recheck a previous report and evidence without running tools")
    parser.add_argument("--verify-cli", action="store_true", help="Require live sign-off and rejection controls")
    args = parser.parse_args()
    if args.check is not None and args.verify_cli:
        parser.error("--check cannot request new official verification")
    try:
        result = (check(args.out, args.check) if args.check is not None
                  else run(args.out, args.sources, args.verify_cli))
    except (OSError, KeyError, ValueError) as exc:
        parser.error(str(exc))
    path = args.out / REPORT
    print(json.dumps(dict(report=str(path), sha256=sha256_file(path), ok=result["ok"],
                          offline_passed=result["offline_passed"], official=result["official"]["status"],
                          errors=result["errors"]), ensure_ascii=False, indent=2))
    return int(not result["ok"])


if __name__ == "__main__":
    sys.exit(main())
