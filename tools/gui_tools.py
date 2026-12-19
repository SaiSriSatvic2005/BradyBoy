import ctypes
import sys
import time
from typing import Any, Callable, Protocol

from core.safety import redact_secrets
from tools.computer_tools import (
    PRIVACY_BLOCKED_WINDOW_TOKENS,
    ensure_dpi_aware,
    get_active_window_title,
)


ALLOWED_HOTKEYS = {
    "ctrl", "alt", "shift", "win",
    "enter", "tab", "esc", "escape", "space", "backspace", "delete",
    "up", "down", "left", "right", "home", "end",
    "volumeup", "volumedown", "volumemute", "playpause", "nexttrack", "prevtrack",
    *[chr(c) for c in range(ord("a"), ord("z") + 1)],
    *[str(d) for d in range(10)],
    *[f"f{i}" for i in range(1, 13)],
}

FORBIDDEN_HOTKEY_COMBOS = {
    frozenset({"ctrl", "alt", "delete"}),
    frozenset({"ctrl", "alt", "del"}),
}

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
        try:
            import pyautogui
            pyautogui.write(text, interval=interval)
            return
        except ImportError:
            pass

        if sys.platform != "win32":
            raise OSError("Windows GUI typing requires Windows or pyautogui.")
        user32 = ctypes.windll.user32
        for ch in text:
            if ch == "\n":
                key_code, shift_state = 0x0D, 0
            elif ch == "\t":
                key_code, shift_state = 0x09, 0
            else:
                vk = user32.VkKeyScanW(ord(ch))
                if vk == -1:
                    continue
                key_code = vk & 0xFF
                shift_state = (vk >> 8) & 0xFF

            need_shift = bool(shift_state & 1)
            need_ctrl = bool(shift_state & 2)
            need_alt = bool(shift_state & 4)
            if need_ctrl:
                user32.keybd_event(0x11, 0, 0, 0)
            if need_alt:
                user32.keybd_event(0x12, 0, 0, 0)
            if need_shift:
                user32.keybd_event(0x10, 0, 0, 0)
            user32.keybd_event(key_code, 0, 0, 0)
            user32.keybd_event(key_code, 0, 0x0002, 0)
            if need_shift:
                user32.keybd_event(0x10, 0, 0x0002, 0)
            if need_alt:
                user32.keybd_event(0x12, 0, 0x0002, 0)
            if need_ctrl:
                user32.keybd_event(0x11, 0, 0x0002, 0)
            if interval > 0:
                time.sleep(interval)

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
        try:
            import pyautogui
            if x is not None and y is not None:
                pyautogui.scroll(int(clicks), x=int(x), y=int(y))
            else:
                pyautogui.scroll(int(clicks))
            return
        except ImportError:
            pass

        if sys.platform != "win32":
            raise OSError("Windows GUI scroll requires Windows or pyautogui.")
        user32 = ctypes.windll.user32
        if x is not None and y is not None:
            user32.SetCursorPos(int(x), int(y))
        user32.mouse_event(0x0800, 0, 0, int(clicks) * 120, 0)

    def drag(self, start_x: int, start_y: int, end_x: int, end_y: int, duration: float = 0.25) -> None:
        ensure_dpi_aware()
        physical_button = resolve_physical_mouse_button("tap")
        if sys.platform == "win32":
            user32 = ctypes.windll.user32
            sx, sy = int(start_x), int(start_y)
            ex, ey = int(end_x), int(end_y)
            down_flag, up_flag = (0x0008, 0x0010) if physical_button == "right" else (0x0002, 0x0004)
            user32.SetCursorPos(sx, sy)
            time.sleep(0.02)
            user32.mouse_event(down_flag, 0, 0, 0, 0)
            steps = 6
            step_delay = max(0.01, float(duration) / steps)
            for i in range(1, steps + 1):
                nx = int(round(sx + (ex - sx) * (i / steps)))
                ny = int(round(sy + (ey - sy) * (i / steps)))
                user32.SetCursorPos(nx, ny)
                time.sleep(step_delay)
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

    def _ensure_non_sensitive_window(self) -> str:
        title = (self.window_title_getter() or "").strip()
        lowered = title.lower()
        for token in PRIVACY_BLOCKED_WINDOW_TOKENS:
            if token in lowered:
                raise PermissionError(
                    f"GUI automation blocked because active window appears sensitive ('{title}')."
                )
        return title

    def click_at(self, x: int, y: int, button: str = "tap") -> dict[str, Any]:
        if isinstance(x, bool) or not isinstance(x, int) or isinstance(y, bool) or not isinstance(y, int):
            raise ValueError("Coordinates x and y must be integers.")
        clean_button = normalize_click_button(button)

        window_title = self._ensure_non_sensitive_window()
        width, height = self.backend.screen_size()
        if x < 0 or y < 0 or x >= width or y >= height:
            raise ValueError(
                f"Coordinates ({x}, {y}) are outside screen bounds ({width}x{height})."
            )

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

        if frozenset(cleaned) in FORBIDDEN_HOTKEY_COMBOS:
            raise PermissionError("Forbidden system hotkey combination.")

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
            width, height = self.backend.screen_size()
            if x < 0 or y < 0 or x >= width or y >= height:
                raise ValueError(f"Coordinates ({x}, {y}) are outside screen bounds ({width}x{height}).")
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
        width, height = self.backend.screen_size()
        for px, py in ((start_x, start_y), (end_x, end_y)):
            if px < 0 or py < 0 or px >= width or py >= height:
                raise ValueError(f"Coordinates ({px}, {py}) are outside screen bounds ({width}x{height}).")
        drag_fn = getattr(self.backend, "drag", None)
        if drag_fn is None:
            raise RuntimeError("Active GUI backend does not support drag.")
        drag_fn(start_x, start_y, end_x, end_y)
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

    def read_focused_editor(self) -> dict[str, Any]:
        """Copy text from the currently focused non-sensitive editor box safely while preserving clipboard."""
        window_title = self._ensure_non_sensitive_window()
        backup = ""
        try:
            backup = str(self._clipboard_read() or "")
        except Exception:
            backup = ""
        try:
            self.backend.hotkey(["ctrl", "a"])
            time.sleep(0.05)
            self.backend.hotkey(["ctrl", "c"])
            time.sleep(0.08)
            captured = redact_secrets(str(self._clipboard_read() or ""))[:MAX_CLIPBOARD_CHARS]
            return {"window": window_title, "content": captured, "chars": len(captured)}
        finally:
            try:
                if backup:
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
        backup = ""
        if restore_clipboard:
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
            if restore_clipboard and backup:
                try:
                    time.sleep(0.08)
                    self._clipboard_write(backup)
                except Exception:
                    pass
