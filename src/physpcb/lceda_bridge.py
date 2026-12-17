"""Cross-platform JLCEDA Pro / EasyEDA Pro CLI bridge (v4.1.70+, verified on v4.1.128).

Provides live, verified integration with the running desktop client:
- doctor(): probe local bridge endpoint
- validate_file(): official byte-level V3 schema validation (`format validate`)
- verify_and_render_with_cli(): open .eprj3 -> wait for PCB mount -> optional
  rebuildAllCopperRegions() & save() -> PCB_Drc.checkDetailed({includeGroups:true})
  -> zoomToAllPrimitives() -> export real 2D canvas PNG via getCurrentRenderedAreaImage()
"""

from __future__ import annotations

import base64
import json
import os
import platform
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

_EDITOR_LOCK = threading.RLock()

PHYSICAL_DRC_GROUPS = {
    "Clearance Error",
    "Clearance Error in the same footprint",
    "Physical Error",
    "Differential Pair Error",
    "Panel Interference",
    "Creepage Error",
}

_VERIFY_AND_RENDER_JS = r"""
const opts = __CLI__.args || {};
const expectedPcbUuid = opts.expectedPcbUuid;
// A CLI session can be alive without having mounted any project. The only
// retryable result is emitted here, before any document is opened or edited.
const project = eda.dmt_Project;
// During application startup waitForReady() may return false immediately
// while the document tree service itself is still being registered.
const attempts = opts.hidden ? 10 : 60;
const maxLoadingAttempts = opts.hidden ? 16 : 90;
let pcbs = [];
for (let i = 0; i < maxLoadingAttempts; i++) {
  if (project?.waitForReady && i === 0) await project.waitForReady(undefined, 2000);
  const p = await eda.dmt_Pcb.getAllPcbsInfo();
  if (p && p.length > 0) {
    pcbs = p;
    break;
  }
  const st = project?.getReadyState ? await project.getReadyState() : null;
  if (st === 'failed') {
    throw new Error('JLCEDA failed to load the project');
  }
  if (i + 1 >= attempts && st !== 'loading') {
    break;
  }
  await new Promise(r => setTimeout(r, 500));
}
if (!pcbs.length) {
  if (project?.getReadyState && await project.getReadyState() === 'failed') {
    throw new Error('JLCEDA failed to load the project');
  }
  if (!project || !(await project.getCurrentProjectInfo()) || opts.expectPcb) {
    return {stage: 'project_not_mounted'};
  }
  throw new Error('Project loaded but no PCB documents were available');
}

const matches = expectedPcbUuid ? pcbs.filter(pcb => pcb.uuid === expectedPcbUuid) : pcbs;
if (matches.length !== 1 || !matches[0].uuid) {
  throw new Error(expectedPcbUuid
    ? 'Expected exactly one PCB with UUID ' + expectedPcbUuid
    : 'An explicit PCB UUID is required for a project with more than one PCB');
}
const pcb = matches[0];
const tabId = await eda.dmt_EditorControl.openDocument(pcb.uuid);
if (!tabId) {
  throw new Error('Failed to open PCB document tab');
}
if (eda.dmt_EditorControl.waitForDocumentReady) {
  if (!(await eda.dmt_EditorControl.waitForDocumentReady(tabId))) {
    throw new Error('PCB document tab did not become ready');
  }
}
if (!(await eda.dmt_EditorControl.activateDocument(tabId))) {
  throw new Error('Failed to activate PCB document tab');
}
await new Promise(r => setTimeout(r, 700));

async function assertActivePcb() {
  const active = await eda.dmt_Pcb.getCurrentPcbInfo();
  if (active?.uuid !== pcb.uuid || active.parentProjectUuid !== pcb.parentProjectUuid) {
    throw new Error('Active PCB UUID does not match the selected project and document');
  }
}
await assertActivePcb();

let pouredGroups = null;
if (opts.rebuildPour) {
  const poured = await eda.pcb_PrimitivePour.rebuildAllCopperRegions();
  if (!Array.isArray(poured)) {
    throw new Error('PCB copper rebuild did not return a result');
  }
  pouredGroups = poured.length;
  if (opts.saveAfterRebuild !== false) {
    await assertActivePcb();
    if (!(await eda.pcb_Document.save())) {
      throw new Error('Failed to save PCB after rebuilding copper');
    }
    await new Promise(r => setTimeout(r, 500));
  }
}

await assertActivePcb();
const drc = await eda.pcb_Drc.checkDetailed({ includeGroups: true });
await assertActivePcb();

let pngB64 = null;
let imgMeta = null;
if (opts.captureRender) {
  await eda.dmt_EditorControl.zoomToAllPrimitives(tabId);
  let blob = null;
  for (let attempt = 0; attempt < 3; attempt++) {
    await new Promise(r => setTimeout(r, 900));
    blob = await eda.dmt_EditorControl.getCurrentRenderedAreaImage(tabId);
    if (blob && blob.size > 0) break;
  }
  if (blob && blob.size > 0) {
    const bytes = new Uint8Array(await blob.arrayBuffer());
    let bin = '';
    const chunk = 0x8000;
    for (let i = 0; i < bytes.length; i += chunk) {
      bin += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
    }
    pngB64 = btoa(bin);
    imgMeta = { size: blob.size, type: blob.type };
  }
}

return {
  pcbName: pcb.name,
  pcbUuid: pcb.uuid,
  tabId,
  pouredGroups,
  drc,
  imgMeta,
  pngB64,
};
"""


