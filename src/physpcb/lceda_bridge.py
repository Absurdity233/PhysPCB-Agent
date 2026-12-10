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

const tabId = await eda.dmt_EditorControl.openDocument(pcbs[0].uuid);
if (!tabId) {
  throw new Error('Failed to open PCB document tab');
}
if (eda.dmt_EditorControl.waitForDocumentReady) {
  await eda.dmt_EditorControl.waitForDocumentReady(tabId);
}
await eda.dmt_EditorControl.activateDocument(tabId);
await new Promise(r => setTimeout(r, 700));

let pouredGroups = null;
const opts = __CLI__.args || {};
if (opts.rebuildPour) {
  const poured = await eda.pcb_PrimitivePour.rebuildAllCopperRegions();
  pouredGroups = Array.isArray(poured) ? poured.length : 0;
  if (opts.saveAfterRebuild !== false) {
    await eda.pcb_Document.save();
    await new Promise(r => setTimeout(r, 500));
  }
}

const drc = await eda.pcb_Drc.checkDetailed({ includeGroups: true });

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
  pcbName: pcbs[0].name,
  pcbUuid: pcbs[0].uuid,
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
    """Resolve the .eprj3 manifest file and ensure its stem matches its parent directory name."""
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

    if manifest.stem != proj_dir.name:
        target = proj_dir / f"{proj_dir.name}.eprj3"
        manifest.rename(target)
        manifest = target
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
        rebuild_pour: bool = True,
        save_after_rebuild: bool = True,
        render_png_path: Optional[str | Path] = None,
        headless: bool = True,
    ) -> Dict[str, Any]:
        """Run live JLCEDA Pro verification gate: rebuild pours, save, checkDetailed DRC, and export 2D PNG."""
        doc = self.doctor()
        if not doc.ok:
            return {
                "cli_connected": False,
                "passed_all": False,
                "passed_physical": False,
                "total_drc_errors": None,
                "physical_drc_errors": None,
                "groups": [],
                "poured_groups": None,
                "render_png": None,
                "render_b64": None,
                "reason": "JLCEDA Pro desktop client is not running or bridge unavailable",
            }

        opened = self.open_project(project_path, headless=headless)
        if not opened.ok:
            return {
                "cli_connected": True,
                "passed_all": False,
                "passed_physical": False,
                "total_drc_errors": None,
                "physical_drc_errors": None,
                "groups": [],
                "poured_groups": None,
                "render_png": None,
                "render_b64": None,
                "reason": f"Failed to open project: {opened.data or opened.stderr}",
            }

        val = opened.data.get("value") or {}
        session_id = str(val.get("sessionId") or val.get("id") or "")
        try:
            inv = self.invoke_js(
                session_id,
                _VERIFY_AND_RENDER_JS,
                call_args={
                    "rebuildPour": bool(rebuild_pour),
                    "saveAfterRebuild": bool(save_after_rebuild),
                    "captureRender": render_png_path is not None,
                },
                timeout_ms=60000,
            )
            if not inv.ok or not isinstance(inv.data.get("value"), dict):
                return {
                    "cli_connected": True,
                    "session_id": session_id,
                    "passed_all": False,
                    "passed_physical": False,
                    "total_drc_errors": None,
                    "physical_drc_errors": None,
                    "groups": [],
                    "poured_groups": None,
                    "render_png": None,
                    "render_b64": None,
                    "reason": f"CLI invoke failed: {inv.data.get('error') or inv.stderr}",
                }

            res_val = inv.data["value"]
            drc = res_val.get("drc") or {}
            groups = drc.get("groups") or []
            violations = drc.get("violations") or []
            total_cnt = int(drc.get("totalCount", len(violations)))
            failed_items = int(drc.get("failedItems", 0))
            phys_cnt = sum(int(g.get("count", 0)) for g in groups if g.get("name") in PHYSICAL_DRC_GROUPS)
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

            return {
                "cli_connected": True,
                "session_id": session_id,
                "bridge_version": (doc.data.get("value") or {}).get("bridgeVersion"),
                "pcb_name": res_val.get("pcbName"),
                "poured_groups": res_val.get("pouredGroups"),
                "drc_state": drc.get("state"),
                "failed_items": failed_items,
                "total_drc_errors": total_cnt,
                "physical_drc_errors": phys_cnt,
                "passed_all": (drc.get("state") == "passed" and total_cnt == 0 and failed_items == 0),
                "passed_physical": (phys_cnt == 0 and failed_items == 0),
                "groups": groups,
                "violations": violations[:40],
                "img_meta": res_val.get("imgMeta"),
                "render_png": saved_path,
                "render_b64": png_b64,
            }
        finally:
            if session_id:
                self.close_session(session_id, destroy=True)

    def verify_pcb_with_cli(
        self,
        project_path: str | Path,
        *,
        rebuild_pour: bool = True,
        headless: bool = True,
    ) -> Dict[str, Any]:
        """Backward-compatible helper delegating to verify_and_render_with_cli."""
        res = self.verify_and_render_with_cli(project_path, rebuild_pour=rebuild_pour, headless=headless)
        return {
            "cli_connected": res.get("cli_connected", False),
            "passed": res.get("passed_physical", False),
            "passed_all": res.get("passed_all", False),
            "drc_errors": res.get("physical_drc_errors"),
            "total_drc_errors": res.get("total_drc_errors"),
            "poured_groups": res.get("poured_groups"),
            "groups": res.get("groups", []),
            "violations": res.get("violations", []),
        }
