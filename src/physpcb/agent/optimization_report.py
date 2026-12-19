"""Static, offline comparison of the original PCB and search candidates."""
from __future__ import annotations

import html
import math


_STYLE = """
:root{font:100%/1.55 system-ui,"Microsoft YaHei",sans-serif;color:#172735;background:#fff}
body{max-width:76rem;margin:auto;padding:1.6rem;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
header{border-top:4px solid #11776c;padding-top:.8rem}
h1{font-size:1.55rem;margin:0}h2{font-size:1.12rem;margin:1.8rem 0 .3rem}
p{margin:.35rem 0 .7rem;color:#455969;font-size:.93rem}
.result{font-size:1.1rem;font-weight:700}
.table{overflow:auto;margin:.6rem 0}
table{border-collapse:collapse;width:100%;font-size:.9rem}
thead{background:#edf2f5;color:#294054}
th,td{padding:.52rem .7rem;border-bottom:1px solid #d7e0e5;text-align:right;white-space:nowrap}
th:first-child,td:first-child,.label{text-align:left}
.label{min-width:6rem;max-width:22rem;white-space:normal}
.chosen{background:#ecfaf4;box-shadow:inset 3px 0 #11776c}
.good{color:#066551}.warn{color:#a63c17}.front{color:#135994}
.muted{color:#5d6c79}b{font-weight:650}
dt{margin-top:.5rem;color:#455969}dd{margin:0;font: .87rem/1.6 monospace}
@media(max-width:40rem){body{padding:.8rem}h1{font-size:1.28rem}th,td{padding:.42rem .5rem}}
@media print{body{padding:0}table{font-size:8pt}.table{overflow:visible}
th,td{padding:.2rem;white-space:normal;overflow-wrap:anywhere}tr,dl{break-inside:avoid}h2{break-after:avoid}}
"""


_STRATEGY = {
    "original": "原始工程",
    "dfm_repair": "多工况 DFM 联合修复",
    "signal_repair": "阻抗、回流与 DFM 联合修复",
    "pair_route": "差分对协同重布线",
    "plane_repair": "平面与去耦联合修复",
    "decoupling": "去耦布局与装配",
    "widen_and_shunt": "单层加宽并异层分流",
    "widen_trace_in_corridor": "走廊内加宽",
    "add_parallel_layer_shunt": "异层并联分流",
    "push_shove_corridor": "局部推挤",
    "add_via_array": "增加过孔阵列",
    "add_return_stitching_via": "补充回流过孔",
    "bridge_pour_neck": "覆铜缩颈跨桥",
    "relocate_decoupling_cap": "去耦电容移位",
}


def _strategy(item):
    key = item.get("strategy")
    params = item.get("parameters") or {}
    output = [_text(_STRATEGY.get(key, key))]
    if key == "dfm_repair" and params.get("parent"):
        output.append(f'复用 {_text(params["parent"])} 的 {_text(_STRATEGY.get(params["operation"], params["operation"]))}')
    if item.get("dfm_repair"):
        fix = item["dfm_repair"]
        output.append(f'加宽 {len(fix["widened"])} 段，清除 {len(fix["removed_stubs"])} 段冗余折返，'
                      f'重布 {len(fix["rerouted"])} 段，调整 {len(fix["moved_labels"])} 处丝印')
    if pair := item.get("pair_route"):
        def skew(key):
            lengths = pair[key].values()
            return (max(lengths) - min(lengths)) * 0.0254
        output.append(f'{_text(pair["pair"])} 在第 {pair["layer"]} 层试算 {pair["tested"]} 组路径，'
                      f'全网走线长度差 {skew("before_mil"):.4f} → {skew("after_mil"):.4f} mm，'
                      f'最宽工况线间距 {pair["wide_gap_mil"]:.3f} mil')
        output.append(f'标称差分阻抗估算 {pair["before_ohm"]} → {pair["after_ohm"]} Ω。'
                      '全网估算不能保证每个局部截面达标。')
        if pair.get("fanout_trials"):
            move = pair.get("via_move")
            action = (f'{_text(move["net"])} 过孔移动 {move["distance_mil"]:.2f} mil'
                      if move else "保留原信号孔位")
            output.append(f'比较 {len(pair["fanout_trials"])} 种扇出方案，{action}。')
        for net, chain in pair.get("chain", {}).items():
            ends = [f'{_text(p["designator"])}.{_text(p["pin"])}' for p in chain["terminals"]]
            spans = " + ".join(f'L{s["layer"]} {s["length_mil"]:.2f}' for s in chain["spans"])
            output.append(f'{_text(net)} 从 {ends[0]} 到 {ends[1]}，各段长度为 {spans} mil。')
        if pair.get("chain"):
            output.append(f'重布 {len(pair["rerouted_terminals"])} 个焊盘引出段。')
        if pair.get("joint_trials"):
            output.append(f'选中引出方案比较了 {len(pair["joint_trials"])} 组交叉点绕行。')
        if gains := pair.get("joint_gain_pct_points"):
            gain = "、".join(f"{_text(n)} {v:+.2f}" for n, v in gains.items())
            output.append(f'相对邻线绕行前，补地后足宽可达覆盖率变化为 {gain} 个百分点。')
        for site in pair.get("return_transfers", []):
            gain = "、".join(f"{_text(n)} {v:+.2f}" for n, v in site["gain_pct_points"].items())
            output.append(f'第 {site["layer"]} 层在 {_text(site["xy_mil"])} mil 增设 {_text(site["ground"])} '
                          f'过孔，重铺前足宽可达投影变化为 {gain} 个百分点。')
        if bridge := pair.get("bridge"):
            output.append(f'{_text(bridge["signal"])} 新增双面地孔和 {bridge["length_mil"]:.2f} mil 连续参考地。')
        if shift := pair.get("link",{}).get("tuning",{}).get("spread"):
            output.append(f'{_text(shift["net"])} 横移 {shift["offset_mil"]:.2f} mil，'
                          f'调宽后平行区长 {shift["overlap_mil"]:.2f} mil。')
        for change in pair.get("section_refinements", []):
            output.append(f'线段 {_text(change["line"])} 调宽 {change["before_width_mil"]:g} → '
                          f'{change["after_width_mil"]:g} mil，相关截面最坏工况绝对偏差 '
                          f'{change["before_worst_error_ohm"]:.2f} → {change["after_worst_error_ohm"]:.2f} Ω。')
    operation = item.get("pair_route") or item.get("signal_tuning") or {}
    ribbons = [p for p in operation.get("ground_extensions", []) if "polygon_mil" in p]
    if ribbons:
        output.append(f'新增 {len(ribbons)} 条参考地铜带，新增接地孔 {sum("stitch" in p for p in ribbons)} 个，'
                      f'重铺前估算补铜 {sum(p["added_mm2"] for p in ribbons):.3f} mm²。')
        bridges = [p["pad_anchors"] for p in ribbons if p.get("pad_anchors")]
        if bridges:
            pins = "、".join(sorted({_text(label) for row in bridges for label in row.values()}))
            output.append(f'其中 {len(bridges)} 条铜带搭接地焊盘 {pins}。')
    for detour in [operation.get("reference_detour"), *operation.get("additional_detours", [])]:
        if not detour:
            continue
        if detour.get("same_layer"):
            output.append(f'同层 {_text(detour["net"])} 等长移线 {detour["offset_mil"]:.2f} mil，'
                          f'{_text(detour["signal"])} 线宽 {detour["before_width_mil"]:.2f} → '
                          f'{detour["after_width_mil"]:.2f} mil，局部最坏阻抗偏差 '
                          f'{detour["before_worst_error_ohm"]:.2f} → {detour["after_worst_error_ohm"]:.2f} Ω。')
            continue
        output.append(f'参考层第 {detour["layer"]} 层的 {_text(detour["net"])} 绕行增加 '
                      f'{detour["added_length_mil"]:.2f} mil，补地铜 {len(detour["patches"])} 处。')
    for result in item.get("signal_tuning", {}).get("results", []):
        output.append(f'{_text(result["net"])} 标称阻抗估算 {_number(result["before_ohm"])} → '
                      f'{_number(result["after_ohm"])} Ω，目标 {_number(result["target_ohm"])} Ω')
        if limit := result.get("pair_limit"):
            output.append(f'原路径最小中心距 {_number(limit["min_pitch_mil"])} mil，'
                          f'按线间距与正蚀刻偏差计算的统一线宽上限 {_number(limit["max_uniform_width_mil"])} mil')
    if item.get("return_stitching"):
        sites = item["return_stitching"]
        output.append(f'新增 {len(sites["placements"])} 个回流过孔，选址时 {sites["targets"]} 处风险中'
                      f'剩余 {len(sites["uncovered"])} 处')
    for change in params.get("changes", []):
        value = "停装" if change["dnp"] else f'{change["capacitance_f"]*1e9:g} nF'
        output.append(f'{_text(change["designator"])} {value}' + (" · 移位" if change.get("move") else ""))
    for k, label in (("target_width_mil", "目标线宽"), ("required_width_mil", "所需线宽"),
                     ("shunt_width_mil", "分流线宽")):
        if k in params:
            output.append(f"{label} {_number(params[k], 'g')} mil")
    for k, label in (("via_count", "孔数"), ("vias_per_end", "每端孔数"), ("count", "孔数"),
                     ("cap_id", "电容"), ("target_track_id", "走线"), ("pour_layer_id", "铜层")):
        if k in params:
            output.append(f"{label} {_text(params[k])}")
    return "<br>".join(output)


