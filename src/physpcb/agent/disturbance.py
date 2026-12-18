"""Compare manufactured copper coverage by net and layer, independent of record IDs."""
from collections import Counter, defaultdict
import math

import shapely as shp

from physpcb.agent.delivery_policy import is_offline_compliant
from physpcb.copper import CopperModel
from physpcb.models import MIL_TO_MM


def _drills(board):
    return Counter((v.net_name, v.x, v.y, v.hole_diameter, v.via_diameter, v.via_type)
                   for v in board.vias.values())


def _tracks(board):
    return Counter((t.net_name, t.layer_id, *sorted(((t.start_x,t.start_y), (t.end_x,t.end_y))), t.width)
                   for t in board.tracks.values())


def _coverage(board, model=None):
    groups = defaultdict(list)
    for item in (model or CopperModel(board)).items:
        groups[item.net_name, item.layer_id].append(item.shape)
    return {key: shp.union_all(shapes) for key, shapes in groups.items()}


class Reference:
    """Reusable baseline. Area is summed over copper layers, without the barrel walls."""

    def __init__(self, board, model=None):
        self.board = board
        self.coverage = _coverage(board, model)
        self.area = math.fsum(s.area for s in self.coverage.values()) * MIL_TO_MM**2

    def measure(self, after, model=None):
        before = self.board
        if before.pcb_doc_uuid != after.pcb_doc_uuid:
            raise ValueError("Cannot compare different PCB documents")
        old = self.coverage
        new = old if after is before else _coverage(after, model)
        def delta(a, b):
            areas = [shape.difference(b[k]).area if k in b else shape.area for k,shape in a.items()
                     if shape is not b.get(k)]
            return math.fsum(areas) * MIL_TO_MM**2

        added, removed = delta(new, old), delta(old, new)
        a, b = _drills(before), _drills(after)
        vias = sum((a-b).values()) + sum((b-a).values())
        ta, tb = _tracks(before), _tracks(after)
        tracks = max(sum((ta-tb).values()), sum((tb-ta).values()))
        ca, cb = before.components, after.components
        moved = assembly = len(ca.keys() ^ cb.keys())
        travel = 0.
        def part(c):
            return (c.value, c.footprint_uuid, c.device_uuid, c.attrs.get("Value"),
                    c.attrs.get("Add into BOM", "yes"), c.attrs.get("PhysPCB DNP", "no"))
        for key in sorted(ca.keys() & cb.keys()):
            u, v = ca[key], cb[key]
            distance = math.hypot(u.x-v.x, u.y-v.y) * MIL_TO_MM
            travel += distance
            moved += int(bool(distance or (u.angle-v.angle)%360 or u.layer_id != v.layer_id))
            assembly += int(part(u) != part(v))
        silk = sum(before.silk_texts.get(key) != after.silk_texts.get(key)
                   for key in before.silk_texts.keys() | after.silk_texts.keys())
        # Explicit engineering preferences, not a manufacturing cost estimate.
        cost = added + 2*removed + vias + 5*moved + travel + 2*assembly + 0.1*silk
        return dict(cost=round(cost, 8), original_copper_mm2=round(self.area, 8),
                    changed_copper_mm2=round(added+removed, 8), removed_copper_mm2=round(removed, 8),
                    added_copper_mm2=round(added, 8), via_changes=vias, changed_tracks=tracks,
                    moved_components=moved, displacement_mm=round(travel, 8),
                    assembly_changes=assembly, silk_changes=silk,
                    retained_pct=round(100*max(0, 1-removed/self.area), 7) if self.area else None)


def measure(before, after):
    return Reference(before).measure(after)


def compliant(row):
    return is_offline_compliant(row, require_file_verified=True)


def rank_compliant(row, spec):
    obj = row["objectives"]
    utilization = max(
        obj["drop_mv"] / spec.max_drop_mv,
        obj["temp_c"] / spec.max_temp_rise_c,
        obj.get("pdn_ratio", 0.0),
    )
    return (row["disturbance"]["cost"], utilization, row["edits"], row["id"])


def select(rows, origin, spec):
    """Require all limits first, then minimize physical changes, then maximize margin."""
    safe = [row for row in rows if compliant(row)]
    ranked = sorted(safe, key=lambda row: rank_compliant(row, spec))

    advice = []
    if origin in safe:
        chosen = origin
        outcome, reason = "ALREADY_COMPLIANT", "原板已满足全部必检工况，保留原设计"
    elif ranked:
        chosen = ranked[0]
        outcome, reason = "REPAIRED", "先满足全部必检条件，再选择扰动代价最低的已验证方案"
    else:
        chosen = origin
        outcome, reason = "REFUSED", "本次预算内未找到通过全部必检条件的方案，保留原板"
        cs = origin["corners"]
        if any(row.get("design_limits", {}).get("failed") for row in rows):
            advice.append("检查各候选的最差工况裕量、改铜面积和过孔变动数，优先在预算内调整走廊或分流位置。")
        if any(not c["verified"] for c in cs):
            advice.append("核对供电和回流焊盘、铜区连通性及网格收敛记录。")
        if any(c["element_violations"] or not c["within_limits"] for c in cs):
            advice.append("核对持续与脉冲载流要求，评估加厚铜箔或为分流过孔预留空间。")
        if any(c.get("return_path_violations", 0) for c in cs):
            advice.append("先消除关键信号跨参考地分割或悬空地孤岛等必检回流违规，补打近端回流过孔后再复验。")
        if any(c["dfm"] or c["impedance"] for c in cs):
            advice.append("先处理原有间距、丝印和受控阻抗违规，再复算制造公差。")
        if any(not p["passed"] for c in cs for p in c.get("pair_checks", ())):
            advice.append("查看差分对各工况的参考地缺口、超限与无法估算的平行段，复核引出位置和叠层。")
        if any(c.get("pdn_passed") is False for c in cs) or (
                origin.get("pdn_required") and not origin.get("pdn_verified")):
            advice.append("核对参考地和去耦焊位，按最差频段复核电容与回流路径。")
        if any("lock" in r.lower() or "锁" in r for row in rows for r in row["reasons"]):
            advice.append("受锁区约束，建议在锁区外预留绕行走廊。")
        if not advice:
            advice.append("复核锁区、可用走廊及搜索预算，保留受保护的网络连接。")
    previous, current = origin.get("objectives", {}), chosen.get("objectives", {})
    benefit = {k: previous[k]-current[k] for k in ("drop_mv","temp_c","pdn_ratio")
               if k in previous and k in current}
    return chosen, dict(outcome=outcome, reason=reason, advice=advice, benefit=benefit,
                        feasible=[r["id"] for r in ranked],
                        scope="verified_candidates", disturbance=chosen["disturbance"])
