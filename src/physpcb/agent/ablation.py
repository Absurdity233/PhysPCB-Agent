"""Compare independent repair agents on a common file-bound offline audit."""
from __future__ import annotations

from dataclasses import asdict, replace
from hashlib import sha256
import json
from pathlib import Path
from time import perf_counter

from physpcb import __version__
from physpcb.agent.disturbance import measure
from physpcb.agent.evaluator import _fingerprint
from physpcb.agent.providers import BUILTIN_PROVIDERS, UnifiedLLMClient
from physpcb.agent.optimizer import (
    _assess, _delivery, _hashes, _pdn_check, _require_locks, _sandbox, optimize_project,
)
from physpcb.agent.robustness import corner_pdn, design_config, verify_design
from physpcb.agent.runtime import run_healing_loop
from physpcb.project_config import load_project_config
from physpcb.topology import compare_topology
from physpcb.tx_engine import HardwareTransactionManager as Tx, sha256_file


def register(sub):
    cmd = sub.add_parser("ablate", help="Compare rule, hybrid and autonomous repair on identical offline checks")
    cmd.add_argument("path", help="Input project directory")
    cmd.add_argument("--config", help="Explicit board and operating requirements")
    cmd.add_argument("--out", required=True, help="New output directory, separate from the input project")
    cmd.add_argument("--providers", help="Comma-separated vendor keys for model and model+search arms")
    cmd.add_argument("--experience", action="append", default=[], metavar="FILE",
                     help="Add separate memory-assisted arms (repeatable)")
    cmd.add_argument("--strict", action="store_true",
                     help="Require every requested arm to run without fallback and pass offline delivery")


def _digest(obj):
    return sha256(json.dumps(obj, sort_keys=True, allow_nan=False).encode()).hexdigest()


class _CountDecisions:
    """Count structured decisions, including exceptions that trigger fallback before DONE."""

    def __init__(self, client):
        self.client = client
        self.spec = client.spec
        self.configured = client.configured
        self.calls = self.successes = 0

    def complete_json(self, *args, **kwargs):
        self.calls += 1
        reply = self.client.complete_json(*args, **kwargs)
        if reply:
            self.successes += 1
        return reply


def _worst(rows):
    if not rows or not all(c["verified"] for c in rows):
        return None
    return {k: max(c[k] for c in rows) for k in ("drop_mv", "temp_c", "dfm", "impedance")}


def _audit(path, expected_sha, selected, config, before, checkpoint, base, require_pdn):
    """Reopen all arms identically, including rule and model-only outputs."""
    files = _hashes(path)
    tx = Tx(path, lock=config.lock, pcb_uuid=config.pcb_uuid)
    if tx.project.pcb_doc_uuid != config.pcb_uuid or sha256_file(tx.epcb2_path) != expected_sha:
        raise ValueError("Board identity changed")
    _require_locks(tx, checkpoint)
    verify_design(tx.project, selected)
    updated = design_config(config, selected)
    row = dict(reasons=[], edits=selected.get("edits", 0))
    check = _assess(tx.project, updated, None, row, base)
    pdn, required = corner_pdn(before, tx.project, config, base, check, file_bound=True,
                              after_config=updated, require=require_pdn)
    _pdn_check(row, pdn, required)
    topology = compare_topology(base.models[0], check.models[0]).summary()
    delivery = _delivery(row, pdn, required, topology)
    disturbance = measure(before, tx.project)
    if _hashes(path) != files:
        raise ValueError("Output changed during verification")
    return dict(output_sha256=expected_sha, offline_passed=delivery["offline_passed"],
                checks=delivery["checks"], failed=delivery["failed"], worst=_worst(row["corners"]),
                pdn_ratio=pdn.get("worst_ratio") if pdn["verified"] else None, disturbance=disturbance,
                corners=[{key: c.get(key) for key in ("name","verified","within_limits","drop_mv","temp_c",
                                                      "dfm","impedance","pdn_ratio","failure_code")}
                         for c in row["corners"]])


def _execute(mode, src, output, config, client, paths):
    if mode in ("rules", "llm"):
        path = output / "healed_project"
        result = run_healing_loop(src, path, config.power_spec, config.lock, llm_client=client,
                                  expected_pcb_uuid=config.pcb_uuid, max_rounds=config.optimization.max_rounds,
                                  verify_with_cli_drc=False, validate_v3_format=False, **config.runtime_options)
        timeline = result.timeline
        answers = sum(s.startswith("llm:") for s in result.planning_sources)
        fallbacks = sum(s.startswith("fallback:") for s in result.planning_sources)
        details = dict(status=result.status, steps=len(timeline),
                       rollbacks=sum(t.status == "ROLLED_BACK" for t in timeline),
                       committed=sum(t.status == "COMMITTED" for t in timeline),
                       llm_decisions=answers, fallback_count=fallbacks)
        return path, result.sha256_after, {}, details
    result = optimize_project(src, output, config, verify_cli=False, autonomous=mode != "hybrid",
                              llm_client=client, experience_paths=paths)
    selected = next(c for c in result["candidates"] if c["id"] == result["selected"])
    search = result["exploration"]
    agent = search.get("agent", {})
    details = dict(status=result["status"], selected=result["selected"], rounds=len(result["search_rounds"]),
                   outcome=result.get("decision", {}).get("outcome"), strategy=selected["strategy"],
                   screening={key: search[key] for key in ("attempted", "coarse","adaptive","full")},
                   llm_decisions=agent.get("llm_decisions", 0), fallback_count=agent.get("fallback_count", 0),
                   retrieved=len(search.get("retrieved", [])))
    return Path(result["best_project"]), result["best_sha256"], selected, details