def _text(value) -> str:
    return html.escape(str(value)) if value is not None and value != "" else "未提供"


def _number(value, spec=".3f") -> str:
    if type(value) not in (float, int) or not math.isfinite(value):
        return "—"
    formatted = format(value, spec)
    return format(value, ".3g") if value and float(formatted) == 0 else formatted


def _table(headers, rows) -> str:
    head = "".join(f'<th scope="col">{label}</th>' for label in headers)
    body = "".join(rows) or f'<tr><td colspan="{len(headers)}">暂无可验证数据</td></tr>'
    return (f'<div class="table"><table><thead><tr>{head}</tr></thead>'
            f'<tbody>{body}</tbody></table></div>')


def _comparison(data) -> str:
    selected = data.get("selected")
    front = data.get("pareto") or []
    rows, corners, pours = [], [], []
    settings = list((data.get("settings") or {}).get("corners") or []) + data.get("sampling_draws", [])
    conditions = {c["name"]: c for c in settings}
    for item in data.get("candidates") or []:
        key = item.get("id")
        name = "原板" if key == "original" else _text(key)
        chosen = bool(key and key == selected)
        style = ' class="chosen"' if chosen else ""
        marks = []
        if chosen and data.get("status") != "UNVERIFIED":
            marks.append('<b class="good">选中</b>')
        if key in front:
            marks.append('<b class="front">Pareto 前沿</b>')
        if not item.get("eligible"):
            marks.append('<b class="warn">未入选</b>')
        if not marks:
            marks.append("可比较")
        reasons = "<br>".join(_text(reason) for reason in (item.get("reasons") or []))
        strategy = "原始工程" if key == "original" else _strategy(item)
        obj = item.get("objectives") or {}
        lock = item.get("lock_displacement_mm")
        displacement = _number(lock, ".4f")
        if displacement == "—":
            displacement = "未验证"
        elif lock != 0:
            displacement = f'<b class="warn">{displacement}</b>'
        rows.append(
            f'<tr{style}><th scope="row">{name}</th><td class="label">{"<br>".join(marks)}</td>'
            f'<td class="label">{strategy}<br><span class="muted">{reasons}</span></td>'
            f'<td>{_number(obj.get("drop_mv"))}</td><td>{_number(obj.get("temp_c"))}</td>'
            f'<td>{_number(obj.get("dfm"), "g")}</td><td>{_number(obj.get("edits"), "g")}</td>'
            f'<td>{_number(obj.get("pdn_mohm"))}</td><td>{displacement}</td></tr>'
        )
        for corner in item.get("corners") or []:
            verified = corner.get("verified") is True
            if not verified or corner.get("within_limits") is None:
                check = '<b class="warn">未验证</b>'
            elif corner["within_limits"]:
                check = '<b class="good">达标</b>'
            else:
                check = '<b class="warn">超限</b>'
            drop = _number(corner.get("drop_mv")) if verified else "—"
            rise = _number(corner.get("temp_c")) if verified else "—"
            condition = _text(corner.get("name"))
            c = conditions.get(corner.get("name"))
            if c:
                condition += (
                    f'<br><span class="muted">电流 ×{_number(c.get("current_scale"), "g")}，'
                    f'发热 ×{_number(c.get("heat_scale"), "g")}，铜厚 ×{_number(c.get("copper_scale"), "g")}，'
                    f'线宽偏差 {_number(c.get("width_delta_mil"), "g")} mil</span>'
                )
            corners.append(
                f'<tr{style}><th scope="row">{name}</th><td class="label">{condition}</td>'
                f'<td>{drop}</td><td>{rise}</td><td>{_number(corner.get("dfm"), "g")}</td><td>{check}</td></tr>'
            )
            if "pour_drop_mv" in corner:
                metrics = ("pour_drop_mv", "pour_temp_c", "peak_j_a_mm2")
                values = "".join(f'<td>{_number(corner.get(k)) if verified else "—"}</td>' for k in metrics)
                codes = "<br>".join(_text(code) for code in corner.get("pour_findings") or [])
                pours.append(f'<tr{style}><th scope="row">{name}</th><td class="label">{_text(corner.get("name"))}</td>'
                             f'{values}<td class="label">{codes or "—"}</td></tr>')
    limits = data.get("limits") or {}
    return (
        "<h2>候选对比</h2><p>压降、温升和 DFM 取各工况最差值。Pareto 前沿包含未被其他可行方案全面超越的候选。锁区位移要求为 0.0000 mm。</p>"
        + _table(["方案", "筛选", "策略与原因", "压降 mV", "温升 °C", "DFM 项", "改动数", "PDN mΩ", "锁区位移 mm"], rows)
        + "<h2>工况与制造公差</h2>"
        + f'<p>压降上限 {_number(limits.get("max_drop_mv"), "g")} mV，'
        + f'温升上限 {_number(limits.get("max_temp_rise_c"), "g")} °C。</p>'
        + _table(["方案", "工况", "压降 mV", "温升 °C", "DFM 项", "电热限值"], corners)
        + ("<h2>覆铜工况复验</h2>" + _table(
            ["方案", "工况", "压降 mV", "温升 °C", "峰值电流密度 A/mm²", "违规项"], pours,
        ) if pours else "")
    )


