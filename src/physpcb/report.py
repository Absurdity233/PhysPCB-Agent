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
from physpcb.certificate import run_solver_diagnostics, summarize_delivery_verification
from physpcb.diff_visual import build_onion_skin_diff
from physpcb.parser import parse_epcb2
from physpcb.physics.crosstalk_si import CrosstalkSiReport, analyze_crosstalk_si
from physpcb.physics.impedance import JLCPCB_STACKUPS, analyze_etch_tolerance
from physpcb.physics.pdn_peec import PdnImpedanceReport, analyze_pdn_peec
from physpcb.physics.pour_fdm import TransientThermalResult, solve_pour_transient_thermal


def _build_impedance_section(result: HealingRunResult) -> str:
    b_items = {i.net_name: i for i in result.before.impedance.items}
    a_items = {i.net_name: i for i in result.after.impedance.items}
    if not b_items and not a_items:
        return ""
    rows: List[str] = []
    tolerance_pct = getattr(result, "effective_limits", {}).get("impedance_tolerance_pct", 10.0)
    for net in sorted(set(b_items) | set(a_items)):
        bi = b_items.get(net)
        ai = a_items.get(net)
        ref = ai or bi
        assert ref is not None
        ok_cls = "ok-num" if abs(ref.error_pct) <= tolerance_pct else "warn-num"
        st_obj = JLCPCB_STACKUPS.get(ref.stackup_code, JLCPCB_STACKUPS["JLC04161H-7628"])
        et = analyze_etch_tolerance(
            ref.current_width_mil,
            st_obj,
            mode=ref.mode,
            topology="MICROSTRIP",
            spacing_or_gap_mil=ref.spacing_mil or 6.0,
        )
        et_cls = "ok-num" if et.manufacturable else "warn-num"
        rows.append(
            f"<tr><td>{html.escape(net)}</td><td>{ref.mode} / {ref.target_ohm:.0f}Ω</td>"
            f"<td>{html.escape(ref.stackup_code)}</td>"
            f"<td>{f'{bi.measured_ohm:.1f}Ω ({bi.current_width_mil}mil)' if bi else '—'}</td>"
            f"<td class='{ok_cls}'>{f'{ai.measured_ohm:.1f}Ω ({ai.current_width_mil}mil, {ai.error_pct:+.1f}%)' if ai else '—'}</td>"
            f"<td class='{et_cls}'>±{et.delta_z_pct:.2f}% (±{et.delta_z_ohm:.2f}Ω / ±0.02mm)</td></tr>"
        )
    return f"""
  <h2>受控阻抗与板厂蚀刻公差核验（嘉立创叠层 · Hammerstad-Jensen / IPC-2141）</h2>
  <table>
    <thead><tr><th>高速/差分网络</th><th>目标规格</th><th>板厂叠层</th><th>修复前 (Before)</th><th>修复后 (After)</th><th>板厂蚀刻敏感度 (±0.02mm)</th></tr></thead>
    <tbody>{''.join(rows)}</tbody>
  </table>
"""


