"""Offline single-file interactive HTML physics, FDM pour, impedance & JLCEDA Pro render report.

Zero external CDN dependencies:
- Multi-view interactive tabs:
  View 1: 2D DC IR-Drop & IPC-2152 thermal branch heatmap Before/After split curtain
  View 2: 2D Irregular Copper Pour Continuous FDM current-density PDE field (when pour solved)
  View 3: Official JLCEDA Pro real 2D canvas render PNG Before/After curtain (when --verify-cli)
- JLCPCB stackup controlled-impedance Before/After compliance table
- Official PCB_Drc.checkDetailed group-by-group comparison table
- .esch2 schematic auditable current load derivation table
- Agent reflection & O(1) rollback timeline + SHA-256 evidence fingerprints
"""

from __future__ import annotations

import html
from pathlib import Path
from typing import Dict, List

from physpcb.agent.runtime import HealingRunResult


def _build_impedance_section(result: HealingRunResult) -> str:
    b_items = {i.net_name: i for i in result.before.impedance.items}
    a_items = {i.net_name: i for i in result.after.impedance.items}
    if not b_items and not a_items:
        return ""
    rows: List[str] = []
    for net in sorted(set(b_items) | set(a_items)):
        bi = b_items.get(net)
        ai = a_items.get(net)
        ref = ai or bi
        assert ref is not None
        ok_cls = "ok-num" if abs(ref.error_pct) <= 10.0 else "warn-num"
        rows.append(
            f"<tr><td>{html.escape(net)}</td><td>{ref.mode} / {ref.target_ohm:.0f}Ω</td>"
            f"<td>{html.escape(ref.stackup_code)}</td>"
            f"<td>{f'{bi.measured_ohm:.1f}Ω ({bi.current_width_mil}mil)' if bi else '—'}</td>"
            f"<td class='{ok_cls}'>{f'{ai.measured_ohm:.1f}Ω ({ai.current_width_mil}mil, {ai.error_pct:+.1f}%)' if ai else '—'}</td></tr>"
        )
    return f"""
  <h2>受控阻抗核验（嘉立创真实叠层 Hammerstad-Jensen 模型）</h2>
  <table>
    <thead><tr><th>高速/差分网络</th><th>目标规格</th><th>板厂叠层</th><th>修复前 (Before)</th><th>修复后 (After)</th></tr></thead>
    <tbody>{''.join(rows)}</tbody>
  </table>
"""


def _build_cli_drc_section(result: HealingRunResult) -> str:
    cb = result.cli_before or {}
    ca = result.cli_after or {}
    if not (cb.get("cli_connected") or ca.get("cli_connected")):
        return ""

    b_groups: Dict[str, int] = {g["name"]: int(g["count"]) for g in (cb.get("groups") or [])}
    a_groups: Dict[str, int] = {g["name"]: int(g["count"]) for g in (ca.get("groups") or [])}
    all_names = list(dict.fromkeys(list(b_groups.keys()) + list(a_groups.keys())))

    rows: List[str] = []
    for name in all_names:
        bv = b_groups.get(name, 0)
        av = a_groups.get(name, 0)
        cls = "ok-num" if av == 0 else "warn-num"
        rows.append(f"<tr><td>{html.escape(name)}</td><td>{bv}</td><td class='{cls}'>{av}</td></tr>")

    ver = html.escape(str(ca.get("bridge_version") or cb.get("bridge_version") or "JLCEDA Pro"))
    poured = ca.get("poured_groups")
    return f"""
  <h2>嘉立创 EDA 官方 CLI 实机验收（<code>PCB_Drc.checkDetailed</code> · {ver}）</h2>
  <div class="sub">
    官方覆铜重建（<code>rebuildAllCopperRegions</code>）：<strong>{poured if poured is not None else 'N/A'}</strong> 个铜皮区域已重灌落盘 ｜
    物理/间距类官方 DRC：<strong>{cb.get('physical_drc_errors')} → {ca.get('physical_drc_errors')}</strong>
  </div>
  <table>
    <thead><tr><th>官方 DRC 分组</th><th>修复前 (Before)</th><th>修复后重铺铜 (After)</th></tr></thead>
    <tbody>{''.join(rows) or '<tr><td colspan="3">无分组数据</td></tr>'}</tbody>
  </table>
"""