def _arms(providers, experience):
    yield "rules", None, ()
    yield "hybrid", None, ()
    yield "autonomous", None, ()
    if experience:
        yield "autonomous_memory", None, experience
    for key in providers:
        yield "llm", key, ()
        yield "llm_hybrid", key, ()
        if experience:
            yield "llm_hybrid_memory", key, experience


def compare(src, out, config, *, providers=(), experience=()):
    src, out = Path(src).resolve(), Path(out).resolve()
    if not src.is_dir() or src.is_relative_to(out) or out.is_relative_to(src):
        raise ValueError("Expected an input project and a separate fresh directory")
    if len(set(providers)) != len(providers) or any(k not in BUILTIN_PROVIDERS for k in providers):
        raise ValueError("Specify distinct built-in providers")
    if not config:
        raise ValueError("Explicit project configuration required")
    config = config.with_search("hybrid")
    if config.optimization.exploration.get("experience"):
        raise ValueError("Use --experience for a separate memory arm")
    from physpcb.agent.search_experience import read_experience
    read_experience(experience)
    memory_hashes = [sha256_file(p) for p in experience]
    original = _hashes(src)
    out.mkdir(parents=True, exist_ok=False)
    tx = _sandbox(src, out / "input", config)
    checkpoint = tx.begin("ablation")
    if original != _hashes(tx.project_dir):
        raise ValueError("Source copy differs")
    # Hybrid search defaults to a layered board. Apply this consistently to every arm.
    if not config.power_spec.thermal_model and tx.project.board_outline:
        config = replace(config, power_spec=replace(config.power_spec, thermal_model={"ambient_c":25.}))
    opts = config.optimization
    input_sha = sha256_file(tx.epcb2_path)
    manifest = asdict(config)
    manifest.pop("path")
    base = _assess(tx.project, config, None, dict(reasons=[], edits=0))
    _, required = corner_pdn(tx.project, tx.project, config, base, base)
    records = []
    for mode, key, paths in _arms(providers, experience):
        record = dict(mode=mode, provider=key, input_sha256=input_sha, comparable=False, passed=False)
        records.append(record)
        client = _CountDecisions(UnifiedLLMClient(key)) if key else None
        if client and not client.configured:
            record["state"] = "UNAVAILABLE"
            continue
        started = perf_counter()
        folder = out / (f"{mode}_{key}" if key else mode)
        try:
            path, digest, selected, details = _execute(mode, tx.project_dir, folder, config, client, paths)
            record.update(details)
            record["planning_s"] = round(perf_counter()-started, 4)
            record.update(_audit(path, digest, selected, config, tx.project, checkpoint, base, required))
            if client:
                record.update(model=client.spec.model, llm_calls=client.calls)
                if client.calls != client.successes or record["fallback_count"]:
                    record["state"] = "FALLBACK"
                    continue
                if not record["llm_decisions"] or client.calls != record["llm_decisions"]:
                    record["state"] = "NO_MODEL_DECISION"
                    continue
            if paths and not record["retrieved"]:
                record["state"] = "NO_MEMORY_MATCH"
                continue
            record.update(state="COMPLETED", comparable=True, passed=record["offline_passed"])
        except Exception as exc:
            # Model transport errors can contain request data. Never log their text.
            record.update(state="ERROR", error_type=type(exc).__name__)
        finally:
            record["elapsed_s"] = round(perf_counter()-started, 4)
            if original != _hashes(src) or original != _hashes(tx.project_dir):
                raise ValueError("Input changed during ablation")
            if memory_hashes != [sha256_file(p) for p in experience]:
                raise ValueError("Experience changed during ablation")
    result = dict(version=__version__, benchmark_sha256=_fingerprint(src, False),
                  project_sha256=_digest(original), config_sha256=_digest(manifest), memory_sha256=memory_hashes,
                  pcb_uuid=config.pcb_uuid, original_sha256=input_sha, baseline=_worst(base.data["corners"]),
                  official_drc="not_requested", signed_off=False, max_rounds=opts.max_rounds,
                  max_full_candidates=opts.max_candidates, arms=records, complete=all(r["comparable"] for r in records),
                  all_offline_passed=all(r["passed"] for r in records))
    (out/"ablation.json").write_text(json.dumps(result, allow_nan=False, indent=2, ensure_ascii=False)+"\n",
                                      encoding="utf-8")
    return result


def run(args):
    try:
        config = load_project_config(args.path, args.config)
        keys = [] if args.providers is None else [key.strip().lower() for key in args.providers.split(",")]
        result = compare(args.path, args.out, config, providers=keys, experience=args.experience)
    except (ValueError, OSError, RuntimeError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False))
    return int(not result["complete"] or (args.strict and not result["all_offline_passed"]))
