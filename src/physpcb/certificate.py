"""Verifiable Hardware Sign-Off Certificate & Engineering Derating Profiles.

Generates a certificate with a verifiable integrity digest (`signoff-certificate.json`)
for every healing run, including:
- Input/output .epcb2 SHA-256 fingerprints & transaction chain digest
- Deterministic before/after physical KPIs and official JLCEDA Pro CLI DRC summary
- Explicit `human_signoff_required` checklist stating what deterministic models CANNOT
  prove (enclosure airflow, lab oscilloscope eye diagram, locked nets preserved untouched)
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

from physpcb import __version__
from physpcb.agent.runtime import FullAnalysisSnapshot, HealingRunResult


@dataclass(frozen=True)
class EngineeringProfile:
    name: str
    description: str
    max_drop_mv: float
    max_temp_rise_c: float
    min_clearance_mil: float
    min_edge_clearance_mil: float
    impedance_tolerance_pct: float


ENGINEERING_PROFILES: Dict[str, EngineeringProfile] = {
    "prototype": EngineeringProfile(
        name="prototype",
        description="快速打样原型档：宽松压降/温升与常规 5mil 间距",
        max_drop_mv=80.0,
        max_temp_rise_c=40.0,
        min_clearance_mil=5.0,
        min_edge_clearance_mil=10.0,
        impedance_tolerance_pct=15.0,
    ),
    "jlcpcb_standard": EngineeringProfile(
        name="jlcpcb_standard",
        description="嘉立创常规量产档（默认）：50mV 压降 / +25°C 温升 / 5mil 间距 / 12mil 板边 / ±10% 阻抗",
        max_drop_mv=50.0,
        max_temp_rise_c=25.0,
        min_clearance_mil=5.0,
        min_edge_clearance_mil=12.0,
        impedance_tolerance_pct=10.0,
    ),
    "power_strict": EngineeringProfile(
        name="power_strict",
        description="功率电子严格降额档（电机驱动/工业电源）：30mV 压降 / +20°C 温升 / 7mil 间距 / 16mil 板边 / ±8% 阻抗",
        max_drop_mv=30.0,
        max_temp_rise_c=20.0,
        min_clearance_mil=7.0,
        min_edge_clearance_mil=16.0,
        impedance_tolerance_pct=8.0,
    ),
}


def _compute_certificate_digest(payload_without_digest: Dict[str, Any]) -> str:
    canonical = json.dumps(payload_without_digest, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def summarize_cli_verification(result: HealingRunResult) -> Dict[str, Any]:
    """Record the official DRC response separately from verification of saved output."""
    before = result.cli_before or {}
    after = result.cli_after or {}
    requested = bool(after.get("requested") or before or after)
    return {
        "requested": requested,
        "verified": result.cli_drc_verified,
        "connected": after.get("cli_connected"),
        "pcb_uuid": after.get("pcb_uuid"),
        "passed_all": after.get("passed_all"),
        "drc_state": after.get("drc_state"),
        "failed_items": after.get("failed_items"),
        "total_drc_errors": after.get("total_drc_errors"),
        "physical_drc_errors": after.get("physical_drc_errors"),
        "post_save_verified": after.get("post_save_verified"),
        "verified_epcb2_sha256": after.get("verified_epcb2_sha256"),
        "poured_groups": after.get("poured_groups"),
        "bridge_version": after.get("bridge_version"),
        "reason": after.get("reason"),
    }


def summarize_file_integrity(result: HealingRunResult) -> Dict[str, Any]:
    """Compare the saved PCB's bytes with the final hash recorded by the run."""
    from physpcb.tx_engine import sha256_file

    expected = result.sha256_after or None
    actual = None
    status = "unverified"
    epcb2_path = getattr(result, "epcb2_path", "")
    if epcb2_path and expected:
        try:
            actual = sha256_file(epcb2_path)
        except OSError:
            pass
        else:
            status = "matched" if actual == expected else "mismatch"
    return {"status": status, "expected_sha256": expected, "actual_sha256": actual}


def summarize_delivery_verification(
    result: HealingRunResult,
    *,
    require_official_drc: bool = False,
) -> tuple[Dict[str, Any], Dict[str, Any]]:
    """Compare final DRC evidence with the hash of the PCB on disk."""
    official = summarize_cli_verification(result)
    integrity = summarize_file_integrity(result)
    official["requested"] = require_official_drc or official["requested"]
    if not official["requested"]:
        official["status"] = "not_requested"
    elif (
        official["verified"]
        and official["post_save_verified"] is True
        and official["verified_epcb2_sha256"]
        and official["verified_epcb2_sha256"] == integrity["actual_sha256"]
    ):
        official["status"] = "passed"
    elif official["drc_state"] == "failed":
        official["status"] = "failed"
    else:
        official["status"] = "unverified"
    return official, integrity


def solver_diagnostics(snapshot: FullAnalysisSnapshot) -> Dict[str, Any]:
    """Expose the same numerical evidence across analysis, delivery and sign-off."""
    records = {}
    primary = getattr(snapshot, "ir_drop", None)
    for key, report, data in (
        ("ir_drop", primary, getattr(primary, "diagnostics", None)),
        ("pour", getattr(snapshot, "pour_fdm", None), getattr(snapshot, "pour_diagnostics", None)),
    ):
        if key == "pour" and not data and getattr(report, "verified", None) is False:
            reason = next((f.evidence for f in getattr(report, "findings", []) if f.code == "POUR_FDM_UNVERIFIED"), "")
            data = {"verified": False, "reason": reason, "model": "2.5D FDM"}
        if not data:
            continue
        records[key] = {"net_name": getattr(report, "net_name", ""), **data}
    return records