def _build_schematic_loads_section(result: HealingRunResult) -> str:
    sch = result.before.schematic_info
    if not sch or not sch.inferred_loads:
        return ""
    rows = [
        f"<tr><td>{html.escape(x.designator)}</td><td>{html.escape(x.net_name)}</td>"
        f"<td>{x.current_a:.3f} A</td><td>{html.escape(x.confidence)}</td><td>{html.escape(x.derivation)}</td></tr>"
        for x in sch.inferred_loads[:12]
    ]
    return f"""
  <h2>原理图（.esch2）与器件元信息负载推导审计</h2>
  <div class="sub">扫描原理图文件：{len(sch.esch2_files)} 个 ｜ 识别器件：{len(sch.components)} 个</div>
  <table>
    <thead><tr><th>位号</th><th>电源网络</th><th>推导电流</th><th>置信度</th><th>物理推导依据</th></tr></thead>
    <tbody>{''.join(rows)}</tbody>
  </table>
"""


def generate_html_report(result: HealingRunResult, output_path: str | Path) -> Path:
    bm = result.before.summary_metrics()
    am = result.after.summary_metrics()

    drop_delta = ((am["max_drop_mv"] - bm["max_drop_mv"]) / bm["max_drop_mv"] * 100.0) if bm["max_drop_mv"] > 0 else 0.0
    temp_delta = am["max_temp_rise_c"] - bm["max_temp_rise_c"]

    cb = result.cli_before or {}
    ca = result.cli_after or {}
    has_cli_renders = bool(cb.get("render_b64") and ca.get("render_b64"))
    has_pour_fdm = bool(result.before.pour_fdm and result.before.pour_fdm.field_svg)

    timeline_cards: List[str] = []
    for step in result.timeline:
        badge_col = "#10b981" if step.status == "COMMITTED" else ("#ef4444" if step.status == "ROLLED_BACK" else "#f59e0b")
        diff_preview = html.escape("\n".join(step.appended_lines[:8]))
        if len(step.appended_lines) > 8:
            diff_preview += f"\n... ({len(step.appended_lines) - 8} more V3 log records)"
        timeline_cards.append(
            f"""
            <div class="tl-card" style="border-left:4px solid {badge_col};">
              <div class="tl-head">
                <span class="badge" style="background:{badge_col};">{step.status}</span>
                <strong>Round {step.round_index} · {html.escape(step.operator)}</strong>
                <span class="muted">tx={html.escape(step.tx_id)} | +{step.records_appended} V3 records | lock_disp={step.lock_displacement_mm:.4f}mm</span>
              </div>
              <p class="tl-reason">{html.escape(step.reason)}</p>
              {f'<details><summary>展开 .epcb2 V3 追加事务日志 ({step.records_appended} 行)</summary><pre>{diff_preview}</pre></details>' if diff_preview else ''}
            </div>
            """
        )

    findings_rows: List[str] = []
    for f in result.before.all_findings:
        findings_rows.append(
            f"<tr><td>{html.escape(f.finding_id)}</td><td>{html.escape(f.engine)}</td>"
            f"<td><span class='sev-{f.severity.lower()}'>{f.severity}</span></td>"
            f"<td>{html.escape(f.title)}</td><td>{html.escape(f.evidence)}</td></tr>"
        )

    tab_buttons = '<button class="tab-btn active" id="btnPhys" onclick="switchView(\'phys\')">2D 支路热力场卷帘 (IR-Drop / 温升)</button>'
    pour_panel = ""
    if has_pour_fdm and result.before.pour_fdm:
        tab_buttons += '<button class="tab-btn" id="btnPour" onclick="switchView(\'pour\')">2D 不规则覆铜连续 FDM 云图卷帘</button>'
        has_after_pour = bool(result.after.pour_fdm and result.after.pour_fdm.field_svg)
        if has_after_pour and result.after.pour_fdm:
            pour_panel = f"""
  <div id="viewPour" style="display:none;">
    <div class="slider-box">
      <div class="layer-after">{result.after.pour_fdm.field_svg}</div>
      <div class="layer-before" id="beforePourLayer">{result.before.pour_fdm.field_svg}</div>
      <div class="divider" id="splitPourLine"></div>
    </div>
    <div class="slider-ctrl">
      <span>← 修复前覆铜缩颈 ({result.before.pour_fdm.peak_current_density_a_mm2:.1f} A/mm², +{result.before.pour_fdm.peak_temp_rise_c:.1f}°C)</span>
      <input id="curtainPour" type="range" min="0" max="100" value="50" />
      <span>跨桥自愈后 ({result.after.pour_fdm.peak_current_density_a_mm2:.1f} A/mm², +{result.after.pour_fdm.peak_temp_rise_c:.1f}°C) →</span>
    </div>
  </div>
"""
        else:
            pour_panel = f"""
  <div id="viewPour" style="display:none;">
    <div class="slider-box" style="padding:10px;">{result.before.pour_fdm.field_svg}</div>
    <div class="sub" style="margin-top:8px;">
      有效网格单元：{result.before.pour_fdm.active_cells} ｜ 步长：{result.before.pour_fdm.grid_step_mil} mil ｜
      峰值电流密度：<strong>{result.before.pour_fdm.peak_current_density_a_mm2:.1f} A/mm²</strong> ｜
      2D 稳态热 PDE 峰值温升：<strong>+{result.before.pour_fdm.peak_temp_rise_c:.1f} °C</strong>
    </div>
  </div>
"""

    cli_render_panel = ""
    if has_cli_renders:
        tab_buttons += '<button class="tab-btn" id="btnCli" onclick="switchView(\'cli\')">嘉立创 EDA 官方真实 2D 渲染图卷帘</button>'
        cli_render_panel = f"""
  <div id="viewCli" style="display:none;">
    <div class="slider-box">
      <img class="layer-after" src="data:image/png;base64,{ca['render_b64']}" alt="JLCEDA After Render" />
      <img class="layer-before" id="beforeCliLayer" src="data:image/png;base64,{cb['render_b64']}" alt="JLCEDA Before Render" />
      <div class="divider" id="splitCliLine"></div>
    </div>
    <div class="slider-ctrl">
      <span>← 全部看修改前官方渲染 (Before)</span>
      <input id="curtainCli" type="range" min="0" max="100" value="50" />
      <span>全部看重铺铜自愈后官方渲染 (After) →</span>
    </div>
  </div>
"""

    cli_drc_label = (
        f"PASS (物理/间距 {result.cli_drc_errors})"
        if result.cli_drc_verified and result.cli_drc_errors == 0
        else ("Offline PASS" if not result.cli_drc_verified and am["clearance_violations"] == 0 else f"ERR ({result.cli_drc_errors})")
    )

    doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>PhysPCB-Agent 物理自愈验收报告 · {html.escape(result.project_name)}</title>