@dataclass
class CliResult:
    ok: bool
    returncode: int
    data: Dict[str, Any]
    stdout: str
    stderr: str


def detect_lceda_cli() -> Optional[Path]:
    """Locate lceda-pro or easyeda-pro executable."""
    env_override = os.environ.get("LCEDA_PRO_CLI") or os.environ.get("EASYEDA_PRO_CLI")
    if env_override and Path(env_override).exists():
        return Path(env_override)

    for cmd in ("lceda-pro", "easyeda-pro"):
        found = shutil.which(cmd)
        if found:
            return Path(found)

    system = platform.system()
    candidates: List[Path] = []
    if system == "Windows":
        for drive in ("C:", "D:", "E:", "F:"):
            candidates.extend(
                [
                    Path(f"{drive}/Program Files/lceda-pro/lceda-pro.exe"),
                    Path(f"{drive}/Program Files/easyeda-pro/easyeda-pro.exe"),
                    Path(f"{drive}/Program Files (x86)/lceda-pro/lceda-pro.exe"),
                ]
            )
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            candidates.append(Path(local_app) / "Programs" / "lceda-pro" / "lceda-pro.exe")
    elif system == "Darwin":
        candidates.extend(
            [
                Path("/Applications/JLCEDA Pro.app/Contents/MacOS/lceda-pro"),
                Path("/Applications/EasyEDA Pro.app/Contents/MacOS/easyeda-pro"),
            ]
        )
    else:
        candidates.extend([Path("/opt/lceda-pro/lceda-pro"), Path("/usr/local/bin/lceda-pro")])

    for c in candidates:
        if c.exists():
            return c
    return None


def resolve_eprj3_manifest(project_path: str | Path) -> Path:
    """Resolve the .eprj3 manifest file without mutating the project directory.

    A project may be exported with a manifest name that differs from its
    directory name.  The desktop client can report that mismatch when it is
    opened, but resolving a path must stay read-only.  Sandbox creation is the
    only place that normalizes a copied manifest name.
    """
    p = Path(project_path).resolve()
    if p.is_file() and p.suffix.lower() == ".eprj3":
        proj_dir = p.parent
        manifest = p
    elif p.is_dir():
        proj_dir = p
        cands = sorted(proj_dir.glob("*.eprj3"))
        if not cands:
            raise FileNotFoundError(f"No .eprj3 manifest found in {proj_dir}")
        manifest = cands[0]
    else:
        raise FileNotFoundError(f"Unsupported project path: {p}")

    return manifest


