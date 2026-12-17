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


def test_hidden_unmounted_project_falls_back_to_visible_and_caches(monkeypatch):
    monkeypatch.delenv("PHYSPCB_CLI_WINDOW", raising=False)
    opened_modes = []
    invokes = []

    class FallbackBridge(LcedaBridge):
        def __init__(self):
            super().__init__(executable="lceda-pro")

        def doctor(self):
            return CliResult(True, 0, {"value": {"bridgeVersion": "4.1.128"}}, "", "")

        def open_project(self, project_path, headless=True):
            opened_modes.append(headless)
            return CliResult(True, 0, {"value": {"sessionId": f"s{len(opened_modes)}"}}, "", "")

        def invoke_js(self, session_id, code, *, call_args=None, timeout_ms=60000):
            invokes.append((session_id, call_args["hidden"]))
            if call_args["hidden"]:
                return CliResult(True, 0, {"value": {"stage": "project_not_mounted"}}, "", "")
            return CliResult(True, 0, {"value": {
                "pcbUuid": "board1",
                "drc": {"state": "passed", "totalCount": 0, "failedItems": 0},
            }}, "", "")

        def close_session(self, session_id, destroy=True):
            return CliResult(True, 0, {"ok": True}, "", "")

    bridge = FallbackBridge()
    r1 = bridge.verify_and_render_with_cli(".", expected_pcb_uuid="board1")
    assert r1["passed_all"] is True
    assert r1["session_modes"] == ["hidden", "visible"]
    assert bridge._needs_window is True

    # Subsequent calls skip the broken hidden session directly.
    r2 = bridge.verify_and_render_with_cli(".", expected_pcb_uuid="board1")
    assert r2["passed_all"] is True
    assert r2["session_modes"] == ["visible"]
    assert opened_modes == [True, False, False]


def test_cli_window_mode_hidden_refuses_fallback_and_never_replays_errors(monkeypatch):
    monkeypatch.setenv("PHYSPCB_CLI_WINDOW", "hidden")
    opened = []

    class HiddenOnlyBridge(LcedaBridge):
        def __init__(self):
            super().__init__(executable="lceda-pro")

        def doctor(self):
            return CliResult(True, 0, {"value": {"bridgeVersion": "4.1.128"}}, "", "")

        def open_project(self, project_path, headless=True):
            opened.append(headless)
            return CliResult(True, 0, {"value": {"sessionId": "s1"}}, "", "")

        def invoke_js(self, session_id, code, *, call_args=None, timeout_ms=60000):
            return CliResult(True, 0, {"value": {"stage": "project_not_mounted"}}, "", "")

        def close_session(self, session_id, destroy=True):
            return CliResult(True, 0, {"ok": True}, "", "")

    report = HiddenOnlyBridge().verify_and_render_with_cli(".", expected_pcb_uuid="board1")
    assert report["passed_all"] is False
    assert "hidden CLI session" in report["reason"]
    assert opened == [True]


def test_render_capture_uses_visible_window_in_auto_mode(tmp_path, monkeypatch):
    monkeypatch.delenv("PHYSPCB_CLI_WINDOW", raising=False)
    opened_modes = []

    class RenderBridge(LcedaBridge):
        def __init__(self):
            super().__init__(executable="lceda-pro")
            self._retry_pause_s = 0.0

        def doctor(self):
            return CliResult(True, 0, {"value": {"bridgeVersion": "4.1.128"}}, "", "")

        def open_project(self, project_path, headless=True):
            opened_modes.append(headless)
            return CliResult(True, 0, {"value": {"sessionId": "s1"}}, "", "")

        def invoke_js(self, session_id, code, *, call_args=None, timeout_ms=60000):
            return CliResult(True, 0, {"value": {
                "pcbUuid": "board1",
                "drc": {"state": "passed", "totalCount": 0, "failedItems": 0},
                "pngB64": "Zm9v",
            }}, "", "")

        def close_session(self, session_id, destroy=True):
            return CliResult(True, 0, {"ok": True}, "", "")

    out_png = tmp_path / "out.png"
    rep = RenderBridge().verify_and_render_with_cli(".", expected_pcb_uuid="board1", render_png_path=out_png)
    assert rep["passed_all"] is True
    assert opened_modes == [False]
    assert out_png.exists() and out_png.read_bytes() == b"foo"