<style>
  :root {{ --bg:#0b1120; --card:#111827; --border:#1f2937; --fg:#f1f5f9; --muted:#94a3b8; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; padding:28px; background:var(--bg); color:var(--fg); font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif; line-height:1.55; }}
  .wrap {{ max-width:1180px; margin:0 auto; }}
  h1 {{ margin:0 0 6px; font-size:24px; }}
  h2 {{ margin:28px 0 12px; font-size:18px; border-bottom:1px solid var(--border); padding-bottom:6px; }}
  .sub {{ color:var(--muted); font-size:13px; margin-bottom:16px; }}
  .kpi-grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(175px,1fr)); gap:12px; margin-bottom:24px; }}
  .kpi {{ background:var(--card); border:1px solid var(--border); border-radius:10px; padding:14px; }}
  .kpi .lbl {{ font-size:12px; color:var(--muted); }}
  .kpi .val {{ font-size:19px; font-weight:700; margin-top:4px; }}
  .kpi .delta {{ font-size:12px; color:#34d399; margin-top:2px; }}
  .tabs {{ display:flex; gap:8px; margin-bottom:12px; flex-wrap:wrap; }}
  .tab-btn {{ background:#1e293b; color:#cbd5e1; border:1px solid #334155; padding:8px 14px; border-radius:8px; cursor:pointer; font-size:13px; font-weight:600; }}
  .tab-btn.active {{ background:#0284c7; color:#ffffff; border-color:#38bdf8; }}
  .slider-box {{ position:relative; width:100%; border-radius:12px; overflow:hidden; border:1px solid var(--border); background:#0f172a; }}
  .layer-after {{ width:100%; display:block; }}
  .layer-before {{ position:absolute; inset:0; width:100%; height:100%; object-fit:contain; clip-path:inset(0 50% 0 0); pointer-events:none; }}
  .divider {{ position:absolute; top:0; bottom:0; left:50%; width:2px; background:#38bdf8; box-shadow:0 0 8px #38bdf8; pointer-events:none; }}
  .slider-ctrl {{ display:flex; align-items:center; gap:12px; margin-top:10px; font-size:13px; color:var(--muted); }}
  .slider-ctrl input {{ flex:1; }}
  .tl-card {{ background:var(--card); border:1px solid var(--border); border-radius:8px; padding:12px 14px; margin-bottom:10px; }}
  .tl-head {{ display:flex; flex-wrap:wrap; align-items:center; gap:8px; }}
  .badge {{ color:#fff; font-size:11px; font-weight:700; padding:2px 8px; border-radius:999px; }}
  .muted {{ color:var(--muted); font-size:12px; }}
  .tl-reason {{ margin:8px 0 6px; font-size:14px; }}
  pre {{ background:#020617; color:#cbd5e1; padding:10px; border-radius:6px; overflow:auto; font-size:11px; }}
  table {{ width:100%; border-collapse:collapse; background:var(--card); border-radius:8px; overflow:hidden; font-size:13px; }}
  th, td {{ border:1px solid var(--border); padding:8px 10px; text-align:left; vertical-align:top; }}
  th {{ background:#1e293b; }}
  .sev-critical {{ color:#f87171; font-weight:700; }}
  .sev-high {{ color:#fb923c; font-weight:700; }}
  .sev-medium {{ color:#facc15; font-weight:700; }}
  .ok-num {{ color:#34d399; font-weight:700; }}
  .warn-num {{ color:#fbbf24; font-weight:700; }}
  .hash-box {{ background:var(--card); border:1px solid var(--border); border-radius:8px; padding:12px; font-family:monospace; font-size:12px; color:#94a3b8; }}
</style>
</head>
<body>
<div class="wrap">
  <h1>PhysPCB-Agent（铜场智修）多物理场自愈验收报告 · {html.escape(result.project_name)}</h1>
  <div class="sub">状态：<strong>{html.escape(result.status)}</strong> ｜ 决策来源：{html.escape(result.decision_source)} ｜ 耗时：{result.elapsed_s}s ｜ 话题：#嘉立创EDA AI生态热身赛</div>

  <div class="kpi-grid">
    <div class="kpi"><div class="lbl">最大直流压降 (IR-Drop)</div><div class="val">{bm['max_drop_mv']:.1f} → {am['max_drop_mv']:.1f} mV</div><div class="delta">{drop_delta:+.1f}%</div></div>
    <div class="kpi"><div class="lbl">峰值估算温升 (IPC-2152)</div><div class="val">+{bm['max_temp_rise_c']:.1f} → +{am['max_temp_rise_c']:.1f} °C</div><div class="delta">{temp_delta:+.1f} °C</div></div>
    <div class="kpi"><div class="lbl">受控阻抗最大偏差</div><div class="val">{bm['impedance_max_err_pct']:.1f}% → {am['impedance_max_err_pct']:.1f}%</div><div class="delta">违例: {int(bm['impedance_violations'])} → {int(am['impedance_violations'])}</div></div>
    <div class="kpi"><div class="lbl">嘉立创工艺 DFM 违例</div><div class="val">{int(bm['dfm_violations'])} → {int(am['dfm_violations'])}</div><div class="delta">异网碰撞: {int(am['clearance_violations'])}</div></div>
    <div class="kpi"><div class="lbl">机械约束锁最大位移</div><div class="val">{result.lock_displacement_mm:.4f} mm</div><div class="delta">要求严格 = 0.00 mm</div></div>
    <div class="kpi"><div class="lbl">官方 CLI DRC 状态</div><div class="val">{cli_drc_label}</div><div class="delta">Append-Only V3 事务闭环</div></div>
  </div>

  <h2>多物理场与官方实拍卷帘对比</h2>
  <div class="tabs">{tab_buttons}</div>
  <div id="viewPhys">
    <div class="slider-box">
      <div class="layer-after">{result.after.ir_drop.heatmap_svg}</div>
      <div class="layer-before" id="beforeLayer">{result.before.ir_drop.heatmap_svg}</div>
      <div class="divider" id="splitLine"></div>
    </div>
    <div class="slider-ctrl">
      <span>← 全部看修改前 (Before)</span>
      <input id="curtain" type="range" min="0" max="100" value="50" />
      <span>全部看自愈后 (After) →</span>
    </div>
  </div>
  {pour_panel}
  {cli_render_panel}

  {_build_impedance_section(result)}
  {_build_cli_drc_section(result)}
  {_build_schematic_loads_section(result)}

  <h2>Agent 决策与 O(1) 事务回滚时间轴（Timeline Replay）</h2>
  {''.join(timeline_cards) or '<p class="muted">无修改记录。</p>'}

  <h2>修复前初始物理诊断清单（含 UID 与公式依据）</h2>
  <table>
    <thead><tr><th>ID</th><th>引擎</th><th>级别</th><th>问题摘要</th><th>量化证据</th></tr></thead>
    <tbody>{''.join(findings_rows) or '<tr><td colspan="5">未检出物理违例</td></tr>'}</tbody>
  </table>

  <h2>密码学 SHA-256 证据指纹</h2>
  <div class="hash-box">
    epcb2_before_sha256 : {result.sha256_before}<br/>
    epcb2_after_sha256  : {result.sha256_after}<br/>
    sandbox_directory   : {html.escape(result.sandbox_dir)}<br/>
    physics_constants   : {html.escape(str(result.before.ir_drop.constants))}
  </div>
</div>
<script>
  function bindSlider(sliderId, layerId, lineId) {{
    const s = document.getElementById(sliderId);
    const l = document.getElementById(layerId);
    const d = document.getElementById(lineId);
    if (!s || !l || !d) return;
    s.addEventListener('input', (e) => {{
      const v = e.target.value;
      l.style.clipPath = `inset(0 ${{100 - v}}% 0 0)`;
      d.style.left = `${{v}}%`;
    }});
  }}
  bindSlider('curtain', 'beforeLayer', 'splitLine');
  bindSlider('curtainPour', 'beforePourLayer', 'splitPourLine');
  bindSlider('curtainCli', 'beforeCliLayer', 'splitCliLine');
  function switchView(mode) {{
    for (const [k, vid, bid] of [['phys','viewPhys','btnPhys'],['pour','viewPour','btnPour'],['cli','viewCli','btnCli']]) {{
      const v = document.getElementById(vid);
      const b = document.getElementById(bid);
      if (!v || !b) continue;
      if (k === mode) {{ v.style.display = 'block'; b.classList.add('active'); }}
      else {{ v.style.display = 'none'; b.classList.remove('active'); }}
    }}
  }}
</script>
</body>
</html>
"""
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(doc, encoding="utf-8")
    return out
