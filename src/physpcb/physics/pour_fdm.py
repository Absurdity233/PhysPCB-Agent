"""Engine 1B: 2D Continuous Irregular Copper Pour Finite-Difference (FDM) Electro-Thermal PDE Solver.

Discretizes arbitrary irregular/cutout copper pours (.epcb2 POUR/POURED polygons)
into an active 2D finite-difference grid and solves:
1. Electrical potential PDE:  div(sigma * t * grad(V)) = -j_z   (via scipy.sparse spsolve)
2. Current density vector:    J(x,y) = -sigma * grad(V)         [A/mm^2]
3. 2D steady-state heat PDE:  -k_eff * t * laplacian(T) + 2*h*(T - T_amb) = q_joule + q_comp

Detects copper necking / current crowding hotspots (e.g. plane cut by via rows or slots)
and renders a true 2D pixel-grid thermal & current-density field SVG overlay.
"""

from __future__ import annotations

import math
import warnings
from collections.abc import Sequence
from dataclasses import dataclass, field
from html import escape
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from scipy.sparse import csc_matrix, diags, lil_matrix
from scipy.sparse.csgraph import connected_components
from scipy.sparse.linalg import MatrixRankWarning, splu, spsolve
from shapely import contains_xy as shapely_contains_xy
from shapely import covers, linestrings
from shapely.geometry import LineString, Point
from shapely.geometry.base import BaseGeometry
from shapely.ops import nearest_points, unary_union

from physpcb.copper import CopperModel, pad_shape, region_shape, solid_components
from physpcb.models import LAYER_MULTI, PcbProjectModel, PhysicsFinding, PowerEndpoint
from physpcb.physics.ir_drop import (
    ALPHA_CU,
    OZ_TO_M,
    RHO_CU_20C,
    _color_for_ratio,
    track_resistance_ohm,
    via_resistance_ohm,
)
from physpcb.physics.normalization import normalize_tracks, redundant_contacts
from physpcb.physics.stackup import copper_depths

K_CU_W_MK = 385.0  # Thermal conductivity of copper [W/(m*K)]
H_CONV_W_M2K = 14.0  # Natural convection + radiation heat transfer coeff per face [W/(m^2*K)]
RHO_CU_KG_M3 = 8960.0  # Copper density [kg/m^3]
CP_CU_J_KGK = 385.0  # Copper specific heat [J/(kg*K)]
RHO_FR4_KG_M3 = 1850.0
CP_FR4_J_KGK = 1150.0
MIL_TO_M = 2.54e-5


@dataclass
class PourFdmResult:
    net_name: str
    layer_id: int
    copper_oz: float
    grid_step_mil: float
    active_cells: int
    max_drop_mv: Optional[float]
    peak_current_density_a_mm2: Optional[float]
    peak_temp_rise_c: Optional[float]
    hotspot_xy_mil: Optional[Tuple[float, float]]
    findings: List[PhysicsFinding] = field(default_factory=list)
    field_svg: str = ""
    pde_constants: Dict[str, Any] = field(
        default_factory=lambda: {
            "rho_cu_20c_ohm_m": RHO_CU_20C,
            "k_cu_w_mk": K_CU_W_MK,
            "h_conv_w_m2k": H_CONV_W_M2K,
        }
    )
    verified: bool = True
    endpoints: List[PowerEndpoint] = field(default_factory=list)


def _build_pour_geometry(
    project: PcbProjectModel, net_name: str, layer_id: Optional[int] = None,
) -> Tuple[Optional[BaseGeometry], int]:
    """Build the field domain from the same actual copper contours as DC IR."""
    layers = sorted({p.layer_id for group in (project.pours, project.fill_regions)
                     for p in group.values() if p.net_name == net_name})
    resolved_layer = layer_id if layer_id is not None else (layers[0] if layers else 1)
    regions = [region_shape(p) for group in (project.pours, project.fill_regions)
               for p in group.values() if p.net_name == net_name and p.layer_id == resolved_layer]
    geometry = unary_union(regions)
    return (None if geometry.is_empty else geometry), resolved_layer


def _sheet_islands(copper: CopperModel, net: str, layer: int) -> list[BaseGeometry]:
    """Merge only contacting regions on this sheet, before adding bridges."""
    remaining = {i for i, item in enumerate(copper.items) if item.net_name == net
                 and item.layer_id == layer and item.kind in {"POUR", "FILL"}}
    islands = []
    while remaining:
        group = [remaining.pop()]
        for i in group:
            adjacent = remaining.intersection(copper.neighbors[i])
            remaining.difference_update(adjacent)
            group.extend(adjacent)
        islands.extend(solid_components(unary_union([copper.items[i].shape for i in group])))
    return islands


