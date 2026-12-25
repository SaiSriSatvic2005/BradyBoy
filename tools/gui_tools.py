import ctypes
import sys
import time
from typing import Any, Callable, Protocol

from core.safety import ApprovalRequiredError, is_sensitive_window_title, is_tool_approved, redact_secrets
from tools.computer_tools import (
    ensure_dpi_aware,
    get_active_window_title,
)


ALLOWED_HOTKEYS = {
    "ctrl", "alt", "shift", "win",
    "enter", "tab", "esc", "escape", "space", "backspace", "delete",
    "up", "down", "left", "right", "home", "end", "pageup", "pagedown",
    "volumeup", "volumedown", "volumemute", "playpause", "nexttrack", "prevtrack",
    *[chr(c) for c in range(ord("a"), ord("z") + 1)],
    *[str(d) for d in range(10)],
    *[f"f{i}" for i in range(1, 13)],
}

FORBIDDEN_HOTKEY_COMBOS = {
    frozenset({"ctrl", "alt", "delete"}),
    frozenset({"ctrl", "alt", "del"}),
}

REQUIRE_APPROVAL_HOTKEY_COMBOS = {
    frozenset({"win", "r"}),
    frozenset({"win", "l"}),
    frozenset({"alt", "f4"}),
    frozenset({"ctrl", "shift", "esc"}),
    frozenset({"ctrl", "shift", "escape"}),
}


def _clipboard_sequence_number() -> int:
    if sys.platform != "win32":
        return 0
    try:
        return int(ctypes.windll.user32.GetClipboardSequenceNumber())
    except Exception:
        return 0


def _wait_clipboard_change(prev_seq: int, timeout_s: float = 0.25) -> bool:
    if sys.platform != "win32" or prev_seq == 0:
        time.sleep(0.06)
        return True
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if _clipboard_sequence_number() != prev_seq:
            return True
        time.sleep(0.015)
    return False


def _send_unicode_text_win32(text: str, interval: float = 0.0) -> None:
    """Type Unicode text via Win32 SendInput (KEYEVENTF_UNICODE) — layout-independent & sets LLKHF_INJECTED."""
    user32 = ctypes.windll.user32
    INPUT_KEYBOARD = 1
    KEYEVENTF_KEYUP = 0x0002
    KEYEVENTF_UNICODE = 0x0004
    ULONG_PTR = ctypes.c_size_t

    class _MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", ctypes.c_long),
            ("dy", ctypes.c_long),
            ("mouseData", ctypes.c_ulong),
            ("dwFlags", ctypes.c_ulong),
            ("time", ctypes.c_ulong),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class _KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", ctypes.c_ushort),
            ("wScan", ctypes.c_ushort),
            ("dwFlags", ctypes.c_ulong),
            ("time", ctypes.c_ulong),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class _INPUT_UNION(ctypes.Union):
        _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT)]

    class _INPUT(ctypes.Structure):
        _fields_ = [("type", ctypes.c_ulong), ("union", _INPUT_UNION)]

    def _emit_vk(vk_code: int) -> None:
        arr = (_INPUT * 2)()
        arr[0].type = INPUT_KEYBOARD
        arr[0].union.ki = _KEYBDINPUT(vk_code, 0, 0, 0, 0)
        arr[1].type = INPUT_KEYBOARD
        arr[1].union.ki = _KEYBDINPUT(vk_code, 0, KEYEVENTF_KEYUP, 0, 0)
        user32.SendInput(2, ctypes.byref(arr), ctypes.sizeof(_INPUT))

    def _emit_unit(code_unit: int) -> None:
        arr = (_INPUT * 2)()
        arr[0].type = INPUT_KEYBOARD
        arr[0].union.ki = _KEYBDINPUT(0, code_unit, KEYEVENTF_UNICODE, 0, 0)
        arr[1].type = INPUT_KEYBOARD
        arr[1].union.ki = _KEYBDINPUT(0, code_unit, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, 0, 0)
        user32.SendInput(2, ctypes.byref(arr), ctypes.sizeof(_INPUT))

    for ch in text:
        if ch == "\r":
            continue
        if ch == "\n":
            _emit_vk(0x0D)
        elif ch == "\t":
            _emit_vk(0x09)
        else:
            raw = ch.encode("utf-16-le")
            for idx in range(0, len(raw), 2):
                unit = raw[idx] | (raw[idx + 1] << 8)
                _emit_unit(unit)
        if interval > 0:
            time.sleep(interval)