def _pdn(pdn) -> str:
    if not pdn.get("verified"):
        verdict = "未验证"
    elif not pdn.get("changed"):
        verdict = "未检测到改版差异"
    else:
        verdict = "峰值降低" if pdn.get("improved") else "未确认改善"
    return (
        "<h2>PDN 改版复验</h2>"
        + f'<p>最差工况目标 {_number(pdn.get("worst_target_mohm", pdn.get("target_mohm")))} mΩ · '
        + ('未验证' if not pdn.get('verified') else '阻抗达标' if pdn.get('meets_target') else '阻抗超标')
        + f' · {_text(pdn.get("frequency_points"))} 个频点 · '
        + ('频扫收敛' if pdn.get('frequency_converged') else '频扫未验证') + '</p>'
        + _table(["原板峰值 mΩ", "选中方案峰值 mΩ", "复验结果", "说明"], [
            f'<tr><td>{_number(pdn.get("before_peak_mohm"))}</td>'
            f'<td>{_number(pdn.get("after_peak_mohm"))}</td><td>{verdict}</td>'
            f'<td class="label">{_text(pdn.get("reason"))}</td></tr>'
        ])
        + _pdn_details(pdn.get("after") or {})
        + (_table(["工况","最差端口","频率 Hz","阻抗 mΩ","目标 mΩ","阻抗比","加密"],
            [f'<tr><td>{_text(c["name"])}</td><td>{_text(c.get("worst_port"))}</td>'
             f'<td>{_number(c.get("worst_frequency_hz"),".5g")}</td><td>{_number(c.get("worst_mohm"))}</td>'
             f'<td>{_number(c.get("worst_target_mohm"))}</td><td>{_number(c.get("worst_ratio"))}</td>'
             f'<td>{"是" if c.get("refined") else "否"}</td></tr>' for c in pdn["corners"]])
           if pdn.get("corners") else "")
    )


def _pdn_details(record):
    em = record.get("electromagnetics")
    if not em:
        return "<p>阻抗来自模型计算。模型未包含互感、频变导体损耗及厂家实测器件参数。</p>"
    materials = record.get("capacitor_models", {})
    return (f'<p>互感对 {_text(em.get("mutual_pair_count"))}，最大互感 '
            f'{_number(em.get("peak_mutual_h", 0)*1e9)} nH，介质损耗角正切 {_number(em.get("loss_tangent"))}。'
            f'缺少完整偏压或温度曲线的去耦器件 {sum(bool(m["uncharacterized"]) for m in materials.values())} 个。</p>')


def _path_section(path):
    if not path:
        return ""
    if not path["verified"]:
        return '<p class="warn">地铜几何不完整，无法核实回流通道。</p>'
    reach = path["reachable"]
    rows = [f'<tr><td>{_text(n)}</td><td>{path["connected"]["reference_pct"][n]:.2f}%</td>'
            f'<td>{pct:.2f}%</td></tr>' for n, pct in reach["reference_pct"].items()]
    lands = []
    for p in path["pads"]:
        hops = p["min_transfers"]
        state = "未找到足宽通道" if hops is None else (f"换层 {hops} 次" if hops else "同层")
        lands.append(f'<tr><td>{_text(p["net"])}</td><td>{_text(p["pin"])} · {_text(p["pad"])}</td>'
                     f'<td>{p["projected_mil"]:.2f}</td><td>{state}</td></tr>')
    vias = [f'<tr><td>{_text(t["net"])}</td><td>{_text(t["signal_mil"])}</td>'
            f'<td>{_text(t["return_mil"])}</td><td>{_number(t["distance_mil"], ".2f")}</td></tr>'
            for t in path["transitions"]]
    return (f'<h3>地焊盘与跨层回流</h3><p>按 {path["width_mil"]:g} mil 走廊复查连通的地铜、焊盘、地线和孔环，'
            f'扣除钻孔后，足宽可达区域的最长投影缺口为 {reach["max_reference_gap_mil"]:.2f} mil。'
            '仅作标称几何诊断，孔距为中心直线距离。此项不替代参考面和分段阻抗检查。</p>'
            + _table(["信号", "连通地铜投影", "足宽可达投影"], rows)
            + _table(["信号", "缺口下的地焊盘", "相交 mil", "到主地"], lands)
            + _table(["信号", "信号孔位置 mil", "最近可用地孔 mil", "孔距 mil"], vias))


