"""Single source of truth for candidate selection, refusal, and official sign-off gates."""
from __future__ import annotations

from typing import Any, Iterable

CRITICAL_RETURN_CODES: tuple[str, ...] = (
    "SPLIT_PLANE_CROSSING",
    "GND_FLOATING_ISLAND",
    "LAYER_TRANSITION_NO_RETURN_VIA",
)

ALL_RETURN_CHECK_CODES: tuple[str, ...] = (
    "SPLIT_PLANE_CROSSING",
    "GND_FLOATING_ISLAND",
    "LAYER_TRANSITION_NO_RETURN_VIA",
    "PLANE_EDGE_PROXIMITY",
    "GND_GEOMETRY_UNVERIFIED",
    "DECOUPLING_LOOP_TOO_LARGE",
)

HARD_STOP_FAILURES: frozenset[str] = frozenset({
    "tool_unavailable",
    "uuid_mismatch",
    "integrity_error",
    "drc_incomplete",
    "reopen_inconsistent",
    "post_save_physics_failed",
})


def validate_return_checks(raw: Any) -> tuple[str, ...]:
    """Validate project-configured required return-path violation codes."""
    if not isinstance(raw, (list, tuple)):
        raise ValueError("required_return_checks must be a list of return-path finding codes")
    seen: list[str] = []
    allowed = set(ALL_RETURN_CHECK_CODES)
    for item in raw:
        if not isinstance(item, str) or item not in allowed:
            raise ValueError(
                f"Unknown return-path check code {item!r}; allowed: {', '.join(ALL_RETURN_CHECK_CODES)}"
            )
        if item not in seen:
            seen.append(item)
    return tuple(seen)


def required_return_findings(
    loop_report: Any,
    required_codes: Iterable[str] = CRITICAL_RETURN_CODES,
    *,
    ignored_unverified_nets: frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    """Extract all residual or new return-path findings required by the project policy."""
    if loop_report is None:
        return []
    codes = set(required_codes)
    if not codes:
        return []
    items: list[dict[str, Any]] = []
    for finding in getattr(loop_report, "findings", ()) or ():
        if finding.code not in codes:
            continue
        if (
            ignored_unverified_nets
            and finding.code == "GND_GEOMETRY_UNVERIFIED"
            and finding.net_name in ignored_unverified_nets
        ):
            continue
        items.append(
            {
                "code": finding.code,
                "net_name": finding.net_name,
                "target_ids": list(finding.target_ids),
                "title": finding.title,
                "location_mil": list(finding.location_mil) if finding.location_mil else None,
            }
        )
    return items


def evaluate_delivery(
    row: dict[str, Any],
    *,
    pdn: dict[str, Any] | None = None,
    require_pdn: bool = False,
    topology: dict[str, Any] | None = None,
    require_file_verified: bool = True,
) -> dict[str, Any]:
    """Unified offline compliance rule shared by selection, refusal, and sign-off."""
    corners = row.get("corners") or []
    file_ok = (row.get("file_verified", True) is True) if require_file_verified else True
    if require_pdn:
        if pdn is not None:
            pdn_ok: bool | None = bool(
                pdn.get("meets_target")
                and pdn.get("verified")
                and (pdn.get("file_bound", True) if require_file_verified else True)
                and pdn.get("frequency_converged")
            )
        else:
            pdn_ok = bool(
                row.get("pdn_verified")
                and corners
                and all(c.get("pdn_passed") and c.get("pdn_verified") for c in corners)
            )
    else:
        pdn_ok = None

    checks = {
        "analysis": bool(
            row.get("eligible")
            and corners
            and all(c.get("verified") for c in corners)
            and row.get("fidelity", "full") == "full"
            and file_ok
        ),
        "electrical": bool(corners) and all(c.get("within_limits") for c in corners),
        "elements": bool(corners) and all(not c.get("element_violations") for c in corners),
        "dfm": bool(corners) and all(c.get("dfm", 0) == 0 for c in corners),
        "impedance": bool(corners) and all(c.get("impedance", 0) == 0 for c in corners),
        "return_path": bool(corners) and all(c.get("return_path_violations", 0) == 0 for c in corners),
        "topology": (
            bool(topology["preserved"])
            if topology is not None
            else bool(row.get("topology_preserved", True))
        ),
        "pdn": pdn_ok,
    }
    design_limits = row.get("design_limits")
    if any("pair_checks" in c for c in corners):
        checks["pair_constraints"] = all(c.get("pair_checks") and all(
            p.get("passed") is True for p in c["pair_checks"]) for c in corners)
    if design_limits is not None:
        checks["design_limits"] = design_limits.get("passed") is True
    return {
        "offline_passed": all(value is not False for value in checks.values()),
        "checks": checks,
        "failed": [key for key, value in checks.items() if value is False],
        "official_drc": "not_requested",
    }


def is_offline_compliant(
    row: dict[str, Any],
    *,
    require_file_verified: bool = True,
) -> bool:
    """True iff a candidate satisfies every mandatory offline gate with valid objectives."""
    if not row.get("objectives"):
        return False
    # For the protected original row in autonomous selection, file_verified defaults to True.
    normalized = row
    if require_file_verified and "file_verified" not in row:
        normalized = dict(row, file_verified=(row.get("id") == "original"))
    verdict = evaluate_delivery(
        normalized,
        require_pdn=bool(row.get("pdn_required")),
        require_file_verified=require_file_verified,
    )
    return verdict["offline_passed"]


def first_failure_code(row: dict[str, Any]) -> str | None:
    """Classify the primary failure cause of a candidate using the shared gate order."""
    reasons = " ".join(row.get("reasons") or ()).lower()
    if row.get("design_limits", {}).get("failed"):
        return "design_limits"
    for needle, code in (
        ("locked", "locked"),
        ("topology", "topology"),
        ("overload", "overload"),
        ("new ", "new_violation"),
        ("pdn", "pdn"),
        ("regression", "regression"),
    ):
        if needle in reasons:
            return code
    if not row.get("eligible"):
        return "solver" if row.get("corners") else "operator"
    for corner in row.get("corners") or ():
        if corner.get("element_violations"):
            return "overload"
        if not corner.get("within_limits"):
            return "electrothermal"
        if corner.get("pdn_passed") is False:
            return "pdn"
        if corner.get("return_path_violations", 0):
            return "return_path"
        if (corner.get("dfm") or corner.get("impedance")
                or any(not p.get("passed") for p in corner.get("pair_checks", ()))):
            return "rules"
    return None