_VK_MAP: dict[str, int] = {
    "ctrl": 0x11,
    "alt": 0x12,
    "shift": 0x10,
    "win": 0x5B,
    "enter": 0x0D,
    "tab": 0x09,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "backspace": 0x08,
    "delete": 0x2E,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pagedown": 0x22,
    "volumeup": 0xAF,
    "volumedown": 0xAE,
    "volumemute": 0xAD,
    "playpause": 0xB3,
    "nexttrack": 0xB0,
    "prevtrack": 0xB1,
    **{chr(c): c - 32 for c in range(ord("a"), ord("z") + 1)},
    **{str(d): ord(str(d)) for d in range(10)},
    **{f"f{i}": 0x6F + i for i in range(1, 13)},
}


def _pick_scroll_target_point(
    x: int | None,
    y: int | None,
    cur_pos: tuple[int, int] | None,
    fg_rect: tuple[int, int, int, int] | None,
) -> tuple[int, int] | None:
    """Resolve physical (x, y) to scroll: explicit point, current cursor if inside active window, or window center."""
    if x is not None and y is not None:
        return int(x), int(y)
    if fg_rect is None:
        return cur_pos
    left, top, right, bottom = fg_rect
    w = right - left
    h = bottom - top
    if w < 40 or h < 40:
        return cur_pos
    # Avoid scrolling tab bar / titlebar / outside window (e.g. taskbar or another monitor)
    content_top = top + min(120, int(h * 0.16))
    if cur_pos is not None:
        cx, cy = cur_pos
        if (left + 8) <= cx <= (right - 8) and content_top <= cy <= (bottom - 8):
            return cur_pos
    return left + w // 2, top + max(min(140, int(h * 0.22)), int(h * 0.55))


def _build_scroll_wheel_deltas(clicks: int, wheel_delta: int = 120) -> list[int]:
    """Expand notch count into discrete signed WHEEL_DELTA (120) steps so browsers/Electron never drop scrolls."""
    n = int(clicks)
    if n == 0:
        return []
    step = wheel_delta if n > 0 else -wheel_delta
    return [step] * min(abs(n), 25)


def _send_wheel_scroll_win32(clicks: int, x: int | None = None, y: int | None = None) -> int:
    """Emit reliable DPI-aware Win32 SendInput WHEEL_DELTA (120/notch) events into the active window."""
    ensure_dpi_aware()
    user32 = ctypes.windll.user32
    MOUSEEVENTF_WHEEL = 0x0800
    INPUT_MOUSE = 0
    ULONG_PTR = ctypes.c_size_t

    class _POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    class _RECT(ctypes.Structure):
        _fields_ = [
            ("left", ctypes.c_long),
            ("top", ctypes.c_long),
            ("right", ctypes.c_long),
            ("bottom", ctypes.c_long),
        ]

    class _MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", ctypes.c_long),
            ("dy", ctypes.c_long),
            ("mouseData", ctypes.c_ulong),
            ("dwFlags", ctypes.c_ulong),
            ("time", ctypes.c_ulong),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class _KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", ctypes.c_ushort),
            ("wScan", ctypes.c_ushort),
            ("dwFlags", ctypes.c_ulong),
            ("time", ctypes.c_ulong),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class _INPUT_UNION(ctypes.Union):
        _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT)]

    class _INPUT(ctypes.Structure):
        _fields_ = [("type", ctypes.c_ulong), ("union", _INPUT_UNION)]

    cur_pos: tuple[int, int] | None = None
    pt = _POINT()
    if user32.GetCursorPos(ctypes.byref(pt)):
        cur_pos = (int(pt.x), int(pt.y))

    fg_rect: tuple[int, int, int, int] | None = None
    hwnd = user32.GetForegroundWindow()
    if hwnd:
        rect = _RECT()
        if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            fg_rect = (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))

    target = _pick_scroll_target_point(x, y, cur_pos, fg_rect)
    if target is not None and target != cur_pos:
        user32.SetCursorPos(int(target[0]), int(target[1]))
        time.sleep(0.015)

    deltas = _build_scroll_wheel_deltas(clicks)
    for idx, delta in enumerate(deltas):
        inp = _INPUT()
        inp.type = INPUT_MOUSE
        inp.union.mi = _MOUSEINPUT(0, 0, ctypes.c_ulong(delta & 0xFFFFFFFF).value, MOUSEEVENTF_WHEEL, 0, 0)
        user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))
        if idx + 1 < len(deltas):
            time.sleep(0.012)
    return len(deltas)