def _link_section(link):
    if not link:
        return ""
    trace = link["trace"]
    legs = "，".join(_text(" → ".join([p["source"],*p["series"],p["downstream_net"]])) for p in trace["legs"])
    branches = "、".join(f'{_text(t["pin"])} {t["length_mil"]:.2f} mil' for t in trace["branches"])
    rows = []
    for p in trace["paths"]:
        values = (" / ".join(p["pins"]), " / ".join(f"{v:.2f}" for v in p["planar_mil"]),
                  f'{p["skew_mil"]:.6f}', " / ".join(map(str,p["via_counts"])),
                  " / ".join(f"{v:.2f}" for v in p["unpaired_mil"]))
        rows.append("<tr>"+"".join(f"<td>{_text(v)}</td>" for v in values)+"</tr>")
    ends = _table(["终点","平面长度 mil","长度差 mil","过孔数","无可估平行投影 mil"], rows)
    if match := link.get("matching"):
        limits = match["limits"]
        ends += (f'<p>两组主路径的长度差上限为 {limits["max_skew_mil"]:g} mil。'
                 f'最长足宽参考地缺口 {match["max_reference_gap_mil"]:.2f} mil，'
                 f'上限 {limits["max_reference_gap_mil"]:g} mil。'
                 f'两组共用且估值达标的单段连续横向覆盖最长 {match["supported_in_band_mil"]:.2f} mil，'
                 f'下限 {limits["min_supported_in_band_mil"]:g} mil。平面等长与孔数相同无法证明传播时延相同。</p>')
    if delay := link.get("delay"):
        values = []
        for p in delay["paths"]:
            cells = [" / ".join(p["pins"])]
            cells += [" / ".join(f"{x:.3f}" for x in p[k]) for k in ("planar_ps", "via_ps", "total_ps")]
            cells.append(f'{p["signed_skew_ps"]:+.4f}')
            values.append("<tr>"+"".join(f"<td>{_text(v)}</td>" for v in cells)+"</tr>")
        ends += (f'<h3>标称传播时延估算</h3><p>两种方向最大时差 {delay["max_skew_ps"]:.4f} ps，'
                 f'限值 {delay["limit_ps"]:g} ps。单孔穿板 {delay["barrel_ps"]:.3f} ps，'
                 f'附加寄生时延 {delay["via_excess_ps"]:.3f} ps。</p>'
                 + _table(["终点", "平面 ps", "过孔 ps", "合计 ps", "前者减后者 ps"], values)
                 + '<p class="warn">按理想参考面上的独立微带线估算。缺地、耦合、器件和支路反射未建模，'
                   '需通过三维场解或实测确认电气时序。</p>')
    c = link["corridor"]
    support = _table(["电阻后网络（含支路）","足宽覆盖率","最长连续覆盖 mil","最长缺口 mil"], [
        f'<tr><td>{_text(n)}</td><td>{v:.2f}%</td><td>{c["longest_run_mil"][n]:.2f}</td>'
        f'<td>{c["longest_gap_mil"][n]:.2f}</td></tr>' for n,v in c["supported_pct"].items()])
    rows = []
    for p in link["upstream_sections"]+link["sections"]:
        label = "器件前" if p["stage"]=="upstream" else "器件后"
        ok = p["within_target"] and p["supported_mil"] >= p["overlap_mil"]
        rows.append(f'<tr class="{"good" if ok else "warn"}"><td>{label}</td><td>{p["layer"]}</td>'
                    f'<td>{p["width_mil"]:g} / {p["mate_width_mil"]:g}</td><td>{p["gap_mil"]:.2f}</td>'
                    f'<td>{p["overlap_mil"]:.2f}</td><td>{p["supported_mil"]:.2f}</td>'
                    f'<td>{_number(p["estimated_ohm"])}</td></tr>')
    fields = _table(["位置","层","线宽 mil","净距 mil","平行投影 mil","足宽横向覆盖 mil","标称估算 Ω"],rows)
    return (f'<section><h2>跨串联器件的差分链路</h2><p>{legs}。长度不含器件内部与过孔孔壁。</p>'
            + (f'<p>独立支路为 {branches}，未计入主路径。</p>' if branches else "")
            + ends + support + f'<p class="warn">下表统一采用理想参考面的二维电容矩阵估算，'
            f'地铜沿两侧各保留 {link["width_mil"]/2:g} mil 后检查横向覆盖。短投影、远距离投影和缺地段需复查。'
            '未计算非平行段、器件和换层的三维阻抗，不能据此认定全程达标。</p>'+fields+'</section>')


