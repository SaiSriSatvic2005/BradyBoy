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
    "cmd",
    "cmd.exe",
    "wscript",
    "wscript.exe",
    "cscript",
    "cscript.exe",
    "mshta",
    "mshta.exe",
    "rundll32",
    "rundll32.exe",
    "certutil",
    "certutil.exe",
    "bitsadmin",
    "bitsadmin.exe",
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
_START_APPS_CACHE: tuple[float, dict[str, str]] | None = None
_START_MENU_CACHE: tuple[float, list[tuple[str, Path]]] | None = None
_APP_DISCOVERY_TTL_SECONDS = 600.0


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


def _iter_start_menu_shortcuts(refresh: bool = False) -> list[tuple[str, Path]]:
    """Collect Start Menu .lnk shortcuts on Windows with a 10-minute TTL cache."""
    import time

    global _START_MENU_CACHE
    if sys.platform != "win32":
        return []
    now = time.monotonic()
    if _START_MENU_CACHE is not None and not refresh and (now - _START_MENU_CACHE[0]) < _APP_DISCOVERY_TTL_SECONDS:
        return _START_MENU_CACHE[1]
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
    if entries:
        _START_MENU_CACHE = (now, entries)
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
    """Lazily query Windows UWP/Store StartApps with a 10-min TTL (never caches empty failures)."""
    import time

    global _START_APPS_CACHE
    if sys.platform != "win32":
        return {}
    now = time.monotonic()
    if _START_APPS_CACHE is not None and not refresh and (now - _START_APPS_CACHE[0]) < _APP_DISCOVERY_TTL_SECONDS:
        return _START_APPS_CACHE[1]
    try:
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", "Get-StartApps | ConvertTo-Json -Compress"],
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
            creationflags=creation_flags,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return _START_APPS_CACHE[1] if _START_APPS_CACHE is not None else {}
        data = json.loads(res.stdout)
        if isinstance(data, dict):
            data = [data]
        mapping: dict[str, str] = {}
        for item in data:
            name = str(item.get("Name") or "").strip()
            appid = str(item.get("AppID") or "").strip()
            if name and appid:
                mapping[_normalize_app_token(name)] = appid
        if mapping:
            _START_APPS_CACHE = (now, mapping)
        return mapping
    except Exception:
        return _START_APPS_CACHE[1] if _START_APPS_CACHE is not None else {}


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
            # False = sleep (not hibernate), False = allow apps veto, False = enable wake events
            ok = bool(ctypes.windll.powrprof.SetSuspendState(False, False, False))
            return {"executed": ok, "action": "sleep", "detail": "Sleep requested."}
        except Exception as error:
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
    "google mail": "https://mail.google.com",
    "youtube": "https://www.youtube.com",
    "yt": "https://www.youtube.com",
    "google": "https://www.google.com",
    "github": "https://github.com",
    "chatgpt": "https://chatgpt.com",
    "reddit": "https://www.reddit.com",
    "x": "https://x.com",
    "twitter": "https://x.com",
    "whatsapp": "https://web.whatsapp.com",
    "wa": "https://web.whatsapp.com",
    "instagram": "https://www.instagram.com",
    "insta": "https://www.instagram.com",
    "ig": "https://www.instagram.com",
    "linkedin": "https://www.linkedin.com",
    "drive": "https://drive.google.com",
    "google drive": "https://drive.google.com",
    "docs": "https://docs.google.com",
    "google docs": "https://docs.google.com",
    "sheets": "https://sheets.google.com",
    "google sheets": "https://sheets.google.com",
    "maps": "https://maps.google.com",
    "google maps": "https://maps.google.com",
    "meet": "https://meet.google.com",
    "google meet": "https://meet.google.com",
    "calendar": "https://calendar.google.com",
    "google calendar": "https://calendar.google.com",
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
        self._recent_launches: dict[str, float] = {}

    def get_system_info(self) -> dict[str, Any]:
        disk_target = next(
            (root for root in self.file_toolkit.allowed_roots if root.exists()),
            Path.cwd(),
        )
        usage = shutil.disk_usage(disk_target)
        info: dict[str, Any] = {
            "time": datetime.now().strftime("%I:%M:%S %p"),
            "os": f"{platform.system()} {platform.release()}",
            "python_version": platform.python_version(),
            "allowed_roots": [str(r) for r in self.file_toolkit.allowed_roots],
            "free_disk_gb": round(usage.free / (1024**3), 2),
        }
        try:
            import psutil

            vm = psutil.virtual_memory()
            info["ram_used_pct"] = round(float(vm.percent), 1)
            info["ram_free_gb"] = round(vm.available / (1024**3), 2)
            info["cpu_pct"] = round(float(psutil.cpu_percent(interval=None)), 1)
            bat = psutil.sensors_battery()
            if bat is not None:
                info["battery_pct"] = round(float(bat.percent), 1)
                info["power_plugged"] = bool(bat.power_plugged)
        except Exception:
            pass
        return info

    def inspect_project_status(self, directory: str = ".") -> dict[str, Any]:
        target = self.file_toolkit.resolve_safe_path(directory)
        if not target.is_dir():
            raise NotADirectoryError(f"Not a directory: '{target}'.")

        ok_status, status_out = _run_git(target, ["status", "--porcelain=v2", "--branch"])
        is_git = ok_status
        branch: str | None = None
        changed_files: list[str] = []
        recent_commits: list[str] = []

        if is_git:
            for line in status_out.splitlines():
                if line.startswith("# branch.head "):
                    b = line.removeprefix("# branch.head ").strip()
                    branch = None if b == "(detached)" else b
                elif not line.startswith("#") and len(changed_files) < 30:
                    changed_files.append(line)
            ok_log, log_out = _run_git(target, ["log", "-n", "5", "--oneline"])
            if ok_log and log_out:
                recent_commits = log_out.splitlines()

        return {
            "directory": str(target),
            "project_types": _detect_project_types(target),
            "is_git_repo": is_git,
            "git_branch": branch,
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
        if _UNSAFE_APP_CHARS.search(raw) or any(ch in raw for ch in ("\\", "/", ":")):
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
        canonical_key = alias_map.get(key, key)

        # Harness-enforced app lifecycle (only on real OS launcher so unit mocks remain deterministic):
        # if the app is already open and no target_path was given, focus it instead of spawning duplicates!
        if self.launcher is _default_popen and resolved_target is None and sys.platform == "win32":
            existing = self._try_focus_existing_app(canonical_key, raw)
            if existing is not None:
                return existing
            import time

            now_m = time.monotonic()
            last_t = self._recent_launches.get(canonical_key, 0.0)
            if (now_m - last_t) < 2.5:
                return {
                    "launched": False,
                    "already_open": True,
                    "focused_existing": False,
                    "deduped": True,
                    "app": canonical_key,
                    "note": f"'{raw}' was just launched moments ago — wait for its window instead of opening a duplicate.",
                }
            self._recent_launches[canonical_key] = now_m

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

    @staticmethod
    def _try_focus_existing_app(canonical_key: str, raw_name: str) -> dict[str, Any] | None:
        """Focus an already-running desktop app window instead of launching a duplicate instance."""
        proc_map = {
            "brave": ("brave.exe",),
            "chrome": ("chrome.exe",),
            "edge": ("msedge.exe",),
            "firefox": ("firefox.exe",),
            "vscode": ("code.exe",),
            "notepad": ("notepad.exe",),
            "paint": ("mspaint.exe",),
            "calculator": ("calculatorapp.exe", "calc.exe"),
            "spotify": ("spotify.exe",),
            "discord": ("discord.exe",),
            "whatsapp": ("whatsapp.exe", "whatsapp.root.exe"),
            "explorer": ("explorer.exe",),
            "terminal": ("windowsterminal.exe", "wt.exe"),
        }
        want_procs = set(proc_map.get(canonical_key, ()))
        if not want_procs:
            return None
        try:
            from tools.window_tools import WindowToolkit

            wtk = WindowToolkit()
            for win in wtk.list_open_windows():
                proc = str(win.get("process_name") or "").strip().lower()
                title = str(win.get("title") or "").strip()
                if proc == "explorer.exe" and title.lower() in {"", "program manager"}:
                    continue
                if proc in want_procs:
                    hwnd = int(win["handle"])
                    wtk.backend.focus_handle(hwnd)
                    return {
                        "launched": False,
                        "already_open": True,
                        "focused_existing": True,
                        "app": canonical_key,
                        "window": title,
                        "handle": hwnd,
                        "note": (
                            f"'{raw_name}' is already open ('{title}'). "
                            "Focused the existing window instead of spawning a duplicate."
                        ),
                    }
        except Exception:
            return None
        return None

    def _detect_preferred_open_browser(self) -> str | None:
        """Return the currently active or topmost open browser key so URLs stay in ONE browser."""
        if sys.platform != "win32":
            return None
        proc_to_key = {
            "brave.exe": "brave",
            "chrome.exe": "chrome",
            "msedge.exe": "edge",
            "firefox.exe": "firefox",
        }
        try:
            from tools.window_tools import WindowToolkit

            for win in WindowToolkit().list_open_windows():
                proc = str(win.get("process_name") or "").strip().lower()
                if proc in proc_to_key:
                    return proc_to_key[proc]
        except Exception:
            return None
        return None

    def open_url_in_browser(self, url: str, browser: str = "default") -> dict[str, Any]:
        """Open any validated public URL cleanly, keeping browser affinity and avoiding duplicate tabs."""
        from tools.browser_tools import validate_public_url
        from urllib.parse import urlparse

        normalized = _normalize_web_url(url)
        validator = self.url_validator or validate_public_url
        safe_url = validator(normalized)
        clean_browser = (browser or "default").strip().lower()
        browser_aliases = {
            "brave browser": "brave",
            "google chrome": "chrome",
            "microsoft edge": "edge",
        }
        b_key = browser_aliases.get(clean_browser, clean_browser)

        # Keep browser affinity when running on the real OS launcher (avoid random Edge/Chrome/Brave hopping!)
        if self.launcher is _default_popen and b_key in {"", "default", "system"}:
            inferred = self._detect_preferred_open_browser()
            if inferred:
                b_key = inferred

        # Reuse existing tab when the same host is already open (only on real launcher so unit tests stay deterministic)
        if self.launcher is _default_popen and sys.platform == "win32":
            host = (urlparse(safe_url).hostname or "").lower().removeprefix("www.")
            host_label = host.split(".")[0] if host else ""
            try:
                import time

                now_m = time.monotonic()
                url_key = f"url:{safe_url.lower().rstrip('/')}"
                if (now_m - self._recent_launches.get(url_key, 0.0)) < 2.5:
                    return {
                        "launched": False,
                        "already_open": True,
                        "deduped": True,
                        "browser": b_key,
                        "url": safe_url,
                    }
                if host_label and len(host_label) >= 3:
                    from tools.browser_tabs import BrowserTabToolkit

                    bt = BrowserTabToolkit()
                    existing_tab = bt.find_existing_tab_for_url(safe_url)
                    if existing_tab is not None:
                        bt.switch_tab(host_label, browser=b_key if b_key in {"brave", "chrome", "edge", "firefox"} else "")
                        return {
                            "launched": False,
                            "already_open": True,
                            "switched_existing_tab": True,
                            "browser": b_key,
                            "url": safe_url,
                            "tab_title": existing_tab.get("title", ""),
                        }
                self._recent_launches[url_key] = now_m
            except Exception:
                pass

        if b_key in {"", "default", "system"}:
            import webbrowser

            opened = bool(webbrowser.open_new_tab(safe_url))
            return {"launched": opened, "browser": "default", "url": safe_url, "pid": None}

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

    @staticmethod
    def _get_audio_endpoint():
        """Return Windows Core Audio IAudioEndpointVolume COM pointer via comtypes (no pycaw needed)."""
        if sys.platform != "win32":
            raise OSError("Windows volume control is only supported on Windows.")
        import comtypes
        from ctypes import POINTER, c_float, c_int, c_uint, c_void_p
        from comtypes import COMMETHOD, GUID, HRESULT, IUnknown

        CLSID_MMDeviceEnumerator = GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
        IID_IAudioEndpointVolume = GUID("{5CDF2C82-841E-4546-9722-0CF74078229A}")

        class IAudioEndpointVolume(IUnknown):
            _iid_ = IID_IAudioEndpointVolume
            _methods_ = [
                COMMETHOD([], HRESULT, "RegisterControlChangeNotify", (["in"], c_void_p, "pNotify")),
                COMMETHOD([], HRESULT, "UnregisterControlChangeNotify", (["in"], c_void_p, "pNotify")),
                COMMETHOD([], HRESULT, "GetChannelCount", (["out"], POINTER(c_uint), "pnChannelCount")),
                COMMETHOD([], HRESULT, "SetMasterVolumeLevel", (["in"], c_float, "fLevelDB"), (["in"], POINTER(GUID), "pguidEventContext")),
                COMMETHOD([], HRESULT, "SetMasterVolumeLevelScalar", (["in"], c_float, "fLevel"), (["in"], POINTER(GUID), "pguidEventContext")),
                COMMETHOD([], HRESULT, "GetMasterVolumeLevel", (["out"], POINTER(c_float), "pfLevelDB")),
                COMMETHOD([], HRESULT, "GetMasterVolumeLevelScalar", (["out"], POINTER(c_float), "pfLevel")),
                COMMETHOD([], HRESULT, "SetChannelVolumeLevel", (["in"], c_uint, "nChannel"), (["in"], c_float, "fLevelDB"), (["in"], POINTER(GUID), "pguidEventContext")),
                COMMETHOD([], HRESULT, "SetChannelVolumeLevelScalar", (["in"], c_uint, "nChannel"), (["in"], c_float, "fLevel"), (["in"], POINTER(GUID), "pguidEventContext")),
                COMMETHOD([], HRESULT, "GetChannelVolumeLevel", (["in"], c_uint, "nChannel"), (["out"], POINTER(c_float), "pfLevelDB")),
                COMMETHOD([], HRESULT, "GetChannelVolumeLevelScalar", (["in"], c_uint, "nChannel"), (["out"], POINTER(c_float), "pfLevel")),
                COMMETHOD([], HRESULT, "SetMute", (["in"], c_int, "bMute"), (["in"], POINTER(GUID), "pguidEventContext")),
                COMMETHOD([], HRESULT, "GetMute", (["out"], POINTER(c_int), "pbMute")),
            ]

        class IMMDevice(IUnknown):
            _iid_ = GUID("{D666063F-1587-4E43-81F1-B948E807363F}")
            _methods_ = [
                COMMETHOD([], HRESULT, "Activate", (["in"], POINTER(GUID), "iid"), (["in"], ctypes.c_ulong, "dwClsCtx"), (["in"], c_void_p, "pActivationParams"), (["out"], POINTER(POINTER(IUnknown)), "ppInterface")),
            ]

        class IMMDeviceEnumerator(IUnknown):
            _iid_ = GUID("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
            _methods_ = [
                COMMETHOD([], HRESULT, "EnumAudioEndpoints", (["in"], c_int, "dataFlow"), (["in"], ctypes.c_ulong, "dwStateMask"), (["out"], POINTER(c_void_p), "ppDevices")),
                COMMETHOD([], HRESULT, "GetDefaultAudioEndpoint", (["in"], c_int, "dataFlow"), (["in"], c_int, "role"), (["out"], POINTER(POINTER(IMMDevice)), "ppEndpoint")),
            ]

        try:
            comtypes.CoInitialize()
        except Exception:
            pass
        enumerator = comtypes.CoCreateInstance(CLSID_MMDeviceEnumerator, IMMDeviceEnumerator, comtypes.CLSCTX_INPROC_SERVER)
        device = enumerator.GetDefaultAudioEndpoint(0, 1)  # eRender, eMultimedia
        iface = device.Activate(ctypes.byref(IID_IAudioEndpointVolume), comtypes.CLSCTX_ALL, None)
        return iface.QueryInterface(IAudioEndpointVolume)

    def get_volume(self) -> dict[str, Any]:
        """Get current Windows master output volume percentage and mute state."""
        ep = self._get_audio_endpoint()
        level = int(round(float(ep.GetMasterVolumeLevelScalar()) * 100.0))
        muted = bool(ep.GetMute())
        return {"volume_percent": max(0, min(100, level)), "muted": muted}

    def set_volume(self, level: int) -> dict[str, Any]:
        """Set Windows master output volume directly (0-100%) without opening Settings."""
        if isinstance(level, bool) or not isinstance(level, int) or not (0 <= level <= 100):
            raise ValueError("level must be an integer between 0 and 100.")
        ep = self._get_audio_endpoint()
        ep.SetMasterVolumeLevelScalar(float(level) / 100.0, None)
        if level > 0:
            try:
                ep.SetMute(0, None)
            except Exception:
                pass
        return {"volume_percent": level, "muted": bool(ep.GetMute()), "updated": True}

    def set_mute(self, muted: bool) -> dict[str, Any]:
        """Mute or unmute Windows master audio output directly."""
        if not isinstance(muted, bool):
            raise ValueError("muted must be a boolean.")
        ep = self._get_audio_endpoint()
        ep.SetMute(1 if muted else 0, None)
        return {"muted": bool(ep.GetMute()), "updated": True}

    def get_brightness(self) -> dict[str, Any]:
        """Get current Windows laptop display brightness percentage (0-100%)."""
        if sys.platform != "win32":
            raise OSError("Windows brightness control is only supported on Windows.")
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        res = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "(Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightness | Select-Object -First 1).CurrentBrightness",
            ],
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            creationflags=creation_flags,
        )
        raw = (res.stdout or "").strip()
        if res.returncode != 0 or not raw.isdigit():
            raise RuntimeError("Could not read display brightness (external monitors may not support WMI brightness).")
        return {"brightness_percent": max(0, min(100, int(raw)))}

    def set_brightness(self, level: int) -> dict[str, Any]:
        """Set Windows laptop display brightness directly (0-100%) without opening Settings."""
        if isinstance(level, bool) or not isinstance(level, int) or not (0 <= level <= 100):
            raise ValueError("level must be an integer between 0 and 100.")
        if sys.platform != "win32":
            raise OSError("Windows brightness control is only supported on Windows.")
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        cmd = (
            "$m = Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightnessMethods | Select-Object -First 1; "
            f"if (-not $m) {{ exit 2 }}; Invoke-CimMethod -InputObject $m -MethodName WmiSetBrightness -Arguments @{{Timeout=1; Brightness={int(level)}}} | Out-Null"
        )
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", cmd],
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=6,
            creationflags=creation_flags,
        )
        if res.returncode != 0:
            raise RuntimeError("Could not set display brightness (external monitors may not support WMI brightness).")
        return {"brightness_percent": level, "updated": True}