def is_mouse_buttons_swapped() -> bool:
    """Return True when Windows has primary/secondary mouse buttons swapped (SM_SWAPBUTTON)."""
    if sys.platform != "win32":
        return False
    try:
        return bool(ctypes.windll.user32.GetSystemMetrics(23))
    except Exception:
        return False


def normalize_click_button(button: str | None) -> str:
    """Normalize click intent to one of 'tap', 'left', 'right', or 'double'."""
    raw = "tap" if button is None else str(button).strip().lower()
    if raw in {"", "tap", "primary", "single", "single_tap", "single-tap", "single_finger_tap"}:
        return "tap"
    if raw == "left":
        return "left"
    if raw in {"right", "secondary", "context", "context_menu", "two_finger_tap", "two-finger-tap"}:
        return "right"
    if raw in {"double", "double_tap", "double-tap", "double_click", "double-click"}:
        return "double"
    raise ValueError("button must be 'tap', 'left', 'right', or 'double'.")


def resolve_physical_mouse_button(logical_button: str, swapped: bool | None = None) -> str:
    """
    Map logical click intent to physical Win32 mouse button respecting SM_SWAPBUTTON.
    - 'tap', 'left', 'double' ALWAYS trigger a logical primary click (single-finger tap,
      never opening a context menu even when SwapMouseButtons is enabled).
    - 'right' ALWAYS triggers a logical secondary click (context menu / two-finger tap).
    """
    clean = normalize_click_button(logical_button)
    if swapped is None:
        swapped = is_mouse_buttons_swapped()
    if clean == "right":
        return "left" if swapped else "right"
    return "right" if swapped else "left"


class GuiBackend(Protocol):
    """Abstraction over mouse/keyboard OS drivers (pyautogui, Win32 ctypes, or test mock)."""

    def screen_size(self) -> tuple[int, int]: ...
    def click(self, x: int, y: int, button: str) -> None: ...
    def write(self, text: str, interval: float = 0.0) -> None: ...
    def hotkey(self, keys: list[str]) -> None: ...


