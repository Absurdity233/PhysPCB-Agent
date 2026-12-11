"""Tests for:
1. Real Official 5MB 4-Layer AI PCB Board (295 components, CH32V203 + 2xHT16K33A + USB-C)
   - Multi-layer 5V inner plane IR-Drop accuracy
   - Live USB 90-ohm impedance retuning + silkscreen cleanup + mechanical lock 0.00mm
2. 3D Mechanical Height-Envelope & Enclosure Keepout Interference Engine (ECAD-MCAD)
3. 9-tool MCP JSON-RPC protocol verification
4. Multi-Vendor 3-Protocol Wire Test (OpenAI-compatible / Anthropic / Gemini) + JSON self-correction + Zero-Key-Leak audit
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest

from physpcb.agent.providers import UnifiedLLMClient
from physpcb.agent.runtime import run_healing_loop
from physpcb.mcp_server import handle_rpc
from physpcb.models import LAYER_TOP, ConstraintLock, PowerSpec
from physpcb.parser import parse_epcb2
from physpcb.physics.mech_3d import HeightKeepoutZone, analyze_3d_mechanical_clearance

ROOT = Path(__file__).resolve().parent.parent
BOARD_4L = ROOT / "cases" / "case5_official_4layer_ai_board" / "project"


def test_real_official_5mb_4layer_ai_board_healing_and_plane_ir_drop(tmp_path: Path) -> None:
    proj = parse_epcb2(BOARD_4L)
    assert len(proj.components) >= 290
    assert len(proj.tracks) >= 2000
    assert len(proj.vias) >= 350
    assert len(proj.pours) == 4  # Top GND, Bot GND, Inner1 GND, Inner2 5V

    spec = PowerSpec(
        net_name="5V",
        source_designator="J1",
        loads=[
            {"designator": "U2", "current_a": 1.0},
            {"designator": "U3", "current_a": 1.0},
            {"designator": "U4", "current_a": 0.5},
        ],
        max_drop_mv=50.0,
        max_temp_rise_c=25.0,
        nominal_voltage_v=5.0,
    )
    lock = ConstraintLock(locked_designators=["J1", "U1", "U2", "U3", "U4"])
    res = run_healing_loop(
        BOARD_4L,
        tmp_path / "badge_4l_healed",
        spec,
        lock=lock,
        stackup_code="JLC04161H-7628",
        validate_v3_format=False,
    )
    # Realistic 4-layer 5V plane drop (no island overflow!)
    assert 1.0 <= res.before.ir_drop.max_drop_mv <= 60.0
    # USB_DM/USB_DP differential impedance (initially 101.3 Ohm -> retuned into +/-10% band)
    assert len(res.before.impedance.findings) == 1
    assert len(res.after.impedance.findings) == 0
    # All 13 silkscreen-on-pad overlaps cleared
    assert res.before.dfm.silk_on_pad_violations >= 10
    assert res.after.dfm.silk_on_pad_violations == 0
    # Locked MCU / USB-C / drivers strictly 0.00 mm displacement
    assert res.lock_displacement_mm == 0.0


def test_3d_mechanical_keepout_interference_volume_and_mcp_9_tools() -> None:
    proj = parse_epcb2(BOARD_4L)
    j1 = proj.component_by_designator("J1")
    assert j1 is not None

    # Create a strict 2.0 mm enclosure ceiling right over Type-C connector J1 (height ~3.25 mm)
    zone = HeightKeepoutZone(
        name="battery_lid_low_zone",
        layer_id=LAYER_TOP,
        x_min_mil=j1.x - 200.0,
        y_min_mil=j1.y - 200.0,
        x_max_mil=j1.x + 200.0,
        y_max_mil=j1.y + 200.0,
        max_height_mm=2.0,
    )
    rep = analyze_3d_mechanical_clearance(proj, keepout_zones=[zone])
    assert rep.total_components >= 290
    assert rep.max_top_height_mm >= 3.0
    assert rep.total_interference_volume_mm3 > 10.0
    assert any(i.designator == "J1" for i in rep.interferences)
    assert any(f.code == "MECH_3D_HEIGHT_COLLISION" for f in rep.findings)

    # Verify all 9 MCP tools are exposed and callable
    tools_resp = handle_rpc({"jsonrpc": "2.0", "id": 10, "method": "tools/list"})
    names = {t["name"] for t in tools_resp["result"]["tools"]}
    assert len(names) == 9
    assert {"check_3d_clearance", "selftest_physics", "verify_certificate"} <= names

    mcp_3d = handle_rpc(
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {
                "name": "check_3d_clearance",
                "arguments": {
                    "project_path": str(BOARD_4L),
                    "keepout_zones": [
                        {
                            "name": "lid",
                            "layer_id": LAYER_TOP,
                            "x_min_mil": j1.x - 200.0,
                            "y_min_mil": j1.y - 200.0,
                            "x_max_mil": j1.x + 200.0,
                            "y_max_mil": j1.y + 200.0,
                            "max_height_mm": 2.0,
                        }
                    ],
                },
            },
        }
    )
    data = json.loads(mcp_3d["result"]["content"][0]["text"])
    assert data["total_interference_volume_mm3"] > 10.0


def test_three_wire_protocols_json_retry_and_zero_key_leak(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify OpenAI-compatible, Anthropic, and Gemini wire payloads, JSON self-correction, and zero key leak."""
    secret = "sk-test-never-leak-99999"
    captured_requests: List[Dict[str, Any]] = []
    call_counter = {"n": 0}

    class _FakeResp:
        def __init__(self, payload: Dict[str, Any]) -> None:
            self._payload = payload

        def raise_for_status(self) -> None:
            return None

        def json(self) -> Dict[str, Any]:
            return self._payload

    class _FakeClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> "_FakeClient":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def post(self, url: str, headers: Dict[str, str] | None = None, json: Dict[str, Any] | None = None) -> _FakeResp:
            call_counter["n"] += 1
            captured_requests.append({"url": url, "headers": headers or {}, "json": json or {}})
            # Simulate 1st attempt returning broken prose on OpenAI to exercise JSON self-correction retry!
            if "deepseek.com" in url and call_counter["n"] == 1:
                return _FakeResp({"choices": [{"message": {"content": "Not valid json yet"}}]})
            if "anthropic.com" in url:
                return _FakeResp({"content": [{"type": "text", "text": '{"operator":"DONE","params":{},"rationale":"ok"}'}]})
            if "generativelanguage.googleapis.com" in url:
                return _FakeResp({"candidates": [{"content": {"parts": [{"text": '{"operator":"DONE","params":{},"rationale":"ok"}'}]}}]})
            return _FakeResp({"choices": [{"message": {"content": '```json\n{"operator":"DONE","params":{},"rationale":"ok"}\n```'}}]})

    monkeypatch.setattr(httpx, "Client", _FakeClient)

    for key_name, env_var in (("deepseek", "DEEPSEEK_API_KEY"), ("anthropic", "ANTHROPIC_API_KEY"), ("gemini", "GEMINI_API_KEY")):
        monkeypatch.setenv(env_var, secret)
        client = UnifiedLLMClient(key_name)
        assert client.configured is True
        # Status dict must NEVER expose the secret key
        assert secret not in json.dumps(client.status())
        out = client.complete_json("sys", "usr", max_retries=2)
        assert out["operator"] == "DONE"

    # DeepSeek retried once (2 calls) + Anthropic (1) + Gemini (1) = 4 wire calls
    assert len(captured_requests) == 4
    assert any("x-api-key" in r["headers"] for r in captured_requests)
    assert any("generateContent" in r["url"] for r in captured_requests)
