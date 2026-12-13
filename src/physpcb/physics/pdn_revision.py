"""Port-by-port small-signal verification on two independently extracted PCB states.

The model uses equipotential copper islands, mutual partial inductances,
frequency-dependent losses and explicitly identified decoupling branches.
"""
from __future__ import annotations

import math
from collections import defaultdict
from pathlib import Path

import numpy as np
from shapely.errors import GEOSException
from shapely.geometry import LineString, Point
from shapely.ops import nearest_points

from physpcb.copper import CopperModel
from physpcb.models import PcbProjectModel, PowerSpec
from physpcb.parser import discover_project_files, parse_epcb2
from physpcb.physics.ir_drop import OZ_TO_M, VIA_PLATING_M, track_resistance_ohm, via_resistance_ohm
from physpcb.physics.pdn_materials import resolve_capacitor, validate_pdn_model, rail_specs
from physpcb.physics.pdn_coupling import coupled_response
from physpcb.physics.loop_return import _is_gnd_net
from physpcb.physics.normalization import normalize_tracks, redundant_contacts, source_track_id
from physpcb.physics.pdn_sweep import adaptive_sweep
from physpcb.physics.pdn_peec import (
    EPS0, MIL_TO_M, grover_trace_inductance_nh, via_barrel_inductance_nh,
)
from physpcb.physics.stackup import copper_depths
from physpcb.tx_engine import sha256_file

_FREQ_HZ = np.geomspace(1e5, 1e8, 301)
_VRM = (0.015, 250e-9, 0.0)  # series R [ohm], L [H], C [F] (zero means absent)
_ER = 4.5


def _read(value, reparse):
    if not reparse:
        if not isinstance(value, PcbProjectModel):
            raise ValueError("An in-memory comparison requires two parsed PCB models")
        return value, None
    if isinstance(value, PcbProjectModel):
        if not value.epcb2_path:
            raise ValueError("A saved .epcb2 is required for file-bound verification")
        path, uuid = Path(value.epcb2_path), value.pcb_doc_uuid or None
    else:
        _, path, _ = discover_project_files(value)
        uuid = None
    digest = sha256_file(path)
    board = parse_epcb2(path if isinstance(value, PcbProjectModel) else value, pcb_uuid=uuid)
    if not board.pcb_doc_uuid or Path(board.epcb2_path).resolve() != path.resolve():
        raise ValueError("Cannot identify the saved PCB")
    return board, digest


def _capacitors(board, net, bias, options):
    caps = []
    for c in sorted(board.components.values(), key=lambda c: c.designator):
        if not c.designator.upper().startswith("C") or len(c.pads) != 2:
            continue
        p = next((p for p in c.pads if p.net_name == net), None)
        g = next((p for p in c.pads if _is_gnd_net(p.net_name)), None)
        if not (p and g):
            continue
        if (c.designator.upper() in options.get("dnp", []) or
                str(c.attrs.get("PhysPCB DNP", "")).strip().lower() == "yes"):
            rlc, detail = None, None
        else:
            rlc, detail = resolve_capacitor(c, bias, options)
        caps.append((c.designator, p, g, rlc, detail))
    refs = {c[0].upper() for c in caps}
    if len(refs) != len(caps):
        raise ValueError("Duplicate decoupling capacitor designator")
    if not caps:
        raise ValueError("No identifiable rail-to-ground decoupling capacitors")
    return caps


