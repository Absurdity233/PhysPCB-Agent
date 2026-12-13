"""Layered board finite volumes, package-to-land networks and implicit time integration.

SI units inside the thermal system. Temperature state is relative to ambient.
Copper is homogenized within each in-plane control volume, holes are discrete.
"""
from __future__ import annotations

import math
import numpy as np
import shapely as shp
from scipy.sparse import coo_matrix, diags
from scipy.sparse.linalg import factorized, spsolve
from shapely.geometry import Polygon

from physpcb.copper import pad_shape
from physpcb.physics.stackup import copper_depths
from physpcb.physics.fvm_mesh import _children, _clip, _faces
from physpcb.physics.ir_drop import ALPHA_CU, MIL_TO_M, OZ_TO_M, VIA_PLATING_M

K_CU = 385.0
CU_CAP = 8960 * 385
FR4_CAP = 1850 * 1100


def _number(value, key, minimum=0, allow_zero=False):
    if type(value) not in (float, int) or not math.isfinite(value) or value < minimum or (
            value == minimum and not allow_zero):
        raise ValueError(f"Invalid thermal parameter {key}")
    return value


def validate_thermal_model(raw):
    if not isinstance(raw, dict) or raw.keys() - {"ambient_c", "h_top", "h_bottom", "k_fr4", "grid_mm",
                                                  "devices", "waveform", "max_crowding_a_mm2", "mesh",
                                                  "heat_sinks", "forced_convection", "ac_heat"}:
        raise ValueError("Unknown thermal model settings")
    mesh = raw.get("mesh", {})
    if not isinstance(mesh, dict) or mesh.keys() - {"max_levels", "max_cells", "absolute_c", "relative",
                                                   "near_limit_fraction"}:
        raise ValueError("Invalid thermal mesh options")
    for key, maximum in (("max_levels", 8), ("max_cells", 120000)):
        value = mesh.get(key, 1)
        if type(value) is not int or not 1 <= value <= maximum:
            raise ValueError(f"Invalid thermal mesh {key}")
    for key in ("relative", "absolute_c", "near_limit_fraction"):
        if key in mesh:
            _number(mesh[key], key)
            if key != "absolute_c" and mesh[key] > 1:
                raise ValueError(f"Invalid thermal mesh {key}")
    seen = []
    for name in ("forced_convection", "heat_sinks", "ac_heat"):
        if not isinstance(raw.get(name, []), list):
            raise ValueError(f"Expected a list of {name}")
        for item in raw.get(name, []):
            if not isinstance(item, dict):
                raise ValueError(f"Expected object in {name}")
            if name == "ac_heat":
                if item.keys() - {"layer_id", "xy", "power_w", "radius_mm"} or type(item.get("layer_id")) is not int:
                    raise ValueError("Invalid AC loss deposition")
                _number(item.get("power_w"), "power_w", allow_zero=True)
                _number(item.get("radius_mm", 0.25), "radius_mm")
                coords = item.get("xy")
            else:
                required = ({"h_w_m2k"} if name == "forced_convection" else
                            {"theta_sa_k_w", "pad_k_w_mk", "pad_mm"})
                optional = {"capacity_j_k"} if name == "heat_sinks" else set()
                if item.keys() - required - optional - {"face", "box_mil"} or item.get("face") not in ("top", "bottom"):
                    raise ValueError(f"Invalid thermal boundary {name}")
                for key in required | (optional & item.keys()):
                    _number(item.get(key), key)
                coords = item.get("box_mil")
            if not isinstance(coords, (list,tuple)) or len(coords) != (2 if name == "ac_heat" else 4):
                raise ValueError(f"Invalid coordinates for {name}")
            for c in coords:
                _number(c, name, -math.inf)
            if name != "ac_heat":
                x, y, u, v = coords
                if x >= u or y >= v:
                    raise ValueError(f"Invalid rectangle for {name}")
                rect = shp.box(*coords)
                if any(face == item["face"] and shape.intersection(rect).area for face, shape in seen):
                    raise ValueError("Overlapping thermal boundary conditions")
                seen.append((item["face"], rect))
    for k in ("h_top", "h_bottom", "k_fr4", "grid_mm", "max_crowding_a_mm2"):
        if k in raw:
            _number(raw[k], k)
    _number(raw.get("ambient_c", 25), "ambient_c", -200)
    devices = raw.get("devices", [])
    if not isinstance(devices, list):
        raise ValueError("thermal_model.devices must be an array")
    names = set()
    for d in devices:
        keys = {"designator", "power_w", "theta_jb_k_w", "pad_ids", "capacity_j_k", "max_junction_c"}
        if not isinstance(d, dict) or d.keys() - keys or not isinstance(d.get("designator"), str):
            raise ValueError("Invalid device heat source")
        name = d["designator"]
        if not name or name in names:
            raise ValueError("Device designator must be unique")
        names.add(name)
        _number(d.get("theta_jb_k_w"), "theta_jb_k_w")
        _number(d.get("power_w"), "power_w", allow_zero=True)
        for k in ("capacity_j_k", "max_junction_c"):
            if k in d or (k == "capacity_j_k" and "waveform" in raw):
                _number(d.get(k), k)
        if "pad_ids" in d:
            ids = d["pad_ids"]
            if (not isinstance(ids, list) or not ids or not all(isinstance(i, str) and i for i in ids)
                    or len(set(ids)) != len(ids)):
                raise ValueError("pad_ids must identify distinct thermal lands")
    if "waveform" in raw:
        wave = raw["waveform"]
        if not isinstance(wave, dict) or wave.keys() - {
                "cycles", "segments", "max_refinements", "max_steps", "temperature_tol_c",
                "peak_time_tol_s", "periodic", "max_cycles", "cycle_tol_c",
                "max_cycle_swing_c", "max_restart_rise_c"}:
            raise ValueError("Invalid transient waveform")
        if type(wave.get("periodic", False)) is not bool:
            raise ValueError("periodic must be boolean")
        for name, cap in (("max_refinements", 14), ("max_steps", 100000), ("max_cycles", 1000)):
            if name in wave and (type(wave[name]) is not int or not 1 <= wave[name] <= cap):
                raise ValueError(f"Invalid transient budget {name}")
        for name in ("temperature_tol_c", "peak_time_tol_s", "cycle_tol_c",
                     "max_cycle_swing_c", "max_restart_rise_c"):
            if name in wave:
                _number(wave[name], name)
        cycles = wave.get("cycles", 1)
        if type(cycles) is not int or cycles < 1 or not isinstance(wave.get("segments"), list):
            raise ValueError("Invalid cycles or missing segments")
        steps = 0
        for s in wave["segments"]:
            if not isinstance(s, dict) or s.keys() - {
                    "duration_s", "current_scale", "spectrum_scale", "power_scale", "steps"}:
                raise ValueError("Invalid transient segment")
            _number(s.get("duration_s"), "duration_s")
            _number(s.get("current_scale"), "current_scale", allow_zero=True)
            _number(s.get("spectrum_scale", 1), "spectrum_scale", allow_zero=True)
            _number(s.get("power_scale", 1), "power_scale", allow_zero=True)
            n = s.get("steps", 1)
            if type(n) is not int or n < 1:
                raise ValueError("Invalid transient steps")
            steps += n
        if not 1 <= steps * cycles <= 2000:
            raise ValueError("Transient step budget must be between 1 and 2000")
    return raw