def test_transient_visible_mount_stall_retries_once_and_fails_on_second_stall(monkeypatch):
    monkeypatch.setenv("PHYSPCB_CLI_WINDOW", "visible")
    calls = []

    class FlakyVisibleBridge(LcedaBridge):
        def __init__(self, fail_times):
            super().__init__(executable="lceda-pro")
            self._retry_pause_s = 0.0
            self.fail_times = fail_times

        def doctor(self):
            return CliResult(True, 0, {"value": {"bridgeVersion": "4.1.128"}}, "", "")

        def open_project(self, project_path, headless=True):
            calls.append(headless)
            return CliResult(True, 0, {"value": {"sessionId": f"v{len(calls)}"}}, "", "")

        def invoke_js(self, session_id, code, *, call_args=None, timeout_ms=60000):
            if len(calls) <= self.fail_times:
                return CliResult(True, 0, {"value": {"stage": "project_not_mounted"}}, "", "")
            return CliResult(True, 0, {"value": {
                "pcbUuid": "board1",
                "drc": {"state": "passed", "totalCount": 0, "failedItems": 0},
            }}, "", "")

        def close_session(self, session_id, destroy=True):
            return CliResult(True, 0, {"ok": True}, "", "")

    rep_ok = FlakyVisibleBridge(fail_times=1).verify_and_render_with_cli(".", expected_pcb_uuid="board1")
    assert rep_ok["passed_all"] is True
    assert calls == [False, False]

    calls.clear()
    rep_fail = FlakyVisibleBridge(fail_times=2).verify_and_render_with_cli(".", expected_pcb_uuid="board1")
    assert rep_fail["passed_all"] is False
    assert "visible CLI session" in rep_fail["reason"]
    assert calls == [False, False]


@pytest.mark.parametrize("failure", ["timeout", "BRIDGE_NOT_READY"])
def test_open_project_timeout_cleans_up_and_retries_visible_once(monkeypatch, failure):
    monkeypatch.delenv("PHYSPCB_CLI_WINDOW", raising=False)
    opened = []
    cleaned = []

    class OpenTimeoutBridge(LcedaBridge):
        def __init__(self):
            super().__init__(executable="lceda-pro")
            self._retry_pause_s = 0.0

        def doctor(self):
            return CliResult(True, 0, {"value": {"bridgeVersion": "4.1.128"}}, "", "")

        def _cleanup_alive_sessions_for(self, project_path):
            cleaned.append(str(project_path))

        def open_project(self, project_path, headless=True):
            opened.append(headless)
            if len(opened) == 1:
                if failure == "BRIDGE_NOT_READY":
                    return CliResult(False, 1, {"error": {"code": failure}}, "", "")
                raise subprocess.TimeoutExpired("lceda-pro open", 90)
            return CliResult(True, 0, {"value": {"sessionId": "s2"}}, "", "")

        def invoke_js(self, session_id, code, *, call_args=None, timeout_ms=60000):
            return CliResult(True, 0, {"value": {
                "pcbUuid": "board1",
                "drc": {"state": "passed", "totalCount": 0, "failedItems": 0},
            }}, "", "")

        def close_session(self, session_id, destroy=True):
            return CliResult(True, 0, {"ok": True}, "", "")

    rep = OpenTimeoutBridge().verify_and_render_with_cli(".", expected_pcb_uuid="board1")
    assert rep["passed_all"] is True
    assert opened == [True, False]
    assert len(cleaned) == 1


@pytest.mark.parametrize("stage, code, expected_opens", [
    ("invoke", "BRIDGE_NOT_READY", [True]),
    ("open", "BRIDGE_NOT_READY", [True, False]),
    ("open", "INVALID_PROJECT", [True]),
])
def test_renderer_retry_is_bounded_and_cannot_replay_writes(monkeypatch, stage, code, expected_opens):
    monkeypatch.delenv("PHYSPCB_CLI_WINDOW", raising=False)
    opened, invoked = [], []
    error = CliResult(False, 1, {"error": {"code": code}}, "", "")

    class Unavailable(StubBridge):
        _retry_pause_s = 0

        def open_project(self, project_path, *, headless=True):
            opened.append(headless)
            return error if stage == "open" else super().open_project(project_path, headless=headless)

        def invoke_js(self, session_id, code, **kwargs):
            invoked.append(session_id)
            return error

        def _cleanup_alive_sessions_for(self, project_path):
            assert stage == "open"

    bridge = Unavailable(None)
    result = bridge.verify_and_render_with_cli(".", expected_pcb_uuid="board1", rebuild_pour=True,
                                               save_after_rebuild=True)
    assert result["passed_all"] is False and code in result["reason"]
    assert opened == expected_opens
    assert invoked == (["sandbox"] if stage == "invoke" else [])
    assert bridge.closed_sessions == [(sid, True) for sid in invoked]


