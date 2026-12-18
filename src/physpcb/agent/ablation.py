"""Compare independent repair agents, frozen-pool selection rules, and runtime telemetry."""
from __future__ import annotations

from dataclasses import asdict, replace
from hashlib import sha256
import json
import math
from pathlib import Path
from statistics import mean, median
from time import perf_counter
from typing import Any

from physpcb import __version__
from physpcb.agent.delivery_policy import is_offline_compliant
from physpcb.agent.design_limits import apply_design_limits
from physpcb.agent.disturbance import Reference, measure, rank_compliant
from physpcb.agent.evaluator import _fingerprint
from physpcb.agent.optimizer import (
    _assess, _delivery, _hashes, _pdn_check, _proposals, _rank, _require_locks, _sandbox, optimize_project,
)
from physpcb.agent.providers import BUILTIN_PROVIDERS, UnifiedLLMClient
from physpcb.agent.robustness import corner_pdn, design_config, verify_design
from physpcb.agent.runtime import run_healing_loop
from physpcb.parser import parse_epcb2
from physpcb.project_config import load_project_config
from physpcb.topology import compare_topology
from physpcb.tx_engine import HardwareTransactionManager as Tx, candidate_ids, sha256_file


def register(sub):
    cmd = sub.add_parser("ablate", help="Compare rule, search and minimum-disturbance repair on identical offline checks")
    cmd.add_argument("path", help="Input project directory")
    cmd.add_argument("--config", help="Explicit board and operating requirements")
    cmd.add_argument("--out", required=True, help="New output directory, separate from the input project")
    cmd.add_argument("--providers", help="Comma-separated vendor keys for model and model+search arms")
    cmd.add_argument("--experience", action="append", default=[], metavar="FILE",
                     help="Add separate memory-assisted arms (repeatable)")
    cmd.add_argument("--include-search-methods", action="store_true",
                     help="Also run matched-budget bayesian and nsga2 end-to-end search arms")
    cmd.add_argument("--seeds", help="Comma-separated paired search seeds (2-12); reruns all four search methods")
    cmd.add_argument("--seed-workers", type=int, default=1, choices=range(1, 9),
                     help="Run independent seeds in up to 8 processes (default 1)")
    cmd.add_argument("--resume", action="store_true", help="Reuse completed and hash-checked seeds under the same --out")
    cmd.add_argument("--report-md", help="Optional path to write a standalone Chinese Markdown comparison report")
    cmd.add_argument("--strict", action="store_true",
                     help="Require all requested arms to run and pass their offline delivery checks")


def _digest(obj):
    # Preserve the frozen benchmark fingerprints of projects that predate
    # pair screening. Every active rule remains part of the configuration.
    if isinstance(obj, dict) and {"power_spec", "pcb_uuid", "optimization"} <= obj.keys():
        opts = obj["optimization"]
        if isinstance(opts, dict):
            empty = {"pair_constraints": [], "pair_routing": {}}
            obj = dict(obj, optimization={k: v for k, v in opts.items() if k not in empty or v != empty[k]})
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


def _margins(worst: dict[str, Any] | None, spec, *, pdn_ratio: float | None = None) -> dict[str, Any] | None:
    """Compute signed limit headroom (positive = within limit, negative = violation)."""
    if not worst:
        return None
    drop = float(worst["drop_mv"])
    temp = float(worst["temp_c"])
    drop_margin_mv = spec.max_drop_mv - drop
    temp_margin_c = spec.max_temp_rise_c - temp
    drop_margin_pct = 100.0 * drop_margin_mv / spec.max_drop_mv if spec.max_drop_mv > 0 else None
    temp_margin_pct = 100.0 * temp_margin_c / spec.max_temp_rise_c if spec.max_temp_rise_c > 0 else None
    pct_terms = [v for v in (drop_margin_pct, temp_margin_pct) if v is not None]
    pdn_margin_pct = None
    if pdn_ratio is not None:
        pdn_margin_pct = 100.0 * (1.0 - float(pdn_ratio))
        pct_terms.append(pdn_margin_pct)
    return dict(
        drop_margin_mv=round(drop_margin_mv, 4),
        drop_margin_pct=round(drop_margin_pct, 2) if drop_margin_pct is not None else None,
        temp_margin_c=round(temp_margin_c, 4),
        temp_margin_pct=round(temp_margin_pct, 2) if temp_margin_pct is not None else None,
        pdn_margin_pct=round(pdn_margin_pct, 2) if pdn_margin_pct is not None else None,
        worst_margin_pct=round(min(pct_terms), 2) if pct_terms else None,
    )


def _candidate_summary(row: dict[str, Any], spec) -> dict[str, Any]:
    """Build a standardized, auditable metric record for a single full-verified candidate."""
    obj = row.get("objectives") or {}
    worst = _worst(row.get("corners") or [])
    if worst is None and "drop_mv" in obj and "temp_c" in obj:
        worst = dict(
            drop_mv=obj["drop_mv"],
            temp_c=obj["temp_c"],
            dfm=obj.get("dfm", 0),
            impedance=obj.get("impedance", 0),
        )
    pdn_ratio = obj.get("pdn_ratio")
    margins = _margins(worst, spec, pdn_ratio=pdn_ratio) or {}
    dist = row.get("disturbance") or {}
    return dict(
        id=row.get("pool_id") or row.get("id"),
        source_arms=list(row.get("source_arms") or ([row["source_arm"]] if row.get("source_arm") else [])),
        strategy=row.get("strategy"),
        sha256=row.get("sha256"),
        geometry_sha256=row.get("geometry_sha256"),
        offline_compliant=bool(is_offline_compliant(row, require_file_verified=True)),
        drop_mv=round(float(worst["drop_mv"]), 4) if worst else None,
        drop_margin_mv=margins.get("drop_margin_mv"),
        drop_margin_pct=margins.get("drop_margin_pct"),
        temp_c=round(float(worst["temp_c"]), 4) if worst else None,
        temp_margin_c=margins.get("temp_margin_c"),
        temp_margin_pct=margins.get("temp_margin_pct"),
        pdn_ratio=round(float(pdn_ratio), 4) if pdn_ratio is not None else None,
        worst_margin_pct=margins.get("worst_margin_pct"),
        dfm=worst.get("dfm") if worst else None,
        added_copper_mm2=dist.get("added_copper_mm2"),
        removed_copper_mm2=dist.get("removed_copper_mm2"),
        changed_copper_mm2=dist.get("changed_copper_mm2"),
        retained_pct=dist.get("retained_pct"),
        via_changes=dist.get("via_changes"),
        changed_tracks=dist.get("changed_tracks"),
        moved_components=dist.get("moved_components"),
        disturbance_cost=dist.get("cost"),
        edits=row.get("edits", 0),
    )