class WindowsGuiBackend:
    """Uses optional pyautogui when installed, falling back cleanly to Windows user32 ctypes."""

    def screen_size(self) -> tuple[int, int]:
        ensure_dpi_aware()
        try:
            import pyautogui
            w, h = pyautogui.size()
            return int(w), int(h)
        except ImportError:
            pass
        if sys.platform != "win32":
            raise OSError("Windows GUI backend requires Windows or pyautogui.")
        user32 = ctypes.windll.user32
        return int(user32.GetSystemMetrics(0)), int(user32.GetSystemMetrics(1))

    def click(self, x: int, y: int, button: str = "tap") -> None:
        ensure_dpi_aware()
        clean_button = normalize_click_button(button)
        physical_button = resolve_physical_mouse_button(clean_button)
        clicks = 2 if clean_button == "double" else 1

        if sys.platform == "win32":
            user32 = ctypes.windll.user32
            tx, ty = int(x), int(y)
            user32.SetCursorPos(tx, ty)
            time.sleep(0.015)

            class _POINT(ctypes.Structure):
                _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

            pt = _POINT()
            if user32.GetCursorPos(ctypes.byref(pt)):
                if abs(pt.x - tx) > 2 or abs(pt.y - ty) > 2:
                    user32.SetCursorPos(tx, ty)
                    time.sleep(0.015)

            down_flag, up_flag = (0x0008, 0x0010) if physical_button == "right" else (0x0002, 0x0004)
            for idx in range(clicks):
                user32.mouse_event(down_flag, 0, 0, 0, 0)
                time.sleep(0.02)
                user32.mouse_event(up_flag, 0, 0, 0, 0)
                if idx + 1 < clicks:
                    time.sleep(0.06)
            return

        try:
            import pyautogui
            if clean_button == "double":
                pyautogui.doubleClick(x=x, y=y, interval=0.06, button=physical_button)
            else:
                pyautogui.click(x=x, y=y, clicks=1, button=physical_button)
            return
        except ImportError:
            pass
        raise OSError("Windows GUI click requires Windows or pyautogui.")

    def write(self, text: str, interval: float = 0.0) -> None:
        if sys.platform == "win32":
            _send_unicode_text_win32(text, interval=interval)
            return

        try:
            import pyautogui
            pyautogui.write(text, interval=interval)
            return
        except ImportError:
            pass
        raise OSError("Windows GUI typing requires Windows or pyautogui.")

    def hotkey(self, keys: list[str]) -> None:
        try:
            import pyautogui
            pyautogui.hotkey(*keys)
            return
        except ImportError:
            pass

        if sys.platform != "win32":
            raise OSError("Windows GUI hotkey requires Windows or pyautogui.")
        user32 = ctypes.windll.user32
        vks = [_VK_MAP[k] for k in keys]
        for vk in vks:
            user32.keybd_event(vk, 0, 0, 0)
        for vk in reversed(vks):
            user32.keybd_event(vk, 0, 0x0002, 0)

    def scroll(self, clicks: int, x: int | None = None, y: int | None = None) -> None:
        # Never delegate Windows scrolling to pyautogui.scroll(): pyautogui 0.9.54 passes
        # raw `clicks` as dwData instead of `clicks * WHEEL_DELTA (120)`, causing ~4% notch no-ops!
        if sys.platform == "win32":
            _send_wheel_scroll_win32(int(clicks), x=x, y=y)
            return

        try:
            import pyautogui
            if x is not None and y is not None:
                pyautogui.scroll(int(clicks), x=int(x), y=int(y))
            else:
                pyautogui.scroll(int(clicks))
            return
        except ImportError:
            pass
        raise OSError("Windows GUI scroll requires Windows or pyautogui.")

    def drag(
        self,
        start_x: int,
        start_y: int,
        end_x: int,
        end_y: int,
        duration: float = 0.25,
        interrupt_check: Callable[[], bool] | None = None,
    ) -> None:
        ensure_dpi_aware()
        physical_button = resolve_physical_mouse_button("tap")
        if interrupt_check is not None and interrupt_check():
            return
        if sys.platform == "win32":
            user32 = ctypes.windll.user32
            sx, sy = int(start_x), int(start_y)
            ex, ey = int(end_x), int(end_y)
            down_flag, up_flag = (0x0008, 0x0010) if physical_button == "right" else (0x0002, 0x0004)
            user32.SetCursorPos(sx, sy)
            time.sleep(0.02)
            if interrupt_check is not None and interrupt_check():
                return
            user32.mouse_event(down_flag, 0, 0, 0, 0)
            try:
                steps = 6
                step_delay = max(0.01, float(duration) / steps)
                for i in range(1, steps + 1):
                    if interrupt_check is not None and interrupt_check():
                        break
                    nx = int(round(sx + (ex - sx) * (i / steps)))
                    ny = int(round(sy + (ey - sy) * (i / steps)))
                    user32.SetCursorPos(nx, ny)
                    time.sleep(step_delay)
            finally:
                user32.mouse_event(up_flag, 0, 0, 0, 0)
            return

        try:
            import pyautogui
            pyautogui.moveTo(int(start_x), int(start_y))
            pyautogui.dragTo(int(end_x), int(end_y), duration=duration, button=physical_button)
            return
        except ImportError:
            pass
        raise OSError("Windows GUI drag requires Windows or pyautogui.")


MAX_CLIPBOARD_CHARS = 16000


def _default_clipboard_read() -> str:
    import pyperclip

    return str(pyperclip.paste() or "")


def _default_clipboard_write(text: str) -> None:
    import pyperclip

    pyperclip.copy(text)