def _render_transient_thermal_svg(tr: TransientThermalResult) -> str:
    w, h = 720, 260
    pl, pt, pr, pb = 54, 34, 24, 38
    pw, ph = w - pl - pr, h - pt - pb
    t_max = max(tr.time_ms[-1] if tr.time_ms else 1.0, 1.0)
    y_max = max(tr.steady_state_dt_c, tr.peak_pulse_dt_c, 1.0) * 1.15

    def sx(t: float) -> float:
        return pl + (t / t_max) * pw

    def sy(dt: float) -> float:
        return pt + (1.0 - dt / y_max) * ph

    pts = " ".join(f"{sx(t):.1f},{sy(v):.1f}" for t, v in zip(tr.time_ms, tr.peak_dt_curve_c))
    ys = sy(tr.steady_state_dt_c)
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" '
        'style="width:100%;height:auto;background:#0f172a;border-radius:10px;font-family:system-ui,sans-serif;">',
        f'<text x="16" y="22" fill="#f8fafc" font-size="12.5" font-weight="600">'
        f'Crank-Nicolson 2D 瞬态脉冲热 PDE ({html.escape(tr.net_name)}, {tr.pulse_current_a}A / {tr.pulse_duration_ms:.0f}ms) | '
        f'脉冲峰值 +{tr.peak_pulse_dt_c:.2f}°C vs 稳态 +{tr.steady_state_dt_c:.2f}°C (τ≈{tr.thermal_time_constant_ms:.0f}ms)</text>',
        f'<line x1="{pl}" y1="{pt+ph}" x2="{pl+pw}" y2="{pt+ph}" stroke="#334155" stroke-width="1"/>',
        f'<line x1="{pl}" y1="{pt}" x2="{pl}" y2="{pt+ph}" stroke="#334155" stroke-width="1"/>',
        f'<line x1="{pl}" y1="{ys:.1f}" x2="{pl+pw}" y2="{ys:.1f}" stroke="#f59e0b" stroke-width="1.4" stroke-dasharray="6,4"/>',
        f'<text x="{pl+pw-150}" y="{max(ys-5, pt+12):.1f}" fill="#fbbf24" font-size="10">稳态极限 ΔT_ss = +{tr.steady_state_dt_c:.2f}°C</text>',
        f'<polyline points="{pts}" fill="none" stroke="#f43f5e" stroke-width="2.4"/>',
        f'<text x="{pl+pw-45}" y="{pt+ph+22}" fill="#94a3b8" font-size="10">{t_max:.0f} ms</text>',
        f'<text x="{pl}" y="{pt+ph+22}" fill="#94a3b8" font-size="10">0 ms</text>',
        f'<text x="8" y="{pt+8}" fill="#94a3b8" font-size="10">+{y_max:.1f}°C</text>',
        f'<text x="14" y="{pt+ph}" fill="#94a3b8" font-size="10">0°C</text>',
        "</svg>",
    ]
    return "".join(parts)