def _pair_section(data):
    review = data.get("pair_review")
    if not review:
        return ""
    sections = "".join(
        f'<tr class="{"good" if s["within_target"] else "warn"}"><td>{s["layer"]}</td><td>{s["width_mil"]} / {s["mate_width_mil"]}</td><td>{s["gap_mil"]}</td>'
        f'<td>{s["overlap_mil"]}</td><td>{s["supported_mil"]}</td><td>{s["estimated_ohm"]:.2f}</td>'
        f'<td>{"二维场解" if s.get("method") == "matrix_fvm" else "等宽公式"}</td></tr>'
        for s in review["parallel_sections"])
    ref = review["reference"]
    required = ("逐工况执行差分对约束。" if review["constraints_required"] else
                "逐工况检查链路长度差、换层、参考地和共用截面，未要求全程阻抗达标。"
                if review.get("link", {}).get("matching") else "分段结果仅供复查，未配置差分对约束。")
    unknown = [f'<tr><td>{_text(" / ".join(s["lines"]))}</td><td>{s["layer"]}</td>'
               f'<td>{s["width_mil"]} / {s["mate_width_mil"]}</td><td>{s["overlap_mil"]}</td></tr>'
               for s in review["unmodelled_sections"]]
    missing = ("<details><summary>无法估算的平行区</summary>" +
               _table(["线段", "层", "两侧线宽 mil", "重叠长度 mil"], unknown) + "</details>") if unknown else ""
    segments = "".join(
        f'<tr><td>{_text(s["net"])}</td><td>{_text(s["line"])}</td><td>{s["layer"]}</td>'
        f'<td>{s["width_mil"]}</td><td>{s["length_mil"]}</td><td>{_text(s["reference_net"] or "—")}</td>'
        f'<td>{s["ground_overlap_pct"]:.1f}%</td></tr>' for s in review["segments"])
    coverage = "、".join(f'{v:g}%' for v in review["trunk_reference_pct"]) or "未知"
    corridor = ""
    if c := review.get("corridor"):
        rows = [f'<tr><td>{_text(n)}</td><td>{pct:.2f}%</td><td>{c["longest_run_mil"][n]:.2f}</td>'
                f'<td>{c["longest_gap_mil"][n]:.2f}</td></tr>' for n, pct in c["supported_pct"].items()]
        corridor = (f'<p>按中心线两侧合计 {c["width_mil"]:g} mil 宽度复查对面主地铜，换层处分开计长。</p>'
                    + _table(["网络", "足宽覆盖率", "最长连续覆盖 mil", "最长缺口 mil"], rows))
    return f"""<section><h2>差分对逐段复查 · {_text(review["pair"])}</h2>
<p class="warn"><b>全程阻抗尚未验证。</b> {review["out_of_target_sections"]} 个平行区估算超出 ±{review["section_tolerance_pct"]:g}%，
另有 {len(unknown)} 个平行区无法估算。{required}</p>
<p>参考地 {_text(ref["reference_net"])}，两线中较低的全长覆盖率为 {ref["min_reference_pct"]:.2f}%，
最长连续缺口为 {ref["max_reference_gap_mil"]:.3f} mil。主干线段在对面主地铜的投影覆盖率为 {coverage}。覆盖不完整时，下表的理想参考面假设不成立。</p>
{corridor}{_path_section(review.get("return_path"))}<p>最终文件走线长度差 {review["skew_mm"]:.6f} mm，标称最小线间距 {review["min_gap_mil"]} mil。
下表采用理想微带截面，不等宽平行段以二维电容矩阵估算。连续覆盖长度按两条中心线之间整条横截面都有主地铜的区间累加。短段、变宽、过孔和弯角仍需三维求解或测量。</p>
<div class="table"><table><thead><tr><th>层</th><th>宽度 mil</th><th>线间距 mil</th>
<th>平行长度 mil</th><th>完整覆盖长度 mil</th><th>标称估算 Ω</th><th>方法</th></tr></thead><tbody>{sections}</tbody></table></div>{missing}
<details><summary>逐段查看对面主地铜在走线中心线下的覆盖率</summary>
<p>按连通地铜与线段的投影交集计算。覆盖率仅反映几何重合，实际回流还受缝合孔和绕行路径影响。</p>
<div class="table"><table><thead><tr><th>网络</th><th>线段</th><th>层</th><th>宽度 mil</th>
<th>长度 mil</th><th>对面地网</th><th>覆盖率</th></tr></thead><tbody>{segments}</tbody></table></div></details></section>
{_link_section(review.get("link"))}"""


def _delivery_section(data):
    delivery = data.get("delivery")
    if not delivery:
        return ""
    labels = dict(analysis="求解", electrical="电热", elements="元件载流与温升",
                  dfm="DFM", impedance="受控阻抗", return_path="回流路径", topology="拓扑", pdn="PDN",
                  pair_constraints="差分对参考地与分段阻抗", design_limits="设计裕量与改版预算")
    passed = delivery["offline_passed"]
    details = " · ".join(labels.get(key, _text(key)) + ("通过" if value else "未通过" if value is False else "未要求")
                         for key, value in delivery["checks"].items())
    rows, ret_rows = [], []
    for corner in data.get("verified_corners") or []:
        for item in corner.get("element_violations") or []:
            rows.append(f'<tr><td>{_text(corner["name"])}</td><td>{_text(item["element_id"])}</td>'
                        f'<td>{_text(item["layer_id"])}</td><td>{_text(item["field"])}</td>'
                        f'<td>{_number(item["value"])}</td><td>{_number(item["limit"])}</td></tr>')
        for item in corner.get("return_violations") or []:
            targets = ", ".join(str(t) for t in (item.get("target_ids") or []))
            ret_rows.append(
                f'<tr><td>{_text(corner["name"])}</td><td>{_text(item.get("code"))}</td>'
                f'<td>{_text(item.get("net_name"))}</td><td>{_text(targets or "—")}</td>'
                f'<td class="label">{_text(item.get("title"))}</td></tr>'
            )
    rounds = data.get("search_rounds") or []
    return (
        f'<h2 class="{"good" if passed else "warn"}">离线交付检查{"通过" if passed else "未通过"}</h2>'
        f'<p>{details}</p><p>{len(rounds)} 轮搜索，试修 {sum(r["attempted"] for r in rounds)} 个方案，'
        f'求解 {sum(r["solved"] for r in rounds)} 个独立候选。</p>'
        + ("<p>IPC 载流筛查使用经验等效温升，稳态温升由电热网络求解。</p>"
           + _table(["工况", "元件", "铜层", "指标", "计算值", "上限"], rows) if rows else "")
        + ("<p>以下必检回流违规会同步拦截选优、拒修判定与最终放行。</p>"
           + _table(["工况", "违规类型", "网络", "目标", "说明"], ret_rows) if ret_rows else "")
        + _pair_gates(data)
        + _design_limits(data)
    )


def _design_limits(data):
    limits = data.get("design_limits")
    if not limits:
        return ""
    labels = dict(drop_headroom_pct="压降裕量", thermal_headroom_pct="温升裕量",
                  pdn_headroom_pct="PDN 阻抗裕量", max_changed_copper_mm2="改铜面积",
                  max_via_changes="过孔变化数")
    rows = [
        f'<tr><td>{_text(labels.get(key, key))}</td>'
        f'<td>{_text(check.get("worst_corner") or "—")}</td>'
        f'<td>{_number(check["actual"])}</td><td>{_number(check["limit"])}</td>'
        f'<td>{_text(check["unit"])}</td>'
        f'<td>{"通过" if check["passed"] else "未通过" if check["verified"] else "未验证"}</td></tr>'
        for key, check in limits["checks"].items()
    ]
    return "<h3>最终方案的设计约束</h3>" + _table(
        ["条件", "最差工况", "计算值", "有效上限", "单位", "判定"], rows)


