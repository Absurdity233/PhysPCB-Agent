"""Engine 4: 45-degree Engineering-Style Local Grid A* Obstacle-Aware Micro-Router.

Plans collision-free 45°/90° PCB trace paths around foreign-net tracks, pads,
and vias using Shapely obstacle inflation, turn-penalty A* search, diagonal
corner-cut prevention, and collinear path simplification.
"""

from __future__ import annotations

import heapq
import math
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from shapely.geometry import LineString, Point, Polygon
from shapely.ops import unary_union
from shapely.prepared import prep

from physpcb.copper import CopperModel
from physpcb.models import PcbProjectModel
from physpcb.physics.dfm_geom import ipc2221_min_clearance_mil


@dataclass
class AStarRouteResult:
    ok: bool
    segments: List[Tuple[Tuple[float, float], Tuple[float, float]]]
    waypoints: List[Tuple[float, float]]
    total_length_mil: float
    grid_step_mil: float
    nodes_expanded: int
    reason: str = ""


# 8 compass directions: (dx, dy, base_step_cost)
_DIRS_8: List[Tuple[int, int, float]] = [
    (1, 0, 1.0),
    (-1, 0, 1.0),
    (0, 1, 1.0),
    (0, -1, 1.0),
    (1, 1, math.sqrt(2.0)),
    (1, -1, math.sqrt(2.0)),
    (-1, 1, math.sqrt(2.0)),
    (-1, -1, math.sqrt(2.0)),
]


def _simplify_collinear(points: List[Tuple[float, float]]) -> List[Tuple[float, float]]:
    """Collapse consecutive collinear waypoints into clean engineering polyline vertices."""
    if len(points) <= 2:
        return points
    out: List[Tuple[float, float]] = [points[0]]
    for i in range(1, len(points) - 1):
        ax, ay = out[-1]
        bx, by = points[i]
        cx, cy = points[i + 1]
        v1x, v1y = bx - ax, by - ay
        v2x, v2y = cx - bx, cy - by
        cross = abs(v1x * v2y - v1y * v2x)
        dot = v1x * v2x + v1y * v2y
        if cross < 1e-4 and dot > 0:
            continue
        out.append((bx, by))
    out.append(points[-1])
    return out


def _octile_heuristic(ix: int, iy: int, gx: int, gy: int) -> float:
    dx = abs(ix - gx)
    dy = abs(iy - gy)
    return max(dx, dy) + (math.sqrt(2.0) - 1.0) * min(dx, dy)


