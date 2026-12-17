"""Width tuning with a shared clearance budget for both sides of a differential pair."""

from __future__ import annotations

import math
from dataclasses import replace

from shapely.geometry import LineString, Polygon

from physpcb.agent.delivery_policy import evaluate_delivery
from physpcb.agent.dfm_repair import _editable, copper_clearance, width_extremes
from physpcb.agent.plane_repair import _trim_pours
from physpcb.copper import CopperModel, track_shape
from physpcb.physics.dfm_geom import ipc2221_min_clearance_mil
from physpcb.physics.impedance import analyze_controlled_impedance


def _axis(track):
    return LineString([(track.start_x, track.start_y), (track.end_x, track.end_y)])


def _uniform_pair_limit(board, item, clearance, high):
    """Geometric upper bound for equal-width tracks on the existing two centerlines."""
    if item.mode != "DIFF":
        return None
    tracks = [board.tracks[k] for k in item.track_ids]
    pitch = min(
        (
            _axis(a).distance(_axis(b))
            for i, a in enumerate(tracks)
            for b in tracks[i + 1 :]
            if a.layer_id == b.layer_id and a.net_name != b.net_name
        ),
        default=None,
    )
    if pitch is None:
        return None
    return dict(
        min_pitch_mil=round(pitch, 4),
        clearance_mil=clearance,
        wide_delta_mil=high,
        max_uniform_width_mil=math.floor(max(0.0, pitch - clearance - high) * 10000) / 10000,
    )


def _widths(board, copper, config, items, allow_trim, minimum):
    """Increase width only where the worst positive etch excursion still fits."""
    high = width_extremes(config)[-1]
    opts = config.runtime_options
    edge = opts.get("min_edge_clearance_mil", 12.0)
    border = Polygon(board.board_outline)
    if not border.is_valid or config.lock.forbid_trace_widening:
        return {}
    requests = {
        tid: item.recommended_width_mil
        for item in items
        for tid in item.track_ids
        if _editable(board.tracks[tid], config.lock) and item.recommended_width_mil > board.tracks[tid].width
    }
    changes = {}
    for tid, requested in sorted(requests.items()):
        tr = board.tracks[tid]
        axis = _axis(tr)
        if not border.covers(axis):
            continue
        cap = min(requested, 2 * (axis.distance(border.boundary) - edge) - high)
        for i in copper.query(tr.layer_id, axis.buffer(requested / 2 + high + max(minimum + 1.0, 100.0))):
            obs = copper.items[i]
            if obs.net_name == tr.net_name or (allow_trim and obs.kind == "POUR"):
                continue
            gap = ipc2221_min_clearance_mil(tr.net_name, obs.net_name, minimum)[0] + 0.1
            if obs.kind == "TRACK" and obs.element_id in requests:
                # Split the free pitch equally, retaining space for a wider existing mate.
                peer = board.tracks[obs.element_id]
                pitch = axis.distance(_axis(peer))
                available = pitch - gap - high
                bound = min(available, 2 * available - peer.width)
            else:
                bound = 2 * (axis.distance(obs.shape) - gap) - high * (2 if obs.kind == "TRACK" else 1)
            cap = min(cap, bound)
        width = math.floor(cap * 100) / 100
        if width > tr.width + 0.05:
            changes[tid] = width
    return changes


def tune_signals(tx, config, *, trim=False):
    """Keep terminal positions unchanged. Only subtract from verified, unlocked pours."""
    board = tx.project
    if len(board.board_outline) < 3:
        return {}
    options = dict(
        stackup_code=config.runtime_options["stackup_code"],
        tolerance_pct=config.thresholds.get("impedance_tolerance_pct", 10.0),
    )
    report = analyze_controlled_impedance(board, **options)
    items = [item for item in report.items if item.error_pct > options["tolerance_pct"]]
    if not items:
        return {}
    copper = CopperModel(board)
    locked = {net.strip().upper() for net in config.lock.locked_nets}
    allow_trim = trim and all(
        pour.connectivity_polygons
        and pour.net_name.strip().upper() not in locked
        and not tx.record_payload("POUR", uid).get("locked")
        for uid, pour in board.pours.items()
    )
    minimum = copper_clearance(tx, config)
    widths = _widths(board, copper, config, items, allow_trim, minimum)
    if not widths:
        return {}
    records, cuts = [], []
    high = width_extremes(config)[-1]
    for tid, width in widths.items():
        tr = board.tracks[tid]
        records.append(("LINE", tid, dict(tr.raw, width=width)))
        cuts.append((tr.net_name, tr.layer_id, track_shape(replace(tr, width=width + high))))
    pours = []
    if allow_trim:
        clearance = max(6.2, minimum + 0.2)
        pours = _trim_pours(board, cuts, clearance, copper)
    cp = tx.begin("impedance and clearance")
    try:
        tx.append_records(records + pours)
        after = {i.net_name: i for i in analyze_controlled_impedance(tx.project, **options).items}
        if (
            tx.verify_lock_integrity(cp)[:2] != (True, 0.0)
            or any(abs(after[i.net_name].error_pct) > abs(i.error_pct) for i in items)
            or not any(abs(after[i.net_name].error_pct) < abs(i.error_pct) for i in items)
        ):
            raise ValueError("No protected impedance improvement")
        return dict(
            edits=len(records) + len(pours),
            widths_mil=widths,
            clearance_mil=minimum,
            trimmed_pours=len(pours),
            results=[
                dict(
                    net=i.net_name,
                    target_ohm=i.target_ohm,
                    before_ohm=i.measured_ohm,
                    after_ohm=after[i.net_name].measured_ohm,
                    pair_limit=_uniform_pair_limit(board, i, minimum, high),
                    error_pct=after[i.net_name].error_pct,
                )
                for i in items
            ],
        )
    except Exception:
        tx.rollback(cp)
        raise


def signal_review(rows, config):
    """Explain near misses without ever promoting a rejected candidate to delivery."""
    choices = []
    tolerance = config.thresholds.get("impedance_tolerance_pct", 10.0)
    for row in rows:
        if not row.get("signal_tuning") or row.get("file_verified") is not True:
            continue
        gate = evaluate_delivery(row, require_pdn=bool(row.get("pdn_required")))
        if gate["failed"] != ["impedance"]:
            continue
        failures = [
            dict(corner=c["name"], **check)
            for c in row["corners"]
            for check in c["impedance_checks"]
            if abs(check["error_pct"]) > tolerance
        ]
        if not failures:
            continue
        worst = max(failures, key=lambda f: abs(f["error_pct"]))
        review = dict(
            candidate=row["id"],
            failed=gate["failed"],
            tolerance_pct=tolerance,
            via_changes=row["disturbance"]["via_changes"],
            worst=worst,
            violations=failures,
        )
        choices.append((abs(worst["error_pct"]), len(failures), row["disturbance"]["cost"], row["id"], review))
    return min(choices)[-1] if choices else None