def _exploration(data):
    summary = data.get("exploration")
    if not summary:
        return ""
    methods = {"hybrid": "受约束贝叶斯优化 + NSGA-II", "bayesian": "受约束贝叶斯优化",
               "nsga2": "NSGA-II"}
    stage = dict(edit="操作", coarse="粗筛", adaptive="标称复算", full="全工况")
    failures = dict(locked="锁区", topology="拓扑", overload="过载", new_violation="新增违规",
                    pdn="电源完整性", return_path="回流路径", regression="性能下降",
                    solver="求解失败", operator="操作失败",
                    electrothermal="电热超限", rules="设计规则", design_limits="设计裕量与改版预算")
    text = " · ".join(f"{_text(failures.get(k,k))} {_text(v)}" for k,v in summary["failures"].items())
    rows = []
    for row in data["candidates"]:
        prediction = row.get("surrogate")
        if not prediction:
            continue
        adaptive = row.get("adaptive", {})
        objective = adaptive.get("objectives") or {}
        rows.append(f'<tr><th scope="row">{_text(row["id"])}</th>'
                    f'<td>{stage[row["fidelity"]]}</td><td>{_number(row["coarse"].get("drop_mv"))}</td>'
                    f'<td>{_number(objective.get("drop_mv"))}</td><td>{_number(objective.get("temp_c"))}</td>'
                    f'<td>{_number(prediction["expected_improvement"])}</td>'
                    f'<td>{_number(100*prediction["failure_probability"],".1f")}%</td>'
                    f'<td>{_number(prediction["constrained_ei"])}</td>'
                    f'<td>{_number(adaptive.get("rank"),"g")}</td></tr>')
    return (f'<h2>多保真度搜索</h2><p>{_text(methods[summary["method"]])} · 种子 {summary["seed"]} · '
            f'相似策略 {len(summary["retrieved"])} · 跳过锁区冲突 {summary["skipped_locked"]} 次</p>'
            f'<p>试修 {summary["attempted"]} → 等温粗筛 {summary["coarse"]} → 标称电热复算 '
            f'{summary["adaptive"]} → 独立全工况复验 {summary["full"]}。仅全工况结果参与最终排名。</p>'
            f'<p>失败记录按每个候选的首要原因统计。{text or "本轮无失败记录"}。</p>'
            '<p>代理模型以归一化目标计算预期改善量。风险来自邻近试验，初始先验为 50%，仅用于安排搜索顺序。</p>'
            + _table(["方案", "阶段", "等温 mV", "标称 mV", "标称 °C", "预期改善量",
                      "失败风险", "约束后改善量", "标称分层"], rows))


_OFFICIAL_FAILURES = {
    "tool_unavailable": "工具不可用（立即停止放行）",
    "uuid_mismatch": "PCB UUID 不符（立即停止放行）",
    "integrity_error": "文件完整性异常（立即停止放行）",
    "drc_incomplete": "官方 DRC 未完整执行（立即停止放行）",
    "reopen_inconsistent": "保存重开结果不一致（立即停止放行）",
    "post_save_physics_failed": "保存后全工况复算未通过（立即停止放行）",
    "candidate_drc_failed": "候选自身官方 DRC 未通过",
    "no_compliant_candidate": "无满足全部必检项的候选方案",
}


def _signoff(data):
    proof = data.get("official", {})
    if not proof.get("requested"):
        return "<p>未请求官方 DRC，结果仅供离线比较。</p>"
    signed = bool((data.get("delivery") or {}).get("signed_off"))
    label = "通过" if signed else "未通过"
    extra = ""
    if proof.get("fallback_used") and signed:
        extra = (
            f'<p class="good">首选 {_text(proof.get("primary_candidate"))} 因候选自身官方 DRC 未通过，'
            f'按预算复验离线达标备选 {_text(proof.get("delivered_candidate"))} 并通过签核，'
            f'当前报告与工程快照已绑定实际交付方案 {_text(proof.get("delivered_candidate"))}。</p>'
        )
    elif proof.get("failure_kind"):
        kind_text = _OFFICIAL_FAILURES.get(proof["failure_kind"], _text(proof["failure_kind"]))
        extra = f'<p class="warn">判定分类：{_text(kind_text)}</p>'
    return (f'<p>官方保存复验{label} · 重铺后错误数 {_number(proof.get("rebuild",{}).get("total_drc_errors"),"g")}'
            f' · 重开后错误数 {_number(proof.get("reopen",{}).get("total_drc_errors"),"g")}'
            f' · 已复算 {len(proof.get("verified_corners", []))} 个工况</p>'
            + extra
            + (f'<p class="warn">{_text(proof["reason"])}</p>' if proof.get("reason") else ""))


