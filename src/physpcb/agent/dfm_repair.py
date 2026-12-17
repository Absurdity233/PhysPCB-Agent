"""Local DFM edits bounded by manufacturing corners and actual pad copper."""
from __future__ import annotations

from collections import Counter
from dataclasses import replace
import json
import math

from shapely import STRtree
from shapely.affinity import rotate, translate
from shapely.geometry import Point, Polygon

from physpcb.copper import CopperModel, track_shape
from physpcb.models import LAYER_BOTTOM, LAYER_TOP, LAYER_TOP_SILK
from physpcb.operators import op_local_astar_reroute
from physpcb.physics.dfm_geom import MIN_TRACE_WIDTH_MIL, analyze_dfm_geometry, silk_bbox
from physpcb.physics.uncertainty import draws
from physpcb.topology import compare_topology


COPPER_ISSUES = frozenset({"ACUTE_ACID_TRAP", "TRACE_WIDTH_BELOW_MIN", "CLEARANCE_VIOLATION"})


def copper_clearance(tx, config):
    """Envelope for new copper, using the active V3 SAFE conductive-object block.

    Numeric distances in the PCB log are mil, including when the editor
    displays mm. Later rows contain separate drill, outline and other rules.
    Taking the maximum across copper classes/layers is conservative.
    """
    minimum = config.runtime_options.get("min_clearance_mil", 5.)
    for (kind, key), rec in tx._log.records.items():
        if kind != "RULE" or not rec.inner or rec.inner.get("ruleState") != "DEFAULT":
            continue
        try:
            parts = json.loads(key)
        except ValueError:
            continue
        if not isinstance(parts, list) or parts[:2] != ["RULE", "SAFE"]:
            continue
        for layer in rec.inner["ruleContext"]["safeSpacing"]:
            if not layer.get("isOpen"):
                continue
            for i, row in enumerate(layer["content"][:7]):
                for value in row[:i+1]:
                    if type(value) not in (float, int) or not math.isfinite(value) or value < 0:
                        raise ValueError("Invalid native copper clearance")
                    minimum = max(minimum, value)
    return minimum


def width_extremes(config):
    opts = config.optimization
    values = [0., *(c.width_delta_mil for c in opts.corners + draws(opts))]
    return sorted({min(values), 0., max(values)})


def _editable(track, lock):
    net = track.net_name.strip().upper()
    return bool(net) and not track.locked and all(net != n.strip().upper() for n in lock.locked_nets)


def _covered_entry(stub, entry, pad, offsets):
    """Allow the pad and the retained feed to cover a short terminal jog together."""
    if (entry.length_mil < entry.width / 2 or entry.layer_id != stub.layer_id
            or entry.net_name != stub.net_name):
        return False
    ends = {(stub.start_x, stub.start_y), (stub.end_x, stub.end_y)}
    free = ends - {(entry.start_x, entry.start_y), (entry.end_x, entry.end_y)}
    if len(free) != 1 or not pad.covers(Point(*free).buffer((stub.width + max(offsets))/2)):
        return False
    return all(pad.union(track_shape(replace(entry, width=entry.width+d))).covers(
        track_shape(replace(stub, width=stub.width+d))) for d in offsets)


def _line_edits(board, copper, findings, lock, low, high, *, offsets=None):
    # A supporting entry must itself be too long to qualify for deletion.
    redundant = set()
    for finding in findings:
        if finding.code != "ACUTE_ACID_TRAP":
            continue
        pair = [board.tracks[k] for k in finding.target_ids]
        tr, entry = sorted(pair, key=lambda t: (t.length_mil, t.line_id))
        if not _editable(tr, lock) or tr.length_mil >= tr.width / 2:
            continue
        shape = track_shape(replace(tr, width=tr.width + high))
        for i in copper.query(tr.layer_id, shape):
            pad = copper.items[i]
            if (pad.kind == "PAD" and pad.net_name == tr.net_name
                    and (pad.shape.covers(shape) or _covered_entry(
                        tr, entry, pad.shape, offsets or (low, 0., high)))):
                redundant.add(tr.line_id)
                break
    floor = math.ceil((MIN_TRACE_WIDTH_MIL - low) * 10000) / 10000
    for tid, tr in sorted(board.tracks.items()):
        if tid in redundant:
            yield "LINE", tid, None
        elif (_editable(tr, lock) and not lock.forbid_trace_widening
              and tr.width + low < MIN_TRACE_WIDTH_MIL):
            yield "LINE", tid, dict(tr.raw, width=floor)


def _label_bounds(silk):
    # Keep the DFM box and the rotated native LEFT_BOTTOM anchor clear.
    area = silk_bbox(silk)
    if silk.angle and silk.raw.get("origin") == "LEFT_BOTTOM":
        native = rotate(silk_bbox(replace(silk, angle=0)), silk.angle, origin=(silk.x, silk.y))
        area = area.union(native)
    return area.buffer(silk.stroke_width / 2, join_style="mitre")