def _build_em_pdn_crosstalk_section(result: HealingRunResult) -> str:
    """Build v0.8 PEEC PDN Bode (Before/After overlay), Odd/Even Crosstalk & Transient Thermal section."""
    pdn: PdnImpedanceReport | None = result.after.pdn or result.before.pdn
    xtalk: CrosstalkSiReport | None = result.after.crosstalk or result.before.crosstalk
    tr_res: TransientThermalResult | None = None

    output_pcb = Path(result.epcb2_path or result.sandbox_dir)
    if (pdn is None or xtalk is None or result.after.pour_fdm is not None) and output_pcb.exists():
        try:
            proj = parse_epcb2(output_pcb, pcb_uuid=result.pcb_uuid or None)
            if pdn is None and result.after.ir_drop.net_name:
                pdn = analyze_pdn_peec(
                    proj,
                    net_name=result.after.ir_drop.net_name,
                    nominal_voltage_v=5.0,
                    transient_current_a=max(result.after.ir_drop.total_load_a * 0.5, 0.5),
                )
            if xtalk is None:
                xtalk = analyze_crosstalk_si(proj, stackup_code=result.after.impedance.stackup_code)
            if result.after.pour_fdm is not None and result.after.pour_fdm.verified:
                pf = result.after.pour_fdm
                tr_res = solve_pour_transient_thermal(
                    proj,
                    net_name=pf.net_name,
                    endpoints=pf.endpoints,
                    layer_id=pf.layer_id,
                    copper_oz=pf.copper_oz,
                    target_grid_cells=1600,
                    pulse_duration_ms=200.0,
                    n_steps=16,
                )
        except Exception:
            pass

    blocks: List[str] = []
    if pdn is not None and pdn.bode_svg:
        blocks.append(
            f"""
  <h2>PEEC 频域 PDN 阻抗谱与反谐振抑制对比（FastHenry2 风格部分电感 + 10kHz–500MHz RLC 扫频）</h2>
  <div class="sub">
    电源网：<strong>{html.escape(pdn.net_name)}</strong> ｜ 识别去耦电容：<strong>{len(pdn.decap_branches)} 颗</strong> ｜
    层间平行板电容：<strong>{pdn.plane_cap_pf:.1f} pF</strong> ｜
    当前带内峰值：<strong>{pdn.max_z_in_band_ohm*1000:.1f} mΩ @ {pdn.max_z_freq_mhz:.1f} MHz</strong> ｜
    {html.escape(pdn.remediation_note)}
  </div>
  <div style="border:1px solid var(--border);border-radius:12px;overflow:hidden;">{pdn.bode_svg}</div>
"""
        )

    if xtalk is not None:
        xt_rows = "".join(
            f"<tr><td>{html.escape(p.net_a)} ↔ {html.escape(p.net_b)}</td><td>L{p.layer_id}</td>"
            f"<td>{p.coupled_len_mil:.0f} mil</td><td>{p.edge_gap_mil:.1f} mil</td>"
            f"<td class='{'warn-num' if p.next_db > -24.0 else 'ok-num'}'>{p.next_db:.1f} dB ({p.next_pct:.1f}%)</td>"
            f"<td>{p.fext_db:.1f} dB</td><td>≥ {p.recommended_gap_mil:.0f} mil (3H)</td></tr>"
            for p in xtalk.pairs[:8]
        )
        blocks.append(
            f"""
  <h2>奇偶模平行串扰（NEXT / FEXT）与高频趋肤损耗体检</h2>
  <div class="sub">
    叠层：<strong>{html.escape(xtalk.stackup_code)}</strong> ｜ 扫描平行耦合对：<strong>{xtalk.pairs_checked} 对</strong> ｜
    最恶劣 NEXT：<strong>{xtalk.worst_next_db:.1f} dB ({xtalk.worst_next_pct:.1f}%)</strong> ｜
    100MHz 铜趋肤深度：<strong>{xtalk.skin_depth_100mhz_um:.3f} μm</strong> ｜
    1GHz FR-4 综合插损：<strong>{xtalk.loss_1ghz_db_per_inch:.3f} dB/inch</strong>
  </div>
  <table>
    <thead><tr><th>平行耦合线对</th><th>层</th><th>并行长度</th><th>边间距</th><th>近端串扰 NEXT</th><th>远端串扰 FEXT</th><th>建议 3H 间距</th></tr></thead>
    <tbody>{xt_rows or '<tr><td colspan="7">未检出超标平行串扰耦合对（安全）</td></tr>'}</tbody>
  </table>
"""
        )

    if tr_res is not None:
        blocks.append(
            f"""
  <h2>Crank-Nicolson 2D 瞬态脉冲热 PDE（200ms 堵转/浪涌工况 vs 稳态温升）</h2>
  <div style="border:1px solid var(--border);border-radius:12px;overflow:hidden;">{_render_transient_thermal_svg(tr_res)}</div>
"""
        )

    lr = result.before.loop_return
    lr_after = getattr(result.after, "loop_return", None)
    transitions = list(getattr(lr, "layer_transitions", ()) or ())
    edge_metrics = list(getattr(lr, "plane_edge_metrics", ()) or ())
    emi_before = getattr(lr, "emi_spectrum", None)
    emi_after = getattr(lr_after, "emi_spectrum", None) if lr_after is not None else None
    if lr.floating_gnd_islands or lr.geodesic_detours or transitions or edge_metrics:
        isl_rows = "".join(
            f"<tr><td>{html.escape(i.island_id)}</td><td>L{i.layer_id}</td><td>{i.area_mm2:.1f} mm²</td>"
            f"<td>{i.gnd_pad_count}</td><td>{i.connected_via_count}</td></tr>"
            for i in lr.floating_gnd_islands[:6]
        )
        det_rows = "".join(
            f"<tr><td>{html.escape(d.net_name)}</td><td>L{d.sig_layer}→L{d.ref_layer}</td>"
            f"<td>{d.direct_len_mm:.1f} mm</td>"
            + (
                "<td colspan='2' class='warn-num'>参考层路径未验证</td></tr>"
                if d.disconnected_planes
                else f"<td>{d.geodesic_len_mm:.1f} mm ({d.detour_ratio:.2f}×)</td>"
                     f"<td class='warn-num'>+{d.extra_inductance_nh:.1f} nH</td></tr>"
            )
            for d in lr.geodesic_detours[:6]
        )
        lt_rows = "".join(
            f"<tr><td>{html.escape(t.net_name)}</td><td>L{t.from_layer}→L{t.to_layer}</td>"
            f"<td>L{t.ref_from_layer}({html.escape(t.ref_from_net)})→L{t.ref_to_layer}({html.escape(t.ref_to_net)})</td>"
            f"<td>{f'{t.nearest_return_mm:.2f} mm' if t.nearest_return_mm is not None else '无近端通道'}</td>"
            f"<td class='warn-num'>+{t.delta_l_nh:.2f} nH</td></tr>"
            for t in transitions[:8]
        )
        edge_rows = "".join(
            f"<tr><td>{html.escape(e.net_name)}</td><td>L{e.sig_layer}/L{e.ref_layer}({html.escape(e.ref_net)})</td>"
            f"<td class='warn-num'>{e.edge_clearance_mm:.2f} mm</td><td>≥ {e.required_3h_mm:.2f} mm (3H)</td>"
            f"<td>{e.exposed_span_mm:.1f} mm</td></tr>"
            for e in edge_metrics[:6]
        )
        ret_svg = getattr(lr, "return_path_svg", "")
        blocks.append(
            f"""
  <h2>回流完整性分析：3D 孤岛、跨槽测地绕行与高速换层回流过孔</h2>
  {f'<div style="border:1px solid var(--border);border-radius:12px;overflow:hidden;margin-bottom:10px;">{ret_svg}</div>' if ret_svg else ''}
  {f'<table><thead><tr><th>悬空孤岛 ID</th><th>层</th><th>面积</th><th>孤岛 GND 焊盘</th><th>缝合过孔</th></tr></thead><tbody>{isl_rows}</tbody></table>' if isl_rows else ''}
  {f'<table style="margin-top:10px;"><thead><tr><th>跨分割信号</th><th>信号/参考层</th><th>直线长度</th><th>8 邻域测地回流长</th><th>附加环路电感 ΔL</th></tr></thead><tbody>{det_rows}</tbody></table>' if det_rows else ''}
  {f'<table style="margin-top:10px;"><thead><tr><th>换层高速信号</th><th>信号换层</th><th>参考平面切换</th><th>最近回流通道</th><th>双过孔附加电感 ΔL</th></tr></thead><tbody>{lt_rows}</tbody></table>' if lt_rows else ''}
  {f'<table style="margin-top:10px;"><thead><tr><th>贴边高速信号</th><th>信号/参考面</th><th>实测边距</th><th>3H 要求</th><th>并行贴边长度</th></tr></thead><tbody>{edge_rows}</tbody></table>' if edge_rows else ''}
"""
        )

    if emi_before is not None or emi_after is not None:
        from physpcb.physics.emi_spectrum import render_cispr32_spectrum_svg

        primary = emi_before or emi_after
        svg_emi = (
            render_cispr32_spectrum_svg(emi_before, emi_after)
            if (emi_before is not None and emi_after is not None and emi_after is not emi_before)
            else (getattr(lr, "emi_spectrum_svg", "") or render_cispr32_spectrum_svg(primary))
        )
        margin_txt = f"{primary.worst_margin_db:+.1f} dB" if primary.worst_margin_db is not None else "—"
        max_i_txt = f"{primary.max_compliant_current_ma:.3f} mA" if primary.max_compliant_current_ma is not None else "—"
        after_txt = ""
        if emi_after is not None and emi_after is not emi_before and emi_after.worst_margin_db is not None:
            after_txt = f" ｜ 修复后 ΔL：<strong>{emi_after.delta_l_nh:.2f} nH</strong>，裕量：<strong>{emi_after.worst_margin_db:+.1f} dB</strong>"
        blocks.append(
            f"""
  <h2>CISPR 32 Class B (3m) 谐波辐射频谱量化评估</h2>
  <div class="sub">
    最恶劣回流不连续网络：<strong>{html.escape(primary.net_name or '—')}</strong> ｜
    附加电感 ΔL：<strong>{primary.delta_l_nh:.2f} nH</strong> ｜
    最差裕量：<strong>{margin_txt}</strong> ｜
    最大合规峰值电流：<strong>{max_i_txt}</strong>{after_txt}
  </div>
  <div class="sub">{html.escape(primary.verdict)}</div>
  <div style="border:1px solid var(--border);border-radius:12px;overflow:hidden;">{svg_emi}</div>
"""
        )

    return "".join(blocks)


