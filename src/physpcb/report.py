"""Offline single-file interactive HTML physics verification & ECO report generator.

Zero external CDN dependencies: renders Before/After split-curtain thermal/IR-Drop
comparison slider, full Agent reflection & O(1) rollback timeline, V3 log diffs,
and SHA-256 cryptographic evidence fingerprints.
"""

from __future__ import annotations

import html
from pathlib import Path
from typing import List

from physpcb.agent.runtime import HealingRunResult


def generate_html_report(result: HealingRunResult, output_path: str | Path) -> Path:
    bm = result.before.summary_metrics()
    am = result.after.summary_metrics()

    drop_delta = ((am["max_drop_mv"] - bm["max_drop_mv"]) / bm["max_drop_mv"] * 100.0) if bm["max_drop_mv"] > 0 else 0.0
    temp_delta = am["max_temp_rise_c"] - bm["max_temp_rise_c"]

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
  .sub {{ color:var(--muted); font-size:13px; margin-bottom:20px; }}
  .kpi-grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(180px,1fr)); gap:12px; margin-bottom:24px; }}
  .kpi {{ background:var(--card); border:1px solid var(--border); border-radius:10px; padding:14px; }}
  .kpi .lbl {{ font-size:12px; color:var(--muted); }}
  .kpi .val {{ font-size:20px; font-weight:700; margin-top:4px; }}
  .kpi .delta {{ font-size:12px; color:#34d399; margin-top:2px; }}
  .slider-box {{ position:relative; width:100%; border-radius:12px; overflow:hidden; border:1px solid var(--border); background:#0f172a; }}
  .layer-after {{ width:100%; display:block; }}
  .layer-before {{ position:absolute; inset:0; width:100%; clip-path:inset(0 50% 0 0); pointer-events:none; }}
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
  .hash-box {{ background:var(--card); border:1px solid var(--border); border-radius:8px; padding:12px; font-family:monospace; font-size:12px; color:#94a3b8; }}
</style>
</head>
<body>
<div class="wrap">
  <h1>PhysPCB-Agent（铜场智修）物理场自愈验收报告 · {html.escape(result.project_name)}</h1>
  <div class="sub">状态：<strong>{html.escape(result.status)}</strong> ｜ 决策来源：{html.escape(result.decision_source)} ｜ 耗时：{result.elapsed_s}s ｜ 话题：#嘉立创EDA AI生态热身赛</div>

  <div class="kpi-grid">
    <div class="kpi"><div class="lbl">最大直流压降 (IR-Drop)</div><div class="val">{bm['max_drop_mv']:.1f} → {am['max_drop_mv']:.1f} mV</div><div class="delta">{drop_delta:+.1f}%</div></div>
    <div class="kpi"><div class="lbl">峰值估算温升 (IPC-2152)</div><div class="val">+{bm['max_temp_rise_c']:.1f} → +{am['max_temp_rise_c']:.1f} °C</div><div class="delta">{temp_delta:+.1f} °C</div></div>
    <div class="kpi"><div class="lbl">去耦平均环路面积</div><div class="val">{bm['avg_loop_area_mm2']:.1f} → {am['avg_loop_area_mm2']:.1f} mm²</div><div class="delta">跨分割: {int(bm['split_crossings'])} → {int(am['split_crossings'])}</div></div>
    <div class="kpi"><div class="lbl">嘉立创工艺 DFM 违例</div><div class="val">{int(bm['dfm_violations'])} → {int(am['dfm_violations'])}</div><div class="delta">异网碰撞: {int(am['clearance_violations'])}</div></div>
    <div class="kpi"><div class="lbl">机械约束锁最大位移</div><div class="val">{result.lock_displacement_mm:.4f} mm</div><div class="delta">要求严格 = 0.00 mm</div></div>
    <div class="kpi"><div class="lbl">官方 CLI DRC 状态</div><div class="val">{'PASS (0)' if result.cli_drc_verified and result.cli_drc_errors == 0 else ('Offline Gate PASS' if am['clearance_violations'] == 0 else f'ERR ({result.cli_drc_errors})')}</div><div class="delta">Append-Only V3 事务闭环</div></div>
  </div>

  <h2>一、 物理场热力图卷帘对比（左：修改前 Before ｜ 右：自愈后 After）</h2>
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

  <h2>二、 Agent 决策与 O(1) 事务回滚时间轴（Timeline Replay）</h2>
  {''.join(timeline_cards) or '<p class="muted">无修改记录。</p>'}

  <h2>三、 修复前初始物理诊断清单（含 UID 与公式依据）</h2>
  <table>
    <thead><tr><th>ID</th><th>引擎</th><th>级别</th><th>问题摘要</th><th>量化证据</th></tr></thead>
    <tbody>{''.join(findings_rows) or '<tr><td colspan="5">未检出物理违例</td></tr>'}</tbody>
  </table>

  <h2>四、 密码学 SHA-256 证据指纹</h2>
  <div class="hash-box">
    epcb2_before_sha256 : {result.sha256_before}<br/>
    epcb2_after_sha256  : {result.sha256_after}<br/>
    sandbox_directory   : {html.escape(result.sandbox_dir)}<br/>
    physics_constants   : {html.escape(str(result.before.ir_drop.constants))}
  </div>
</div>
<script>
  const slider = document.getElementById('curtain');
  const before = document.getElementById('beforeLayer');
  const line = document.getElementById('splitLine');
  slider.addEventListener('input', (e) => {{
    const v = e.target.value;
    before.style.clipPath = `inset(0 ${{100 - v}}% 0 0)`;
    line.style.left = `${{v}}%`;
  }});
</script>
</body>
</html>
"""
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(doc, encoding="utf-8")
    return out
