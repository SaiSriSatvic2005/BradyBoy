import ctypes
from datetime import datetime
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
from typing import Any, Callable

if sys.platform == "win32":
    import winreg
else:
    winreg = None  # type: ignore[assignment]

from tools.file_tools import FileToolkit


# Friendly aliases -> candidate executables or safe Windows URI protocols (never uses shell=True).
ALLOWED_APPS: dict[str, tuple[str, ...]] = {
    "vscode": ("code", "code.cmd", "Code.exe"),
    "notepad": ("notepad", "notepad.exe"),
    "explorer": ("explorer", "explorer.exe"),
    "terminal": ("wt", "wt.exe", "powershell", "powershell.exe"),
    "chrome": ("chrome", "chrome.exe"),
    "brave": ("brave", "brave.exe"),
    "edge": ("msedge", "msedge.exe"),
    "firefox": ("firefox", "firefox.exe"),
    "camera": ("microsoft.windows.camera:",),
    "calculator": ("calc", "calc.exe"),
    "paint": ("mspaint", "mspaint.exe"),
    "settings": ("ms-settings:",),
    "photos": ("ms-photos:",),
    "clock": ("ms-clock:",),
    "snipping tool": ("SnippingTool.exe", "ScreenClippingHost.exe"),
    "task manager": ("taskmgr", "taskmgr.exe"),
    "spotify": ("Spotify.exe", "spotify.exe"),
    "whatsapp": ("WhatsApp.exe",),
    "discord": ("Discord.exe",),
    "vlc": ("vlc", "vlc.exe"),
    "word": ("winword", "WINWORD.EXE"),
    "excel": ("excel", "EXCEL.EXE"),
    "powerpoint": ("powerpnt", "POWERPNT.EXE"),
}

FORBIDDEN_APP_NAMES = {
    "format",
    "format.com",
    "diskpart",
    "diskpart.exe",
    "regedit",
    "regedit.exe",
    "reg",
    "reg.exe",
    "bcdedit",
    "bcdedit.exe",
    "cipher",
    "cipher.exe",
    "vssadmin",
    "vssadmin.exe",
    "sfc",
    "sfc.exe",
    "chkdsk",
    "chkdsk.exe",
    "shutdown",
    "shutdown.exe",
    "taskkill",
    "taskkill.exe",
    "del",
    "erase",
    "rmdir",
    "rd",
    "runas",
    "runas.exe",
    "powershell_hack",
}

_COMMON_APP_SUBPATHS: dict[str, tuple[str, ...]] = {
    "chrome.exe": (
        r"Google\Chrome\Application\chrome.exe",
    ),
    "brave.exe": (
        r"BraveSoftware\Brave-Browser\Application\brave.exe",
    ),
    "msedge.exe": (
        r"Microsoft\Edge\Application\msedge.exe",
    ),
    "firefox.exe": (
        r"Mozilla Firefox\firefox.exe",
    ),
    "Code.exe": (
        r"Microsoft VS Code\Code.exe",
    ),
    "Spotify.exe": (
        r"Spotify\Spotify.exe",
    ),
    "vlc.exe": (
        r"VideoLAN\VLC\vlc.exe",
    ),
    "WINWORD.EXE": (
        r"Microsoft Office\root\Office16\WINWORD.EXE",
    ),
    "EXCEL.EXE": (
        r"Microsoft Office\root\Office16\EXCEL.EXE",
    ),
    "POWERPNT.EXE": (
        r"Microsoft Office\root\Office16\POWERPNT.EXE",
    ),
}

POWER_ACTIONS = {"lock", "sleep", "shutdown", "restart", "cancel_shutdown"}
_UNSAFE_APP_CHARS = re.compile(r"[;&|><`\r\n$]|\.\.")
_START_APPS_CACHE: dict[str, str] | None = None


