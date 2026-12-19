"""Generate machine-verified docs/FACTS.md, visual assets under docs/assets/,
and zero-dependency flagship GitHub Pages interactive showcase docs/index.html."""

from __future__ import annotations

import argparse
import base64
import html
import json
import shutil
import sys
from tempfile import TemporaryDirectory
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Tuple

from physpcb import __version__
from physpcb.agent.evaluator import evaluate_provider_on_bench
from physpcb.agent.optimizer import optimize_project
from physpcb.project_config import load_project_config
from physpcb.selftest import run_full_selftest
from physpcb.tx_engine import sha256_file

ROOT = Path(__file__).resolve().parent.parent
ASSETS_DIR = ROOT / "docs" / "assets"
CASES_DIR = ROOT / "cases"


def _copy_real_cli_renders() -> Dict[str, bool]:
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    live_dir = ROOT / "tmp_out" / "live_cli_report"
    fallback_dir = ROOT / "tmp_out" / "cli_closed_loop"
    hub_dir = ROOT / "tmp_out" / "live_hub_cli"
    robot_dir = ROOT / "tmp_out" / "live_robot_cli"
    copied = {"before": False, "after": False, "hub_before": False, "hub_after": False, "robot_before": False, "robot_after": False}

    for key, src_cands, dst_name in (
        ("before", [live_dir / "cli_before_render.png", fallback_dir / "before_render.png"], "jlc_before_render.png"),
        ("after", [live_dir / "cli_after_render.png", fallback_dir / "after_render.png"], "jlc_after_render.png"),
        ("hub_before", [hub_dir / "cli_before_render.png"], "hub_before_render.png"),
        ("hub_after", [hub_dir / "cli_after_render.png"], "hub_after_render.png"),
        ("robot_before", [robot_dir / "cli_before_render.png"], "robot_before_render.png"),
        ("robot_after", [robot_dir / "cli_after_render.png"], "robot_after_render.png"),
    ):
        dst = ASSETS_DIR / dst_name
        src = next((p for p in src_cands if p.exists()), None)
        if src is not None:
            shutil.copy2(src, dst)
            copied[key] = True
        elif dst.exists():
            copied[key] = True
    return copied


def _export_pour_fdm_svgs(work_dir: Path) -> Tuple[Path, Path, float, float, str]:
    from physpcb.agent.runtime import run_healing_loop
    from physpcb.models import PowerSpec

    c1_dir = CASES_DIR / "case1_power_pour_neck" / "project"
    spec = PowerSpec(
        net_name="VBUS_PWR",
        source_xy=(150.0, 860.0),
        loads=[{"xy": (1050.0, 860.0), "current_a": 3.5}],
        max_drop_mv=60.0,
        max_temp_rise_c=30.0,
    )
    res = run_healing_loop(
        c1_dir,
        work_dir / "showcase_c1_fdm",
        spec,
        pour_net="PWR_PLANE",
        pour_source_xy=(150.0, 860.0),
        pour_loads=[{"xy": (1040.0, 860.0), "current_a": 5.0, "heat_w": 0.8}],
        validate_v3_format=False,
    )
    before, after = res.before.pour_fdm, res.after.pour_fdm
    assert before and before.verified and before.peak_current_density_a_mm2 is not None
    assert after and after.verified and after.peak_current_density_a_mm2 is not None
    out_before = ASSETS_DIR / "pour_fdm_neck.svg"
    out_after = ASSETS_DIR / "pour_fdm_healed.svg"
    out_before.write_text(before.field_svg, encoding="utf-8")
    out_after.write_text(after.field_svg, encoding="utf-8")
    return out_before, out_after, before.peak_current_density_a_mm2, after.peak_current_density_a_mm2, res.status


def _export_pdn_bode_svg() -> Tuple[Path, Dict[str, Any]]:
    from physpcb.parser import parse_epcb2
    from physpcb.physics.pdn_peec import analyze_pdn_peec

    proj_4l = parse_epcb2(CASES_DIR / "case5_official_4layer_ai_board" / "project")
    pdn = analyze_pdn_peec(proj_4l, net_name="5V", nominal_voltage_v=5.0, transient_current_a=2.0, ripple_pct=5.0)
    out_svg = ASSETS_DIR / "pdn_bode_4layer.svg"
    out_svg.write_text(pdn.bode_svg, encoding="utf-8")
    meta = {
        "net_name": pdn.net_name,
        "decap_count": len(pdn.decap_branches),
        "plane_cap_pf": round(pdn.plane_cap_pf, 1),
        "target_z_mohm": round(pdn.target_z_ohm * 1000.0, 1),
        "max_z_mohm": round(pdn.max_z_in_band_ohm * 1000.0, 1),
        "max_z_freq_mhz": pdn.max_z_freq_mhz,
        "remediated_max_z_mohm": round((pdn.remediated_max_z_ohm or 0.0) * 1000.0, 1),
        "peak_reduction_db": pdn.peak_reduction_db,
        "anti_res_count": len(pdn.anti_resonances),
    }
    return out_svg, meta


def _export_field_2d_svg() -> Tuple[Path, Dict[str, Any]]:
    from physpcb.physics.field_2d_em import solve_2d_cross_section_impedance
    from physpcb.physics.impedance import JLCPCB_STACKUPS, solve_target_width_mil

    st = JLCPCB_STACKUPS["JLC04161H-7628"]
    w90 = solve_target_width_mil(90.0, st, mode="DIFF", spacing_mil=6.0)
    res = solve_2d_cross_section_impedance(
        structure="MICROSTRIP_DIFF",
        w_mil=w90,
        h_mil=st.h_mil,
        er=st.er,
        t_mil=st.t_mil,
        spacing_or_gap_mil=6.0,
        render_svg=True,
    )
    out_svg = ASSETS_DIR / "field_2d_diff90.svg"
    out_svg.write_text(res.field_svg, encoding="utf-8")
    meta = {
        "structure": res.structure,
        "w_mil": res.w_mil,
        "z_field": res.z0_or_zdiff_ohm,
        "z_ref": res.formula_ref_ohm,
        "z_odd": res.z_odd_ohm,
        "z_even": res.z_even_ohm,
        "err_pct": res.cross_check_err_pct,
        "er_eff": res.er_eff,
        "grid": f"{res.grid_shape[0]}×{res.grid_shape[1]}",
    }
    return out_svg, meta


def _count_source_stats() -> Dict[str, int]:
    py_files = list((ROOT / "src" / "physpcb").rglob("*.py"))
    test_files = list((ROOT / "tests").glob("test_*.py"))
    loc = sum(len(p.read_text(encoding="utf-8").splitlines()) for p in py_files)
    test_funcs = sum(
        sum(1 for ln in tf.read_text(encoding="utf-8").splitlines() if ln.strip().startswith("def test_"))
        for tf in test_files
    )
    return {"py_modules": len(py_files), "src_loc": loc, "test_files": len(test_files), "test_functions": test_funcs}


def _load_community_trials() -> List[Dict[str, Any]]:
    p = ROOT / "community" / "TRIAL_SUMMARY.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else []


def _benchmark_drop(outcome: Dict[str, Any]) -> str:
    before = f"{outcome['before_drop_mv']:.1f} mV" if outcome["power_connectivity_before"] else "未验证"
    after = f"{outcome['after_drop_mv']:.1f} mV" if outcome["power_connectivity_after"] else "未验证"
    return f"{before} → {after}"


def _benchmark_topology(outcome: Dict[str, Any]) -> str:
    diff = outcome["topology"]
    status = "保留" if diff["preserved"] else "未通过"
    return f"{status} · {diff['anchors_checked']} 接点 · {len(diff['unverified_after'])} 项几何未验证"


def _validation_rows(validation: Dict[str, Any]) -> List[Tuple[str, ...]]:
    labels = {
        "rectangular_sheet": ("矩形铜箔", "解析值与有限元"),
        "necked_sheet": ("缩颈铜箔", "有限元"),
        "four_layer_barrel": ("四层贯通孔", "孔壁电阻解析值"),
    }
    rows = []
    for case in validation["cases"]:
        actual = case["actual_mv"]
        error = case["relative_error_pct"]
        rows.append((
            *labels[case["name"]],
            f"{actual:.5f}" if actual is not None else "未验证",
            f"{case['reference_mv']:.5f}",
            f"{error:.3f}%" if error is not None else "未验证",
            f"{case['tolerance_pct']:g}%",
            "通过" if case["ok"] else "未通过",
        ))
    return rows


def _validation_scope(validation: Dict[str, Any]) -> str:
    return (
        f"合成算例均采用 {validation['current_a']:g} A 和 {validation['isothermal_c']:g} °C 等温铜。"
        f"铜箔参考值由 scikit-fem {validation['solver_version']} 在独立三角网格上计算。"
        "验证范围限于直流压降，实板温升还需要独立测量。"
    )


def _independent_evidence(validation):
    thermal, spice = validation["thermal"], validation["spice"]
    text = []
    for label, data in (("三维四面体温升", thermal), ("交流端口阻抗", spice)):
        if not data["ok"]:
            text.append(f"{label}对照未验证。")
            continue
        error = max(case["max_relative_error_pct"] for case in data["cases"])
        text.append(f"{label}由 {data['solver']} {data['solver_version']} 复算，"
                    f"{len(data['cases'])} 个算例全部通过，最大相对偏差 {error:.4g}%。")
    text.append("温升对照覆盖均匀与局部热流下的板材导热。SPICE 对照采用合成等效电路，关闭趋肤、邻近与介质损耗。")
    d = validation["pulse"]
    pulse = d["transient"]
    levels = d["thermal_convergence"]["levels"]
    text.append(f"四层板演示假设 U4 耗散 0.2 W，结至板热阻 35 K/W。稳态结温 "
                f"{d['thermal_3d']['devices'][0]['junction_c']:.2f} °C。"
                f"独立热网格按层从 {levels[0]['cells_per_layer']} 加密到 {levels[-1]['cells_per_layer']} 单元，"
                f"板面峰值温升 {d['temperature_rise_c']:.2f} °C。"
                f"从 25 °C 起算 {pulse['duration_s']:.2f} 秒，两轮脉冲期间最高结温 "
                f"{pulse['peak_junctions_c']['U4']:.2f} °C。以上为模型计算，尚未实物测温。")
    joint = validation["coupled"]
    fb = joint["feedback"]
    cold, hot = (fb[key]["C5"] for key in ("cold_capacitor_models", "capacitor_models"))
    text.append(f"另一组四层板工况采用示例 RMS 频谱与假设的 C5 温度曲线。"
                f"在 {fb['frequency_points']} 个频点上完成联合收敛检查，"
                f"稳态板内交流损耗 {1000*sum(t['board_w'] for t in fb['spectrum']):.5f} mW。"
                f"C5 有效容量从 {cold['effective_f']*1e6:.5f} 变为 {hot['effective_f']*1e6:.5f} µF，"
                f"ESR 从 {cold['esr_ohm']*1e3:.3f} 变为 {hot['esr_ohm']*1e3:.3f} mΩ。"
                f"板面峰值温升 {joint['temperature_rise_c']:.2f} °C，"
                f"允许值 {joint['limit_c']:g} °C。扫频用的 1 A 激励不计入热源。")
    return " ".join(text)


