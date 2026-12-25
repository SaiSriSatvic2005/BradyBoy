"""Lightweight Alt+Space Quick-Command Spotlight bar (zero-jargon, clipboard-aware, push-to-talk).

Opens in <50ms without raising the full Flutter Studio window. Supports typing, quick
1-click clipboard actions (auto-redacting secrets), mic command, and live status reply.
"""

from __future__ import annotations

import queue
import threading
from typing import Any, Callable

import requests

from core.safety import redact_secrets


def build_clipboard_suggestions(clip_text: str) -> list[tuple[str, str]]:
    """Return up to 3 smart 1-click prompt chips for non-empty redacted clipboard text."""
    clean = (clip_text or "").strip()
    if not clean or "[REDACTED_SECRET]" in clean:
        return []
    chips: list[tuple[str, str]] = []
    lower = clean.lower()
    if any(tok in lower for tok in ("traceback", "error:", "exception", "failed", "errno", "syntaxerror")):
        chips.append(("Explain error", f"Explain this error briefly and suggest the fix:\n{clean[:1200]}"))
    if "\t" in clean or (clean.count(",") >= 3 and "\n" in clean):
        chips.append(("Put in Excel", f"Convert this table data cleanly into Excel rows:\n{clean[:1200]}"))
    if len(clean) >= 24:
        chips.append(("Draft polite reply", f"Draft a calm, polite reply to this message without sending:\n{clean[:1200]}"))
    if len(clean) >= 60 and len(chips) < 3:
        chips.append(("Summarize", f"Summarize this briefly in 3 bullet points:\n{clean[:1600]}"))
    return chips[:3]


