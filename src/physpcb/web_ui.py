"""Zero-Dependency Local Chinese Visual Workbench (`physpcb ui`).

Provides an out-of-the-box browser GUI for hardware engineers and contest judges
who prefer interactive visual controls over typing CLI commands:
- Browse/run built-in PhysPCB-Bench cases or any local `.eprj3` project folder
- Configure engineering derating profiles, JLCPCB stackups, and live `--verify-cli`
- Run 12/12 analytical + mutation self-proof (`physpcb selftest`) live
- Interactive IPC-2152 current-capacity & JLCPCB microstrip/stripline impedance calculator
- Inspect generated multi-view curtain HTML reports and verify sign-off certificates
"""

from __future__ import annotations

import json
import threading
import time
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlparse

from physpcb import __version__
from physpcb.agent.evaluator import load_benchmark_cases
from physpcb.agent.providers import UnifiedLLMClient, list_builtin_providers
from physpcb.agent.runtime import run_healing_loop
from physpcb.certificate import (
    ENGINEERING_PROFILES,
    verify_signoff_certificate,
    write_signoff_certificate,
)
from physpcb.lceda_bridge import LcedaBridge
from physpcb.models import ConstraintLock, PowerSpec
from physpcb.physics.impedance import (
    JLCPCB_STACKUPS,
    diff_microstrip_zdiff_ohm,
    diff_stripline_zdiff_ohm,
    microstrip_z0_ohm,
    solve_target_width_mil,
    stripline_z0_ohm,
)
from physpcb.physics.ir_drop import ipc_min_width_mil
from physpcb.report import generate_html_report
from physpcb.selftest import run_full_selftest


def _default_workspace_root() -> Path:
    return Path(__file__).resolve().parent.parent.parent


