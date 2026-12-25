"""Phase 2: Change-gated live desktop frame stream & lightweight Temporal State Ledger.

Runs on one dedicated observer thread with a properly closed mss handle:
- 0 FPS when idle / disabled (0% CPU)
- 0.5 FPS calm heartbeat while Live Co-Pilot is active on a static screen
- 1.5-2.0 FPS burst during speech, active tool execution, or visual change
- Applies all-visible-window privacy blackout before ANY frame leaves the PC
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import threading
import time
from typing import Any, Callable

from PIL import Image

from tools.computer_tools import (
    _apply_privacy_blackout,
    _encode_jpeg_bytes,
    _screen_diff_pct,
    ensure_dpi_aware,
    get_active_window_title,
)


@dataclass(frozen=True)
class LedgerEntry:
    timestamp: float
    window_title: str
    diff_pct: float
    hidden_private_windows: int


class TemporalStateLedger:
    """Zero-LLM rolling state ring buffer tracking recent window switches and visual changes."""

    def __init__(self, max_entries: int = 20):
        self._lock = threading.Lock()
        self._entries: deque[LedgerEntry] = deque(maxlen=max(4, int(max_entries)))

    def record(self, window_title: str, diff_pct: float, hidden_private_windows: int = 0) -> None:
        clean = (window_title or "Unknown").strip()[:120]
        entry = LedgerEntry(
            timestamp=time.time(),
            window_title=clean,
            diff_pct=round(float(diff_pct), 2),
            hidden_private_windows=int(hidden_private_windows),
        )
        with self._lock:
            self._entries.append(entry)

    def snapshot(self, limit: int = 8) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._entries)[-max(1, int(limit)):]
        return [
            {
                "timestamp": e.timestamp,
                "window_title": e.window_title,
                "diff_pct": e.diff_pct,
                "hidden_private_windows": e.hidden_private_windows,
            }
            for e in items
        ]

    def summary_text(self, limit: int = 5) -> str:
        items = self.snapshot(limit=limit)
        if not items:
            return "No recent desktop changes observed."
        lines = []
        for it in items:
            priv = f" ({it['hidden_private_windows']} private hidden)" if it["hidden_private_windows"] else ""
            lines.append(f"- {it['window_title']} [change={it['diff_pct']:.1f}%]{priv}")
        return "\n".join(lines)


class DesktopFrameStream:
    """Adaptive change-gated screen observer feeding Gemini Live video & TemporalStateLedger."""

    def __init__(
        self,
        on_frame: Callable[[bytes, str, float, int], None] | None = None,
        *,
        idle_fps: float = 0.5,
        burst_fps: float = 1.5,
        diff_threshold_pct: float = 1.5,
        max_width: int = 1024,
        jpeg_quality: int = 72,
        heartbeat_seconds: float = 8.0,
    ):
        self.on_frame = on_frame
        self.idle_fps = max(0.1, float(idle_fps))
        self.burst_fps = max(self.idle_fps, float(burst_fps))
        self.diff_threshold_pct = max(0.2, float(diff_threshold_pct))
        self.max_width = max(320, int(max_width))
        self.jpeg_quality = max(40, min(90, int(jpeg_quality)))
        self.heartbeat_seconds = max(2.0, float(heartbeat_seconds))
        self.ledger = TemporalStateLedger()

        self._burst_until = 0.0
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def is_running(self) -> bool:
        return bool(self._thread is not None and self._thread.is_alive())

    def trigger_burst(self, seconds: float = 4.0) -> None:
        self._burst_until = max(self._burst_until, time.monotonic() + max(0.5, float(seconds)))

    def should_emit_frame(
        self,
        *,
        prev_title: str,
        cur_title: str,
        diff_pct: float,
        seconds_since_emit: float,
    ) -> bool:
        if prev_title != cur_title:
            return True
        if diff_pct >= self.diff_threshold_pct:
            return True
        return seconds_since_emit >= self.heartbeat_seconds

    def start(self) -> None:
        if self.is_running:
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="brady-frame-stream")
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None

    def _run_loop(self) -> None:
        ensure_dpi_aware()
        try:
            import mss
        except ImportError:
            return

        prev_img: Image.Image | None = None
        prev_title = ""
        last_emit_at = 0.0

        with mss.mss() as sct:
            mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
            while not self._stop_event.is_set():
                t0 = time.monotonic()
                try:
                    raw = sct.grab(mon)
                    img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
                    sw, sh = img.size
                    masked_img, hidden_count = _apply_privacy_blackout(img, sw, sh)
                    title = get_active_window_title() or "Desktop"
                    diff_pct = _screen_diff_pct(prev_img, masked_img) if prev_img is not None else 100.0

                    if self.should_emit_frame(
                        prev_title=prev_title,
                        cur_title=title,
                        diff_pct=diff_pct,
                        seconds_since_emit=(t0 - last_emit_at),
                    ):
                        prev_img = masked_img
                        prev_title = title
                        last_emit_at = t0
                        self.ledger.record(title, diff_pct, hidden_count)
                        if diff_pct >= self.diff_threshold_pct * 2:
                            self.trigger_burst(3.0)
                        if callable(self.on_frame):
                            send_img = masked_img
                            if send_img.width > self.max_width:
                                r = self.max_width / float(send_img.width)
                                send_img = send_img.resize(
                                    (self.max_width, max(1, int(send_img.height * r))),
                                    Image.Resampling.LANCZOS,
                                )
                            jpeg_bytes = _encode_jpeg_bytes(send_img, quality=self.jpeg_quality)
                            self.on_frame(jpeg_bytes, title, diff_pct, hidden_count)
                except Exception:
                    pass

                fps = self.burst_fps if time.monotonic() < self._burst_until else self.idle_fps
                wait_s = max(0.25, (1.0 / fps) - (time.monotonic() - t0))
                self._stop_event.wait(wait_s)