def astar_route_45deg(
    project: PcbProjectModel,
    *,
    net_name: str,
    layer_id: int,
    start_xy: Tuple[float, float],
    end_xy: Tuple[float, float],
    trace_width_mil: float = 10.0,
    min_clearance_mil: float = 6.5,
    grid_step_mil: float = 10.0,
    margin_mil: float = 140.0,
    ignore_track_ids: Optional[List[str]] = None,
    max_expansions: int = 12000,
    copper: Optional[CopperModel] = None,
) -> AStarRouteResult:
    """Route a collision-free 45°/90° polyline between start_xy and end_xy on layer_id."""
    ignore_set = set(ignore_track_ids or [])
    copper = copper or CopperModel(project)

    sx, sy = start_xy
    ex, ey = end_xy
    minx = min(sx, ex) - margin_mil
    maxx = max(sx, ex) + margin_mil
    miny = min(sy, ey) - margin_mil
    maxy = max(sy, ey) + margin_mil

    # Clamp search box within board outline if valid
    board_poly: Optional[Polygon] = None
    if len(project.board_outline) >= 4:
        bp = Polygon(project.board_outline)
        if bp.is_valid and bp.area > 100.0:
            board_poly = bp.buffer(-max(12.0, trace_width_mil / 2.0 + 2.0))
            bx0, by0, bx1, by1 = bp.bounds
            minx = max(minx, bx0)
            maxx = min(maxx, bx1)
            miny = max(miny, by0)
            maxy = min(maxy, by1)

    # Gather foreign-net obstacles overlapping local routing window
    search_box = Polygon([(minx, miny), (maxx, miny), (maxx, maxy), (minx, maxy)])
    obs_list: List[Polygon] = []
    clearance = {item.net_name: ipc2221_min_clearance_mil(net_name, item.net_name, min_clearance_mil)[0]
                 for item in copper.items if item.layer_id == layer_id and item.net_name != net_name}
    envelope = search_box.buffer(trace_width_mil / 2 + max(clearance.values(), default=min_clearance_mil))
    for idx in copper.query(layer_id, envelope):
        item = copper.items[idx]
        if item.net_name == net_name or (item.kind == "TRACK" and item.element_id in ignore_set):
            continue
        obs_list.append(item.shape.buffer(trace_width_mil / 2 + clearance[item.net_name]))

    # Fast path: check straight direct segment first!
    direct_line = LineString([start_xy, end_xy])
    merged_obs = unary_union(obs_list) if obs_list else None
    if merged_obs is None or not direct_line.intersects(merged_obs):
        if board_poly is None or board_poly.contains(direct_line):
            dlen = round(math.hypot(ex - sx, ey - sy), 3)
            return AStarRouteResult(
                ok=True,
                segments=[(start_xy, end_xy)],
                waypoints=[start_xy, end_xy],
                total_length_mil=dlen,
                grid_step_mil=grid_step_mil,
                nodes_expanded=0,
                reason="Direct line collision-free",
            )

    prep_obs = prep(merged_obs) if merged_obs is not None else None
    prep_board = prep(board_poly) if board_poly is not None else None

    nx = max(4, int(math.ceil((maxx - minx) / grid_step_mil)) + 1)
    ny = max(4, int(math.ceil((maxy - miny) / grid_step_mil)) + 1)
    # Cap grid resolution on huge spans so search stays sub-second
    if nx * ny > 18000:
        grid_step_mil = round(math.sqrt((maxx - minx) * (maxy - miny) / 14000.0), 1)
        nx = max(4, int(math.ceil((maxx - minx) / grid_step_mil)) + 1)
        ny = max(4, int(math.ceil((maxy - miny) / grid_step_mil)) + 1)

    def to_grid(xy: Tuple[float, float]) -> Tuple[int, int]:
        ix = max(0, min(nx - 1, int(round((xy[0] - minx) / grid_step_mil))))
        iy = max(0, min(ny - 1, int(round((xy[1] - miny) / grid_step_mil))))
        return (ix, iy)

    def to_world(ix: int, iy: int) -> Tuple[float, float]:
        return (round(minx + ix * grid_step_mil, 3), round(miny + iy * grid_step_mil, 3))

    start_g = to_grid(start_xy)
    goal_g = to_grid(end_xy)
    if start_g == goal_g:
        return AStarRouteResult(False, [], [], 0.0, grid_step_mil, 0, "Blocked endpoints in one grid cell")

    blocked_cache: Dict[Tuple[int, int], bool] = {}

    def is_blocked(ix: int, iy: int) -> bool:
        if (ix, iy) in (start_g, goal_g):
            return False
        cached = blocked_cache.get((ix, iy))
        if cached is not None:
            return cached
        wx, wy = to_world(ix, iy)
        pt = Point(wx, wy)
        blk = (prep_obs is not None and prep_obs.intersects(pt)) or (prep_board is not None and not prep_board.contains(pt))
        blocked_cache[(ix, iy)] = blk
        return blk

    # State: (ix, iy, prev_dir_idx)
    open_heap: List[Tuple[float, float, int, int, int]] = []
    heapq.heappush(open_heap, (_octile_heuristic(start_g[0], start_g[1], goal_g[0], goal_g[1]), 0.0, start_g[0], start_g[1], -1))
    g_score: Dict[Tuple[int, int], float] = {start_g: 0.0}
    came_from: Dict[Tuple[int, int], Tuple[int, int]] = {}
    expanded = 0
    found = False

    while open_heap and expanded < max_expansions:
        _, cur_g, cx, cy, prev_d = heapq.heappop(open_heap)
        if (cx, cy) == goal_g:
            found = True
            break
        if cur_g > g_score.get((cx, cy), 1e18) + 1e-6:
            continue
        expanded += 1

        for d_idx, (dx, dy, step_cost) in enumerate(_DIRS_8):
            nx_i, ny_i = cx + dx, cy + dy
            if not (0 <= nx_i < nx and 0 <= ny_i < ny):
                continue
            if is_blocked(nx_i, ny_i):
                continue
            # Prevent diagonal corner-cutting across obstacles
            if dx != 0 and dy != 0:
                if is_blocked(cx + dx, cy) or is_blocked(cx, cy + dy):
                    continue
            turn_penalty = 0.35 if (prev_d != -1 and prev_d != d_idx) else 0.0
            ng = cur_g + step_cost + turn_penalty
            if ng < g_score.get((nx_i, ny_i), 1e18):
                # A thin obstacle can fall entirely between sampled grid points.
                edge = LineString([
                    start_xy if (cx, cy) == start_g else to_world(cx, cy),
                    end_xy if (nx_i, ny_i) == goal_g else to_world(nx_i, ny_i),
                ])
                if (prep_obs and prep_obs.intersects(edge)) or (prep_board and not prep_board.contains(edge)):
                    continue
                g_score[(nx_i, ny_i)] = ng
                came_from[(nx_i, ny_i)] = (cx, cy)
                f = ng + _octile_heuristic(nx_i, ny_i, goal_g[0], goal_g[1])
                heapq.heappush(open_heap, (f, ng, nx_i, ny_i, d_idx))

    if not found:
        return AStarRouteResult(False, [], [], 0.0, grid_step_mil, expanded, f"A* found no collision-free path after {expanded} expansions")

    # Reconstruct grid path and snap exact endpoints
    grid_path: List[Tuple[int, int]] = [goal_g]
    cur = goal_g
    while cur in came_from:
        cur = came_from[cur]
        grid_path.append(cur)
    grid_path.reverse()

    world_pts = [start_xy] + [to_world(ix, iy) for ix, iy in grid_path[1:-1]] + [end_xy]
    simplified = _simplify_collinear(world_pts)
    segments = [(p0, p1) for p0, p1 in zip(simplified[:-1], simplified[1:]) if p0 != p1]
    if any(math.dist(p0, p1) < 0.1 for p0, p1 in segments):
        return AStarRouteResult(False, [], [], 0.0, grid_step_mil, expanded, "Route below file resolution")
    total_len = round(sum(math.hypot(p1[0] - p0[0], p1[1] - p0[1]) for p0, p1 in segments), 3)

    return AStarRouteResult(
        ok=len(segments) > 0,
        segments=segments,
        waypoints=simplified,
        total_length_mil=total_len,
        grid_step_mil=grid_step_mil,
        nodes_expanded=expanded,
        reason=f"Routed {len(segments)} 45-deg segment(s) in {expanded} expansions",
    )
