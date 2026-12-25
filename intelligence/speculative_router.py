"""Phase 2: Speculative Safe Pre-Execution on partial transcripts while user is still speaking.

Strictly limited to reversible, non-destructive warm-up actions (opening/focusing an app or
listing windows). NEVER speculates on writes, deletes, clicks, hotkeys, sends, or power actions.
"""

from __future__ import annotations

import re
import threading
from typing import Any, Callable


_SAFE_APP_TARGETS = {
    "brave", "chrome", "edge", "firefox", "vscode", "code", "notepad",
    "calculator", "paint", "spotify", "discord", "whatsapp", "explorer", "terminal",
}

_SPEC_OPEN_RE = re.compile(
    r"^(?:(?:hey|ok|okay)\s+)?(?:brady[\s,]+)?(?:open|launch|switch to|focus|go to)\s+(?:the\s+|my\s+)?([a-z][a-z ]{1,18})\b",
    re.IGNORECASE,
)


class SpeculativePreExecutor:
    """Starts safe reversible app-focus/launch steps once per utterance before end-of-speech."""

    def __init__(self, launcher: Callable[[str], Any] | None = None):
        self.launcher = launcher
        self._lock = threading.Lock()
        self._fired_targets: set[str] = set()

    def reset_turn(self) -> None:
        with self._lock:
            self._fired_targets.clear()

    def match_safe_prefix(self, partial_text: str) -> str | None:
        clean = " ".join((partial_text or "").strip().lower().split())
        if len(clean) < 8:
            return None
        match = _SPEC_OPEN_RE.match(clean)
        if not match:
            return None
        cand = match.group(1).strip()
        first_word = cand.split()[0]
        target = cand if cand in _SAFE_APP_TARGETS else (first_word if first_word in _SAFE_APP_TARGETS else None)
        if target == "code":
            target = "vscode"
        return target

    def on_partial_transcript(self, partial_text: str) -> str | None:
        target = self.match_safe_prefix(partial_text)
        if not target:
            return None
        with self._lock:
            if target in self._fired_targets:
                return None
            self._fired_targets.add(target)
        if callable(self.launcher):
            threading.Thread(
                target=self._safe_launch,
                args=(target,),
                daemon=True,
                name=f"brady-spec-{target}",
            ).start()
        return target

    def _safe_launch(self, target: str) -> None:
        try:
            self.launcher(target)
        except Exception:
            pass