class _Circuit:
    """Stamp RL branches between actual copper contacts, merging ideal junctions."""

    def __init__(self, board, model, options):
        self.board = board
        self.model = model
        self.options = options
        self.temperature = options.get("temperature_c", 25.0)
        self.conductors = {}
        self.heat_nodes = {}
        self.packages = {}
        self.esr_curves = {}
        self.planes = set()
        self.depths = copper_depths(board, model.layers)
        self.pad_ids = defaultdict(list)
        self.axes = {}
        self.taps = defaultdict(set)
        self.parent = {}
        self.branches = []
        self.drills = {p.pad_id: p.hole_diameter for p in board.all_pads()}
        for i, item in enumerate(model.items):
            if item.kind == "PAD":
                self.pad_ids[item.element_id].append(i)
            elif item.kind == "TRACK":
                self.axes[i] = LineString(model.track_ends[item.element_id])

    def branch_temp(self, index):
        item = self.model.items[index]
        key = item.element_id if item.kind != "TRACK" else source_track_id(self.board.tracks[item.element_id])
        return self.options.get("conductor_temperatures_c", {}).get(key, self.temperature)

    def root(self, node):
        while node in self.parent:
            nxt = self.parent[node]
            self.parent[node] = self.parent.get(nxt, nxt)
            node = nxt
        return node

    def join(self, a, b):
        a, b = self.root(a), self.root(b)
        if a != b:
            self.parent[max(a, b)] = min(a, b)

    def tap(self, i, point):
        t = round(self.axes[i].project(point), 7) if i in self.axes else 0.0
        self.taps[i].add(t)
        return i, t

    def pad(self, p, layer=None):
        ids = self.pad_ids[p.pad_id]
        if layer is not None:
            ids = [i for i in ids if self.model.items[i].layer_id == layer]
        if len(ids) != 1:
            raise ValueError(f"Ambiguous or missing pad layer for {p.designator}.{p.num}")
        return self.tap(ids[0], Point(p.x, p.y))

    def terminal(self, net, xy=None, layer_id=None, designator=None, pin=None, pad_id=None, **_):
        if xy is None:
            if not (designator or pad_id):
                raise ValueError("A power terminal requires a coordinate or a pad")
            matches = [p for p in self.board.all_pads() if p.net_name == net
                       and (not designator or p.designator.upper() == designator.upper())
                       and (not pad_id or p.pad_id == pad_id) and (pin is None or p.num == str(pin))]
            if len(matches) != 1:
                raise ValueError("Unresolved or ambiguous power terminal")
            p = matches[0]
            ids = self.pad_ids[p.pad_id]
            xy, owner, label = (p.x, p.y), p.component_id, f"{p.designator}.{p.num}"
        else:
            if designator or pad_id or pin is not None:
                raise ValueError("Mixed pad and coordinate terminal")
            point = Point(xy)
            ids = [i for lid in self.model.layers for i in self.model.query(lid, point)
                   if self.model.items[i].net_name == net and
                   (self.model.items[i].shape.covers(point) or (self.model.items[i].kind in {"VIA", "PAD"}
                                                               and self.model.items[i].xy == tuple(xy)))]
            owner, label = None, str(tuple(xy))
        if layer_id is not None:
            ids = [i for i in ids if self.model.items[i].layer_id == layer_id]
        if (len({self.model.components[i] for i in ids}) != 1
                or len({self.model.items[i].layer_id for i in ids}) != 1):
            raise ValueError(f"Missing or ambiguous copper at {label}")
        pads = [i for i in ids if self.model.items[i].kind == "PAD"]
        if len(pads) > 1:
            raise ValueError(f"Ambiguous pads at {label}")
        if pads:
            matched = self.model.items[pads[0]].element_id
            pad = next(p for p in self.board.all_pads() if p.pad_id == matched)
            owner, label = pad.component_id, f"{pad.designator}.{pad.num}"
        i = pads[0] if pads else min(ids, key=lambda i: (self.model.items[i].kind == "TRACK", i))
        return self.tap(i, Point(xy)), owner, label, xy

    def _stamp_runs(self, active, oz, ports):
        # Grover inductance is not additive over arbitrary LINE record splits.
        # Keep tap points, physical contacts, width changes and corners.
        protected = {self.root(t) for pair in ports for t in pair}
        protected.update(self.root((i, 0.0)) for i in active if i not in self.axes)
        legs = defaultdict(list)
        for i in sorted(self.axes.keys() & active):
            width = self.board.tracks[self.model.items[i].element_id].width
            temp = self.branch_temp(i)
            coords = sorted(self.taps[i])
            for x, y in zip(coords, coords[1:]):
                a, b = self.root((i, x)), self.root((i, y))
                if a == b:
                    continue
                p, q = self.axes[i].interpolate(x), self.axes[i].interpolate(y)
                direction = math.atan2(q.y - p.y, q.x - p.x) % math.pi
                depth = self.depths.z_mm[self.model.items[i].layer_id] * 1e-3
                start = (p.x * MIL_TO_M, p.y * MIL_TO_M, depth)
                end = (q.x * MIL_TO_M, q.y * MIL_TO_M, depth)
                legs[a].append((b, width, direction, y - x, start, end, temp))
                legs[b].append((a, width, direction, y - x, end, start, temp))
        for node, neighbours in list(legs.items()):
            if node in protected or len(neighbours) != 2:
                continue
            (a, w, angle, l1, p, start, t1), (b, w2, angle2, l2, q, end, t2) = neighbours
            if a == b or w != w2 or abs(math.sin(angle - angle2)) > 1e-8:
                continue
            legs[a].remove((node, w, angle, l1, start, p, t1))
            legs[b].remove((node, w2, angle2, l2, end, q, t2))
            t = (t1*l1 + t2*l2) / (l1+l2)
            legs[a].append((b, w, angle, l1 + l2, start, end, t))
            legs[b].append((a, w, angle, l1 + l2, end, start, t))
            del legs[node]
        for a, neighbours in legs.items():
            for b, width, _, length, start, end, temp in neighbours:
                if a < b:
                    r = track_resistance_ohm(length, width, oz, temp)
                    l_h = grover_trace_inductance_nh(length, width, 1.378 * oz) * 1e-9
                    lid = min(self.depths.z_mm, key=lambda key: abs(self.depths.z_mm[key]*1e-3-start[2]))
                    self.heat_nodes[len(self.branches)] = [(lid, tuple((x+y)/(2*MIL_TO_M)
                                                                       for x,y in zip(start[:2],end[:2])))]
                    self.conductors[len(self.branches)] = dict(
                        kind="TRACK", start_m=start, end_m=end, thickness_m=OZ_TO_M * oz, temperature_c=temp,
                        width_m=width * MIL_TO_M, radius_m=0.5 * (width * MIL_TO_M + OZ_TO_M * oz),
                    )
                    self.branches.append((a, b, (r, l_h, 0.0)))

    def stamp(self, active, oz, ports, memo=None):
        model = self.model
        # A single operating-point solve owns this cache, bound to its normalized PCB.
        cache = {} if memo is None else memo
        if "redundant" not in cache:
            cache["redundant"] = redundant_contacts(model)
        redundant = cache["redundant"]
        def overlap_of(i, j):
            if (i, j) not in cache:
                cache[i, j] = self.axes.get(i, model.items[i].shape).intersection(model.items[j].shape)
            return cache[i, j]
        sheets = {"POUR", "FILL"}
        for i in sorted(active):
            a = model.items[i]
            for j in sorted(model.neighbors[i]):
                if j <= i or (i, j) in redundant:
                    continue
                b = model.items[j]
                if a.layer_id != b.layer_id:
                    h = self.depths.span_mm(a.layer_id, b.layer_id)
                    d = (self.board.vias[a.element_id].hole_diameter if a.kind == "VIA"
                         else self.drills[a.element_id])
                    temp = self.branch_temp(i)
                    rlc = via_resistance_ohm(d, h, temp), via_barrel_inductance_nh(h, d) * 1e-9, 0.0
                    self.heat_nodes[len(self.branches)] = [(a.layer_id, a.xy), (b.layer_id, b.xy)]
                    xy = tuple(v * MIL_TO_M for v in a.xy)
                    self.conductors[len(self.branches)] = dict(
                        kind="VIA", start_m=(*xy, self.depths.z_mm[a.layer_id]*1e-3), temperature_c=temp,
                        end_m=(*xy, self.depths.z_mm[b.layer_id]*1e-3), thickness_m=VIA_PLATING_M,
                        width_m=math.pi * (d * MIL_TO_M - VIA_PLATING_M), radius_m=d * MIL_TO_M / 2,
                    )
                    self.branches.append(((i, 0.0), (j, 0.0), rlc))
                elif i in self.axes and j in self.axes:
                    p, q = nearest_points(self.axes[i], self.axes[j])
                    self.join(self.tap(i, p), self.tap(j, q))
                elif i in self.axes or j in self.axes:
                    k, other = (i, j) if i in self.axes else (j, i)
                    geometry = model.items[other].shape
                    first, _ = nearest_points(self.axes[k], Point(model.items[other].xy))
                    if model.items[other].kind in sheets:
                        first, _ = nearest_points(self.axes[k], geometry)
                    self.join(self.tap(k, first), (other, 0.0))
                    # Collapse portions embedded in an equipotential copper sheet.
                    if model.items[other].kind in sheets:
                        clip = overlap_of(k, other)
                        for part in getattr(clip, "geoms", (clip,)):
                            if not part.is_empty and part.geom_type == "LineString":
                                for pt in part.boundary.geoms:
                                    self.join(self.tap(k, pt), (other, 0.0))
                else:
                    self.join((i, 0.0), (j, 0.0))
        self._stamp_runs(active, oz, ports)
        # Only overlapping connected copper faces on adjacent layers contribute.
        planes = defaultdict(list)
        for i in sorted(active):
            if model.items[i].kind in sheets:
                planes[model.items[i].layer_id].append(i)
        total_c = 0.0
        for first, second in zip(model.layers, model.layers[1:]):
            for i in planes[first]:
                for j in planes[second]:
                    a, b = model.items[i], model.items[j]
                    if a.net_name == b.net_name:
                        continue
                    overlap = overlap_of(i, j)
                    area = overlap.area * MIL_TO_M**2
                    c = EPS0 * _ER * area / (self.depths.span_mm(first, second) * 1e-3)
                    if c > 0:
                        xy = overlap.representative_point().coords[0]
                        self.heat_nodes[len(self.branches)] = [(first, xy), (second, xy)]
                        self.planes.add(len(self.branches))
                        self.branches.append(((i, 0.0), (j, 0.0), (0.0, 0.0, c)))
                        total_c += c
        return total_c

    def shared_return(self, ground, sources, ports, rails, rail_ids):
        """DC currents enter at each load return and leave at the matching supply return."""
        from scipy.sparse import coo_matrix
        from scipy.sparse.linalg import spsolve

        branches = []
        nodes = {}
        def index(terminal):
            return nodes.setdefault(self.root(terminal), len(nodes))

        for k in self.conductors:
            a, b, (r, _, _) = self.branches[k]
            if self.model.components[a[0]] == ground and self.root(a) != self.root(b):
                branches.append((index(a), index(b), r, k))
        source_ground = [index(pair[1]) for pair in sources]
        load_ground = [index(pair[1]) for pair in ports]
        loads = [ld["current_a"] for spec in rails for ld in spec.loads if ld.get("current_a", 0) > 0]
        current = np.zeros(len(nodes))
        for rail_id, node, amps in zip(rail_ids, load_ground, loads):
            current[node] += amps
            current[source_ground[rail_id]] -= amps
        potential = np.zeros(len(nodes))
        if len(nodes) > 1:
            if not branches:
                raise ValueError("No DC path through the shared return")
            a, b, resistance, _ = map(np.asarray, zip(*branches))
            conductance = 1 / resistance
            y = coo_matrix((np.r_[conductance, conductance, -conductance, -conductance],
                            (np.r_[a,b,a,b],np.r_[a,b,b,a])), shape=(len(nodes),len(nodes))).tocsc()
            potential[1:] = spsolve(y[1:,1:], current[1:])
            if not np.isfinite(potential).all() or np.max(abs(y @ potential - current)) > 1e-6*sum(loads):
                raise ValueError("Shared return failed DC current balance")
        heat = defaultdict(float)
        for u, v, r, k in branches:
            power = float((potential[u] - potential[v])**2 / r)
            for location in self.heat_nodes[k]:
                heat[location] += power / len(self.heat_nodes[k])
        if not math.isclose(sum(heat.values()), float(potential @ current), rel_tol=1e-6, abs_tol=1e-13):
            raise ValueError("Shared return failed DC power balance")
        drop = {rail.net_name:0.0 for rail in rails}
        values = []
        for rail_id, node in zip(rail_ids, load_ground):
            voltage = float((potential[node] - potential[source_ground[rail_id]]) * 1000)
            ref = rails[rail_id].net_name
            drop[ref] = max(drop[ref], voltage)
            values.append(voltage)
        return dict(ground_heat=[dict(layer_id=layer, xy=list(xy), power_w=w)
                                 for (layer,xy),w in sorted(heat.items()) if w > 0],
                    ground_drop_mv=drop, ground_ports_mv=values, ground_joule_w=sum(heat.values()))

    def frequency_response(self, sources, ports, rails, rail_ids):
        for source in sources:
            self.branches.append((*source, _VRM))
        nodes = {self.root(sources[0][1]): -1}
        edges, series = [], []
        locations, voltage_sources, packages = {}, [], {}
        conductors, planes, esrs = {}, [], {}
        for index, (a, b, rlc) in enumerate(self.branches):
            a, b = self.root(a), self.root(b)
            if a == b and index not in self.conductors:
                continue
            if index in self.conductors:
                conductors[len(edges)] = self.conductors[index]
            if index in self.planes:
                planes.append(len(edges))
            if index in self.esr_curves:
                esrs[len(edges)] = self.esr_curves[index]
            if index in self.heat_nodes:
                locations[len(edges)] = self.heat_nodes[index]
            if index in self.packages:
                packages[len(edges)] = self.packages[index]
            if index >= len(self.branches) - len(sources):
                voltage_sources.append(len(edges))
            edges.append((nodes.setdefault(a, len(nodes) - 1), nodes.setdefault(b, len(nodes) - 1)))
            series.append(rlc)
        n = len(nodes) - 1
        inj = np.zeros((n, len(ports)))
        for index, pair in enumerate(ports):
            for sign, terminal in zip((1, -1), pair):
                node = nodes[self.root(terminal)]
                if node >= 0:
                    inj[node, index] += sign
        incidence = np.zeros((n, len(edges)))
        for k, (a, b) in enumerate(edges):
            if a >= 0:
                incidence[a, k] += 1
            if b >= 0:
                incidence[b, k] -= 1
        response, detail = coupled_response(incidence, inj, series, conductors, planes, esrs, self.options,
                                             voltage_sources=voltage_sources, port_rails=rail_ids,
                                             nominal=[r.nominal_voltage_v for r in rails],
                                             limits=[r.max_drop_mv for r in rails])
        detail.update(_operating_losses(response, self.options.get("spectrum", []), len(ports), locations,
                                        voltage_sources, packages))
        return response, len(edges), detail