def unverified_pour_fdm(
    net_name: str,
    reason: str,
    *,
    layer_id: int = 1,
    copper_oz: float = 1.0,
    endpoints: Sequence[PowerEndpoint] = (),
) -> PourFdmResult:
    return PourFdmResult(
        net_name=net_name,
        layer_id=layer_id,
        copper_oz=copper_oz,
        grid_step_mil=0.0,
        active_cells=0,
        max_drop_mv=None,
        peak_current_density_a_mm2=None,
        peak_temp_rise_c=None,
        hotspot_xy_mil=None,
        findings=[PhysicsFinding(
            finding_id=f"POUR_FDM_{net_name}_L{layer_id}_UNVERIFIED",
            engine="IR_DROP",
            severity="CRITICAL",
            code="POUR_FDM_UNVERIFIED",
            title=f"覆铜 {net_name}(L{layer_id}) 电热未验证：{reason}",
            net_name=net_name,
            evidence=reason,
        )],
        verified=False,
        endpoints=list(endpoints),
    )


def _render_fdm_svg(
    copper_geom: Any,
    xs: np.ndarray,
    ys: np.ndarray,
    cell_mask: np.ndarray,
    j_grid: np.ndarray,
    t_grid: np.ndarray,
    grid_step_mil: float,
    net_name: str,
    layer_id: int,
    max_drop_mv: float,
    peak_j: float,
    peak_dt: float,
    hotspot_xy: Tuple[float, float],
    bridges: Optional[List[Tuple[Tuple[float, float], Tuple[float, float], float]]] = None,
) -> str:
    minx, miny, maxx, maxy = copper_geom.bounds
    pad = 40.0
    x0, x1 = minx - pad, maxx + pad
    y0, y1 = miny - pad, maxy + pad
    svg_w, svg_h = 720, 400
    pl, pt, pr, pb = 28, 42, 28, 44
    scale = min((svg_w - pl - pr) / max(x1 - x0, 10.0), (svg_h - pt - pb) / max(y1 - y0, 10.0))

    def tx(x: float) -> float:
        return pl + (x - x0) * scale

    def ty(y: float) -> float:
        return svg_h - pb - (y - y0) * scale

    cw = grid_step_mil * scale + 0.6
    ch = grid_step_mil * scale + 0.6
    j_denom = max(peak_j, 20.0)

    parts: List[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {svg_w} {svg_h}" '
        'style="width:100%;height:auto;background:#0f172a;border-radius:10px;font-family:system-ui,sans-serif;">',
        f'<text x="20" y="26" fill="#f8fafc" font-size="13.5" font-weight="600">'
        f'2D Copper Pour FDM Field ({escape(net_name)} L{layer_id}) | Drop: {max_drop_mv:.1f} mV | '
        f'Peak J: {peak_j:.1f} A/mm² | Peak dT: +{peak_dt:.1f} °C</text>',
    ]

    ny, nx = cell_mask.shape
    for iy in range(ny):
        for ix in range(nx):
            if not cell_mask[iy, ix]:
                continue
            ratio = float(j_grid[iy, ix]) / j_denom
            col = _color_for_ratio(ratio)
            rx = tx(float(xs[ix]) - grid_step_mil / 2.0)
            ry = ty(float(ys[iy]) + grid_step_mil / 2.0)
            parts.append(f'<rect x="{rx:.1f}" y="{ry:.1f}" width="{cw:.1f}" height="{ch:.1f}" fill="{col}" opacity="0.92"/>')

    # Draw coupled opposite-layer bridging straps (if any)
    for (p0, p1, bw_mil) in (bridges or []):
        sw = max(3.5, bw_mil * scale * 0.55)
        parts.append(
            f'<line x1="{tx(p0[0]):.1f}" y1="{ty(p0[1]):.1f}" x2="{tx(p1[0]):.1f}" y2="{ty(p1[1]):.1f}" '
            f'stroke="#38bdf8" stroke-width="{sw:.1f}" stroke-dasharray="7,4" stroke-linecap="round" opacity="0.88"/>'
            f'<circle cx="{tx(p0[0]):.1f}" cy="{ty(p0[1]):.1f}" r="4.5" fill="#e0f2fe" stroke="#0284c7" stroke-width="1.4"/>'
            f'<circle cx="{tx(p1[0]):.1f}" cy="{ty(p1[1]):.1f}" r="4.5" fill="#e0f2fe" stroke="#0284c7" stroke-width="1.4"/>'
        )

    # Hotspot crosshair callout
    hx, hy = hotspot_xy
    parts.append(
        f'<circle cx="{tx(hx):.1f}" cy="{ty(hy):.1f}" r="11" fill="none" stroke="#ffffff" stroke-width="2" stroke-dasharray="3,2"/>'
        f'<text x="{tx(hx)+14:.1f}" y="{ty(hy)+4:.1f}" fill="#fef08a" font-size="11" font-weight="700">'
        f'NECK HOTSPOT: {peak_j:.1f} A/mm² (+{peak_dt:.1f}°C)</text>'
    )

    # Legend bar
    bx, by, bw = 20, svg_h - 22, 200
    for i in range(20):
        parts.append(f'<rect x="{bx + i*(bw/20):.1f}" y="{by}" width="{bw/20+0.5:.1f}" height="8" fill="{_color_for_ratio(i/19.0)}"/>')
    parts.append(f'<text x="{bx}" y="{by-4}" fill="#94a3b8" font-size="10">0 A/mm²</text>')
    parts.append(f'<text x="{bx+bw-48}" y="{by-4}" fill="#fca5a5" font-size="10">{j_denom:.0f} A/mm²</text>')
    parts.append(f'<text x="240" y="{by+7}" fill="#94a3b8" font-size="10">2D Sparse FDM Laplace/Poisson PDE (grid={grid_step_mil:.0f} mil)</text>')
    parts.append("</svg>")
    return "".join(parts)


