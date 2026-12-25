"""Teaching Mode ("Show Me How") — non-intrusive numbered callout steps on ScreenOverlay.

Guides the user visually on their own desktop without hijacking mouse or keyboard input.
"""

from __future__ import annotations

from typing import Any, Callable


def normalize_teaching_steps(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not isinstance(steps, list) or not steps:
        raise ValueError("Provide at least 1 teaching step.")
    cleaned: list[dict[str, Any]] = []
    for idx, raw in enumerate(steps[:8], start=1):
        if not isinstance(raw, dict):
            continue
        label = str(raw.get("label") or raw.get("text") or "").strip()[:96]
        if not label:
            continue
        step_obj: dict[str, Any] = {
            "number": int(raw.get("number") or idx),
            "label": label,
            "x": int(raw.get("x", 120 + (idx - 1) * 40)),
            "y": int(raw.get("y", 140 + (idx - 1) * 76)),
        }
        if raw.get("w") is not None and raw.get("h") is not None:
            step_obj["w"] = max(24, min(1600, int(raw["w"])))
            step_obj["h"] = max(24, min(1000, int(raw["h"])))
        cleaned.append(step_obj)
    if not cleaned:
        raise ValueError("No valid teaching steps provided.")
    return cleaned


def show_teaching_steps(
    steps: list[dict[str, Any]],
    *,
    overlay_notifier: Callable[[dict[str, Any]], Any] | None = None,
    window_title: str = "",
    duration_ms: int = 12000,
) -> dict[str, Any]:
    """Emit numbered click-through callout steps to Brady's transparent ScreenOverlay."""
    cleaned = normalize_teaching_steps(steps)
    dur = max(2500, min(45000, int(duration_ms)))
    event = {
        "kind": "teaching_steps",
        "window_title": str(window_title or "")[:80],
        "steps": cleaned,
        "duration_ms": dur,
    }
    delivered = False
    if callable(overlay_notifier):
        overlay_notifier(event)
        delivered = True
    return {
        "ok": True,
        "delivered_to_overlay": delivered,
        "step_count": len(cleaned),
        "window_title": event["window_title"],
        "steps": cleaned,
        "duration_ms": dur,
    }