def compare_selection_policies(
    frozen_rows: list[dict[str, Any]],
    spec,
    *,
    pool_label: str = "frozen_verified_pool",
) -> dict[str, Any]:
    """Compare margin-first vs disturbance-first selection on the exact same frozen verified pool.

    Every entry in `frozen_rows` must already carry full-corner verified results and
    common-reference `disturbance` metrics (measured against the same original PCB).
    Equivalent geometries are deduplicated before ranking so selection reflects real
    physical alternatives rather than duplicate encodings.
    """
    dedup: dict[str, dict[str, Any]] = {}
    for row in frozen_rows:
        if row.get("id") == "original" or row.get("fidelity", "full") != "full":
            continue
        if not row.get("file_verified", True) or not row.get("disturbance"):
            continue
        key = row.get("geometry_sha256") or row.get("sha256") or str(row.get("id"))
        arms = list(row.get("source_arms") or ([row["source_arm"]] if row.get("source_arm") else []))
        if key not in dedup:
            entry = dict(row)
            entry["source_arms"] = sorted(set(arms))
            dedup[key] = entry
        else:
            merged = sorted(set(dedup[key]["source_arms"]) | set(arms))
            if row.get("edits", 0) < dedup[key].get("edits", 0):
                entry = dict(row)
                entry["source_arms"] = merged
                dedup[key] = entry
            else:
                dedup[key]["source_arms"] = merged

    ordered_pool = sorted(
        dedup.values(),
        key=lambda r: (
            not is_offline_compliant(r, require_file_verified=True),
            (r.get("disturbance") or {}).get("cost", float("inf")),
            (r.get("objectives") or {}).get("drop_mv", float("inf")),
            r.get("geometry_sha256") or r.get("sha256") or str(r.get("id")),
        ),
    )
    for idx, entry in enumerate(ordered_pool, 1):
        entry["pool_id"] = f"p{idx:02d}"

    compliant_pool = [r for r in ordered_pool if is_offline_compliant(r, require_file_verified=True)]
    pool_summaries = [_candidate_summary(r, spec) for r in ordered_pool]

    if not compliant_pool:
        return dict(
            pool_label=pool_label,
            total_full_verified=len(ordered_pool),
            compliant_count=0,
            candidates=pool_summaries,
            margin_first=None,
            disturbance_first=None,
            same_candidate=None,
            delta_disturbance_minus_margin=None,
            selection_effect="insufficient_compliant_candidates",
            verdict="冻结全工况候选池中无通过全部必检条件的方案，无法比较两种选优规则。",
        )

    margin_winner = min(compliant_pool, key=lambda r: _rank(r, spec))
    dist_winner = min(compliant_pool, key=lambda r: rank_compliant(r, spec))
    m_sum = _candidate_summary(margin_winner, spec)
    d_sum = _candidate_summary(dist_winner, spec)

    same = bool(
        margin_winner.get("geometry_sha256")
        and margin_winner.get("geometry_sha256") == dist_winner.get("geometry_sha256")
    ) or (margin_winner.get("sha256") == dist_winner.get("sha256"))

    def _sub(a, b, digits=4):
        if a is None or b is None:
            return None
        return round(float(a) - float(b), digits)

    delta = dict(
        drop_mv=_sub(d_sum["drop_mv"], m_sum["drop_mv"]),
        drop_margin_mv=_sub(d_sum["drop_margin_mv"], m_sum["drop_margin_mv"]),
        drop_margin_pct=_sub(d_sum["drop_margin_pct"], m_sum["drop_margin_pct"], 2),
        temp_c=_sub(d_sum["temp_c"], m_sum["temp_c"]),
        temp_margin_c=_sub(d_sum["temp_margin_c"], m_sum["temp_margin_c"]),
        temp_margin_pct=_sub(d_sum["temp_margin_pct"], m_sum["temp_margin_pct"], 2),
        added_copper_mm2=_sub(d_sum["added_copper_mm2"], m_sum["added_copper_mm2"]),
        removed_copper_mm2=_sub(d_sum["removed_copper_mm2"], m_sum["removed_copper_mm2"]),
        changed_copper_mm2=_sub(d_sum["changed_copper_mm2"], m_sum["changed_copper_mm2"]),
        via_changes=(
            int(d_sum["via_changes"]) - int(m_sum["via_changes"])
            if d_sum["via_changes"] is not None and m_sum["via_changes"] is not None
            else None
        ),
        disturbance_cost=_sub(d_sum["disturbance_cost"], m_sum["disturbance_cost"]),
    )

    if same:
        effect = "none_same_winner"
        if len(compliant_pool) == 1:
            verdict = (
                f"冻结池仅含 1 个唯一达标候选（{m_sum['id']} / {m_sum['strategy']}），"
                "物理裕量优先与扰动代价优先选中同一方案，当前无权衡分歧。"
            )
        else:
            verdict = (
                f"冻结池共有 {len(compliant_pool)} 个唯一达标候选，但物理裕量最优与扰动代价最优恰好重合为同一方案"
                f"（{m_sum['id']} / {m_sum['strategy']}），两者结果完全一致。"
            )
    else:
        effect = "observed"
        copper_diff = delta["changed_copper_mm2"] or 0.0
        copper_pct = (
            100.0 * (m_sum["changed_copper_mm2"] - d_sum["changed_copper_mm2"]) / m_sum["changed_copper_mm2"]
            if m_sum["changed_copper_mm2"]
            else 0.0
        )
        verdict = (
            f"在同一批 {len(compliant_pool)} 个全工况达标候选中，扰动优先选中 {d_sum['id']}（{d_sum['strategy']}），"
            f"裕量优先选中 {m_sum['id']}（{m_sum['strategy']}）："
            f"改铜面积变化 {copper_diff:+.2f} mm²（减少 {copper_pct:.1f}%）、过孔变化 {delta['via_changes']:+d} 个、"
            f"扰动代价变化 {delta['disturbance_cost']:+.2f}；"
            f"相应压降余量变化 {delta['drop_margin_mv']:+.2f} mV（{delta['drop_margin_pct']:+.1f}%）、"
            f"温升余量变化 {delta['temp_margin_c']:+.2f} °C（{delta['temp_margin_pct']:+.1f}%），仍全部满足限值。"
        )

    return dict(
        pool_label=pool_label,
        total_full_verified=len(ordered_pool),
        compliant_count=len(compliant_pool),
        candidates=pool_summaries,
        margin_first=m_sum,
        disturbance_first=d_sum,
        same_candidate=same,
        delta_disturbance_minus_margin=delta,
        selection_effect=effect,
        verdict=verdict,
    )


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
    limits = apply_design_limits(row, updated, before, tx.project)
    disturbance = row.get("disturbance") or measure(before, tx.project)
    delivery = _delivery(row, pdn, required, topology)
    if _hashes(path) != files:
        raise ValueError("Output changed during verification")
    worst = _worst(row["corners"])
    pdn_ratio = pdn.get("worst_ratio") if pdn["verified"] else None
    return dict(output_sha256=expected_sha, offline_passed=delivery["offline_passed"],
                checks=delivery["checks"], failed=delivery["failed"], worst=worst,
                margins=_margins(worst, config.power_spec, pdn_ratio=pdn_ratio),
                pdn_ratio=pdn_ratio, disturbance=disturbance, design_limits=limits,
                corners=[{key: c.get(key) for key in ("name","verified","within_limits","drop_mv","temp_c",
                                                      "dfm","impedance","pdn_ratio","failure_code")}
                         for c in row["corners"]])


def _collect_verified_pool(mode: str, folder: Path, result: dict[str, Any], config, ref: Reference, checkpoint) -> list[dict[str, Any]]:
    """Reopen every full-verified candidate snapshot on disk and attach common-reference disturbance."""
    pool: list[dict[str, Any]] = []
    for row in result.get("candidates") or ():
        if row.get("id") == "original" or row.get("fidelity") != "full" or row.get("file_verified") is not True:
            continue
        if not row.get("sha256") or not row.get("objectives"):
            continue
        cand_dir = folder / "candidates" / row["id"]
        if not cand_dir.is_dir():
            continue
        tx = Tx(cand_dir, lock=config.lock, pcb_uuid=config.pcb_uuid)
        if tx.project.pcb_doc_uuid != config.pcb_uuid or sha256_file(tx.epcb2_path) != row["sha256"]:
            raise ValueError(f"Frozen candidate {mode}/{row['id']} identity mismatch on disk")
        _require_locks(tx, checkpoint)
        cloned = dict(row)
        cloned.pop("disturbance", None)
        apply_design_limits(cloned, design_config(config, cloned), ref.board, tx.project)
        if "disturbance" not in cloned:
            cloned["disturbance"] = ref.measure(tx.project)
        cloned["source_arm"] = mode
        pool.append(cloned)
    return pool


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

    run_config = config
    if mode in ("bayesian", "nsga2", "hybrid"):
        exp = dict(config.optimization.exploration or {})
        exp["method"] = mode
        run_config = replace(config, optimization=replace(config.optimization, exploration=exp))
    is_autonomous = mode not in ("hybrid", "bayesian", "nsga2")
    result = optimize_project(src, output, run_config, verify_cli=False, autonomous=is_autonomous,
                              llm_client=client, experience_paths=paths)
    selected = next(c for c in result["candidates"] if c["id"] == result["selected"])
    search = result["exploration"]
    agent = search.get("agent", {})
    telemetry = result.get("telemetry") or {}
    counts = telemetry.get("counts") or {
        **{key: search[key] for key in ("attempted", "coarse", "adaptive", "full")},
        **(search.get("failed_trials") or {}),
    }
    details = dict(status=result["status"], selected=result["selected"], rounds=len(result["search_rounds"]),
                   outcome=result.get("decision", {}).get("outcome"), strategy=selected["strategy"],
                   search_method=search.get("method"),
                   screening={key: search[key] for key in ("attempted", "coarse", "adaptive", "full")},
                   counts=counts,
                   failures=dict(search.get("failures") or {}),
                   cache_stats=telemetry.get("cache_stats"),
                   timings_s=telemetry.get("timings_s"),
                   llm_decisions=agent.get("llm_decisions", 0), fallback_count=agent.get("fallback_count", 0),
                   retrieved=len(search.get("retrieved", [])),
                   _raw_result=result)
    return Path(result["best_project"]), result["best_sha256"], selected, details


def _arms(providers, experience, *, include_search_methods: bool = False):
    yield "rules", None, ()
    yield "hybrid", None, ()
    if include_search_methods:
        yield "bayesian", None, ()
        yield "nsga2", None, ()
    yield "autonomous", None, ()
    if experience:
        yield "autonomous_memory", None, experience
    for key in providers:
        yield "llm", key, ()
        yield "llm_hybrid", key, ()
        if experience:
            yield "llm_hybrid_memory", key, experience


def parse_seeds(raw: str) -> list[int]:
    """Validate a bounded, explicit list of seeds for a paired search comparison."""
    try:
        values = [int(part.strip()) for part in raw.split(",")]
    except (AttributeError, ValueError) as exc:
        raise ValueError("Seeds must be comma-separated integers") from exc
    if (not 2 <= len(values) <= 12 or len(set(values)) != len(values)
            or any(not 0 <= value <= 2**32-1 for value in values)):
        raise ValueError("Provide 2 to 12 distinct seeds between 0 and 2^32-1")
    return values


def _distribution(values: list[float]) -> dict[str, Any]:
    ordered = sorted(values)
    if not ordered:
        return dict(n=0, median=None, mean=None, min=None, max=None, values=[])
    return dict(n=len(ordered), median=round(median(ordered), 6), mean=round(mean(ordered), 6),
                min=round(ordered[0], 6), max=round(ordered[-1], 6),
                values=[round(value, 6) for value in ordered])


