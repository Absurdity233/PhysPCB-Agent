"""Regression coverage for official PCB selection and verification responses."""

import json
import shutil
import subprocess

import pytest

from physpcb.lceda_bridge import CliResult, LcedaBridge, _VERIFY_AND_RENDER_JS


class StubBridge(LcedaBridge):
    def __init__(self, response):
        self.response = response
        self.call_args = None
        self.closed_sessions = []

    def doctor(self):
        return CliResult(True, 0, {"value": {"bridgeVersion": "4.1.128"}}, "", "")

    def open_project(self, project_path, *, headless=True):
        return CliResult(True, 0, {"value": {"sessionId": "sandbox"}}, "", "")

    def invoke_js(self, session_id, code, *, call_args, timeout_ms):
        self.call_args = call_args
        return CliResult(True, 0, {"value": self.response}, "", "")

    def close_session(self, session_id, destroy=True):
        self.closed_sessions.append((session_id, destroy))
        return CliResult(True, 0, {"ok": True}, "", "")


@pytest.mark.parametrize(
    "drc, expected",
    [
        ({"state": "passed", "totalCount": 0, "failedItems": 0}, True),
        ({"state": "passed", "totalCount": 0}, False),
        ({"state": "passed", "totalCount": 0, "failedItems": 0,
          "groups": [{"name": "Power Error", "count": 2}]}, False),
        ({"state": "incomplete", "totalCount": 0, "failedItems": 1}, False),
        ({"state": "failed", "totalCount": 1, "failedItems": 0}, False),
    ],
)
def test_requires_explicit_complete_drc(drc, expected):
    bridge = StubBridge({"pcbUuid": "selected", "drc": drc})
    report = bridge.verify_and_render_with_cli(".", expected_pcb_uuid="selected")

    assert bridge.call_args["expectedPcbUuid"] == "selected"
    assert bridge.closed_sessions == [("sandbox", True)]
    assert report["pcb_uuid"] == "selected"
    assert report["pcb_identity_verified"] is True
    assert report["passed_all"] is expected


def test_rejects_drc_response_for_another_pcb(tmp_path):
    render = tmp_path / "render.png"
    bridge = StubBridge({
        "pcbUuid": "another",
        "drc": {"state": "passed", "totalCount": 0, "failedItems": 0},
        "pngB64": "Zm9v",
    })
    report = bridge.verify_and_render_with_cli(".", expected_pcb_uuid="selected", render_png_path=render)

    assert bridge.closed_sessions == [("sandbox", True)]
    assert report["pcb_uuid"] == "another"
    assert report["pcb_identity_verified"] is False
    assert report["passed_all"] is False
    assert not render.exists()


def test_returns_unverified_result_after_cli_timeout(monkeypatch):
    bridge = StubBridge({})

    def timed_out(*args, **kwargs):
        raise subprocess.TimeoutExpired("lceda-pro invoke", 60)

    monkeypatch.setattr(bridge, "invoke_js", timed_out)
    report = bridge.verify_and_render_with_cli(".", expected_pcb_uuid="selected")

    assert bridge.closed_sessions == [("sandbox", True)]
    assert report["pcb_identity_verified"] is False
    assert report["passed_all"] is False
    assert "timed out" in report["reason"]


def test_session_close_failure_blocks_passing_result(monkeypatch):
    bridge = StubBridge({
        "pcbUuid": "selected",
        "drc": {"state": "passed", "totalCount": 0, "failedItems": 0},
    })
    monkeypatch.setattr(
        bridge, "close_session", lambda *args, **kwargs: CliResult(False, 1, {"ok": False}, "", "session busy")
    )
    report = bridge.verify_and_render_with_cli(".", expected_pcb_uuid="selected")

    assert report["pcb_identity_verified"] is True
    assert report["passed_all"] is False
    assert "Failed to close PCB session" in report["reason"]


@pytest.mark.parametrize(
    "target, active_uuid, save_ok, operations, success",
    [
        ("board2", "board2", True, ["open:board2", "rebuild", "save", "drc"], True),
        ("absent", "board1", True, [], False),
        (None, "board1", True, [], False),
        ("board2", "board1", True, ["open:board2"], False),
        ("board2", "board2", False, ["open:board2", "rebuild", "save"], False),
    ],
)
def test_cli_script_checks_board_identity_before_mutating(target, active_uuid, save_ok, operations, success):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise the desktop bridge JavaScript offline")

    js = """
const calls = [];
const [target, activeUuid, saveOk] = JSON.parse(process.argv[1]);
const pcbDocs = [{uuid: "board1", parentProjectUuid: "project"}, {uuid: "board2", parentProjectUuid: "project"}];
const eda = {
  dmt_Pcb: {
    getAllPcbsInfo: async () => pcbDocs,
    getCurrentPcbInfo: async () => ({uuid: activeUuid, parentProjectUuid: "project"})
  },
  dmt_EditorControl: {
    openDocument: async uuid => { calls.push("open:" + uuid); return uuid + "@project"; },
    waitForDocumentReady: async () => true,
    activateDocument: async () => true
  },
  pcb_PrimitivePour: {
    rebuildAllCopperRegions: async () => { calls.push("rebuild"); return [{}]; }
  },
  pcb_Document: {
    save: async () => { calls.push("save"); return saveOk; }
  },
  pcb_Drc: {
    checkDetailed: async () => { calls.push("drc"); return {state: "passed"}; }
  }
};
const __CLI__ = {args: {expectedPcbUuid: target, rebuildPour: true}};
const setTimeout = f => f();
(async () => {
""" + _VERIFY_AND_RENDER_JS + """
})().then(value => console.log(JSON.stringify({calls, value})))
    .catch(error => console.log(JSON.stringify({calls, error: error.message})));
"""
    result = subprocess.run(
        [node, "-e", js, json.dumps([target, active_uuid, save_ok])],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=10,
    )
    report = json.loads(result.stdout)

    assert report["calls"] == operations
    assert ("value" in report) is success
    if success:
        assert report["value"]["pcbUuid"] == target