def solve_pour_fdm_2d(
    project: PcbProjectModel,
    *,
    net_name: str,
    source_xy: Optional[Tuple[float, float]] = None,
    loads: Optional[List[Dict[str, Any]]] = None,
    endpoints: Optional[Sequence[PowerEndpoint]] = None,
    layer_id: Optional[int] = None,
    copper_oz: Optional[float] = None,
    target_grid_cells: int = 1600,
    max_j_a_mm2: float = 35.0,
    max_drop_mv: float = 40.0,
    max_temp_rise_c: float = 30.0,
    copper: CopperModel | None = None,
) -> PourFdmResult:
    """Solve 2D coupled electrical potential & thermal conduction PDE on irregular copper pours."""
    result, _ = _solve_pour_fields(
        project,
        net_name=net_name,
        source_xy=source_xy,
        loads=loads,
        endpoints=endpoints,
        layer_id=layer_id,
        copper_oz=copper_oz,
        target_grid_cells=target_grid_cells,
        max_j_a_mm2=max_j_a_mm2,
        max_drop_mv=max_drop_mv,
        max_temp_rise_c=max_temp_rise_c,
        render_field=True,
        copper=copper,
    )
    return result


@dataclass
class _ThermalField:
    conductance: csc_matrix
    heat_w: np.ndarray
    cell_area_m2: float
    copper_thickness_m: float
    heat_loss_w_k: float
    sheet_cells: int