class LayeredBoard:
    """One thermal plane at each copper midplane, coupled through the adjacent dielectric."""

    def __init__(self, project, copper, oz, config, *, refinement=0, hotspots=(), operating_heat=()):
        self.cfg = cfg = validate_thermal_model(config)
        self.ambient = cfg.get("ambient_c", 25.0)
        self.layers = tuple(copper.layers)
        if any(lid not in (1, 2) and not 15 <= lid <= 46 for lid in self.layers):
            raise ValueError("Unknown copper layer in thermal stack")
        board = Polygon(project.board_outline) if len(project.board_outline) >= 3 else None
        if board is None or not board.is_valid or board.area <= 0:
            raise ValueError("Layered thermal analysis requires a closed board outline")
        x0, y0, x1, y1 = board.bounds
        self.board = board
        pitch = cfg.get("grid_mm", max(0.25, max(x1-x0, y1-y0) * 0.0254 / 32)) / 0.0254
        self.nx, self.ny = nx, ny = math.ceil((x1-x0)/pitch), math.ceil((y1-y0)/pitch)
        budget = cfg.get("mesh", {}).get("max_cells", 30000)
        if nx * ny * len(self.layers) > budget:
            raise ValueError("Layered thermal grid exceeds cell budget")
        self.x0, self.y0 = x0, y0
        self.dx, self.dy = dx, dy = (x1-x0)/nx, (y1-y0)/ny
        self.project = project
        xlim, ylim = np.linspace(x0, x1, nx+1), np.linspace(y0, y1, ny+1)
        bounds = np.column_stack((np.tile(xlim[:-1],ny), np.repeat(ylim[:-1],nx),
                                  np.tile(xlim[1:],ny), np.repeat(ylim[1:],nx)))
        self.refinement = refinement
        self.refined = []
        # Refine the strongest local depositions. Distributed low-power
        # losses still contribute to the source vector in full.
        self.ac_focus = sorted((s for s in (*cfg.get("ac_heat", []), *operating_heat) if s["power_w"] > 0),
                               key=lambda s: -s["power_w"])[:16]
        if refinement:
            features = [shp.Point(x,y) for x,y in hotspots]
            features.extend(shp.Point(*s["xy"]) for s in self.ac_focus)
            for name in ("heat_sinks", "forced_convection"):
                features.extend(shp.box(*s["box_mil"]).boundary for s in cfg.get(name, []))
            names = {d["designator"] for d in cfg.get("devices", [])}
            for comp in project.components.values():
                if comp.designator in names:
                    features.extend(pad_shape(pad) for pad in comp.pads)
                    features.append(shp.Point(comp.x,comp.y))
            via_pts = [shp.Point(v.x,v.y) for v in project.vias.values() if v.via_type.upper() == "NORMAL"]
            focus = shp.STRtree(features)
            via_index = shp.STRtree(via_pts)
            for level in range(refinement):
                cells = shp.box(*bounds.T)
                active = np.zeros(len(cells), dtype=bool)
                active[focus.query(cells, predicate="intersects")[0]] = True
                if level == 0:
                    active[via_index.query(cells, predicate="intersects")[0]] = True
                # A uniform fallback covers the board where there are no local sources.
                if not active.any():
                    active[:] = True
                if (len(bounds) + 3*active.sum()) * len(self.layers) > budget:
                    raise ValueError("Adaptive thermal grid exceeds cell budget")
                self.refined.append(int(active.sum()))
                bounds = np.vstack((bounds[~active], _children(bounds[active])))
        self.cells, self.boxes, _ = _clip(board, bounds)
        self.n = n = len(self.cells)
        if n * len(self.layers) > budget or n == 0:
            raise ValueError("Invalid clipped thermal grid")
        self.area = area = shp.area(self.cells) * MIL_TO_M**2
        self.centers = shp.get_coordinates(shp.point_on_surface(self.cells))
        self.tree = shp.STRtree(self.cells)
        z = copper_depths(project, self.layers)
        self.estimated = z.estimated
        self.z = np.array([z.z_mm[l] for l in self.layers]) * 1e-3
        spans = np.diff(self.z)
        if not np.all(spans > 0):
            raise ValueError("Invalid dielectric spacing")
        self.depth = 0.5 * (np.r_[0, spans] + np.r_[spans, 0])
        size = n * len(self.layers)
        self.capacity = np.zeros(size + len(cfg.get("devices", [])) + len(cfg.get("heat_sinks", [])))
        self.cooling = np.zeros_like(self.capacity)
        self.heat = np.zeros_like(self.capacity)
        self.cooling[:n] = area * cfg.get("h_top", 14.0)
        self.cooling[size-n:size] = area * cfg.get("h_bottom", 14.0)
        k = cfg.get("k_fr4", 0.30)
        edges = []
        faces = _faces(self.cells, self.centers, self.tree)
        i, j = faces[:, :2].astype(int).T
        ratio = faces[:, 2] / faces[:, 3]
        self.fill = []
        sample_tree, sample_counts = self._coverage_samples()
        for index, lid in enumerate(self.layers):
            start = index*n
            fill = self._coverage(copper, lid, sample_tree, sample_counts)
            self.fill.append(fill)
            foil = oz * OZ_TO_M * fill
            self.capacity[start:start+n] = area * (FR4_CAP*self.depth[index] + CU_CAP*foil)
            conductance = ratio * (k*self.depth[index] + K_CU*np.minimum(foil[i], foil[j]))
            edges.append((i+start, j+start, conductance))
            if index:
                ids = start + np.arange(n)
                edges.append((ids-n, ids, k * area / spans[index-1]))
        columns = [(v.x, v.y, v.hole_diameter) for v in project.vias.values()
                   if v.via_type.upper() == "NORMAL" and v.via_diameter > v.hole_diameter > 0]
        columns.extend((p.x, p.y, p.hole_diameter) for p in project.all_pads()
                       if p.layer_id == 12 and p.hole_diameter > 0)
        self.barrels = 0
        for x, y, drill in sorted(set(columns)):
            if not board.covers(shp.Point(x, y)):
                continue
            section = math.pi * (drill * MIL_TO_M - VIA_PLATING_M) * VIA_PLATING_M
            if section <= 0:
                raise ValueError("Invalid thermal barrel")
            i = self.xy_index([[x, y]])[0] + n*np.arange(len(self.layers))
            self.capacity[i] += self.depth * CU_CAP * section
            edges.append((i[:-1], i[1:], K_CU * section / spans))
            self.barrels += 1
        self.devices = []
        self.deposition = {}
        self.samples = None
        for number, dev in enumerate(cfg.get("devices", [])):
            name = dev["designator"]
            components = [c for c in project.components.values() if c.designator == name]
            if len(components) != 1:
                raise ValueError(f"Unknown or ambiguous thermal device {name}")
            pads = {p.pad_id: p for p in components[0].pads}
            land_ids = dev.get("pad_ids", sorted(pads))
            if not land_ids or not set(land_ids) <= pads.keys():
                raise ValueError(f"Unresolved thermal land for {name}")
            points, weights = [], []
            for key in land_ids:
                pad = pads[key]
                face = pad.layer_id if pad.layer_id != 12 else components[0].layer_id
                if face not in self.layers or face != components[0].layer_id or face not in (1, 2):
                    raise ValueError(f"Unknown layer for {key}")
                shape = pad_shape(pad)
                ids = self.tree.query(shape, predicate="intersects")
                overlap = shp.area(shp.intersection(self.cells[ids], shape))
                if not overlap.sum() > 0:
                    raise ValueError(f"No thermal contact on {key}")
                points.extend(ids + self.layers.index(face)*n)
                weights.extend(overlap)
            node = size + number
            self.heat[node] = dev["power_w"]
            self.capacity[node] = dev.get("capacity_j_k", 0.0)
            coupling = np.array(weights) / sum(weights) / dev["theta_jb_k_w"]
            edges.append((np.full(len(points), node), np.asarray(points), coupling))
            self.devices.append((node, dev, land_ids))
        self.sinks = []
        for name in ("forced_convection", "heat_sinks"):
            for item in cfg.get(name, []):
                top = item["face"] == "top"
                ids, patch = self._contact(shp.box(*item["box_mil"]))
                if not top:
                    ids = ids + size - n
                h = cfg.get("h_top" if top else "h_bottom", 14.0)
                # A new boundary replaces the bare-face convection on its contact.
                self.cooling[ids] += (item.get("h_w_m2k", 0) - h) * patch
                if name == "heat_sinks":
                    sink = size + len(self.devices) + len(self.sinks)
                    self.sinks.append((sink,item))
                    self.capacity[sink] = item.get("capacity_j_k", 0)
                    self.cooling[sink] = 1 / item["theta_sa_k_w"]
                    through_pad = patch * item["pad_k_w_mk"] / (item["pad_mm"] * 1e-3)
                    edges.append((ids, np.full(len(ids),sink), through_pad))
        for item in cfg.get("ac_heat", []):
            center = shp.Point(*item["xy"])
            if not board.covers(center):
                raise ValueError("AC heat source outside board")
            ids, patch = self._contact(center.buffer(item.get("radius_mm", 0.25) / 0.0254))
            self.heat[ids + self.layers.index(item["layer_id"])*n] += item["power_w"] * patch / patch.sum()
        a, b, g = (np.concatenate(parts) for parts in zip(*edges))
        total = len(self.heat)
        self.K = coo_matrix((np.r_[g, g, -g, -g], (np.r_[a,b,a,b], np.r_[a,b,b,a])),
                            shape=(total, total)).tocsc() + diags(self.cooling)
        self.solve = factorized(self.K.tocsc())

    def _contact(self, shape):
        ids = self.tree.query(shape, predicate="intersects")
        patch = shp.area(shp.intersection(self.cells[ids], shape)) * MIL_TO_M**2
        valid = patch > 0
        if not valid.any():
            raise ValueError("Thermal boundary misses board")
        return ids[valid], patch[valid]

    def _coverage_samples(self):
        q = 10
        offsets = (np.arange(q) + 0.5) / q
        sx, sy = np.meshgrid(offsets, offsets)
        x0, y0, x1, y1 = self.boxes.T
        x = x0[:,None] + sx.ravel()*(x1-x0)[:,None]
        y = y0[:,None] + sy.ravel()*(y1-y0)[:,None]
        return shp.STRtree(shp.points(x.ravel(), y.ravel())), x.size

    def _coverage(self, copper, lid, tree, count):
        shapes = [i.shape for i in copper.items if i.layer_id == lid]
        if not shapes:
            return np.zeros(self.n)
        _, i = tree.query(shapes, predicate="intersects")
        occupied = np.zeros(count, dtype=bool)
        occupied[i] = True
        return occupied.reshape(self.n, -1).mean(axis=1)

    def xy_index(self, points):
        xy = np.asarray(points)
        if not np.all(shp.intersects_xy(self.board, xy[:,0], xy[:,1])):
            raise ValueError("Thermal source outside the board")
        i, j = self.tree.query(shp.points(xy), predicate="intersects")
        idx = np.full(len(xy), self.n, dtype=int)
        np.minimum.at(idx, i, j)
        if np.any(idx == self.n):
            raise ValueError("Thermal source outside the board")
        return idx

    def indices(self, lid, points):
        return self.xy_index(points) + self.layers.index(lid)*self.n

    def temperatures(self, temp):
        """Absolute land temperatures for parts, sampled axial temperatures for PDN conductors."""
        devices, conductors = {}, {}
        if self.samples is None:
            self.samples = self._sample_sites()
        for idx, (group, name) in self.samples:
            key = devices if group == "device" else conductors
            key.setdefault(name, []).append(float(temp[idx])+self.ambient)
        for node, dev, _ in self.devices:
            devices[dev["designator"]] = [float(temp[node])+self.ambient]
        return dict(device_temperatures_c={k:sum(v)/len(v) for k,v in devices.items()},
                    conductor_temperatures_c={k:sum(v)/len(v) for k,v in conductors.items()})

    def _sample_sites(self):
        from physpcb.physics.normalization import source_track_id
        sites = []
        # Stacked vias use a mean over all sampled copper midplanes. A separately
        # modeled component junction overrides its mean land temperature.
        for layer in self.layers:
            pts, owners = [], []
            for comp in self.project.components.values():
                for pad in comp.pads:
                    if pad.layer_id in (layer, 12):
                        pts.append((pad.x, pad.y))
                        owners.append(("device", comp.designator))
            for via in self.project.vias.values():
                pts.append((via.x, via.y))
                owners.append(("conductor", via.via_id))
            for tr in self.project.tracks.values():
                if tr.layer_id == layer:
                    for fraction in (1/6, 0.5, 5/6):
                        pts.append((tr.start_x + fraction*(tr.end_x-tr.start_x),
                                    tr.start_y + fraction*(tr.end_y-tr.start_y)))
                        owners.append(("conductor", source_track_id(tr)))
            if not pts:
                continue
            selection = np.flatnonzero(shp.intersects_xy(self.board,*np.asarray(pts).T))
            if len(selection):
                ids = self.indices(layer, np.asarray(pts)[selection])
                sites.extend((i, owners[idx]) for idx, i in zip(selection, ids))
        return sites

    def deposit(self, source, rows, scale):
        """Put package ESR in its thermal node when present and other losses at their contacts."""
        devices = {dev["designator"]: i for i, dev, _ in self.devices}
        for row in rows:
            watts = row["power_w"] * scale
            ref = row.get("designator")
            if ref in devices:
                source[devices[ref]] += watts
                continue
            xy, lid = tuple(row["xy"]), row["layer_id"]
            key = xy, lid
            if key not in self.deposition:
                point = shp.Point(xy)
                if not self.board.covers(point):
                    raise ValueError("Operating heat source outside board")
                ids, patch = self._contact(point.buffer(0.25/0.0254))
                self.deposition[key] = ids + self.layers.index(lid)*self.n, patch / patch.sum()
            sites, shape = self.deposition[key]
            source[sites] += watts*shape

    def required_pitch(self):
        pads = {p.pad_id: p for p in self.project.all_pads()}
        spans = [min(pads[pid].width, pads[pid].height)*0.0254 for _, _, ids in self.devices for pid in ids]
        spans.extend(2*s.get("radius_mm", 0.25) for s in self.ac_focus)
        return min(spans)/2 if spans else None

    def describe(self, temp):
        layers, devices = [], []
        for i, lid in enumerate(self.layers):
            values = temp[i*self.n:(i+1)*self.n]
            j = int(np.argmax(values))
            layers.append(dict(layer_id=lid, z_mm=float(self.z[i]*1000),
                               copper_fraction=float(self.fill[i] @ self.area / self.area.sum()),
                               peak_rise_c=float(values[j]), hotspot_mil=self.centers[j].tolist(),
                               mean_rise_c=float(values @ self.area / self.area.sum())))
        for node, dev, ids in self.devices:
            tj = self.ambient + float(temp[node])
            limit = dev.get("max_junction_c")
            devices.append(dict(**dev, junction_c=tj, contacts=ids,
                                within_limits=None if limit is None else tj <= limit))
        return dict(layers=layers, devices=devices, cells_per_layer=self.n, barrels=self.barrels,
                    refinement=self.refinement, refined_parents=self.refined,
                    min_pitch_mm=float(np.min(self.boxes[:,2:] - self.boxes[:,:2])*0.0254),
                    heat_sinks=[dict(**d, temperature_c=float(temp[i]+self.ambient),
                                     rejected_w=float(temp[i]*self.cooling[i])) for i,d in self.sinks],
                    forced_convection=self.cfg.get("forced_convection", []),
                    ac_heat_w=sum(s["power_w"] for s in self.cfg.get("ac_heat", [])),
                    pitch_mm=[self.dx*0.0254, self.dy*0.0254], estimated_stack=self.estimated,
                    h_top=self.cfg.get("h_top",14), h_bottom=self.cfg.get("h_bottom",14),
                    k_fr4=self.cfg.get("k_fr4",0.30), ambient_c=self.ambient)


