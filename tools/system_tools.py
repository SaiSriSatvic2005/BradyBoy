import ctypes
from datetime import datetime
from pathlib import Path
import platform
import shutil
import subprocess
import sys
from typing import Any, Callable

from tools.file_tools import FileToolkit


# Explicit allowlist of desktop applications Brady is permitted to launch.
# Maps friendly aliases -> candidate executable names (never uses shell=True).
ALLOWED_APPS: dict[str, tuple[str, ...]] = {
    "vscode": ("code", "code.cmd"),
    "notepad": ("notepad", "notepad.exe"),
    "explorer": ("explorer", "explorer.exe"),
    "terminal": ("wt", "wt.exe", "powershell", "powershell.exe"),
    "chrome": ("chrome", "chrome.exe"),
}

POWER_ACTIONS = {"lock", "sleep", "shutdown", "restart", "cancel_shutdown"}


def _default_popen(cmd: list[str]) -> int:
    proc = subprocess.Popen(cmd, shell=False)
    return proc.pid


def _default_power_runner(action: str, delay_seconds: int) -> dict[str, Any]:
    if sys.platform != "win32":
        raise OSError("Windows power control is only supported on Windows.")

    if action == "lock":
        ok = bool(ctypes.windll.user32.LockWorkStation())
        return {"executed": ok, "action": "lock", "detail": "Workstation locked."}

    if action == "sleep":
        subprocess.Popen(
            ["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"],
            shell=False,
        )
        return {"executed": True, "action": "sleep", "detail": "Sleep requested."}

    if action == "shutdown":
        res = subprocess.run(
            ["shutdown", "/s", "/t", str(delay_seconds)],
            shell=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
        return {
            "executed": res.returncode == 0,
            "action": "shutdown",
            "delay_seconds": delay_seconds,
            "detail": (res.stdout or res.stderr or f"Shutdown scheduled in {delay_seconds}s.").strip(),
        }

    if action == "restart":
        res = subprocess.run(
            ["shutdown", "/r", "/t", str(delay_seconds)],
            shell=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
        return {
            "executed": res.returncode == 0,
            "action": "restart",
            "delay_seconds": delay_seconds,
            "detail": (res.stdout or res.stderr or f"Restart scheduled in {delay_seconds}s.").strip(),
        }

    # cancel_shutdown
    res = subprocess.run(
        ["shutdown", "/a"],
        shell=False,
        capture_output=True,
        text=True,
        timeout=5,
    )
    return {
        "executed": res.returncode == 0,
        "action": "cancel_shutdown",
        "detail": (res.stdout or res.stderr or "Scheduled shutdown cancelled.").strip(),
    }


def _detect_project_types(project_dir: Path) -> list[str]:
    markers = {
        "pubspec.yaml": "Flutter/Dart",
        "pyproject.toml": "Python",
        "requirements.txt": "Python",
        "main.py": "Python",
        "package.json": "Node/JS",
        "Cargo.toml": "Rust",
        "pom.xml": "Java/Maven",
    }
    found = []
    for filename, label in markers.items():
        if (project_dir / filename).exists() and label not in found:
            found.append(label)
    return found or ["General"]


def _run_git(project_dir: Path, args: list[str]) -> tuple[bool, str]:
    try:
        completed = subprocess.run(
            ["git", *args],
            cwd=str(project_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            shell=False,
        )
        return completed.returncode == 0, completed.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return False, ""


class SystemToolkit:
    """Safe desktop app launcher, workspace inspector, and Windows power control."""

    def __init__(
        self,
        file_toolkit: FileToolkit,
        launcher: Callable[[list[str]], int] | None = None,
        power_runner: Callable[[str, int], dict[str, Any]] | None = None,
    ):
        self.file_toolkit = file_toolkit
        self.launcher = launcher or _default_popen
        self.power_runner = power_runner or _default_power_runner

    def get_system_info(self) -> dict[str, Any]:
        disk_target = next(
            (root for root in self.file_toolkit.allowed_roots if root.exists()),
            Path.cwd(),
        )
        usage = shutil.disk_usage(disk_target)
        return {
            "time": datetime.now().strftime("%I:%M:%S %p"),
            "os": f"{platform.system()} {platform.release()}",
            "python_version": platform.python_version(),
            "allowed_roots": [str(r) for r in self.file_toolkit.allowed_roots],
            "free_disk_gb": round(usage.free / (1024**3), 2),
        }

    def inspect_project_status(self, directory: str = ".") -> dict[str, Any]:
        target = self.file_toolkit.resolve_safe_path(directory)
        if not target.is_dir():
            raise NotADirectoryError(f"Not a directory: '{target}'.")

        is_git, branch = _run_git(target, ["branch", "--show-current"])
        changed_files: list[str] = []
        recent_commits: list[str] = []

        if is_git:
            ok_status, status_out = _run_git(target, ["status", "--short"])
            if ok_status and status_out:
                changed_files = status_out.splitlines()[:30]
            ok_log, log_out = _run_git(target, ["log", "-n", "5", "--oneline"])
            if ok_log and log_out:
                recent_commits = log_out.splitlines()

        return {
            "directory": str(target),
            "project_types": _detect_project_types(target),
            "is_git_repo": is_git,
            "git_branch": branch or None,
            "changed_files": changed_files,
            "recent_commits": recent_commits,
        }

    def open_application(self, app_name: str, target_path: str | None = None) -> dict[str, Any]:
        if not isinstance(app_name, str) or not app_name.strip():
            raise ValueError("Application name is required.")

        key = app_name.strip().lower()
        candidates = ALLOWED_APPS.get(key)
        if not candidates:
            raise PermissionError(
                f"Application '{app_name}' is not on Brady's allowlist: {sorted(ALLOWED_APPS)}"
            )

        executable = None
        for name in candidates:
            found = shutil.which(name)
            if found:
                executable = found
                break

        cmd = [executable or candidates[0]]

        resolved_target: str | None = None
        if target_path is not None and target_path.strip():
            safe_target = self.file_toolkit.resolve_safe_path(target_path)
            resolved_target = str(safe_target)
            cmd.append(resolved_target)

        pid = self.launcher(cmd)
        return {
            "launched": True,
            "app": key,
            "command": cmd,
            "target_path": resolved_target,
            "pid": pid,
        }

    def power_action(self, action: str, delay_seconds: int = 30) -> dict[str, Any]:
        if not isinstance(action, str) or action.strip().lower() not in POWER_ACTIONS:
            raise ValueError(f"Unsupported power action '{action}'. Allowed: {sorted(POWER_ACTIONS)}")

        clean_action = action.strip().lower()
        if isinstance(delay_seconds, bool) or not isinstance(delay_seconds, int):
            raise ValueError("delay_seconds must be an integer.")
        if clean_action in {"shutdown", "restart"} and not (10 <= delay_seconds <= 3600):
            raise ValueError(
                "For safety, shutdown/restart delay_seconds must be between 10 and 3600 seconds."
            )

        return self.power_runner(clean_action, delay_seconds)

    def cancel_pending_shutdown(self) -> dict[str, Any]:
        return self.power_action("cancel_shutdown")