def aggregate_repeated(results: list[dict[str, Any]], seeds: list[int]) -> dict[str, Any]:
    """Summarize paired seeds descriptively, without claiming significance from small samples."""
    if not results or len(set(seeds)) != len(seeds) or [item["seed"] for item in results] != seeds:
        raise ValueError("Repeated runs must match the requested seed order")
    for key in ("original_sha256", "project_sha256", "pcb_uuid", "benchmark_sha256"):
        values = {run["result"].get(key) for run in results}
        if None in values or len(values) != 1:
            raise ValueError(f"Repeated run {key} does not match")
    expected = {(mode, None) for mode in ("rules", "hybrid", "bayesian", "nsga2", "autonomous")}
    grouped: dict[tuple[str, str | None], list[dict[str, Any]]] = {}
    for run in results:
        seen = set()
        for arm in run["result"].get("arms", []):
            key = (arm["mode"], arm.get("provider"))
            if key not in expected or key in seen:
                raise ValueError(f"Unexpected or duplicate arm for seed {run['seed']}")
            grouped.setdefault(key, []).append(dict(seed=run["seed"], **arm))
            seen.add(key)
    numeric = ("drop_mv", "temp_c", "disturbance_cost", "changed_copper_mm2", "via_changes",
               "planning_s", "elapsed_s")
    summaries = []
    for (mode, provider), arms in sorted(grouped.items()):
        ok = [item for item in arms if item.get("comparable") and item.get("offline_passed")]
        summary = dict(mode=mode, role="baseline" if mode == "rules" else "search_method",
                       provider=provider, n_seeds=len(arms),
                       comparable_seeds=sum(bool(item.get("comparable")) for item in arms),
                       passed_seeds=len(ok), pass_rate=len(ok)/len(arms), seeds=[])
        def measured(item, metric):
            if metric == "disturbance_cost":
                return (item.get("disturbance") or {}).get("cost")
            if metric == "changed_copper_mm2":
                return (item.get("disturbance") or {}).get("changed_copper_mm2")
            if metric == "via_changes":
                return (item.get("disturbance") or {}).get("via_changes")
            if metric in ("drop_mv", "temp_c"):
                return (item.get("worst") or {}).get(metric)
            return item.get(metric)
        for metric in numeric:
            summary[metric] = _distribution(
                [float(value) for item in ok
                 if isinstance((value := measured(item, metric)), (int,float)) and math.isfinite(value)])
        for item in arms:
            summary["seeds"].append(dict(seed=item["seed"], state=item.get("state"),
                selected=item.get("selected"), output_sha256=item.get("output_sha256"),
                failed=item.get("failed"), design_limits=item.get("design_limits"),
                offline_passed=item.get("offline_passed"), worst=item.get("worst"),
                disturbance=item.get("disturbance"), planning_s=item.get("planning_s"),
                elapsed_s=item.get("elapsed_s"), fallback_count=item.get("fallback_count", 0)))
        summaries.append(summary)

    by_seed = {run["seed"]: {arm["mode"]: arm for arm in run["result"].get("arms", [])}
               for run in results}
    paired = []
    for pair in (("autonomous", "hybrid"), ("hybrid", "bayesian"),
                 ("hybrid", "nsga2"), ("autonomous", "nsga2"), ("autonomous", "bayesian")):
        name, reference = pair
        deltas = {metric: [] for metric in ("drop_mv", "temp_c", "disturbance_cost", "changed_copper_mm2", "via_changes")}
        included = []
        for seed in seeds:
            a, b = by_seed[seed].get(name), by_seed[seed].get(reference)
            if (not a or not b or not a.get("comparable") or not b.get("comparable")
                    or not a.get("offline_passed") or not b.get("offline_passed")):
                continue
            av, bv = a.get("worst") or {}, b.get("worst") or {}
            ad, bd = a.get("disturbance") or {}, b.get("disturbance") or {}
            source_a, source_b = dict(**av, **ad), dict(**bv, **bd)
            source_a["disturbance_cost"] = ad.get("cost")
            source_b["disturbance_cost"] = bd.get("cost")
            if any(not isinstance(source_a.get(k), (int,float)) or
                   not isinstance(source_b.get(k), (int,float)) for k in deltas):
                continue
            included.append(seed)
            for metric in deltas:
                deltas[metric].append(float(source_a[metric]-source_b[metric]))
        paired.append(dict(method=name, reference=reference, paired_passed_seeds=included,
                           delta_first_minus_reference={key:_distribution(value) for key,value in deltas.items()},
                           first_lower_disturbance=sum(x < 0 for x in deltas["disturbance_cost"]),
                           interpretation="描述性配对差值；不据少量种子推断统计显著性"))
    complete = all(run["result"].get("complete") for run in results) and all(
        len(run["result"].get("arms", [])) == len(expected)
        for run in results)
    search_modes = {"hybrid", "bayesian", "nsga2", "autonomous"}
    search_arms = [arm for arm in summaries if arm["mode"] in search_modes]
    search_passed = complete and all(arm["pass_rate"] == 1 for arm in search_arms)
    baseline = next((arm for arm in summaries if arm["mode"] == "rules"), None)
    passed = complete and all(arm["pass_rate"] == 1 for arm in summaries)
    return dict(version=__version__, schema=1, scope="paired_seed_descriptive",
                seeds=seeds, seed_count=len(seeds), complete=complete,
                all_offline_passed=passed, all_requested_arms_passed=passed,
                all_search_methods_passed=search_passed,
                signed_off=False, official_drc="not_requested",
                baseline=baseline,
                baseline_all_seeds_passed=bool(baseline and baseline["pass_rate"] == 1),
                statistical_significance_claimed=False,
                original_sha256=results[0]["result"]["original_sha256"],
                project_sha256=results[0]["result"]["project_sha256"],
                pcb_uuid=results[0]["result"]["pcb_uuid"],
                benchmark_sha256=results[0]["result"]["benchmark_sha256"],
                runs=[dict(seed=run["seed"], run_id=run["run_id"], complete=run["complete"],
                           all_offline_passed=run["all_offline_passed"],
                           original_sha256=run["result"]["original_sha256"],
                           project_sha256=run["result"]["project_sha256"],
                           config_sha256=run["result"].get("config_sha256"),
                           benchmark_sha256=run["result"]["benchmark_sha256"])
                      for run in results], arms=summaries, paired_comparisons=paired)


def compare_repeated(src, out, config, *, seeds, resume=False, report_md=None, seed_workers=1):
    """Run matched-budget local methods under each requested seed."""
    from physpcb.agent.seed_checkpoint import open_seed_run, write_atomic_text

    seeds = parse_seeds(",".join(map(str,seeds)) if not isinstance(seeds,str) else seeds)
    if type(seed_workers) is not int or not 1 <= seed_workers <= 8:
        raise ValueError("seed_workers must be an integer from 1 to 8")
    src, out = Path(src).resolve(), Path(out).resolve()
    if not src.is_dir() or src.is_relative_to(out) or out.is_relative_to(src):
        raise ValueError("Expected an input project and a separate output directory")
    if not config:
        raise ValueError("Explicit project configuration required")
    config = config.with_search("hybrid")
    if config.optimization.exploration.get("experience"):
        raise ValueError("Paired search seeds require an exploration configuration without experience")
    settings = asdict(config)
    settings.pop("path")
    manifest = dict(schema=1, version=__version__, seeds=seeds, pcb_uuid=config.pcb_uuid,
                    project_sha256=_digest(_hashes(src)), config_sha256=_digest(settings),
                    benchmark_sha256=_fingerprint(src, False))
    report = Path(report_md).resolve() if report_md else None
    if report and (report.is_relative_to(src) or report.is_relative_to(out)):
        raise ValueError("Use the generated report inside --out or specify a separate --report-md path")
    with open_seed_run(out, manifest, resume=resume) as batch:
        summary = _run_seed_batch(src, batch, config, seeds, manifest, seed_workers)
        text = _render_seed_markdown(summary)
        write_atomic_text(out/"repeated-ablation.json",
                          json.dumps(summary, ensure_ascii=False, allow_nan=False, indent=2)+"\n")
        write_atomic_text(out/"repeated-ablation.md", text)
        if report:
            write_atomic_text(report, text)
    return summary


def _with_board_defaults(config, board):
    # The receipt binds the effective thermal model, including the implicit ambient.
    if not config.power_spec.thermal_model and board.board_outline:
        return replace(config, power_spec=replace(config.power_spec, thermal_model={"ambient_c": 25.}))
    return config


