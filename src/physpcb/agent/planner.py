"""Closed-loop selection of bounded physical diagnostics and sandbox proposals.

Neither project identifiers nor executable arguments cross the model boundary.
All listed tools are advisory. The full independent verification is mandatory.
"""
from __future__ import annotations

from collections import Counter
from copy import deepcopy
import json

from physpcb.agent.disturbance import compliant
from physpcb.operators import _corridor_max_width, _find_safe_via_positions
from physpcb.physics.ir_drop import ipc_min_width_mil


_PROMPT = """Plan the next PCB repair experiment. Pick one available physical diagnostic tool
and prioritize one or more listed repair operators using the current violations, manufacturing
limits and previous failures. Prefer the least physical disturbance that can meet all limits.
Return only a JSON object {"tool": "<choice>", "operators": ["<choice>", ...]}.
No parameters, paths or other fields. Mandatory checks are performed independently."""

_TOOL_PRIORITY = {
    "widen_trace_in_corridor": "measure_corridor",
    "push_shove_corridor": "measure_corridor",
    "add_parallel_layer_shunt": "via_clearance",
    "widen_and_shunt": "via_clearance",
    "add_via_array": "via_clearance",
    "add_return_stitching_via": "return_path",
    "bridge_pour_neck": "refine_pour",
    "widen_and_bridge": "refine_pour",
    "tune_impedance_width": "impedance",
    "reroute_and_tune": "impedance",
    "widen_reroute_tune": "impedance",
    "local_astar_reroute": "dfm",
    "fix_silkscreen_and_dfm": "dfm",
    "dfm_repair": "dfm",
    "signal_repair": "return_path",
    "pair_route": "impedance",
    "plane_repair": "dfm",
    "decoupling": "pdn",
    "relocate_decoupling_cap": "pdn",
}

_FAILURES = {
    "locked": "受锁区限制",
    "overload": "支路过载",
    "topology": "连接关系改变",
    "new_violation": "新增违规",
    "electrothermal": "电热指标超限",
    "solver": "未得到有效解",
    "operator": "修改未执行",
    "regression": "指标恶化",
    "pdn": "电源阻抗未达标",
    "return_path": "必检回流违规",
    "design_limits": "改版预算或物理裕量不满足",
    "rules": "仍有间距或阻抗违规",
    "corridor": "单层空间不足",
}


def _signal_plans(board, snap, config):
    """Limit tuning to measured violations with actionable unlocked tracks."""
    from physpcb.agent.dfm_repair import _editable
    lock = config.lock
    def editable(tid):
        track = board.tracks.get(tid)
        return track and _editable(track, lock)

    routes, tuning = [], []
    for finding in snap.dfm.findings:
        if finding.code == "CLEARANCE_VIOLATION":
            tracks = [tid for tid in finding.target_ids if editable(tid)]
            if tracks:
                routes.append({"track_id": tracks[0]})
    for item in snap.impedance.items:
        if (abs(item.error_pct) > config.thresholds.get("impedance_tolerance_pct", 10)
                and not lock.forbid_trace_widening and item.track_ids and all(map(editable, item.track_ids))):
            tuning.append(dict(track_ids=item.track_ids, target_width_mil=item.recommended_width_mil))
    for route in routes[:4]:
        for tune in tuning[:3]:
            if route["track_id"] not in tune["track_ids"]:
                yield "reroute_and_tune", dict(route, **tune)
        yield "local_astar_reroute", route
    for tune in tuning[:4]:
        yield "tune_impedance_width", tune
    if snap.dfm.silk_on_pad_violations or snap.dfm.edge_violations:
        yield "fix_silkscreen_and_dfm", {}


