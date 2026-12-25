import ctypes
from ctypes import wintypes
import sys
import time
from typing import Any, Protocol

from core.safety import redact_secrets
from tools.computer_tools import ensure_dpi_aware


SW_RESTORE = 9
SW_MINIMIZE = 6
SW_MAXIMIZE = 3
WM_CLOSE = 0x0010
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
MONITOR_DEFAULTTONEAREST = 0x00000002
DWMWA_CLOAKED = 14


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


from core.safety import is_sensitive_window_title as _canonical_is_sensitive


def is_sensitive_window_title(title: str) -> bool:
    return _canonical_is_sensitive(title) is not None


class WindowBackend(Protocol):
    """Abstraction over OS window enumeration and control for clean testing."""

    def list_windows(self) -> list[dict[str, Any]]: ...
    def focus_handle(self, handle: int) -> bool: ...
    def set_window_state(self, handle: int, action: str) -> bool: ...


class WindowsWindowBackend:
    """Win32 user32 + psutil implementation for listing and controlling desktop windows."""

    def list_windows(self) -> list[dict[str, Any]]:
        if sys.platform != "win32":
            return []

        import psutil

        ensure_dpi_aware()
        user32 = ctypes.windll.user32
        dwmapi = getattr(ctypes.windll, "dwmapi", None)
        fg_hwnd = int(user32.GetForegroundWindow() or 0)
        windows: list[dict[str, Any]] = []
        proc_cache: dict[int, str] = {}

        enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _is_cloaked(hwnd) -> bool:
            if dwmapi is None:
                return False
            try:
                cloaked = wintypes.DWORD(0)
                hr = dwmapi.DwmGetWindowAttribute(
                    hwnd,
                    DWMWA_CLOAKED,
                    ctypes.byref(cloaked),
                    ctypes.sizeof(cloaked),
                )
                return hr == 0 and bool(cloaked.value)
            except Exception:
                return False

        def _callback(hwnd, _lparam):
            if not user32.IsWindowVisible(hwnd) or _is_cloaked(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value.strip()
            if not title or title in {"Program Manager", "Windows Input Experience"}:
                return True

            rect = wintypes.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            width = rect.right - rect.left
            height = rect.bottom - rect.top
            if width <= 0 or height <= 0:
                return True

            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            pid_int = int(pid.value)
            if pid_int in proc_cache:
                proc_name = proc_cache[pid_int]
            else:
                try:
                    proc_name = psutil.Process(pid_int).name()
                except Exception:
                    proc_name = ""
                proc_cache[pid_int] = proc_name

            sensitive = is_sensitive_window_title(title)
            windows.append({
                "handle": int(hwnd),
                "title": "[SENSITIVE_WINDOW]" if sensitive else redact_secrets(title),
                "raw_title": title,
                "process_name": proc_name,
                "pid": pid_int,
                "bounds": {
                    "left": int(rect.left),
                    "top": int(rect.top),
                    "width": int(width),
                    "height": int(height),
                },
                "is_minimized": bool(user32.IsIconic(hwnd)),
                "is_active": int(hwnd) == fg_hwnd,
                "is_sensitive": sensitive,
            })
            return True

        user32.EnumWindows(enum_proc(_callback), 0)
        return windows

    def focus_handle(self, handle: int) -> bool:
        if sys.platform != "win32":
            return False
        ensure_dpi_aware()
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        hwnd = wintypes.HWND(int(handle))
        if not user32.IsWindow(hwnd):
            return False
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)

        fg_hwnd = user32.GetForegroundWindow()
        cur_tid = kernel32.GetCurrentThreadId()
        fg_tid = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
        attached = False
        try:
            if fg_tid and fg_tid != cur_tid:
                attached = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
            user32.BringWindowToTop(hwnd)
            ok = bool(user32.SetForegroundWindow(hwnd))
            if not ok:
                # Alt key nudge overcomes Windows foreground lock safely
                user32.keybd_event(0x12, 0, 0, 0)
                user32.keybd_event(0x12, 0, 0x0002, 0)
                ok = bool(user32.SetForegroundWindow(hwnd))
            return ok
        finally:
            if attached:
                user32.AttachThreadInput(cur_tid, fg_tid, False)

    def set_window_state(self, handle: int, action: str) -> bool:
        if sys.platform != "win32":
            return False
        user32 = ctypes.windll.user32
        hwnd = wintypes.HWND(int(handle))
        if not user32.IsWindow(hwnd):
            return False
        if action == "minimize":
            user32.ShowWindow(hwnd, SW_MINIMIZE)
            return bool(user32.IsIconic(hwnd))
        if action == "maximize":
            user32.ShowWindow(hwnd, SW_MAXIMIZE)
            return bool(user32.IsZoomed(hwnd))
        if action == "restore":
            user32.ShowWindow(hwnd, SW_RESTORE)
            return bool(not user32.IsIconic(hwnd) and not user32.IsZoomed(hwnd))
        if action == "close":
            return bool(user32.PostMessageW(hwnd, WM_CLOSE, 0, 0))
        raise ValueError(f"Unsupported window action '{action}'.")

    def get_work_area(self, handle: int | None = None) -> dict[str, int]:
        """Return taskbar-safe monitor work area bounds."""
        if sys.platform != "win32":
            return {"left": 0, "top": 0, "width": 1920, "height": 1080}
        ensure_dpi_aware()
        user32 = ctypes.windll.user32
        hwnd = wintypes.HWND(int(handle)) if handle else user32.GetForegroundWindow()
        try:
            monitor = user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
            if monitor:
                info = _MONITORINFO()
                info.cbSize = ctypes.sizeof(_MONITORINFO)
                if user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
                    work = info.rcWork
                    return {
                        "left": int(work.left),
                        "top": int(work.top),
                        "width": max(200, int(work.right - work.left)),
                        "height": max(200, int(work.bottom - work.top)),
                    }
        except Exception:
            pass
        return {
            "left": 0,
            "top": 0,
            "width": int(user32.GetSystemMetrics(0)),
            "height": max(200, int(user32.GetSystemMetrics(1)) - 48),
        }

    def set_window_bounds(self, handle: int, left: int, top: int, width: int, height: int) -> bool:
        if sys.platform != "win32":
            return False
        ensure_dpi_aware()
        user32 = ctypes.windll.user32
        hwnd = wintypes.HWND(int(handle))
        if not user32.IsWindow(hwnd):
            return False
        if user32.IsIconic(hwnd) or user32.IsZoomed(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
        ok = bool(
            user32.SetWindowPos(
                hwnd,
                0,
                int(left),
                int(top),
                max(200, int(width)),
                max(200, int(height)),
                SWP_NOZORDER | SWP_NOACTIVATE,
            )
        )
        return ok


class WindowToolkit:
    """List, focus, wait for, and control desktop application windows safely."""

    def __init__(self, backend: WindowBackend | None = None):
        self.backend = backend or WindowsWindowBackend()

    def _find_matching_window(self, query: str, windows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        clean = (query or "").strip().lower()
        if not clean:
            raise ValueError("window title or app query cannot be empty.")

        candidates = self.backend.list_windows() if windows is None else windows
        # Exact title/process match first, then substring match
        for win in candidates:
            raw_title = str(win.get("raw_title") or win.get("title") or "").lower()
            proc = str(win.get("process_name") or "").lower()
            if clean == raw_title or clean == proc or clean == proc.removesuffix(".exe"):
                return win

        for win in candidates:
            raw_title = str(win.get("raw_title") or win.get("title") or "").lower()
            proc = str(win.get("process_name") or "").lower()
            if clean in raw_title or clean in proc:
                return win

        raise LookupError(f"No open window matching '{query}' was found.")

    def list_open_windows(self) -> list[dict[str, Any]]:
        """Return sanitized list of visible desktop windows."""
        out = []
        for win in self.backend.list_windows():
            out.append({
                "handle": win["handle"],
                "title": win["title"],
                "process_name": win.get("process_name", ""),
                "pid": win.get("pid", 0),
                "bounds": win.get("bounds", {}),
                "is_minimized": bool(win.get("is_minimized", False)),
                "is_active": bool(win.get("is_active", False)),
                "is_sensitive": bool(win.get("is_sensitive", False)),
            })
        return out

    def _resolve_non_sensitive(self, title_query: str, windows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        win = self._find_matching_window(title_query, windows=windows)
        if win.get("is_sensitive") or is_sensitive_window_title(str(win.get("raw_title", ""))):
            raise PermissionError(
                f"Cannot automate or focus sensitive window '{win.get('title', 'protected')}'."
            )
        return win

    def focus_window(self, title_query: str) -> dict[str, Any]:
        win = self._resolve_non_sensitive(title_query)
        ok = self.backend.focus_handle(int(win["handle"]))
        return {
            "focused": bool(ok),
            "title": win["title"],
            "process_name": win.get("process_name", ""),
            "handle": win["handle"],
        }

    def window_action(self, title_query: str, action: str) -> dict[str, Any]:
        clean_action = (action or "").strip().lower()
        if clean_action not in {"minimize", "maximize", "restore", "close"}:
            raise ValueError("action must be minimize, maximize, restore, or close.")
        win = self._resolve_non_sensitive(title_query)
        ok = self.backend.set_window_state(int(win["handle"]), clean_action)
        return {
            "executed": bool(ok),
            "action": clean_action,
            "title": win["title"],
            "handle": win["handle"],
        }

    @staticmethod
    def _compute_zone_bounds(work: dict[str, int], zone: str) -> tuple[int, int, int, int]:
        wl = int(work.get("left", 0))
        wt = int(work.get("top", 0))
        ww = max(400, int(work.get("width", 1920)))
        wh = max(300, int(work.get("height", 1040)))
        hw = ww // 2
        hh = wh // 2
        clean = (zone or "").strip().lower()
        zones = {
            "left": (wl, wt, hw, wh),
            "right": (wl + hw, wt, ww - hw, wh),
            "top": (wl, wt, ww, hh),
            "bottom": (wl, wt + hh, ww, wh - hh),
            "top_left": (wl, wt, hw, hh),
            "top_right": (wl + hw, wt, ww - hw, hh),
            "bottom_left": (wl, wt + hh, hw, wh - hh),
            "bottom_right": (wl + hw, wt + hh, ww - hw, wh - hh),
            "left_70": (wl, wt, int(ww * 0.7), wh),
            "right_30": (wl + int(ww * 0.7), wt, ww - int(ww * 0.7), wh),
            "center": (wl + int(ww * 0.1), wt + int(wh * 0.08), int(ww * 0.8), int(wh * 0.84)),
        }
        if clean not in zones:
            raise ValueError(f"Unsupported snap zone '{zone}'. Choose from: {sorted(zones)}")
        return zones[clean]

    def snap_window(
        self,
        title_query: str,
        zone: str = "left",
        _windows: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Snap a window cleanly to a monitor work-area zone (left, right, 2x2 quadrants, etc.)."""
        win = self._resolve_non_sensitive(title_query, windows=_windows)
        handle = int(win["handle"])
        get_work = getattr(self.backend, "get_work_area", None)
        set_bounds = getattr(self.backend, "set_window_bounds", None)
        work = get_work(handle) if callable(get_work) else {"left": 0, "top": 0, "width": 1920, "height": 1040}
        left, top, width, height = self._compute_zone_bounds(work, zone)
        if callable(set_bounds):
            ok = bool(set_bounds(handle, left, top, width, height))
        else:
            ok = bool(self.backend.focus_handle(handle))
        return {
            "snapped": ok,
            "zone": zone.strip().lower(),
            "title": win["title"],
            "handle": handle,
            "bounds": {"left": left, "top": top, "width": width, "height": height},
        }

    def tile_windows(
        self,
        window_queries: list[str],
        layout: str = "split_50_50",
    ) -> dict[str, Any]:
        """Tile 2 to 4 windows cleanly across the active monitor without overlapping the taskbar."""
        if not isinstance(window_queries, list) or not (2 <= len(window_queries) <= 4):
            raise ValueError("window_queries must list between 2 and 4 window names.")
        clean_layout = (layout or "split_50_50").strip().lower()
        layout_zones = {
            "split_50_50": ["left", "right"],
            "left_70_right_30": ["left_70", "right_30"],
            "stack_vertical": ["top", "bottom"],
            "grid_2x2": ["top_left", "top_right", "bottom_left", "bottom_right"],
        }
        if clean_layout not in layout_zones:
            raise ValueError(f"Unsupported layout '{layout}'. Allowed: {sorted(layout_zones)}")
        zones = layout_zones[clean_layout]
        snapshot = self.backend.list_windows()
        placed: list[dict[str, Any]] = []
        for idx, query in enumerate(window_queries[: len(zones)]):
            snapped = self.snap_window(query, zone=zones[idx], _windows=snapshot)
            self.backend.focus_handle(int(snapped["handle"]))
            placed.append(snapped)
        return {
            "tiled": True,
            "layout": clean_layout,
            "count": len(placed),
            "windows": placed,
        }

    def wait_for_window(
        self,
        title_query: str,
        timeout_seconds: float = 8.0,
        poll_interval: float = 0.3,
    ) -> dict[str, Any]:
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)) or not (0.2 <= float(timeout_seconds) <= 30.0):
            raise ValueError("timeout_seconds must be between 0.2 and 30.0.")
        deadline = time.monotonic() + float(timeout_seconds)
        while True:
            try:
                win = self._find_matching_window(title_query)
                if win.get("is_sensitive") or is_sensitive_window_title(str(win.get("raw_title", ""))):
                    raise PermissionError("Matched window is privacy-protected.")
                return {
                    "found": True,
                    "title": win["title"],
                    "process_name": win.get("process_name", ""),
                    "handle": win["handle"],
                }
            except LookupError:
                if time.monotonic() >= deadline:
                    return {"found": False, "title_query": title_query}
                time.sleep(poll_interval)