def _operating_losses(solve, spectrum, count, locations, voltage_sources, packages):
    harmonics = defaultdict(lambda: np.zeros(count, dtype=complex))
    for tone in spectrum:
        port = tone.get("port", 0)
        if port >= count:
            raise ValueError("Spectrum refers to missing PDN port")
        harmonics[tone["frequency_hz"]][port] += tone["rms_a"] * np.exp(1j*math.radians(tone.get("phase_deg", 0)))
    heat = defaultdict(float)
    rows = []
    for frequency, amps in sorted(harmonics.items()):
        watts, record = solve(frequency, excitation_a=amps)
        external = float(watts[voltage_sources].sum())
        decoupling = {ref: float(watts[i]) for i, ref in packages.items()}
        record.update(off_board_vrm_w=external, board_w=float(watts.sum()-external),
                      capacitor_esr_w=sum(decoupling.values()), capacitor_losses_w=decoupling)
        rows.append(record)
        for index, contacts in locations.items():
            for location in contacts:
                heat[(*location, packages.get(index, ""))] += float(watts[index]/len(contacts))
    if not math.isclose(sum(heat.values()), sum(r["board_w"] for r in rows), rel_tol=1e-6, abs_tol=1e-13):
        raise ValueError("Unassigned PDN heat")
    return dict(ac_heat=[dict(layer_id=layer, xy=list(xy), power_w=w,
                              **({"designator": ref} if ref else {}))
                         for (layer, xy, ref), w in sorted(heat.items()) if w > 0], spectrum=rows)


