"""Conservative, file-backed repairs for boards with adjacent supply and return planes.

The pour preview can only subtract copper from a previously valid snapshot. It is
not an editor rebuild. Official delivery still uses the normal save/reopen gate.
"""
from __future__ import annotations

from dataclasses import replace
import json
import math

from shapely import STRtree, prepare
from shapely.geometry import LineString, Point, Polygon, box
from shapely.ops import unary_union

from physpcb.copper import CopperModel, pad_shape, region_shape, solid_components, track_shape
from physpcb.models import MIL_TO_MM
from physpcb.operators import op_fix_silkscreen_and_dfm
from physpcb.physics.loop_return import _is_gnd_net
from physpcb.physics.pdn_peec import parse_capacitance_farads
from physpcb.topology import compare_topology
from physpcb.tx_engine import make_via_payload, new_element_id


def _template(project, rail, ground):
    for comp in sorted(project.components.values(), key=lambda c: c.designator):
        if (comp.designator.upper().startswith("C") and comp.device_uuid and comp.footprint_uuid
                and comp.layer_id == 1 and comp.angle == -90 and len(comp.pads) == 2
                and {p.net_name for p in comp.pads} == {rail, ground}
                and comp.attrs.get("Add into BOM") == "yes"
                and comp.attrs.get("PhysPCB DNP") != "yes"
                and str(comp.footprint_name).upper() == "C0402"
                and math.isclose(parse_capacitance_farads(comp.attrs.get("Value", "")) or 0, 1e-7)):
            return comp
    return None


def plane_plans(project, config, snap):
    opts = config.optimization
    if (config.lock.forbid_layer_change or config.lock.forbid_trace_widening or
            config.lock.locked_nets or not opts.require_pdn or opts.decoupling or
            not project.board_outline or not project.pours):
        return []
    rail = config.power_spec.net_name
    inner = {r.net_name for r in project.pours.values() if r.layer_id >= 15 and r.connectivity_polygons}
    grounds = [n for n in inner if _is_gnd_net(n)]
    if (rail not in inner or len(grounds) != 1 or not _template(project, rail, grounds[0])
            or not any(t.return_kind == "decoupling_cap" and {t.ref_from_net, t.ref_to_net} ==
                       {rail, grounds[0]} for t in snap.loop_return.layer_transitions)):
        return []
    return [("plane_repair", dict(ground=grounds[0], fanout=12))]


def _paths(poly, scale=1):
    out = []
    for ring in [poly.exterior, *poly.interiors]:
        coords = [round(v/scale, 8) for xy in ring.coords for v in xy]
        out.append([*coords[:2], "L", *coords[2:]])
    return out


def _fill(layer, net, poly):
    return ("FILL", new_element_id(),
            dict(partitionId="", groupId=0, netName=net, layerId=layer, width=0.2, fillStyle="SOLID",
                 path=_paths(poly), locked=False, zIndex=-1, isBridgingCopper=False, networkList=[], refs=[]))


def _via(net, xy):
    return ("VIA", new_element_id(), make_via_payload(
        net_name=net, center_x=xy[0], center_y=xy[1], hole_diameter=12, via_diameter=20.5))


def _trim_pours(project, cuts, clearance, copper):
    records = []
    for uid, pour in sorted(project.pours.items()):
        old = region_shape(pour)
        if old.is_empty:
            raise ValueError("Cannot trim missing or stale plane copper")
        obstacles = [shape.buffer(clearance) for net, layer, shape in cuts
                     if layer in (None, pour.layer_id) and net != pour.net_name]
        if not obstacles:
            continue
        keepout = unary_union(obstacles)
        if not old.intersects(keepout):
            continue
        parts = []
        for original in solid_components(old):
            pieces = sorted(solid_components(original.difference(keepout)), key=lambda p: -p.area)
            if not pieces:
                raise ValueError("Plane clearance consumed a whole island")
            parts.append(pieces[0])
            # Remove only pieces split off by the new anti-pads, never pre-existing
            # islands. Preserve fragments that support any original contact.
            for piece in pieces[1:]:
                if any((copper.items[i].kind != "POUR" and copper.items[i].net_name == pour.net_name
                        and copper.items[i].shape.intersects(piece))
                       for i in copper.query(pour.layer_id, piece)):
                    parts.append(piece)
        if not parts or not all(p.is_valid for p in parts):
            raise ValueError("Invalid plane subtraction")
        # Native POURED uses units of 10 mil. Retain hole rings and dynamic rules.
        key = json.dumps(["POURED", uid], separators=(",", ":"))
        records.append(("POURED", key, dict(pourFill=[
            dict(id=new_element_id(), strokeWidth=0, fill=True, path=_paths(p, scale=10)) for p in parts
        ])))
    return records