class SpotlightCommandBar:
    """Floating mini command bar triggered via Alt+Space."""

    def __init__(
        self,
        api_url: str,
        api_token: str,
        on_open_studio: Callable[[], None] | None = None,
        on_single_mic: Callable[[], None] | None = None,
    ):
        self.api_url = api_url.rstrip("/")
        self.api_token = api_token
        self.on_open_studio = on_open_studio
        self.on_single_mic = on_single_mic
        self._lock = threading.Lock()
        self._open = False
        self._close_event = threading.Event()
        self._ui_queue: queue.Queue[tuple[str, Any]] = queue.Queue(maxsize=32)
        self._http_tls = threading.local()

    def _get_session(self) -> requests.Session:
        sess = getattr(self._http_tls, "session", None)
        if sess is None:
            sess = requests.Session()
            self._http_tls.session = sess
        return sess

    @property
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_token}", "Content-Type": "application/json"}

    def toggle(self) -> None:
        with self._lock:
            if self._open:
                self._close_event.set()
                return
            self._open = True
            self._close_event.clear()
        threading.Thread(target=self._run_dialog, daemon=True, name="brady-spotlight").start()

    def _run_dialog(self) -> None:
        try:
            import tkinter as tk
        except Exception:
            with self._lock:
                self._open = False
            if self.on_open_studio:
                self.on_open_studio()
            return

        clip_text = ""
        try:
            import pyperclip

            raw = str(pyperclip.paste() or "")
            clip_text = redact_secrets(raw)[:1600]
        except Exception:
            clip_text = ""
        chips = build_clipboard_suggestions(clip_text)

        try:
            from tools.computer_tools import ensure_dpi_aware

            ensure_dpi_aware()
        except Exception:
            pass
        root = tk.Tk()
        root.title("Brady Quick Command")
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        root.configure(bg="#0F172A")

        win_w = 560
        win_h = 166 if chips else 128
        sw = root.winfo_screenwidth()
        sh = root.winfo_screenheight()
        x = (sw - win_w) // 2
        y = max(72, sh // 4)
        root.geometry(f"{win_w}x{win_h}+{x}+{y}")

        frame = tk.Frame(root, bg="#0F172A", highlightbackground="#38BDF8", highlightthickness=1, padx=14, pady=12)
        frame.pack(fill="both", expand=True)

        top = tk.Frame(frame, bg="#0F172A")
        top.pack(fill="x")
        tk.Label(top, text="Brady", fg="#38BDF8", bg="#0F172A", font=("Segoe UI", 10, "bold")).pack(side="left")
        status_var = tk.StringVar(value="Ask anything, hit Enter — Esc to close")
        tk.Label(top, textvariable=status_var, fg="#94A3B8", bg="#0F172A", font=("Segoe UI", 8)).pack(side="left", padx=10)
        tk.Button(
            top,
            text="Open App",
            command=lambda: (_close(), self.on_open_studio and self.on_open_studio()),
            bg="#1E293B",
            fg="#E2E8F0",
            bd=0,
            padx=8,
            pady=2,
            font=("Segoe UI", 8),
        ).pack(side="right")

        row = tk.Frame(frame, bg="#0F172A")
        row.pack(fill="x", pady=(8, 6))
        entry_var = tk.StringVar()
        entry = tk.Entry(
            row,
            textvariable=entry_var,
            bg="#1E293B",
            fg="#F8FAFC",
            insertbackground="#38BDF8",
            relief="flat",
            font=("Segoe UI", 12),
        )
        entry.pack(side="left", fill="x", expand=True, ipady=6, padx=(0, 8))

        def _close(_event: Any = None) -> None:
            try:
                root.destroy()
            except Exception:
                pass

        def _dispatch(text: str) -> None:
            clean = (text or "").strip()
            if not clean:
                return
            status_var.set("Working…")
            entry.configure(state="disabled")

            def _worker() -> None:
                try:
                    resp = self._get_session().post(
                        f"{self.api_url}/chat",
                        headers=self._headers,
                        json={"message": clean},
                        timeout=60,
                    )
                    data = resp.json()
                    reply = str(data.get("reply") or data.get("detail") or "Done.").strip()
                    short = reply.replace("\n", " ")[:95]
                    self._ui_queue.put(("status", short))
                    if data.get("approval_request"):
                        self._ui_queue.put(("approval", None))
                except Exception as err:
                    msg = redact_secrets(str(err))[:80]
                    self._ui_queue.put(("error", f"Error: {msg}"))

            threading.Thread(target=_worker, daemon=True).start()

        def _drain_ui() -> None:
            if self._close_event.is_set():
                _close()
                return
            while True:
                try:
                    kind, payload = self._ui_queue.get_nowait()
                except queue.Empty:
                    break
                if kind == "status":
                    status_var.set(str(payload))
                    entry.configure(state="normal")
                    entry_var.set("")
                elif kind == "error":
                    status_var.set(str(payload))
                    entry.configure(state="normal")
                elif kind == "approval":
                    status_var.set("Needs your approval — opening Brady…")
                    _close()
                    if self.on_open_studio:
                        self.on_open_studio()
                    return
            root.after(60, _drain_ui)

        root.after(60, _drain_ui)

        tk.Button(
            row,
            text="Mic",
            command=lambda: (_close(), self.on_single_mic and self.on_single_mic()),
            bg="#14B8A6",
            fg="#042F2E",
            bd=0,
            padx=12,
            pady=6,
            font=("Segoe UI", 9, "bold"),
        ).pack(side="right")

        if chips:
            chip_row = tk.Frame(frame, bg="#0F172A")
            chip_row.pack(fill="x", pady=(2, 0))
            for lbl, prompt_txt in chips:
                tk.Button(
                    chip_row,
                    text=lbl,
                    command=lambda p=prompt_txt: _dispatch(p),
                    bg="#1E293B",
                    fg="#CBD5E1",
                    activebackground="#334155",
                    bd=0,
                    padx=10,
                    pady=3,
                    font=("Segoe UI", 8),
                ).pack(side="left", padx=(0, 6))

        entry.bind("<Return>", lambda _e: _dispatch(entry_var.get()))
        root.bind("<Escape>", _close)
        root.focus_force()
        entry.focus_set()

        try:
            root.mainloop()
        finally:
            with self._lock:
                self._open = False