def _virtual_screen_bounds() -> tuple[int, int, int, int]:
    """Return (left, top, width, height) covering all connected monitors including negative coords."""
    if sys.platform == "win32":
        ensure_dpi_aware()
        user32 = ctypes.windll.user32
        vx = int(user32.GetSystemMetrics(76))  # SM_XVIRTUALSCREEN
        vy = int(user32.GetSystemMetrics(77))  # SM_YVIRTUALSCREEN
        vw = int(user32.GetSystemMetrics(78))  # SM_CXVIRTUALSCREEN
        vh = int(user32.GetSystemMetrics(79))  # SM_CYVIRTUALSCREEN
        if vw > 0 and vh > 0:
            return vx, vy, vw, vh
    return 0, 0, 0, 0


def _clipboard_has_text() -> bool:
    if sys.platform != "win32":
        return True
    try:
        return bool(ctypes.windll.user32.IsClipboardFormatAvailable(13))  # CF_UNICODETEXT
    except Exception:
        return True


def _build_hdrop_bytes(paths: list[str]) -> bytes:
    """Build a Win32 DROPFILES (CF_HDROP) payload for pasting files via Ctrl+V into any app."""
    import struct

    # DROPFILES struct: pFiles(DWORD=20), pt.x(LONG), pt.y(LONG), fNC(BOOL), fWide(BOOL=1)
    header = struct.pack("<IiiII", 20, 0, 0, 0, 1)
    body = ("\0".join(paths) + "\0\0").encode("utf-16le")
    return header + body


