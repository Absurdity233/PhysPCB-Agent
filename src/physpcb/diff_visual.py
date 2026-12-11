"""Onion-Skin Surgical Structural Diff & Local Hotspot Microscope Zoom Renderer (SVG).

Proves PhysPCB-Agent's "minimal-perturbation surgical healing" guarantee visually and quantitatively:
- Dark emerald/slate: untouched original copper & components (quantified as `untouched_pct`)
- Dashed crimson: removed / shoved-from / rerouted legacy segments
- Bright amber: in-place widened power/impedance traces
- Bright cyan & gold rings: newly added opposite-layer shunts, pour bridges, PNS 45° segments & via arrays
- Automatic high-magnification local microscope zoom centered on the modified surgical zone with mm scale bar
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from physpcb.models import LAYER_TOP, MIL_TO_MM, PcbProjectModel, TrackModel, ViaModel
from physpcb.parser import parse_epcb2


@dataclass
class OnionSkinDiffResult:
    total_before_elements: int
    untouched_elements: int
    untouched_pct: float
    widened_tracks: int
    added_tracks: int
    removed_tracks: int
    added_vias: int
    moved_silks: int
    full_board_svg: str
    microscope_zoom_svg: str
    zoom_box_mil: Optional[Tuple[float, float, float, float]] = None


def _track_same(a: TrackModel, b: TrackModel) -> bool:
    return (
        a.layer_id == b.layer_id
        and abs(a.start_x - b.start_x) < 0.05
        and abs(a.start_y - b.start_y) < 0.05
        and abs(a.end_x - b.end_x) < 0.05
        and abs(a.end_y - b.end_y) < 0.05
        and abs(a.width - b.width) < 0.05
    )


def _track_only_widened(a: TrackModel, b: TrackModel) -> bool:
    return (
        a.layer_id == b.layer_id
        and abs(a.start_x - b.start_x) < 0.05
        and abs(a.start_y - b.start_y) < 0.05
        and abs(a.end_x - b.end_x) < 0.05
        and abs(a.end_y - b.end_y) < 0.05
        and abs(a.width - b.width) >= 0.05
    )


def _render_onion_svg(
    before: PcbProjectModel,
    after: PcbProjectModel,
    *,
    untouched_tracks: List[TrackModel],
    removed_tracks: List[TrackModel],
    widened_pairs: List[Tuple[TrackModel, TrackModel]],
    added_tracks: List[TrackModel],
    untouched_vias: List[ViaModel],
    added_vias: List[ViaModel],
    view_box_mil: Tuple[float, float, float, float],
    title: str,
    subtitle: str,
    svg_w: int = 760,
    svg_h: int = 380,
    show_scale_bar: bool = True,
) -> str:
    minx, miny, maxx, maxy = view_box_mil
    pl, pt, pr, pb = 24, 44, 24, 34
    pw, ph = svg_w - pl - pr, svg_h - pt - pb
    span_x = max(maxx - minx, 20.0)
    span_y = max(maxy - miny, 20.0)
    scale = min(pw / span_x, ph / span_y)
    ox = pl + (pw - span_x * scale) * 0.5
    oy = pt + (ph - span_y * scale) * 0.5

    def sx(x: float) -> float:
        return ox + (x - minx) * scale

    def sy(y: float) -> float:
        return oy + (maxy - y) * scale

    def in_view_seg(t: TrackModel) -> bool:
        m = max(t.width, 20.0)
        return not (
            max(t.start_x, t.end_x) + m < minx
            or min(t.start_x, t.end_x) - m > maxx
            or max(t.start_y, t.end_y) + m < miny
            or min(t.start_y, t.end_y) - m > maxy
        )

    def in_view_pt(x: float, y: float, r: float = 20.0) -> bool:
        return (minx - r <= x <= maxx + r) and (miny - r <= y <= maxy + r)

    parts: List[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {svg_w} {svg_h}" '
        'style="width:100%;height:auto;background:#070d19;border-radius:10px;font-family:system-ui,sans-serif;">',
        f'<text x="16" y="21" fill="#f8fafc" font-size="13" font-weight="700">{title}</text>',
        f'<text x="16" y="36" fill="#94a3b8" font-size="10.5">{subtitle}</text>',
        # Legend strip top-right
        f'<line x1="{svg_w-345}" y1="18" x2="{svg_w-330}" y2="18" stroke="#1e4d40" stroke-width="3"/>'
        f'<text x="{svg_w-326}" y="21" fill="#6ee7b7" font-size="9.5">未动原铜</text>',
        f'<line x1="{svg_w-272}" y1="18" x2="{svg_w-257}" y2="18" stroke="#f59e0b" stroke-width="3.2"/>'
        f'<text x="{svg_w-253}" y="21" fill="#fcd34d" font-size="9.5">原地加宽</text>',
        f'<line x1="{svg_w-198}" y1="18" x2="{svg_w-183}" y2="18" stroke="#38bdf8" stroke-width="3.2"/>'
        f'<text x="{svg_w-179}" y="21" fill="#7dd3fc" font-size="9.5">新增铜带/推挤</text>',
        f'<line x1="{svg_w-102}" y1="18" x2="{svg_w-87}" y2="18" stroke="#f43f5e" stroke-width="2" stroke-dasharray="3,2"/>'
        f'<text x="{svg_w-83}" y="21" fill="#fda4af" font-size="9.5">替换旧段</text>',
        f'<defs><clipPath id="clip_{abs(hash(title)) % 99999}"><rect x="{pl}" y="{pt}" width="{pw}" height="{ph}" rx="6"/></clipPath></defs>',
        f'<g clip-path="url(#clip_{abs(hash(title)) % 99999})">',
        f'<rect x="{pl}" y="{pt}" width="{pw}" height="{ph}" fill="#0b1324" stroke="#1e293b" stroke-width="1"/>',
    ]

    # 1. Board outline
    if len(after.board_outline) >= 3:
        bpts = " ".join(f"{sx(x):.1f},{sy(y):.1f}" for x, y in after.board_outline)
        parts.append(f'<polygon points="{bpts}" fill="#0d1929" stroke="#334155" stroke-width="1.2"/>')

    # 2. Pads (faint context layer so surgical edits have exact spatial reference)
    for pad in after.all_pads():
        if not in_view_pt(pad.x, pad.y, max(pad.width, pad.height)):
            continue
        pw_px = max(pad.width * scale, 1.8)
        ph_px = max(pad.height * scale, 1.8)
        parts.append(
            f'<rect x="{sx(pad.x)-pw_px/2:.1f}" y="{sy(pad.y)-ph_px/2:.1f}" '
            f'width="{pw_px:.1f}" height="{ph_px:.1f}" rx="1" fill="#1e293b" stroke="#334155" stroke-width="0.6"/>'
        )

    # 3. Untouched tracks (calm dark emerald -> visually proves minimal perturbation!)
    for tr in untouched_tracks:
        if not in_view_seg(tr):
            continue
        sw = max(tr.width * scale, 1.0)
        parts.append(
            f'<line x1="{sx(tr.start_x):.1f}" y1="{sy(tr.start_y):.1f}" x2="{sx(tr.end_x):.1f}" y2="{sy(tr.end_y):.1f}" '
            f'stroke="#134e4a" stroke-opacity="0.72" stroke-width="{sw:.1f}" stroke-linecap="round"/>'
        )

    for v in untouched_vias:
        if not in_view_pt(v.x, v.y, v.via_diameter):
            continue
        r = max(v.via_diameter * 0.5 * scale, 1.2)
        parts.append(f'<circle cx="{sx(v.x):.1f}" cy="{sy(v.y):.1f}" r="{r:.1f}" fill="#134e4a" fill-opacity="0.65"/>')

    # 4. Removed / replaced / shoved-from old segments (dashed crimson ghost)
    for tr in removed_tracks:
        if not in_view_seg(tr):
            continue
        sw = max(tr.width * scale, 1.8)
        parts.append(
            f'<line x1="{sx(tr.start_x):.1f}" y1="{sy(tr.start_y):.1f}" x2="{sx(tr.end_x):.1f}" y2="{sy(tr.end_y):.1f}" '
            f'stroke="#f43f5e" stroke-opacity="0.88" stroke-width="{sw:.1f}" stroke-dasharray="5,3" stroke-linecap="round"/>'
        )

    # 5. Widened in-place traces (bright amber + old centerline ghost)
    for old_t, new_t in widened_pairs:
        if not in_view_seg(new_t):
            continue
        sw_new = max(new_t.width * scale, 2.5)
        sw_old = max(old_t.width * scale, 1.0)
        parts.append(
            f'<line x1="{sx(new_t.start_x):.1f}" y1="{sy(new_t.start_y):.1f}" x2="{sx(new_t.end_x):.1f}" y2="{sy(new_t.end_y):.1f}" '
            f'stroke="#f59e0b" stroke-opacity="0.88" stroke-width="{sw_new:.1f}" stroke-linecap="round"/>'
        )
        parts.append(
            f'<line x1="{sx(old_t.start_x):.1f}" y1="{sy(old_t.start_y):.1f}" x2="{sx(old_t.end_x):.1f}" y2="{sy(old_t.end_y):.1f}" '
            f'stroke="#fef3c7" stroke-opacity="0.65" stroke-width="{sw_old:.1f}" stroke-dasharray="3,2"/>'
        )

    # 6. Newly added tracks (shunts, pour bridges, PNS 45° segments, A* detours -> bright cyan)
    for tr in added_tracks:
        if not in_view_seg(tr):
            continue
        sw = max(tr.width * scale, 2.4)
        col = "#38bdf8" if tr.layer_id == LAYER_TOP else "#22d3ee"
        parts.append(
            f'<line x1="{sx(tr.start_x):.1f}" y1="{sy(tr.start_y):.1f}" x2="{sx(tr.end_x):.1f}" y2="{sy(tr.end_y):.1f}" '
            f'stroke="{col}" stroke-opacity="0.92" stroke-width="{sw:.1f}" stroke-linecap="round"/>'
        )

    # 7. Newly added vias (bright gold rings with dark drill hole)
    for v in added_vias:
        if not in_view_pt(v.x, v.y, v.via_diameter):
            continue
        r_out = max(v.via_diameter * 0.5 * scale, 3.0)
        r_in = max(v.hole_diameter * 0.5 * scale, 1.3)
        parts.append(f'<circle cx="{sx(v.x):.1f}" cy="{sy(v.y):.1f}" r="{r_out:.1f}" fill="#facc15" stroke="#fff" stroke-width="0.9"/>')
        parts.append(f'<circle cx="{sx(v.x):.1f}" cy="{sy(v.y):.1f}" r="{r_in:.1f}" fill="#070d19"/>')

    parts.append("</g>")

    # Scale bar in mm (bottom-left)
    if show_scale_bar:
        target_bar_px = 90.0
        raw_mm = (target_bar_px / max(scale, 1e-6)) * MIL_TO_MM
        nice_mm = min((0.5, 1.0, 2.0, 5.0, 10.0, 20.0, 50.0), key=lambda m: abs(m - raw_mm))
        bar_px = (nice_mm / MIL_TO_MM) * scale
        bx0, by0 = pl + 10.0, svg_h - 14.0
        parts.append(f'<line x1="{bx0:.1f}" y1="{by0:.1f}" x2="{bx0+bar_px:.1f}" y2="{by0:.1f}" stroke="#e2e8f0" stroke-width="2.2"/>')
        parts.append(f'<line x1="{bx0:.1f}" y1="{by0-4:.1f}" x2="{bx0:.1f}" y2="{by0+4:.1f}" stroke="#e2e8f0" stroke-width="1.6"/>')
        parts.append(f'<line x1="{bx0+bar_px:.1f}" y1="{by0-4:.1f}" x2="{bx0+bar_px:.1f}" y2="{by0+4:.1f}" stroke="#e2e8f0" stroke-width="1.6"/>')
        parts.append(f'<text x="{bx0+bar_px+7:.1f}" y="{by0+3.5:.1f}" fill="#cbd5e1" font-size="10">{nice_mm:g} mm</text>')

    parts.append("</svg>")
    return "".join(parts)


def build_onion_skin_diff(
    before_proj_or_path: PcbProjectModel | str | Path,
    after_proj_or_path: PcbProjectModel | str | Path,
) -> OnionSkinDiffResult:
    """Compute structural before/after onion-skin diff & local microscope zoom SVGs."""
    before = parse_epcb2(before_proj_or_path) if not isinstance(before_proj_or_path, PcbProjectModel) else before_proj_or_path
    after = parse_epcb2(after_proj_or_path) if not isinstance(after_proj_or_path, PcbProjectModel) else after_proj_or_path

    untouched_tracks: List[TrackModel] = []
    removed_tracks: List[TrackModel] = []
    widened_pairs: List[Tuple[TrackModel, TrackModel]] = []
    added_tracks: List[TrackModel] = []

    for tid, bt in before.tracks.items():
        at = after.tracks.get(tid)
        if at is None:
            removed_tracks.append(bt)
        elif _track_same(bt, at):
            untouched_tracks.append(at)
        elif _track_only_widened(bt, at):
            widened_pairs.append((bt, at))
        else:
            removed_tracks.append(bt)
            added_tracks.append(at)

    for tid, at in after.tracks.items():
        if tid not in before.tracks:
            added_tracks.append(at)

    untouched_vias: List[ViaModel] = []
    added_vias: List[ViaModel] = []
    for vid, av in after.vias.items():
        bv = before.vias.get(vid)
        if bv is not None and abs(bv.x - av.x) < 0.05 and abs(bv.y - av.y) < 0.05:
            untouched_vias.append(av)
        else:
            added_vias.append(av)

    moved_silks = 0
    for sid, bs in before.silk_texts.items():
        as_ = after.silk_texts.get(sid)
        if as_ is None or abs(bs.x - as_.x) > 0.1 or abs(bs.y - as_.y) > 0.1:
            moved_silks += 1

    total_before = max(len(before.tracks) + len(before.vias), 1)
    untouched_cnt = len(untouched_tracks) + len(untouched_vias)
    untouched_pct = round(min(100.0, untouched_cnt / total_before * 100.0), 1)

    # Full board bounding box
    all_x: List[float] = [p[0] for p in after.board_outline]
    all_y: List[float] = [p[1] for p in after.board_outline]
    for tr in list(after.tracks.values()) + removed_tracks:
        all_x.extend([tr.start_x, tr.end_x])
        all_y.extend([tr.start_y, tr.end_y])
    for v in after.vias.values():
        all_x.append(v.x)
        all_y.append(v.y)
    if not all_x:
        all_x, all_y = [0.0, 1000.0], [0.0, 1000.0]
    full_box = (min(all_x) - 35.0, min(all_y) - 35.0, max(all_x) + 35.0, max(all_y) + 35.0)

    subtitle = (
        f"最小扰动证明：{untouched_pct:.1f}% 原铜未动 ｜ 原地加宽 {len(widened_pairs)} 段 ｜ "
        f"新增走线/跨桥 {len(added_tracks)} 段 ｜ 替换旧段 {len(removed_tracks)} 段 ｜ 新增过孔 {len(added_vias)} 颗 ｜ 丝印避让 {moved_silks} 处"
    )
    full_svg = _render_onion_svg(
        before,
        after,
        untouched_tracks=untouched_tracks,
        removed_tracks=removed_tracks,
        widened_pairs=widened_pairs,
        added_tracks=added_tracks,
        untouched_vias=untouched_vias,
        added_vias=added_vias,
        view_box_mil=full_box,
        title="全板洋葱皮微创差异图（Onion-Skin Surgical Diff）",
        subtitle=subtitle,
    )

    # Local surgical microscope zoom box focused tightly around modified copper elements
    mod_x: List[float] = []
    mod_y: List[float] = []
    for _, nt in widened_pairs:
        mod_x.extend([nt.start_x, nt.end_x])
        mod_y.extend([nt.start_y, nt.end_y])
    for tr in added_tracks + removed_tracks:
        mod_x.extend([tr.start_x, tr.end_x])
        mod_y.extend([tr.start_y, tr.end_y])
    for v in added_vias:
        mod_x.append(v.x)
        mod_y.append(v.y)

    zoom_box: Optional[Tuple[float, float, float, float]] = None
    zoom_svg = ""
    if mod_x:
        mx0, mx1 = min(mod_x), max(mod_x)
        my0, my1 = min(mod_y), max(mod_y)
        pad = max(80.0, 0.22 * max(mx1 - mx0, my1 - my0))
        zoom_box = (mx0 - pad, my0 - pad, mx1 + pad, my1 + pad)
        zoom_svg = _render_onion_svg(
            before,
            after,
            untouched_tracks=untouched_tracks,
            removed_tracks=removed_tracks,
            widened_pairs=widened_pairs,
            added_tracks=added_tracks,
            untouched_vias=untouched_vias,
            added_vias=added_vias,
            view_box_mil=zoom_box,
            title="局部微创手术区高倍显微放大（Surgical Microscope Zoom）",
            subtitle=f"自动聚焦改动铜区 ({(mx1-mx0)*MIL_TO_MM:.1f} × {(my1-my0)*MIL_TO_MM:.1f} mm) · 含焊盘参照与物理毫米刻度尺",
        )

    return OnionSkinDiffResult(
        total_before_elements=total_before,
        untouched_elements=untouched_cnt,
        untouched_pct=untouched_pct,
        widened_tracks=len(widened_pairs),
        added_tracks=len(added_tracks),
        removed_tracks=len(removed_tracks),
        added_vias=len(added_vias),
        moved_silks=moved_silks,
        full_board_svg=full_svg,
        microscope_zoom_svg=zoom_svg,
        zoom_box_mil=zoom_box,
    )
