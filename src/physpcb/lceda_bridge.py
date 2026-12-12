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
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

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
let pcbs = [];
for (let i = 0; i < 24; i++) {
  const p = await eda.dmt_Pcb.getAllPcbsInfo();
  if (p && p.length > 0) {
    pcbs = p;
    break;
  }
  await new Promise(r => setTimeout(r, 500));
}
if (!pcbs.length) {
  throw new Error('Timed out waiting for PCB document to mount in JLCEDA Pro');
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
  await new Promise(r => setTimeout(r, 900));
  const blob = await eda.dmt_EditorControl.getCurrentRenderedAreaImage(tabId);
  if (blob) {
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
        return self.run(args, timeout=60)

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
            opened = self.open_project(project_path, headless=headless)
        except (OSError, subprocess.SubprocessError) as exc:
            return failed(f"Failed to open project: {exc}")
        if not opened.ok:
            return failed(f"Failed to open project: {opened.data or opened.stderr}")

        val = opened.data.get("value") or {}
        session_id = str(val.get("sessionId") or val.get("id") or "")
        if not session_id:
            return failed("CLI did not return a project session")
        try:
            inv = self.invoke_js(
                session_id,
                _VERIFY_AND_RENDER_JS,
                call_args={
                    "expectedPcbUuid": expected_pcb_uuid,
                    "rebuildPour": bool(rebuild_pour),
                    "saveAfterRebuild": bool(save_after_rebuild),
                    "captureRender": render_png_path is not None,
                },
                timeout_ms=60000,
            )
            if not inv.ok or not isinstance(inv.data.get("value"), dict):
                return failed(f"CLI invoke failed: {inv.data.get('error') or inv.stderr}")

            res_val = inv.data["value"]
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
        finally:
            close_failure: Optional[str] = None
            try:
                closed = self.close_session(session_id, destroy=True)
                if not closed.ok:
                    close_failure = str(closed.data or closed.stderr)
            except (OSError, subprocess.SubprocessError) as exc:
                close_failure = str(exc)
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
