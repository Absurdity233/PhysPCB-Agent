"""Portable local search priors. No project paths, labels or editable board IDs."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path
from statistics import median

from physpcb.agent.search_model import OPERATORS, WIDTHS


def signature(project, spec, base):
    tracks = [t.width for t in project.tracks.values() if t.net_name == spec.net_name]
    return dict(layers=len(base.models[0].layers), width_mil=median(tracks) if tracks else 1.,
                tracks=len(tracks), vias=sum(v.net_name == spec.net_name for v in project.vias.values()),
                loads=len(spec.loads), current_a=base.snapshots[0].ir_drop.total_load_a,
                voltage_v=spec.nominal_voltage_v, copper_oz=spec.copper_oz or project.copper_oz or 1.)


def export(profile, selected, delivery):
    """Only export strategies that actually met the offline delivery constraints."""
    wins = []
    if (selected["id"] != "original" and delivery["offline_passed"]
            and delivery["official_drc"] in ("not_requested", "passed")):
        params = selected["parameters"]
        ratios = {k: value / profile["width_mil"] for k, value in params.items() if k in WIDTHS}
        counts = {k: params[k] for k in ("count", "vias_per_end") if k in params}
        wins.append(dict(strategy=selected["strategy"], width_ratios=ratios, counts=counts,
                         signed_off=delivery["signed_off"]))
    return dict(schema=1, profile=profile, wins=wins)


def _number(x):
    return type(x) in (int, float) and math.isfinite(x) and 0 <= x <= 1e12


def validate(record):
    if (not isinstance(record, dict) or set(record) != {"schema", "profile", "wins"}
            or type(record["schema"]) is not int or record["schema"] != 1):
        raise ValueError("Invalid exploration experience schema")
    features = record["profile"]
    if (not isinstance(features, dict) or set(features) != {
            "layers", "width_mil", "tracks", "vias", "loads", "current_a", "voltage_v", "copper_oz"}
            or not all(_number(v) for v in features.values()) or features["width_mil"] <= 0):
        raise ValueError("Invalid exploration experience profile")
    if not isinstance(record["wins"], list) or len(record["wins"]) > 32:
        raise ValueError("Invalid exploration experience entries")
    for result in record["wins"]:
        if (not isinstance(result, dict) or set(result) != {"strategy", "width_ratios", "counts", "signed_off"}
                or result["strategy"] not in OPERATORS or type(result["signed_off"]) is not bool
                or not isinstance(result["width_ratios"], dict) or not isinstance(result["counts"], dict)
                or set(result["width_ratios"]) - set(WIDTHS)
                or set(result["counts"]) - {"count", "vias_per_end"}
                or any(not _number(x) or x <= 0 for x in result["width_ratios"].values())
                or any(type(x) is not int or not 1 <= x <= 6 for x in result["counts"].values())):
            raise ValueError("Invalid exploration experience strategy")
    return record


def read_experience(paths):
    if not isinstance(paths, (list, tuple)) or not all(isinstance(p, (str,Path)) for p in paths):
        raise ValueError("Expected a list of experience paths")
    records = []
    for path in paths:
        source = Path(path)
        if not source.is_file() or source.stat().st_size > 65536 or len(records) >= 32:
            raise ValueError("Expected at most 32 small experience.json files")
        records.append(validate(json.loads(source.read_text(encoding="utf-8-sig"))))
    return records


def remember(directory, record):
    """Persist a reusable relative strategy once. Never publish rejected trials."""
    if not validate(record)["wins"]:
        return False
    text = json.dumps(record, sort_keys=True, allow_nan=False, separators=(",", ":"))
    key = hashlib.sha256(text.encode()).hexdigest()
    directory.mkdir(parents=True, exist_ok=True)
    try:
        with (directory / f"repair-{key}.json").open("x", encoding="utf-8") as stream:
            stream.write(text)
    except FileExistsError:
        return False
    return True


def load_memory(directory, limit):
    if limit <= 0 or not directory.exists():
        return []
    if not directory.is_dir():
        raise ValueError("Expected a directory for repair memory")
    records = []
    for path in sorted(directory.glob("repair-*.json"), key=lambda p: (-p.stat().st_mtime_ns,p.name)):
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 65536:
            continue
        blob = path.read_bytes()
        if path.name != f"repair-{hashlib.sha256(blob).hexdigest()}.json":
            continue
        records.append(validate(json.loads(blob)))
        if len(records) == limit:
            break
    return records


def retrieve(profile, records, plans):
    """Nearest neighbours in log space. Only mutate existing legal local requests."""
    matches = []
    for record in records:
        distance = sum(math.log((1 + v) / (1 + record["profile"][k]))**2 for k,v in profile.items())
        similarity = math.exp(-.5*distance)
        if similarity < .5:
            continue
        for win in record["wins"]:
            op = win["strategy"]
            local = next((p for name, p in plans if name == op), None)
            if local is None:
                continue
            params = deepcopy(local)
            for key, ratio in win["width_ratios"].items():
                if key in params:
                    params[key] = round(max(.5*params[key], min(2*params[key], ratio * profile["width_mil"])), 2)
            params.update({k:n for k,n in win["counts"].items() if k in params})
            matches.append((dict(strategy=op, similarity=similarity, signed_off=win["signed_off"]), (op,params)))
    matches.sort(key=lambda item: (item[0]["similarity"], item[0]["signed_off"]), reverse=True)
    return [item[0] for item in matches[:8]], [item[1] for item in matches[:8]]


def diagnose_transfer(profile, records, plans, *, source_labels=None, threshold: float = 0.5):
    """Audit cross-project experience retrieval: exact similarities, hits, misses, and reasons."""
    available_ops = {name for name, _ in plans}
    entries = []
    matched_records = 0
    matched_strategies = []
    for idx, record in enumerate(records):
        per_dim = {
            k: round(math.log((1.0 + v) / (1.0 + record["profile"][k])) ** 2, 4)
            for k, v in profile.items()
        }
        distance = sum(per_dim.values())
        similarity = round(math.exp(-0.5 * distance), 4)
        top_gaps = [k for k, d in sorted(per_dim.items(), key=lambda kv: -kv[1]) if d > 0.05][:3]
        win_ops = [w["strategy"] for w in record["wins"]]
        label = (
            source_labels[idx]
            if source_labels is not None and idx < len(source_labels)
            else f"exp_{idx + 1}"
        )
        if not record["wins"]:
            matched = False
            miss_reason = "empty_wins"
            hit_ops = []
        elif similarity < threshold:
            matched = False
            miss_reason = "similarity_below_threshold"
            hit_ops = []
        else:
            hit_ops = [op for op in win_ops if op in available_ops]
            if not hit_ops:
                matched = False
                miss_reason = "no_matching_local_operator"
            else:
                matched = True
                miss_reason = None
                matched_records += 1
                matched_strategies.extend(hit_ops)
        entries.append(
            dict(
                source=label,
                similarity=similarity,
                threshold=threshold,
                matched=matched,
                miss_reason=miss_reason,
                top_divergence_features=top_gaps,
                source_profile=dict(record["profile"]),
                source_strategies=win_ops,
                matched_strategies=hit_ops,
            )
        )
    return dict(
        threshold=threshold,
        target_profile=dict(profile),
        records_checked=len(records),
        matched_records=matched_records,
        missed_records=len(records) - matched_records,
        matched_strategies=sorted(set(matched_strategies)),
        entries=entries,
    )