def run_solver_diagnostics(result: HealingRunResult) -> Dict[str, Any]:
    return {"before": solver_diagnostics(result.before), "after": solver_diagnostics(result.after)}


def build_signoff_certificate(
    result: HealingRunResult,
    *,
    profile_name: str = "jlcpcb_standard",
) -> Dict[str, Any]:
    """Assemble a tamper-evident hardware sign-off certificate with explicit human-review boundaries."""
    tx_chain = [
        {
            "round": s.round_index,
            "tx_id": s.tx_id,
            "operator": s.operator,
            "status": s.status,
            "records_appended": s.records_appended,
            "format_valid": s.format_valid,
            "lock_displacement_mm": s.lock_displacement_mm,
            "patch_sha256": hashlib.sha256("\n".join(s.appended_lines).encode("utf-8")).hexdigest(),
        }
        for s in result.timeline
    ]

    human_signoff_items: List[Dict[str, str]] = [
        {
            "item": "外壳密闭风道与芯片真实结温 (Tj)",
            "reason": "走线经验估算或电热模型给出铜箔温升。高功率板需结合实际风道、外壳与散热器热阻实测复核。",
        },
        {
            "item": "高速差分/射频通道实板眼图与 EMI 辐射",
            "reason": "受控阻抗采用 Hammerstad-Jensen 准静态场模型计算，未替代 3D 全波电磁仿真与实板示波器测试。",
        },
    ]
    cli = summarize_cli_verification(result)
    if not cli["verified"]:
        detail = (
            "本次已请求嘉立创 EDA 官方复验，最终输出尚未通过完整验证。"
            if cli["requested"]
            else "本次未请求嘉立创 EDA 官方复验。"
        )
        human_signoff_items.append(
            {
                "item": "嘉立创 EDA 桌面端全板官方 DRC 与覆铜重灌",
                "reason": f"{detail} 投板前须复核最终工程的覆铜、全项 DRC 和 PCB 文件指纹。",
            }
        )
    if result.status == "REJECTED_INFEASIBLE":
        human_signoff_items.append(
            {
                "item": "物理极限无解需求的人工架构决策",
                "reason": "约束锁与物理载流上限冲突，工程已 0 字节保护未修改，请工程师从建议折中方案（2oz铜厚/解锁换层/开窗加锡）中选择。",
            }
        )

    body: Dict[str, Any] = {
        "schema": "physpcb.signoff_certificate.v1",
        "tool_version": __version__,
        "issued_at_utc": datetime.now(timezone.utc).isoformat(),
        "project_name": result.project_name,
        "profile": asdict(ENGINEERING_PROFILES.get(profile_name, ENGINEERING_PROFILES["jlcpcb_standard"])),
        "effective_limits": getattr(result, "effective_limits", {}),
        "verdict": result.status,
        "physical_verdict": getattr(result, "physical_status", "") or result.status,
        "decision_source": result.decision_source,
        "fingerprints": {
            "pcb_uuid": result.pcb_uuid or (result.cli_after or {}).get("expected_pcb_uuid"),
            "epcb2_before_sha256": result.sha256_before,
            "epcb2_after_sha256": result.sha256_after,
            "lock_displacement_mm": result.lock_displacement_mm,
        },
        "metrics_before": result.before.summary_metrics(),
        "metrics_after": result.after.summary_metrics(),
        "solver_diagnostics": run_solver_diagnostics(result),
        "topology": getattr(result, "topology", {}),
        "power_connectivity_verified": {
            "before": result.before.ir_drop.connectivity_verified,
            "after": result.after.ir_drop.connectivity_verified,
        },
        "power_endpoints": {
            "before": [asdict(endpoint) for endpoint in getattr(result.before.ir_drop, "endpoints", [])],
            "after": [asdict(endpoint) for endpoint in getattr(result.after.ir_drop, "endpoints", [])],
        },
        "cli_verification": cli,
        "transaction_chain": tx_chain,
        "human_signoff_required": human_signoff_items,
    }
    digest = _compute_certificate_digest(body)
    return {**body, "certificate_sha256": digest}


def write_signoff_certificate(result: HealingRunResult, output_path: str | Path, *, profile_name: str = "jlcpcb_standard") -> Path:
    cert = build_signoff_certificate(result, profile_name=profile_name)
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(cert, ensure_ascii=False, indent=2), encoding="utf-8")
    return out


def verify_signoff_certificate(cert_path: str | Path, epcb2_path: str | Path | None = None) -> Dict[str, Any]:
    """Independently verify certificate integrity hash and optional output .epcb2 SHA-256."""
    raw = json.loads(Path(cert_path).read_text(encoding="utf-8"))
    claimed_digest = raw.get("certificate_sha256", "")
    body = {k: v for k, v in raw.items() if k != "certificate_sha256"}
    recomputed = _compute_certificate_digest(body)
    digest_ok = bool(claimed_digest) and (claimed_digest == recomputed)

    file_ok = None
    file_msg = "not checked"
    if epcb2_path is not None:
        from physpcb.tx_engine import sha256_file

        actual_sha = sha256_file(epcb2_path)
        expected_sha = (raw.get("fingerprints") or {}).get("epcb2_after_sha256")
        file_ok = actual_sha == expected_sha
        file_msg = "matched" if file_ok else f"mismatch: actual={actual_sha[:12]} vs cert={str(expected_sha)[:12]}"

    return {
        "valid": digest_ok and file_ok is not False,
        "digest_valid": digest_ok,
        "file_hash_valid": file_ok,
        "file_check": file_msg,
        "verdict": raw.get("verdict"),
        "certificate_sha256": claimed_digest,
    }
