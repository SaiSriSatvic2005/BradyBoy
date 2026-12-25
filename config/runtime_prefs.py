import json
from pathlib import Path
from typing import Any

from memory.database import get_db_path


ALLOWED_RUNTIME_KEYS = {
    "speak_replies",
    "voice_reply_mode",
    "wake_word_enabled",
    "tts_voice",
    "fast_tts",
    "stt_model",
    "live_engine",
    "brain_mode",
    "prefer_local_vision",
    "local_vlm_model",
    "local_chat_model",
    "cloud_model",
    "gemini_live_model",
    # Floating widget settings
    "desktop_widget_enabled",
    "desktop_widget_size",
    "desktop_widget_opacity",
    "desktop_widget_layout",
    "desktop_widget_auto_theme",
    "in_app_orb_enabled",
    "in_app_orb_size",
    "widget_orbs_enabled",
    "widget_reminders_orb_hidden",
    # UX comfort & onboarding
    "comfort_preset",
    "onboarding_completed",
}


def get_runtime_prefs_path() -> Path | None:
    db_target = get_db_path()
    if db_target == ":memory:":
        return None
    return Path(db_target).resolve().with_name("runtime_settings.json")


def load_runtime_prefs() -> dict[str, Any]:
    path = get_runtime_prefs_path()
    if path is None or not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {}
        return {k: v for k, v in raw.items() if k in ALLOWED_RUNTIME_KEYS}
    except Exception:
        return {}


def save_runtime_prefs(updates: dict[str, Any]) -> dict[str, Any]:
    current = load_runtime_prefs()
    for key, val in updates.items():
        if key in ALLOWED_RUNTIME_KEYS and val is not None:
            current[key] = val

    path = get_runtime_prefs_path()
    if path is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(current, indent=2), encoding="utf-8")
        tmp.replace(path)
    return current
