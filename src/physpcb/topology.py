"""Compare reachability across different copper snapshots without relying on track IDs."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass, field
from typing import Any

from shapely.geometry import Point

from physpcb.copper import CopperModel


@dataclass
class TopologyDiff:
    nets_checked: int = 0
    components_before: int = 0
    components_after: int = 0
    anchors_checked: int = 0
    lost: list[dict[str, Any]] = field(default_factory=list)
    joined: list[dict[str, Any]] = field(default_factory=list)
    changes: list[dict[str, Any]] = field(default_factory=list)
    new_shorts: list[tuple[int, str, str]] = field(default_factory=list)
    resolved_shorts: list[tuple[int, str, str]] = field(default_factory=list)
    unverified_before: tuple[str, ...] = ()
    unverified_after: tuple[str, ...] = ()

    @property
    def preserved(self) -> bool:
        return not self.lost and not self.new_shorts and not (set(self.unverified_after) - set(self.unverified_before))

    def summary(self) -> dict[str, Any]:
        return {**asdict(self), "preserved": self.preserved}


def compare_topology(before: CopperModel, after: CopperModel) -> TopologyDiff:
    """Check the old partition refines the new one. Additional joins are allowed.

    Stable pads and vias follow their IDs. Old route contacts follow their layer
    and position even if a reroute replaced every LINE. Each original island
    follows its overlapping remnant(s), so a split pour cannot mask an open.
    """
    result = TopologyDiff(unverified_before=before.unverified, unverified_after=after.unverified)
    result.new_shorts = sorted(after.shorts - before.shorts)
    result.resolved_shorts = sorted(before.shorts - after.shorts)
    old: dict[str, set[int]] = defaultdict(set)
    new: dict[str, set[int]] = defaultdict(set)
    hardware = {}
    tracks = {}
    for item, label in zip(after.items, after.components):
        new[item.net_name].add(label)
        key = item.net_name, item.layer_id, item.element_id
        if item.kind in ("PAD", "VIA"):
            hardware[(item.kind, *key)] = label
        elif item.kind == "TRACK":
            tracks[key] = label

    groups: dict[tuple[str, int], dict[int, str]] = defaultdict(dict)
    merged: dict[tuple[str, int], dict[int, str]] = defaultdict(dict)
    missing: dict[tuple[str, int], list[str]] = defaultdict(list)
    for item, label in zip(before.items, before.components):
        net, lid, uid = item.net_name, item.layer_id, item.element_id
        old[net].add(label)
        key = net, lid, uid
        anchors = []
        if item.kind in ("PAD", "VIA"):
            target = hardware.get((item.kind, *key))
            anchors.append((f"{item.kind} {uid} L{lid}", set() if target is None else {target}))
        elif item.kind == "TRACK":
            for xy in before.track_ends[uid]:
                if key in tracks and xy in after.track_ends[uid]:
                    targets = {tracks[key]}
                else:
                    point = Point(xy)
                    targets = {after.components[j] for j in after.query(lid, point)
                               if after.items[j].net_name == net and after.items[j].shape.covers(point)}
                anchors.append((f"LINE {uid} L{lid} ({xy[0]:g}, {xy[1]:g})", targets))
        else:
            targets = {after.components[j] for j in after.query(lid, item.shape)
                       if after.items[j].net_name == net and after.items[j].kind in ("POUR", "FILL")
                       and item.shape.relate_pattern(after.items[j].shape, "2********")}
            anchors.append((f"{item.kind} {uid} L{lid} ({item.xy[0]:g}, {item.xy[1]:g})", targets))

        for anchor, targets in anchors:
            result.anchors_checked += 1
            if not targets:
                missing[net, label].append(anchor)
            for dest in sorted(targets):
                groups[net, label].setdefault(dest, anchor)
                merged[net, dest].setdefault(label, anchor)

    for net, origin in sorted(groups.keys() | missing.keys()):
        fragments = groups[net, origin]
        absent = missing[net, origin]
        if len(fragments) > 1 or absent:
            result.lost.append({"net": net, "separated": list(fragments.values()), "missing": absent})
    for (net, _), sources in sorted(merged.items()):
        if len(sources) > 1:
            result.joined.append({"net": net, "anchors": list(sources.values())})
    for net in sorted(old.keys() | new.keys()):
        a, b = len(old[net]), len(new[net])
        result.nets_checked += 1
        result.components_before += a
        result.components_after += b
        if a != b:
            result.changes.append({"net": net, "before": a, "after": b})
    return result