def _normalize_app_token(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", name.lower()).strip()


def _lookup_windows_app_path(exe_name: str) -> str | None:
    """Resolve executable path via Windows Registry App Paths (HKCU / HKLM)."""
    if sys.platform != "win32" or winreg is None:
        return None
    subkey_name = exe_name if exe_name.lower().endswith(".exe") else f"{exe_name}.exe"
    subkey = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{subkey_name}"
    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(root, subkey) as key:
                val, _ = winreg.QueryValueEx(key, None)
                if isinstance(val, str):
                    cleaned = val.strip().strip('"')
                    if cleaned and Path(cleaned).is_file():
                        return cleaned
        except OSError:
            continue
    return None


def _lookup_common_install_dirs(candidates: tuple[str, ...]) -> str | None:
    """Search standard Program Files / LocalAppData install paths for Windows apps."""
    if sys.platform != "win32":
        return None
    bases = [
        os.environ.get("ProgramFiles", ""),
        os.environ.get("ProgramFiles(x86)", ""),
        os.environ.get("LocalAppData", ""),
        str(Path(os.environ.get("LocalAppData", "")) / "Programs") if os.environ.get("LocalAppData") else "",
        os.environ.get("AppData", ""),
    ]
    for cand in candidates:
        exe_key = cand if cand.lower().endswith(".exe") else f"{cand}.exe"
        rel_paths = _COMMON_APP_SUBPATHS.get(exe_key, ())
        for base in bases:
            if not base:
                continue
            base_path = Path(base)
            for rel in rel_paths:
                full = base_path / rel
                if full.is_file():
                    return str(full)
    return None


def _iter_start_menu_shortcuts() -> list[tuple[str, Path]]:
    """Collect Start Menu .lnk shortcuts on Windows for general installed app launch."""
    if sys.platform != "win32":
        return []
    dirs = [
        Path(base) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
        for base in (os.environ.get("ProgramData", ""), os.environ.get("AppData", ""))
        if base
    ]
    entries: list[tuple[str, Path]] = []
    for root in dirs:
        if not root.is_dir():
            continue
        for lnk in root.rglob("*.lnk"):
            entries.append((_normalize_app_token(lnk.stem), lnk))
    return entries


def _lookup_start_menu_shortcut(query: str) -> Path | None:
    norm = _normalize_app_token(query)
    if not norm:
        return None
    shortcuts = _iter_start_menu_shortcuts()
    for stem_norm, lnk in shortcuts:
        if stem_norm == norm:
            return lnk
    for stem_norm, lnk in shortcuts:
        if norm in stem_norm and "uninstall" not in stem_norm:
            return lnk
    return None


def _get_start_apps_map(refresh: bool = False) -> dict[str, str]:
    """Lazily query Windows UWP/Store StartApps once via PowerShell Get-StartApps."""
    global _START_APPS_CACHE
    if sys.platform != "win32":
        return {}
    if _START_APPS_CACHE is not None and not refresh:
        return _START_APPS_CACHE
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", "Get-StartApps | ConvertTo-Json -Compress"],
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
        )
        if res.returncode != 0 or not res.stdout.strip():
            _START_APPS_CACHE = {}
            return _START_APPS_CACHE
        data = json.loads(res.stdout)
        if isinstance(data, dict):
            data = [data]
        mapping: dict[str, str] = {}
        for item in data:
            name = str(item.get("Name") or "").strip()
            appid = str(item.get("AppID") or "").strip()
            if name and appid:
                mapping[_normalize_app_token(name)] = appid
        _START_APPS_CACHE = mapping
    except Exception:
        _START_APPS_CACHE = {}
    return _START_APPS_CACHE


def _lookup_uwp_aumid(query: str) -> str | None:
    norm = _normalize_app_token(query)
    if not norm:
        return None
    apps = _get_start_apps_map()
    if norm in apps:
        return apps[norm]
    for name_norm, appid in apps.items():
        if norm in name_norm and "uninstall" not in name_norm:
            return appid
    return None


def _default_popen(cmd: list[str]) -> int:
    proc = subprocess.Popen(cmd, shell=False)
    return proc.pid