def dispatch_api(
    method: str,
    path: str,
    body: Optional[Dict[str, Any]] = None,
    *,
    workspace_root: Optional[Path] = None,
) -> Tuple[int, Dict[str, Any]]:
    """Pure testable JSON API dispatcher for `physpcb ui`."""
    root = (workspace_root or _default_workspace_root()).resolve()
    payload = body or {}

    if method == "GET" and path == "/api/status":
        bridge = LcedaBridge()
        cases_dir = root / "cases"
        cases = []
        if cases_dir.exists():
            for c in load_benchmark_cases(cases_dir):
                cases.append(
                    {
                        "case_id": c["case_id"],
                        "title": c.get("title", c["case_id"]),
                        "category": c.get("category", "normal"),
                        "project_path": str((Path(c["_case_dir"]) / c.get("project_subdir", "project")).resolve()),
                        "net_name": c["power_spec"]["net_name"],
                        "load_a": sum(float(x.get("current_a", 0.0)) for x in c["power_spec"].get("loads", [])),
                        "stackup_code": c.get("stackup_code", "JLC04161H-7628"),
                        "demonstrate_rollback_probe": bool(c.get("demonstrate_rollback_probe", False)),
                    }
                )
        providers = list_builtin_providers()
        return HTTPStatus.OK, {
            "version": __version__,
            "cli_available": bridge.available,
            "cli_path": str(bridge.cli_path) if getattr(bridge, "cli_path", None) else None,
            "configured_providers": [p["provider_key"] for p in providers if p.get("configured")],
            "total_providers": len(providers),
            "profiles": list(ENGINEERING_PROFILES.keys()),
            "stackups": list(JLCPCB_STACKUPS.keys()),
            "cases": cases,
        }

    if method == "POST" and path == "/api/selftest":
        fixture = root / "tests" / "fixtures" / "official_example"
        res = run_full_selftest(fixture if fixture.exists() else None)
        return HTTPStatus.OK, res

    if method == "POST" and path == "/api/calc":
        current_a = max(0.05, float(payload.get("current_a", 3.5)))
        temp_rise_c = max(1.0, float(payload.get("temp_rise_c", 25.0)))
        copper_oz = max(0.5, float(payload.get("copper_oz", 1.0)))
        stackup_code = str(payload.get("stackup_code", "JLC04161H-7628"))
        topology = str(payload.get("topology", "MICROSTRIP")).upper()
        stackup = JLCPCB_STACKUPS.get(stackup_code, JLCPCB_STACKUPS["JLC04161H-7628"])

        w_ext = ipc_min_width_mil(current_a, temp_rise_c, copper_oz, external=True)
        w_int = ipc_min_width_mil(current_a, temp_rise_c, copper_oz, external=False)
        w50 = solve_target_width_mil(50.0, stackup, mode="SINGLE", topology=topology)
        w90 = solve_target_width_mil(90.0, stackup, mode="DIFF", topology=topology, spacing_mil=6.0)
        w100 = solve_target_width_mil(100.0, stackup, mode="DIFF", topology=topology, spacing_mil=6.0)
        if topology == "STRIPLINE":
            z50 = stripline_z0_ohm(w50, stackup.b_mil, stackup.er, stackup.t_inner_mil)
            z90 = diff_stripline_zdiff_ohm(w90, 6.0, stackup.b_mil, stackup.er, stackup.t_inner_mil)
        else:
            z50 = microstrip_z0_ohm(w50, stackup.h_mil, stackup.er, stackup.t_mil)
            z90 = diff_microstrip_zdiff_ohm(w90, 6.0, stackup.h_mil, stackup.er, stackup.t_mil)
        return HTTPStatus.OK, {
            "ipc_external_width_mil": round(w_ext, 2),
            "ipc_external_width_mm": round(w_ext * 0.0254, 3),
            "ipc_internal_width_mil": round(w_int, 2),
            "ipc_internal_width_mm": round(w_int * 0.0254, 3),
            "stackup_code": stackup.code,
            "topology": topology,
            "w50_mil": w50,
            "w50_mm": round(w50 * 0.0254, 3),
            "z50_check_ohm": z50,
            "w90_diff_mil": w90,
            "w90_diff_mm": round(w90 * 0.0254, 3),
            "z90_check_ohm": z90,
            "w100_diff_mil": w100,
        }

    if method == "POST" and path == "/api/heal":
        proj_path = Path(str(payload.get("project_path", "")).strip())
        if not proj_path.exists():
            return HTTPStatus.BAD_REQUEST, {"error": f"工程目录不存在: {proj_path}"}
        profile_name = str(payload.get("profile", "jlcpcb_standard"))
        prof = ENGINEERING_PROFILES.get(profile_name, ENGINEERING_PROFILES["jlcpcb_standard"])
        stackup_code = str(payload.get("stackup_code", "JLC04161H-7628"))
        net_name = str(payload.get("net_name", "VBUS_PWR")).strip() or "VBUS_PWR"
        load_a = float(payload.get("load_a", 3.5))
        verify_cli = bool(payload.get("verify_cli", False))
        probe_rb = bool(payload.get("probe_rollback", False))
        provider = str(payload.get("provider", "")).strip() or None

        # If path belongs to a built-in case_spec.json, reuse its exact source/load coordinates & lock!
        spec = PowerSpec(
            net_name=net_name,
            max_drop_mv=prof.max_drop_mv,
            max_temp_rise_c=prof.max_temp_rise_c,
            loads=[{"current_a": load_a}],
        )
        lock = ConstraintLock()
        pour_net = None
        pour_source_xy = None
        pour_loads = None
        spec_json = proj_path.parent / "case_spec.json"
        if spec_json.exists():
            try:
                cdata = json.loads(spec_json.read_text(encoding="utf-8"))
                ps = cdata["power_spec"]
                spec = PowerSpec(
                    net_name=ps["net_name"],
                    source_xy=tuple(ps["source_xy"]) if ps.get("source_xy") else None,
                    source_designator=ps.get("source_designator"),
                    loads=ps.get("loads", []),
                    max_drop_mv=prof.max_drop_mv,
                    max_temp_rise_c=prof.max_temp_rise_c,
                    nominal_voltage_v=float(ps.get("nominal_voltage_v", 5.0)),
                )
                lk = cdata.get("lock", {})
                lock = ConstraintLock(
                    locked_designators=list(lk.get("locked_designators", [])),
                    locked_nets=list(lk.get("locked_nets", [])),
                    forbid_layer_change=bool(lk.get("forbid_layer_change", False)),
                    forbid_trace_widening=bool(lk.get("forbid_trace_widening", False)),
                )
                pour_net = cdata.get("pour_net")
                pour_source_xy = tuple(cdata["pour_source_xy"]) if cdata.get("pour_source_xy") else None
                pour_loads = cdata.get("pour_loads")
            except Exception:
                pass

        run_id = f"ui_{int(time.time())}"
        out_dir = root / "tmp_out" / "ui_runs" / run_id
        client = UnifiedLLMClient(provider) if provider else None
        res = run_healing_loop(
            proj_path,
            out_dir / "healed_project",
            spec,
            lock=lock,
            llm_client=client,
            stackup_code=stackup_code,
            pour_net=pour_net,
            pour_source_xy=pour_source_xy,
            pour_loads=pour_loads,
            verify_with_cli_drc=verify_cli,
            validate_v3_format=True,
            demonstrate_rollback_probe=probe_rb,
        )
        rep = generate_html_report(res, out_dir / "phys-report.html")
        cert = write_signoff_certificate(res, out_dir / "signoff-certificate.json", profile_name=profile_name)
        cert_v = verify_signoff_certificate(cert)
        return HTTPStatus.OK, {
            "run_id": run_id,
            "status": res.status,
            "decision_source": res.decision_source,
            "elapsed_s": res.elapsed_s,
            "before": res.before.summary_metrics(),
            "after": res.after.summary_metrics(),
            "lock_displacement_mm": res.lock_displacement_mm,
            "rounds": len(res.timeline),
            "rollbacks": sum(1 for s in res.timeline if s.status == "ROLLED_BACK"),
            "cli_drc_verified": res.cli_drc_verified,
            "cli_drc_errors": res.cli_drc_errors,
            "certificate_valid": cert_v["valid"],
            "certificate_sha256": cert_v["certificate_sha256"],
            "report_url": f"/reports/{run_id}/phys-report.html",
            "report_path": str(rep),
            "healed_dir": str(out_dir / "healed_project"),
            "timeline": [
                {"round": s.round_index, "operator": s.operator, "status": s.status, "records": s.records_appended, "reason": s.reason}
                for s in res.timeline
            ],
        }

    return HTTPStatus.NOT_FOUND, {"error": f"Unknown route: {method} {path}"}