def _capacitor(tx, proto, ref, center, layer, rotation, role):
    """Reuse the existing embedded device, footprint, and two PAD_NET records."""
    uid = new_element_id()
    origin = proto.comp_id
    raw = tx.record_payload("COMPONENT", origin)
    attrs = dict(raw["attrs"])
    attrs.update({"Unique ID": uid, "Channel ID": "", "PhysPCB Role": role})
    raw.update(x=center[0], y=center[1], angle=rotation, layerId=layer, attrs=attrs, locked=False,
               pinSwapInfo={k.replace(origin, uid): v for k, v in (raw.get("pinSwapInfo") or {}).items()})
    rows = [("COMPONENT", uid, raw)]
    for (tag, key), rec in tx._log.records.items():
        if tag == "ATTR" and rec.inner and rec.inner.get("parentId") == origin:
            data = dict(rec.inner, parentId=uid, layerId=3 if layer == 1 else 4,
                        x=None, y=None, valueVisible=False, keyVisible=False, angle=rotation)
            if data["key"] == "Designator":
                data["value"] = ref
            rows.append(("ATTR", key.replace(origin, uid) if origin in key else new_element_id(), data))
        elif tag == "PAD_NET" and origin in key and rec.inner:
            rows.append(("PAD_NET", key.replace(origin, uid), rec.inner))
    return rows