def _attach_rail(board, model, circuit, spec, caps):
    source = circuit.terminal(spec.net_name, spec.source_xy, spec.source_layer_id,
                              spec.source_designator, spec.source_pin, spec.source_pad_id)
    loads = [(circuit.terminal(spec.net_name, **ld), ld.get("return_pad"))
             for ld in spec.loads if ld.get("current_a", 0) > 0]
    if not loads:
        raise ValueError("No loaded PDN ports")
    supply = model.components[source[0][0]]
    ground = model.components[circuit.pad(caps[0][2])[0]]
    if supply == ground:
        raise ValueError("Identical supply and ground")
    ground_name = caps[0][2].net_name
    for _, a, b in model.shorts:
        if any(x.startswith(f"{name} ") for x in (a, b) for name in (spec.net_name, ground_name)):
            raise ValueError("Foreign copper intersects PDN")
    for ref, p, g, rlc, info in caps:
        if rlc is None:
            continue
        a, b = circuit.pad(p), circuit.pad(g)
        if model.components[a[0]] != supply or model.components[b[0]] != ground:
            raise ValueError(f"Disconnected decoupling capacitor {ref}")
        if info["esr_curve"]:
            circuit.esr_curves[len(circuit.branches)] = info["esr_curve"]
        circuit.packages[len(circuit.branches)] = ref
        circuit.heat_nodes[len(circuit.branches)] = [(p.layer_id, (p.x, p.y)), (g.layer_id, (g.x, g.y))]
        circuit.branches.append((a, b, rlc))
    return_pads = [p for p in board.all_pads() if p.net_name == ground_name]
    refs = []

    def port(term, reference):
        node, owner, label, _ = term
        if model.components[node[0]] != supply:
            raise ValueError(f"Disconnected PDN port {label}")
        # Resolve identity before connectivity. Filtering out disconnected pads first
        # would silently replace a broken terminal with a different reference.
        same_component = [p for p in return_pads if owner and p.component_id == owner]
        if reference is None:
            candidates = same_component
        else:
            from physpcb.project_config import _return_pad
            reference = _return_pad(reference, f"{label} return")
            if "pad_id" in reference:
                candidates = [p for p in return_pads if p.pad_id == reference["pad_id"]]
            else:
                candidates = [p for p in return_pads
                              if p.designator.upper() == reference["designator"].upper()
                              and p.num == reference["pin"]]
        if len(candidates) != 1:
            raise ValueError(f"Missing or ambiguous return pad for {label}")
        g = candidates[0]
        if same_component and g.component_id != owner:
            raise ValueError(f"Cannot replace an existing return pin on {label}")
        ref = circuit.pad(g, (reference or {}).get("layer_id"))
        if model.components[ref[0]] != ground:
            raise ValueError(f"Disconnected return pad {g.designator}.{g.num} for {label}")
        refs.append({"terminal": label, "terminal_layer": model.items[node[0]].layer_id,
                     "ground": f"{g.designator}.{g.num}", "ground_id": g.pad_id,
                     "ground_layer": model.items[ref[0]].layer_id, "estimated": False,
                     "resolution": "explicit" if reference else "unique_component_pad"})
        return node, ref

    supply_pair = port(source, spec.source_return)
    load_pairs = [port(load, reference) for load, reference in loads]
    if any(load[0] == supply_pair[0] for load in load_pairs):
        raise ValueError("PDN load and source share the same supply terminal")
    return supply, ground, supply_pair, load_pairs, refs