def _run_shutdown_cmd(cmd: list[str], fallback_detail: str) -> tuple[bool, str]:
    """Run Windows shutdown.exe subcommands safely with UTF-8 decoding."""
    try:
        res = subprocess.run(
            cmd,
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        detail = (res.stdout or res.stderr or fallback_detail).strip()
        return res.returncode == 0, detail
    except (OSError, subprocess.TimeoutExpired) as error:
        return False, str(error)


def _default_power_runner(action: str, delay_seconds: int) -> dict[str, Any]:
    if sys.platform != "win32":
        raise OSError("Windows power control is only supported on Windows.")

    if action == "lock":
        ok = bool(ctypes.windll.user32.LockWorkStation())
        return {"executed": ok, "action": "lock", "detail": "Workstation locked."}

    if action == "sleep":
        try:
            subprocess.Popen(
                ["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"],
                shell=False,
            )
            return {"executed": True, "action": "sleep", "detail": "Sleep requested."}
        except OSError as error:
            return {"executed": False, "action": "sleep", "detail": str(error)}

    if action == "shutdown":
        ok, detail = _run_shutdown_cmd(
            ["shutdown", "/s", "/t", str(delay_seconds)],
            f"Shutdown scheduled in {delay_seconds}s.",
        )
        return {
            "executed": ok,
            "action": "shutdown",
            "delay_seconds": delay_seconds,
            "detail": detail,
        }

    if action == "restart":
        ok, detail = _run_shutdown_cmd(
            ["shutdown", "/r", "/t", str(delay_seconds)],
            f"Restart scheduled in {delay_seconds}s.",
        )
        return {
            "executed": ok,
            "action": "restart",
            "delay_seconds": delay_seconds,
            "detail": detail,
        }

    # cancel_shutdown
    ok, detail = _run_shutdown_cmd(
        ["shutdown", "/a"],
        "Scheduled shutdown cancelled.",
    )
    return {
        "executed": ok,
        "action": "cancel_shutdown",
        "detail": detail,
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


_SITE_URL_ALIASES: dict[str, str] = {
    "gmail": "https://mail.google.com",
    "mail": "https://mail.google.com",
    "youtube": "https://www.youtube.com",
    "google": "https://www.google.com",
    "github": "https://github.com",
    "chatgpt": "https://chatgpt.com",
    "reddit": "https://www.reddit.com",
    "x": "https://x.com",
    "twitter": "https://x.com",
    "whatsapp": "https://web.whatsapp.com",
    "linkedin": "https://www.linkedin.com",
    "drive": "https://drive.google.com",
    "calendar": "https://calendar.google.com",
}


def _normalize_web_url(raw_url: str) -> str:
    clean = (raw_url or "").strip()
    if not clean:
        raise ValueError("URL cannot be empty.")
    alias = _SITE_URL_ALIASES.get(clean.lower().strip("/"))
    if alias:
        return alias
    if clean.lower().startswith(("http://", "https://")):
        return clean
    if "://" in clean:
        return clean  # let validate_public_url block non-http schemes explicitly
    if "." in clean and " " not in clean:
        return f"https://{clean}"
    return clean


class SystemToolkit:
    """Safe desktop app launcher, browser tab opener, workspace inspector, and Windows power control."""

    def __init__(
        self,
        file_toolkit: FileToolkit,
        launcher: Callable[[list[str]], int] | None = None,
        power_runner: Callable[[str, int], dict[str, Any]] | None = None,
        url_validator: Callable[[str], str] | None = None,
    ):
        self.file_toolkit = file_toolkit
        self.launcher = launcher or _default_popen
        self.power_runner = power_runner or _default_power_runner
        self.url_validator = url_validator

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

    def list_installed_apps(self, query: str = "") -> list[dict[str, str]]:
        """List discoverable desktop & Store apps matching an optional search query."""
        q = _normalize_app_token(query or "")
        seen: dict[str, dict[str, str]] = {}

        for alias in sorted(ALLOWED_APPS):
            if not q or q in alias:
                seen[alias] = {"name": alias, "source": "alias"}

        for norm_name, lnk in _iter_start_menu_shortcuts():
            if "uninstall" in norm_name:
                continue
            if not q or q in norm_name:
                seen.setdefault(norm_name, {"name": lnk.stem, "source": "start_menu"})

        for norm_name, appid in _get_start_apps_map().items():
            if "uninstall" in norm_name:
                continue
            if not q or q in norm_name:
                seen.setdefault(norm_name, {"name": norm_name, "source": f"store:{appid}"})

        return list(seen.values())[:40]

    def _resolve_app_command(self, raw_name: str, normalized_key: str) -> tuple[list[str], bool]:
        """Resolve an app name to a shell=False argv list and whether it accepts target_path."""
        alias_map = {
            "vs code": "vscode",
            "visual studio code": "vscode",
            "google chrome": "chrome",
            "brave browser": "brave",
            "microsoft edge": "edge",
            "file explorer": "explorer",
            "windows terminal": "terminal",
            "calc": "calculator",
            "snip": "snipping tool",
        }
        lookup_key = alias_map.get(normalized_key, normalized_key)
        candidates = ALLOWED_APPS.get(lookup_key)
        explorer_exe = shutil.which("explorer.exe") or "explorer.exe"

        if candidates and candidates[0].endswith(":"):
            return [explorer_exe, candidates[0]], False

        search_names = candidates or (raw_name.strip(), f"{raw_name.strip()}.exe")
        for name in search_names:
            found = shutil.which(name)
            if found:
                return [found], True

        for name in search_names:
            reg_hit = _lookup_windows_app_path(name)
            if reg_hit:
                return [reg_hit], True

        dir_hit = _lookup_common_install_dirs(search_names)
        if dir_hit:
            return [dir_hit], True

        shortcut = _lookup_start_menu_shortcut(raw_name)
        if shortcut is not None:
            return [explorer_exe, str(shortcut)], False

        aumid = _lookup_uwp_aumid(raw_name)
        if aumid is not None:
            return [explorer_exe, f"shell:AppsFolder\\{aumid}"], False

        if candidates and self.launcher is not _default_popen:
            return [candidates[0]], True

        raise FileNotFoundError(
            f"Application '{raw_name}' is not installed or could not be located on this PC."
        )

    def open_application(self, app_name: str, target_path: str | None = None) -> dict[str, Any]:
        if not isinstance(app_name, str) or not app_name.strip():
            raise ValueError("Application name is required.")

        raw = app_name.strip()
        if _UNSAFE_APP_CHARS.search(raw):
            raise PermissionError(f"Application '{app_name}' contains forbidden characters.")

        key = raw.lower()
        stem = Path(key).name
        if key in FORBIDDEN_APP_NAMES or stem in FORBIDDEN_APP_NAMES:
            raise PermissionError(f"Application '{app_name}' is blocked by safety policy.")

        resolved_target: str | None = None
        if target_path is not None:
            if not isinstance(target_path, str):
                raise ValueError("target_path must be a string.")
            clean_target = target_path.strip()
            if clean_target:
                lowered_target = clean_target.lower()
                if (
                    lowered_target.startswith(("http://", "https://", "www."))
                    or lowered_target.strip("/") in _SITE_URL_ALIASES
                ) and key in {"brave", "brave browser", "chrome", "google chrome", "edge", "microsoft edge", "firefox"}:
                    return self.open_url_in_browser(clean_target, browser=key)
                safe_target = self.file_toolkit.resolve_safe_path(clean_target)
                resolved_target = str(safe_target)

        cmd, accepts_target = self._resolve_app_command(raw, key)
        if resolved_target is not None:
            if not accepts_target:
                raise ValueError(f"Application '{key}' does not accept a target_path argument.")
            cmd.append(resolved_target)

        pid = self.launcher(cmd)
        return {
            "launched": True,
            "app": key,
            "command": cmd,
            "target_path": resolved_target,
            "pid": pid,
        }

    def open_url_in_browser(self, url: str, browser: str = "default") -> dict[str, Any]:
        """Open any validated public URL as a new tab in the requested browser (e.g. 'brave', 'chrome', 'edge', 'default')."""
        from tools.browser_tools import validate_public_url

        normalized = _normalize_web_url(url)
        validator = self.url_validator or validate_public_url
        safe_url = validator(normalized)
        clean_browser = (browser or "default").strip().lower()
        if clean_browser in {"", "default", "system"}:
            import webbrowser

            opened = bool(webbrowser.open_new_tab(safe_url))
            return {"launched": opened, "browser": "default", "url": safe_url, "pid": None}

        browser_aliases = {
            "brave browser": "brave",
            "google chrome": "chrome",
            "microsoft edge": "edge",
        }
        b_key = browser_aliases.get(clean_browser, clean_browser)
        if b_key not in {"brave", "chrome", "edge", "firefox"}:
            raise ValueError(
                f"Unsupported browser '{browser}'. Choose one of: brave, chrome, edge, firefox, default."
            )
        cmd, _ = self._resolve_app_command(b_key, b_key)
        launch_cmd = [cmd[0], safe_url]
        pid = self.launcher(launch_cmd)
        return {"launched": True, "browser": b_key, "url": safe_url, "command": launch_cmd, "pid": pid}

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

    def assistant_control(self, action: str = "sleep") -> dict[str, Any]:
        """Put Brady into standby/sleep or stop voice listening (never affects OS power)."""
        clean = (action or "").strip().lower()
        if clean not in {"sleep", "stop", "mute"}:
            raise ValueError("Unsupported assistant action. Allowed: sleep, stop, mute.")
        return {
            "assistant_action": clean,
            "stop_listening": clean in {"sleep", "stop", "mute"},
            "detail": f"Brady voice assistant set to '{clean}' mode.",
        }