class _Layout:
    def __init__(self, tx, config, snap, ground):
        self.tx = tx
        self.project = b = tx.project
        self.spec = config.power_spec
        self.ground = ground
        self.rail = config.power_spec.net_name
        self.snap = snap
        self.proto = _template(b, self.rail, ground)
        if not self.proto:
            raise ValueError("No suitable two-terminal bridge capacitor")
        self.board = Polygon(b.board_outline).buffer(-config.runtime_options.get("min_edge_clearance_mil", 12))
        self.clearance = max(float(config.runtime_options.get("min_clearance_mil", 5.0)) + 0.65, 6.20)
        self.records, self.cuts, self.bom, self.fanouts = [], [], [], {}
        self.vias = [(v.x, v.y) for v in b.vias.values()]
        self.ref_index = max((int(c.designator[1:]) for c in b.components.values()
                              if c.designator.startswith("C") and c.designator[1:].isdigit()), default=0)
        self.copper = CopperModel(b)
        self._tracks(config)
        self.planes = {net: unary_union([region_shape(r) for r in b.pours.values()
                                         if r.layer_id >= 15 and r.net_name == net])
                       for net in (self.rail, self.ground)}
        for geom in self.planes.values():
            prepare(geom)
        self.surfaces = {p.layer_id: region_shape(p) for p in b.pours.values() if p.layer_id in (1, 2)
                         and p.net_name == ground}
        self.components = {}
        for lid in (1, 2):
            rects = []
            for c in b.components.values():
                if c.pads and c.layer_id == lid:
                    rects.append(unary_union([pad_shape(p) for p in c.pads]).envelope.buffer(5))
            self.components[lid] = STRtree(rects)
        self.occupied = []

    def _tracks(self, config):
        board = self.project
        thin = min((c.width_delta_mil for c in config.optimization.corners), default=0.0)
        wide = max((c.width_delta_mil for c in config.optimization.corners), default=0.0)
        min_clr = float(config.runtime_options.get("min_clearance_mil", 5.0))
        wanted = {}
        for item in self.snap.impedance.items:
            if abs(item.error_pct) > config.runtime_options.get("impedance_tolerance_pct", 10):
                wanted.update(dict.fromkeys(item.track_ids, item.recommended_width_mil + 0.5))
        buried = set()
        for finding in self.snap.dfm.findings:
            if finding.code != "ACUTE_ACID_TRAP":
                continue
            tr = min((board.tracks[k] for k in finding.target_ids), key=lambda x: x.length_mil)
            if tr.locked or tr.length_mil >= tr.width / 2:
                continue
            axis = LineString([(tr.start_x, tr.start_y), (tr.end_x, tr.end_y)])
            for i in self.copper.query(tr.layer_id, axis):
                pad = self.copper.items[i]
                if pad.kind == "PAD" and pad.net_name == tr.net_name and pad.shape.covers(axis):
                    buried.add(tr.line_id)
                    break
        for tid in sorted(buried):
            self.records.append(("LINE", tid, None))
        desired = {}
        for tid, tr in sorted(board.tracks.items()):
            if tid in buried or tr.locked:
                continue
            goal = max(5.0 - thin, wanted.get(tid, tr.width), tr.width)
            if goal > tr.width:
                desired[tid] = goal
        for tid, target in desired.items():
            tr = board.tracks[tid]
            shape = track_shape(replace(tr, width=target))
            for i in self.copper.query(tr.layer_id, shape.buffer(min_clr + wide + 1.0)):
                it = self.copper.items[i]
                if it.kind == "POUR" or it.net_name == tr.net_name:
                    continue
                dist = track_shape(tr).distance(it.shape)
                if it.kind == "TRACK" and it.element_id in desired:
                    # Both neighboring tracks may widen simultaneously and both expand in the wide corner.
                    avail = dist - (min_clr + 0.04 + wide)
                    target = min(target, tr.width + max(0.0, avail))
                else:
                    corner_shrink = wide if it.kind == "TRACK" else wide * 0.5
                    req_clr = max(min_clr, 6.05) if it.kind in ("VIA", "PAD") else min_clr
                    avail = dist - (req_clr + 0.04 + corner_shrink)
                    target = min(target, tr.width + 2.0 * max(0.0, avail))
            target = math.floor(target * 1000.0) / 1000.0
            if target > tr.width:
                self.records.append(("LINE", tid, dict(tr.raw, width=target)))
                self.cuts.append((tr.net_name, tr.layer_id, track_shape(replace(tr, width=target))))

    def clear(self, net, layer, shape):
        if not self.board.covers(shape):
            return False
        c = self.copper
        broad = box(*shape.bounds).buffer(self.clearance, quad_segs=1)
        for lid in (c.layers if layer is None else (layer,)):
            for j in c.query(lid, broad):
                it = c.items[j]
                if it.kind == "POUR":
                    continue
                if it.net_name == net and not (layer is None and it.kind in ("VIA", "PAD")):
                    continue
                margin = 0.5 if it.net_name == net else self.clearance
                if it.shape.distance(shape) < margin:
                    return False
        for other, lid, geom in self.cuts:
            if net != other and (layer is None or lid is None or lid == layer):
                if shape.distance(geom) < self.clearance:
                    return False
        return True

    def via_ok(self, net, xy):
        if any(math.dist(v, xy) < 26.5 for v in self.vias):
            return False
        disc = Point(xy).buffer(10.25)
        return self.planes[net].covers(disc) and self.clear(net, None, disc)

    def add_via(self, net, xy):
        self.vias.append(xy)
        self.records.append(_via(net, xy))
        self.cuts.append((net, None, Point(xy).buffer(10.25)))

    def add_patch(self, net, layer, shape):
        self.records.append(_fill(layer, net, shape))
        self.cuts.append((net, layer, shape))

    def fanout(self, pad, count, *, radius=90, escape_radius=115):
        net = pad.net_name
        n = 0
        shape = pad_shape(pad)
        xy = pad.x, pad.y
        # Short radial connections selected outside the land, with no via-in-pad.
        centers = [(round(xy[0]+x, 4), round(xy[1]+y, 4))
                   for x in range(-radius, radius + 1, 5) for y in range(-radius, radius + 1, 5)
                   if 20**2 <= x*x+y*y <= radius**2]
        centers.sort(key=lambda p: (math.dist(xy, p), p))
        patch = shape
        for point in centers:
            if not self.via_ok(net, point):
                continue
            neck = shape.union(Point(point).buffer(10.25, quad_segs=4)).convex_hull
            if not self.clear(net, pad.layer_id, neck):
                continue
            patch = patch.union(neck)
            self.add_via(net, point)
            n += 1
            if n >= count:
                break
        if n < count and escape_radius > 0:
            # In a crowded escape, include existing plated contacts and spread
            # sideways around obstacles instead of using only a straight neck.
            area = Point(xy).buffer(escape_radius)
            blockers = []
            for i in self.copper.query(pad.layer_id, area):
                obj = self.copper.items[i]
                if obj.kind != "POUR" and obj.net_name != net:
                    blockers.append(obj.shape)
            blockers.extend(g for other, layer, g in self.cuts
                            if layer in (None, pad.layer_id) and other != net and g.intersects(area))
            region = area.intersection(self.board).difference(unary_union(blockers).buffer(self.clearance))
            region = region.buffer(-4.2).buffer(4.2)
            part = next((part for part in solid_components(region) if part.covers(Point(xy))), None)
            if part is not None:
                for point in centers:
                    if part.covers(Point(point).buffer(8)) and self.via_ok(net, point):
                        self.add_via(net, point)
                        n += 1
                        if n >= count:
                            break
                patch = patch.union(part)
        if n:
            self.add_patch(net, pad.layer_id, patch)
        self.fanouts[f"{pad.designator}.{pad.num}"] = n

    def stitch(self, site):
        for (x, y) in _offsets(100):
            p = site[0]+x, site[1]+y
            if self.via_ok(self.ground, p) and any(s.covers(Point(p).buffer(10.25)) for s in self.surfaces.values()):
                self.add_via(self.ground, p)
                return

    def bridge(self, site, limit, role):
        pwr = next(p for p in self.proto.pads if p.net_name == self.rail)
        for x, y in _offsets(limit):
            cx, cy = round(site[0]+x, 4), round(site[1]+y, 4)
            for layer in (2, 1):
                if len(self.components[layer].query(Point(cx, cy), predicate="intersects")):
                    continue
                ground_surface = self.surfaces.get(layer)
                for angle, ux, uy in ((0, 1, 0), (90, 0, 1), (180, -1, 0), (270, 0, -1)):
                    body = box(cx-16-15*abs(ux), cy-16-15*abs(uy), cx+16+15*abs(ux), cy+16+15*abs(uy))
                    if (len(self.components[layer].query(body, predicate="intersects")) or
                            any(lid==layer and body.intersects(geom) for lid, geom in self.occupied)):
                        continue
                    if pwr.y > self.proto.y:
                        ux, uy = -ux, -uy
                    pair = []
                    offset = math.dist((self.proto.x, self.proto.y), (pwr.x, pwr.y))
                    for net, sign in ((self.rail, 1), (self.ground, -1)):
                        dx, dy = ux*sign, uy*sign
                        pad = cx+dx*offset, cy+dy*offset
                        land = box(pad[0]-10.7,pad[1]-10.7,pad[0]+10.7,pad[1]+10.7)
                        if not self.clear(net, layer, land) or any(land.distance(Point(pt))<12 for pt in self.vias):
                            break
                        if net==self.ground and ground_surface is not None and ground_surface.covers(land):
                            pair.append((net,None,None,land))
                            continue
                        for a,b in ((24,0),(0,24),(0,-24),(24,24),(24,-24)):
                            via=round(pad[0]+dx*a-dy*b,4),round(pad[1]+dy*a+dx*b,4)
                            if pair and math.dist(via,pair[0][1])<27:
                                continue
                            if not self.via_ok(net,via):
                                continue
                            copper = LineString([pad, via]).buffer(8)
                            if not self.clear(net, layer, copper):
                                continue
                            pair.append((net, via, copper, land))
                            break
                        if len(pair) < (1 if sign==1 else 2):
                            break
                    if len(pair) < 2:
                        continue
                    self.ref_index += 1
                    ref = f"C{self.ref_index}"
                    self.records.extend(_capacitor(self.tx, self.proto, ref, (cx, cy), layer, angle, role))
                    self.bom.append(dict(ref=ref, prototype=self.proto.designator, lcsc=self.proto.lcsc_part,
                                         role=role, center_mil=[cx,cy], layer=layer))
                    self.occupied.append((layer, body))
                    for net, via, copper, land in pair:
                        self.cuts.append((net, layer, land))
                        if via:
                            self.add_via(net, via)
                            self.add_patch(net, layer, copper)
                    return (cx,cy)
        return None