def _official_attempts_section(data):
    proof = data.get("official") or {}
    attempts = proof.get("attempts") or []
    if not attempts:
        return ""
    rows = []
    for item in attempts:
        role = "首选" if item.get("role") == "primary" else "备选"
        passed = item.get("status") == "passed"
        verdict = '<b class="good">通过</b>' if passed else '<b class="warn">未通过</b>'
        stable = "稳定" if item.get("files_stable") is True else "异常" if item.get("files_stable") is False else "—"
        sha = item.get("verified_epcb2_sha256") or item.get("saved_sha256") or item.get("original_candidate_sha256")
        sha_short = _text(sha[:16] + "…") if isinstance(sha, str) and len(sha) > 16 else _text(sha)
        kind = _OFFICIAL_FAILURES.get(item.get("failure_kind"), item.get("failure_kind")) if item.get("failure_kind") else ""
        note = " · ".join(part for part in (kind, item.get("reason")) if part)
        style = ' class="chosen"' if passed and item.get("candidate") == proof.get("delivered_candidate") else ""
        rows.append(
            f'<tr{style}><th scope="row">第 {_number(item.get("attempt"), "g")} 次（{role}）</th>'
            f'<td>{_text(item.get("candidate"))}</td>'
            f'<td class="label">{_text(_STRATEGY.get(item.get("strategy"), item.get("strategy")))}</td>'
            f'<td>{verdict}</td>'
            f'<td>{_number((item.get("rebuild") or {}).get("total_drc_errors"), "g")}</td>'
            f'<td>{_number((item.get("reopen") or {}).get("total_drc_errors"), "g")}</td>'
            f'<td>{stable}</td>'
            f'<td>{sha_short}</td>'
            f'<td class="label">{_text(note) if note else "—"}</td></tr>'
        )
    budget = proof.get("budget")
    summary = f"本次官方复验共执行 {len(attempts)} 次"
    if budget:
        summary += f"（预算上限 {budget} 次）"
    if proof.get("stopped_early"):
        summary += "，因工具/身份/文件完整性异常立即停止放行"
    return (
        "<h2>官方复验记录</h2>"
        f"<p>{summary}。仅在候选自身官方 DRC 未通过时按预算复验下一个已离线达标的备选。</p>"
        + _table(["轮次", "方案", "策略", "结论", "重铺错误", "重开错误", "文件稳定", "核验指纹", "说明"], rows)
    )


def _sampling(data):
    stats = data.get("uncertainty") or {}
    if not stats:
        return ""
    intro = (f'<h2>制造公差抽样</h2><p>{_text(stats["method"])} · 有效 {stats["valid"]}/{stats["requested"]}'
             f' · 通过 {stats["passed"]} · 随机种子 {stats["seed"]}</p>')
    if not stats["complete"]:
        return intro + '<p class="warn">样本存在未验证结果，未发布分位数。</p>'
    if stats["tail_resolution_limited"]:
        intro += '<p class="warn">样本少于 100，P99 仅作描述。</p>'
    return intro + _table(["指标","均值","标准差","P95","P99","最大值"], [
        f'<tr><td>{name}</td>' + ''.join(f'<td>{_number(stats[k][v])}</td>'
            for v in ("mean","std","p95","p99","maximum")) + '</tr>'
        for k,name in (("drop_mv","压降 mV"),("temp_c","温升 °C"),("pdn_ratio","阻抗比")) if k in stats])


def _sensitivity(adjoint) -> str:
    heading = "<h2>原板伴随灵敏度</h2>"
    if not adjoint.get("verified"):
        return heading + f'<p class="warn">未验证。{_text(adjoint.get("reason"))}</p>'
    rows = [
        f'<tr><th scope="row">{_text(t.get("element_id"))}</th><td>{_text(t.get("layer_id"))}</td>'
        f'<td>{_number(t.get("width_mil"))}</td><td>{_number(t.get("d_drop_mv_per_mil"), ".6g")}</td></tr>'
        for t in adjoint.get("tracks") or []
    ]
    vias = [
        f'<tr><th scope="row">{_text(v.get("element_id"))}</th>'
        f'<td>{_text(v.get("layer_id"))} → {_text(v.get("to_layer_id"))}</td>'
        f'<td>{_number(v.get("r_ohm"), ".6g")}</td><td>{_number(v.get("d_drop_mv_per_ohm"), ".6g")}</td></tr>'
        for v in adjoint.get("via_segments") or []
    ]
    return (
        heading
        + "<p>固定温度、拓扑、接触和网格，估计最坏负载压降的一阶变化。线宽导数越负，局部加宽预计收益越大。改版后需重新求解。</p>"
        + f'<p>伴随残差 {_number(adjoint.get("adjoint_residual"), ".2e")}，'
        + f'互易性相对误差 {_number(adjoint.get("reciprocity_relative"), ".2e")}。</p>'
        + _table(["走线 ID", "铜层", "线宽 mil", "压降对线宽的导数 mV/mil"], rows)
        + (_table(["孔壁 ID", "起止层", "分段电阻 Ω", "压降对电阻的导数 mV/Ω"], vias) if vias else "")
    )


def _autonomous(data):
    decision = data.get("decision")
    if not decision:
        return ""
    agent = data.get("exploration", {}).get("agent", {})
    rows = []
    for row in data["candidates"]:
        if not row.get("disturbance") or row.get("fidelity") != "full":
            continue
        d = row["disturbance"]
        rows.append(f'<tr><th>{_text(row["id"])}</th><td>{"通过" if row["id"] in decision["feasible"] else "未通过"}</td>'
                    + "".join(f"<td>{_number(d[k])}</td>" for k in ("retained_pct", "added_copper_mm2",
                       "removed_copper_mm2","via_changes","moved_components","displacement_mm","assembly_changes","cost"))
                    + "</tr>")
    final = decision["delivered_disturbance"]
    events = ["<tr>" + "".join(f"<td>{_text(event.get(k))}</td>" for k in
              ("phase","candidate","status","reason")) + "</tr>" for event in agent.get("events", [])]
    return (
        f'<h2>最小扰动精修 · {_text(decision["outcome"])}</h2><p>{_text(decision["reason"])}</p>'
        + "".join(f"<p>{_text(item)}</p>" for item in decision["advice"])
        + f'<p>最终文件保留原铜 {_number(final["retained_pct"], ".6f")}% ，'
          f'新增 {_number(final["added_copper_mm2"])} mm²，移除 {_number(final["removed_copper_mm2"])} mm²。</p>'
        + _table(["搜索方案","离线必检","原铜保留 %","增铜 mm²","移铜 mm²","孔变动","移动器件",
                  "位移 mm","装配变化","代价"], rows)
        + "<p>铜按层和网络求并集。工程偏好代价 = 新增面积 + 2 × 移除面积 + 过孔变动数 + "
          "5 × 移动器件数 + 位移 + 2 × 装配变化数 + 0.1 × 丝印变化数。只比较已验证方案。</p>"
        + f'<details><summary>执行记录 · {_text(agent.get("mode"))}</summary>'
        + _table(["阶段","候选","状态","依据"],events) + "</details>"
    )


