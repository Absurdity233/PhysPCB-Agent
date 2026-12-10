"""Cross-platform JLCEDA Pro / EasyEDA Pro CLI bridge (v4.1.70+).

Auto-detects lceda-pro / easyeda-pro on Windows/macOS/Linux (including Windows
Start Menu shortcuts and default install folders), exposes:
- doctor(): probe running client bridge
- validate_file(): official byte-level V3 schema validation (`format validate`)
- verify_project_with_cli(): open .eprj3 -> rebuild copper pours -> save -> run official DRC
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional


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


class LcedaBridge:
    """Thin, reliable subprocess wrapper around JLCEDA Pro built-in CLI."""

    def __init__(self, executable: Optional[str | Path] = None, timeout: int = 60) -> None:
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
        # Parse last JSON object in stdout (handles occasional warning preamble)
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
        # format validate puts semantic pass/fail in data["value"]["ok"]
        if res.data and isinstance(res.data.get("value"), dict):
            res.ok = bool(res.data["value"].get("ok", False))
        return res

    def open_project(self, project_path: str | Path, headless: bool = True) -> CliResult:
        args = ["open", "--path", str(Path(project_path).resolve())]
        if headless:
            args.append("--headless")
        return self.run(args, timeout=45)

    def close_session(self, session_id: str, destroy: bool = True) -> CliResult:
        args = ["session", "close", "--session", session_id]
        if destroy:
            args.append("--destroy")
        return self.run(args, timeout=20)

    def invoke_js(self, session_id: str, source: str, timeout: int = 45) -> CliResult:
        return self.run(["invoke", "--session", session_id, "--source", source], timeout=timeout)

    def verify_pcb_with_cli(
        self,
        project_path: str | Path,
        *,
        rebuild_pour: bool = True,
        headless: bool = True,
    ) -> Dict[str, Any]:
        """Run official CLI gate: open -> optional rebuildAllCopperRegions -> save -> checkDetailed DRC."""
        doc = self.doctor()
        if not doc.ok:
            return {
                "cli_connected": False,
                "passed": False,
                "drc_errors": None,
                "reason": "JLCEDA Pro desktop client is not running or bridge unavailable",
                "doctor": doc.data,
            }

        opened = self.open_project(project_path, headless=headless)
        if not opened.ok:
            return {
                "cli_connected": True,
                "passed": False,
                "drc_errors": None,
                "reason": f"Failed to open project: {opened.data or opened.stderr}",
            }

        val = opened.data.get("value") or {}
        session_id = val.get("sessionId") or val.get("id") or ""
        try:
            rebuild_res: Optional[CliResult] = None
            if rebuild_pour and session_id:
                rebuild_res = self.invoke_js(
                    session_id,
                    "await eda.pcb_PrimitivePour.rebuildAllCopperRegions(); await eda.pcb_Document.save(); return {rebuilt:true};",
                )
            drc_js = (
                "const res = await eda.pcb_Drc.checkDetailed({strict:false, includeVerboseError:true});"
                "return res;"
            )
            drc_res = self.invoke_js(session_id, drc_js) if session_id else CliResult(False, -1, {}, "", "no session")
            drc_val = drc_res.data.get("value") if isinstance(drc_res.data, dict) else None

            # Normalize violation counts across client versions
            violations: List[Any] = []
            if isinstance(drc_val, dict):
                violations = drc_val.get("violations") or drc_val.get("errors") or []
                passed = bool(drc_val.get("passed", len(violations) == 0))
            elif isinstance(drc_val, bool):
                passed = drc_val
            else:
                passed = bool(drc_res.ok)
            return {
                "cli_connected": True,
                "session_id": session_id,
                "rebuild_ok": rebuild_res.ok if rebuild_res else None,
                "passed": passed and len(violations) == 0,
                "drc_errors": len(violations),
                "violations": violations[:50],
                "raw_drc": drc_res.data,
            }
        finally:
            if session_id:
                self.close_session(session_id, destroy=True)