def _build_cli_drc_section(result: HealingRunResult) -> str:
    cb = result.cli_before or {}
    ca = result.cli_after or {}
    if not (cb or ca):
        return ""

    b_groups: Dict[str, int] = {g["name"]: int(g["count"]) for g in (cb.get("groups") or [])}
    a_groups: Dict[str, int] = {g["name"]: int(g["count"]) for g in (ca.get("groups") or [])}
    all_names = list(dict.fromkeys(list(b_groups.keys()) + list(a_groups.keys())))

    rows: List[str] = []
    for name in all_names:
        bv = b_groups.get(name, "—")
        av = a_groups.get(name, "—")
        cls = "ok-num" if av == 0 else "warn-num"
        rows.append(f"<tr><td>{html.escape(name)}</td><td>{bv}</td><td class='{cls}'>{av}</td></tr>")

    ver = html.escape(str(ca.get("bridge_version") or cb.get("bridge_version") or "JLCEDA Pro"))
    def field_text(key: str, fallback: str = "未记录") -> str:
        value = ca.get(key)
        return html.escape(str(value)) if value is not None else fallback

    post_save = ca.get("post_save_verified")
    post_save_text = "已通过" if post_save is True else ("未通过" if post_save is False else "未执行")
    reason = f'<div class="sub">{html.escape(str(ca["reason"]))}</div>' if ca.get("reason") else ""
    pcb_uuid = html.escape(str(result.pcb_uuid or ca.get("expected_pcb_uuid") or "未记录"))
    return f"""
  <h2>嘉立创 EDA 官方 CLI 实机验收（<code>PCB_Drc.checkDetailed</code> · {ver}）</h2>
  <div class="sub">
    输出 PCB UUID <code>{pcb_uuid}</code> ｜ 官方复验 PCB UUID <code>{field_text('pcb_uuid')}</code>
  </div>
  <div class="sub">
    DRC 状态 <strong>{field_text('drc_state', '未执行')}</strong> ｜ 违规总数 <strong>{field_text('total_drc_errors')}</strong> ｜ 检查失败项 <strong>{field_text('failed_items')}</strong> ｜ 保存后复核 <strong>{post_save_text}</strong>
  </div>
  <div class="sub">
    官方覆铜重建区域数 <strong>{field_text('poured_groups')}</strong> ｜ 官方物理类违规数 <strong>{field_text('physical_drc_errors')}</strong>
  </div>
  {reason}
  <table>
    <thead><tr><th>官方 DRC 分组</th><th>修复前 (Before)</th><th>修复后重铺铜 (After)</th></tr></thead>
    <tbody>{''.join(rows) or '<tr><td colspan="3">无分组数据</td></tr>'}</tbody>
  </table>
"""