def _emi_section(data) -> str:
    emi = data.get("emi_spectrum")
    if not isinstance(emi, dict):
        return ""
    before = emi.get("before") if isinstance(emi.get("before"), dict) else None
    after = emi.get("after") if isinstance(emi.get("after"), dict) else None
    if before is None and after is None:
        return ""

    from physpcb.physics.emi_spectrum import EmiWaveform, compute_emi_spectrum, render_cispr32_spectrum_svg

    def _rebuild(item):
        if not isinstance(item, dict):
            return None
        dl = item.get("delta_l_nh")
        area = item.get("loop_area_mm2", 1.0)
        if type(dl) not in (int, float) or not math.isfinite(dl) or dl <= 0:
            return None
        wf_raw = item.get("waveform") if isinstance(item.get("waveform"), dict) else {}
        wf = EmiWaveform(
            clock_mhz=float(wf_raw.get("clock_mhz", 50.0)),
            rise_ns=float(wf_raw.get("rise_ns", 1.0)),
            current_ma=float(wf_raw.get("current_ma", 1.0)),
            duty=float(wf_raw.get("duty", 0.5)),
        )
        return compute_emi_spectrum(
            float(dl),
            float(area) if type(area) in (int, float) and math.isfinite(area) else 1.0,
            waveform=wf,
            net_name=str(item.get("net_name") or ""),
            source_kind=str(item.get("source_kind") or "return_discontinuity"),
        )

    b_rep = _rebuild(before)
    a_rep = _rebuild(after)
    rows = []
    for stage_label, item in (("原板", before), ("选中方案", after)):
        if item is None:
            rows.append(
                f'<tr><th scope="row">{stage_label}</th><td colspan="6" class="good">无回流不连续附加辐射</td></tr>'
            )
            continue
        margin = item.get("worst_margin_db")
        cls = "good" if (type(margin) in (int, float) and margin >= 0) else "warn"
        rows.append(
            f'<tr><th scope="row">{stage_label}</th>'
            f'<td>{_text(item.get("net_name"))}</td>'
            f'<td>{_number(item.get("delta_l_nh"), ".2f")}</td>'
            f'<td>{_number(item.get("worst_freq_mhz"), "g")} MHz</td>'
            f'<td class="{cls}">{_number(margin, "+.1f")} dB</td>'
            f'<td>{_number(item.get("max_compliant_current_ma"), ".4f")} mA</td>'
            f'<td class="label">{_text(item.get("verdict"))}</td></tr>'
        )
    svg = ""
    if b_rep is not None:
        svg = render_cispr32_spectrum_svg(b_rep, a_rep, standalone=False)
    elif a_rep is not None:
        svg = render_cispr32_spectrum_svg(a_rep, standalone=False)
    return (
        "<h2>CISPR 32 Class B (3m) 回流辐射频谱复验</h2>"
        "<p>基于回流不连续附加电感 ΔL 的梯形波傅里叶谐波、差模环路与 1 m 共模线缆辐射筛查。</p>"
        + _table(["阶段", "最差网络", "ΔL nH", "最差频点", "最差裕量", "最大合规电流", "工程结论"], rows)
        + (f'<div style="margin-top:.6rem">{svg}</div>' if svg else "")
    )


def render_optimization(data: dict) -> str:
    """Render a complete HTML file without scripts or external dependencies."""
    status = data.get("status")
    label = {"IMPROVED": "找到更优方案", "UNCHANGED": "保留原板"}.get(status, "优化结果未验证")
    selected = "原板" if data.get("selected") == "original" else _text(data.get("selected"))
    tone = "good" if status == "IMPROVED" else "warn" if status != "UNCHANGED" else "muted"
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>铜场智修 · 自主物理优化报告</title><style>{_STYLE}</style></head>
<body><header><h1>铜场智修 · 自主物理优化报告</h1>
<p class="result {tone}">{label} · {selected}</p>
{_signoff(data)}</header>
<main>{_delivery_section(data)}{_pair_section(data)}{_official_attempts_section(data)}{_autonomous(data)}{_exploration(data)}{_sampling(data)}{_comparison(data)}{_emi_section(data)}{_pdn(data.get("pdn") or {})}{_sensitivity(data.get("adjoint") or {})}
<h2>工程快照</h2><dl><dt>PCB UUID</dt><dd>{_text(data.get("pcb_uuid"))}</dd>
<dt>原板 .epcb2 SHA-256</dt><dd>{_text(data.get("original_sha256"))}</dd>
<dt>选中方案 .epcb2 SHA-256</dt><dd>{_text(data.get("best_sha256"))}</dd></dl></main></body></html>"""


def _pair_gates(data):
    labels = dict(missing_pair="缺少差分对", unsupported_stackup="不支持的叠层",
                  invalid_link="链路未验证", unpaired_path="存在无可估平行投影的走线",
                  unverified_reference="参考地未验证", min_reference_pct="覆盖率不足",
                  max_reference_gap_mil="中心线缺口过长", strip_gap="线间地铜缺口过长",
                  unmodelled_section="缺少可验证截面", max_section_error_pct="分段阻抗超限",
                  max_skew_mil="长度差超限", max_skew_ps="传播时延估算差超限", equal_via_count="过孔数不等",
                  min_supported_in_band_mil="共用达标截面的连续地铜不足")
    rows = []
    for corner in data.get("verified_corners", []):
        for check in corner.get("pair_checks", []):
            failures = "、".join(labels.get(k, k) for k in check["failed"]) or "通过"
            if check.get("constraints_required") is False:
                failures = "连通已验证，截面仅诊断"
            worst = max((s["error_pct"] for s in check.get("sections", [])+check.get("upstream_sections", [])
                         if s["error_pct"] is not None),
                        default=None)
            rows.append(f'<tr><td>{_text(corner["name"])}</td><td>{_text(check["pair"])}</td>'
                        f'<td>{_text(check["reference_net"])}</td><td>{_number(check.get("min_reference_pct"))}</td>'
                        f'<td>{_number(check.get("max_reference_gap_mil"))}</td><td>{_number(worst)}</td>'
                        f'<td>{_number(check.get("delay", {}).get("max_skew_ps"), ".4f")}</td>'
                        f'<td>{_text(failures)}</td></tr>')
    if not rows:
        return ""
    return "<h3>差分对逐工况交付检查</h3>" + _table(
        ["工况", "差分对", "参考地", "最低覆盖率 %", "最长中心线缺口 mil", "最大可估偏差 %", "最大估算时差 ps", "判定"], rows)