def _solve_pour_fields(
    project: PcbProjectModel,
    *,
    net_name: str,
    source_xy: Optional[Tuple[float, float]],
    loads: Optional[List[Dict[str, Any]]],
    endpoints: Optional[Sequence[PowerEndpoint]],
    layer_id: Optional[int],
    copper_oz: Optional[float],
    target_grid_cells: int,
    max_j_a_mm2: float = 35.0,
    max_drop_mv: float = 40.0,
    max_temp_rise_c: float = 30.0,
    render_field: bool = False,
    copper: CopperModel | None = None,
) -> Tuple[PourFdmResult, Optional[_ThermalField]]:
    oz = project.copper_oz if copper_oz is None else copper_oz
    terminal_list = list(endpoints or ())
    resolved_layer = layer_id if layer_id is not None else 1

    def fail(reason: str) -> Tuple[PourFdmResult, None]:
        return unverified_pour_fdm(
            net_name, reason, layer_id=resolved_layer, copper_oz=oz, endpoints=terminal_list,
        ), None

    if layer_id is None:
        pour_layers = {
            p.layer_id for group in (project.pours, project.fill_regions)
            for p in group.values() if p.net_name == net_name
        }
        source_layers = {terminal.layer_id for terminal in terminal_list if terminal.role == "source"}
        source_pour_layers = pour_layers & source_layers
        if len(source_pour_layers) == 1:
            resolved_layer = next(iter(source_pour_layers))
        elif len(pour_layers) == 1:
            resolved_layer = next(iter(pour_layers))
        elif len(pour_layers) > 1:
            return fail("目标网具有多层覆铜，请指定用于电热验证的目标层")
    normalized = normalize_tracks(project, net_name)
    if normalized is not project:
        project, copper = normalized, None
    model = copper if copper is not None else CopperModel(project)
    copper_islands = _sheet_islands(model, net_name, resolved_layer)
    if not copper_islands:
        return fail("缺少可验证的已铺铜几何")
    copper_geom = unary_union(copper_islands)
    if not math.isfinite(oz) or oz <= 0:
        return fail("铜厚必须为有限正数")
    if not all(math.isfinite(limit) and limit > 0 for limit in (max_drop_mv, max_j_a_mm2, max_temp_rise_c)):
        return fail("压降、电流密度和温升上限必须为有限正数")

    thick_m = oz * OZ_TO_M
    r_sheet = RHO_CU_20C / thick_m  # Ohm / square
    g_sheet = 1.0 / r_sheet  # Siemens * square

    minx, miny, maxx, maxy = copper_geom.bounds
    span_x = max(maxx - minx, 20.0)
    span_y = max(maxy - miny, 20.0)
    step = max(8.0, min(40.0, math.sqrt((span_x * span_y) / max(target_grid_cells, 200))))
    step = round(step, 1)

    xs = np.arange(minx + step / 2.0, maxx, step)
    ys = np.arange(miny + step / 2.0, maxy, step)
    nx, ny = len(xs), len(ys)
    if nx < 2 or ny < 2:
        return fail("覆铜尺寸不足，无法建立有效网格")

    xx, yy = np.meshgrid(xs, ys)
    labels = np.full((ny, nx), -1, dtype=int)
    for island_index, island in enumerate(copper_islands):
        labels[shapely_contains_xy(island, xx, yy)] = island_index
    cell_mask = labels >= 0
    cell_id = np.full((ny, nx), -1, dtype=int)
    active_coords: List[Tuple[int, int, float, float]] = []

    ys_idx, xs_idx = np.nonzero(cell_mask)
    for idx, (iy_np, ix_np) in enumerate(zip(ys_idx, xs_idx)):
        iy, ix = int(iy_np), int(ix_np)
        cell_id[iy, ix] = idx
        active_coords.append((iy, ix, float(xs[ix]), float(ys[iy])))

    n_active = len(active_coords)
    if n_active < 4:
        return fail("覆铜有效单元不足")

    coords = np.asarray([(x, y) for _, _, x, y in active_coords])
    island_labels = labels[cell_mask]

    def contact_cells(contact: BaseGeometry) -> List[int]:
        if contact.is_empty:
            return []
        return np.flatnonzero(shapely_contains_xy(contact, coords[:, 0], coords[:, 1])).tolist()

    def point_contact(xy: Tuple[float, float]) -> List[int]:
        if len(xy) != 2 or not all(map(math.isfinite, xy)):
            return []
        point = Point(xy)
        islands_at_point = [index for index, island in enumerate(copper_islands) if island.covers(point)]
        if len(islands_at_point) != 1:
            return []
        island_index = islands_at_point[0]
        hits = contact_cells(point.buffer(42.0))
        hits = [cell for cell in hits if island_labels[cell] == island_index]
        if not hits:
            return []
        rays = linestrings(np.stack([np.broadcast_to(xy, (len(hits), 2)), coords[hits]], axis=1))
        visible = covers(copper_islands[island_index], rays) | np.all(coords[hits] == xy, axis=1)
        return [cell for cell, covered in zip(hits, visible) if covered]

    pads_by_id = {pad.pad_id: pad for pad in project.all_pads() if pad.net_name == net_name}

    def endpoint_cells(terminal: PowerEndpoint) -> List[int]:
        if not terminal.pad_id:
            return point_contact(terminal.xy_mil) if terminal.layer_id == resolved_layer else []
        pad = pads_by_id.get(terminal.pad_id)
        if pad is None or (pad.layer_id != resolved_layer and (pad.layer_id != LAYER_MULTI or pad.hole_diameter <= 0)):
            return []
        return contact_cells(pad_shape(pad))

    if endpoints is None:
        try:
            if source_xy is None or len(source_xy) != 2 or not all(map(math.isfinite, source_xy)):
                return fail("缺少供电端坐标")
            terminal_list.append(PowerEndpoint("source", "供电端", tuple(source_xy), resolved_layer, 0.0))
            for index, load in enumerate(loads or (), 1):
                current = float(load.get("current_a", 0.0))
                heat = float(load.get("heat_w", 0.0))
                if not all(math.isfinite(value) and value >= 0.0 for value in (current, heat)):
                    return fail(f"负载 {index} 电流和耗散功率必须为有限非负数")
                if current == heat == 0:
                    continue
                xy = tuple(map(float, load["xy"]))
                if len(xy) != 2 or not all(map(math.isfinite, xy)):
                    return fail(f"负载 {index} 坐标无效")
                terminal_list.append(PowerEndpoint("load", str(index), xy, resolved_layer, current, heat_w=heat))
        except (KeyError, TypeError, ValueError, OverflowError):
            return fail("供电端或负载坐标无效")

    sources = [terminal for terminal in terminal_list if terminal.role == "source"]
    if len(sources) != 1:
        return fail("需要一个已解析的供电端")
    source = sources[0]
    source_xy = source.xy_mil
    src_cells = set(endpoint_cells(source))
    if not src_cells:
        return fail(f"供电端 {source.label} 未接触目标层实际覆铜或接触区域未被网格解析")

    # Verify each copper link across the full center-to-center span. A void
    # smaller than a grid interval can separate two otherwise active cells.
    sheet_edges: list[tuple[int, int, int]] = []
    for cell, (iy, ix, _, _) in enumerate(active_coords):
        if ix + 1 < nx and cell_id[iy, ix + 1] >= 0:
            sheet_edges.append((cell, int(cell_id[iy, ix + 1]), 0))
        if iy + 1 < ny and cell_id[iy + 1, ix] >= 0:
            sheet_edges.append((cell, int(cell_id[iy + 1, ix]), 1))
    if sheet_edges:
        pairs = np.asarray([edge[:2] for edge in sheet_edges])
        connected = (
            (island_labels[pairs[:, 0]] == island_labels[pairs[:, 1]])
            & covers(copper_geom, linestrings(coords[pairs]))
        )
        sheet_edges = [edge for edge, same_copper in zip(sheet_edges, connected) if same_copper]

    # Keep the selected sheet on its field mesh. Add one nodal circuit for
    # the routed copper, with contacts taken from the same graph as DC IR.
    depths = copper_depths(project, model.layers)
    drill_sizes = {("VIA", via.via_id): via.hole_diameter for via in project.vias.values()}
    drill_sizes.update({("PAD", pad.pad_id): pad.hole_diameter for pad in pads_by_id.values()})
    widths = {tr.line_id: tr.width for tr in project.tracks.values() if tr.net_name == net_name}
    axes = {i: LineString(model.track_ends[item.element_id]) for i, item in enumerate(model.items)
            if item.kind == "TRACK" and item.net_name == net_name}
    contacts: dict[int, dict[float, int]] = {i: {} for i in axes}
    keys: dict[tuple, int] = {}
    links: List[Tuple[int, int, float]] = []
    segments: list[tuple[int, int, tuple[float, float], tuple[float, float], float]] = []

    def circuit_node(index: int, point: Point) -> int:
        if index not in axes:
            return keys.setdefault(("landing", index), n_active + len(keys))
        axis = axes[index]
        position = axis.project(point)
        xy = axis.interpolate(position)
        key = ("trace", model.components[index], model.items[index].layer_id, round(xy.x, 8), round(xy.y, 8))
        node = keys.setdefault(key, n_active + len(keys))
        contacts[index][position] = node
        return node

    # Every plated landing has one node per layer. Segmenting a bridge or
    # connecting more traces to its annulus cannot replicate its barrel.
    redundant = redundant_contacts(model, net_name)
    for idx, item in enumerate(model.items):
        if item.net_name != net_name or item.kind not in {"TRACK", "PAD", "VIA"}:
            continue
        if item.layer_id == resolved_layer and any(
            model.items[j].kind in {"POUR", "FILL"} for j in model.neighbors[idx]
        ):
            cells = contact_cells(item.shape)
            for ci in cells:
                node = circuit_node(idx, Point(coords[ci]))
                links.append((node, ci, 1e4 / len(cells)))
        for j in sorted(model.neighbors[idx]):
            other = model.items[j]
            if j <= idx or (idx, j) in redundant or other.kind not in {"TRACK", "PAD", "VIA"}:
                continue
            if item.layer_id != other.layer_id:
                span = depths.span_mm(item.layer_id, other.layer_id)
                hole = drill_sizes[(item.kind, item.element_id)]
                conductance = 1.0 / via_resistance_ohm(hole, span, 45.0)
                point_a = point_b = Point(item.xy)
            else:
                if idx in axes and j in axes:
                    point_a, point_b = nearest_points(axes[idx], axes[j])
                else:
                    point_a = point_b = Point(other.xy if idx in axes else item.xy)
                conductance = 1e4
            a, b = circuit_node(idx, point_a), circuit_node(j, point_b)
            if a != b:
                links.append((a, b, conductance))

    for idx, axis in axes.items():
        width = widths[model.items[idx].element_id]
        ports = sorted(contacts[idx].items())
        for (s0, a), (s1, b) in zip(ports, ports[1:]):
            if a == b or not width > 0:
                continue
            resistance = track_resistance_ohm(s1 - s0, width, oz, temp_c=45.0)
            links.append((a, b, 1.0 / resistance))
            p0, p1 = axis.interpolate(s0), axis.interpolate(s1)
            segments.append((a, b, (p0.x, p0.y), (p1.x, p1.y), width))

    n_total = n_active + len(keys)
    G = lil_matrix((n_total, n_total), dtype=float)
    I_vec = np.zeros(n_total, dtype=float)
    for a, b, _ in sheet_edges:
        G[a, a] += g_sheet
        G[b, b] += g_sheet
        G[a, b] -= g_sheet
        G[b, a] -= g_sheet
    for a, b, g in links:
        G[a, a] += g
        G[b, b] += g
        G[a, b] -= g
        G[b, a] -= g

    # Distribute source & load currents over realistic pad footprint areas (avoids 2D point-source singularity)
    _, component_labels = connected_components(G.tocsr(), directed=False)
    source_components = {component_labels[cell] for cell in src_cells}
    if len(source_components) != 1:
        return fail(f"供电端 {source.label} 的网格无法解析为同一导通区域")
    connected_nodes = np.flatnonzero(component_labels == next(iter(source_components)))
    source_component = set(connected_nodes)
    load_indices: List[int] = []
    comp_heat_w = np.zeros(n_active, dtype=float)
    for terminal in terminal_list:
        if terminal.role != "load":
            continue
        curr = terminal.current_a
        if not math.isfinite(curr) or curr < 0:
            return fail(f"负载 {terminal.label} 电流必须为有限非负数")
        heat = terminal.heat_w
        if not math.isfinite(heat) or heat < 0:
            return fail(f"负载 {terminal.label} 耗散功率必须为有限非负数")
        if curr == heat == 0:
            continue
        contacting = endpoint_cells(terminal)
        if not contacting:
            return fail(f"负载 {terminal.label} 未接触目标层实际覆铜或接触区域未被网格解析")
        if not source_component.issuperset(contacting):
            return fail(f"负载 {terminal.label} 所在铜岛与供电端缺少可验证的导通路径")
        l_cells = [cell for cell in contacting if cell not in src_cells]
        if not l_cells:
            return fail(f"负载 {terminal.label} 与供电端重合，当前网格无法分辨")
        if curr > 0:
            per_cell_i = curr / len(l_cells)
            for li in l_cells:
                I_vec[li] -= per_cell_i
                load_indices.append(li)
        if heat:
            per_cell_q = heat / len(l_cells)
            for li in l_cells:
                comp_heat_w[li] += per_cell_q
    if not load_indices:
        return fail("缺少正电流负载")

    # Dirichlet voltage boundary across source pad footprint (V = 0 reference; negative V = drop)
    for s_idx in src_cells:
        G[s_idx, :] = 0.0
        G[s_idx, s_idx] = 1.0
        I_vec[s_idx] = 0.0

    V = np.zeros(n_total, dtype=float)
    connected_matrix = G.tocsr()[connected_nodes, :][:, connected_nodes]
    connected_current = I_vec[connected_nodes]
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", MatrixRankWarning)
            V[connected_nodes] = spsolve(connected_matrix, connected_current)
    except (MatrixRankWarning, RuntimeError, ValueError):
        return fail("电势方程无有效解")
    if not np.isfinite(V).all():
        return fail("电势方程无有限解")
    if not np.allclose(connected_matrix @ V[connected_nodes], connected_current, rtol=1e-7, atol=1e-9):
        return fail("电势方程解未满足电流守恒")

    # Compute current density |J| [A/mm^2] and Joule heat per cell [W]
    dx_m = step * MIL_TO_M
    cell_area_m2 = dx_m * dx_m
    sigma = 1.0 / RHO_CU_20C
    j_grid = np.zeros((ny, nx), dtype=float)

    q_joule = np.zeros(n_total, dtype=float)
    for a, b, g in links:
        power = 0.5 * g * (V[a] - V[b]) ** 2
        q_joule[a] += power
        q_joule[b] += power
    gradient_sums = np.zeros((n_active, 2), dtype=float)
    gradient_counts = np.zeros((n_active, 2), dtype=int)
    for a, b, axis in sheet_edges:
        dv = float(V[b] - V[a])
        q_joule[a] += 0.5 * g_sheet * dv * dv
        q_joule[b] += 0.5 * g_sheet * dv * dv
        gradient_sums[a, axis] += abs(dv) / dx_m
        gradient_sums[b, axis] += abs(dv) / dx_m
        gradient_counts[a, axis] += 1
        gradient_counts[b, axis] += 1

    peak_j = 0.0
    hotspot_xy = source_xy
    for i, (iy, ix, cx, cy) in enumerate(active_coords):
        ex, ey = gradient_sums[i] / np.maximum(gradient_counts[i], 1)
        e_mag = math.hypot(ex, ey)
        j_a_m2 = sigma * e_mag
        j_a_mm2 = j_a_m2 * 1e-6
        j_grid[iy, ix] = j_a_mm2
        if j_a_mm2 > peak_j:
            peak_j = j_a_mm2
            hotspot_xy = (round(cx, 2), round(cy, 2))

    # 2. Solve 2D steady-state thermal conduction PDE:
    #    -k_cu * t * laplacian(dT) + 2*h_conv*(dT) = (q_joule + q_comp) / cell_area
    k_cond = K_CU_W_MK * thick_m  # thermal conductance between adjacent square cells [W/K]
    h_loss = 2.0 * H_CONV_W_M2K * cell_area_m2  # convective loss per cell [W/K]

    K_mat = lil_matrix((n_total, n_total), dtype=float)
    Q_vec = q_joule
    Q_vec[:n_active] += comp_heat_w
    for i in range(n_active):
        K_mat[i, i] += h_loss
    for a, b, _ in sheet_edges:
        K_mat[a, a] += k_cond
        K_mat[b, b] += k_cond
        K_mat[a, b] -= k_cond
        K_mat[b, a] -= k_cond

    # Use the same cross sections for heat flow and current. Only sheet
    # cells expose surface area. Bridge nodes carry no artificial heat sink.
    for a, b, g in links:
        k = K_CU_W_MK * RHO_CU_20C * (1 + ALPHA_CU * (45.0 - 20.0)) * g
        K_mat[a, a] += k
        K_mat[b, b] += k
        K_mat[a, b] -= k
        K_mat[b, a] -= k

    connected_cells = connected_nodes[connected_nodes < n_active]
    K_connected = K_mat.tocsc()[connected_nodes, :][:, connected_nodes]
    Q_vec = Q_vec[connected_nodes]
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", MatrixRankWarning)
            dT = spsolve(K_connected, Q_vec)
    except (MatrixRankWarning, RuntimeError, ValueError):
        return fail("稳态热方程无有效解")
    if not np.isfinite(dT).all():
        return fail("稳态热方程无有限解")
    if not np.allclose(K_connected @ dT, Q_vec, rtol=1e-7, atol=1e-9):
        return fail("稳态热方程解未满足热量平衡")
    temperatures = np.zeros(n_total, dtype=float)
    temperatures[connected_nodes] = dT
    t_grid = np.zeros((ny, nx), dtype=float)
    peak_dt = 0.0
    for i, (iy, ix, _, _) in enumerate(active_coords):
        val = max(0.0, float(temperatures[i]))
        t_grid[iy, ix] = val
        if val > peak_dt:
            peak_dt = val

    measured_drop_mv = max((abs(float(V[i])) * 1000.0 for i in load_indices), default=0.0)

    findings: List[PhysicsFinding] = []
    target_ids = sorted({item.element_id for item in model.items if item.kind in {"POUR", "FILL"}
                         and item.net_name == net_name and item.layer_id == resolved_layer})
    hottest_cell = int(np.argmax(temperatures[:n_active]))
    worst_load_cell = max(load_indices, key=lambda i: abs(V[i]))
    limits = [
        ("POUR_CURRENT_CROWDING", "峰值电流密度", peak_j, max_j_a_mm2, "A/mm²", hotspot_xy),
        ("POUR_FDM_VOLTAGE_DROP", "压降", measured_drop_mv, max_drop_mv, "mV", tuple(coords[worst_load_cell])),
        ("POUR_FDM_TEMPERATURE_RISE", "峰值温升", peak_dt, max_temp_rise_c, "°C", tuple(coords[hottest_cell])),
    ]
    for code, metric, value, limit, unit, location in limits:
        if value <= limit:
            continue
        findings.append(
            PhysicsFinding(
                finding_id=f"POUR_FDM_{net_name}_L{resolved_layer}_{code}",
                engine="IR_DROP",
                severity="CRITICAL" if value > limit * 1.5 else "HIGH",
                code=code,
                title=(
                    f"覆铜 {net_name}(L{resolved_layer}) {metric}超限（{value:.2f} / {limit:.2f} {unit}）"
                ),
                net_name=net_name,
                target_ids=target_ids,
                location_mil=tuple(float(value) for value in location),
                measured_value=round(value, 2),
                limit_value=limit,
                unit=unit,
                evidence=(
                    f"2D FDM PDE ({n_active} cells, step={step}mil, {oz}oz Cu): "
                    f"max_drop={measured_drop_mv:.2f}mV, peak_J={peak_j:.2f}A/mm^2, peak_dT=+{peak_dt:.2f}C"
                ),
                recommended_ops=["bridge_pour_neck", "add_via_array"],
            )
        )

    active_bridges = [(p0, p1, width) for a, b, p0, p1, width in segments if a in source_component]
    display_mask = np.zeros_like(cell_mask)
    for cell in connected_cells:
        iy, ix, _, _ = active_coords[cell]
        display_mask[iy, ix] = True
    svg = _render_fdm_svg(
        copper_geom=copper_geom,
        xs=xs,
        ys=ys,
        cell_mask=display_mask,
        j_grid=j_grid,
        t_grid=t_grid,
        grid_step_mil=step,
        net_name=net_name,
        layer_id=resolved_layer,
        max_drop_mv=measured_drop_mv,
        peak_j=peak_j,
        peak_dt=peak_dt,
        hotspot_xy=hotspot_xy,
        bridges=active_bridges,
    ) if render_field else ""

    result = PourFdmResult(
        net_name=net_name,
        layer_id=resolved_layer,
        copper_oz=oz,
        grid_step_mil=step,
        active_cells=len(connected_cells),
        max_drop_mv=round(measured_drop_mv, 2),
        peak_current_density_a_mm2=round(peak_j, 2),
        peak_temp_rise_c=round(peak_dt, 2),
        hotspot_xy_mil=hotspot_xy,
        findings=findings,
        field_svg=svg,
        endpoints=terminal_list,
    )
    result.pde_constants["copper_z_mm"] = depths.z_mm
    result.pde_constants["layer_depths_estimated"] = depths.estimated
    return result, _ThermalField(K_connected, Q_vec, cell_area_m2, thick_m, h_loss, len(connected_cells))