def _assemble(board, spec, *, model=None, memo=None):
    if model is None:
        board = normalize_tracks(board)
        model = CopperModel(board)
    options = validate_pdn_model(spec.pdn_model)
    rails = rail_specs(spec)
    circuit = _Circuit(board, model, options)
    caps, sources, ports, refs, rail_ids, targets = [], [], [], [], [], []
    supplies, grounds, labels = set(), set(), []
    curves = [options.get("target_curve")] + [r.get("target_curve") for r in options.get("rails", [])]
    for index, (rail, curve) in enumerate(zip(rails, curves)):
        local = _capacitors(board, rail.net_name, rail.nominal_voltage_v, options)
        supply, ground, source, loads, terminals = _attach_rail(board, model, circuit, rail, local)
        amps = sum(t["current_a"] for t in rail.loads if t.get("current_a", 0) > 0)
        limit = 100.0 * rail.nominal_voltage_v / amps
        curve = curve or [[1e5, limit], [1e8, limit]]
        for ref in terminals:
            ref["rail"] = rail.net_name
        caps.extend(local)
        refs.extend(terminals)
        labels.extend(r["terminal"] for r in terminals[1:])
        supplies.add(supply)
        grounds.add(ground)
        sources.append(source)
        ports.extend(loads)
        rail_ids.extend([index]*len(loads))
        targets.extend([curve]*len(loads))
    known = {ref.upper() for ref, *_ in caps}
    if (set(options.get("capacitors", {})) | set(options.get("dnp", []))) - known:
        raise ValueError("Configured PDN capacitor is missing or on a different rail")
    if len(grounds) != 1 or len(supplies) != len(rails) or grounds & supplies:
        raise ValueError("Additional PDN rails require distinct supplies and a connected common return")
    active = {i for i, label in enumerate(model.components) if label in supplies | grounds}
    plane_c = circuit.stamp(active, spec.copper_oz or board.copper_oz, [*sources, *ports], memo)
    ground_dc = circuit.shared_return(next(iter(grounds)), sources, ports, rails, rail_ids)
    solve, count, em = circuit.frequency_response(sources, ports, rails, rail_ids)
    dnp = sorted(cap[0] for cap in caps if cap[3] is None)
    caps = [cap for cap in caps if cap[3] is not None]
    details = dict(
        port_references=refs, branch_count=count, **ground_dc,
        rails=[rail.net_name for rail in rails], port_rails=[rails[i].net_name for i in rail_ids],
        port_labels=labels,
        targets=targets, dnp=dnp,
        ac_heat=em.pop("ac_heat"), spectrum=em.pop("spectrum"), transient=em.pop("transient", None),
        decaps_f={ref: rlc[2] for ref, _, _, rlc, _ in caps},
        capacitor_models={ref: info for ref, _, _, _, info in caps}, electromagnetics=em,
        plane_cap_pf=plane_c * 1e12, layer_depths_estimated=circuit.depths.estimated,
    )
    return solve, details