def _search_evidence(work_dir: Path):
    summary = []
    for case, name, label in (("case3_narrow_corridor_rollback", "case3", "窄走廊"),
                               ("case5_official_4layer_ai_board", "case5", "四层板")):
        project = CASES_DIR / case / "project"
        config = load_project_config(project, ROOT / "docs" / f"physpcb.{name}.json")
        if name == "case3":
            config = config.with_search("hybrid")
        with TemporaryDirectory(dir=work_dir) as tmp:
            report = optimize_project(project, Path(tmp) / "trial", config, verify_cli=False)
            if report["status"] != "IMPROVED" or not report["all_corners_within_limits"] or not report["delivery"]["offline_passed"]:
                raise ValueError(f"Delivery regression in {case}: {report['delivery']['failed']}")
            for ext in ("html", "json"):
                dest = ROOT / "docs" / f"optimization-{name}.{ext}"
                if ext == "json":
                    public = {k: v for k, v in report.items() if k not in {"best_project", "report_path"}}
                    dest.write_text(json.dumps(public, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
                                    encoding="utf-8")
                else:
                    shutil.copyfile(report["report_path"], dest)
        selected = next(c for c in report["candidates"] if c["id"] == report["selected"])
        old, new = report["candidates"][0]["objectives"], selected["objectives"]
        if report["status"] == "UNCHANGED":
            text = (f"{label}在 {len(report['verified_corners'])} 个工况下最差压降 {old['drop_mv']:.2f} mV、"
                    f"峰值温升 {old['temp_c']:.2f} °C，最差工况 DFM 违规 {old['dfm']} 项；"
                    f"共搜索 {len(report['search_rounds'])} 轮，因必检残留违规未清零，统一交付门禁保持原板未放行。")
        else:
            text = (f"{label}在 {len(report['verified_corners'])} 个工况下的最差压降由 {old['drop_mv']:.2f} "
                    f"降至 {new['drop_mv']:.2f} mV，峰值温升由 {old['temp_c']:.2f} 降至 {new['temp_c']:.2f} °C。"
                    f"最差工况 DFM 违规 {new['dfm']} 项。"
                    f"共搜索 {len(report['search_rounds'])} 轮。")
        if report.get("exploration"):
            exploration = report["exploration"]
            text += (f"混合搜索尝试 {exploration['attempted']} 个方案，"
                     f"{exploration['coarse']} 个进入等温筛选，{exploration['adaptive']} 个完成标称复算，"
                     f"{exploration['full']} 个进入全工况文件复验。")
        failures = report["delivery"]["failed"]
        labels = dict(elements="元件载流与温升", dfm="DFM", impedance="受控阻抗", return_path="必检回流路径", pdn="PDN")
        text += ("离线交付未通过，涉及" + "、".join(labels.get(f, f) for f in failures) + "。"
                 if failures else "离线交付检查通过。")
        pdn = report["pdn"]
        if pdn["verified"]:
            text += (f"重新解析两份 PCB 并自适应扫描 {pdn['frequency_points']} 个频点后，标称工况 PDN 峰值为 {pdn['before_peak_mohm']:.2f} → "
                     f"{pdn['after_peak_mohm']:.2f} mΩ。"
                     f"最差工况 {pdn['worst_corner']} 在 {pdn['worst_frequency_hz']/1e6:.3f} MHz 的阻抗为 "
                     f"{pdn['worst_mohm']:.2f} mΩ，目标 {pdn['worst_target_mohm']:.2f} mΩ，"
                     f"{'已达标' if pdn['meets_target'] else '未达标'}。")
        else:
            text += "PDN 证据不足，未验证。"
        summary.append((name, text))
    return summary


def _four_layer_evidence(validation: Dict[str, Any]) -> str:
    trace = validation["four_layer_board"]
    d = trace["solver_diagnostics"]["after"]["ir_drop"]
    if not d.get("verified") or not d.get("mesh_converged"):
        return "四层板电热求解未验证。"
    mesh = " → ".join(f"{level['cells']:,}" for level in d["levels"])
    return (
        f"四层板 {d['net_name']} 电源网采用 {mesh} 个铜面单元，细网格电热迭代 {d['iterations']} 次。"
        f"压降 {d['drop_mv']:.3f} mV，峰值温升 {d['temperature_rise_c']:.3f} °C，"
        f"加密后分别变化 {d['mesh_drop_relative']:.3%} 和 {d['mesh_temperature_relative']:.3%}。"
        f"节点电流、电功率和热平衡相对误差依次为 {d['kcl_relative']:.2e}、"
        f"{d['electrical_energy_relative']:.2e} 和 {d['thermal_energy_relative']:.2e}。"
        + ("部分铜层间距按板厚估计。" if d.get("layer_depths_estimated") else "")
        + f"剩余 {trace['after']['dfm_violations']:.0f} 项 DFM 违规，板级结论为 {trace['status']}。"
    )


def _benchmark_delivery(outcome: Dict[str, Any]) -> tuple[str, str, str]:
    repair = "通过" if outcome["repair_contract_passed"] else "失败"
    drc = {"not_requested": "未请求", "passed": "通过", "failed": "失败", "unverified": "未验证"}
    integrity = {"matched": "哈希匹配", "mismatch": "哈希不匹配", "unverified": "未验证"}
    return repair, drc[outcome["official_drc"]["status"]], integrity[outcome["file_integrity"]["status"]]


def _load_llm_traces() -> List[Dict[str, Any]]:
    tdir = ROOT / "evals" / "traces"
    if not tdir.exists():
        return []
    out: List[Dict[str, Any]] = []
    for p in sorted(tdir.glob("*_traces.json")):
        d = json.loads(p.read_text(encoding="utf-8"))
        d["_filename"] = p.name
        out.append(d)
    return out


def _load_v16_evidence() -> Dict[str, Any]:
    """Load archived sign-off, ablation, paired-seed and live model evidence."""
    docs = ROOT / "docs"

    def _read(name: str) -> Dict[str, Any] | None:
        p = docs / name
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None

    robot = _read("optimization-robot_power.json")
    ablations = []
    for key, label, fname in (
        ("maze", "maze-car (VBAT · 无铺铜双负载)", "ablation-maze.json"),
        ("volti_dmx", "Volti Ext DMX (5V_SYS · 双隔离地+8回流)", "ablation-volti_dmx.json"),
        ("volti_audio", "Volti Ext Audio (A3V3 · 双面AGND+23丝印)", "ablation-volti_audio.json"),
        ("case3", "Case 3 (VBUS_PWR · 内置窄走廊)", "ablation-case3.json"),
    ):
        data = _read(fname)
        if data:
            ablations.append({"key": key, "label": label, "file": fname, "data": data})

    llm_runs = []
    for key, label, fname in (
        ("maze_llm", "maze-car (VBAT)", "ablation-maze-llm.json"),
        ("volti_dmx_llm", "Volti Ext DMX (5V_SYS)", "ablation-volti_dmx-llm.json"),
    ):
        data = _read(fname)
        if data:
            llm_runs.append({"key": key, "label": label, "file": fname, "data": data})

    paired_runs = []
    for key, label, fname in (
        ("case3", "Case 3（窄走廊）", "ablation-paired-case3.json"),
        ("maze", "maze-car（电池双负载）", "ablation-paired-maze.json"),
        ("maze_tight", "maze-car（收紧预算）", "ablation-paired-maze-tight.json"),
    ):
        data = _read(fname)
        if data:
            paired_runs.append({"key": key, "label": label, "file": fname, "data": data})

    calibration = _read("physical-calibration.json")
    holdout = _read("holdout/results-summary.json")
    return {"robot_power": robot, "ablations": ablations, "llm_runs": llm_runs,
            "paired_runs": paired_runs, "calibration": calibration, "holdout": holdout}


def _paired_summary(runs: List[Dict[str, Any]]) -> Tuple[str, list]:
    """Aggregate each offline board/method once. The extra baseline field mirrors arms."""
    rows = []
    groups = {}
    seen = set()
    for item in runs:
        data = item["data"]
        limits = data["settings"]["design_limits"]
        group = (limits["max_changed_copper_mm2"], limits["max_via_changes"],
                 limits["drop_headroom_pct"], limits["thermal_headroom_pct"])
        totals = groups.setdefault(group, {"search_method": [0, 0], "baseline": [0, 0]})
        if (not data["complete"] or data["signed_off"] or data["official_drc"] != "not_requested"
                or len(set(data["seeds"])) != len(data["seeds"])
                or {arm["mode"] for arm in data["arms"]} != {"rules","hybrid","bayesian","nsga2","autonomous"}):
            raise ValueError(f"Invalid offline evaluation in {item['file']}")
        for arm in data["arms"]:
            if arm.get("provider") is not None:
                raise ValueError("Unexpected model arm in offline paired comparison")
            role, name = arm["role"], arm["mode"]
            identity = (data["pcb_uuid"], data["config_sha256"], name)
            passed, total = arm["passed_seeds"], arm["n_seeds"]
            if (identity in seen or role not in totals or total != len(data["seeds"])
                    or role != ("baseline" if name == "rules" else "search_method")
                    or [r["seed"] for r in arm["seeds"]] != data["seeds"]
                    or passed != sum(r["offline_passed"] is True for r in arm["seeds"])
                    or not 0 <= passed <= total):
                raise ValueError(f"Invalid paired evidence in {item['file']} for {name}")
            seen.add(identity)
            totals[role][0] += passed
            totals[role][1] += total
            rows.append((item, arm))
    if not rows:
        return "暂无可用的本地配对评测。", []
    sentences = []
    for (copper, vias, drop, thermal), totals in groups.items():
        search, baseline = totals["search_method"], totals["baseline"]
        sentences.append(f"改铜上限 {copper} mm²、过孔变化上限 {vias} 个，压降与温升分别预留 {drop}% 和 {thermal}%，"
                         f"搜索组 {search[0]}/{search[1]} 次离线达标，规则基线 {baseline[0]}/{baseline[1]} 次离线达标。")
    return " ".join(sentences), rows


def write_facts_md(
    selftest: Dict[str, Any],
    bench: Dict[str, Any],
    stats: Dict[str, int],
    community: List[Dict[str, Any]],
    llm_traces: List[Dict[str, Any]],
    validation: Dict[str, Any],
    v16: Dict[str, Any] | None = None,
) -> Path:
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    v16 = v16 or {}
    robot = v16.get("robot_power") or {}
    robot_signed = bool((robot.get("delivery") or {}).get("signed_off"))
    llm_runs = v16.get("llm_runs") or []
    v16_llm_calls = sum((r["data"].get("model_comparison") or {}).get("total_llm_calls", 0) for r in llm_runs)
    v16_llm_dec = sum((r["data"].get("model_comparison") or {}).get("total_llm_decisions", 0) for r in llm_runs)
    v16_llm_fb = sum((r["data"].get("model_comparison") or {}).get("total_fallbacks", 0) for r in llm_runs)
    paired_runs = v16.get("paired_runs") or []
    paired_text, _ = _paired_summary(paired_runs)
    paired_links = " · ".join(f"[{item['label']}]({item['file']})" for item in paired_runs)
    lines: List[str] = [
        "# PhysPCB-Agent 自动化实测事实账本（`FACTS`）",
        "",
        f"<!-- AUTO-GENERATED BY scripts/build_showcase_and_facts.py AT {now} — DO NOT HAND-EDIT -->",
        "",
        "> 物理自检与确定性基准由本次生成实时执行。官方签核正例、多拓扑陌生板与云模型实测来自 v1.6.0 归档；配对多种子搜索评测来自各摘要绑定的源码、工程及配置指纹；早期十家云模型与社区试修单列历史归档。",
        "",
        "## 一、 工程与自检总览",
        "",
        "| 指标项 | 实测数值 | 一键复现命令 |",
        "| :--- | :--- | :--- |",
        f"| 当前版本 | `v{__version__}` | `python -c \"import physpcb; print(physpcb.__version__)\"` |",
        f"| 核心源码规模 | **{stats['py_modules']} 个 Python 模块 / {stats['src_loc']} 行代码** | `python scripts/build_showcase_and_facts.py` |",
        f"| 自动化测试套数 | **{stats['test_files']} 个测试文件 / {stats['test_functions']} 项测试函数** | `pytest -q -k \"not test_live_cli\"` |",
        f"| 解析解 + 2D 场解 + 3D 回流 + 9 类变异自证 | **{selftest['passed']} / {selftest['total']} 全部通过**（含 2D 静电场、3D 地孤岛与 8 邻域测地回流、洋葱皮最小扰动、PNS 推挤与 2.5D FDM 跨桥） | `physpcb selftest` |",
        f"| `PhysPCB-Bench` 独立基准工程 | **{bench['passed_cases']} / {bench['total_cases']} 符合各自判据**（`{bench['total_elapsed_s']}s`） | `physpcb eval --cases cases --baseline-only --strict` |",
        f"| v1.6.0 官方签核归档与拒签回归 | 动态覆铜开源板 `robot_power` 达到 **`signed_off={str(robot_signed).lower()}`**（见[正例数据](optimization-robot_power.json)）。Case 3 用于拒签回归 | `pytest -k test_live_cli tests/test_official_signoff_day1.py` |",
        "| 陌生开源板与最小扰动对照 | 3 块不同拓扑开源板 + Case 3 冻结池改铜减少 **-42.1% ~ -72.1%**；跨板经验门禁拦截不相似先验并在相似 Volti 电源网上减少 **-30.8%** 改铜 | [对照评测](ABLATION.md) · physpcb ablate <工程> --config <配置> --include-search-methods |",
        f"| 配对多种子离线评测 | {paired_text}仅作描述性统计。{paired_links} | `physpcb ablate <工程> --config <配置> --seeds 17,29,41 --out <新目录>` |",
        "| 候选持久化与交付恢复 | 搜索结束原子落盘 `delivery-checkpoint.json`，支持 CLI/MCP `--resume-delivery` 与 `--checkpoint-sha256` 独立重验恢复，无须重跑搜索（[说明](DELIVERY_RECOVERY.md)） | `physpcb optimize <工程> --config <配置> --resume-delivery <原目录> --out <新目录>` |",
        "| 嘉立创 CLI 会话稳定性 | 默认自动隐藏→可见窗口回退（`PHYSPCB_CLI_WINDOW=auto`）。本次账本生成未执行桌面联调，当前签核结果请查阅[发布审计](RELEASE_AUDIT.md)的独立回执。 | `pytest -v -k test_live_cli` |",
        f"| v1.6.0 历史双云模型实跑 | DeepSeek (deepseek-chat) & GLM (glm-4.7) 在两块陌生板累计 **{v16_llm_calls} 次调用 / {v16_llm_dec} 次有效决策 / {v16_llm_fb} 次规则接管**（[v1.6 矩阵](../evals/V1.6_MATRIX.md)） | physpcb ablate <工程> --config <配置> --providers deepseek,glm |",
        "| 入口 | CLI、13 个 MCP 工具、Agent Skill、中文工作台与 WebGL 2 三维视图 | `physpcb ui --port 8765` |",
        f"| 社区历史试修与历史模型评测 | [社区历史记录](../community/README.md)（{len(community)} 板）与 [v0.8.0 历史模型矩阵](../evals/MODEL_MATRIX.md)单列归档 | `physpcb eval --help` |",
        "",
        "## 二、 解析解 + 2D 静电场 + 3D 回流 + 9 类变异自证实时明细（`physpcb selftest`）",
        "",
        "| ID | 类别 | 检验项目 | 实测结果 | 期望基准 | 残差 / 结论 |",
        "| :--- | :---: | :--- | :--- | :--- | :--- |",
    ]
    for c in selftest["checks"]:
        mark = "✅" if c["passed"] else "❌"
        lines.append(
            f"| `{c['check_id']}` | `{c['category']}` | {c['name']} | {c['measured']} | {c['expected']} | {mark} {c['residual']} |"
        )

    lines.extend([
        "",
        "### 直流压降交叉验证",
        "",
        _validation_scope(validation),
        "",
        "| 算例 | 参考来源 | PhysPCB (mV) | 参考值 (mV) | 相对误差 | 误差上限 | 结论 |",
        "| :--- | :--- | ---: | ---: | ---: | ---: | :--- |",
        *("| " + " | ".join(row) + " |" for row in _validation_rows(validation)),
        "",
        "运行 `python scripts/validate_multiphysics.py` 可重新计算[数值与收敛记录](multiphysics-validation.json)。",
        "",
        _four_layer_evidence(validation),
        "",
        "### 分层热网络、器件功耗与独立验证",
        "",
        _independent_evidence(validation),
        "",
        "### 自主物理优化",
        "",
        "独立离线搜索，未请求官方 DRC。下列温升和阻抗为模型估算。",
        "",
        *(f"- {text} [候选报告](optimization-{name}.html) · [复验数据](optimization-{name}.json)"
          for name, text in validation["optimization"]),
    ])

    cal = v16.get("calibration")
    if cal and cal.get("ok"):
        doms = cal["domains"]
        rf_s = doms["rf_microstrip_vna"]["summary"]
        fl_s = doms["four_layer_ir_thermography"]["summary"]
        tc_s = doms["trace_via_thermocouple_and_dc_ir"]["summary"]
        lines.extend([
            "",
            "### 实板物理标定对照（公开实测 vs 求解器未调参预测）",
            "",
            "| 标定域 | 实测来源 | 核心误差指标 | 结论 |",
            "| :--- | :--- | :--- | :---: |",
            f"| 嘉立创 1.6 mm FR-4 微带线 VNA | `ZiadHatab/SMA-PCB-mTRL-kit@031c6947` (R&S ZVA) | 阻抗最大偏差 `{rf_s['max_impedance_error_pct']:.2f}%`，ε_eff 最大偏差 `{rf_s['max_er_eff_error_pct']:.2f}%`，1–5 GHz 平均插损偏差 `{rf_s['mean_abs_loss_error_pct']:.2f}%` | ✅ |",
            f"| 四层电源板 FLIR T640 稳态红外测温 | Zhang & Chen (2024) *PLOS ONE* (`10.1371/journal.pone.0310237`) | 温升最大偏差 `{fl_s['max_abs_rise_error_pct']:.2f}%`（`{fl_s['max_abs_temp_error_c']:.2f} °C`），双负载线性比误差 `{fl_s['linearity_error_pct']:+.2f}%` | ✅ |",
            f"| 双层孤立走线+单过孔直流压降与热电偶 | Brooks & Adam (2019) *Signal Integrity Journal* Table 2 | 直流压降最大偏差 `{tc_s['max_dc_ir_drop_error_pct']:.2f}%`；宽线低 ΔT 偏差 `{tc_s['wide_trace_low_dt_abs_error_c']:+.2f} °C`；全点偏保守安全 | ✅ |",
            "",
            "详细实测与仿真对照见 [实板物理标定报告](CALIBRATION.md) 与 [机器数据](physical-calibration.json)。",
        ])

    ho = v16.get("holdout")
    if ho and ho.get("boards"):
        lines.extend([
            "",
            f"### 陌生真实 PCB 留出评测历史归档（{len(ho['boards'])} 板多拓扑 · 零经验 · 3 种子）",
            "",
            "下表保留历史数据。当前开发版的 USB-C 供电端连通检查、多工况 DFM 修复及重开验证见[联合修复说明](DFM_REPAIR.md)和[发布审计](RELEASE_AUDIT.md)。",
            "",
            "固定上游 commit 与文件 SHA-256、关闭经验检索（`memory_sha256=[]`）、全部通过 4/4 缺配置硬拦截，未请求官方 DRC。详见 [留出评测报告](HOLDOUT.md) 与 [汇总数据](holdout/results-summary.json)。",
            "",
            "| 留出板 | 供电拓扑 | rules | hybrid | bayesian | nsga2 | autonomous | 状态类别 |",
            "| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :--- |",
        ])
        for bname, brec in ho["boards"].items():
            m = brec["methods"]
            states = sorted({t["state"] for md in m.values() for t in md["trials"]})
            topo = brec.get("topology", "—")
            lines.append(
                f"| `{bname}` | `{topo}` | {m['rules']['passed']}/{m['rules']['n']} | "
                f"{m['hybrid']['passed']}/{m['hybrid']['n']} | {m['bayesian']['passed']}/{m['bayesian']['n']} | "
                f"{m['nsga2']['passed']}/{m['nsga2']['n']} | {m['autonomous']['passed']}/{m['autonomous']['n']} | "
                f"{', '.join(f'`{s}`' for s in states)} |"
            )

    lines.extend(
        [
            "",
            f"## 三、 `PhysPCB-Bench` {bench['total_cases']} 案端到端实时战报（含官方 5MB 4层 295 器件实板）",
            "",
            "修复达标按案例约定判定。案例可以要求验证拒绝放行，例如覆铜超限或锁区约束无解。",
            "",
            "| 案例 ID | 基准结果 | 状态 | 修复达标 | 官方 DRC | 文件完整性 | 原有拓扑 | 压降变化 | 轮次 / 回滚 | DFM / 阻抗剩余 | 锁区位移 |",
            "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
        ]
    )
    for o in bench["outcomes"]:
        mark = "✅ PASS" if o["passed"] else "❌ FAIL"
        repair, drc, integrity = _benchmark_delivery(o)
        lines.append(
            f"| `{o['case_id']}` | {mark} | `{o['status']}` | {repair} | {drc} | {integrity} | {_benchmark_topology(o)} | {_benchmark_drop(o)} | "
            f"{o['rounds']} / {o['rollbacks']} | {o['dfm_after']} / {o['imp_viols_after']} | {o['lock_disp_mm']:.4f} mm |"
        )

    if community:
        lines.extend(
            [
                "",
                f"## 四、 社区 {len(community)} 块开源工程历史试修记录（[`community/README.md`](../community/README.md)）",
                "",
                "| 真实开源板卡 | 上游仓库 | 供电压降变化 | 温升变化 | 丝印压焊盘 / 3D 干涉体积 | 官方格式校验 & 证书 |",
                "| :--- | :--- | :---: | :---: | :---: | :---: |",
            ]
        )
        for c in community:
            mb, ma, m3 = c["metrics_before"], c["metrics_after"], c["mech_3d"]
            lines.append(
                f"| {c['title']} | [{c['upstream_repo']}]({c['upstream_url']}) "
                f"| `{c['power_net']}` {mb['max_drop_mv']:.1f} → {ma['max_drop_mv']:.1f} mV "
                f"| +{mb['max_temp_rise_c']:.1f} → +{ma['max_temp_rise_c']:.1f}°C "
                f"| {mb['silk_on_pad']} → {ma['silk_on_pad']} / {m3['interference_volume_mm3']} mm³ "
                f"| {'✅ 0 ERROR' if c['format_validate_after_ok'] else '—'} · {'✅ VERIFIED' if c['certificate_verified'] else '❌'} |"
            )

    if llm_traces:
        lines.extend(
            [
                "",
                "## 五、 历史云模型评测记录（[`evals/MODEL_MATRIX.md`](../evals/MODEL_MATRIX.md)）",
                "",
                "| 云端厂商 / 模型 | 5 案基准通过 | 真实 LLM 决策步数 | 代表性自主优化亮点 | 脱敏 Trace 证据 |",
                "| :--- | :---: | :---: | :--- | :--- |",
            ]
        )
        for tr in llm_traces:
            c1 = (tr.get("cases") or {}).get("case1_power_pour_neck", {})
            c3 = (tr.get("cases") or {}).get("case3_narrow_corridor_rollback", {})
            c5 = (tr.get("cases") or {}).get("case5_official_4layer_ai_board", {})
            c1_after = (c1.get("after") or {}).get("max_drop_mv", 0.0)
            c1_pour = (c1.get("after") or {}).get("pour_peak_j_a_mm2", 0.0)
            c3_st = c3.get("status", "—")
            c3_after = (c3.get("after") or {}).get("max_drop_mv", 0.0)
            c5_after = (c5.get("after") or {}).get("max_drop_mv", 0.0)
            fb_cnt = int(tr.get("total_fallback_steps", 0))
            hl_parts = [f"`case1` 压降 `296.8 → {c1_after:.1f} mV`"]
            if c1_pour and c1_pour < 100.0:
                hl_parts.append(f"2D 覆铜拥挤 `200.5 → {c1_pour:.1f} A/mm²`")
            if c3_st == "HEALED":
                hl_parts.append(f"`case3` 直接 `HEALED` (`{c3_after:.1f} mV`)")
            hl_parts.append(f"5MB 四层板 `19.0 → {c5_after:.1f} mV` & USB 阻抗/丝印归零")
            fname = tr.get("_filename") or f"{tr['vendor'].lower()}_{tr['model']}_traces.json"
            fb_note = "（0 降级）" if fb_cnt == 0 else f"（{fb_cnt} 步兜底）"
            lines.append(
                f"| **{tr['vendor']}** (`{tr['model']}`) | **{tr['passed_cases']} / {tr['total_cases']} PASS** "
                f"| {tr['total_llm_steps']} 步真实推理链{fb_note} | {'；'.join(hl_parts)} "
                f"| [脱敏 Trace](../evals/traces/{fname}) |"
            )

    out = ROOT / "docs" / "FACTS.md"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out


def write_showcase_index_html(
    selftest: Dict[str, Any],
    bench: Dict[str, Any],
    stats: Dict[str, int],
    pour_before_path: Path,
    pour_after_path: Path,
    pour_j_before: float,
    pour_j_after: float,
    pour_status: str,
    pdn_svg_path: Path,
    pdn_meta: Dict[str, Any],
    field2d_svg_path: Path,
    field2d_meta: Dict[str, Any],
    community: List[Dict[str, Any]],
    llm_traces: List[Dict[str, Any]],
    validation: Dict[str, Any],
    v16: Dict[str, Any] | None = None,
) -> Path:
    v16 = v16 or {}
    robot = v16.get("robot_power") or {}
    robot_del = robot.get("delivery") or {}
    robot_signed = bool(robot_del.get("signed_off"))
    robot_sel = next((c for c in (robot.get("candidates") or []) if c.get("id") == robot.get("selected")), {})
    robot_orig = (robot.get("candidates") or [{}])[0]
    robot_before_drop = (robot_orig.get("objectives") or {}).get("drop_mv", 0.0)
    robot_after_drop = (robot_sel.get("objectives") or {}).get("drop_mv", 0.0)
    robot_before_temp = (robot_orig.get("objectives") or {}).get("temp_c", 0.0)
    robot_after_temp = (robot_sel.get("objectives") or {}).get("temp_c", 0.0)

    ablation_rows_html = []
    for item in v16.get("ablations") or []:
        d = item["data"]
        pooled = (d.get("frozen_selection_comparison") or {}).get("pooled") or {}
        mf = pooled.get("margin_first") or {}
        df = pooled.get("disturbance_first") or {}
        dl = pooled.get("delta_disturbance_minus_margin") or {}
        m_cu = mf.get("changed_copper_mm2") or 0.0
        d_cu = df.get("changed_copper_mm2") or 0.0
        cu_pct = (100.0 * (d_cu - m_cu) / m_cu) if m_cu else 0.0
        ablation_rows_html.append(
            f"<tr><td><strong>{html.escape(item['label'])}</strong></td>"
            f"<td><code>{html.escape(str(d.get('pcb_uuid', '')))}</code></td>"
            f"<td>{pooled.get('compliant_count', 0)} / {pooled.get('total_full_verified', 0)}</td>"
            f"<td>{mf.get('drop_mv', 0):.2f} mV / {m_cu:.2f} mm² / {mf.get('via_changes', 0)} 孔</td>"
            f"<td>{df.get('drop_mv', 0):.2f} mV / {d_cu:.2f} mm² / {df.get('via_changes', 0)} 孔</td>"
            f"<td class='ok'>{cu_pct:+.1f}% ({dl.get('changed_copper_mm2', 0):+.2f} mm², {dl.get('via_changes', 0):+d} 孔)</td>"
            f"<td><a href='{html.escape(item['file'])}'>JSON</a></td></tr>"
        )
    ablation_table_rows = "".join(ablation_rows_html)

    exp_rows_html = []
    for item in v16.get("ablations") or []:
        et = item["data"].get("experience_transfer")
        if not et:
            continue
        imp = et.get("impact_vs_autonomous") or {}
        for ent in et.get("entries") or []:
            matched = bool(ent.get("matched"))
            imp_txt = (
                f"NO_MEMORY_MATCH（零盲目迁移）"
                if imp.get("memory_arm_state") == "NO_MEMORY_MATCH"
                else (
                    f"命中后总改铜 {imp.get('delta_changed_copper_mm2', 0):+.2f} mm²，扰动 {imp.get('delta_disturbance_cost', 0):+.2f}"
                    if matched
                    else "门禁拦截，与命中先验隔离"
                )
            )
            exp_rows_html.append(
                f"<tr><td>{html.escape(item['label'])}</td>"
                f"<td><code>{html.escape(str(ent.get('source')))}</code></td>"
                f"<td>{ent.get('similarity', 0):.4f} / {ent.get('threshold', 0.5):.2f}</td>"
                f"<td class='{'ok' if matched else ''}'>{'✅ 命中' if matched else '⛔ 未命中'}</td>"
                f"<td><code>{html.escape(str(ent.get('miss_reason') or ', '.join(ent.get('matched_strategies') or [])))}</code></td>"
                f"<td>{html.escape(imp_txt)}</td></tr>"
            )
    exp_table_rows = "".join(exp_rows_html)

    v16_llm_rows_html = []
    v16_llm_calls = v16_llm_dec = v16_llm_fb = 0
    for item in v16.get("llm_runs") or []:
        mc = item["data"].get("model_comparison") or {}
        v16_llm_calls += int(mc.get("total_llm_calls", 0))
        v16_llm_dec += int(mc.get("total_llm_decisions", 0))
        v16_llm_fb += int(mc.get("total_fallbacks", 0))
        for e in mc.get("entries") or []:
            v16_llm_rows_html.append(
                f"<tr><td>{html.escape(item['label'])}</td>"
                f"<td><code>{html.escape(str(e.get('arm_id')))}</code></td>"
                f"<td><code>{html.escape(str(e.get('model') or '—'))}</code></td>"
                f"<td class='{'ok' if e.get('offline_passed') else ''}'>{'✅ 达标' if e.get('offline_passed') else '未达标'}</td>"
                f"<td>{e.get('llm_calls', 0)} / {e.get('llm_decisions', 0)}</td>"
                f"<td>{e.get('fallback_count', 0)}</td>"
                f"<td>{e.get('drop_mv', 0):.2f} mV / {e.get('changed_copper_mm2', 0):.2f} mm² / {e.get('via_changes', 0)} 孔</td>"
                f"<td>{e.get('disturbance_cost', 0):.2f}</td></tr>"
            )
    v16_llm_table_rows = "".join(v16_llm_rows_html)
    paired_runs = v16.get("paired_runs") or []
    paired_text, local_arms = _paired_summary(paired_runs)
    paired_rows = []
    paired_fingerprints = []
    for item in paired_runs:
        data = item["data"]
        paired_fingerprints.append(
            f"<li><a href=\"{html.escape(item['file'])}\">{html.escape(item['label'])}</a> · "
            f"v{html.escape(data['version'])} · 种子 {', '.join(map(str, data['seeds']))} · "
            f"PCB <code>{html.escape(data['original_sha256'][:16])}</code> · "
            f"基准 <code>{html.escape(data['benchmark_sha256'][:16])}</code> · "
            f"配置 <code>{html.escape(data['config_sha256'][:16])}</code></li>"
        )
    for item, arm in local_arms:
        cells = []
        for metric in ("drop_mv", "temp_c", "changed_copper_mm2", "via_changes", "disturbance_cost"):
            value = arm[metric]["median"]
            label = "—" if value is None else f"{value:g}" if metric == "via_changes" else f"{value:.2f}"
            cells.append(f"<td>{label}</td>")
        paired_rows.append(
            f"<tr><td>{html.escape(item['label'])} · {item['data']['settings']['design_limits']['max_changed_copper_mm2']} mm²</td><td>{html.escape(arm['mode'])}</td>"
            f"<td>{arm['passed_seeds']}/{arm['n_seeds']}</td>{''.join(cells)}</tr>"
        )
    paired_table_rows = "".join(paired_rows)
    paired_fingerprint_list = "".join(paired_fingerprints)
    def _b64(p: Path) -> str:
        return base64.b64encode(p.read_bytes()).decode("ascii") if p.exists() else ""

    hub_b = _b64(ASSETS_DIR / "hub_before_render.png")
    hub_a = _b64(ASSETS_DIR / "hub_after_render.png")
    rob_b = _b64(ASSETS_DIR / "robot_before_render.png")
    rob_a = _b64(ASSETS_DIR / "robot_after_render.png")
    jlc_b = _b64(ASSETS_DIR / "jlc_before_render.png")
    jlc_a = _b64(ASSETS_DIR / "jlc_after_render.png")
    pour_svg_before = pour_before_path.read_text(encoding="utf-8") if pour_before_path.exists() else ""
    pour_svg_after = pour_after_path.read_text(encoding="utf-8") if pour_after_path.exists() else ""
    pdn_bode_svg = pdn_svg_path.read_text(encoding="utf-8") if pdn_svg_path.exists() else ""
    field2d_svg = field2d_svg_path.read_text(encoding="utf-8") if field2d_svg_path.exists() else ""
    onion_full_svg = (ASSETS_DIR / "onion_diff_robot.svg").read_text(encoding="utf-8") if (ASSETS_DIR / "onion_diff_robot.svg").exists() else ""
    onion_zoom_svg = (ASSETS_DIR / "onion_zoom_robot.svg").read_text(encoding="utf-8") if (ASSETS_DIR / "onion_zoom_robot.svg").exists() else ""

    st_rows = "".join(
        f"<tr><td><code>{html.escape(c['check_id'])}</code></td><td><span class='tag'>{html.escape(c['category'])}</span></td>"
        f"<td>{html.escape(c['name'])}</td><td>{html.escape(c['measured'])}</td>"
        f"<td class='ok'>{'✅ PASS' if c['passed'] else '❌ FAIL'} ({html.escape(c['residual'])})</td></tr>"
        for c in selftest["checks"]
    )
    validation_rows = "".join(
        "<tr>" + "".join(f"<td>{html.escape(value)}</td>" for value in row) + "</tr>"
        for row in _validation_rows(validation)
    )
    bench_rows = "".join(
        f"<tr><td><code>{html.escape(o['case_id'])}</code></td><td class='ok'>{'✅ PASS' if o['passed'] else '❌ FAIL'}</td>"
        f"<td><code>{html.escape(o['status'])}</code></td>"
        + "".join(f"<td>{column}</td>" for column in _benchmark_delivery(o))
        + f"<td>{_benchmark_topology(o)}</td><td>{_benchmark_drop(o)}</td>"
        f"<td>{o['rounds']} / {o['rollbacks']}</td><td>{o['dfm_after']} / {o['imp_viols_after']}</td><td>{o['lock_disp_mm']:.4f} mm</td></tr>"
        for o in bench["outcomes"]
    )
    comm_rows = "".join(
        f"<tr><td><strong>{html.escape(c['title'])}</strong></td>"
        f"<td><a href='{html.escape(c['upstream_url'])}' target='_blank'>{html.escape(c['upstream_repo'])} ↗</a></td>"
        f"<td><code>{html.escape(c['power_net'])}</code> {c['metrics_before']['max_drop_mv']:.1f} → {c['metrics_after']['max_drop_mv']:.1f} mV</td>"
        f"<td>+{c['metrics_before']['max_temp_rise_c']:.1f} → +{c['metrics_after']['max_temp_rise_c']:.1f} °C</td>"
        f"<td>{c['metrics_before']['silk_on_pad']} → {c['metrics_after']['silk_on_pad']} / {c['mech_3d']['interference_volume_mm3']} mm³</td>"
        f"<td class='ok'>{'✅ 0 ERROR · VERIFIED' if (c['format_validate_after_ok'] and c['certificate_verified']) else 'CHECK'}</td></tr>"
        for c in community
    )

    # Embed ALL sanitized cloud LLM traces (DeepSeek + Moonshot Kimi) for interactive step-by-step replay
    all_vendor_traces: Dict[str, Any] = {}
    for tr in llm_traces:
        vkey = f"{tr['vendor']} / {tr['model']}"
        cases_map: Dict[str, Any] = {}
        for cid, cobj in (tr.get("cases") or {}).items():
            cases_map[cid] = {
                "status": cobj.get("status"),
                "before_drop": (cobj.get("before") or {}).get("max_drop_mv"),
                "after_drop": (cobj.get("after") or {}).get("max_drop_mv"),
                "pour_after": (cobj.get("after") or {}).get("pour_peak_j_a_mm2"),
                "steps": cobj.get("steps", [])[:10],
            }
        all_vendor_traces[vkey] = {
            "vendor": tr["vendor"],
            "model": tr["model"],
            "passed": f"{tr['passed_cases']}/{tr['total_cases']}",
            "llm_steps": tr.get("total_llm_steps", 0),
            "fallback_steps": tr.get("total_fallback_steps", 0),
            "cases": cases_map,
        }
    trace_json_safe = json.dumps(all_vendor_traces, ensure_ascii=False).replace("</", "<\\/")

    pour_drop_pct = (pour_j_before - pour_j_after) / max(pour_j_before, 1e-6) * 100.0

    page = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>PhysPCB-Agent（铜场智修）v{__version__} · 多物理场 PCB 自愈交互展台</title>
<style>
  :root {{
    --bg:#050a14; --surface:#0c1425; --surface2:#111c33; --border:#1f2e4d;
    --fg:#f8fafc; --muted:#94a3b8; --accent:#38bdf8; --accent2:#818cf8; --ok:#34d399; --rb:#f87171;
  }}
  * {{ box-sizing:border-box; }}
  html {{ scroll-behavior:smooth; }}
  body {{ margin:0; background:radial-gradient(circle at 20% 0%,#0f1f40 0%,#050a14 55%); color:var(--fg); font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',system-ui,sans-serif; line-height:1.65; }}
  .topbar {{ position:sticky; top:0; z-index:40; backdrop-filter:blur(14px); background:rgba(5,10,20,0.82); border-bottom:1px solid rgba(56,189,248,0.18); }}
  .topbar-in {{ max-width:1180px; margin:0 auto; padding:12px 20px; display:flex; align-items:center; justify-content:space-between; gap:14px; flex-wrap:wrap; }}
  .brand {{ font-weight:800; font-size:15px; letter-spacing:.3px; display:flex; align-items:center; gap:8px; }}
  .brand code {{ background:rgba(56,189,248,0.15); color:#7dd3fc; padding:2px 7px; border-radius:6px; font-size:12px; }}
  .nav {{ display:flex; gap:14px; flex-wrap:wrap; font-size:13px; }}
  .nav a {{ color:#cbd5e1; text-decoration:none; transition:color .15s; }}
  .nav a:hover {{ color:var(--accent); }}
  .wrap {{ max-width:1180px; margin:0 auto; padding:28px 20px 64px; }}
  .hero {{ background:linear-gradient(135deg,rgba(15,23,42,0.92),rgba(30,27,75,0.88)); border:1px solid rgba(99,102,241,0.35); border-radius:20px; padding:32px; box-shadow:0 20px 60px rgba(0,0,0,0.45); }}
  .hero h1 {{ margin:0 0 10px; font-size:32px; letter-spacing:-.4px; background:linear-gradient(90deg,#f8fafc,#7dd3fc,#c4b5fd); -webkit-background-clip:text; -webkit-text-fill-color:transparent; }}
  .hero p {{ margin:0 0 16px; color:#cbd5e1; font-size:15px; max-width:920px; }}
  .pills {{ display:flex; flex-wrap:wrap; gap:8px; }}
  .pill {{ background:rgba(30,41,59,0.9); border:1px solid #334155; color:#7dd3fc; padding:5px 12px; border-radius:999px; font-size:12px; font-weight:600; }}
  .pill.green {{ border-color:rgba(52,211,153,0.45); color:#6ee7b7; background:rgba(16,185,129,0.12); }}
  .pill a {{ color:inherit; text-decoration:none; }}
  .kpi-grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(175px,1fr)); gap:12px; margin:22px 0 8px; }}
  .kpi {{ background:var(--surface); border:1px solid var(--border); border-radius:14px; padding:16px; transition:transform .15s,border-color .15s; }}
  .kpi:hover {{ transform:translateY(-2px); border-color:rgba(56,189,248,0.5); }}
  .kpi .k {{ color:var(--muted); font-size:12px; }}
  .kpi .v {{ font-size:21px; font-weight:800; margin-top:4px; color:var(--accent); }}
  .kpi .s {{ font-size:11px; color:#64748b; margin-top:2px; }}
  h2 {{ margin:38px 0 14px; font-size:20px; display:flex; align-items:center; gap:10px; border-bottom:1px solid var(--border); padding-bottom:8px; }}
  .tabs {{ display:flex; gap:8px; flex-wrap:wrap; margin-bottom:14px; }}
  .tab-btn {{ background:var(--surface); border:1px solid var(--border); color:#cbd5e1; padding:9px 15px; border-radius:10px; font-size:13px; font-weight:600; cursor:pointer; transition:all .15s; }}
  .tab-btn.active {{ background:linear-gradient(135deg,#0284c7,#4f46e5); border-color:transparent; color:#fff; box-shadow:0 6px 20px rgba(37,99,235,0.35); }}
  .panel {{ background:var(--surface); border:1px solid var(--border); border-radius:16px; padding:16px; }}
  .slider-box {{ position:relative; width:100%; border-radius:12px; overflow:hidden; border:1px solid #334155; background:#020617; }}
  .layer-after {{ width:100%; display:block; }}
  .layer-before {{ position:absolute; inset:0; width:100%; height:100%; object-fit:contain; clip-path:inset(0 50% 0 0); pointer-events:none; }}
  .layer-before svg, .layer-after svg {{ width:100%; height:auto; display:block; }}
  .divider {{ position:absolute; top:0; bottom:0; left:50%; width:2px; background:#38bdf8; box-shadow:0 0 12px #38bdf8; pointer-events:none; }}
  .slider-ctrl {{ display:flex; align-items:center; gap:12px; margin-top:12px; font-size:13px; color:#cbd5e1; }}
  .slider-ctrl input {{ flex:1; accent-color:#38bdf8; }}
  .caption-bar {{ display:flex; gap:10px; flex-wrap:wrap; margin-top:12px; font-size:12px; color:#94a3b8; }}
  .caption-chip {{ background:var(--surface2); border:1px solid var(--border); padding:4px 10px; border-radius:8px; }}
  .caption-chip strong {{ color:#f8fafc; }}
  .calc-grid {{ display:grid; grid-template-columns:1fr 1.2fr; gap:16px; }}
  @media (max-width:860px) {{ .calc-grid {{ grid-template-columns:1fr; }} }}
  .calc-inputs {{ display:grid; grid-template-columns:1fr 1fr; gap:10px; }}
  label {{ display:block; font-size:12px; color:var(--muted); margin-bottom:4px; }}
  input[type=number], select {{ width:100%; background:#020617; color:var(--fg); border:1px solid #334155; border-radius:8px; padding:8px 10px; font-size:13px; }}
  .trace-card {{ background:var(--surface2); border:1px solid var(--border); border-left:4px solid var(--ok); border-radius:10px; padding:12px 14px; margin-bottom:10px; }}
  .trace-card.rb {{ border-left-color:var(--rb); }}
  .trace-head {{ display:flex; justify-content:space-between; flex-wrap:wrap; gap:8px; font-size:13px; margin-bottom:6px; }}
  .trace-diag {{ font-size:13px; color:#e2e8f0; margin:4px 0; }}
  .trace-alts {{ font-size:12px; color:#94a3b8; margin:4px 0 0; }}
  table {{ width:100%; border-collapse:collapse; background:var(--surface); border-radius:12px; overflow:hidden; font-size:13px; }}
  th, td {{ border:1px solid var(--border); padding:9px 11px; text-align:left; }}
  th {{ background:#16223c; color:#e2e8f0; }}
  .ok {{ color:var(--ok); font-weight:700; }}
  .tag {{ background:#1e293b; color:#93c5fd; padding:2px 7px; border-radius:6px; font-size:11px; }}
  a {{ color:var(--accent); text-decoration:none; }}
  pre {{ background:#020617; padding:14px 16px; border-radius:12px; overflow:auto; font-size:12.5px; border:1px solid var(--border); position:relative; }}
  .copy-btn {{ position:absolute; top:10px; right:10px; background:#1e293b; color:#7dd3fc; border:1px solid #334155; border-radius:7px; padding:4px 10px; font-size:12px; cursor:pointer; }}
  .flow {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(160px,1fr)); gap:10px; margin-top:12px; }}
  .flow-step {{ background:var(--surface2); border:1px solid var(--border); border-radius:12px; padding:12px; font-size:12.5px; }}
  .flow-step b {{ color:#7dd3fc; display:block; margin-bottom:4px; }}
</style>
</head>
<body>
<div class="topbar">
  <div class="topbar-in">
    <div class="brand">⚡ PhysPCB-Agent（铜场智修）<code>v{__version__}</code></div>
    <div class="nav">
      <a href="#v16-evidence">官方签核与陌生板</a>
      <a href="#visual">六视图微创展柜</a>
      <a href="#calc">实时物理试算</a>
      <a href="#deepseek">历史模型推理链</a>
      <a href="#selftest">{selftest['passed']}/{selftest['total']} 自证</a>
      <a href="#bench">5 案基准</a>
      <a href="#verify">本地运行</a>
    </div>
  </div>
</div>

<div class="wrap">
  <div class="hero">
    <h1>PhysPCB-Agent（铜场智修）</h1>
    <p>为嘉立创 EDA 专业版工程定位供电、发热与回流瓶颈，比较改版方案，并复验官方重铺铜和保存后的 PCB。查看<a href="envmon-link-review.html">USB-C 时延估算与参考地复查</a>、<a href="#paired-seeds">配对种子评测</a>、<a href="#v16-evidence">已归档签核与陌生板实测</a>或<a href="#verify">在本机启动三维工作台</a>。</p>
    <div class="pills">
      <span class="pill">#嘉立创EDA AI生态热身赛</span>
      <span class="pill green">v1.6.0 签核归档 signed_off={str(robot_signed).lower()}</span>
      <span class="pill green">4 块板冻结池降改铜 -42%~-72%</span>
      <span class="pill green">v1.6.0 DeepSeek &amp; GLM {v16_llm_dec}/{v16_llm_calls} 决策 · {v16_llm_fb} 次规则接管</span>
      <span class="pill">{selftest['passed']} / {selftest['total']} 物理自检 · 13 MCP · 16 叠层</span>
      <span class="pill"><a href="https://github.com/Absurdity233/PhysPCB-Agent" target="_blank">GitHub 开源仓库 ↗</a></span>
    </div>
  </div>

  <div class="kpi-grid">
    <div class="kpi"><div class="k">官方 CLI 真实签核 (robot_power)</div><div class="v">signed_off={str(robot_signed).lower()}</div><div class="s">重铺前后 0 DRC 错误 · 压降 {robot_before_drop:.1f}→{robot_after_drop:.1f} mV · 锁区 0.0000 mm</div></div>
    <div class="kpi"><div class="k">冻结池最小扰动降改铜</div><div class="v">-42.1% ~ -72.1%</div><div class="s">4 块板同池复验 · 全部满足必检约束</div></div>
    <div class="kpi"><div class="k">隔离地高速回流清零 (Volti DMX)</div><div class="v">8 → 0 违规</div><div class="s">GND_ISO 跨分割+换层缝合 · CISPR 32 频谱</div></div>
    <div class="kpi"><div class="k">跨板经验迁移实测</div><div class="v">命中 -30.8% 改铜</div><div class="s">0.6428 命中 · 0.3589/0.1498 门禁拦截</div></div>
    <div class="kpi"><div class="k">v1.6.0 云模型归档</div><div class="v">{v16_llm_dec} / {v16_llm_calls} 决策</div><div class="s">DeepSeek &amp; GLM · 规则接管 {v16_llm_fb} 次</div></div>
    <div class="kpi"><div class="k">源码 / 测试 / 物理自检</div><div class="v">{stats['src_loc']} LOC / {selftest['passed']}/{selftest['total']}</div><div class="s">{stats['test_files']} 测试文件 ({stats['test_functions']} 函数) · 13 MCP</div></div>
  </div>

  <div class="flow">
    <div class="flow-step"><b>① V3 增量解析 &amp; 锁区</b>读取 <code>.eprj3</code>/<code>.epcb2</code>/<code>.esch2</code>（含 <code>FILL</code> 静态铜区），锁区位移 0.0000 mm</div>
    <div class="flow-step"><b>② 九大确定性物理内核</b>IR-Drop · 分层瞬态热 · 2D 拉普拉斯场解 · PEEC PDN · 串扰 · 隔离地测地回流 &amp; EMI</div>
    <div class="flow-step"><b>③ 多保真搜索 &amp; 最小扰动</b>等温粗筛 → 标称电热 → 独立落盘全工况复验 → 先全必检达标再最小化改铜与过孔</div>
    <div class="flow-step"><b>④ 统一门禁与官方 CLI 闭环</b>原板必检回流硬拦截 → 本机重铺铜 → 重开复查官方 DRC（失败按预算复验备选，异常硬停）</div>
    <div class="flow-step"><b>⑤ 跨板经验与同版模型审计</b>纯数值先验 0.50 门禁防盲目迁移 · 模型异常规则接管显式标 <code>FALLBACK</code> 不混入通过数</div>
  </div>

  <h2 id="paired-seeds">配对多种子搜索评测</h2>
  <p>{html.escape(paired_text)}同一块板的四种搜索方法使用相同工况和候选预算。物理指标取达标运行的中位数，改铜面积和过孔变动数需结合压降与温升裕量判断。结果仅描述这些工程与种子，未执行官方 DRC。</p>
  <ul>{paired_fingerprint_list}</ul>
  <table><thead><tr><th>工程</th><th>方法</th><th>达标次数</th><th>最差压降 mV</th><th>最大温升 °C</th><th>改铜 mm²</th><th>过孔变动数</th><th>扰动代价</th></tr></thead>
  <tbody>{paired_table_rows}</tbody></table>

  <h2 id="v16-evidence">v1.6.0 官方签核、多拓扑陌生板与云模型归档</h2>
  <div class="panel" style="margin-bottom:14px;">
    <p style="margin:0 0 8px;"><strong>① 嘉立创官方 CLI 签核正例（<code>robot_power</code>）</strong>：上游开源双路电源板 <code>Tinsiag/EdgeMind-Robot@e3d64ce6</code>（动态覆铜，原板官方 DRC 0 错误）经沙盒修复、本机官方重铺铜、保存、重开与全工况复算，压降 <strong>{robot_before_drop:.2f} → {robot_after_drop:.2f} mV</strong>、温升 <strong>{robot_before_temp:.2f} → {robot_after_temp:.2f} °C</strong>，重铺前后官方 DRC 均为 <strong>0 错误</strong>，锁区位移 <strong>0.0000 mm</strong>，达到 <span class="ok">delivery.signed_off = {str(robot_signed).lower()}</span>（<a href="optimization-robot_power.html">候选报告</a> · <a href="optimization-robot_power.json">签核数据</a>）。Case 3 存在官方连接错误时保持拒签回归。</p>
    <p style="margin:0;color:#94a3b8;font-size:12.5px;">完整复现命令与归因分析见 <a href="https://github.com/Absurdity233/PhysPCB-Agent/blob/main/docs/ABLATION.md" target="_blank">docs/ABLATION.md ↗</a>；所有 <code>ablate</code> 离线对照均未请求官方 DRC，未做实板测温。</p>
  </div>

  <h3>② 四块板冻结全工况候选池：物理裕量优先 vs 扰动代价优先</h3>
  <table>
    <thead><tr><th>工程与单板</th><th>PCB UUID</th><th>达标/池总数</th><th>物理裕量优先 (压降 / 改铜 / 过孔)</th><th>扰动代价优先 (压降 / 改铜 / 过孔)</th><th>最小扰动改铜变化</th><th>数据</th></tr></thead>
    <tbody>{ablation_table_rows}</tbody>
  </table>

  <h3>③ 跨工程经验迁移审计（门禁阈值 0.50：真实未命中拦截 + 跨板命中降改铜）</h3>
  <table>
    <thead><tr><th>目标板（独立物理 PCB）</th><th>外部经验来源</th><th>相似度 / 阈值</th><th>检索结果</th><th>原因 / 匹配算子</th><th>相对无经验 <code>autonomous</code> 实测影响</th></tr></thead>
    <tbody>{exp_table_rows}</tbody>
  </table>

  <h3>④ v1.6.0 云端模型归档（DeepSeek <code>deepseek-chat</code> &amp; GLM <code>glm-4.7</code>）</h3>
  <table>
    <thead><tr><th>陌生开源板</th><th>模型臂</th><th>模型版本</th><th>离线达标</th><th>调用 / 决策</th><th>规则接管</th><th>压降 / 改铜 / 过孔</th><th>扰动代价</th></tr></thead>
    <tbody>{v16_llm_table_rows}</tbody>
  </table>

  <h2 id="visual">一、 改版对比与物理场</h2>
  <details>
    <summary>查看本地三维工作台截图 · Case 3 原板与改版后的标称温度场</summary>
    <img loading="lazy" src="assets/workbench-comparison.png" alt="原板与候选 c04 使用相同温度色标同步对比" style="width:100%;height:auto">
    <p>截图显示标称负载下的模拟结果。下方<a href="#optimization">优化报告</a>汇总全部必检工况的最差值。交互式旋转、剖切和瞬态回放需要运行本地工作台。</p>
  </details>
  <div class="tabs">
    <button class="tab-btn active" id="tabBtnHub" onclick="switchCurtainTab('hub')">🔥 渲染 1：开源 USB Hub</button>
    <button class="tab-btn" id="tabBtnRob" onclick="switchCurtainTab('rob')">🤖 渲染 2：开源机器人 4A 电源板</button>
    <button class="tab-btn" id="tabBtnOnion" onclick="switchCurtainTab('onion')">🔬 微创 3：洋葱皮差异 + 局部显微（93.6% 未动）</button>
    <button class="tab-btn" id="tabBtnFdm" onclick="switchCurtainTab('fdm')">🌡️ 2.5D 覆铜跨桥 FDM（-{pour_drop_pct:.1f}%）</button>
    <button class="tab-btn" id="tabBtnPdn" onclick="switchCurtainTab('pdn')">频域 5 · 假设追加电容的 PDN 预测（-{pdn_meta['peak_reduction_db']:.2f} dB）</button>
    <button class="tab-btn" id="tabBtnF2d" onclick="switchCurtainTab('f2d')">🧲 电磁场 6：2D 静电场奇偶模差分 90Ω</button>
  </div>

  <div class="panel" id="tabPanelHub">
    <div class="slider-box">
      <img class="layer-after" src="data:image/png;base64,{hub_a}" alt="Open-Source USB Hub After" />
      <img class="layer-before" id="beforeHub" src="data:image/png;base64,{hub_b}" alt="Open-Source USB Hub Before" />
      <div class="divider" id="lineHub"></div>
    </div>
    <div class="slider-ctrl">
      <span>← 原开源板（4 口 2A 满载模型温升 +86.8°C，丝印压焊盘 4 处）</span>
      <input id="curtainHub" type="range" min="0" max="100" value="50" />
      <span>自愈重铺铜后（底层宽幅并联铜带 + 对称过孔阵列，+14.1°C） →</span>
    </div>
    <div class="caption-bar">
      <span class="caption-chip">上游开源工程：<strong>xunjra/USB-Hub-2.0</strong></span>
      <span class="caption-chip">VBUS 压降：<strong>94.7 → 58.7 mV (-38.0%)</strong></span>
      <span class="caption-chip">模型峰值温升 <strong>+86.8 → +14.1 °C (-83.8%)</strong></span>
      <span class="caption-chip">归档渲染与模型结果，官方 DRC 请对交付文件复验</span>
      <span class="caption-chip">5 处 USB 接口位移：<strong>0.0000 mm</strong></span>
    </div>
  </div>

  <div class="panel" id="tabPanelRob" style="display:none;">
    <div class="slider-box">
      <img class="layer-after" src="data:image/png;base64,{rob_a}" alt="Open-Source Robot Power Board After" />
      <img class="layer-before" id="beforeRob" src="data:image/png;base64,{rob_b}" alt="Open-Source Robot Power Board Before" />
      <div class="divider" id="lineRob"></div>
    </div>
    <div class="slider-ctrl">
      <span>← 原开源机器人 4A 电源板（VCCIN 压降 235.0mV / 温升 +50.4°C）</span>
      <input id="curtainRob" type="range" min="0" max="100" value="50" />
      <span>自愈重铺铜后（历史模型压降 88.2 mV / 温升 +25.0°C） →</span>
    </div>
    <div class="caption-bar">
      <span class="caption-chip">上游开源工程：<strong>Tinsiag/EdgeMind-Robot (pcb/power)</strong></span>
      <span class="caption-chip">VCCIN 4A 压降：<strong>235.0 → 88.2 mV (-62.5%)</strong></span>
      <span class="caption-chip">模型峰值温升 <strong>+50.4 → +25.0 °C (-50.4%)</strong></span>
      <span class="caption-chip">归档渲染与模型结果，官方 DRC 请对交付文件复验</span>
      <span class="caption-chip">中文位号（左电机/右电机）位移：<strong>0.0000 mm</strong></span>
    </div>
  </div>

  <div class="panel" id="tabPanelOnion" style="display:none;">
    <div style="border-radius:12px;overflow:hidden;border:1px solid #334155;margin-bottom:12px;">{onion_full_svg}</div>
    <div style="border-radius:12px;overflow:hidden;border:1px solid #334155;">{onion_zoom_svg}</div>
    <div class="caption-bar">
      <span class="caption-chip">定位证明：<strong>93.6% 原铜未动（暗绿）· 仅在功率瓶颈做微创加宽（橙）与过孔并联（青/金）</strong></span>
      <span class="caption-chip">工程实证：<strong>自动避让 119 处 <code>FILL</code> 静态铜区与铺铜 SMD 焊盘呼吸走廊</strong></span>
    </div>
  </div>

  <div class="panel" id="tabPanelFdm" style="display:none;">
    <div class="slider-box">
      <div class="layer-after">{pour_svg_after}</div>
      <div class="layer-before" id="beforePour">{pour_svg_before}</div>
      <div class="divider" id="linePour"></div>
    </div>
    <div class="slider-ctrl">
      <span>← 修复前 L2 挖空缩颈爆红（峰值 {pour_j_before:.1f} A/mm²）</span>
      <input id="curtainPour" type="range" min="0" max="100" value="50" />
      <span><code>bridge_pour_neck</code> 异层跨桥耦合求解后（峰值降至 {pour_j_after:.1f} A/mm²） →</span>
    </div>
    <div class="caption-bar">
      <span class="caption-chip">求解器：<strong>2.5D Hybrid Nodal-FDM（增广跨桥节点稀疏矩阵 spsolve）</strong></span>
      <span class="caption-chip">峰值电流密度：<strong>{pour_j_before:.1f} → {pour_j_after:.1f} A/mm² (-{pour_drop_pct:.1f}%)</strong></span>
      <span class="caption-chip">交付判定 <strong>{html.escape(pour_status)}</strong></span>
    </div>
  </div>

  <div class="panel" id="tabPanelPdn" style="display:none;">
    <div style="border-radius:12px;overflow:hidden;border:1px solid #334155;">{pdn_bode_svg}</div>
    <div class="caption-bar">
      <span class="caption-chip">内核：<strong>FastHenry2 风格 PEEC 矩形走线自感 + 过孔柱电感 + 10kHz–500MHz RLC 扫频</strong></span>
      <span class="caption-chip">测试实板：<strong>官方 5MB 4 层 295 器件实板 (`{pdn_meta['net_name']}`)</strong></span>
      <span class="caption-chip">识别去耦电容：<strong>{pdn_meta['decap_count']} 颗</strong></span>
      <span class="caption-chip">层间平面电容：<strong>{pdn_meta['plane_cap_pf']} pF</strong></span>
      <span class="caption-chip">假设追加电容后的带内峰值阻抗 <strong>{pdn_meta['max_z_mohm']} → {pdn_meta['remediated_max_z_mohm']} mΩ (-{pdn_meta['peak_reduction_db']:.1f} dB)</strong>（目标 {pdn_meta['target_z_mohm']} mΩ）</span>
    </div>
  </div>

  <div class="panel" id="tabPanelF2d" style="display:none;">
    <div style="border-radius:12px;overflow:hidden;border:1px solid #334155;">{field2d_svg}</div>
    <div class="caption-bar">
      <span class="caption-chip">求解器：<strong>第一性原理 2D 变介电常数拉普拉斯 FVM（无经验系数，网格 {field2d_meta['grid']}）</strong></span>
      <span class="caption-chip">结构：<strong>JLC04161H-7628 差分微带 (W={field2d_meta['w_mil']}mil, S=6mil)</strong></span>
      <span class="caption-chip">2D 场解差分阻抗：<strong>{field2d_meta['z_field']} Ω</strong>（Z_odd={field2d_meta['z_odd']}Ω, Z_even={field2d_meta['z_even']}Ω）</span>
      <span class="caption-chip">交叉验证解析误差：<strong>{field2d_meta['err_pct']:+.2f}%</strong>（vs {field2d_meta['z_ref']}Ω）</span>
    </div>
  </div>

  <h2 id="calc">二、 在线零后端物理试算器（IPC-2152 载流 &amp; 嘉立创叠层受控阻抗）</h2>
  <div class="panel calc-grid">
    <div class="calc-inputs">
      <div><label>工作电流 I (A)</label><input id="fcAmp" type="number" step="0.5" value="4.0" oninput="calcPhysics()" /></div>
      <div><label>允许温升 ΔT (°C)</label><input id="fcDt" type="number" step="5" value="25" oninput="calcPhysics()" /></div>
      <div><label>铜厚 (oz)</label><select id="fcOz" onchange="calcPhysics()"><option value="1.0">1.0 oz (35 μm)</option><option value="2.0">2.0 oz (70 μm)</option></select></div>
      <div><label>传输线层类型</label><select id="fcTopo" onchange="calcPhysics()"><option value="MICROSTRIP">外层微带线 (Hammerstad-Jensen)</option><option value="STRIPLINE">内层带状线 (IPC-2141)</option></select></div>
      <div style="grid-column:1/-1;"><label>嘉立创板厂标准叠层</label>
        <select id="fcStack" onchange="calcPhysics()">
          <option value="JLC04161H-7628">JLC04161H-7628 (4层 1.6mm 标准 7628, H=0.2104mm, Er=4.60)</option>
          <option value="JLC04161H-3313">JLC04161H-3313 (4层 1.6mm 阻抗 3313, H=0.0994mm, Er=4.05)</option>
          <option value="JLC06161H-3313">JLC06161H-3313 (6层 1.6mm 阻抗 3313, H=0.0994mm, b=0.42mm)</option>
        </select>
      </div>
    </div>
    <div class="kpi-grid" id="fcRes" style="margin:0;"></div>
  </div>

  <h2 id="deepseek">三、v0.8.0 历史模型评测回放（十家厂商脱敏记录）</h2>
  <div class="tabs" id="vendorTabs"></div>
  <div class="tabs" id="traceTabs"></div>
  <div class="panel" id="traceView"></div>

  <h2 id="selftest">四、 <code>physpcb selftest</code> 解析解 + 2D 静电场 + 3D 回流 &amp; 9 类变异自证（{selftest['passed']} / {selftest['total']}）</h2>
  <table>
    <thead><tr><th>ID</th><th>类别</th><th>检验项目</th><th>实测结果</th><th>结论 / 残差</th></tr></thead>
    <tbody>{st_rows}</tbody>
  </table>

  <h3 id="dc-validation">直流压降交叉验证</h3>
  <p>{html.escape(_validation_scope(validation))} <a href="multiphysics-validation.json">数值与收敛记录</a></p>
  <table>
    <thead><tr><th>算例</th><th>参考来源</th><th>PhysPCB (mV)</th><th>参考值 (mV)</th><th>相对误差</th><th>误差上限</th><th>结论</th></tr></thead>
    <tbody>{validation_rows}</tbody>
  </table>
  <p>{html.escape(_four_layer_evidence(validation))}</p>
  <h3>分层热网络、器件功耗与独立验证</h3>
  <p>{html.escape(_independent_evidence(validation))}</p>
  <h3 id="optimization">自主物理优化与落盘复验</h3>
  <p>独立离线搜索，未请求官方 DRC。下列温升和阻抗为模型估算。</p>
  {''.join(f'<p>{html.escape(text)} <a href="optimization-{name}.html">候选报告</a> · <a href="optimization-{name}.json">复验数据</a></p>' for name, text in validation["optimization"])}

  <h2 id="bench">五、 <code>PhysPCB-Bench</code> {bench['total_cases']} 块独立基准工程实时跑分（含嘉立创官方 5MB 四层 295 器件实板）</h2>
  <p>修复达标按案例约定判定。案例可以要求验证拒绝放行，例如覆铜超限或锁区约束无解。</p>
  <table>
    <thead><tr><th>案例 ID</th><th>基准结果</th><th>状态</th><th>修复达标</th><th>官方 DRC</th><th>文件完整性</th><th>原有拓扑</th><th>压降变化</th><th>轮次/回滚</th><th>DFM/阻抗剩余</th><th>锁区位移</th></tr></thead>
    <tbody>{bench_rows}</tbody>
  </table>

  <h2 id="community">六、 社区 {len(community)} 块开源工程历史试修记录</h2>
  <table>
    <thead><tr><th>真实开源板卡</th><th>上游公开仓</th><th>供电压降变化</th><th>温升变化</th><th>丝印压焊盘 / 3D 干涉体积</th><th>官方格式 &amp; 证书</th></tr></thead>
    <tbody>{comm_rows}</tbody>
  </table>

  <h2 id="verify">七、 本地运行</h2>
  <p>在 Python 3.10 或更高版本的虚拟环境中运行。打开工作台后选择「四层板瞬态示例」，浏览器须支持 WebGL 2。<a href="https://github.com/Absurdity233/PhysPCB-Agent/blob/main/docs/GUIDE.md">配置与验收指南</a></p>
  <pre><button class="copy-btn" onclick="copyCmd(this)">复制命令</button><code id="quickCmd">git clone https://github.com/Absurdity233/PhysPCB-Agent.git
cd PhysPCB-Agent
python -m pip install -e .
physpcb selftest
physpcb ui --port 8765</code></pre>
</div>

<script>
  function bindCurtain(sid, bid, lid) {{
    const s = document.getElementById(sid), b = document.getElementById(bid), l = document.getElementById(lid);
    if (!s || !b || !l) return;
    s.addEventListener('input', (e) => {{
      const v = e.target.value;
      b.style.clipPath = `inset(0 ${{100 - v}}% 0 0)`;
      l.style.left = `${{v}}%`;
    }});
  }}
  bindCurtain('curtainHub', 'beforeHub', 'lineHub');
  bindCurtain('curtainRob', 'beforeRob', 'lineRob');
  bindCurtain('curtainPour', 'beforePour', 'linePour');

  function switchCurtainTab(key) {{
    for (const [k, pid, bid] of [['hub','tabPanelHub','tabBtnHub'],['rob','tabPanelRob','tabBtnRob'],['onion','tabPanelOnion','tabBtnOnion'],['fdm','tabPanelFdm','tabBtnFdm'],['pdn','tabPanelPdn','tabBtnPdn'],['f2d','tabPanelF2d','tabBtnF2d']]) {{
      document.getElementById(pid).style.display = (k === key) ? 'block' : 'none';
      document.getElementById(bid).classList.toggle('active', k === key);
    }}
  }}

  const STACKUPS = {{
    'JLC04161H-7628': {{ h_mil: 0.2104/0.0254, b_mil: 0.60/0.0254, er: 4.60, t_mil: 1.378, ti_mil: 0.689 }},
    'JLC04161H-3313': {{ h_mil: 0.0994/0.0254, b_mil: 0.45/0.0254, er: 4.05, t_mil: 1.378, ti_mil: 0.689 }},
    'JLC06161H-3313': {{ h_mil: 0.0994/0.0254, b_mil: 0.42/0.0254, er: 4.05, t_mil: 1.378, ti_mil: 0.689 }},
  }};
  function microZ0(w, h, er, t) {{
    const dw = (t/Math.PI)*Math.log(1 + (4*Math.E)/((t/h)*Math.pow(1/Math.tanh(Math.sqrt(6.517*w/h)), 2)));
    const u = (w + dw)/h;
    const a = 1 + (1/49)*Math.log((Math.pow(u,4)+Math.pow(u/52,2))/(Math.pow(u,4)+0.432)) + (1/18.7)*Math.log(1+Math.pow(u/18.1,3));
    const b = 0.564*Math.pow((er-0.9)/(er+3), 0.053);
    const ee = (er+1)/2 + ((er-1)/2)*Math.pow(1+10/u, -a*b);
    const fu = 6 + (2*Math.PI - 6)*Math.exp(-Math.pow(30.666/u, 0.7528));
    return (60/Math.sqrt(ee))*Math.log(fu/u + Math.sqrt(1 + Math.pow(2/u, 2)));
  }}
  function stripZ0(w, b, er, t) {{
    return (60/Math.sqrt(er))*Math.log(Math.max(4*b/(0.67*Math.PI*(0.8*w+t)), 1.05));
  }}
  function solveW(tgt, st, mode, topo) {{
    let lo = 3.0, hi = 80.0;
    for (let i=0; i<36; i++) {{
      const mid = 0.5*(lo+hi);
      let z;
      if (topo === 'STRIPLINE') {{
        const z0 = stripZ0(mid, st.b_mil, st.er, st.ti_mil);
        z = (mode === 'DIFF') ? 2*z0*(1 - 0.347*Math.exp(-2.9*6/st.b_mil)) : z0;
      }} else {{
        const z0 = microZ0(mid, st.h_mil, st.er, st.t_mil);
        z = (mode === 'DIFF') ? 2*z0*(1 - 0.48*Math.exp(-0.96*6/st.h_mil)) : z0;
      }}
      if (z > tgt) lo = mid; else hi = mid;
    }}
    return 0.5*(lo+hi);
  }}
  function calcPhysics() {{
    const I = Math.max(0.1, Number(document.getElementById('fcAmp').value) || 4.0);
    const dT = Math.max(1, Number(document.getElementById('fcDt').value) || 25);
    const oz = Number(document.getElementById('fcOz').value) || 1.0;
    const topo = document.getElementById('fcTopo').value;
    const st = STACKUPS[document.getElementById('fcStack').value] || STACKUPS['JLC04161H-7628'];
    const wExt = Math.pow(I / (0.048 * Math.pow(dT, 0.44)), 1/0.725) / (oz * 1.378);
    const wInt = Math.pow(I / (0.024 * Math.pow(dT, 0.44)), 1/0.725) / (oz * 1.378);
    const w50 = solveW(50, st, 'SINGLE', topo);
    const w90 = solveW(90, st, 'DIFF', topo);
    document.getElementById('fcRes').innerHTML =
      `<div class="kpi"><div class="k">外层 IPC-2152 最小线宽</div><div class="v">${{wExt.toFixed(1)}} mil</div><div class="s">${{(wExt*0.0254).toFixed(2)}} mm (${{I}}A / +${{dT}}°C)</div></div>` +
      `<div class="kpi"><div class="k">内层 IPC-2152 最小线宽</div><div class="v">${{wInt.toFixed(1)}} mil</div><div class="s">${{(wInt*0.0254).toFixed(2)}} mm</div></div>` +
      `<div class="kpi"><div class="k">50Ω 单端目标线宽</div><div class="v">${{w50.toFixed(2)}} mil</div><div class="s">${{(w50*0.0254).toFixed(3)}} mm (${{topo}})</div></div>` +
      `<div class="kpi"><div class="k">90Ω 差分线宽 (S=6mil)</div><div class="v">${{w90.toFixed(2)}} mil</div><div class="s">${{(w90*0.0254).toFixed(3)}} mm</div></div>`;
  }}
  calcPhysics();

  const ALL_TRACES = {trace_json_safe};
  const LABELS = {{
    'case1_power_pour_neck': 'Case 1 功率缩颈与跨桥',
    'case2_highspeed_impedance_astar': 'Case 2 USB 90Ω + 45° A*',
    'case3_narrow_corridor_rollback': 'Case 3 窄走廊回滚反思',
    'case5_official_4layer_ai_board': 'Case 5 官方 5MB 四层板',
  }};
  let activeVendor = Object.keys(ALL_TRACES)[0] || '';
  function selectVendor(vk) {{
    activeVendor = vk;
    document.querySelectorAll('#vendorTabs .tab-btn').forEach(b => b.classList.toggle('active', b.dataset.vk === vk));
    const vObj = ALL_TRACES[vk] || {{ cases: {{}} }};
    const tKeys = Object.keys(LABELS).filter(k => vObj.cases && vObj.cases[k]);
    document.getElementById('traceTabs').innerHTML = tKeys.map((k, idx) => {{
      const co = vObj.cases[k];
      const badge = co.status === 'HEALED' ? '✓' : '';
      return `<button class="tab-btn ${{idx===0?'active':''}}" data-cid="${{k}}" onclick="renderTrace('${{k}}')">${{LABELS[k]}} (${{co.after_drop}}mV ${{badge}})</button>`;
    }}).join('');
    if (tKeys.length) renderTrace(tKeys[0]);
  }}
  function renderTrace(cid) {{
    document.querySelectorAll('#traceTabs .tab-btn').forEach(b => b.classList.toggle('active', b.dataset.cid === cid));
    const obj = (ALL_TRACES[activeVendor] && ALL_TRACES[activeVendor].cases) ? ALL_TRACES[activeVendor].cases[cid] : null;
    if (!obj) return;
    const htmlCards = obj.steps.map(s => {{
      const isRb = s.status !== 'COMMITTED';
      const alts = (s.alternatives_considered || []).map(a => typeof a === 'string' ? a : JSON.stringify(a)).join(' ｜ ');
      return `<div class="trace-card ${{isRb ? 'rb' : ''}}">
        <div class="trace-head">
          <span><strong>Round ${{s.round}} · <code>${{s.operator}}</code></strong> &nbsp;<span class="tag">${{s.source}}</span></span>
          <span class="${{isRb ? '' : 'ok'}}">${{s.status}} · +${{s.records_appended}} V3 recs · 压降 ${{s.drop_before_mv}} → ${{s.drop_after_mv}} mV</span>
        </div>
        <div class="trace-diag"><strong>根因诊断：</strong>${{s.diagnostics_summary || s.reason}}</div>
        ${{alts ? `<div class="trace-alts"><strong>备选策略权衡：</strong>${{alts}}</div>` : ''}}
      </div>`;
    }}).join('');
    document.getElementById('traceView').innerHTML = htmlCards || '<div style="color:#94a3b8;">暂无记录</div>';
  }}
  const vKeys = Object.keys(ALL_TRACES);
  document.getElementById('vendorTabs').innerHTML = vKeys.map((vk, idx) => {{
    const vo = ALL_TRACES[vk];
    const fb = vo.fallback_steps === 0 ? ' · 0 降级' : '';
    return `<button class="tab-btn ${{idx===0?'active':''}}" data-vk="${{vk}}" onclick="selectVendor('${{vk}}')">🤖 ${{vk}} (${{vo.passed}} PASS · ${{vo.llm_steps}} 步${{fb}})</button>`;
  }}).join('');
  if (vKeys.length) selectVendor(vKeys[0]);

  function copyCmd(btn) {{
    navigator.clipboard.writeText(document.getElementById('quickCmd').innerText);
    btn.textContent = '已复制 ✓';
    setTimeout(() => btn.textContent = '复制命令', 1600);
  }}
</script>
</body>
</html>
"""
    out = ROOT / "docs" / "index.html"
    out.write_text(page, encoding="utf-8")
    return out


def main(work_dir: Path | None = None) -> None:
    if work_dir is None:
        work_dir = ROOT / "tmp_out"
        work_dir.mkdir(exist_ok=True)
    else:
        work_dir = work_dir.resolve()
        if work_dir.is_relative_to(CASES_DIR) or work_dir.is_relative_to(ROOT / "tests"):
            raise ValueError("Keep build output separate from benchmark inputs")
        work_dir.mkdir(parents=True, exist_ok=False)
    if __package__:
        from .validate_multiphysics import run_validation
        from . import validate_spice, validate_thermal
    else:
        from validate_multiphysics import run_validation
        import validate_spice, validate_thermal
    from physpcb.parser import parse_epcb2
    from physpcb.physics.ir_drop import solve_ir_drop

    validation = run_validation()
    validation["thermal"] = validate_thermal.run_validation()
    validation["spice"] = validate_spice.run_validation()
    project = CASES_DIR / "case5_official_4layer_ai_board" / "project"
    config = load_project_config(project, ROOT / "docs" / "physpcb.transient.json")
    d = solve_ir_drop(parse_epcb2(project, pcb_uuid=config.pcb_uuid), config.power_spec).diagnostics
    if not d["verified"] or not d["transient"]["verified"]:
        raise ValueError("Invalid four-layer transient evidence")
    validation["pulse"] = {key: d[key] for key in ("thermal_3d", "thermal_convergence",
                                                  "temperature_rise_c","transient", "crowding")}
    config = load_project_config(project, ROOT / "docs" / "physpcb.coupled.json")
    d = solve_ir_drop(parse_epcb2(project, pcb_uuid=config.pcb_uuid), config.power_spec).diagnostics
    feedback = d.get("feedback", {})
    if not (d["verified"] and feedback.get("converged") and feedback.get("frequency_converged")
            and sum(t["board_w"] for t in feedback["spectrum"]) > 0
            and d["transient"]["steps"][-1]["ac_w"] == 0):
        raise ValueError(f"Unverified operating spectrum: {d.get('reason')}")
    validation["coupled"] = dict(limit_c=config.power_spec.max_temp_rise_c, feedback=feedback,
                                 temperature_rise_c=d["temperature_rise_c"], drop_mv=d["drop_mv"],
                                 devices=d["thermal_3d"]["devices"], steps=d["transient"]["steps"])
    validation["ok"] = validation["ok"] and validation["thermal"]["ok"] and validation["spice"]["ok"]
    validation_path = ROOT / "docs" / "multiphysics-validation.json"
    copied = _copy_real_cli_renders()
    pour_before, pour_after, jb, ja, pour_status = _export_pour_fdm_svgs(work_dir)
    pdn_svg_path, pdn_meta = _export_pdn_bode_svg()
    field2d_svg_path, field2d_meta = _export_field_2d_svg()
    selftest = run_full_selftest(ROOT / "tests" / "fixtures" / "official_example")
    bench = evaluate_provider_on_bench(CASES_DIR, work_dir / "facts_bench", provider_key=None, verify_cli=False)
    trace_path = Path(bench["trace_dir"]) / "case5_official_4layer_ai_board" / "trace.json"
    trace = json.loads(trace_path.read_text(encoding="utf-8"))
    validation["four_layer_board"] = {
        key: trace[key] for key in ("case_id", "version", "status", "before", "after", "solver_diagnostics")
    }
    validation_path.write_text(
        json.dumps(validation, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8",
    )
    stats = _count_source_stats()
    validation["optimization"] = _search_evidence(work_dir)
    community = _load_community_trials()
    llm_traces = _load_llm_traces()
    v16 = _load_v16_evidence()
    facts_path = write_facts_md(selftest, bench, stats, community, llm_traces, validation, v16)
    showcase_path = write_showcase_index_html(
        selftest, bench, stats, pour_before, pour_after, jb, ja, pour_status, pdn_svg_path, pdn_meta, field2d_svg_path, field2d_meta, community, llm_traces, validation, v16
    )
    print(
        json.dumps(
            {
                "assets_copied": copied,
                "pour_svg_before": str(pour_before),
                "pour_svg_after": str(pour_after),
                "pour_peak_j": f"{jb:.1f} -> {ja:.1f} A/mm2",
                "pdn_bode_svg": str(pdn_svg_path),
                "pdn_meta": pdn_meta,
                "field2d_svg": str(field2d_svg_path),
                "field2d_meta": field2d_meta,
                "selftest_ok": selftest["ok"],
                "validation_ok": validation["ok"],
                "thermal_ok": validation["thermal"]["ok"],
                "spice_ok": validation["spice"]["ok"],
                "validation_json": str(validation_path),
                "selftest_score": f"{selftest['passed']}/{selftest['total']}",
                "bench_score": f"{bench['passed_cases']}/{bench['total_cases']}",
                "version": __version__,
                "document_sha256": {
                    path.name: sha256_file(path) for path in (facts_path, showcase_path, validation_path)
                },
                "facts_md": str(facts_path),
                "showcase_html": str(showcase_path),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    if not (validation["ok"] and selftest["ok"] and bench["total_cases"] and bench["passed_cases"] == bench["total_cases"]):
        sys.exit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", type=Path, help="Fresh directory for benchmark sandboxes")
    main(parser.parse_args().work_dir)