class GuiToolkit:
    """Bounds-checked desktop mouse/keyboard automation with clipboard & active-window privacy guard."""

    def __init__(
        self,
        backend: GuiBackend | None = None,
        window_title_getter: Callable[[], str] | None = None,
        clipboard_reader: Callable[[], str] | None = None,
        clipboard_writer: Callable[[str], None] | None = None,
    ):
        self.backend = backend or WindowsGuiBackend()
        self.window_title_getter = window_title_getter or get_active_window_title
        self._clipboard_read = clipboard_reader or _default_clipboard_read
        self._clipboard_write = clipboard_writer or _default_clipboard_write
        self._interrupt_check: Callable[[], bool] | None = None

    def set_interrupt_check(self, check_fn: Callable[[], bool] | None) -> None:
        self._interrupt_check = check_fn

    def is_interrupted(self) -> bool:
        return bool(self._interrupt_check is not None and self._interrupt_check())

    def _ensure_non_sensitive_window(self) -> str:
        title = (self.window_title_getter() or "").strip()
        if is_sensitive_window_title(title):
            raise PermissionError(
                f"GUI automation blocked because active window appears sensitive ('{title}')."
            )
        return title

    def _check_screen_bounds(self, x: int, y: int) -> None:
        vx, vy, vw, vh = _virtual_screen_bounds()
        if vw > 0 and vh > 0 and self.backend.__class__ is WindowsGuiBackend:
            if x < vx or y < vy or x >= (vx + vw) or y >= (vy + vh):
                raise ValueError(
                    f"Coordinates ({x}, {y}) are outside virtual desktop bounds ({vx},{vy} {vw}x{vh})."
                )
            return
        width, height = self.backend.screen_size()
        if x < 0 or y < 0 or x >= width or y >= height:
            raise ValueError(
                f"Coordinates ({x}, {y}) are outside screen bounds ({width}x{height})."
            )

    def click_at(self, x: int, y: int, button: str = "tap") -> dict[str, Any]:
        if isinstance(x, bool) or not isinstance(x, int) or isinstance(y, bool) or not isinstance(y, int):
            raise ValueError("Coordinates x and y must be integers.")
        clean_button = normalize_click_button(button)

        window_title = self._ensure_non_sensitive_window()
        self._check_screen_bounds(x, y)

        self.backend.click(x, y, clean_button)
        return {
            "clicked": True,
            "x": x,
            "y": y,
            "button": clean_button,
            "is_primary_tap": clean_button != "right",
            "window": window_title,
        }

    def type_text(self, text: str) -> dict[str, Any]:
        if not isinstance(text, str) or not text:
            raise ValueError("text cannot be empty.")
        if len(text) > 2000:
            raise ValueError("text exceeds 2000 character safety cap.")
        window_title = self._ensure_non_sensitive_window()
        self.backend.write(text, interval=0.0)
        return {"typed": True, "chars": len(text), "window": window_title}

    def press_hotkey(self, keys: list[str]) -> dict[str, Any]:
        if not isinstance(keys, list) or not keys or len(keys) > 4:
            raise ValueError("keys must be a list of 1 to 4 key names.")
        cleaned: list[str] = []
        for raw in keys:
            if not isinstance(raw, str) or raw.strip().lower() not in ALLOWED_HOTKEYS:
                raise ValueError(f"Unsupported or unsafe key '{raw}'.")
            cleaned.append(raw.strip().lower())

        combo = frozenset(cleaned)
        if combo in FORBIDDEN_HOTKEY_COMBOS:
            raise PermissionError("Forbidden system hotkey combination.")
        if combo in REQUIRE_APPROVAL_HOTKEY_COMBOS and not is_tool_approved():
            label = "+".join(k.upper() for k in cleaned)
            raise ApprovalRequiredError(
                f"Pressing system shortcut '{label}' requires explicit user confirmation."
            )

        window_title = self._ensure_non_sensitive_window()
        self.backend.hotkey(cleaned)
        return {"pressed_hotkey": cleaned, "window": window_title}

    def scroll(self, clicks: int, x: int | None = None, y: int | None = None) -> dict[str, Any]:
        if isinstance(clicks, bool) or not isinstance(clicks, int) or not (-20 <= clicks <= 20):
            raise ValueError("clicks must be an integer between -20 and 20.")
        if (x is None) != (y is None):
            raise ValueError("Both x and y must be provided together, or neither.")
        window_title = self._ensure_non_sensitive_window()
        if x is not None and y is not None:
            if isinstance(x, bool) or not isinstance(x, int) or isinstance(y, bool) or not isinstance(y, int):
                raise ValueError("Coordinates x and y must be integers.")
            self._check_screen_bounds(x, y)
        scroll_fn = getattr(self.backend, "scroll", None)
        if scroll_fn is None:
            raise RuntimeError("Active GUI backend does not support scroll.")
        scroll_fn(clicks, x=x, y=y)
        return {"scrolled": True, "clicks": clicks, "x": x, "y": y, "window": window_title}

    def drag(self, start_x: int, start_y: int, end_x: int, end_y: int) -> dict[str, Any]:
        for val in (start_x, start_y, end_x, end_y):
            if isinstance(val, bool) or not isinstance(val, int):
                raise ValueError("All drag coordinates must be integers.")
        window_title = self._ensure_non_sensitive_window()
        for px, py in ((start_x, start_y), (end_x, end_y)):
            self._check_screen_bounds(px, py)
        drag_fn = getattr(self.backend, "drag", None)
        if drag_fn is None:
            raise RuntimeError("Active GUI backend does not support drag.")
        if self.is_interrupted():
            return {"dragged": False, "interrupted": True, "window": window_title}
        try:
            import inspect

            sig = inspect.signature(drag_fn)
            if "interrupt_check" in sig.parameters:
                drag_fn(start_x, start_y, end_x, end_y, interrupt_check=self._interrupt_check)
            else:
                drag_fn(start_x, start_y, end_x, end_y)
        except TypeError:
            drag_fn(start_x, start_y, end_x, end_y)
        if self.is_interrupted():
            return {"dragged": False, "interrupted": True, "window": window_title}
        return {
            "dragged": True,
            "start": [start_x, start_y],
            "end": [end_x, end_y],
            "window": window_title,
        }

    def read_clipboard(self, max_chars: int = MAX_CLIPBOARD_CHARS) -> dict[str, Any]:
        if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars <= 0:
            raise ValueError("max_chars must be a positive integer.")
        raw = redact_secrets(str(self._clipboard_read() or ""))
        cap = min(max_chars, MAX_CLIPBOARD_CHARS)
        return {
            "content": raw[:cap],
            "truncated": len(raw) > cap,
            "chars": len(raw),
        }

    def write_clipboard(self, text: str) -> dict[str, Any]:
        if not isinstance(text, str):
            raise ValueError("text must be a string.")
        if len(text) > MAX_CLIPBOARD_CHARS:
            raise ValueError(f"text exceeds {MAX_CLIPBOARD_CHARS} character clipboard cap.")
        self._clipboard_write(text)
        return {"copied": True, "chars": len(text)}

    def copy_image_to_clipboard(self, path: str, file_toolkit: Any | None = None) -> dict[str, Any]:
        """Copy an image file onto the Windows clipboard as CF_DIB so Ctrl+V pastes it into WhatsApp Web, Discord, Gmail, or Paint."""
        from io import BytesIO
        from pathlib import Path
        from PIL import Image

        if file_toolkit is not None:
            safe = file_toolkit.resolve_safe_path(path)
        else:
            safe = Path(path).resolve()
        if not safe.is_file():
            raise FileNotFoundError(f"Image file not found: '{safe}'.")
        if safe.suffix.lower() not in {".png", ".jpg", ".jpeg", ".bmp", ".webp"}:
            raise ValueError(f"Unsupported image file extension '{safe.suffix}'.")
        if sys.platform != "win32":
            raise OSError("Image clipboard copy is only supported on Windows.")
        import win32clipboard  # type: ignore[import-untyped]

        with Image.open(safe) as im:
            rgb = im.convert("RGB")
            buf = BytesIO()
            rgb.save(buf, "BMP")
            dib_bytes = buf.getvalue()[14:]
        win32clipboard.OpenClipboard()
        try:
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardData(win32clipboard.CF_DIB, dib_bytes)
        finally:
            win32clipboard.CloseClipboard()
        return {"copied": True, "format": "CF_DIB", "path": str(safe)}

    def copy_file_to_clipboard(self, path: str, file_toolkit: Any | None = None) -> dict[str, Any]:
        """Copy a file reference onto the Windows clipboard as CF_HDROP so Ctrl+V pastes/attaches it in any app or Explorer."""
        from pathlib import Path

        if file_toolkit is not None:
            safe = file_toolkit.resolve_safe_path(path)
        else:
            safe = Path(path).resolve()
        if not safe.exists():
            raise FileNotFoundError(f"File not found: '{safe}'.")
        if sys.platform != "win32":
            raise OSError("File clipboard copy is only supported on Windows.")
        import win32clipboard  # type: ignore[import-untyped]

        payload = _build_hdrop_bytes([str(safe)])
        win32clipboard.OpenClipboard()
        try:
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardData(win32clipboard.CF_HDROP, payload)
        finally:
            win32clipboard.CloseClipboard()
        return {"copied": True, "format": "CF_HDROP", "path": str(safe)}

    def select_file_in_dialog(
        self,
        file_path: str,
        file_toolkit: Any | None = None,
        timeout_seconds: float = 6.0,
    ) -> dict[str, Any]:
        """Locate an open Windows '#32770' Open/Attach File dialog, insert the validated file path, and confirm with Enter/Open."""
        from pathlib import Path

        if file_toolkit is not None:
            safe = file_toolkit.resolve_safe_path(file_path)
        else:
            safe = Path(file_path).resolve()
        if not safe.is_file():
            raise FileNotFoundError(f"File not found: '{safe}'.")
        if sys.platform != "win32":
            raise OSError("File dialog automation is only supported on Windows.")

        import win32con  # type: ignore[import-untyped]
        import win32gui  # type: ignore[import-untyped]

        deadline = time.monotonic() + max(0.5, min(20.0, float(timeout_seconds)))
        dialog_hwnd = 0
        while time.monotonic() < deadline:
            found: list[int] = []

            def _enum_top(hwnd, _):
                if win32gui.IsWindowVisible(hwnd) and win32gui.GetClassName(hwnd) == "#32770":
                    title = (win32gui.GetWindowText(hwnd) or "").lower()
                    if any(k in title for k in ("open", "select", "upload", "choose", "attach", "insert", "file")):
                        found.append(hwnd)
                return True

            win32gui.EnumWindows(_enum_top, None)
            if found:
                dialog_hwnd = found[0]
                break
            time.sleep(0.15)

        if not dialog_hwnd:
            raise LookupError("No Windows Open/Attach File dialog (#32770) is currently open.")

        try:
            win32gui.SetForegroundWindow(dialog_hwnd)
        except Exception:
            pass
        time.sleep(0.12)

        # Find filename Edit box inside ComboBoxEx32 -> ComboBox -> Edit (or direct Edit)
        edit_hwnd = 0

        def _enum_children(hwnd, _):
            nonlocal edit_hwnd
            if edit_hwnd:
                return True
            if win32gui.GetClassName(hwnd) == "Edit" and win32gui.IsWindowVisible(hwnd):
                parent = win32gui.GetParent(hwnd)
                p_cls = win32gui.GetClassName(parent) if parent else ""
                if p_cls in {"ComboBox", "ComboBoxEx32", "#32770"}:
                    edit_hwnd = hwnd
            return True

        win32gui.EnumChildWindows(dialog_hwnd, _enum_children, None)
        target_str = str(safe)
        if edit_hwnd:
            win32gui.SendMessage(edit_hwnd, win32con.WM_SETTEXT, 0, target_str)
            time.sleep(0.08)
            self.backend.hotkey(["enter"])
            return {"selected": True, "method": "wm_settext", "path": target_str}

        # Fallback: focus File name box via Alt+N, paste path, hit Enter
        backup = self._clipboard_read() if _clipboard_has_text() else None
        try:
            self._clipboard_write(target_str)
            self.backend.hotkey(["alt", "n"])
            time.sleep(0.08)
            self.backend.hotkey(["ctrl", "a"])
            time.sleep(0.05)
            self.backend.hotkey(["ctrl", "v"])
            time.sleep(0.08)
            self.backend.hotkey(["enter"])
            return {"selected": True, "method": "alt_n_paste", "path": target_str}
        finally:
            if backup is not None:
                try:
                    time.sleep(0.12)
                    self._clipboard_write(backup)
                except Exception:
                    pass

    def read_focused_editor(self) -> dict[str, Any]:
        """Copy text from the currently focused non-sensitive editor box safely while preserving text clipboard."""
        window_title = self._ensure_non_sensitive_window()
        has_text = _clipboard_has_text()
        backup = ""
        if has_text:
            try:
                backup = str(self._clipboard_read() or "")
            except Exception:
                backup = ""
        prev_seq = _clipboard_sequence_number()
        try:
            self.backend.hotkey(["ctrl", "a"])
            time.sleep(0.04)
            self.backend.hotkey(["ctrl", "c"])
            _wait_clipboard_change(prev_seq, timeout_s=0.25)
            captured = redact_secrets(str(self._clipboard_read() or ""))[:MAX_CLIPBOARD_CHARS]
            return {"window": window_title, "content": captured, "chars": len(captured)}
        finally:
            # Never overwrite non-text clipboard (images/files) with empty text!
            if has_text and backup:
                try:
                    self._clipboard_write(backup)
                except Exception:
                    pass

    def replace_focused_editor(self, new_text: str, restore_clipboard: bool = True) -> dict[str, Any]:
        """Replace text in the active draft editor via paste and park the cursor without clicking Send."""
        if not isinstance(new_text, str) or not new_text.strip():
            raise ValueError("new_text cannot be empty.")
        if len(new_text) > MAX_CLIPBOARD_CHARS:
            raise ValueError(f"new_text exceeds {MAX_CLIPBOARD_CHARS} character cap.")
        window_title = self._ensure_non_sensitive_window()
        has_text = _clipboard_has_text()
        backup = ""
        if restore_clipboard and has_text:
            try:
                backup = str(self._clipboard_read() or "")
            except Exception:
                backup = ""
        try:
            self._clipboard_write(new_text)
            self.backend.hotkey(["ctrl", "a"])
            time.sleep(0.05)
            self.backend.hotkey(["ctrl", "v"])
            time.sleep(0.06)
            return {
                "replaced": True,
                "window": window_title,
                "chars": len(new_text),
                "draft_only": True,
                "cursor_parked": True,
                "never_sent": True,
            }
        finally:
            if restore_clipboard and has_text and backup:
                try:
                    time.sleep(0.08)
                    self._clipboard_write(backup)
                except Exception:
                    pass
