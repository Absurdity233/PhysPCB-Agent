"""Current crowding measured from the solved FVM face and electrode currents.

The in-plane metric is an area-weighted RMS of reconstructed cell densities
over a fixed 4 mil probe. Contact current crosses a different (normal) surface,
and its sampled density is kept separate. A reported finite-resolution peak
must not be interpreted as a pointwise bound at a sharp reentrant corner.
"""
from __future__ import annotations

import math
from functools import lru_cache

import numpy as np
import shapely as shp
from scipy.sparse import coo_matrix
from scipy.sparse.linalg import spsolve
from scipy.spatial import cKDTree
from shapely.affinity import rotate, scale, translate

from physpcb.copper import pad_shape, via_shape
from physpcb.models import MIL_TO_MM, LAYER_MULTI
from physpcb.physics.fvm_mesh import build_mesh

PROBE_MIL = 4.0
PEAK_RELATIVE = 0.10


def _density(mesh, currents, thickness_mm):
    """Reconstruct |J| from RMS normal current on opposing X and Y faces."""
    i, j, width, _ = mesh.edges.T
    i, j = i.astype(int), j.astype(int)
    raw = np.abs(currents) / (width * MIL_TO_MM * thickness_mm)
    bounds = shp.bounds(mesh.cells)
    vertical = np.minimum(bounds[i, 2], bounds[j, 2]) == np.maximum(bounds[i, 0], bounds[j, 0])
    cell_j2 = np.zeros(len(mesh.cells))
    for mask in (vertical, ~vertical):
        index = np.r_[i[mask], j[mask]]
        weight = np.tile(width[mask], 2)
        total = np.bincount(index, weight, minlength=len(mesh.cells))
        power = np.bincount(index, weight * np.tile(raw[mask] ** 2, 2), minlength=len(mesh.cells))
        cell_j2 += np.divide(power, total, out=np.zeros_like(total), where=total > 0)
    return cell_j2, raw, bounds