class AutonomousPlanner:
    def __init__(self, project, config, base, pdn, client, on_event):
        self.board, self.config, self.spec = project, config, config.power_spec
        self.base, self.snap, self.pdn = base, base.snapshots[0], pdn
        self.client, self.on_event = client, on_event
        self.generation = 0
        self.source, self.tool, self.operators = "rules", "analyze_physics", []
        self.previous = []
        self.failures = Counter()
        self.report = dict(mode="llm" if client is not None else "rules", llm_calls=0,
                           llm_decisions=0, fallback_count=0, diagnostics={}, rounds=[], events=[])

    def emit(self, phase, status, reason, *, candidate="original", **details):
        events = self.report["events"]
        item = dict(seq=len(events)+1, phase=phase, round=self.generation, source=self.source,
                    tool=self.tool, operators=list(self.operators), candidate=candidate,
                    status=status, reason=reason)
        item.update(details)
        events.append(item)
        if self.on_event is not None:
            self.on_event(deepcopy(item))

    def prepare(self, plans, search):
        corners = self.base.data["corners"]
        diag = dict(
            findings=dict(Counter(f.code for f in self.snap.all_findings)),
            corners=len(corners), max_drop_mv=self.spec.max_drop_mv, max_temp_rise_c=self.spec.max_temp_rise_c,
            worst_drop_mv=max((c["drop_mv"] for c in corners if c["verified"]), default=None),
            worst_temp_c=max((c["temp_c"] for c in corners if c["verified"]), default=None),
            overloads=max(len(c["element_violations"]) for c in corners),
            via_overload=any(v["kind"] == "VIA" for c in corners for v in c["element_violations"]),
            return_path_violations=max((c.get("return_path_violations", 0) for c in corners), default=0),
            worst_pdn_ratio=self.pdn.get("worst_ratio") if self.pdn.get("verified") else None,
            power_locked=self.spec.net_name in self.config.lock.locked_nets,
            forbid_layer_change=self.config.lock.forbid_layer_change,
            forbid_trace_widening=self.config.lock.forbid_trace_widening)
        if self.config.optimization.design_limits:
            diag["design_limits"] = self.config.optimization.design_limits
        self.report["diagnostics"] = diag
        clean = compliant(self.base.data)
        self.emit("diagnose", "passed" if search or clean else "failed",
                  "原板满足约束，保留原设计" if clean else "已定位待修复项" if search else "必检工况无法验证",
                  sha256=self.base.data["sha256"], drop_mv=diag["worst_drop_mv"], temp_c=diag["worst_temp_c"])
        if not search or clean:
            return []
        # A return/PDN-only issue does not justify rewriting DC traces.
        power = any(not c["verified"] or c["element_violations"] or
                    c["drop_mv"] > self.spec.max_drop_mv or c["temp_c"] > self.spec.max_temp_rise_c
                    for c in corners)
        failed_limits = set(self.base.data.get("design_limits", {}).get("failed", ()))
        power |= bool(failed_limits & {"drop_headroom_pct", "thermal_headroom_pct"})
        pdn = "pdn_headroom_pct" in failed_limits or any(c.get("pdn_passed") is False for c in corners)
        targets = []
        for op, args in plans:
            if op in ("relocate_decoupling_cap", "decoupling"):
                if pdn:
                    targets.append((op, args))
            elif op == "add_return_stitching_via":
                if diag["return_path_violations"]:
                    targets.append((op, args))
            elif op in ("bridge_pour_neck", "dfm_repair", "signal_repair", "pair_route") or power:
                targets.append((op, args))
        widen = next((p for name, p in targets if name == "widen_trace_in_corridor"), None)
        bridge = next((p for name, p in targets if name == "bridge_pour_neck"), None)
        if widen and bridge:
            targets.append(("widen_and_bridge", dict(widen, **bridge)))
        for op, args in _signal_plans(self.board, self.snap, self.config):
            if op == "tune_impedance_width" and any(name == "signal_repair" for name, _ in targets):
                # The joint operator already checks widening against native
                # spacing and both etch extremes. Keep separate narrowing plans.
                if all(self.board.tracks[k].width <= args["target_width_mil"] for k in args["track_ids"]):
                    continue
            if op == "reroute_and_tune" and widen and not set(widen["track_ids"]).intersection(
                    [args["track_id"], *args["track_ids"]]):
                targets.append(("widen_reroute_tune", dict(args, power=widen)))
            if op != "fix_silkscreen_and_dfm" or not targets:
                targets.append((op, args))
        return targets

    def _choices(self, ops, tools, remaining):
        diag = self.report["diagnostics"]
        previous = self.previous
        priority = [op for op in ("pair_route", "signal_repair") if op in ops]
        if any(r["failure"] in ("locked", "corridor", "overload", "electrothermal")
               and r["strategy"] in ("push_shove_corridor", "widen_trace_in_corridor") for r in previous):
            priority.extend(["widen_and_shunt", "add_parallel_layer_shunt"])
        if diag["via_overload"]:
            priority.append("add_via_array")
        if "IMPEDANCE_MISMATCH" in diag["findings"]:
            priority.extend(["widen_reroute_tune", "reroute_and_tune", "tune_impedance_width"])
        if "dfm_repair" in ops:
            priority.append("dfm_repair")
        if "POUR_CURRENT_CROWDING" in diag["findings"]:
            priority.extend(["widen_and_bridge", "bridge_pour_neck"])
        if diag["return_path_violations"]:
            priority.append("add_return_stitching_via")
        if (diag["worst_pdn_ratio"] or 0) > 1:
            priority.extend(["decoupling", "relocate_decoupling_cap"])
        priority.extend(["widen_trace_in_corridor", "push_shove_corridor", "widen_and_shunt",
                         "add_parallel_layer_shunt", "add_via_array", "add_return_stitching_via", "reroute_and_tune"])
        preferred = list(dict.fromkeys([name for name in priority if name in ops] + ops))
        tool = _TOOL_PRIORITY[preferred[0]]
        self.source = "rules"
        if self.client is not None:
            decision = None
            if self.client.configured:
                last = self.report["rounds"][-1] if self.report["rounds"] else {}
                context = dict(round=self.generation, remaining=remaining, diagnostics=diag, tools=tools,
                               previous_tool=last.get("tool"), previous_probe=last.get("probe"),
                               operators=preferred, previous=previous[:32], failures=dict(self.failures))
                self.report["llm_calls"] += 1
                try:
                    decision = self.client.complete_json(_PROMPT, json.dumps(context, allow_nan=False))
                except Exception:
                    # Never record provider responses, exception text or transport metadata.
                    pass
            if isinstance(decision, dict) and set(decision) == {"tool", "operators"}:
                requested = decision["operators"]
                if (decision["tool"] in tools and isinstance(requested, list) and 0 < len(requested) <= len(ops)
                        and all(op in ops for op in requested) and len(set(requested)) == len(requested)):
                    self.source = "llm"
                    self.report["llm_decisions"] += 1
                    return decision["tool"], requested
            self.report["fallback_count"] += 1
            self.source = "fallback"
        return tool, preferred

    def plan(self, generation, plans, remaining, journal=None):
        self.generation = generation
        ops = list(dict.fromkeys(name for name, _ in plans))
        tools = list(dict.fromkeys(_TOOL_PRIORITY[name] for name in ops))
        self.tool, self.operators = (self._choices(ops, tools, remaining) if journal is None
                                     else journal.choose(self, ops, tools, remaining))
        action = dict(round=generation, source=self.source, tool=self.tool,
                      operators=self.operators, failures=dict(self.failures))
        self.report["rounds"].append(action)
        self.emit("plan", "started", "模型不可用或返回不合规，采用本地规则" if self.source == "fallback"
                  else "根据上轮反馈重新规划" if generation > 1 else "按当前违规选择工具与修复算子")
        try:
            additional, details = self._probe(plans)
        except (ValueError, ArithmeticError, RuntimeError):
            additional, details = [], dict(verified=False)
        action["probe"] = details
        self.emit("diagnose", "passed" if details.get("verified") else "failed",
                  "完成附加物理检查" if details.get("verified") else "附加检查未验证，保留原候选",
                  probe=details)
        return additional + plans

    def _probe(self, plans):
        """Extra low-cost probes only propose designs. No measurement here signs a board."""
        def params(*names):
            return next(p for name, p in plans if name in names)

        if self.tool == "measure_corridor":
            p = params("widen_trace_in_corridor", "push_shove_corridor")
            tid = p.get("target_track_id") or p["track_ids"][0]
            track = self.board.tracks[tid]
            width = _corridor_max_width(self.board, track)
            required = max(ipc_min_width_mil(self.snap.ir_drop.total_load_a*c.current_scale,
                                     self.spec.max_temp_rise_c, self.snap.ir_drop.copper_oz*c.copper_scale)
                           - c.width_delta_mil for c in self.config.optimization.corners)
            proposals = []
            if width > track.width + 1:
                target = max(track.width + 1.1, min(width, required*1.02))
                proposals.append(("widen_trace_in_corridor", dict(track_ids=[tid], target_width_mil=round(target, 2))))
            return proposals, dict(verified=True, safe_width_mil=width, ipc_width_mil=required, constrained=width<required)
        if self.tool == "via_clearance":
            p = params("add_via_array", "add_parallel_layer_shunt", "widen_and_shunt")
            if "anchor_xy" in p:
                anchor = p["anchor_xy"]
            else:
                track = self.board.tracks[p["track_ids"][0]]
                anchor = track.start_x, track.start_y
            sites = _find_safe_via_positions(self.board, self.spec.net_name, anchor, count=6)
            extra = []
            if sites and "anchor_xy" in p:
                extra = [("add_via_array", dict(p, count=min(4, len(sites))))]
            return extra, dict(verified=True, available_sites=len(sites))
        if self.tool == "refine_pour":
            from physpcb.physics.pour_fdm import solve_pour_fdm_2d
            pour = self.snap.pour_fdm
            report = solve_pour_fdm_2d(self.board, net_name=pour.net_name, layer_id=pour.layer_id,
                                       copper_oz=pour.copper_oz, endpoints=pour.endpoints, target_grid_cells=3200)
            extra = []
            if report.verified and report.hotspot_xy_mil:
                extra = [("bridge_pour_neck", dict(params("bridge_pour_neck"), hotspot_xy=report.hotspot_xy_mil))]
            return extra, dict(verified=report.verified, peak_j_a_mm2=report.peak_current_density_a_mm2)
        if self.tool == "impedance":
            from physpcb.physics.impedance import analyze_controlled_impedance
            result = analyze_controlled_impedance(self.board, stackup_code=self.config.stackup_code,
                tolerance_pct=self.config.thresholds.get("impedance_tolerance_pct", 10))
            return [], dict(verified=True, mismatches=len(result.findings))
        if self.tool == "return_path":
            from physpcb.agent.delivery_policy import required_return_findings
            required = required_return_findings(
                self.snap.loop_return, self.config.optimization.required_return_checks,
            )
            emi = getattr(self.snap.loop_return, "emi_spectrum", None)
            return [], dict(
                verified=True,
                required_return_violations=len(required),
                worst_delta_l_nh=getattr(self.snap.loop_return, "worst_delta_l_nh", 0.0),
                emi_worst_margin_db=emi.worst_margin_db if emi is not None else None,
            )
        if self.tool == "pdn":
            from physpcb.physics.pdn_revision import compare_pdn
            from physpcb.physics.feedback import at_temperature
            demand = at_temperature(self.board, self.spec, self.snap.ir_drop.diagnostics)
            report = compare_pdn(self.board, self.board, demand, reparse=False, refine=True)
            return [], dict(verified=report["verified"], worst_ratio=report.get("worst_ratio"))
        from physpcb.physics.dfm_geom import analyze_dfm_geometry
        report = analyze_dfm_geometry(self.board, copper=self.base.models[0],
            min_clearance_mil=self.config.thresholds.get("min_clearance_mil", 5.),
            min_edge_clearance_mil=self.config.thresholds.get("min_edge_clearance_mil", 12.))
        return [], dict(verified=True, clearance=report.clearance_violations, silk=report.silk_on_pad_violations)

    def priority(self, operator):
        return self.operators.index(operator) if operator in self.operators else len(self.operators)

    def prioritize(self, keys, options):
        first = {}
        for key in keys:
            first.setdefault(options[key][0], key)
        lead = [first[op] for op in self.operators if op in first]
        return lead + [key for key in keys if key not in lead]

    def trial(self, row):
        excluded = bool(row.get("duplicate_of"))
        success = bool(row.get("sha256")) and not row["reasons"]
        reason = "等价候选" if excluded else "已生成沙盒候选" if success else "算子受阻"
        if row.get("rolled_back"):
            reason = "算子受阻，已回滚并核对原始哈希"
        if row.get("design_limits", {}).get("failed"):
            reason = "改铜面积或过孔变化超出预算，已回滚"
        self.emit("trial", "skipped" if excluded else "passed" if success else "failed", reason,
                  candidate=row["id"], strategy=row["strategy"], sha256=row.get("sha256"))

    def result(self, row, failure):
        metrics = (row.get("corners") or [{}])[0]
        self.emit(row["fidelity"], "failed" if failure else "passed",
                  _FAILURES.get(failure, "通过本阶段检查"), candidate=row["id"], strategy=row["strategy"],
                  drop_mv=metrics.get("drop_mv"), temp_c=metrics.get("temp_c"),
                  disturbance=row.get("disturbance"), sha256=row["sha256"])

    def reflect(self, batch):
        from physpcb.agent.exploration import _failure
        self.previous = []
        for row in batch:
            stage = row["fidelity"]
            if "duplicate_of" in row or stage == "coarse":
                continue
            if stage == "adaptive":
                fail = row["adaptive"]["failure"]
                details = row["adaptive"]
            else:
                fail = _failure(row)
                details = row
            if fail == "operator" and "corridor" in " ".join(row["reasons"]).lower():
                fail = "corridor"
            if fail:
                self.failures[fail] += 1
            objective = details.get("objectives") or {}
            self.previous.append(dict(strategy=row["strategy"], stage=stage, failure=fail,
                                      exceeded_limits=row.get("design_limits", {}).get("failed", []),
                                      measured_drop_mv=objective.get("drop_mv"), measured_temp_c=objective.get("temp_c"),
                                      cost=row.get("disturbance", {}).get("cost")))
        self.report["rounds"][-1]["results"] = self.previous