def _offsets(limit):
    r = int(limit // 10)
    return sorted([(10*i, 10*j) for i in range(-r, r+1) for j in range(-r, r+1)
                   if math.hypot(i,j)*10 <= limit], key=lambda xy: math.hypot(*xy))


def _pad(project, desc):
    return next((p for p in project.all_pads() if
                 (p.pad_id == desc.get("pad_id") or (p.designator == desc.get("designator") and
                                                    p.num == str(desc.get("pin"))))), None)


def apply_plane_plan(tx, config, params, snap):
    cp = tx.begin("plane_repair")
    try:
        layout = _Layout(tx, config, snap, params["ground"])
        spec = config.power_spec
        source = _pad(tx.project, dict(designator=spec.source_designator, pin=spec.source_pin,
                                       pad_id=spec.source_pad_id))
        src_ret = _pad(tx.project, spec.source_return or {})
        seen_pads = set()
        # 1. Fan out return pads first so tight power/ground pairs never starve the return escape.
        for rp_desc in [spec.source_return or {}] + [load.get("return_pad") or {} for load in spec.loads]:
            rp = _pad(tx.project, rp_desc)
            if not rp or rp.pad_id in seen_pads:
                continue
            seen_pads.add(rp.pad_id)
            layout.fanout(rp, 6, radius=95, escape_radius=115)
            # If the return pad sits on a surface ground pour, add nearby stitching vias directly on that pour.
            surf = layout.surfaces.get(rp.layer_id)
            key = f"{rp.designator}.{rp.num}"
            if surf is not None and layout.fanouts.get(key, 0) < 4:
                added = 0
                pts = sorted(
                    [(round(rp.x + dx, 4), round(rp.y + dy, 4))
                     for dx in range(-120, 121, 5) for dy in range(-120, 121, 5)
                     if 25**2 <= dx * dx + dy * dy <= 120**2],
                    key=lambda pt: (math.dist((rp.x, rp.y), pt), pt),
                )
                for pt in pts:
                    if surf.covers(Point(pt).buffer(10.25)) and layout.via_ok(layout.ground, pt):
                        layout.add_via(layout.ground, pt)
                        added += 1
                        if layout.fanouts.get(key, 0) + added >= 4:
                            break
                layout.fanouts[key] = layout.fanouts.get(key, 0) + added
        # 2. Fan out power source and load pads (including sibling same-rail pads on each load IC).
        if source and source.pad_id not in seen_pads:
            seen_pads.add(source.pad_id)
            layout.fanout(source, 4)
        load_pads = []
        for load in spec.loads:
            p = _pad(tx.project, load)
            rp = _pad(tx.project, load.get("return_pad") or {})
            if p and p.pad_id not in seen_pads:
                seen_pads.add(p.pad_id)
                layout.fanout(p, params["fanout"])
                load_pads.append((p, rp))
                for sibling in tx.project.all_pads():
                    if (sibling.designator == p.designator and sibling.net_name == p.net_name
                            and sibling.pad_id not in seen_pads):
                        seen_pads.add(sibling.pad_id)
                        layout.fanout(sibling, min(6, params["fanout"]), radius=85, escape_radius=100)
        for finding in snap.loop_return.findings:
            if finding.code == "SPLIT_PLANE_CROSSING":
                layout.stitch(finding.location_mil)
        sites = []
        for via in snap.loop_return.layer_transitions:
            if (via.return_kind == "decoupling_cap" and
                {via.ref_from_net, via.ref_to_net} == {layout.rail, layout.ground}):
                limit = via.limit_mm / MIL_TO_MM
                if not any(math.dist(via.via_xy_mil, site) <= limit for site in sites):
                    placed = layout.bridge(via.via_xy_mil, limit, "Plane bridge")
                    if placed:
                        sites.append(placed)
        # Add local bypass capacitors within the decoupling-loop limit for via-constrained load ports.
        local_limit = min(config.runtime_options.get("max_decoupling_dist_mm", 4.0) - 0.45, 3.55) / MIL_TO_MM
        for p, rp in load_pads:
            p_vias = layout.fanouts.get(f"{p.designator}.{p.num}", 0)
            r_vias = layout.fanouts.get(f"{rp.designator}.{rp.num}", 0) if rp else 0
            if p_vias < 4 or (rp is not None and r_vias < 4):
                for _ in range(3):
                    if not layout.bridge((p.x, p.y), local_limit, "Local decoupling"):
                        break
        params.update(bom=layout.bom, fanouts=layout.fanouts, requires_schematic_sync=bool(layout.bom),
                      pour_preview="subtractive")
        records = layout.records + _trim_pours(tx.project, layout.cuts, layout.clearance, layout.copper)
        tx.append_records(records)
        silk = op_fix_silkscreen_and_dfm(tx, min_edge_clearance_mil=config.runtime_options.get("min_edge_clearance_mil", 12))
        if tx.verify_lock_integrity(cp)[:2] != (True, 0.0):
            raise ValueError("Plane repair changed protected geometry")
        return len(records)+silk.records_appended
    except Exception:
        tx.rollback(cp)
        raise