def _probe(mesh, j2):
    """Integrate cell-center samples over fixed-radius disks, in bounded batches."""
    tree = cKDTree(mesh.centers)
    result = np.empty_like(j2)
    batch = max(1, min(512, 1_000_000 // len(j2)))
    for first in range(0, len(j2), batch):
        selection = slice(first, first + batch)
        points = mesh.centers[selection]
        pairs = cKDTree(points).sparse_distance_matrix(tree, PROBE_MIL, output_type="ndarray")
        weights = mesh.areas[pairs["j"]]
        power = np.bincount(pairs["i"], weights * j2[pairs["j"]])
        result[selection] = np.sqrt(power / np.bincount(pairs["i"], weights))
    return result


def _contact_kind(shape, layer, xy, pads, vias):
    pad = pads.get((layer, *xy)) or pads.get((LAYER_MULTI, *xy))
    if shape.geom_type == "Polygon" and len(shape.interiors):
        return "via_ring", vias.get(xy) or pad
    return "pad_entry" if pad else "electrode", pad


def _section(geom, xy):
    """Identify a reduced copper chord through the local maximum, excluding voids."""
    if geom is None:
        return "sheet", None
    x, y = xy
    l, b, r, t = geom.bounds
    point = shp.Point(xy)
    reduced = []
    for ends, size in ((((x, b), (x, t)), t - b), (((l, y), (r, y)), r - l)):
        section = geom.intersection(shp.LineString(ends))
        for part in shp.get_parts(section):
            if part.intersects(point) and 0 < part.length < 0.9 * size:
                reduced.append(float(part.length))
    return ("neck", min(reduced)) if reduced else ("sheet", None)


def _sheet(mesh, contacts, layer, geom, currents, offset, oz, pads, vias):
    end = offset + len(mesh.edges)
    j2, raw, bounds = _density(mesh, currents[offset:end], oz * 0.035)
    density = _probe(mesh, j2)
    contact_rows = []
    marked = np.zeros(len(density), dtype=bool)
    i, j = mesh.edges[:, :2].astype(int).T
    for port, shape in contacts:
        weights = mesh.contact_weights(shape)
        ids = np.array(list(weights), dtype=int)
        area = np.array(list(weights.values())) * MIL_TO_MM ** 2
        edge_currents = currents[end:end + len(ids)]
        end += len(ids)
        normal = np.abs(edge_currents) / area
        touched = np.zeros(len(density), dtype=bool)
        touched[ids] = True
        # Include either side of the interface in the pad/annulus entry probe.
        edges = touched[i] | touched[j]
        touched[i[edges]] = True
        touched[j[edges]] = True
        marked |= touched
        spot = int(np.argmax(np.where(touched, density, -1)))
        center = tuple(round(v, 6) for v in shape.centroid.coords[0])
        kind, eid = _contact_kind(shape, layer, center, pads, vias)
        contact_rows.append(dict(
            kind=kind, layer_id=layer, element_id=eid, port=int(port),
            xy_mil=mesh.centers[spot].tolist(), peak_a_mm2=float(density[spot]),
            contact_current_a=float(edge_currents.sum()), contact_area_mm2=float(area.sum()),
            contact_normal_avg_a_mm2=float(abs(edge_currents.sum()) / area.sum()),
            contact_normal_peak_a_mm2=float(normal.max()), contact_cells=len(ids),
            cell_span_mil=float(np.max(bounds[spot, 2:] - bounds[spot, :2])),
        ))
    rows = list(contact_rows)
    if np.any(~marked):
        spot = int(np.argmax(np.where(marked, -1, density)))
        xy = mesh.centers[spot].tolist()
        kind, width = _section(geom, xy)
        rows.append(dict(kind=kind, layer_id=layer, xy_mil=xy, peak_a_mm2=float(density[spot]),
                         chord_mil=width, cell_span_mil=float(np.max(bounds[spot, 2:] - bounds[spot, :2]))))
    return rows, float(raw.max(initial=0.0)), end


def evaluate_crowding(project, mesh_data, branches, currents, oz, step):
    """Consume face and contact currents in the exact order stamped by _assemble."""
    offset = len(branches)
    rows, focus = [], []
    raw_peak = 0.0
    if not mesh_data:
        return dict(hotspots=[], focus_mil=[], raw_face_peak_a_mm2=None, estimated_peak_a_mm2=None)
    pads = {(p.layer_id, round(p.x, 6), round(p.y, 6)): p.pad_id for p in project.all_pads()}
    vias = {(round(v.x, 6), round(v.y, 6)): v.via_id for v in project.vias.values()}
    for layer, mesh, contacts, *geometry in mesh_data:
        sheet, raw, offset = _sheet(mesh, contacts, layer, geometry[0] if geometry else None,
                                    currents, offset, oz, pads, vias)
        rows.extend(sheet)
        raw_peak = max(raw_peak, raw)
        # Pass only unresolved high-current spots to the next level.
        points = []
        for row in sorted(sheet, key=lambda r: -r["peak_a_mm2"]):
            xy = row["xy_mil"]
            if (row["cell_span_mil"] > PROBE_MIL / 2 and row["peak_a_mm2"] > 1e-9 and
                    all(math.dist(xy, p) > 2 * PROBE_MIL for p in points)):
                points.append(xy)
                if len(points) >= 6:
                    break
        focus.append(points)
    if offset != len(currents):
        raise ValueError("FVM current stamps and copper faces differ")
    rows.sort(key=lambda r: -r["peak_a_mm2"])
    return dict(hotspots=rows, focus_mil=focus, raw_face_peak_a_mm2=raw_peak,
                estimated_peak_a_mm2=rows[0]["peak_a_mm2"] if rows else None,
                step_mil=step, probe_radius_mil=PROBE_MIL)


def _cross_sections(project, branches, oz):
    """Average section density is a lower bound on the local maximum in 1D."""
    pads = {(p.layer_id, round(p.x, 6), round(p.y, 6)): p for p in project.all_pads()}
    vias = {(round(v.x, 6), round(v.y, 6)): v for v in project.vias.values()}
    rows = []
    entries = {}
    for br in branches:
        if br["kind"] not in {"TRACK", "VIA"}:
            continue
        layer = br["layer_id"]
        width = br["width_mil"] * MIL_TO_MM
        xy = br["start_xy"]
        if br["kind"] == "VIA":
            area = math.pi * (width - 0.020) * 0.020
            kind = "barrel"
            landing = br["element_id"]
        else:
            area = width * oz * 0.035
            kind, landing = "track", None
            for pt, far in ((br["start_xy"], br["end_xy"]), (br["end_xy"], br["start_xy"])):
                center = tuple(round(x, 6) for x in pt)
                pad = pads.get((layer, *center)) or pads.get((LAYER_MULTI, *center))
                if center in vias:
                    land = vias[center]
                    kind, landing, xy = "via_entry", land.via_id, pt
                elif pad:
                    land = pad
                    kind, landing, xy = "pad_entry", pad.pad_id, pt
                else:
                    continue
                if area > 0 and br["current_a"] > 1e-9:
                    entries.setdefault(kind, []).append((br["current_a"] / area, br, land, pt, far))
        if area > 0:
            rows.append(dict(kind=kind, element_id=br["element_id"], landing_id=landing, layer_id=layer,
                             xy_mil=list(xy), current_a=br["current_a"], area_mm2=area,
                             average_a_mm2=br["current_a"] / area))
    return sorted(rows, key=lambda x: -x["average_a_mm2"]), entries


@lru_cache(maxsize=64)
def _unit_inlet(land, width, length):
    """Unit-current entrance solve with the incoming trace aligned along +X."""
    wire = shp.box(0, -width / 2, length, width / 2)
    geom = wire.union(land)
    if len(land.interiors):
        hole = shp.Polygon(land.interiors[0])
        geom = geom.difference(hole)
        wall = land.exterior.distance(hole)
        source = land.intersection(hole.buffer(wall / 8))
        boundary = "inner eighth of annulus"
    else:
        source = scale(land, 0.5, 0.5, origin=(0, 0))
        boundary = "central half-width electrode"
    end = shp.box(length - width / 4, -width / 2, length, width / 2)
    if geom.geom_type != "Polygon" or source.intersects(end):
        raise ValueError("Insufficient straight copper for an isolated entrance solve")
    levels = []
    for step in (min(width / 3, 4.0), min(width / 6, 2.0)):
        mesh = build_mesh(geom, [source, end], step_mil=step, max_cells=6000)
        left, right = [list(mesh.contact_weights(s)) for s in (source, end)]
        if not left or not right or set(left).intersection(right):
            raise ValueError("Unresolved entrance electrodes")
        i, j, face, distance = mesh.edges.T
        i, j = i.astype(int), j.astype(int)
        g = face / distance
        n = len(mesh.cells)
        A = coo_matrix((np.r_[g, g, -g, -g], (np.r_[i, j, i, j], np.r_[i, j, j, i])),
                       shape=(n, n)).tocsc()
        free = np.ones(n, dtype=bool)
        free[left + right] = False
        v = np.zeros(n)
        v[left] = 1
        v[free] = spsolve(A[free][:, free], -(A @ v)[free])
        reaction = A @ v
        total = float(reaction[left].sum())
        if not (math.isfinite(total) and total > 0 and abs(total + reaction[right].sum()) < 1e-7 * total):
            raise ValueError("Invalid entrance current balance")
        current = (v[i] - v[j]) * g / total
        j2, raw, bounds = _density(mesh, current, 0.035)
        samples = _probe(mesh, j2)
        # Discard the artificial feed end of the local subproblem.
        samples[mesh.centers[:, 0] >= length - width / 2] = 0
        peak = int(np.argmax(samples))
        levels.append(dict(cells=n, peak_unit=float(samples[peak]), raw_unit=float(raw.max()),
                           xy=mesh.centers[peak].tolist(),
                           span=float(np.max(bounds[peak, 2:] - bounds[peak, :2]))))
    return boundary, levels


def _entrances(entries, oz):
    """Sample the highest-loaded resolvable inlet of each type under a local boundary approximation."""
    result = []
    for kind, candidates in entries.items():
        for _, br, land, pt, far in sorted(candidates, key=lambda c: -c[0]):
            shape = via_shape(land) if kind == "via_entry" else pad_shape(land)
            angle = math.atan2(far[1] - pt[1], far[0] - pt[0])
            shape = rotate(translate(shape, -pt[0], -pt[1]), -angle, (0, 0), use_radians=True)
            width = br["width_mil"]
            length = min(br["length_mil"], shape.bounds[2] + 2 * width)
            if length <= shape.bounds[2] + width / 2:
                continue
            try:
                boundary, levels = _unit_inlet(shape, width, length)
            except (ValueError, ArithmeticError, RuntimeError, shp.errors.GEOSException):
                continue
            j = levels[-1]["peak_unit"]
            change = abs(j - levels[0]["peak_unit"]) / max(j, 1e-12)
            resolved = change <= PEAK_RELATIVE and levels[-1]["span"] <= PROBE_MIL / 2 + 1e-9
            x, y = levels[-1]["xy"]
            scale_j = br["current_a"] / oz
            result.append(dict(kind=kind, element_id=br["element_id"], layer_id=br["layer_id"],
                               landing_id=land.via_id if kind == "via_entry" else land.pad_id,
                               xy_mil=[pt[0] + x * math.cos(angle) - y * math.sin(angle),
                                       pt[1] + x * math.sin(angle) + y * math.cos(angle)],
                               boundary=boundary, current_a=br["current_a"], mesh_relative=change,
                               cells=[r["cells"] for r in levels], verified=resolved,
                               estimated_peak_a_mm2=j * scale_j, peak_a_mm2=j * scale_j if resolved else None))
            break
    return result


def finalize_crowding(project, branches, oz, levels):
    """Do not promote global voltage convergence to local current convergence."""
    last = levels[-1]["crowding"]
    rows = last["hotspots"]
    peak = last["estimated_peak_a_mm2"]
    previous = levels[-2]["crowding"]["estimated_peak_a_mm2"] if len(levels) > 1 else None
    change = abs(peak - previous) / max(abs(peak), 1e-12) if peak is not None and previous is not None else None
    sections, entries = _cross_sections(project, branches, oz)
    reason = ""
    if not rows:
        reason = "1D branch averages only, no resolved 2D sheet"
    elif change is None or change > PEAK_RELATIVE:
        reason = "Local current peak did not converge"
    elif rows[0]["cell_span_mil"] > PROBE_MIL / 2:
        reason = "Peak cell larger than half the sampling radius"
    return dict(**last, method="FVM face RMS" if rows else "1D section averages",
                verified=not reason, reason=reason, peak_a_mm2=peak if not reason else None,
                mesh_relative=change, mesh_relative_limit=PEAK_RELATIVE,
                section_lower_bound_a_mm2=sections[0]["average_a_mm2"] if sections else None,
                sections=sections, inlet_estimates=_entrances(entries, oz) if not rows else [])
