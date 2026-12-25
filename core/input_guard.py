"""User-always-wins physical input takeover watcher and global double-Escape panic stop.

Uses Win32 low-level mouse/keyboard hooks (`WH_MOUSE_LL`, `WH_KEYBOARD_LL`) and ignores
synthetic injected input (`LLMHF_INJECTED` / `LLKHF_INJECTED`) emitted by Brady itself.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import math
import sys
import threading
import time
from typing import Callable


WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14
WM_QUIT = 0x0012
WM_KEYDOWN = 0x0100
WM_SYSKEYDOWN = 0x0104
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_RBUTTONDOWN = 0x0204
WM_MBUTTONDOWN = 0x0207
VK_ESCAPE = 0x1B

LLMHF_INJECTED = 0x00000001
LLMHF_LOWER_IL_INJECTED = 0x00000002
LLKHF_INJECTED = 0x00000010
LLKHF_LOWER_IL_INJECTED = 0x00000020


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("pt", _POINT),
        ("mouseData", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class PhysicalInputGuard:
    """Monitors physical user input so the user always beats automated input in <50ms."""

    def __init__(
        self,
        on_takeover: Callable[[str], None] | None = None,
        on_panic: Callable[[str], None] | None = None,
        *,
        move_deadzone_px: int = 35,
        move_window_seconds: float = 0.25,
        double_esc_window_seconds: float = 0.45,
        clock: Callable[[], float] | None = None,
    ):
        self.on_takeover = on_takeover
        self.on_panic = on_panic
        self.move_deadzone_px = max(8, int(move_deadzone_px))
        self.move_window_seconds = max(0.05, float(move_window_seconds))
        self.double_esc_window_seconds = max(0.15, float(double_esc_window_seconds))
        self._clock = clock or time.monotonic

        self._lock = threading.Lock()
        self._agent_acting = False
        self._last_esc_at = 0.0
        self._anchor_pos: tuple[int, int] | None = None
        self._anchor_at = 0.0
        self._last_takeover_at = 0.0
        self._takeover_cooldown_s = 0.35

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._mouse_hook = None
        self._kbd_hook = None
        self._mouse_proc_ref = None
        self._kbd_proc_ref = None

    @property
    def is_running(self) -> bool:
        return bool(self._thread is not None and self._thread.is_alive())

    @property
    def agent_acting(self) -> bool:
        with self._lock:
            return self._agent_acting

    def set_agent_acting(self, active: bool) -> None:
        with self._lock:
            self._agent_acting = bool(active)
            if active:
                self._anchor_pos = None
                self._anchor_at = 0.0

    def handle_mouse_event(self, msg: int, x: int, y: int, flags: int) -> str | None:
        """Pure event evaluator (unit-testable): returns 'takeover' or None."""
        if flags & (LLMHF_INJECTED | LLMHF_LOWER_IL_INJECTED):
            return None
        now = self._clock()
        trigger_reason: str | None = None
        with self._lock:
            if not self._agent_acting:
                return None
            if (now - self._last_takeover_at) < self._takeover_cooldown_s:
                return None
            if msg in (WM_LBUTTONDOWN, WM_RBUTTONDOWN, WM_MBUTTONDOWN):
                trigger_reason = "Paused — you clicked the mouse, so you have control."
            elif msg == WM_MOUSEMOVE:
                if self._anchor_pos is None or (now - self._anchor_at) > self.move_window_seconds:
                    self._anchor_pos = (int(x), int(y))
                    self._anchor_at = now
                else:
                    dist = math.hypot(int(x) - self._anchor_pos[0], int(y) - self._anchor_pos[1])
                    if dist >= self.move_deadzone_px:
                        trigger_reason = "Paused — you moved the mouse, so you have control."
            if trigger_reason is not None:
                self._agent_acting = False
                self._anchor_pos = None
                self._last_takeover_at = now
        if trigger_reason and self.on_takeover is not None:
            threading.Thread(target=self._safe_call, args=(self.on_takeover, trigger_reason), daemon=True).start()
            return "takeover"
        return None

    def handle_key_event(self, msg: int, vk_code: int, flags: int) -> str | None:
        """Pure event evaluator (unit-testable): returns 'panic', 'takeover', or None."""
        if flags & (LLKHF_INJECTED | LLKHF_LOWER_IL_INJECTED):
            return None
        if msg not in (WM_KEYDOWN, WM_SYSKEYDOWN):
            return None
        now = self._clock()
        panic_reason: str | None = None
        takeover_reason: str | None = None

        with self._lock:
            if vk_code == VK_ESCAPE:
                if (now - self._last_esc_at) <= self.double_esc_window_seconds:
                    self._last_esc_at = 0.0
                    self._agent_acting = False
                    self._anchor_pos = None
                    panic_reason = "Stopped immediately (double Esc pressed)."
                else:
                    self._last_esc_at = now
                    return None
            elif self._agent_acting and (now - self._last_takeover_at) >= self._takeover_cooldown_s:
                self._agent_acting = False
                self._anchor_pos = None
                self._last_takeover_at = now
                takeover_reason = "Paused — you pressed a key, so you have control."

        if panic_reason and self.on_panic is not None:
            threading.Thread(target=self._safe_call, args=(self.on_panic, panic_reason), daemon=True).start()
            return "panic"
        if takeover_reason and self.on_takeover is not None:
            threading.Thread(target=self._safe_call, args=(self.on_takeover, takeover_reason), daemon=True).start()
            return "takeover"
        return None

    @staticmethod
    def _safe_call(fn: Callable[[str], None], reason: str) -> None:
        try:
            fn(reason)
        except Exception:
            pass

    def start(self) -> bool:
        if sys.platform != "win32":
            return False
        if self.is_running:
            return True
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_hooks, daemon=True, name="brady-input-guard")
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop_event.set()
        self.set_agent_acting(False)
        if sys.platform == "win32" and self._thread_id:
            try:
                ctypes.windll.user32.PostThreadMessageW(int(self._thread_id), WM_QUIT, 0, 0)
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._thread = None
        self._thread_id = None

    def _run_hooks(self) -> None:
        from core.win32_types import get_win32_libs

        user32, kernel32, _gdi32 = get_win32_libs()
        self._thread_id = int(kernel32.GetCurrentThreadId())

        HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

        def _mouse_proc(n_code: int, w_param: int, l_param: int) -> int:
            if n_code >= 0 and l_param:
                info = ctypes.cast(l_param, ctypes.POINTER(_MSLLHOOKSTRUCT)).contents
                self.handle_mouse_event(int(w_param), int(info.pt.x), int(info.pt.y), int(info.flags))
            return int(user32.CallNextHookEx(self._mouse_hook, n_code, w_param, l_param))

        def _kbd_proc(n_code: int, w_param: int, l_param: int) -> int:
            if n_code >= 0 and l_param:
                info = ctypes.cast(l_param, ctypes.POINTER(_KBDLLHOOKSTRUCT)).contents
                self.handle_key_event(int(w_param), int(info.vkCode), int(info.flags))
            return int(user32.CallNextHookEx(self._kbd_hook, n_code, w_param, l_param))

        self._mouse_proc_ref = HOOKPROC(_mouse_proc)
        self._kbd_proc_ref = HOOKPROC(_kbd_proc)
        hmod = kernel32.GetModuleHandleW(None)
        self._mouse_hook = user32.SetWindowsHookExW(WH_MOUSE_LL, ctypes.cast(self._mouse_proc_ref, ctypes.c_void_p), hmod, 0)
        self._kbd_hook = user32.SetWindowsHookExW(WH_KEYBOARD_LL, ctypes.cast(self._kbd_proc_ref, ctypes.c_void_p), hmod, 0)

        msg = wintypes.MSG()
        try:
            while not self._stop_event.is_set():
                ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    break
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            if self._mouse_hook:
                user32.UnhookWindowsHookEx(self._mouse_hook)
                self._mouse_hook = None
            if self._kbd_hook:
                user32.UnhookWindowsHookEx(self._kbd_hook)
                self._kbd_hook = None
            self._mouse_proc_ref = None
            self._kbd_proc_ref = None