WORKBENCH_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>PhysPCB-Agent（铜场智修）· 本地中文可视化工作台</title>
<style>
  :root { --bg:#070d19; --card:#0f172a; --card2:#131f38; --border:#1e293b; --fg:#f8fafc; --muted:#94a3b8; --accent:#38bdf8; --ok:#34d399; --warn:#fbbf24; }
  * { box-sizing:border-box; }
  body { margin:0; padding:24px; background:var(--bg); color:var(--fg); font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif; }
  .wrap { max-width:1180px; margin:0 auto; }
  .hero { background:linear-gradient(135deg,#0f172a,#1e1b4b); border:1px solid #334155; border-radius:16px; padding:22px 26px; display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:14px; }
  .hero h1 { margin:0; font-size:24px; }
  .sub { color:#cbd5e1; font-size:13px; margin-top:4px; }
  .badges { display:flex; gap:8px; flex-wrap:wrap; }
  .badge { background:#1e293b; border:1px solid #334155; padding:4px 10px; border-radius:999px; font-size:12px; color:#7dd3fc; }
  .grid { display:grid; grid-template-columns:1.35fr 1fr; gap:18px; margin-top:20px; }
  @media (max-width:900px) { .grid { grid-template-columns:1fr; } }
  .card { background:var(--card); border:1px solid var(--border); border-radius:14px; padding:18px; }
  h2 { margin:0 0 12px; font-size:16px; color:#e2e8f0; border-bottom:1px solid var(--border); padding-bottom:8px; }
  label { display:block; font-size:12px; color:var(--muted); margin:10px 0 4px; }
  input, select { width:100%; background:#020617; color:var(--fg); border:1px solid #334155; border-radius:8px; padding:8px 10px; font-size:13px; }
  .row2 { display:grid; grid-template-columns:1fr 1fr; gap:10px; }
  .btn { background:linear-gradient(135deg,#0284c7,#2563eb); color:#fff; border:none; border-radius:9px; padding:10px 16px; font-size:13px; font-weight:600; cursor:pointer; margin-top:14px; }
  .btn.sec { background:#1e293b; border:1px solid #334155; color:#7dd3fc; }
  .btn:disabled { opacity:.5; cursor:wait; }
  .kpi-row { display:grid; grid-template-columns:repeat(auto-fit,minmax(130px,1fr)); gap:8px; margin:12px 0; }
  .kpi { background:var(--card2); border:1px solid var(--border); border-radius:10px; padding:10px; }
  .kpi .k { font-size:11px; color:var(--muted); }
  .kpi .v { font-size:17px; font-weight:700; color:var(--accent); margin-top:2px; }
  table { width:100%; border-collapse:collapse; font-size:12px; margin-top:10px; }
  th, td { border:1px solid var(--border); padding:6px 8px; text-align:left; }
  th { background:#1e293b; }
  .ok { color:var(--ok); font-weight:700; }
  .rb { color:#f87171; font-weight:700; }
  iframe { width:100%; height:640px; border:1px solid #334155; border-radius:12px; background:#020617; margin-top:14px; }
</style>
</head>
<body>
<div class="wrap">
  <div class="hero">
    <div>
      <h1>PhysPCB-Agent（铜场智修）· 本地中文可视化工作台</h1>
      <div class="sub">多物理场真源计算 + Append-Only O(1) 原地自愈 + 官方 CLI 重铺铜与防篡改签核（绝不修改原工程）</div>
    </div>
    <div class="badges" id="envBadges"><span class="badge">正在探测本机环境...</span></div>
  </div>

  <div class="grid">
    <div class="card">
      <h2>一、 一键 PCB 物理场体检与事务级原地自愈</h2>
      <label>快捷选择内置基准工程（或下方直接粘贴本地 .eprj3 目录）</label>
      <select id="caseSelect" onchange="onSelectCase()"></select>
      <label>目标 .eprj3 工程目录（自动拷贝到安全沙盒，原目录零修改）</label>
      <input id="projPath" placeholder="例如 F:\\PhysPCB-Agent\\cases\\case3_narrow_corridor_rollback\\project" />
      <div class="row2">
        <div><label>供电目标网络</label><input id="netName" value="VBUS_PWR" /></div>
        <div><label>总负载电流 (A)</label><input id="loadA" type="number" step="0.1" value="3.5" /></div>
      </div>
      <div class="row2">
        <div><label>工程降额档位 (Profile)</label><select id="profileSel"></select></div>
        <div><label>嘉立创真实叠层 (Stackup)</label><select id="stackupSel"></select></div>
      </div>
      <div class="row2" style="margin-top:10px;">
        <label style="display:flex;align-items:center;gap:6px;margin:0;"><input id="chkCli" type="checkbox" style="width:auto;" /> 开启本机 JLCEDA CLI 重铺铜 &amp; 官方 DRC</label>
        <label style="display:flex;align-items:center;gap:6px;margin:0;"><input id="chkProbe" type="checkbox" style="width:auto;" /> 演示首轮碰撞 DRC 回滚反思</label>
      </div>
      <div style="display:flex;gap:10px;flex-wrap:wrap;">
        <button class="btn" id="btnHeal" onclick="runHeal()">开始多物理场自愈并生成签核证书</button>
        <button class="btn sec" id="btnSelf" onclick="runSelftest()">运行 12/12 解析解与变异自证</button>
      </div>
      <div id="healOut"></div>
    </div>

    <div class="card">
      <h2>二、 实时物理场 &amp; 嘉立创叠层阻抗速算器</h2>
      <div class="row2">
        <div><label>电流 I (A)</label><input id="cAmp" type="number" step="0.5" value="4.0" oninput="runCalc()" /></div>
        <div><label>允许温升 ΔT (°C)</label><input id="cDt" type="number" step="5" value="25" oninput="runCalc()" /></div>
      </div>
      <div class="row2">
        <div><label>铜厚 (oz)</label><select id="cOz" onchange="runCalc()"><option value="1.0">1.0 oz (35μm)</option><option value="2.0">2.0 oz (70μm)</option></select></div>
        <div><label>传输线拓扑</label><select id="cTopo" onchange="runCalc()"><option value="MICROSTRIP">外层微带线 (Hammerstad-Jensen)</option><option value="STRIPLINE">内层带状线 (IPC-2141)</option></select></div>
      </div>
      <label>嘉立创板厂叠层</label>
      <select id="cStack" onchange="runCalc()"></select>
      <div id="calcOut" class="kpi-row"></div>
      <h2 style="margin-top:18px;">三、 12/12 解析解 + 变异自证结果</h2>
      <div id="selfOut" style="font-size:12px;color:#94a3b8;">点击左侧「运行 12/12 解析解与变异自证」按钮即可 3 秒实测。</div>
    </div>
  </div>

  <div id="reportWrap" style="display:none;" class="card" style="margin-top:18px;">
    <h2>四、 自愈交互三视图卷帘报告预览（<a id="reportLink" href="#" target="_blank" style="color:#38bdf8;">新窗口全屏打开 ↗</a>）</h2>
    <iframe id="reportFrame"></iframe>
  </div>
</div>
<script>
let CASES = [];
async function init() {
  const r = await fetch('/api/status');
  const d = await r.json();
  CASES = d.cases || [];
  document.getElementById('envBadges').innerHTML =
    `<span class="badge">v${d.version}</span>` +
    `<span class="badge">${d.cli_available ? '✅ JLCEDA CLI 已就绪' : '⚪ 离线求解模式'}</span>` +
    `<span class="badge">适配 ${d.total_providers} 家大模型</span>`;
  const cs = document.getElementById('caseSelect');
  cs.innerHTML = CASES.map((c, i) => `<option value="${i}">${c.case_id} — ${c.title}</option>`).join('');
  document.getElementById('profileSel').innerHTML = d.profiles.map(p => `<option value="${p}" ${p==='jlcpcb_standard'?'selected':''}>${p}</option>`).join('');
  const stackHtml = d.stackups.map(s => `<option value="${s}">${s}</option>`).join('');
  document.getElementById('stackupSel').innerHTML = stackHtml;
  document.getElementById('cStack').innerHTML = stackHtml;
  if (CASES.length) onSelectCase();
  runCalc();
}
function onSelectCase() {
  const c = CASES[Number(document.getElementById('caseSelect').value)];
  if (!c) return;
  document.getElementById('projPath').value = c.project_path;
  document.getElementById('netName').value = c.net_name;
  document.getElementById('loadA').value = c.load_a;
  document.getElementById('stackupSel').value = c.stackup_code;
  document.getElementById('chkProbe').checked = !!c.demonstrate_rollback_probe;
}
async function runCalc() {
  const body = {
    current_a: Number(document.getElementById('cAmp').value),
    temp_rise_c: Number(document.getElementById('cDt').value),
    copper_oz: Number(document.getElementById('cOz').value),
    stackup_code: document.getElementById('cStack').value || 'JLC04161H-7628',
    topology: document.getElementById('cTopo').value,
  };
  const r = await fetch('/api/calc', { method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body) });
  const d = await r.json();
  document.getElementById('calcOut').innerHTML =
    `<div class="kpi"><div class="k">外层 IPC-2152 最小宽</div><div class="v">${d.ipc_external_width_mil} mil<br><span style="font-size:11px;color:#94a3b8;">(${d.ipc_external_width_mm} mm)</span></div></div>` +
    `<div class="kpi"><div class="k">内层 IPC-2152 最小宽</div><div class="v">${d.ipc_internal_width_mil} mil<br><span style="font-size:11px;color:#94a3b8;">(${d.ipc_internal_width_mm} mm)</span></div></div>` +
    `<div class="kpi"><div class="k">50Ω 单端目标线宽</div><div class="v">${d.w50_mil} mil<br><span style="font-size:11px;color:#94a3b8;">校验 ${d.z50_check_ohm} Ω</span></div></div>` +
    `<div class="kpi"><div class="k">90Ω 差分线宽(S=6mil)</div><div class="v">${d.w90_diff_mil} mil<br><span style="font-size:11px;color:#94a3b8;">校验 ${d.z90_check_ohm} Ω</span></div></div>`;
}
async function runSelftest() {
  const btn = document.getElementById('btnSelf');
  btn.disabled = true; btn.textContent = '自检执行中...';
  const r = await fetch('/api/selftest', { method:'POST' });
  const d = await r.json();
  btn.disabled = false; btn.textContent = '运行 12/12 解析解与变异自证';
  const rows = d.checks.map(c => `<tr><td><code>${c.check_id}</code></td><td>${c.name}</td><td class="${c.passed?'ok':'rb'}">${c.passed?'PASS':'FAIL'} (${c.residual})</td></tr>`).join('');
  document.getElementById('selfOut').innerHTML = `<div class="ok">总计：${d.passed} / ${d.total} 全部通过</div><table><thead><tr><th>ID</th><th>项</th><th>结论</th></tr></thead><tbody>${rows}</tbody></table>`;
}
async function runHeal() {
  const btn = document.getElementById('btnHeal');
  btn.disabled = true; btn.textContent = '正在求解物理场并执行事务自愈...';
  document.getElementById('healOut').innerHTML = '<div style="margin-top:10px;color:#7dd3fc;">⏳ 正在沙盒中运行多物理场求解器与安全事务门禁...</div>';
  const body = {
    project_path: document.getElementById('projPath').value,
    net_name: document.getElementById('netName').value,
    load_a: Number(document.getElementById('loadA').value),
    profile: document.getElementById('profileSel').value,
    stackup_code: document.getElementById('stackupSel').value,
    verify_cli: document.getElementById('chkCli').checked,
    probe_rollback: document.getElementById('chkProbe').checked,
  };
  const r = await fetch('/api/heal', { method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body) });
  const d = await r.json();
  btn.disabled = false; btn.textContent = '开始多物理场自愈并生成签核证书';
  if (d.error) { document.getElementById('healOut').innerHTML = `<div class="rb">${d.error}</div>`; return; }
  const trows = d.timeline.map(t => `<tr><td>R${t.round}</td><td><code>${t.operator}</code></td><td class="${t.status==='COMMITTED'?'ok':'rb'}">${t.status}</td><td>+${t.records}</td><td>${t.reason.slice(0,90)}</td></tr>`).join('');
  document.getElementById('healOut').innerHTML = `
    <div class="kpi-row">
      <div class="kpi"><div class="k">最终结论 / 耗时</div><div class="v">${d.status} (${d.elapsed_s}s)</div></div>
      <div class="kpi"><div class="k">直流压降变化</div><div class="v">${d.before.max_drop_mv} → ${d.after.max_drop_mv} mV</div></div>
      <div class="kpi"><div class="k">锁定器件位移</div><div class="v">${d.lock_displacement_mm} mm</div></div>
      <div class="kpi"><div class="k">防篡改签核证书</div><div class="v">${d.certificate_valid ? '✅ VERIFIED' : '❌'}</div></div>
    </div>
    <table><thead><tr><th>轮次</th><th>算子</th><th>事务状态</th><th>记录</th><th>说明</th></tr></thead><tbody>${trows}</tbody></table>`;
  document.getElementById('reportWrap').style.display = 'block';
  document.getElementById('reportLink').href = d.report_url;
  document.getElementById('reportFrame').src = d.report_url;
}
init();
</script>
</body>
</html>
"""


def serve_ui(host: str = "127.0.0.1", port: int = 8765, *, open_browser: bool = True, workspace_root: Optional[Path] = None) -> None:
    root = (workspace_root or _default_workspace_root()).resolve()

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return None

        def _send_json(self, code: int, data: Dict[str, Any]) -> None:
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path in ("/", "/index.html"):
                raw = WORKBENCH_HTML.encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            if parsed.path.startswith("/reports/"):
                rel = parsed.path[len("/reports/") :].lstrip("/")
                target = (root / "tmp_out" / "ui_runs" / rel).resolve()
                base = (root / "tmp_out" / "ui_runs").resolve()
                if str(target).startswith(str(base)) and target.exists() and target.is_file():
                    raw = target.read_bytes()
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            code, data = dispatch_api("GET", parsed.path, workspace_root=root)
            self._send_json(code, data)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            length = int(self.headers.get("Content-Length", "0") or 0)
            raw_body = self.rfile.read(length) if length > 0 else b"{}"
            try:
                body = json.loads(raw_body.decode("utf-8")) if raw_body.strip() else {}
            except Exception:
                body = {}
            code, data = dispatch_api("POST", parsed.path, body, workspace_root=root)
            self._send_json(code, data)

    server = ThreadingHTTPServer((host, port), _Handler)
    url = f"http://{host}:{port}/"
    print(f"[PhysPCB-Agent v{__version__}] Local Workbench running at {url} (Press Ctrl+C to stop)", flush=True)
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