def _build_schematic_loads_section(result: HealingRunResult) -> str:
    sch = result.before.schematic_info
    if not sch or not (sch.inferred_loads or sch.sch_pcb_mismatch_warnings):
        return ""
    rows = [
        f"<tr><td>{html.escape(x.designator)}</td><td>{html.escape(x.net_name)}</td>"
        f"<td>{x.current_a:.3f} A</td><td>{html.escape(x.confidence)}</td><td>{html.escape(x.derivation)}</td></tr>"
        for x in sch.inferred_loads[:12]
    ]
    warnings = "".join(f"<li>{html.escape(warning)}</li>" for warning in sch.sch_pcb_mismatch_warnings)
    warning_list = f"<ul>{warnings}</ul>" if warnings else ""
    return f"""
  <h2>原理图（.esch2）与器件元信息负载推导审计</h2>
  <div class="sub">扫描原理图文件：{len(sch.esch2_files)} 个 ｜ 识别器件：{len(sch.components)} 个</div>
  {warning_list}
  <table>
    <thead><tr><th>位号</th><th>电源网络</th><th>推导电流</th><th>置信度</th><th>物理推导依据</th></tr></thead>
    <tbody>{''.join(rows) or '<tr><td colspan="5">没有可列出的负载建议</td></tr>'}</tbody>
  </table>
"""