def _ratios(hz, curve, targets):
    limits = np.array([np.interp(np.log(hz), np.log(np.array(points)[:, 0]), np.array(points)[:, 1])
                       for points in targets]).T
    return curve / limits, limits


def _adaptive(networks, max_levels, max_points, refine=False):
    seed = np.geomspace(1e5, 1e8, 601) if refine else _FREQ_HZ
    corners = [x for _, info in networks for target in info["targets"] for x, _ in target]
    seed = np.unique(np.r_[seed, corners])
    hz, curves = adaptive_sweep(networks, seed, max_levels, max_points, refine=refine, ratios=_ratios)
    for (solve, details), curve in zip(networks, curves):
        details["peak_port"] = details["port_labels"][details["peak_port_index"]]
        ratio, limits = _ratios(hz, curve, details["targets"])
        i, p = np.unravel_index(np.argmax(ratio), ratio.shape)
        trans = details["transient"]
        details.update(worst_ratio=float(ratio[i,p]), worst_frequency_hz=float(hz[i]),
                       worst_port=details["port_labels"][p], worst_rail=details["port_rails"][p],
                       worst_target_mohm=float(limits[i,p]), worst_mohm=float(curve[i,p]),
                       meets_target=bool(ratio[i,p] <= 1 and (not trans or trans["meets_target"])))
        if len(details["rails"]) > 1:
            z = solve(hz[i], port_matrix=True)
            details["transfer_mohm_at_worst"] = (np.abs(z)*1000).tolist()
        solve(details["peak_freq_hz"], loss_port=details["peak_port_index"])
    return hz, curves