class CoupledField:
    """The transpose of the branch-temperature interpolation deposits its heat."""

    def __init__(self, board, locations, branches, meshes, a, b, extra_heat):
        self.board, self.a, self.b = board, a, b
        self.operating = None
        ids = [board.indices(lid, [(x, y)])[0] for lid, x, y in locations]
        for layer, mesh, *_ in meshes:
            ids.extend(board.indices(layer, mesh.centers))
        self.ids = np.array(ids, dtype=int)
        self.extra = board.heat + np.bincount(self.ids, weights=extra_heat, minlength=len(board.heat))
        # Project trace Joule heat by actual intersection length rather than
        # forcing half of every long trace's heat into its endpoint cells.
        rows, cols, weights = [], [], []
        for i, br in enumerate(branches):
            if br["kind"] != "TRACK":
                continue
            line = shp.MultiLineString(br["segments"])
            cells = board.tree.query(line, predicate="intersects")
            lengths = shp.length(shp.intersection(board.cells[cells], line))
            total = lengths.sum()
            if not total > 0:
                raise ValueError("Trace outside thermal domain")
            rows.extend([i] * len(cells))
            cols.extend(cells + board.layers.index(br["layer_id"])*board.n)
            weights.extend(lengths/total)
        simple = np.ones(len(a), dtype=bool)
        simple[rows] = False
        edges = np.flatnonzero(simple)
        self.mapping = coo_matrix((np.r_[weights, np.full(2*len(edges),0.5)],
                                   (np.r_[np.asarray(rows,dtype=int), edges, edges],
                                    np.r_[np.asarray(cols,dtype=int), self.ids[a[edges]], self.ids[b[edges]]])),
                                  shape=(len(a),len(board.heat))).tocsr()

    def _electrical(self, temp, scale):
        from physpcb.physics.multiphysics import _laplacian
        r = self.r20 * (1 + ALPHA_CU * (self.board.ambient - 20 + self.mapping @ temp))
        if not np.isfinite(r).all() or np.min(r) <= 0:
            raise ValueError("Invalid layered copper resistivity")
        inject = self.injected * scale
        g = _laplacian(len(inject), self.a, self.b, 1/r)
        v = np.zeros(len(inject))
        if scale:
            v[self.keep] = spsolve(g[self.keep][:,self.keep], inject[self.keep])
        currents = (v[self.a] - v[self.b]) / r
        power = r * currents**2
        if (not np.isfinite(power).all()
                or np.max(np.abs(g @ v - inject)) > 1e-6*max(inject.max(),1e-12)
                or abs(inject @ v - power.sum()) > 0.005*max(power.sum(),1e-15)):
            raise ValueError("Layered electrical balance failed")
        return v, r, currents, power, g

    def _iterate(self, initial, solve, storage, current, heat, budget, spectrum=1.0):
        temp = initial.copy()
        if self.operating:
            self.operating.reset()
        for it in range(1,budget+1):
            v, r, currents, power, g = self._electrical(temp, current)
            source = heat * self.extra + self.mapping.T @ power
            if self.operating:
                self.operating.add(self, source, temp, current, spectrum, power)
            update = solve(source + storage * initial)
            if not np.isfinite(update).all() or update.min() < -1e-7:
                raise ValueError("Invalid layered thermal state")
            delta = float(np.max(np.abs(update - temp)))
            coupled = not self.operating or self.operating.record(it, delta, update)
            if delta < 0.01 and coupled:
                reject = float(self.board.cooling @ update)
                stored = storage * (update - initial)
                residual = self.board.K @ update + stored - source
                error = max(abs(reject + stored.sum() - source.sum()), abs(residual).max())
                error /= max(source.sum(), reject, abs(stored.sum()), 1e-12)
                if error > 0.01:
                    raise ValueError("Layered thermal energy balance failed")
                return v, update, r, currents, power, g, it, delta, float(error), reject
            temp = update
        if self.operating:
            raise ValueError("Joint DC/thermal/PDN impedance and power feedback did not converge")
        raise ValueError("Layered electrothermal feedback did not converge")

    def steady(self, r20, injected, source, budget):
        self.r20, self.injected = r20, injected
        self.keep = np.arange(len(injected)) != source
        v, t, *result = self._iterate(np.zeros_like(self.extra), self.board.solve, 0.0, 1, 1, budget)
        self.temp = t
        self.dc_powers = result[2]
        return v, t[self.ids], *result

    def summary(self):
        board = self.board
        info = board.describe(self.temp)
        outside = self.operating.outside_w if self.operating else 0
        if self.operating:
            info["ac_heat_w"] += self.operating.history[-1]["ac_w"]
        return dict(thermal_boundary="layered_3d", spreading_model="layered_fvm", ambient_c=board.ambient,
                    applied_heat_w=float(self.extra.sum())+outside, thermal_3d=info,
                    temperature_rise_c=float(self.temp[:board.n*len(board.layers)].max()))

    def transient(self, budget, *, runs, oz, element_limits):
        from physpcb.physics.transient import adaptive_transient
        return adaptive_transient(self, budget, runs, oz, element_limits or {})