def _solver_section(result: HealingRunResult) -> str:
    """Display recorded residuals only. Earlier mesh levels remain provisional."""
    rows = []
    notes = []

    def fmt(data, key, spec=".3g"):
        value = data.get(key)
        return format(value, spec) if value is not None else "—"

    thresholds = []
    for stage, records in run_solver_diagnostics(result).items():
        for role, data in records.items():
            title = ("原板" if stage == "before" else "交付板") + ("电源" if role == "ir_drop" else "覆铜")
            net = html.escape(str(data.get("net_name") or ""))
            model = html.escape(str(data.get("model") or "—"))
            verified = data.get("verified") is True
            status = "通过" if verified else "未验证"
            color = "ok-num" if verified else "warn-num"
            levels = data.get("levels") or []
            stats = levels[-1] if levels else data
            mesh = " → ".join(fmt(item, "cells", "d") for item in levels if item.get("cells")) or "—"
            isothermal = data.get("isothermal_c") is not None
            heat = "—" if isothermal else fmt(stats, "thermal_energy_relative", ".2e")
            temperature = "—" if isothermal else fmt(stats, "mesh_temperature_relative", ".3%")
            limits = data.get("limits")
            if limits and limits not in thresholds:
                thresholds.append(limits)
            rows.append(f"""
              <tr><td>{title} {net}<br>{model}</td><td class="{color}">{status}</td><td>{mesh}</td>
              <td>{fmt(stats, 'mesh_drop_relative', '.3%')} / {temperature}</td>
              <td>{fmt(stats, 'iterations', 'd')} / {fmt(stats, 'iteration_delta_c')}</td>
              <td>{fmt(stats, 'kcl_relative', '.2e')}</td>
              <td>{fmt(stats, 'electrical_energy_relative', '.2e')} / {heat}</td></tr>""")
            details = []
            if data.get("reason"):
                details.append(str(data["reason"]))
            if verified and stats.get("drop_mv") is not None:
                details.append(f"压降 {fmt(stats, 'drop_mv', '.4g')} mV")
                if not isothermal:
                    details.append(f"峰值温升 {fmt(stats, 'temperature_rise_c', '.4g')} °C")
            if data.get("layer_depths_estimated"):
                details.append("层距按已知叠层或板厚估算")
            if data.get("model") == "1D IPC":
                details.append("走线按 IPC 经验公式估算温升")
            if isothermal:
                details.append(f"等温 {fmt(data, 'isothermal_c')} °C，未求解温升")
            elif stats.get("thermal_boundary") == "fixed_source":
                details.append(f"缺少有效板框，供电端固定为 {fmt(data, 'ambient_c')} °C")
            elif stats.get("thermal_boundary") == "layered_3d":
                field = stats["thermal_3d"]
                details.append(f"分层热网每层 {field['cells_per_layer']} 单元，{field['barrels']} 个金属化孔")
                for layer in field["layers"]:
                    details.append(f"L{layer['layer_id']} 峰值温升 {layer['peak_rise_c']:.2f} °C")
                for dev in field["devices"]:
                    details.append(f"{dev['designator']} 耗散 {dev['power_w']:.3g} W，结温 {dev['junction_c']:.2f} °C")
            if data.get("transient"):
                pulse = data["transient"]
                details.append(f"瞬态 {len(pulse['steps'])} 步，最大压降 {pulse['max_drop_mv']:.3f} mV，峰值温升 {pulse['peak_rise_c']:.3f} °C")
            feedback = data.get("feedback", {})
            if feedback:
                tones = feedback.get("spectrum", [])
                joint = feedback.get("converged") and feedback.get("frequency_converged")
                details.append("电热与频域联合收敛" if joint else "电热与频域联合收敛未验证")
                if tones:
                    details.append(f"{len(tones)} 个工作频点，板内交流损耗 "
                                   f"{sum(tone['board_w'] for tone in tones)*1000:.4g} mW")
                    for tone in tones:
                        details.append(f"{tone['frequency_hz']/1e6:g} MHz，板内损耗 {tone['board_w']*1000:.4g} mW")
                else:
                    details.append("无工作频谱，扫频激励未计入热源")
            if data.get("crowding"):
                crowd = data["crowding"]
                details.append(f"铜面局部电流密度 {crowd['peak_a_mm2']:.2f} A/mm²" if crowd["verified"] else "铜面局部电流密度未验证")
            for item in data.get("element_violations", []):
                details.append(f"{item['element_id']} {item['field']} 超限或证据不足")
            if stats.get("thermal_boundary") == "lumped_substrate":
                details.append(
                    f"环境 {fmt(data, 'ambient_c')} °C，板材等效导热系数 {fmt(data, 'substrate_k_w_mk')} W/(m·K)，"
                    f"双面各按 {fmt(data, 'convection_w_m2k')} W/(m²·K) 对流散热"
                )
            if details:
                notes.append(f'<li>{title} {net} · {html.escape("，".join(details))}</li>')
    if not rows:
        return ""
    for limits in thresholds:
        notes.append(
            f"<li>FVM 验证阈值 · 压降网格变化 {fmt(limits, 'mesh_drop_relative', '.2%')}，"
            f"温升网格变化 {fmt(limits, 'mesh_temperature_relative', '.2%')}，"
            f"末次温差 {fmt(limits, 'iteration_delta_c')} °C，电流残差 {fmt(limits, 'kcl_relative')}，"
            f"电功率偏差 {fmt(limits, 'electrical_energy_relative', '.2%')}，"
            f"热平衡偏差 {fmt(limits, 'thermal_energy_relative', '.2%')}</li>"
        )
    return f"""
    <h2>电热求解与守恒检查</h2>
    <div style="overflow-x:auto"><table><thead><tr>
      <th>工况与模型</th><th>数值验证</th><th>各级网格单元数</th><th>网格变化<br>压降 / 温升</th>
      <th>迭代次数 / 末次温差 (°C)</th><th>电流守恒<br>相对残差</th><th>电功率 / 热平衡<br>相对误差</th>
    </tr></thead><tbody>{''.join(rows)}</tbody></table></div>
    <p class="muted">网格变化取最后两级结果。数值验证通过后仍需检查工程限值，温升估算仍需实板复核。</p>
    <ul>{''.join(notes)}</ul>"""