def _seed_results(src, batch, config, seeds, seed_workers):
    """Only the parent reads receipts. Workers get disjoint output directories."""
    pending = []
    for seed in seeds:
        exploration = dict(config.optimization.exploration, seed=seed)
        seeded = replace(config, optimization=replace(config.optimization, exploration=exploration))
        completed = batch.reuse(seed)
        if completed is not None:
            yield seed, seeded, *completed, True
        else:
            pending.append((seed, seeded, batch.new_dir(seed)))
    if len(pending) < 2 or seed_workers == 1:
        for seed, seeded, folder in pending:
            yield seed, seeded, folder, compare(src, folder, seeded, include_search_methods=True), False
        return

    from concurrent.futures import ProcessPoolExecutor, as_completed
    from multiprocessing import get_context

    with ProcessPoolExecutor(max_workers=min(len(pending), seed_workers), mp_context=get_context("spawn")) as pool:
        jobs = {pool.submit(compare, src, folder, seeded, include_search_methods=True): (seed, seeded, folder)
                for seed, seeded, folder in pending}
        for job in as_completed(jobs):
            seed, seeded, folder = jobs[job]
            yield seed, seeded, folder, job.result(), False


def _run_seed_batch(src, batch, config, seeds, manifest, seed_workers):
    board = parse_epcb2(src, pcb_uuid=config.pcb_uuid)
    original_sha = sha256_file(board.epcb2_path)
    config = _with_board_defaults(config, board)
    by_seed = {}
    for seed, seeded, run_dir, result, reused in _seed_results(src, batch, config, seeds, seed_workers):
        settings = asdict(seeded)
        settings.pop("path")
        for key in ("project_sha256", "pcb_uuid", "benchmark_sha256"):
            if result[key] != manifest[key]:
                raise ValueError(f"Seed {seed} {key} differs from the batch manifest")
        if result.get("search_seed") != seed:
            raise ValueError(f"Seed {seed} report was produced with a different search seed")
        if result.get("config_sha256") != _digest(settings):
            raise ValueError(f"Seed {seed} effective configuration differs from the requested run")
        if result.get("original_sha256") != original_sha:
            raise ValueError(f"Seed {seed} original PCB differs from the requested run")
        if not reused and result["complete"]:
            batch.complete(seed, run_dir, result)
        by_seed[seed] = dict(seed=seed, run_id=run_dir.name, complete=result["complete"],
                             all_offline_passed=result["all_offline_passed"], reused=reused,
                             original_sha256=result["original_sha256"], result=result)
    runs = [by_seed[seed] for seed in seeds]
    if _digest(_hashes(src)) != manifest["project_sha256"]:
        raise ValueError("Paired seed input changed")
    summary = aggregate_repeated(runs, seeds)
    summary["reused_seeds"] = [run["seed"] for run in runs if run["reused"]]
    summary["config_sha256"] = manifest["config_sha256"]
    summary["settings"] = dict(workers=config.optimization.workers,
                               design_limits=config.optimization.design_limits,
                               max_candidates=config.optimization.max_candidates,
                               max_rounds=config.optimization.max_rounds,
                               corners=[asdict(c) for c in config.optimization.corners],
                               official_drc="not_requested")
    return summary


def _render_seed_markdown(summary):
    seeds = summary["seeds"]
    lines = ["# 配对多随机种子搜索对照", "",
             f"种子为 {', '.join(map(str,seeds))}。每个种子使用同一工程、工况、搜索预算与门禁。未请求官方 DRC。",
             "规则规划作为基线单列。`all_search_methods_passed` 只检查四种搜索方法。`--strict` 还要求规则基线达标。中位数仅统计达标运行。", "",
             f"附加设计约束为 `{json.dumps(summary['settings']['design_limits'], sort_keys=True)}`。", "",
             "| 角色 / 方法 | 达标种子 | 压降中位数 mV | 温升中位数 °C | 扰动代价中位数 | 改铜面积中位数 mm² | 过孔变化中位数 |",
             "|---|---:|---:|---:|---:|---:|---:|"]
    for arm in summary["arms"]:
        def value(key):
            item=arm[key]
            return "—" if item["median"] is None else f'{item["median"]:.4g}'
        lines.append(f'| {arm["role"]} / {arm["mode"]} | {arm["passed_seeds"]}/{arm["n_seeds"]} | '
                     f'{value("drop_mv")} | {value("temp_c")} | {value("disturbance_cost")} | '
                     f'{value("changed_copper_mm2")} | {value("via_changes")} |')
    lines += ["", "## 配对差值", "", "| 方法 − 对照 | 有效配对种子 | 改铜面积差中位数 mm² | 扰动代价差中位数 |",
              "|---|---:|---:|---:|"]
    for row in summary["paired_comparisons"]:
        delta=row["delta_first_minus_reference"]
        copper=delta["changed_copper_mm2"]["median"]
        cost=delta["disturbance_cost"]["median"]
        lines.append(f'| {row["method"]} − {row["reference"]} | {len(row["paired_passed_seeds"])} | '
                     f'{"—" if copper is None else f"{copper:.4g}"} | {"—" if cost is None else f"{cost:.4g}"} |')
    return "\n".join(lines)+"\n"


def _analyze_search_attribution(
    per_arm_frozen: dict[str, dict[str, Any]],
    pooled_frozen: dict[str, Any],
    arms: list[dict[str, Any]],
) -> dict[str, Any]:
    """Separate selection-policy effect from search-method gain, staying explicit when inconclusive.

    A search method's gain is marked distinguishable ONLY when one method consistently
    outperforms every peer across the compared rules (or uniquely finds compliant solutions),
    rather than merely sampling different points along the same trade-off front under a
    small fixed budget and single seed.
    """
    search_modes = [name for name in per_arm_frozen if per_arm_frozen[name].get("compliant_count", 0) > 0]
    under_margin: dict[str, dict[str, Any]] = {}
    under_dist: dict[str, dict[str, Any]] = {}
    for name in search_modes:
        comp = per_arm_frozen[name]
        under_margin[name] = comp["margin_first"]
        under_dist[name] = comp["disturbance_first"]

    margin_drop_spread = 0.0
    dist_cost_spread = 0.0
    if len(under_margin) >= 2:
        drops = [v["drop_mv"] for v in under_margin.values() if v.get("drop_mv") is not None]
        if len(drops) >= 2:
            margin_drop_spread = round(max(drops) - min(drops), 4)
    if len(under_dist) >= 2:
        costs = [v["disturbance_cost"] for v in under_dist.values() if v.get("disturbance_cost") is not None]
        if len(costs) >= 2:
            dist_cost_spread = round(max(costs) - min(costs), 4)

    margin_rel = (
        margin_drop_spread / max(min(v["drop_mv"] for v in under_margin.values() if v.get("drop_mv")), 1e-6)
        if len(under_margin) >= 2 and margin_drop_spread > 0
        else 0.0
    )
    dist_rel = (
        dist_cost_spread / max(min(v["disturbance_cost"] for v in under_dist.values() if v.get("disturbance_cost")), 1e-6)
        if len(under_dist) >= 2 and dist_cost_spread > 0
        else 0.0
    )

    # Identify best arm under each identical selection rule
    best_margin_arms: list[str] = []
    best_dist_arms: list[str] = []
    if under_margin:
        min_drop = min(v["drop_mv"] for v in under_margin.values() if v.get("drop_mv") is not None)
        best_margin_arms = sorted(
            k for k, v in under_margin.items()
            if v.get("drop_mv") is not None and abs(v["drop_mv"] - min_drop) <= 1e-6
        )
    if under_dist:
        min_cost = min(v["disturbance_cost"] for v in under_dist.values() if v.get("disturbance_cost") is not None)
        best_dist_arms = sorted(
            k for k, v in under_dist.items()
            if v.get("disturbance_cost") is not None and abs(v["disturbance_cost"] - min_cost) <= 1e-6
        )

    completed_search_arms = [
        (f"{a['mode']}_{a['provider']}" if a.get("provider") else a["mode"])
        for a in arms
        if a.get("comparable") and a.get("mode") not in ("rules", "llm")
    ]
    failed_search_arms = [m for m in completed_search_arms if m not in search_modes]

    # Check if hybrid consistently outperforms single-method baselines (bayesian / nsga2)
    single_baselines = [m for m in ("bayesian", "nsga2") if m in under_margin and m in under_dist]
    hybrid_outperforms_single_methods: bool | None = None
    if "hybrid" in under_margin and single_baselines:
        h_drop = under_margin["hybrid"]["drop_mv"]
        h_cost = under_dist["hybrid"]["disturbance_cost"]
        better_margin = all(h_drop < under_margin[m]["drop_mv"] - 1e-6 for m in single_baselines)
        better_dist = all(h_cost < under_dist[m]["disturbance_cost"] - 1e-6 for m in single_baselines)
        hybrid_outperforms_single_methods = bool(better_margin and better_dist)

    # Consistent single winner across BOTH identical selection rules (and strictly better by >=5% on at least one)
    shared_winners = sorted(set(best_margin_arms) & set(best_dist_arms))
    only_one_compliant = len(search_modes) == 1 and len(failed_search_arms) >= 1
    consistent_winner = (
        search_modes[0] if only_one_compliant
        else (shared_winners[0] if len(shared_winners) == 1 and len(search_modes) >= 2 and max(margin_rel, dist_rel) >= 0.05 else None)
    )
    # Even if one arm wins both rules on one single board & seed, distinguish pool-sampling difference
    # from proven algorithmic superiority (especially when hybrid fails to beat single baselines).
    method_gain_distinguishable = bool(
        only_one_compliant
        or (
            consistent_winner is not None
            and (hybrid_outperforms_single_methods is not False or consistent_winner != "hybrid")
        )
    )
    # On a single board with small fixed budget, if best_margin_arms and best_dist_arms disagree
    # or multiple methods tie, we explicitly record that search-method gain cannot be separated cleanly.
    if not only_one_compliant and not consistent_winner:
        method_gain_distinguishable = False

    sel_effect = pooled_frozen.get("selection_effect", "insufficient_compliant_candidates")
    parts: list[str] = []
    if sel_effect == "observed":
        parts.append(f"冻结同一批 {pooled_frozen['compliant_count']} 个全工况达标候选时，最小扰动选优的作用清晰可辨：{pooled_frozen['verdict']}")
    elif sel_effect == "none_same_winner":
        parts.append("冻结同一批全工况达标候选时，物理裕量优先与扰动代价优先选中同一方案（无选优分歧）。")
    else:
        parts.append("冻结全工况候选池内无达标方案，无法验证选优规则差异。")

    if len(completed_search_arms) < 2:
        parts.append("仅包含 1 个可比较的搜索臂，无法分辨不同搜索方法的相对收益。")
        method_gain_distinguishable = False
    elif only_one_compliant:
        parts.append(
            f"在相同预算下仅 {search_modes[0]} 找到达标候选，其余搜索臂（{', '.join(failed_search_arms)}）未能找到达标解。"
        )
    elif consistent_winner is not None:
        parts.append(
            f"在当前单板与固定种子下，{consistent_winner} 在物理裕量优先（最优 {best_margin_arms}，组间极差 {margin_drop_spread:.2f} mV）"
            f"与扰动优先（最优 {best_dist_arms}，组间极差 {dist_cost_spread:.2f}）下均位于最优端；"
            + ("混合搜索 `hybrid` 未超过单独的 `bayesian`/`nsga2`，" if hybrid_outperforms_single_methods is False else "")
            + "但单板单种子小预算样本仍不足以证明该搜索算法的普遍收益，结论需在多板多种子下复验。"
        )
    else:
        parts.append(
            f"在相同选优规则下对比 {', '.join(completed_search_arms)}："
            f"物理裕量优先最优为 {', '.join(best_margin_arms) or '无'}（极差 {margin_drop_spread:.2f} mV / {100*margin_rel:.1f}%），"
            f"扰动代价优先最优为 {', '.join(best_dist_arms) or '无'}（极差 {dist_cost_spread:.2f} / {100*dist_rel:.1f}%），"
            + ("混合搜索 `hybrid` 未在两个目标上同时超过 `bayesian`/`nsga2`，" if hybrid_outperforms_single_methods is False else "")
            + "各搜索方法在前沿不同区段互有胜负、无一致占优算法，当前结果无法分辨某种搜索方法本身的稳定收益，已明确保留该结论。"
        )

    return dict(
        compared_search_arms=completed_search_arms,
        arms_with_compliant_candidates=search_modes,
        arms_without_compliant_candidates=failed_search_arms,
        disturbance_selection_effect=sel_effect,
        search_method_gain_distinguishable=method_gain_distinguishable,
        consistent_search_method_winner=consistent_winner,
        hybrid_outperforms_single_methods=hybrid_outperforms_single_methods,
        best_arm_under_margin_first=best_margin_arms,
        best_arm_under_disturbance_first=best_dist_arms,
        same_rule_margin_first_spread_mv=margin_drop_spread,
        same_rule_margin_first_rel_pct=round(100.0 * margin_rel, 2),
        same_rule_disturbance_first_spread_cost=dist_cost_spread,
        same_rule_disturbance_first_rel_pct=round(100.0 * dist_rel, 2),
        per_arm_under_margin_first={
            k: {f: v.get(f) for f in ("id", "strategy", "drop_mv", "temp_c", "changed_copper_mm2", "via_changes", "disturbance_cost")}
            for k, v in under_margin.items()
        },
        per_arm_under_disturbance_first={
            k: {f: v.get(f) for f in ("id", "strategy", "drop_mv", "temp_c", "changed_copper_mm2", "via_changes", "disturbance_cost")}
            for k, v in under_dist.items()
        },
        summary="".join(parts),
    )


