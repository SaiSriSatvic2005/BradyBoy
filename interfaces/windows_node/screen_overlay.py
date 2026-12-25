"""Win32 click-through transparent visual overlay (Skydive-style rings, pointers, glow, captions).

Completely click-through (`WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE`), zero CPU
when hidden, never steals keyboard or mouse focus from the user's active application.
"""

from __future__ import annotations

import ctypes
import queue
import sys
import threading
import time
from typing import Any


_TRANSPARENT_KEY = "#010203"
_TONE_COLORS = {
    "listening": "#14B8A6",  # calm teal
    "acting": "#38BDF8",     # luminous cyan
    "approval": "#F59E0B",   # warm amber
    "paused": "#F59E0B",     # warm amber
    "error": "#EF4444",      # soft red
}


class ScreenOverlay:
    """Thread-safe non-blocking visual communication layer rendered directly over Windows desktop."""

    def __init__(self, *, show_edge_border: bool = False):
        self.show_edge_border = bool(show_edge_border)
        self._queue: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=64)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._running = False

    def start(self) -> bool:
        if sys.platform != "win32":
            return False
        if self._thread is not None and self._thread.is_alive():
            return True
        self._stop.clear()
        self._running = True
        self._thread = threading.Thread(target=self._run_tk, daemon=True, name="brady-screen-overlay")
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()
        self._running = False
        self.emit({"kind": "quit"})
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._thread = None

    def emit(self, event: dict[str, Any]) -> None:
        if not event:
            return
        try:
            self._queue.put_nowait(dict(event))
        except queue.Full:
            try:
                self._queue.get_nowait()
                self._queue.put_nowait(dict(event))
            except queue.Empty:
                pass

    def show_target(self, x: int, y: int, label: str = "", tone: str = "acting", duration_ms: int = 900) -> None:
        self.emit({
            "kind": "target",
            "x": int(x),
            "y": int(y),
            "label": str(label or "")[:48],
            "tone": tone,
            "duration_ms": max(250, min(5000, int(duration_ms))),
        })

    def show_approval_box(self, x: int, y: int, w: int = 120, h: int = 44, label: str = "Needs your OK") -> None:
        self.emit({
            "kind": "approval_box",
            "x": int(x),
            "y": int(y),
            "w": max(40, int(w)),
            "h": max(24, int(h)),
            "label": str(label or "Needs your OK")[:48],
            "tone": "approval",
            "duration_ms": 8000,
        })

    def show_caption(self, text: str, tone: str = "listening", duration_ms: int = 2400) -> None:
        self.emit({
            "kind": "caption",
            "text": str(text or "")[:120],
            "tone": tone,
            "duration_ms": max(500, min(10000, int(duration_ms))),
        })

    def set_edge_state(self, state: str = "idle") -> None:
        self.emit({"kind": "edge", "state": str(state or "idle").lower()})

    def show_teaching_steps(
        self,
        steps: list[dict[str, Any]],
        *,
        window_title: str = "",
        duration_ms: int = 12000,
    ) -> None:
        self.emit({
            "kind": "teaching_steps",
            "window_title": str(window_title or "")[:80],
            "steps": list(steps or [])[:8],
            "duration_ms": max(2500, min(45000, int(duration_ms))),
        })

    def clear(self) -> None:
        self.emit({"kind": "clear"})

    def _run_tk(self) -> None:
        try:
            import tkinter as tk
        except Exception:
            self._running = False
            return

        try:
            from tools.computer_tools import ensure_dpi_aware

            ensure_dpi_aware()
            user32 = ctypes.windll.user32
            sw = max(800, int(user32.GetSystemMetrics(0)))
            sh = max(600, int(user32.GetSystemMetrics(1)))
        except Exception:
            sw, sh = 1920, 1080

        root = tk.Tk()
        root.title("Brady Screen Overlay")
        root.overrideredirect(True)
        root.geometry(f"{sw}x{sh}+0+0")
        root.attributes("-topmost", True)
        root.configure(bg=_TRANSPARENT_KEY)
        try:
            root.attributes("-transparentcolor", _TRANSPARENT_KEY)
        except Exception:
            pass
        root.update_idletasks()

        # Apply 64-bit-safe Win32 click-through + no-activate extended window styles (fail closed on error)
        click_through_ok = False
        try:
            from core.win32_types import get_win32_libs

            user32, _k32, _g32 = get_win32_libs()
            hwnd = int(root.winfo_id())
            parent = int(user32.GetParent(hwnd) or hwnd)
            GWL_EXSTYLE = -20
            WS_EX_LAYERED = 0x00080000
            WS_EX_TRANSPARENT = 0x00000020
            WS_EX_TOOLWINDOW = 0x00000080
            WS_EX_NOACTIVATE = 0x08000000
            cur_style = int(user32.GetWindowLongPtrW(parent, GWL_EXSTYLE))
            new_style = cur_style | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
            user32.SetWindowLongPtrW(parent, GWL_EXSTYLE, new_style)
            verify_style = int(user32.GetWindowLongPtrW(parent, GWL_EXSTYLE))
            click_through_ok = bool(verify_style & WS_EX_TRANSPARENT)
        except Exception:
            click_through_ok = False
        if not click_through_ok:
            # Never show a fullscreen topmost window that could trap user mouse input!
            try:
                root.destroy()
            except Exception:
                pass
            self._running = False
            return

        canvas = tk.Canvas(
            root,
            width=sw,
            height=sh,
            bg=_TRANSPARENT_KEY,
            highlightthickness=0,
            bd=0,
        )
        canvas.pack(fill="both", expand=True)
        root.withdraw()

        state: dict[str, Any] = {
            "edge": "idle",
            "visible": False,
            "target": None,       # (x, y, label, tone, expire_at)
            "approval": None,     # (x, y, w, h, label, expire_at)
            "caption": None,      # (text, tone, expire_at)
            "teaching": None,     # (steps, window_title, expire_at)
        }

        def _redraw() -> None:
            now = time.monotonic()
            if state["target"] and now >= state["target"][4]:
                state["target"] = None
            if state["approval"] and now >= state["approval"][5]:
                state["approval"] = None
            if state["caption"] and now >= state["caption"][2]:
                state["caption"] = None
            if state["teaching"] and now >= state["teaching"][2]:
                state["teaching"] = None

            active = bool(
                (self.show_edge_border and state["edge"] != "idle")
                or state["target"]
                or state["approval"]
                or state["caption"]
                or state["teaching"]
            )
            if not active:
                if state["visible"]:
                    canvas.delete("all")
                    root.withdraw()
                    state["visible"] = False
                return

            if not state["visible"]:
                root.deiconify()
                root.attributes("-topmost", True)
                state["visible"] = True

            canvas.delete("all")

            # 1. Screen-edge border is disabled by default so no margin draws around the desktop
            edge = state["edge"]
            if self.show_edge_border and edge in _TONE_COLORS:
                col = _TONE_COLORS[edge]
                canvas.create_rectangle(2, 2, sw - 3, sh - 3, outline=col, width=4)

            # 2. Target click ring + animated pointer pill
            if state["target"]:
                tx, ty, lbl, tone, _exp = state["target"]
                col = _TONE_COLORS.get(tone, "#38BDF8")
                canvas.create_oval(tx - 24, ty - 24, tx + 24, ty + 24, outline=col, width=3)
                canvas.create_oval(tx - 8, ty - 8, tx + 8, ty + 8, outline="#FFFFFF", width=2)
                if lbl:
                    px = min(sw - 220, max(16, tx + 28))
                    py = max(16, ty - 18)
                    pill_w = max(92, min(280, len(lbl) * 7 + 26))
                    canvas.create_rectangle(px, py, px + pill_w, py + 28, fill="#0F172A", outline=col, width=2)
                    canvas.create_text(
                        px + 12,
                        py + 14,
                        text=lbl,
                        anchor="w",
                        fill="#F8FAFC",
                        font=("Segoe UI", 9, "bold"),
                    )

            # 3. Approval highlight outline
            if state["approval"]:
                ax, ay, aw, ah, lbl, _exp = state["approval"]
                col = _TONE_COLORS["approval"]
                canvas.create_rectangle(ax, ay, ax + aw, ay + ah, outline=col, width=3)
                py = max(12, ay - 30)
                pill_w = max(110, min(280, len(lbl) * 7 + 24))
                canvas.create_rectangle(ax, py, ax + pill_w, py + 26, fill="#1C1917", outline=col, width=2)
                canvas.create_text(ax + 10, py + 13, text=lbl, anchor="w", fill="#FEF3C7", font=("Segoe UI", 9, "bold"))

            # 4. Live voice / action caption pill (bottom-center above taskbar)
            if state["caption"]:
                txt, tone, _exp = state["caption"]
                col = _TONE_COLORS.get(tone, "#14B8A6")
                pill_w = max(180, min(sw - 120, len(txt) * 7 + 44))
                cx = sw // 2
                cy = sh - 86
                canvas.create_rectangle(cx - pill_w // 2, cy - 19, cx + pill_w // 2, cy + 19, fill="#0F172A", outline=col, width=2)
                canvas.create_oval(cx - pill_w // 2 + 12, cy - 5, cx - pill_w // 2 + 22, cy + 5, fill=col, outline="")
                canvas.create_text(
                    cx + 6,
                    cy,
                    text=txt,
                    anchor="center",
                    fill="#F8FAFC",
                    font=("Segoe UI", 10, "bold"),
                )

            # 5. Teaching Mode numbered callout boxes ("Show Me How")
            if state["teaching"]:
                steps, _wtitle, _exp = state["teaching"]
                accent = "#38BDF8"
                for idx, step in enumerate(steps, start=1):
                    sx = max(24, min(sw - 180, int(step.get("x", 120))))
                    sy = max(24, min(sh - 90, int(step.get("y", 140 + idx * 70))))
                    num = int(step.get("number") or idx)
                    lbl = str(step.get("label") or "")[:90]
                    if step.get("w") and step.get("h"):
                        rw = max(24, int(step["w"]))
                        rh = max(24, int(step["h"]))
                        canvas.create_rectangle(sx, sy, sx + rw, sy + rh, outline=accent, width=3)
                    canvas.create_oval(sx - 15, sy - 15, sx + 15, sy + 15, fill="#0EA5E9", outline="#F8FAFC", width=2)
                    canvas.create_text(sx, sy, text=str(num), fill="#FFFFFF", font=("Segoe UI", 10, "bold"))
                    if lbl:
                        px = min(sw - 280, sx + 22)
                        py = max(14, sy - 15)
                        pill_w = max(100, min(320, len(lbl) * 7 + 26))
                        canvas.create_rectangle(px, py, px + pill_w, py + 30, fill="#0F172A", outline=accent, width=2)
                        canvas.create_text(
                            px + 12,
                            py + 15,
                            text=lbl,
                            anchor="w",
                            fill="#F8FAFC",
                            font=("Segoe UI", 9, "bold"),
                        )

        def _tick() -> None:
            dirty = False
            while True:
                try:
                    ev = self._queue.get_nowait()
                except queue.Empty:
                    break
                kind = ev.get("kind")
                now = time.monotonic()
                if kind == "quit" or self._stop.is_set():
                    try:
                        root.destroy()
                    except Exception:
                        pass
                    return
                if kind == "clear":
                    state["edge"] = "idle"
                    state["target"] = None
                    state["approval"] = None
                    state["caption"] = None
                    state["teaching"] = None
                    dirty = True
                elif kind == "edge":
                    state["edge"] = str(ev.get("state") or "idle").lower()
                    dirty = True
                elif kind == "target":
                    dur = max(0.25, float(ev.get("duration_ms", 900)) / 1000.0)
                    state["target"] = (
                        int(ev.get("x", 0)),
                        int(ev.get("y", 0)),
                        str(ev.get("label") or ""),
                        str(ev.get("tone") or "acting"),
                        now + dur,
                    )
                    dirty = True
                elif kind == "approval_box":
                    dur = max(1.0, float(ev.get("duration_ms", 8000)) / 1000.0)
                    state["approval"] = (
                        int(ev.get("x", 0)),
                        int(ev.get("y", 0)),
                        int(ev.get("w", 120)),
                        int(ev.get("h", 44)),
                        str(ev.get("label") or "Needs your OK"),
                        now + dur,
                    )
                    dirty = True
                elif kind == "caption":
                    dur = max(0.5, float(ev.get("duration_ms", 2400)) / 1000.0)
                    state["caption"] = (
                        str(ev.get("text") or ""),
                        str(ev.get("tone") or "listening"),
                        now + dur,
                    )
                    dirty = True
                elif kind == "teaching_steps":
                    dur = max(2.5, float(ev.get("duration_ms", 12000)) / 1000.0)
                    raw_steps = ev.get("steps") if isinstance(ev.get("steps"), list) else []
                    state["teaching"] = (
                        raw_steps[:8],
                        str(ev.get("window_title") or ""),
                        now + dur,
                    )
                    dirty = True

            if dirty or state["visible"]:
                _redraw()
            root.after(80 if state["visible"] else 180, _tick)

        root.after(80, _tick)
        try:
            root.mainloop()
        finally:
            self._running = False