def _topology_section(result: HealingRunResult) -> str:
    delta = getattr(result, "topology", {})
    if not delta:
        return ""
    rows = []
    def row(net: str, outcome: str, details: str) -> None:
        rows.append("<tr>" + "".join(f"<td>{html.escape(value)}</td>" for value in (net, outcome, details)) + "</tr>")

    for change in delta["changes"]:
        row(change["net"], "连通分量数", f'{change["before"]} → {change["after"]}')
    for join in delta["joined"]:
        row(join["net"], "新增连接", " · ".join(join["anchors"]))
    for layer, a, b in delta["resolved_shorts"]:
        row(f"L{layer}", "原异网接触已消除", f"{a} · {b}")
    checks = [("交付工程", delta)]
    checks.extend((f"第 {step.round_index} 轮已回滚", step.reasoning_trace.get("topology", {}))
                  for step in result.timeline if step.status == "ROLLED_BACK")
    checks.append(("官方保存后未采纳", (result.cli_after or {}).get("rejected_topology", {})))
    for label, check in checks:
        for layer, a, b in check.get("new_shorts", []):
            row(f"L{layer}", f"{label} · 新增异网接触", f"{a} · {b}")
        for loss in check.get("lost", []):
            row(loss["net"], f"{label} · 连接丢失", " · ".join(loss["separated"] + loss["missing"]))
        for unknown in sorted(set(check.get("unverified_after", [])) - set(check.get("unverified_before", []))):
            row(unknown, label, "新增未验证铜几何")
    gaps = ""
    if delta["unverified_after"]:
        details = "".join(f"<li>{html.escape(note)}</li>" for note in delta["unverified_after"])
        gaps = f'<details><summary>未验证铜几何 · {len(delta["unverified_after"])} 项</summary><ul>{details}</ul></details>'
    verdict = "已建模的原有连接均保留" if delta["preserved"] else "拓扑检查未通过"
    body = "".join(rows) or '<tr><td colspan="3">原有连通关系与分量数均未改变</td></tr>'
    return f"""
    <h2>原板与交付板的拓扑差异</h2>
    <p><strong>{verdict}</strong> · {delta['nets_checked']} 个网络 · {delta['anchors_checked']} 个原始接点
      · 连通分量 {delta['components_before']} → {delta['components_after']}</p>
    <table><thead><tr><th>网络</th><th>检查结果</th><th>接点或变化</th></tr></thead><tbody>{body}</tbody></table>
    {gaps}"""


