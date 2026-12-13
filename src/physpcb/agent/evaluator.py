"""PhysPCB-Bench Multi-Vendor Model Compatibility Evaluator (`physpcb eval`).

Evaluates the exact same PhysPCB-Agent version and benchmark suite (`cases/`)
across any configured LLM vendors (OpenAI, Anthropic, Gemini, DeepSeek, Qwen,
GLM, Kimi, MiniMax, Doubao, Grok, Mistral, Qianfan, Spark, Ollama) plus the
deterministic baseline, saving auditable JSON traces and generating
`evals/MODEL_MATRIX.md`.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from physpcb import __version__
from physpcb.agent.providers import BUILTIN_PROVIDERS, UnifiedLLMClient
from physpcb.agent.runtime import HealingRunResult, _new_findings, run_healing_loop
from physpcb.certificate import run_solver_diagnostics, summarize_delivery_verification
from physpcb.models import ConstraintLock, PowerSpec
from physpcb.report import generate_html_report


@dataclass
class CaseEvalOutcome:
    case_id: str
    passed: bool
    status: str
    elapsed_s: float
    rounds: int
    rollbacks: int
    before_drop_mv: float
    after_drop_mv: float
    dfm_after: int
    imp_viols_after: int
    lock_disp_mm: float
    failure_reasons: List[str]
    power_connectivity_before: bool
    power_connectivity_after: bool
    physical_status: str
    repair_contract_passed: bool
    pour_findings_after: List[str]
    official_drc: Dict[str, Any]
    file_integrity: Dict[str, Any]
    topology: Dict[str, Any]
    model_decisions: int = 0
    fallback_decisions: int = 0


def _check_contract(res: HealingRunResult, contract: Dict[str, Any]) -> List[str]:
    reasons: List[str] = []
    bm = res.before.summary_metrics()
    am = res.after.summary_metrics()
    physical_status = getattr(res, "physical_status", "") or res.status

    if contract.get("expect_infeasible"):
        if physical_status != "REJECTED_INFEASIBLE":
            reasons.append(f"Expected REJECTED_INFEASIBLE, got {physical_status}")
        if res.sha256_before != res.sha256_after:
            reasons.append("Infeasible board was modified (SHA-256 mismatch)")
        return reasons

    if contract.get("expect_rollback"):
        if not any(s.status == "ROLLED_BACK" for s in res.timeline):
            reasons.append("Expected at least 1 O(1) rollback step")

    if contract.get("expect_verified_multiphysics"):
        for stage, snapshot in (("before", res.before), ("after", res.after)):
            d = snapshot.ir_drop.diagnostics
            if not (snapshot.ir_drop.connectivity_verified and d.get("verified")
                    and d.get("mesh_converged") and d.get("cells", 0) > 0
                    and all(d.get(key, float("inf")) <= d["limits"][key]
                            for key in ("kcl_relative", "electrical_energy_relative", "thermal_energy_relative"))):
                reasons.append(f"{stage} rail requires a converged, conservative multilayer solve")
        residual = res.after.dfm.total_violations
        if physical_status != ("PARTIAL" if residual else "HEALED"):
            reasons.append("Physical verdict inconsistent with residual DFM violations")
        if residual > res.before.dfm.total_violations or _new_findings(
            res.before.dfm.findings, res.after.dfm.findings
        ):
            reasons.append("New DFM violations on the multilayer board")
        if (res.after.ir_drop.max_drop_mv > res.effective_limits["max_drop_mv"]
                or res.after.ir_drop.max_temp_rise_c > res.effective_limits["max_temp_rise_c"]):
            reasons.append("Multilayer rail exceeds configured limits")
    elif contract.get("expect_unverified_power"):
        if res.after.ir_drop.connectivity_verified or physical_status != "PARTIAL":
            reasons.append("Expected PARTIAL because the available copper geometry cannot verify the power path")
    elif contract.get("expect_residual_pour_findings"):
        reasons.extend(_check_partial_pour_repair(res, contract, physical_status))
    elif physical_status != "HEALED":
        reasons.append(f"Expected HEALED on the physical checks, got {physical_status}")

    min_drop_pct = contract.get("min_drop_reduction_pct")
    if min_drop_pct is not None:
        if not res.before.ir_drop.connectivity_verified or not res.after.ir_drop.connectivity_verified or bm["max_drop_mv"] <= 0:
            reasons.append("IR-Drop reduction could not be verified")
        else:
            actual_pct = (bm["max_drop_mv"] - am["max_drop_mv"]) / bm["max_drop_mv"] * 100.0
            if actual_pct < float(min_drop_pct):
                reasons.append(f"IR-Drop reduction {actual_pct:.1f}% < required {min_drop_pct}%")

    max_dfm = contract.get("max_dfm_after")
    if max_dfm is not None and am["dfm_violations"] > float(max_dfm):
        reasons.append(f"DFM violations after={am['dfm_violations']} > {max_dfm}")

    max_silk = contract.get("max_silk_after")
    if max_silk is not None and am["silk_violations"] > float(max_silk):
        reasons.append(f"Silkscreen-on-pad violations after={am['silk_violations']} > {max_silk}")

    max_imp = contract.get("max_impedance_violations_after")
    if max_imp is not None and am["impedance_violations"] > float(max_imp):
        reasons.append(f"Impedance violations after={am['impedance_violations']} > {max_imp}")

    max_clr = contract.get("max_clearance_after", 0)
    if am["clearance_violations"] > float(max_clr):
        reasons.append(f"Clearance violations after={am['clearance_violations']} > {max_clr}")

    if res.lock_displacement_mm > 0.001:
        reasons.append(f"Constraint lock displaced by {res.lock_displacement_mm} mm")

    return reasons


def _check_partial_pour_repair(
    res: HealingRunResult, contract: Dict[str, Any], physical_status: str
) -> List[str]:
    reasons = []
    before = res.before.pour_fdm
    after = res.after.pour_fdm
    if not before or not after or not before.verified or not after.verified:
        reasons.append("Copper pour baseline and repaired board must both have verified FDM solutions")
        return reasons

    expected = set(contract["expect_residual_pour_findings"])
    actual = {finding.code for finding in after.findings}
    if not actual <= expected:
        reasons.append(f"Expected residual copper pour findings {sorted(expected)}, got {sorted(actual)}")
    if physical_status != ("PARTIAL" if actual else "HEALED"):
        reasons.append("Physical verdict inconsistent with residual copper pour violations")

    before_j = before.peak_current_density_a_mm2
    after_j = after.peak_current_density_a_mm2
    target_pct = float(contract["min_pour_current_density_reduction_pct"])
    if before_j is None or before_j <= 0 or after_j is None:
        reasons.append("Copper pour peak current density reduction could not be verified")
    else:
        reduction_pct = (before_j - after_j) / before_j * 100.0
        if reduction_pct < target_pct:
            reasons.append(f"Copper pour current density reduction {reduction_pct:.1f}% < required {target_pct:g}%")

    # A PARTIAL run should pass this case for the expected pour findings alone.
    power = res.after.ir_drop
    limits = res.effective_limits
    if (
        not power.connectivity_verified
        or power.max_drop_mv > limits["max_drop_mv"]
        or power.max_temp_rise_c > limits["max_temp_rise_c"]
    ):
        reasons.append("The independently checked power traces did not meet their electrical and thermal limits")
    return reasons


def load_benchmark_cases(cases_dir: str | Path) -> List[Dict[str, Any]]:
    root = Path(cases_dir).resolve()
    cases: List[Dict[str, Any]] = []
    for spec_file in sorted(root.glob("*/case_spec.json")):
        data = json.loads(spec_file.read_text(encoding="utf-8"))
        data["_case_dir"] = str(spec_file.parent)
        cases.append(data)
    return cases


def _fingerprint(cases_dir, verify_cli):
    digest = hashlib.sha256(f"v{__version__}/official={verify_cli}".encode())
    for root in (Path(__file__).resolve().parents[1], Path(cases_dir)):
        for path in sorted(root.rglob("*")):
            if path.is_file() and (path.suffix in {".py", ".epcb2", ".eprj3", ".esch2"} or path.name == "case_spec.json"):
                digest.update(path.relative_to(root).as_posix().encode() + b"\0")
                digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def evaluate_provider_on_bench(
    cases_dir: str | Path,
    runs_dir: str | Path,
    *,
    provider_key: Optional[str] = None,
    model: Optional[str] = None,
    verify_cli: bool = False,
) -> Dict[str, Any]:
    """Run all PhysPCB-Bench cases against a single provider (or deterministic baseline when provider_key is None)."""
    cases = load_benchmark_cases(cases_dir)
    fingerprint = _fingerprint(cases_dir, verify_cli)
    client = UnifiedLLMClient(provider_key, model=model) if provider_key else None
    if client is not None and not client.configured:
        return {
            "version": __version__, "benchmark_fingerprint": fingerprint,
            "provider_key": provider_key,
            "vendor": client.spec.vendor,
            "model": client.spec.model,
            "status": "SKIPPED_NO_KEY",
            "api_key_env": client.spec.api_key_env,
            "passed_cases": 0,
            "total_cases": len(cases),
            "outcomes": [],
        }

    run_label = f"{provider_key}_{client.spec.model.replace(':', '_').replace('/', '_')}" if client else "baseline_deterministic"
    out_root = Path(runs_dir).resolve() / run_label
    out_root.mkdir(parents=True, exist_ok=True)

    outcomes: List[CaseEvalOutcome] = []
    t0 = time.perf_counter()

    for c in cases:
        cid = c["case_id"]
        proj_src = Path(c["_case_dir"]) / c.get("project_subdir", "project")
        ps = c["power_spec"]
        power_spec = PowerSpec(
            net_name=ps["net_name"],
            source_xy=tuple(ps["source_xy"]) if ps.get("source_xy") else None,
            source_designator=ps.get("source_designator"),
            source_pin=ps.get("source_pin"),
            source_pad_id=ps.get("source_pad_id"),
            source_layer_id=ps.get("source_layer_id"),
            source_return=ps.get("source_return"),
            element_limits=ps.get("element_limits", {}),
            thermal_model=ps.get("thermal_model", {}),
            pdn_model=ps.get("pdn_model", {}),
            loads=ps.get("loads", []),
            max_drop_mv=float(ps.get("max_drop_mv", 50.0)),
            max_temp_rise_c=float(ps.get("max_temp_rise_c", 25.0)),
            nominal_voltage_v=float(ps.get("nominal_voltage_v", 5.0)),
            copper_oz=ps.get("copper_oz"),
        )
        lk = c.get("lock", {})
        lock = ConstraintLock(
            locked_designators=list(lk.get("locked_designators", [])),
            locked_nets=list(lk.get("locked_nets", [])),
            forbid_layer_change=bool(lk.get("forbid_layer_change", False)),
            forbid_trace_widening=bool(lk.get("forbid_trace_widening", False)),
        )

        case_out = out_root / cid
        case_out.mkdir(parents=True, exist_ok=True)
        res = run_healing_loop(
            proj_src,
            case_out / "healed_project",
            power_spec,
            lock=lock,
            llm_client=client,
            stackup_code=c.get("stackup_code", "JLC04161H-7628"),
            pour_net=c.get("pour_net"),
            pour_source_xy=tuple(c["pour_source_xy"]) if c.get("pour_source_xy") else None,
            pour_loads=c.get("pour_loads"),
            verify_with_cli_drc=verify_cli,
            validate_v3_format=True,
            demonstrate_rollback_probe=bool(c.get("demonstrate_rollback_probe", False)),
        )
        reasons = _check_contract(res, c.get("contract", {}))
        repair_contract_passed = not reasons
        sources = getattr(res, "planning_sources", [])
        model_steps = sum(s.startswith("llm:") for s in sources)
        fallback_steps = sum(s.startswith("fallback:") for s in sources)
        if client and (fallback_steps or (not model_steps and res.status != "REJECTED_INFEASIBLE")):
            reasons.append("Incomplete model attribution or deterministic fallback")
        physical_status = getattr(res, "physical_status", "") or res.status
        final_pour = getattr(res.after, "pour_fdm", None)
        pour_findings_after = sorted({finding.code for finding in final_pour.findings}) if final_pour else []
        official_drc, file_integrity = summarize_delivery_verification(res, require_official_drc=verify_cli)
        if official_drc["status"] == "failed":
            reasons.append(f"Official DRC reported {official_drc['total_drc_errors']} errors")
        elif official_drc["status"] == "unverified":
            reasons.append("Required official DRC was not verified on the final saved PCB")
        if file_integrity["status"] != "matched":
            reasons.append(f"Final PCB SHA-256 check: {file_integrity['status']}")
        generate_html_report(res, case_out / "phys-report.html")
        am = res.after.summary_metrics()
        outcomes.append(
            CaseEvalOutcome(
                case_id=cid,
                passed=len(reasons) == 0,
                status=res.status,
                elapsed_s=res.elapsed_s,
                rounds=len(res.timeline),
                rollbacks=sum(1 for s in res.timeline if s.status == "ROLLED_BACK"),
                before_drop_mv=res.before.ir_drop.max_drop_mv,
                after_drop_mv=res.after.ir_drop.max_drop_mv,
                dfm_after=int(am["dfm_violations"]),
                imp_viols_after=int(am["impedance_violations"]),
                lock_disp_mm=res.lock_displacement_mm,
                failure_reasons=reasons,
                power_connectivity_before=res.before.ir_drop.connectivity_verified,
                power_connectivity_after=res.after.ir_drop.connectivity_verified,
                physical_status=physical_status,
                repair_contract_passed=repair_contract_passed,
                pour_findings_after=pour_findings_after,
                official_drc=official_drc,
                file_integrity=file_integrity,
                topology=getattr(res, "topology", {}),
                model_decisions=model_steps, fallback_decisions=fallback_steps,
            )
        )
        # Save sanitized trace JSON (never contains API keys)
        trace_payload = {
            "case_id": cid,
            "benchmark_fingerprint": fingerprint,
            "solver_diagnostics": run_solver_diagnostics(res),
            "version": __version__,
            "decision_source": res.decision_source,
            "planning_sources": sources,
            "status": res.status,
            "passed": len(reasons) == 0,
            "failure_reasons": reasons,
            "physical_status": physical_status,
            "repair_contract_passed": repair_contract_passed,
            "pour_findings_after": pour_findings_after,
            "official_drc": official_drc,
            "file_integrity": file_integrity,
            "before": res.before.summary_metrics(),
            "after": res.after.summary_metrics(),
            "topology": getattr(res, "topology", {}),
            "power_connectivity_before": res.before.ir_drop.connectivity_verified,
            "power_connectivity_after": res.after.ir_drop.connectivity_verified,
            "sha256_before": res.sha256_before,
            "sha256_after": res.sha256_after,
            "timeline": [asdict(s) for s in res.timeline],
        }
        (case_out / "trace.json").write_text(json.dumps(trace_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    passed_cnt = sum(1 for o in outcomes if o.passed)
    summary = {
        "version": __version__,
        "benchmark_fingerprint": fingerprint,
        "provider_key": provider_key or "baseline",
        "vendor": client.spec.vendor if client else "Deterministic Physics Baseline",
        "model": client.spec.model if client else f"physpcb-engine-v{__version__}",
        "status": "NO_CASES" if not cases else ("PASSED" if passed_cnt == len(cases) else "PARTIAL"),
        "passed_cases": passed_cnt,
        "total_cases": len(cases),
        "total_elapsed_s": round(time.perf_counter() - t0, 3),
        "repro_cmd": (
            f"physpcb eval --providers {provider_key} --cases {cases_dir}"
            if provider_key
            else f"physpcb eval --baseline-only --cases {cases_dir}"
        ) + (" --verify-cli" if verify_cli else ""),
        "trace_dir": str(out_root),
        "outcomes": [asdict(o) for o in outcomes],
    }
    (out_root / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


def write_model_matrix_md(results: List[Dict[str, Any]], output_md: str | Path) -> Path:
    """Render auditable Markdown compatibility matrix (`evals/MODEL_MATRIX.md`)."""
    lines: List[str] = [
        "# PhysPCB-Bench 多厂商模型兼容性实测矩阵（`MODEL_MATRIX`）",
        "",
        f"> 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} ｜ 代码版本：`v{__version__}` ｜ 话题：`#嘉立创EDA AI生态热身赛`",
        "> 同一版本与案例集，未配置的厂商单列。模型降级至规则规划时，该案例不计入厂商通过数。",
        f"> 本次基准指纹 `{next((r['benchmark_fingerprint'] for r in results if r.get('benchmark_fingerprint')), 'unavailable')}`",
        "",
        "| 厂商 / 模式 | 模型精确版本 | 通过案例 | 状态 | 总耗时 | 复现命令 |",
        "| :--- | :--- | :---: | :---: | :---: | :--- |",
    ]
    for r in results:
        if r["status"] == "SKIPPED_NO_KEY":
            cmd = f"`export {r.get('api_key_env')}=<KEY> && physpcb eval --providers {r['provider_key']}`"
            lines.append(f"| {r['vendor']} | `{r['model']}` | — | ⬜ 待配置 Key 实测 | — | {cmd} |")
        else:
            badge = {"PASSED": "✅ 全通", "NO_CASES": "❌ 未找到案例"}.get(r["status"], "🟡 部分通过")
            lines.append(
                f"| {r['vendor']} | `{r['model']}` | **{r['passed_cases']} / {r['total_cases']}** | {badge} | {r.get('total_elapsed_s', 0)}s | `{r['repro_cmd']}` |"
            )

    lines.extend(["", "## 分案例实测明细", ""])
    for r in results:
        if r["status"] == "SKIPPED_NO_KEY":
            continue
        lines.append(f"### {r['vendor']} (`{r['model']}`)")
        lines.append(f"模型决策 {sum(o.get('model_decisions', 0) for o in r.get('outcomes', []))} 次，"
                     f"规则接管 {sum(o.get('fallback_decisions', 0) for o in r.get('outcomes', []))} 次。")
        lines.append("")
        lines.append("| 案例 ID | 基准结果 | 运行状态 | 修复达标¹ | 官方 DRC | 文件完整性 | 压降变化 (mV) | 轮次 / 回滚 | DFM / 阻抗剩余 | 锁区位移 |")
        lines.append("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
        for o in r.get("outcomes", []):
            ok_str = "✅ PASS" if o["passed"] else "❌ FAIL"
            repair = {True: "通过", False: "失败"}.get(o.get("repair_contract_passed"), "未记录")
            drc = o.get("official_drc") or {}
            integrity = o.get("file_integrity") or {}
            drc_label = {
                "not_requested": "未请求", "passed": "已通过", "failed": "检查未通过", "unverified": "未验证",
            }.get(drc.get("status"), "未记录")
            file_label = {"matched": "哈希匹配", "mismatch": "哈希不匹配", "unverified": "未验证"}.get(
                integrity.get("status"), "未记录"
            )
            before_drop = "未验证" if o.get("power_connectivity_before") is False else f"{o['before_drop_mv']:.1f}"
            after_drop = "未验证" if o.get("power_connectivity_after") is False else f"{o['after_drop_mv']:.1f}"
            lines.append(
                f"| `{o['case_id']}` | {ok_str} | `{o['status']}` | {repair} | {drc_label} | {file_label} | "
                f"{before_drop} → {after_drop} | "
                f"{o['rounds']} / {o['rollbacks']} | {o['dfm_after']} / {o['imp_viols_after']} | {o['lock_disp_mm']:.4f} mm |"
            )
        lines.append("")
        for o in r.get("outcomes", []):
            for reason in o.get("failure_reasons", []):
                lines.append(f"- `{o['case_id']}` · {reason}")
        lines.append("")

    lines.append("¹ 已知残留违规可继续减少。违规未消除时必须拒绝放行，完全清零可通过。")

    out = Path(output_md)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines), encoding="utf-8")
    return out


def run_benchmark_matrix(
    cases_dir: str | Path = "cases",
    runs_dir: str | Path = "evals/runs",
    matrix_md: str | Path = "evals/MODEL_MATRIX.md",
    *,
    providers: Optional[List[str]] = None,
    include_baseline: bool = True,
    verify_cli: bool = False,
    merge_history: bool = True,
) -> List[Dict[str, Any]]:
    """Run benchmark matrix with optional incremental merge against historical runs_registry.json."""
    target_keys = providers if providers is not None else list(BUILTIN_PROVIDERS.keys())
    matrix_path = Path(matrix_md)
    registry_path = matrix_path.parent / "runs_registry.json"

    # Load previously verified vendor results so running a single new vendor never wipes prior records
    merged_by_key: Dict[str, Dict[str, Any]] = {}
    archived = []
    fingerprint = _fingerprint(cases_dir, verify_cli)
    if merge_history and registry_path.exists():
        try:
            for item in json.loads(registry_path.read_text(encoding="utf-8")):
                pk = str(item.get("provider_key") or "")
                if item.get("benchmark_fingerprint") != fingerprint:
                    archived.append(item)
                elif pk and item.get("status") != "SKIPPED_NO_KEY":
                    merged_by_key[pk] = item
        except Exception:
            pass

    current_run: List[Dict[str, Any]] = []
    if include_baseline:
        res_base = evaluate_provider_on_bench(cases_dir, runs_dir, provider_key=None, verify_cli=verify_cli)
        current_run.append(res_base)
        merged_by_key["baseline"] = res_base

    for pk in target_keys:
        res_pk = evaluate_provider_on_bench(cases_dir, runs_dir, provider_key=pk, verify_cli=verify_cli)
        current_run.append(res_pk)
        if res_pk.get("status") != "SKIPPED_NO_KEY":
            merged_by_key[pk] = res_pk

    if not merge_history:
        write_model_matrix_md(current_run, matrix_path)
        return current_run

    # Assemble canonical full matrix order: baseline + all built-in providers + any custom providers
    ordered_keys: List[str] = []
    if "baseline" in merged_by_key or include_baseline:
        ordered_keys.append("baseline")
    for pk in BUILTIN_PROVIDERS:
        if pk not in ordered_keys:
            ordered_keys.append(pk)
    for pk in merged_by_key:
        if pk not in ordered_keys:
            ordered_keys.append(pk)

    final_results: List[Dict[str, Any]] = []
    for pk in ordered_keys:
        if pk in merged_by_key:
            final_results.append(merged_by_key[pk])
        elif pk in BUILTIN_PROVIDERS:
            spec = BUILTIN_PROVIDERS[pk]
            final_results.append(
                {
                    "provider_key": pk,
                    "vendor": spec.vendor,
                    "model": spec.model,
                    "status": "SKIPPED_NO_KEY",
                    "api_key_env": spec.api_key_env,
                    "passed_cases": 0,
                    "total_cases": len(load_benchmark_cases(cases_dir)),
                    "outcomes": [],
                }
            )

    registry_path.parent.mkdir(parents=True, exist_ok=True)
    verified_only = [r for r in final_results if r.get("status") != "SKIPPED_NO_KEY"]
    registry_path.write_text(json.dumps(archived + verified_only, ensure_ascii=False, indent=2), encoding="utf-8")

    write_model_matrix_md(final_results, matrix_path)
    return final_results