def _summarize_experience_transfer(exp_diag: dict[str, Any], records: list[dict[str, Any]]) -> dict[str, Any]:
    """Combine pre-run transfer diagnostics with measured autonomous_memory vs autonomous impact."""
    out = dict(exp_diag)
    auto_arm = next((r for r in records if r.get("mode") == "autonomous" and not r.get("provider")), None)
    mem_arm = next((r for r in records if r.get("mode") == "autonomous_memory" and not r.get("provider")), None)
    if not mem_arm:
        return out

    def _sub(a, b, digits=4):
        if a is None or b is None:
            return None
        return round(float(a) - float(b), digits)

    aw = (auto_arm or {}).get("worst") or {}
    mw = mem_arm.get("worst") or {}
    ad = (auto_arm or {}).get("disturbance") or {}
    md = mem_arm.get("disturbance") or {}
    ac = (auto_arm or {}).get("counts") or {}
    mc = mem_arm.get("counts") or {}

    same_sha = bool(
        auto_arm
        and auto_arm.get("output_sha256")
        and mem_arm.get("output_sha256") == auto_arm.get("output_sha256")
    )
    delta_drop = _sub(mw.get("drop_mv"), aw.get("drop_mv"))
    delta_temp = _sub(mw.get("temp_c"), aw.get("temp_c"))
    delta_copper = _sub(md.get("changed_copper_mm2"), ad.get("changed_copper_mm2"))
    delta_vias = (
        int(md["via_changes"]) - int(ad["via_changes"])
        if md.get("via_changes") is not None and ad.get("via_changes") is not None
        else None
    )
    delta_cost = _sub(md.get("cost"), ad.get("cost"))
    delta_attempted = (
        int(mc["attempted"]) - int(ac["attempted"])
        if "attempted" in mc and "attempted" in ac
        else None
    )
    delta_full = (
        int(mc["full"]) - int(ac["full"])
        if "full" in mc and "full" in ac
        else None
    )
    delta_elapsed = _sub(mem_arm.get("elapsed_s"), (auto_arm or {}).get("elapsed_s"))

    matched_n = int(out.get("matched_records", 0))
    missed_n = int(out.get("missed_records", 0))
    mem_state = mem_arm.get("state")
    retrieved = int(mem_arm.get("retrieved", 0) or 0)

    if mem_state == "NO_MEMORY_MATCH" or retrieved == 0:
        effect = "no_match_guarded"
        verdict = (
            f"共检核 {out.get('records_checked', 0)} 条跨工程经验：命中 {matched_n} 条、未命中 {missed_n} 条，"
            f"记忆臂状态为 {mem_state}（retrieved=0），相似度门禁正确拦截不匹配经验，未发生盲目迁移。"
        )
    elif same_sha:
        effect = "matched_same_output" if not delta_attempted else "matched_same_output_different_search"
        verdict = (
            f"共检核 {out.get('records_checked', 0)} 条跨工程经验：命中 {matched_n} 条（{', '.join(out.get('matched_strategies') or [])}）、"
            f"未命中 {missed_n} 条；记忆臂优先验证历史策略（retrieved={retrieved}），"
            f"最终选中与无经验 `autonomous` 相同的交付文件（Δ试修 {delta_attempted:+d}、Δ耗时 {delta_elapsed:+.2f} s），"
            "说明跨板先验未误导选优，但在此板有限预算内未进一步改善最终指标。"
            if delta_attempted is not None and delta_elapsed is not None
            else f"命中 {matched_n} 条、未命中 {missed_n} 条（retrieved={retrieved}），最终交付与无经验 `autonomous` 一致。"
        )
    else:
        effect = "matched_changed_output"
        verdict = (
            f"共检核 {out.get('records_checked', 0)} 条跨工程经验：命中 {matched_n} 条（{', '.join(out.get('matched_strategies') or [])}）、"
            f"未命中 {missed_n} 条（retrieved={retrieved}）；记忆臂改变了最终选中交付："
            f"Δ压降 {delta_drop:+.2f} mV、Δ温升 {delta_temp:+.2f} °C、Δ总改铜 {delta_copper:+.2f} mm²、"
            f"Δ过孔 {delta_vias:+d}、Δ扰动代价 {delta_cost:+.2f}、Δ试修 {delta_attempted:+d}、Δ耗时 {delta_elapsed:+.2f} s。"
            if None not in (delta_drop, delta_temp, delta_copper, delta_vias, delta_cost, delta_attempted, delta_elapsed)
            else f"命中 {matched_n} 条、未命中 {missed_n} 条（retrieved={retrieved}），记忆臂产出与无经验 `autonomous` 不同的最终交付。"
        )

    out["impact_vs_autonomous"] = dict(
        memory_arm_state=mem_state,
        retrieved_count=retrieved,
        autonomous_offline_passed=auto_arm.get("offline_passed") if auto_arm else None,
        memory_offline_passed=mem_arm.get("offline_passed"),
        memory_passed=mem_arm.get("passed"),
        same_output_sha256=same_sha,
        delta_drop_mv=delta_drop,
        delta_temp_c=delta_temp,
        delta_changed_copper_mm2=delta_copper,
        delta_via_changes=delta_vias,
        delta_disturbance_cost=delta_cost,
        delta_attempted=delta_attempted,
        delta_full=delta_full,
        delta_elapsed_s=delta_elapsed,
        effect=effect,
        verdict=verdict,
    )
    return out