def _extract(board, spec):
    """Evaluate one board with the same adaptive sweep used in revision checks."""
    network = _assemble(board, spec)
    hz, (curves,) = _adaptive([network], 16, 15000)
    return curves, dict(network[1], frequency_hz=hz.tolist())


def ac_losses(board, spec):
    """Evaluate only operating harmonics for electrothermal iterations."""
    if not spec.pdn_model.get("spectrum") and not spec.pdn_model.get("rails"):
        return {"ac_heat": [], "spectrum": [], "ground_heat": [], "ground_drop_mv": {}, "ground_joule_w": 0.0}
    _, info = _assemble(board, spec)
    return {key:info[key] for key in ("ac_heat", "spectrum", "capacitor_models",
                                     "ground_heat", "ground_drop_mv", "ground_ports_mv", "ground_joule_w")}


def compare_pdn(before, after, spec: PowerSpec, *, reparse=True, max_levels=16, max_points=15000,
                after_spec=None, refine=False, include_curves=False) -> dict:
    """Compare actual port impedances. In-memory mode is for search only."""
    result = dict(
        verified=False, changed=False, improved=False, regressed=False, file_bound=False,
        reason="", before_peak_mohm=None, after_peak_mohm=None, peak_reduction_db=None,
        before_sha256=None, after_sha256=None, net_name=spec.net_name,
        band_mhz=[0.1, 100.0], frequency_points=0, target_mohm=None, meets_target=None,
        initial_frequency_points=len(_FREQ_HZ), frequency_converged=False,
        model="Coupled traces and barrels, equipotential planes, frequency-dependent losses, package RLC",
        vrm_r_ohm=_VRM[0], vrm_l_h=_VRM[1], relative_permittivity=_ER,
    )
    try:
        currents = [float(ld.get("current_a", 0)) for ld in spec.loads]
        if not all(math.isfinite(i) and i >= 0 for i in currents):
            raise ValueError("Invalid load current")
        load_a = sum(currents)
        if not (math.isfinite(load_a) and load_a > 0 and math.isfinite(spec.nominal_voltage_v)
                and spec.nominal_voltage_v > 0):
            raise ValueError("Invalid PDN current or voltage")
        a, ha = _read(before, reparse)
        b, hb = _read(after, reparse)
        if a.pcb_doc_uuid != b.pcb_doc_uuid:
            raise ValueError("PCB UUID mismatch")
        networks = [_assemble(a, spec)]
        if a is not b or after_spec is not None and after_spec != spec:
            networks.append(_assemble(b, after_spec or spec))
        da, db = networks[0][1], networks[-1][1]
        if da["port_references"] != db["port_references"] or da["targets"] != db["targets"]:
            raise ValueError("PDN reference ports changed between revisions")
        hz, curves = _adaptive(networks, max_levels, max_points, refine)
        ca, cb = curves[0], curves[-1]
        if reparse and (sha256_file(a.epcb2_path) != ha or sha256_file(b.epcb2_path) != hb):
            raise ValueError("PCB changed during PDN verification")
        first, last = da["peak_mohm"], db["peak_mohm"]
        changed = not np.allclose(ca, cb, rtol=1e-7, atol=0.0)
        # Apply the same 5% ripple and half-load step to both PCB states.
        transient = 0.5 * load_a
        target = 1000 * spec.nominal_voltage_v * 0.05 / transient
        result.update(
            verified=True, changed=changed, improved=last < first * (1 - 1e-7),
            regressed=last > first * (1 + 1e-7), file_bound=reparse,
            reason="Recomputed from saved PCB files" if reparse else "Candidate model only",
            pcb_uuid=a.pcb_doc_uuid, before_sha256=ha, after_sha256=hb,
            before_peak_mohm=first, after_peak_mohm=last,
            target_mohm=target, transient_current_a=transient, ripple_pct=5.0,
            meets_target=db["meets_target"], peak_reduction_db=20 * math.log10(first / last),
            before_worst_ratio=da["worst_ratio"], worst_ratio=db["worst_ratio"],
            worst_frequency_hz=db["worst_frequency_hz"], worst_port=db["worst_port"],
            worst_rail=db["worst_rail"], worst_target_mohm=db["worst_target_mohm"],
            worst_mohm=db["worst_mohm"], refined=refine,
            before=da, after=db, frequency_points=len(hz), frequency_converged=True,
        )
        if reparse or include_curves:
            result.update(frequency_hz=hz.tolist(), before_mohm=ca.max(axis=1).tolist(),
                          after_mohm=cb.max(axis=1).tolist())
    except (ValueError, TypeError, KeyError, OSError, ArithmeticError, RuntimeError, GEOSException) as exc:
        result["reason"] = str(exc)
    return result
