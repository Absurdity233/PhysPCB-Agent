"""Port-by-port small-signal verification on two independently extracted PCB states.

The model uses equipotential copper islands, trace/barrel RL, layer overlap
capacitance, and estimated package ESR/ESL. No hypothetical parts are added.
"""
from __future__ import annotations

import math
from collections import defaultdict
from pathlib import Path

import numpy as np
from scipy.sparse import coo_matrix
from scipy.sparse.linalg import splu
from shapely.errors import GEOSException
from shapely.geometry import LineString, Point
from shapely.ops import nearest_points

from physpcb.copper import CopperModel
from physpcb.models import PcbProjectModel, PowerSpec
from physpcb.parser import discover_project_files, parse_epcb2
from physpcb.physics.ir_drop import track_resistance_ohm, via_resistance_ohm
from physpcb.physics.loop_return import _is_gnd_net
from physpcb.physics.normalization import normalize_tracks, redundant_contacts
from physpcb.physics.pdn_sweep import adaptive_sweep
from physpcb.physics.pdn_peec import (
    EPS0, MIL_TO_M, estimate_cap_esr_esl, grover_trace_inductance_nh,
    parse_capacitance_farads, via_barrel_inductance_nh,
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


def _capacitors(board, net):
    caps = []
    for c in sorted(board.components.values(), key=lambda c: c.designator):
        if not c.designator.upper().startswith("C") or len(c.pads) != 2:
            continue
        p = next((p for p in c.pads if p.net_name == net), None)
        g = next((p for p in c.pads if _is_gnd_net(p.net_name)), None)
        if not (p and g):
            continue
        value = c.attrs.get("Value") if not c.value or c.value.startswith("={") else c.value
        farads = parse_capacitance_farads(str(value or ""))
        if not farads or not math.isfinite(farads) or farads <= 0:
            raise ValueError(f"Unknown capacitance for {c.designator}")
        resistance, esl_nh = estimate_cap_esr_esl(farads, c.footprint_name)
        caps.append((c.designator, p, g, (resistance, esl_nh * 1e-9, farads)))
    if not caps:
        raise ValueError("No identifiable rail-to-ground decoupling capacitors")
    return caps


class _Circuit:
    """Stamp RL branches between actual copper contacts, merging ideal junctions."""

    def __init__(self, board, model):
        self.board = board
        self.model = model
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
            coords = sorted(self.taps[i])
            for x, y in zip(coords, coords[1:]):
                a, b = self.root((i, x)), self.root((i, y))
                if a == b:
                    continue
                p, q = self.axes[i].interpolate(x), self.axes[i].interpolate(y)
                direction = math.atan2(q.y - p.y, q.x - p.x) % math.pi
                legs[a].append((b, width, direction, y - x))
                legs[b].append((a, width, direction, y - x))
        for node, neighbours in list(legs.items()):
            if node in protected or len(neighbours) != 2:
                continue
            (a, w, angle, l1), (b, w2, angle2, l2) = neighbours
            if a == b or w != w2 or abs(math.sin(angle - angle2)) > 1e-8:
                continue
            legs[a].remove((node, w, angle, l1))
            legs[b].remove((node, w2, angle2, l2))
            legs[a].append((b, w, angle, l1 + l2))
            legs[b].append((a, w, angle, l1 + l2))
            del legs[node]
        for a, neighbours in legs.items():
            for b, width, _, length in neighbours:
                if a < b:
                    r = track_resistance_ohm(length, width, oz)
                    l_h = grover_trace_inductance_nh(length, width, 1.378 * oz) * 1e-9
                    self.branches.append((a, b, (r, l_h, 0.0)))

    def stamp(self, active, oz, ports):
        model = self.model
        redundant = redundant_contacts(model)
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
                    rlc = via_resistance_ohm(d, h), via_barrel_inductance_nh(h, d) * 1e-9, 0.0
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
                        clip = self.axes[k].intersection(geometry)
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
                    area = a.shape.intersection(b.shape).area * MIL_TO_M**2
                    c = EPS0 * _ER * area / (self.depths.span_mm(first, second) * 1e-3)
                    if c > 0:
                        self.branches.append(((i, 0.0), (j, 0.0), (0.0, 0.0, c)))
                        total_c += c
        return total_c

    def frequency_response(self, source, ports):
        self.branches.append((*source, _VRM))
        nodes = {self.root(source[1]): -1}
        edges, series = [], []
        for a, b, rlc in self.branches:
            a, b = self.root(a), self.root(b)
            if a == b:
                continue
            edges.append((nodes.setdefault(a, len(nodes) - 1), nodes.setdefault(b, len(nodes) - 1)))
            series.append(rlc)
        n = len(nodes) - 1
        inj = np.zeros((n, len(ports)), dtype=complex)
        for index, pair in enumerate(ports):
            for sign, terminal in zip((1, -1), pair):
                node = nodes[self.root(terminal)]
                if node >= 0:
                    inj[node, index] += sign
        r, inductance, c = np.array(series).T
        if not np.isfinite(np.array(series)).all():
            raise ValueError("Invalid PDN parameters")
        inv_c = np.divide(1.0, c, out=np.zeros_like(c), where=c > 0)
        i, j = np.array(edges).T
        rows, cols = np.r_[i, j, i, j], np.r_[i, j, j, i]
        mask = (rows >= 0) & (cols >= 0)
        rows, cols = rows[mask], cols[mask]
        def response(hz):
            jw = 2j * np.pi * hz
            y = 1.0 / (r + jw * inductance + inv_c / jw)
            matrix = coo_matrix((np.r_[y, y, -y, -y][mask], (rows, cols)), shape=(n, n)).tocsc()
            v = splu(matrix).solve(inj)
            z = (v * inj).sum(axis=0)
            if (not np.isfinite(v).all() or np.any(z.real <= 0)
                    or np.max(np.abs(matrix @ v - inj)) > 1e-6):
                raise ValueError("AC current balance or passivity check failed")
            return np.abs(z) * 1e3
        return response, len(edges)


def _assemble(board, spec):
    board = normalize_tracks(board)
    caps = _capacitors(board, spec.net_name)
    model = CopperModel(board)
    circuit = _Circuit(board, model)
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
    for ref, p, g, rlc in caps:
        a, b = circuit.pad(p), circuit.pad(g)
        if model.components[a[0]] != supply or model.components[b[0]] != ground:
            raise ValueError(f"Disconnected decoupling capacitor {ref}")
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
    active = {i for i, label in enumerate(model.components) if label in {supply, ground}}
    plane_c = circuit.stamp(active, spec.copper_oz or board.copper_oz, [supply_pair, *load_pairs])
    solve, count = circuit.frequency_response(supply_pair, load_pairs)
    details = dict(
        port_references=refs, branch_count=count,
        decaps_f={ref: rlc[2] for ref, _, _, rlc in caps},
        plane_cap_pf=plane_c * 1e12, layer_depths_estimated=circuit.depths.estimated,
    )
    return solve, details


def _adaptive(networks, max_levels, max_points):
    hz, curves = adaptive_sweep(networks, _FREQ_HZ, max_levels, max_points)
    for _, details in networks:
        details["peak_port"] = details["port_references"][details["peak_port_index"] + 1]["terminal"]
    return hz, curves


def _extract(board, spec):
    """Evaluate one board with the same adaptive sweep used in revision checks."""
    network = _assemble(board, spec)
    hz, (curves,) = _adaptive([network], 16, 15000)
    return curves, dict(network[1], frequency_hz=hz.tolist())


def compare_pdn(before, after, spec: PowerSpec, *, reparse=True, max_levels=16, max_points=15000) -> dict:
    """Compare actual port impedances. In-memory mode is for search only."""
    result = dict(
        verified=False, changed=False, improved=False, regressed=False, file_bound=False,
        reason="", before_peak_mohm=None, after_peak_mohm=None, peak_reduction_db=None,
        before_sha256=None, after_sha256=None, net_name=spec.net_name,
        band_mhz=[0.1, 100.0], frequency_points=0, target_mohm=None, meets_target=None,
        initial_frequency_points=len(_FREQ_HZ), frequency_converged=False,
        model="RL traces and barrels, equipotential planes, estimated package ESR/ESL, no mutual inductance",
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
        if a is not b:
            networks.append(_assemble(b, spec))
        da, db = networks[0][1], networks[-1][1]
        if da["port_references"] != db["port_references"]:
            raise ValueError("PDN reference ports changed between revisions")
        hz, curves = _adaptive(networks, max_levels, max_points)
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
            meets_target=last <= target, peak_reduction_db=20 * math.log10(first / last),
            before=da, after=db, frequency_points=len(hz), frequency_converged=True,
        )
        if reparse:
            result.update(frequency_hz=hz.tolist(), before_mohm=ca.max(axis=1).tolist(),
                          after_mohm=cb.max(axis=1).tolist())
    except (ValueError, TypeError, KeyError, OSError, ArithmeticError, RuntimeError, GEOSException) as exc:
        result["reason"] = str(exc)
    return result