def generate_html_report(result: HealingRunResult, output_path: str | Path) -> Path:
    bm = result.before.summary_metrics()
    am = result.after.summary_metrics()

    before_connected = result.before.ir_drop.connectivity_verified
    after_connected = result.after.ir_drop.connectivity_verified
    drop_before = f"{bm['max_drop_mv']:.1f} mV" if before_connected else "未验证"
    drop_after = f"{am['max_drop_mv']:.1f} mV" if after_connected else "未验证"
    temp_before = f"+{bm['max_temp_rise_c']:.1f} °C" if before_connected else "未验证"
    temp_after = f"+{am['max_temp_rise_c']:.1f} °C" if after_connected else "未验证"
    drop_delta = ""
    temp_delta = ""
    if before_connected and after_connected:
        if bm["max_drop_mv"] > 0:
            drop_delta = f"{(am['max_drop_mv'] - bm['max_drop_mv']) / bm['max_drop_mv'] * 100.0:+.1f}%"
        temp_delta = f"{am['max_temp_rise_c'] - bm['max_temp_rise_c']:+.1f} °C"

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

    pour_verification = ""
    if result.after.pour_fdm is not None:
        final_pour = result.after.pour_fdm
        if final_pour.findings:
            issues = "".join(f"<li>{html.escape(finding.title)}</li>" for finding in final_pour.findings)
            status = "超出阈值" if final_pour.verified else "未验证"
            pour_verification = f"""
  <h2>交付文件覆铜电热检查</h2>
  <p class="sub">{status}</p>
  <ul>{issues}</ul>
"""

    onion_panel = ""
    if result.source_project_dir and Path(result.source_project_dir).exists() and Path(result.sandbox_dir).exists():
        try:
            before_path = Path(result.source_project_dir)
            after_path = Path(result.sandbox_dir)
            if result.epcb2_path:
                after_path = Path(result.epcb2_path)
                before_path /= after_path.relative_to(result.sandbox_dir)
            od = build_onion_skin_diff(
                parse_epcb2(before_path, pcb_uuid=result.pcb_uuid or None),
                parse_epcb2(after_path, pcb_uuid=result.pcb_uuid or None),
            )
            tab_buttons += '<button class="tab-btn" id="btnOnion" onclick="switchView(\'onion\')">🔬 洋葱皮微创差异与局部放大</button>'
            onion_panel = f"""
  <div id="viewOnion" style="display:none;">
    <div style="border:1px solid var(--border);border-radius:12px;overflow:hidden;margin-bottom:12px;">{od.full_board_svg}</div>
    {f'<div style="border:1px solid var(--border);border-radius:12px;overflow:hidden;">{od.microscope_zoom_svg}</div>' if od.microscope_zoom_svg else ''}
  </div>
"""
        except Exception:
            pass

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

    official_drc, file_integrity = summarize_delivery_verification(result)
    repair_label = {
        "HEALED": "已达标",
        "PARTIAL": "未达标或待验证",
        "REJECTED_INFEASIBLE": "无解并拒绝修改",
    }.get(getattr(result, "physical_status", "") or result.status, "未记录")
    cli_drc_label = {
        "passed": "已通过",
        "failed": "检查未通过",
        "unverified": "未验证",
        "not_requested": "未请求",
    }[official_drc["status"]]
    file_integrity_label = {
        "matched": "哈希已匹配",
        "mismatch": "哈希不匹配",
        "unverified": "未验证",
    }[file_integrity["status"]]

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
    <div class="kpi"><div class="lbl">修复达标</div><div class="val">{repair_label}</div><div class="delta">本地物理检查</div></div>
    <div class="kpi"><div class="lbl">官方 DRC</div><div class="val">{cli_drc_label}</div><div class="delta">保存并重新打开后的验证</div></div>
    <div class="kpi"><div class="lbl">文件完整性</div><div class="val">{file_integrity_label}</div><div class="delta">磁盘上的 PCB 与本次记录的 SHA-256 对比</div></div>
    <div class="kpi"><div class="lbl">最大直流压降 (IR-Drop)</div><div class="val">{drop_before} → {drop_after}</div><div class="delta">{drop_delta}</div></div>
    <div class="kpi"><div class="lbl">峰值估算温升</div><div class="val">{temp_before} → {temp_after}</div><div class="delta">{temp_delta}</div></div>
    <div class="kpi"><div class="lbl">受控阻抗最大偏差</div><div class="val">{bm['impedance_max_err_pct']:.1f}% → {am['impedance_max_err_pct']:.1f}%</div><div class="delta">违例: {int(bm['impedance_violations'])} → {int(am['impedance_violations'])}</div></div>
    <div class="kpi"><div class="lbl">嘉立创工艺 DFM 违例</div><div class="val">{int(bm['dfm_violations'])} → {int(am['dfm_violations'])}</div><div class="delta">异网碰撞: {int(am['clearance_violations'])}</div></div>
    <div class="kpi"><div class="lbl">机械约束锁最大位移</div><div class="val">{result.lock_displacement_mm:.4f} mm</div><div class="delta">要求严格 = 0.00 mm</div></div>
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
  {pour_verification}
  {onion_panel}
  {cli_render_panel}

  {_solver_section(result)}
  {_topology_section(result)}
  {_build_impedance_section(result)}
  {_build_em_pdn_crosstalk_section(result)}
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
    pcb_uuid            : {html.escape(result.pcb_uuid or '未记录')}<br/>
    epcb2_before_sha256 : {result.sha256_before}<br/>
    epcb2_after_sha256  : {result.sha256_after}<br/>
    verified_epcb2_sha256 : {html.escape(str(ca.get('verified_epcb2_sha256') or '未完成官方复验'))}<br/>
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
    for (const [k, vid, bid] of [['phys','viewPhys','btnPhys'],['pour','viewPour','btnPour'],['onion','viewOnion','btnOnion'],['cli','viewCli','btnCli']]) {{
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