def _summarize_model_comparison(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarize live LLM arms vs deterministic baselines, explicitly tracking rule takeovers."""
    rules_arm = next((r for r in records if r.get("mode") == "rules" and not r.get("provider")), None)
    auto_arm = next((r for r in records if r.get("mode") == "autonomous" and not r.get("provider")), None)
    rules_sha = rules_arm.get("output_sha256") if rules_arm else None
    auto_sha = auto_arm.get("output_sha256") if auto_arm else None

    entries = []
    for r in records:
        if not r.get("provider"):
            continue
        w = r.get("worst") or {}
        d = r.get("disturbance") or {}
        fb = int(r.get("fallback_count", 0) or 0)
        state = r.get("state")
        entries.append(
            dict(
                arm_id=f"{r['mode']}_{r['provider']}",
                mode=r["mode"],
                provider=r["provider"],
                model=r.get("model"),
                state=state,
                comparable=bool(r.get("comparable")),
                passed=bool(r.get("passed")),
                offline_passed=r.get("offline_passed"),
                llm_calls=int(r.get("llm_calls", 0) or 0),
                llm_decisions=int(r.get("llm_decisions", 0) or 0),
                fallback_count=fb,
                rule_takeover=bool(fb > 0 or state == "FALLBACK"),
                strategy=r.get("strategy") or r.get("status"),
                drop_mv=w.get("drop_mv"),
                temp_c=w.get("temp_c"),
                changed_copper_mm2=d.get("changed_copper_mm2"),
                via_changes=d.get("via_changes"),
                disturbance_cost=d.get("cost"),
                elapsed_s=r.get("elapsed_s"),
                output_sha256=r.get("output_sha256"),
                same_output_as_rules=bool(rules_sha and r.get("output_sha256") == rules_sha),
                same_output_as_autonomous=bool(auto_sha and r.get("output_sha256") == auto_sha),
            )
        )

    completed_n = sum(1 for e in entries if e["state"] == "COMPLETED")
    fallback_n = sum(1 for e in entries if e["rule_takeover"])
    unavail_n = sum(1 for e in entries if e["state"] == "UNAVAILABLE")
    total_calls = sum(e["llm_calls"] for e in entries)
    total_decisions = sum(e["llm_decisions"] for e in entries)
    total_fallbacks = sum(e["fallback_count"] for e in entries)

    summary = (
        f"共评测 {len(entries)} 个云端模型臂：无回退完成 {completed_n} 个、触发规则接管 {fallback_n} 个、未配置不可用 {unavail_n} 个；"
        f"累计真实模型调用 {total_calls} 次、有效结构化决策 {total_decisions} 次、规则接管回退 {total_fallbacks} 次。"
    )
    return dict(
        total_llm_arms=len(entries),
        completed_without_fallback=completed_n,
        fallback_arms=fallback_n,
        unavailable_arms=unavail_n,
        total_llm_calls=total_calls,
        total_llm_decisions=total_decisions,
        total_fallbacks=total_fallbacks,
        entries=entries,
        summary=summary,
    )


def render_ablation_markdown(result: dict[str, Any], *, title: str = "最小扰动选优与端到端搜索对照报告") -> str:
    """Render a self-contained, reproducible Chinese Markdown report from an ablation JSON result."""
    def _fmt(v, spec=".2f"):
        if v is None:
            return "—"
        if isinstance(v, bool):
            return "是" if v else "否"
        if isinstance(v, (int, float)):
            return format(v, spec)
        return str(v)

    limits = result.get("limits") or {}
    base = result.get("baseline") or {}
    base_m = result.get("baseline_margins") or {}
    frozen = (result.get("frozen_selection_comparison") or {}).get("pooled") or {}
    attr = result.get("search_method_attribution") or {}

    lines = [
        f"# {title}",
        "",
        "## 1. 可复算基准信息",
        "",
        f"- **PCB UUID**: `{result.get('pcb_uuid')}`",
        f"- **原板 `.epcb2` SHA-256**: `{result.get('original_sha256')}`",
        f"- **配置指纹 (`config_sha256`)**: `{result.get('config_sha256')}`",
        f"- **工程指纹 (`project_sha256`)**: `{result.get('project_sha256')}`",
        f"- **限值**: 压降上限 `{limits.get('max_drop_mv')} mV`，温升上限 `{limits.get('max_temp_rise_c')} °C`",
        f"- **原板最差工况**: 压降 `{_fmt(base.get('drop_mv'))} mV`（余量 `{_fmt(base_m.get('drop_margin_mv'), '+.2f')} mV`），"
        f"温升 `{_fmt(base.get('temp_c'))} °C`（余量 `{_fmt(base_m.get('temp_margin_c'), '+.2f')} °C`）",
        f"- **预算**: 最多 `{result.get('max_rounds')}` 轮，每组最多 `{result.get('max_full_candidates')}` 个独立全工况候选（官方 DRC：`{result.get('official_drc')}`）",
        "",
        "## 2. 冻结同一批全工况复验候选：物理裕量优先 vs 扰动代价优先",
        "",
        f"共冻结 **{frozen.get('total_full_verified', 0)}** 个经磁盘重开与锁区核验的唯一全工况候选，"
        f"其中 **{frozen.get('compliant_count', 0)}** 个满足全部离线必检门禁。",
        "",
    ]

    mf = frozen.get("margin_first")
    df = frozen.get("disturbance_first")
    dl = frozen.get("delta_disturbance_minus_margin") or {}
    if mf and df:
        lines.extend([
            "| 选优准则 | 选中候选 | 策略 | 最差压降 mV | 压降余量 mV (%) | 最大温升 °C | 温升余量 °C (%) | 增铜 mm² | 移铜 mm² | 总改铜 mm² | 过孔变化 | 扰动代价 |",
            "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            f"| 物理裕量优先 | `{mf['id']}` | `{mf['strategy']}` | {_fmt(mf['drop_mv'])} | {_fmt(mf['drop_margin_mv'], '+.2f')} ({_fmt(mf['drop_margin_pct'], '+.1f')}%) | {_fmt(mf['temp_c'])} | {_fmt(mf['temp_margin_c'], '+.2f')} ({_fmt(mf['temp_margin_pct'], '+.1f')}%) | {_fmt(mf['added_copper_mm2'])} | {_fmt(mf['removed_copper_mm2'])} | {_fmt(mf['changed_copper_mm2'])} | {_fmt(mf['via_changes'], 'd')} | {_fmt(mf['disturbance_cost'])} |",
            f"| 扰动代价优先 | `{df['id']}` | `{df['strategy']}` | {_fmt(df['drop_mv'])} | {_fmt(df['drop_margin_mv'], '+.2f')} ({_fmt(df['drop_margin_pct'], '+.1f')}%) | {_fmt(df['temp_c'])} | {_fmt(df['temp_margin_c'], '+.2f')} ({_fmt(df['temp_margin_pct'], '+.1f')}%) | {_fmt(df['added_copper_mm2'])} | {_fmt(df['removed_copper_mm2'])} | {_fmt(df['changed_copper_mm2'])} | {_fmt(df['via_changes'], 'd')} | {_fmt(df['disturbance_cost'])} |",
            f"| 差值（扰动 − 裕量） | — | — | {_fmt(dl.get('drop_mv'), '+.2f')} | {_fmt(dl.get('drop_margin_mv'), '+.2f')} ({_fmt(dl.get('drop_margin_pct'), '+.1f')}%) | {_fmt(dl.get('temp_c'), '+.2f')} | {_fmt(dl.get('temp_margin_c'), '+.2f')} ({_fmt(dl.get('temp_margin_pct'), '+.1f')}%) | {_fmt(dl.get('added_copper_mm2'), '+.2f')} | {_fmt(dl.get('removed_copper_mm2'), '+.2f')} | {_fmt(dl.get('changed_copper_mm2'), '+.2f')} | {_fmt(dl.get('via_changes'), '+d')} | {_fmt(dl.get('disturbance_cost'), '+.2f')} |",
            "",
            f"> **冻结池选优结论**：{frozen.get('verdict', '')}",
            "",
        ])
        pool_cands = frozen.get("candidates") or []
        if pool_cands:
            lines.extend([
                "### 冻结全工况候选池明细（同一批去重候选）",
                "",
                "| 池 ID | 来源组 | 策略 | 离线达标 | 压降 mV | 压降余量 mV | 温升 °C | 温升余量 °C | 增铜 mm² | 移铜 mm² | 过孔变化 | 扰动代价 | SHA-256 (前 12 位) |",
                "| --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
            ])
            for c in pool_cands:
                sha_short = (c.get("sha256") or "")[:12]
                src_txt = ", ".join(c.get("source_arms") or [])
                lines.append(
                    f"| `{c['id']}` | {src_txt} | `{c['strategy']}` | {_fmt(c['offline_compliant'])} | "
                    f"{_fmt(c['drop_mv'])} | {_fmt(c['drop_margin_mv'], '+.2f')} | {_fmt(c['temp_c'])} | "
                    f"{_fmt(c['temp_margin_c'], '+.2f')} | {_fmt(c['added_copper_mm2'])} | "
                    f"{_fmt(c['removed_copper_mm2'])} | {_fmt(c['via_changes'], 'd')} | "
                    f"{_fmt(c['disturbance_cost'])} | `{sha_short}` |"
                )
            lines.append("")
    else:
        lines.extend([f"> {frozen.get('verdict', '无达标候选。')}", ""])

    per_arm = (result.get("frozen_selection_comparison") or {}).get("per_arm") or {}
    if per_arm:
        lines.extend([
            "### 单臂内部冻结池对照（不换搜索路径，仅切换选优规则）",
            "",
            "| 搜索臂 | 达标/总全工况 | 裕量优先 (压降 / 增铜 / 过孔) | 扰动优先 (压降 / 增铜 / 过孔) | Δ增铜 mm² | Δ过孔 | Δ压降余量 mV |",
            "| --- | ---: | --- | --- | ---: | ---: | ---: |",
        ])
        for arm_name, comp in per_arm.items():
            amf, adf = comp.get("margin_first"), comp.get("disturbance_first")
            adl = comp.get("delta_disturbance_minus_margin") or {}
            cnt_txt = f"{comp.get('compliant_count', 0)}/{comp.get('total_full_verified', 0)}"
            if amf and adf:
                m_txt = f"{_fmt(amf['drop_mv'])} mV / {_fmt(amf['added_copper_mm2'])} mm² / {_fmt(amf['via_changes'], 'd')} 孔"
                d_txt = f"{_fmt(adf['drop_mv'])} mV / {_fmt(adf['added_copper_mm2'])} mm² / {_fmt(adf['via_changes'], 'd')} 孔"
                lines.append(
                    f"| `{arm_name}` | {cnt_txt} | {m_txt} | {d_txt} | "
                    f"{_fmt(adl.get('added_copper_mm2'), '+.2f')} | {_fmt(adl.get('via_changes'), '+d')} | "
                    f"{_fmt(adl.get('drop_margin_mv'), '+.2f')} |"
                )
            else:
                lines.append(f"| `{arm_name}` | {cnt_txt} | — | — | — | — | — |")
        lines.append("")

    lines.extend([
        "## 3. 端到端对照：电热裕量与物理扰动",
        "",
        "| 方法 | 离线达标 | 最差压降 mV | 压降余量 mV (%) | 最大温升 °C | 温升余量 °C (%) | 增铜 mm² | 移铜 mm² | 过孔变化 | 扰动代价 | 选中策略 |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
        f"| 原板 | 否 | {_fmt(base.get('drop_mv'))} | {_fmt(base_m.get('drop_margin_mv'), '+.2f')} ({_fmt(base_m.get('drop_margin_pct'), '+.1f')}%) | {_fmt(base.get('temp_c'))} | {_fmt(base_m.get('temp_margin_c'), '+.2f')} ({_fmt(base_m.get('temp_margin_pct'), '+.1f')}%) | 0.00 | 0.00 | 0 | 0.00 | `original` |",
    ])
    for arm in result.get("arms") or []:
        w = arm.get("worst") or {}
        m = arm.get("margins") or {}
        d = arm.get("disturbance") or {}
        arm_label = f"{arm.get('mode')}_{arm.get('provider')}" if arm.get("provider") else arm.get("mode")
        lines.append(
            f"| `{arm_label}` | {_fmt(arm.get('passed'))} | {_fmt(w.get('drop_mv'))} | "
            f"{_fmt(m.get('drop_margin_mv'), '+.2f')} ({_fmt(m.get('drop_margin_pct'), '+.1f')}%) | "
            f"{_fmt(w.get('temp_c'))} | {_fmt(m.get('temp_margin_c'), '+.2f')} ({_fmt(m.get('temp_margin_pct'), '+.1f')}%) | "
            f"{_fmt(d.get('added_copper_mm2'))} | {_fmt(d.get('removed_copper_mm2'))} | "
            f"{_fmt(d.get('via_changes'), 'd')} | {_fmt(d.get('cost'))} | `{arm.get('strategy') or arm.get('status') or '—'}` |"
        )

    lines.extend([
        "",
        "## 4. 端到端搜索开销、缓存命中与耗时",
        "",
        "| 方法 | 试修数 | 失败试修 (编辑/去重/粗筛/标称/全工况) | 粗筛 | 标称精算 | 全工况精算 | RailCache 命中/总计 | 几何缓存复用率 | 分阶段耗时 (编/粗/标/全 s) | 总耗时 s |",
        "| --- | ---: | --- | ---: | ---: | ---: | --- | ---: | --- | ---: |",
    ])
    for arm in result.get("arms") or []:
        cnt = arm.get("counts") or {}
        cs = arm.get("cache_stats") or {}
        rc = cs.get("rail_cache") or {}
        gc = cs.get("geometry_cache") or {}
        tm = arm.get("timings_s") or {}
        arm_label = f"{arm.get('mode')}_{arm.get('provider')}" if arm.get("provider") else arm.get("mode")
        if cnt:
            fail_str = (
                f"{cnt.get('edit_failed', 0)}/{cnt.get('duplicates', 0)}/"
                f"{cnt.get('coarse_failed', 0)}/{cnt.get('adaptive_failed', 0)}/{cnt.get('full_rejected', 0)}"
            )
            rc_str = f"{rc.get('hits', 0)}/{rc.get('total', 0)}" + (
                f" ({100*rc['hit_rate']:.0f}%)" if rc.get("hit_rate") is not None else ""
            )
            gc_str = f"{100*gc['reuse_rate']:.1f}%" if gc.get("reuse_rate") is not None else "—"
            phase_str = (
                f"{_fmt(tm.get('trial_edit_s'), '.2f')}/{_fmt(tm.get('coarse_s'), '.2f')}/"
                f"{_fmt(tm.get('adaptive_s'), '.2f')}/{_fmt(tm.get('full_s'), '.2f')}"
            )
            lines.append(
                f"| `{arm_label}` | {cnt.get('attempted', 0)} | {fail_str} | {cnt.get('coarse', 0)} | "
                f"{cnt.get('adaptive', 0)} | {cnt.get('full', 0)} | {rc_str} | {gc_str} | {phase_str} | {_fmt(arm.get('elapsed_s'), '.2f')} |"
            )
        else:
            lines.append(
                f"| `{arm_label}` | {arm.get('steps', '—')} | 回滚 {arm.get('rollbacks', 0)} | — | — | — | — | — | — | {_fmt(arm.get('elapsed_s'), '.2f')} |"
            )

    lines.extend([
        "",
        "注：探索模式下独立全工况复验 (`full`) 为保证无状态独立核查而禁用 `RailCache`，因此 `RailCache` 命中主要发生在标称/基线阶段，几何复用由 `CopperModel.updated` 跨工况/多角增量更新提供。",
        "",
        "## 5. 归因结论：选优准则 vs 搜索方法收益",
        "",
        f"- **最小扰动选优效果 (`disturbance_selection_effect`)**: `{attr.get('disturbance_selection_effect')}`",
        f"- **搜索方法本身收益是否可分辨 (`search_method_gain_distinguishable`)**: `{_fmt(attr.get('search_method_gain_distinguishable'))}`",
        f"- **混合搜索 `hybrid` 是否同时优于 `bayesian` / `nsga2`**: `{_fmt(attr.get('hybrid_outperforms_single_methods'))}`",
        f"- **一致占优搜索臂**: `{attr.get('consistent_search_method_winner') or '无（各方法在前沿不同区段互有胜负）'}`",
        f"- **综合判断**：{attr.get('summary', '')}",
        "",
    ])

    section_no = 6
    exp = result.get("experience_transfer")
    if exp:
        tp = exp.get("target_profile") or {}
        lines.extend([
            f"## {section_no}. 跨工程经验迁移实测（命中、未命中与影响）",
            "",
            f"- **目标板特征画像**: `{tp.get('layers')} 层`，中位线宽 `{_fmt(tp.get('width_mil'))} mil`，"
            f"走线 `{tp.get('tracks')}` 段，过孔 `{tp.get('vias')}` 个，负载 `{tp.get('loads')}` 个，"
            f"总电流 `{_fmt(tp.get('current_a'))} A`，电压 `{_fmt(tp.get('voltage_v'))} V`，铜厚 `{_fmt(tp.get('copper_oz'))} oz`",
            f"- **检索门禁**: 相似度阈值 `{_fmt(exp.get('threshold'))}`；共检核 `{exp.get('records_checked', 0)}` 条，"
            f"命中 `{exp.get('matched_records', 0)}` 条，未命中 `{exp.get('missed_records', 0)}` 条",
            "",
            "| 经验来源 | 相似度 | 阈值 | 命中 | 未命中原因 | 主要差异特征 | 源成功策略 | 匹配本地算子 |",
            "| --- | ---: | ---: | --- | --- | --- | --- | --- |",
        ])
        for entry in exp.get("entries") or []:
            gaps = ", ".join(entry.get("top_divergence_features") or []) or "—"
            src_ops = ", ".join(entry.get("source_strategies") or []) or "—"
            hit_ops = ", ".join(entry.get("matched_strategies") or []) or "—"
            lines.append(
                f"| `{entry.get('source')}` | {_fmt(entry.get('similarity'), '.4f')} | {_fmt(entry.get('threshold'))} | "
                f"{_fmt(entry.get('matched'))} | `{entry.get('miss_reason') or '—'}` | {gaps} | `{src_ops}` | `{hit_ops}` |"
            )
        imp = exp.get("impact_vs_autonomous")
        if imp:
            lines.extend([
                "",
                "| 对比项 (`autonomous_memory` − `autonomous`) | 记忆臂状态 | 检索命中数 | 交付文件相同 | Δ压降 mV | Δ温升 °C | Δ总改铜 mm² | Δ过孔 | Δ扰动代价 | Δ试修 | Δ耗时 s |",
                "| --- | --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
                f"| 实测影响 | `{imp.get('memory_arm_state')}` | {imp.get('retrieved_count', 0)} | {_fmt(imp.get('same_output_sha256'))} | "
                f"{_fmt(imp.get('delta_drop_mv'), '+.2f')} | {_fmt(imp.get('delta_temp_c'), '+.2f')} | "
                f"{_fmt(imp.get('delta_changed_copper_mm2'), '+.2f')} | {_fmt(imp.get('delta_via_changes'), '+d')} | "
                f"{_fmt(imp.get('delta_disturbance_cost'), '+.2f')} | {_fmt(imp.get('delta_attempted'), '+d')} | "
                f"{_fmt(imp.get('delta_elapsed_s'), '+.2f')} |",
                "",
                f"> **跨工程经验结论**：{imp.get('verdict', '')}",
                "",
            ])
        section_no += 1

    mc = result.get("model_comparison")
    if mc and mc.get("entries"):
        lines.extend([
            f"## {section_no}. 同版本云端模型决策与规则接管对照",
            "",
            "| 模型臂 | 模型标识 | 状态 | 离线达标 | 模型调用 | 有效决策 | 规则接管 (fallback) | 最差压降 mV | 最大温升 °C | 总改铜 mm² | 过孔变化 | 扰动代价 | 耗时 s |",
            "| --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ])
        for e in mc["entries"]:
            fb_txt = f"{e['fallback_count']} ({'是' if e['rule_takeover'] else '否'})"
            lines.append(
                f"| `{e['arm_id']}` | `{e.get('model') or '—'}` | `{e.get('state')}` | {_fmt(e.get('offline_passed'))} | "
                f"{e['llm_calls']} | {e['llm_decisions']} | {fb_txt} | {_fmt(e.get('drop_mv'))} | {_fmt(e.get('temp_c'))} | "
                f"{_fmt(e.get('changed_copper_mm2'))} | {_fmt(e.get('via_changes'), 'd')} | {_fmt(e.get('disturbance_cost'))} | {_fmt(e.get('elapsed_s'), '.2f')} |"
            )
        lines.extend([
            "",
            f"> **云端模型对照结论**：{mc.get('summary', '')}",
            "",
        ])

    return "\n".join(lines)


def compare(src, out, config, *, providers=(), experience=(), include_search_methods: bool = False):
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
    from physpcb.agent.search_experience import diagnose_transfer, read_experience, signature
    exp_records = read_experience(experience)
    memory_hashes = [sha256_file(p) for p in experience]
    original = _hashes(src)
    out.mkdir(parents=True, exist_ok=False)
    tx = _sandbox(src, out / "input", config)
    checkpoint = tx.begin("ablation")
    if original != _hashes(tx.project_dir):
        raise ValueError("Source copy differs")
    # Hybrid search defaults to a layered board. Apply this consistently to every arm.
    config = _with_board_defaults(config, tx.project)
    opts = config.optimization
    input_sha = sha256_file(tx.epcb2_path)
    manifest = asdict(config)
    manifest.pop("path")
    base = _assess(tx.project, config, None, dict(reasons=[], edits=0))
    base_pdn, required = corner_pdn(tx.project, tx.project, config, base, base)
    exp_diag = None
    if exp_records:
        target_profile = signature(tx.project, config.power_spec, base)
        local_plans = _proposals(tx.project, config, base.snapshots[0])
        exp_diag = diagnose_transfer(
            target_profile,
            exp_records,
            local_plans,
            source_labels=[Path(p).name for p in experience],
        )
    ref = Reference(tx.project, model=base.models[0])
    records = []
    pooled_verified_rows: list[dict[str, Any]] = []
    per_arm_frozen: dict[str, dict[str, Any]] = {}

    arm_iter = (
        _arms(providers, experience, include_search_methods=True)
        if include_search_methods
        else _arms(providers, experience)
    )
    for mode, key, paths in arm_iter:
        record = dict(mode=mode, provider=key, input_sha256=input_sha, comparable=False, passed=False)
        records.append(record)
        client = _CountDecisions(UnifiedLLMClient(key)) if key else None
        if client and not client.configured:
            record["state"] = "UNAVAILABLE"
            continue
        started = perf_counter()
        folder = out / (f"{mode}_{key}" if key else mode)
        try:
            # The rules arm has no search RNG. Random element IDs would still
            # change its PCB bytes and the traversal order of the DC solver.
            with candidate_ids(input_sha + "/" + mode, (key[1] for key in tx._log.records)):
                path, digest, selected, details = _execute(mode, tx.project_dir, folder, config, client, paths)
            raw_result = details.pop("_raw_result", None) if isinstance(details, dict) else None
            record.update(details)
            record["planning_s"] = round(perf_counter()-started, 4)
            record.update(_audit(path, digest, selected, config, tx.project, checkpoint, base, required))
            if raw_result is not None:
                arm_key = f"{mode}_{key}" if key else mode
                arm_pool = _collect_verified_pool(arm_key, folder, raw_result, config, ref, checkpoint)
                per_arm_frozen[arm_key] = compare_selection_policies(
                    arm_pool, config.power_spec, pool_label=f"{arm_key}_verified_pool",
                )
                pooled_verified_rows.extend(arm_pool)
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

    base_worst = _worst(base.data["corners"])
    base_pdn_ratio = base_pdn.get("worst_ratio") if base_pdn["verified"] else None
    pooled_frozen = compare_selection_policies(
        pooled_verified_rows, config.power_spec, pool_label="pooled_verified_candidates",
    )
    attribution = _analyze_search_attribution(per_arm_frozen, pooled_frozen, records)

    result = dict(version=__version__, benchmark_sha256=_fingerprint(src, False),
                  project_sha256=_digest(original), config_sha256=_digest(manifest), memory_sha256=memory_hashes,
                  search_seed=opts.exploration.get("seed"),
                  pcb_uuid=config.pcb_uuid, original_sha256=input_sha,
                  limits=dict(max_drop_mv=config.power_spec.max_drop_mv,
                              max_temp_rise_c=config.power_spec.max_temp_rise_c),
                  baseline=base_worst,
                  baseline_margins=_margins(base_worst, config.power_spec, pdn_ratio=base_pdn_ratio),
                  official_drc="not_requested", signed_off=False, max_rounds=opts.max_rounds,
                  max_full_candidates=opts.max_candidates, arms=records,
                  frozen_selection_comparison=dict(pooled=pooled_frozen, per_arm=per_arm_frozen),
                  search_method_attribution=attribution,
                  complete=all(r["comparable"] for r in records),
                  all_offline_passed=all(r["passed"] for r in records))
    if exp_diag is not None:
        result["experience_transfer"] = _summarize_experience_transfer(exp_diag, records)
    if any(r.get("provider") for r in records):
        result["model_comparison"] = _summarize_model_comparison(records)
    (out/"ablation.json").write_text(json.dumps(result, allow_nan=False, indent=2, ensure_ascii=False)+"\n",
                                      encoding="utf-8")
    (out/"ablation.md").write_text(render_ablation_markdown(result), encoding="utf-8")
    return result


def run(args):
    try:
        config = load_project_config(args.path, args.config)
        keys = [] if args.providers is None else [key.strip().lower() for key in args.providers.split(",")]
        seeds_raw = getattr(args, "seeds", None)
        if seeds_raw is not None:
            if keys or args.experience:
                raise ValueError("Paired search seeds currently compare local rules/search methods; run cloud and memory arms separately")
            result = compare_repeated(args.path, args.out, config, seeds=seeds_raw,
                                      resume=args.resume, report_md=args.report_md, seed_workers=args.seed_workers)
            print(json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False))
            return int(not result["complete"] or (args.strict and not result["all_requested_arms_passed"]))
        if getattr(args, "resume", False):
            raise ValueError("--resume requires --seeds")
        if getattr(args, "seed_workers", 1) != 1:
            raise ValueError("--seed-workers requires --seeds")
        result = compare(
            args.path,
            args.out,
            config,
            providers=keys,
            experience=args.experience,
            include_search_methods=bool(getattr(args, "include_search_methods", False)),
        )
        if getattr(args, "report_md", None):
            Path(args.report_md).write_text(render_ablation_markdown(result), encoding="utf-8")
    except (ValueError, OSError, RuntimeError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False))
    return int(not result["complete"] or (args.strict and not result["all_offline_passed"]))
