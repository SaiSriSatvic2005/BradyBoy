"""Phase 3 #2: Persistent Task-State Working Memory Ledger & 2-Strike Loop Breaker.

Inspired by StateMem & Agent-S3:
- Tracks active goal, recent tool steps/outcomes, open apps, and consecutive failure streaks.
- Blocks the 3rd blind retry of the exact same (tool, normalized_target) with concrete
  strategy-escalation hints (preventing 12x retry loops like audit_logs #826-#838!).
- Generates a compact (<400 char) working-memory anchor for both AgentEngine and Gemini Live.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import json
from pathlib import Path
import threading
import time
from typing import Any


_VOLATILE_ARG_KEYS = frozenset({"verify", "refine_zoom", "timeout_seconds", "verify_with_vlm", "max_elements"})
_TARGET_FLUFF_WORDS = frozenset({
    "the", "a", "an", "specific", "exact", "row", "entry", "item", "with", "subject",
    "regarding", "from", "named", "titled", "button", "link", "email", "mail", "chat",
    "in", "on", "list", "results", "result", "current", "currently", "open", "opened",
})


def _semantic_target_tokens(raw_text: str) -> str:
    import re

    toks = [t for t in re.findall(r"[a-z0-9]+", (raw_text or "").lower()) if len(t) >= 2 and t not in _TARGET_FLUFF_WORDS]
    if not toks:
        return " ".join((raw_text or "").strip().lower().split())[:80]
    return " ".join(sorted(dict.fromkeys(toks))[:8])


def _normalize_target_key(tool_name: str, args: dict[str, Any] | None) -> str:
    """Build a canonical semantic retry key so minor LLM rewording cannot bypass the 2-strike breaker."""
    a = args or {}
    for primary in (
        "target_description",
        "target_text",
        "element_name",
        "title_query",
        "window_title",
        "app_name",
        "url",
        "query",
        "selector",
        "path",
        "file_path",
    ):
        val = a.get(primary)
        if val not in (None, ""):
            if primary in {"target_description", "target_text", "element_name"}:
                norm = _semantic_target_tokens(str(val))
            else:
                norm = " ".join(str(val).strip().lower().split())[:80]
            return f"{tool_name}:{primary}={norm}"
    stable = {k: str(v).strip().lower()[:40] for k, v in sorted(a.items()) if k not in _VOLATILE_ARG_KEYS}
    return f"{tool_name}:{json.dumps(stable, sort_keys=True)}"


def _escalation_hints(tool_name: str, args: dict[str, Any] | None) -> list[str]:
    low_args = json.dumps(args or {}).lower()
    if tool_name == "visual_click":
        hints = [
            "Stop repeating visual_click on the same target.",
            "Try list_browser_tabs() / switch_browser_tab() / close_browser_tab() if working with browser tabs.",
        ]
        if "tab" in low_args and ("close" in low_args or "cross" in low_args):
            hints.append("Use gui_hotkey(keys=['ctrl', 'w']) to close the active tab instead of clicking the tiny 'x'.")
        elif "pause" in low_args or "play" in low_args:
            hints.append("Use gui_hotkey(keys=['playpause']) or ['space'] instead of clicking hidden media controls.")
        else:
            hints.append("Try inspect_app_ui() / ui_click() or ask the user briefly if the control isn't visible.")
        return hints
    if tool_name in {"ui_click", "ui_type"}:
        return [
            "Stop repeating UIA click/type with the same label.",
            "Inspect controls via inspect_app_ui() or fall back to visual_click() / cdp_click_text().",
        ]
    if tool_name in {"focus_window", "window_action"}:
        return [
            "Run list_open_windows() to verify exact open titles before retrying.",
            "If closing a tab (not a window), use close_browser_tab() or gui_hotkey(keys=['ctrl', 'w']).",
        ]
    return [
        f"'{tool_name}' failed twice with the same arguments — pick a different tool or ask the user for clarification."
    ]


@dataclass(frozen=True)
class StepRecord:
    ts: float
    tool: str
    target: str
    ok: bool
    note: str


class TaskStateLedger:
    """Thread-safe working-memory state anchor + 2-strike loop breaker."""

    def __init__(
        self,
        *,
        max_failures: int = 2,
        max_steps: int = 12,
        persist_path: Path | None = None,
    ):
        self.max_failures = max(2, int(max_failures))
        self._lock = threading.Lock()
        self._active_goal = ""
        self._steps: deque[StepRecord] = deque(maxlen=max(4, int(max_steps)))
        self._failure_counts: dict[str, int] = {}
        self._recent_sends: dict[str, float] = {}
        self._last_opened_app = ""
        self._persist_path = persist_path

    def set_goal(self, goal: str) -> None:
        clean = " ".join((goal or "").split()).strip()[:160]
        if not clean:
            return
        with self._lock:
            if clean.lower() != self._active_goal.lower():
                self._active_goal = clean
                # New user instruction grants a clean retry budget
                self._failure_counts.clear()
        self._save_quietly()

    def reset_failures(self) -> None:
        with self._lock:
            self._failure_counts.clear()

    def check_before_execute(self, tool_name: str, args: dict[str, Any] | None) -> dict[str, Any] | None:
        """Guard against blind 3rd retries AND accidental duplicate outgoing messages inside 60s."""
        a = args or {}
        # Duplicate-send idempotency guard: never send the exact same text twice within 60s
        if tool_name == "ui_type" and a.get("press_enter") is True and a.get("text"):
            sig = f"{str(a.get('window_title') or '').lower()}|{str(a['text']).strip().lower()}"
            now = time.monotonic()
            with self._lock:
                prev_at = self._recent_sends.get(sig, 0.0)
                self._recent_sends = {k: v for k, v in self._recent_sends.items() if (now - v) < 60.0}
            if prev_at and (now - prev_at) < 60.0:
                return {
                    "success": False,
                    "duplicate_blocked": True,
                    "error": "Already sent that exact message less than 60 seconds ago — skipped duplicate send.",
                }
        key = _normalize_target_key(tool_name, args)
        with self._lock:
            fails = self._failure_counts.get(key, 0)
        if fails < self.max_failures:
            return None
        hints = _escalation_hints(tool_name, args)
        return {
            "success": False,
            "loop_blocked": True,
            "error": (
                f"Blocked blind retry #{fails + 1} of '{tool_name}' on the same target after {fails} failures."
            ),
            "suggested_alternatives": hints,
        }

    def record_outcome(
        self,
        tool_name: str,
        args: dict[str, Any] | None,
        *,
        ok: bool,
        note: str = "",
    ) -> None:
        key = _normalize_target_key(tool_name, args)
        clean_target = key.split(":", 1)[-1][:64]
        clean_note = " ".join(str(note or "").split())[:90]
        with self._lock:
            if ok:
                self._failure_counts.pop(key, None)
                if tool_name == "open_application" and args and args.get("app_name"):
                    self._last_opened_app = str(args["app_name"]).strip().lower()
                if tool_name == "ui_type" and args and args.get("press_enter") is True and args.get("text"):
                    sig = f"{str(args.get('window_title') or '').lower()}|{str(args['text']).strip().lower()}"
                    self._recent_sends[sig] = time.monotonic()
            else:
                self._failure_counts[key] = self._failure_counts.get(key, 0) + 1
            self._steps.append(
                StepRecord(ts=time.time(), tool=tool_name, target=clean_target, ok=bool(ok), note=clean_note)
            )
        self._save_quietly()

    def to_prompt_anchor(self, limit: int = 5) -> str:
        """Compact working-memory anchor injected into LLM / Gemini Live state."""
        with self._lock:
            goal = self._active_goal
            steps = list(self._steps)[-max(1, int(limit)):]
            blocked = [k for k, v in self._failure_counts.items() if v >= self.max_failures]
            last_app = self._last_opened_app
        if not goal and not steps:
            return ""
        parts: list[str] = []
        if goal:
            parts.append(f"Goal: {goal}")
        if last_app:
            parts.append(f"Last app: {last_app}")
        if steps:
            s_txt = "; ".join(f"{s.tool}({'ok' if s.ok else 'FAIL'}: {s.target})" for s in steps)
            parts.append(f"Recent: {s_txt}")
        if blocked:
            parts.append(f"Avoid retrying: {', '.join(blocked[:3])}")
        return " | ".join(parts)[:420]

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "active_goal": self._active_goal,
                "last_opened_app": self._last_opened_app,
                "recent_steps": [
                    {"ts": s.ts, "tool": s.tool, "target": s.target, "ok": s.ok, "note": s.note}
                    for s in self._steps
                ],
                "blocked_keys": [k for k, v in self._failure_counts.items() if v >= self.max_failures],
            }

    def _save_quietly(self) -> None:
        if self._persist_path is None:
            return
        try:
            self._persist_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._persist_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(self.snapshot(), indent=2), encoding="utf-8")
            tmp.replace(self._persist_path)
        except Exception:
            pass