@dataclass
class TransientThermalResult:
    net_name: str
    pulse_duration_ms: float
    pulse_current_a: float
    time_ms: List[float]
    peak_dt_curve_c: List[float]
    peak_pulse_dt_c: float
    steady_state_dt_c: float
    thermal_time_constant_ms: float


def solve_pour_transient_thermal(
    project: PcbProjectModel,
    *,
    net_name: str,
    source_xy: Optional[Tuple[float, float]] = None,
    loads: Optional[List[Dict[str, Any]]] = None,
    endpoints: Optional[Sequence[PowerEndpoint]] = None,
    pulse_duration_ms: float = 200.0,
    n_steps: int = 20,
    copper_oz: Optional[float] = None,
    layer_id: Optional[int] = None,
    target_grid_cells: int = 900,
) -> Optional[TransientThermalResult]:
    """Solve a Crank-Nicolson transient with heat from the verified field."""
    if not math.isfinite(pulse_duration_ms) or pulse_duration_ms <= 0 or n_steps < 1:
        return None
    steady, thermal = _solve_pour_fields(
        project,
        net_name=net_name,
        source_xy=source_xy,
        loads=loads,
        endpoints=endpoints,
        copper_oz=copper_oz,
        layer_id=layer_id,
        target_grid_cells=target_grid_cells,
    )
    if thermal is None or steady.peak_temp_rise_c is None:
        return None

    # Include the thermal capacity of copper and 0.15 mm of adjacent FR-4.
    c_cell_j_k = thermal.cell_area_m2 * (
        RHO_CU_KG_M3 * CP_CU_J_KGK * thermal.copper_thickness_m
        + RHO_FR4_KG_M3 * CP_FR4_J_KGK * 0.15e-3
    )
    dt_s = pulse_duration_ms * 1e-3 / n_steps
    n_active = len(thermal.heat_w)
    capacity_values = np.zeros(n_active)
    capacity_values[:thermal.sheet_cells] = c_cell_j_k / dt_s
    capacity = diags(capacity_values, format="csc")
    lhs = (capacity + 0.5 * thermal.conductance).tocsc()
    rhs_mat = capacity - 0.5 * thermal.conductance

    temp = np.zeros(n_active, dtype=float)
    times_ms: List[float] = [0.0]
    curve_c: List[float] = [0.0]
    try:
        solver = splu(lhs)
        for step_index in range(1, n_steps + 1):
            temp = solver.solve(rhs_mat.dot(temp) + thermal.heat_w)
            if not np.isfinite(temp).all():
                return None
            times_ms.append(round(step_index * dt_s * 1e3, 2))
            curve_c.append(round(max(0.0, float(np.max(temp[:thermal.sheet_cells]))), 3))
    except (RuntimeError, ValueError):
        return None

    total_current = sum(terminal.current_a for terminal in steady.endpoints if terminal.role == "load")
    return TransientThermalResult(
        net_name=net_name,
        pulse_duration_ms=pulse_duration_ms,
        pulse_current_a=round(total_current, 2),
        time_ms=times_ms,
        peak_dt_curve_c=curve_c,
        peak_pulse_dt_c=max(curve_c),
        steady_state_dt_c=steady.peak_temp_rise_c,
        thermal_time_constant_ms=round(c_cell_j_k / thermal.heat_loss_w_k * 1e3, 1),
    )