class LcedaBridge:
    """Subprocess bridge around JLCEDA Pro desktop CLI (v4.1.70+)."""

    def __init__(self, executable: Optional[str | Path] = None, timeout: int = 90) -> None:
        self.exe = Path(executable) if executable else detect_lceda_cli()
        self.timeout = timeout
        self._needs_window = False

    @property
    def available(self) -> bool:
        return self.exe is not None and self.exe.exists()

    def run(self, args: List[str], timeout: Optional[int] = None) -> CliResult:
        if not self.available:
            return CliResult(
                ok=False,
                returncode=-1,
                data={"ok": False, "error": "lceda-pro executable not found"},
                stdout="",
                stderr="lceda-pro executable not found",
            )
        proc = subprocess.run(
            [str(self.exe), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout or self.timeout,
        )
        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()
        data: Dict[str, Any] = {}
        for line in reversed(stdout.splitlines()):
            s = line.strip()
            if s.startswith("{") and s.endswith("}"):
                try:
                    data = json.loads(s)
                    break
                except json.JSONDecodeError:
                    continue
        if not data and stdout.startswith("{"):
            try:
                data = json.loads(stdout)
            except json.JSONDecodeError:
                pass
        ok = bool(data.get("ok")) if data else (proc.returncode == 0)
        return CliResult(ok=ok, returncode=proc.returncode, data=data, stdout=stdout, stderr=stderr)

    def doctor(self) -> CliResult:
        return self.run(["doctor"], timeout=15)

    def validate_file(self, file_path: str | Path, lenient: bool = False, max_problems: int = 30) -> CliResult:
        args = ["format", "validate", "--file", str(Path(file_path).resolve()), "--max-problems", str(max_problems)]
        if lenient:
            args.extend(["--lenient", "true"])
        res = self.run(args, timeout=30)
        if res.data and isinstance(res.data.get("value"), dict):
            res.ok = bool(res.data["value"].get("ok", False))
        return res

    def open_project(self, project_path: str | Path, headless: bool = True) -> CliResult:
        manifest = resolve_eprj3_manifest(project_path)
        args = ["open", "--path", str(manifest), "--headless", "true" if headless else "false"]
        return self.run(args, timeout=90)

    def _cleanup_alive_sessions_for(self, project_path: str | Path) -> None:
        """Close any lingering alive CLI session bound to the same manifest after an open timeout."""
        try:
            manifest = resolve_eprj3_manifest(project_path)
            listed = self.run(["session", "list"], timeout=15)
        except (OSError, subprocess.SubprocessError, FileNotFoundError):
            return
        sessions = listed.data.get("value") if isinstance(listed.data, dict) else None
        if not isinstance(sessions, list):
            return
        for item in sessions:
            if not isinstance(item, dict) or item.get("status") != "alive" or item.get("origin") != "cli":
                continue
            spath = item.get("path")
            sid = str(item.get("sessionId") or "")
            if sid and spath:
                try:
                    if Path(spath).resolve() == manifest:
                        self.close_session(sid, destroy=True)
                except (OSError, subprocess.SubprocessError):
                    pass

    def close_session(self, session_id: str, destroy: bool = True) -> CliResult:
        args = ["session", "close", "--session", session_id]
        if destroy:
            args.extend(["--destroy", "true"])
        return self.run(args, timeout=25)

    def invoke_js(
        self,
        session_id: str,
        code: str,
        *,
        call_args: Optional[Dict[str, Any]] = None,
        timeout_ms: int = 60000,
    ) -> CliResult:
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as tf:
            tf.write(code)
            code_file = Path(tf.name)
        try:
            cmd = [
                "invoke",
                "--session",
                session_id,
                "--code-file",
                str(code_file),
                "--timeout",
                str(timeout_ms),
            ]
            if call_args is not None:
                cmd.extend(["--args", json.dumps(call_args, ensure_ascii=False)])
            return self.run(cmd, timeout=max(30, timeout_ms // 1000 + 25))
        finally:
            code_file.unlink(missing_ok=True)

    def _invoke_project(self, project_path, options, headless):
        """Own one fresh CLI session per attempt and never replay uncertain writes."""
        mode = os.getenv("PHYSPCB_CLI_WINDOW", "auto").strip().lower()
        if mode not in ("auto", "hidden", "visible"):
            raise ValueError("PHYSPCB_CLI_WINDOW must be auto, hidden or visible")
        # Headless Electron windows cannot reliably capture rendered canvas PNGs.
        need_visible_for_render = bool(options.get("captureRender")) and mode == "auto"
        hidden = (
            headless
            and not need_visible_for_render
            and (mode == "hidden" or (mode == "auto" and not getattr(self, "_needs_window", False)))
        )
        expect_pcb = bool(options.get("expectedPcbUuid"))
        if not expect_pcb:
            try:
                p = Path(project_path).resolve()
                root = p.parent if p.is_file() else p
                expect_pcb = root.is_dir() and any(root.rglob("*.epcb2"))
            except OSError:
                expect_pcb = False
        attempts = []
        visible_mount_retries = 0
        open_retries = 0
        retry_pause_s = float(getattr(self, "_retry_pause_s", 0.8))
        with _EDITOR_LOCK:
            while True:
                try:
                    opened = self.open_project(project_path, headless=hidden)
                except subprocess.TimeoutExpired:
                    if open_retries or mode == "hidden":
                        raise
                    opened = None
                # 4.1.128 can report a connected desktop while the new renderer
                # has no command space. Retry only the open, never invoke_js.
                if opened is not None and not opened.ok:
                    error = opened.data.get("error") or opened.stderr
                    if (open_retries or mode == "hidden" or not isinstance(error, dict)
                            or error.get("code") != "BRIDGE_NOT_READY"):
                        raise ValueError(f"Failed to open project: {error}")
                if opened is None or not opened.ok:
                    open_retries += 1
                    self._cleanup_alive_sessions_for(project_path)
                    hidden = False
                    if retry_pause_s > 0:
                        time.sleep(retry_pause_s)
                    continue
                val = opened.data.get("value") or {}
                session_id = str(val.get("sessionId") or val.get("id") or "")
                if not session_id:
                    raise ValueError("CLI did not return a project session")
                attempts.append("hidden" if hidden else "visible")
                close_failure = None
                try:
                    if val.get("path") and Path(val["path"]).resolve() != resolve_eprj3_manifest(project_path):
                        raise ValueError("CLI session path differs from the selected project")
                    inv = self.invoke_js(
                        session_id, _VERIFY_AND_RENDER_JS,
                        call_args={**options, "hidden": hidden, "expectPcb": expect_pcb}, timeout_ms=120000,
                    )
                finally:
                    try:
                        closed = self.close_session(session_id, destroy=True)
                        if not closed.ok:
                            close_failure = str(closed.data or closed.stderr)
                    except (OSError, subprocess.SubprocessError) as exc:
                        close_failure = str(exc)
                if not inv.ok or not isinstance(inv.data.get("value"), dict):
                    raise ValueError(f"CLI invoke failed: {inv.data.get('error') or inv.stderr}")
                result = inv.data["value"]
                if result != {"stage": "project_not_mounted"}:
                    if len(attempts) >= 2 and "hidden" in attempts and result.get("pcbUuid"):
                        self._needs_window = True
                    return result, session_id, attempts, close_failure
                if close_failure:
                    raise ValueError(f"Failed to close PCB session: {close_failure}")
                if hidden:
                    if mode != "auto":
                        raise ValueError(f"Project did not mount in the {attempts[-1]} CLI session")
                    hidden = False
                    if retry_pause_s > 0:
                        time.sleep(retry_pause_s)
                    continue
                if visible_mount_retries < 1:
                    visible_mount_retries += 1
                    if retry_pause_s > 0:
                        time.sleep(retry_pause_s)
                    continue
                raise ValueError(f"Project did not mount in the {attempts[-1]} CLI session")

    def verify_and_render_with_cli(
        self,
        project_path: str | Path,
        *,
        expected_pcb_uuid: Optional[str] = None,
        rebuild_pour: bool = True,
        save_after_rebuild: bool = True,
        render_png_path: Optional[str | Path] = None,
        headless: bool = True,
    ) -> Dict[str, Any]:
        """Run live JLCEDA Pro verification for a known PCB, or an unambiguous single-board project."""

        def failed(
            reason: str, *, connected: bool = True, pcb_uuid: Optional[str] = None
        ) -> Dict[str, Any]:
            return {
                "cli_connected": connected,
                "expected_pcb_uuid": expected_pcb_uuid,
                "pcb_uuid": pcb_uuid,
                "pcb_identity_verified": False,
                "passed_all": False,
                "passed_physical": False,
                "total_drc_errors": None,
                "physical_drc_errors": None,
                "groups": [],
                "poured_groups": None,
                "render_png": None,
                "render_b64": None,
                "reason": reason,
            }

        if expected_pcb_uuid == "":
            return failed("Offline PCB document has no UUID", connected=False)

        try:
            doc = self.doctor()
        except (OSError, subprocess.SubprocessError) as exc:
            return failed(f"JLCEDA Pro bridge probe failed: {exc}", connected=False)
        if not doc.ok:
            return failed("JLCEDA Pro desktop client is not running or bridge unavailable", connected=False)

        try:
            res_val, session_id, attempts, close_failure = self._invoke_project(
                project_path,
                {"expectedPcbUuid": expected_pcb_uuid, "rebuildPour": bool(rebuild_pour),
                 "saveAfterRebuild": bool(save_after_rebuild), "captureRender": render_png_path is not None},
                headless,
            )
            returned_uuid = res_val.get("pcbUuid")
            pcb_uuid = returned_uuid if isinstance(returned_uuid, str) else None
            if not pcb_uuid or (
                expected_pcb_uuid is not None and pcb_uuid != expected_pcb_uuid
            ):
                return failed("CLI result did not identify the expected PCB", pcb_uuid=pcb_uuid)
            drc = res_val.get("drc")
            if not isinstance(drc, dict):
                drc = {}
            groups = drc.get("groups", [])
            violations = drc.get("violations", [])
            if not isinstance(groups, list) or not all(
                isinstance(g, dict) and isinstance(g.get("name"), str)
                and type(g.get("count")) is int and g["count"] >= 0
                for g in groups
            ):
                return failed("CLI returned malformed DRC groups", pcb_uuid=pcb_uuid)
            if not isinstance(violations, list) or not all(isinstance(v, dict) for v in violations):
                return failed("CLI returned malformed DRC violations", pcb_uuid=pcb_uuid)
            total_cnt = drc.get("totalCount")
            failed_items = drc.get("failedItems")
            counts_valid = (
                type(total_cnt) is int and total_cnt >= len(violations)
                and all(g["count"] <= total_cnt for g in groups)
                and type(failed_items) is int and failed_items >= 0
            )
            phys_cnt = sum(g["count"] for g in groups if g["name"] in PHYSICAL_DRC_GROUPS)
            # Also count Safe Spacing violations directly if groups omitted
            if not groups and violations:
                phys_cnt = sum(1 for v in violations if v.get("errorType") in ("Safe Spacing", "Physical", "Clearance"))

            png_b64 = res_val.get("pngB64")
            saved_path: Optional[str] = None
            if png_b64 and render_png_path is not None:
                out_p = Path(render_png_path)
                out_p.parent.mkdir(parents=True, exist_ok=True)
                out_p.write_bytes(base64.b64decode(png_b64))
                saved_path = str(out_p.resolve())

            verification = {
                "cli_connected": True,
                "session_id": session_id,
                "session_modes": attempts,
                "bridge_version": (doc.data.get("value") or {}).get("bridgeVersion"),
                "pcb_name": res_val.get("pcbName"),
                "expected_pcb_uuid": expected_pcb_uuid,
                "pcb_uuid": pcb_uuid,
                "pcb_identity_verified": True,
                "poured_groups": res_val.get("pouredGroups"),
                "drc_state": drc.get("state"),
                "failed_items": failed_items,
                "total_drc_errors": total_cnt,
                "physical_drc_errors": phys_cnt,
                "passed_all": (counts_valid and drc.get("state") == "passed" and total_cnt == 0 and failed_items == 0),
                "passed_physical": (
                    counts_valid and drc.get("state") in ("passed", "failed") and phys_cnt == 0 and failed_items == 0
                ),
                "groups": groups,
                "violations": violations[:40],
                "img_meta": res_val.get("imgMeta"),
                "render_png": saved_path,
                "render_b64": png_b64,
            }
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            return failed(f"CLI verification failed: {exc}")
        if close_failure is not None:
            verification.update(
                passed_all=False,
                passed_physical=False,
                reason=f"Failed to close PCB session: {close_failure}",
            )
        return verification

    def verify_pcb_with_cli(
        self,
        project_path: str | Path,
        *,
        expected_pcb_uuid: Optional[str] = None,
        rebuild_pour: bool = True,
        headless: bool = True,
    ) -> Dict[str, Any]:
        """Backward-compatible helper delegating to verify_and_render_with_cli."""
        res = self.verify_and_render_with_cli(
            project_path, expected_pcb_uuid=expected_pcb_uuid, rebuild_pour=rebuild_pour, headless=headless
        )
        return {
            "cli_connected": res.get("cli_connected", False),
            "passed": res.get("passed_physical", False),
            "passed_all": res.get("passed_all", False),
            "expected_pcb_uuid": res.get("expected_pcb_uuid"),
            "pcb_uuid": res.get("pcb_uuid"),
            "pcb_identity_verified": res.get("pcb_identity_verified", False),
            "drc_errors": res.get("physical_drc_errors"),
            "total_drc_errors": res.get("total_drc_errors"),
            "poured_groups": res.get("poured_groups"),
            "groups": res.get("groups", []),
            "violations": res.get("violations", []),
        }