def _silk_edits(board, copper, edge):
    if not board.silk_texts:
        return
    border = Polygon(board.board_outline) if len(board.board_outline) >= 4 else None
    if border is None or not border.is_valid:
        return
    safe = border.buffer(-edge)
    # Reserve stationary text and each newly chosen placement, including those
    # from this same batch. No silkscreen edits move a component or a pad.
    for layer in sorted({s.layer_id for s in board.silk_texts.values()}):
        side = LAYER_TOP if layer == LAYER_TOP_SILK else LAYER_BOTTOM
        pads = STRtree([it.shape for it in copper.items if it.layer_id == side and it.kind == "PAD"])
        labels = sorted((s for s in board.silk_texts.values() if s.layer_id == layer),
                        key=lambda s: s.item_id)
        occupied = {s.item_id: _label_bounds(s) for s in labels}
        for s in labels:
            if s.locked:
                continue
            original = occupied.pop(s.item_id)
            others = STRtree(list(occupied.values()))

            def available(shape):
                return (safe.covers(shape) and not len(pads.query(shape, predicate="intersects"))
                        and not len(others.query(shape, predicate="intersects")))

            occupied[s.item_id] = original
            if available(original):
                continue
            # Try the original orientation first. A horizontal designator
            # can fit a pocket where the rotated anchor would run off board.
            angles = [s.angle]
            if s.angle and s.record_type == "ATTR" and s.raw.get("origin") == "LEFT_BOTTOM":
                angles.append(0.)
            shapes = [(a, _label_bounds(replace(s, angle=a))) for a in angles]
            found = False
            for dist in range(0, 201, 10):
                for angle, shape in shapes:
                    for step in range(16 if dist else 1):
                        theta = math.pi * step / 8
                        x = round(s.x + dist * math.cos(theta), 3)
                        y = round(s.y + dist * math.sin(theta), 3)
                        shifted = translate(shape, xoff=x-s.x, yoff=y-s.y)
                        if available(shifted):
                            occupied[s.item_id] = shifted
                            yield s.record_type, s.item_id, dict(s.raw, x=x, y=y, angle=angle)
                            found = True
                            break
                    if found:
                        break
                if found:
                    break


def _screens(board, offsets, config):
    opts = config.runtime_options
    for delta in offsets:
        variant = replace(board, tracks={k: replace(t, width=t.width+delta)
                                         for k, t in board.tracks.items()}) if delta else board
        copper = CopperModel(variant)
        report = analyze_dfm_geometry(variant, copper=copper,
                                      min_clearance_mil=opts.get("min_clearance_mil", 5.),
                                      min_edge_clearance_mil=opts.get("min_edge_clearance_mil", 12.))
        yield copper, report


def _issues(report):
    return Counter((f.code, tuple(sorted(f.target_ids))) for f in report.findings)


def _improved(before, after):
    return (any(b.total_violations < a.total_violations for (_, a), (_, b) in zip(before, after))
            and all(not (_issues(b) - _issues(a)) and compare_topology(old, new).preserved
                    for (old, a), (new, b) in zip(before, after)))


def apply_dfm_repair(tx, config):
    """Finish an existing trial in place or restore its exact starting bytes."""
    offsets = width_extremes(config)
    before = list(_screens(tx.project, offsets, config))
    copper, nominal = before[offsets.index(0.)]
    checkpoint = tx.begin("joint DFM")
    try:
        opts = config.optimization
        samples = {0., *(c.width_delta_mil for c in opts.corners + draws(opts))}
        lines = list(_line_edits(tx.project, copper, nominal.findings, config.lock, offsets[0], offsets[-1],
                                 offsets=samples))
        if any(" PAD " in f" {issue} " for issue in copper.unverified):
            raise ValueError("Cannot certify DFM edits with unresolved pad geometry")
        labels = (list(_silk_edits(tx.project, copper, config.runtime_options.get("min_edge_clearance_mil", 12.)))
                  if nominal.silk_on_pad_violations else [])
        if lines or labels:
            tx.append_records(lines + labels)
        current = list(_screens(tx.project, offsets, config)) if lines or labels else before
        # A trace widened for the thin corner can run out of room at the
        # opposite corner. Preserve route anchors and audit every trial.
        rerouted = []
        edits = len(lines) + len(labels)
        ids = sorted({tid for f in current[-1][1].findings if f.code == "CLEARANCE_VIOLATION"
                      for tid in f.target_ids if tid in tx.project.tracks
                      and _editable(tx.project.tracks[tid], config.lock)})
        for tid in ids[:4]:
            if not any(tid in f.target_ids and f.code == "CLEARANCE_VIOLATION"
                       for f in current[-1][1].findings):
                continue
            cp = tx.begin("local clearance")
            result = op_local_astar_reroute(
                tx, track_id=tid, min_clearance_mil=config.runtime_options.get("min_clearance_mil", 5.)
                + offsets[-1] + .1)
            if not result.ok:
                continue
            revised = list(_screens(tx.project, offsets, config))
            if not _improved(current, revised):
                tx.rollback(cp)
                continue
            current = revised
            edits += result.records_appended
            rerouted.append(tid)
        if not edits or not _improved(before, current):
            raise ValueError("No safe DFM improvement across the configured width range")
        if tx.verify_lock_integrity(checkpoint)[:2] != (True, 0.):
            raise ValueError("DFM repair changed protected geometry")
        return dict(edits=edits, widened={key: data["width"] for _, key, data in lines if data},
                    removed_stubs=[key for _, key, data in lines if data is None],
                    moved_labels=[key for _, key, _ in labels], rerouted=rerouted,
                    screens=[dict(width_delta_mil=v, before=a.total_violations, after=b.total_violations)
                             for v, (_, a), (_, b) in zip(offsets, before, current)])
    except Exception:
        tx.rollback(checkpoint)
        raise
