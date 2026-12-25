"""Plain-English UX narrator translating internal tool names into calm, human-friendly labels."""

from __future__ import annotations

from pathlib import Path
from typing import Any


def _short(text: Any, limit: int = 44) -> str:
    clean = " ".join(str(text or "").split()).strip()
    if len(clean) > limit:
        return clean[: limit - 1].rstrip() + "…"
    return clean


def _basename(path_val: Any) -> str:
    raw = str(path_val or "").strip()
    if not raw:
        return "file"
    try:
        return Path(raw).name or raw
    except Exception:
        return raw


def narrate_tool_active(tool_name: str, args: dict[str, Any] | None = None) -> str:
    """Short plain-English present-participle label while a step runs."""
    a = args or {}
    t = (tool_name or "").strip().lower()
    if t == "get_time":
        return "Checking the time…"
    if t == "get_system_info":
        return "Checking PC health…"
    if t == "open_application":
        return f"Opening {_short(a.get('app_name') or 'app', 24)}…"
    if t == "open_url_in_browser":
        return f"Opening {_short(a.get('url') or 'website', 28)}…"
    if t in {"list_open_windows", "focus_window"}:
        target = _short(a.get("query") or a.get("window") or "windows", 26)
        return f"Switching to {target}…" if t == "focus_window" else "Checking open windows…"
    if t in {"tile_windows", "snap_window"}:
        return "Arranging your windows…"
    if t == "analyze_screen":
        return "Looking at your screen…"
    if t == "visual_click":
        target = _short(a.get("target_description") or "control", 30)
        btn = str(a.get("button") or "tap").lower()
        verb = "Right-clicking" if btn == "right" else ("Double-clicking" if btn == "double" else "Clicking")
        return f"{verb} {target}…"
    if t == "ui_click":
        return f"Clicking {_short(a.get('element_name') or 'button', 28)}…"
    if t in {"ui_type", "gui_type"}:
        return f"Typing into {_short(a.get('element_name') or 'active box', 24)}…"
    if t == "gui_click":
        return "Clicking on screen…"
    if t == "gui_hotkey":
        keys = "+".join(str(k).upper() for k in (a.get("keys") or []))
        return f"Pressing {keys or 'shortcut'}…"
    if t in {"set_volume", "get_volume", "set_mute"}:
        if t == "set_volume":
            return f"Setting volume to {a.get('level')}%"
        if t == "set_mute":
            return "Muting audio…" if a.get("muted") else "Unmuting audio…"
        return "Checking volume…"
    if t in {"set_brightness", "get_brightness"}:
        return f"Setting brightness to {a.get('level')}%" if t == "set_brightness" else "Checking brightness…"
    if t == "search_web":
        return f"Searching for {_short(a.get('query') or 'info', 28)}…"
    if t == "fetch_webpage":
        return "Reading webpage…"
    if t in {"browser_navigate", "browser_read_page", "browser_click", "browser_type", "browser_fill_form_batch"}:
        return {
            "browser_navigate": "Opening page in browser…",
            "browser_read_page": "Reading the open page…",
            "browser_click": "Clicking on page…",
            "browser_type": "Typing in browser…",
            "browser_fill_form_batch": "Filling form fields…",
        }[t]
    if t in {"plan_smart_organize", "plan_organize_directory"}:
        return f"Previewing sorting in {_basename(a.get('directory'))}…"
    if t in {"execute_smart_organize", "execute_organize_directory"}:
        return f"Sorting files in {_basename(a.get('directory'))}…"
    if t == "plan_batch_rename":
        return f"Previewing renames in {_basename(a.get('directory'))}…"
    if t == "execute_batch_rename":
        return f"Renaming files in {_basename(a.get('directory'))}…"
    if t == "undo_last_file_action":
        return "Undoing last file change…"
    if t == "extract_document_text":
        return f"Reading {_basename(a.get('path'))}…"
    if t in {"append_excel_rows", "write_excel_cells"}:
        return f"Updating {_basename(a.get('path'))}…"
    if t == "append_docx_notes":
        return f"Adding notes to {_basename(a.get('path'))}…"
    if t == "create_slide_table":
        return f"Creating slide in {_basename(a.get('path'))}…"
    if t == "summarize_browser_to_docx":
        return "Creating Word summary…"
    if t in {"copy_image_to_clipboard", "copy_file_to_clipboard"}:
        return f"Copying {_basename(a.get('path'))}…"
    if t == "select_file_in_dialog":
        return f"Attaching {_basename(a.get('file_path'))}…"
    if t == "replace_focused_editor":
        return "Drafting reply in place…"
    if t == "read_focused_editor":
        return "Reading your draft…"
    if t == "manage_reminder":
        return "Updating reminders…"
    if t == "manage_task":
        return "Updating tasks…"
    if t.startswith("paint_"):
        return "Creating artwork in Paint…"
    if t in {"capture_photo", "watch_and_capture"}:
        return "Using camera…"
    if t == "power_action":
        act = str(a.get("action") or "power").capitalize()
        return f"Preparing PC {act}…"
    return f"Working on {_short(tool_name.replace('_', ' '), 28)}…"


def extract_undo_id(result: Any) -> int | None:
    if not isinstance(result, dict):
        return None
    for candidate in (result, result.get("result")):
        if isinstance(candidate, dict):
            uid = candidate.get("undo_id")
            if isinstance(uid, int) and uid > 0:
                return uid
    return None


def narrate_tool_done(tool_name: str, args: dict[str, Any] | None = None, result: Any = None) -> dict[str, Any]:
    """Return friendly label, status, risk hint, and optional undo_id for a completed tool event."""
    a = args or {}
    t = (tool_name or "").strip().lower()
    ok = bool(result.get("success", True)) if isinstance(result, dict) else True
    inner = result.get("result") if isinstance(result, dict) and isinstance(result.get("result"), dict) else {}
    undo_id = extract_undo_id(result)

    is_interrupted = (isinstance(result, dict) and bool(result.get("interrupted"))) or bool(inner.get("interrupted"))

    if is_interrupted:
        label = "Stopped before finishing"
        status = "stopped"
    elif not ok:
        if isinstance(result, dict) and result.get("approval_required"):
            label = f"Waiting for your OK ({narrate_approval(tool_name, a)['title']})"
            status = "approval"
        else:
            label = narrate_tool_active(tool_name, a).rstrip("…") + " (needs attention)"
            status = "error"
    else:
        status = "done"
        if t == "execute_smart_organize":
            cnt = inner.get("moved_count", 0)
            label = f"Sorted {cnt} file{'s' if cnt != 1 else ''}"
        elif t == "execute_organize_directory":
            cnt = inner.get("moved_count", 0)
            label = f"Organized {cnt} file{'s' if cnt != 1 else ''}"
        elif t == "execute_batch_rename":
            cnt = inner.get("moved_count", 0)
            label = f"Renamed {cnt} file{'s' if cnt != 1 else ''}"
        elif t == "undo_last_file_action":
            label = "Reverted last file change"
        elif t == "set_volume":
            label = f"Volume set to {a.get('level')}%"
        elif t == "set_brightness":
            label = f"Brightness set to {a.get('level')}%"
        elif t == "set_mute":
            label = "Audio muted" if a.get("muted") else "Audio unmuted"
        elif t == "visual_click":
            lbl = _short(inner.get("element_label") or a.get("target_description") or "target", 28)
            label = f"Clicked {lbl}"
        elif t == "open_url_in_browser":
            label = f"Opened {_short(a.get('url') or 'site', 28)}"
        elif t == "open_application":
            label = f"Opened {_short(a.get('app_name') or 'app', 24)}"
        elif t == "append_excel_rows":
            rows = inner.get("appended_rows", len(a.get("rows") or []))
            label = f"Added {rows} row{'s' if rows != 1 else ''} to {_basename(a.get('path'))}"
        elif t == "write_excel_cells":
            label = f"Updated {_basename(a.get('path'))}"
        elif t == "summarize_browser_to_docx":
            label = f"Saved digest: {_short(inner.get('title') or 'summary.docx', 30)}"
        elif t == "replace_focused_editor":
            label = "Draft ready — review before sending"
        elif t == "analyze_screen":
            label = "Checked your screen"
        elif t == "tile_windows":
            label = "Tiled windows side by side"
        else:
            label = narrate_tool_active(tool_name, a).rstrip("…")

    return {
        "label": label,
        "status": status,
        "undo_id": undo_id,
        "undoable": undo_id is not None,
    }


def narrate_approval(tool_name: str, args: dict[str, Any] | None = None, reason: str = "") -> dict[str, str]:
    """Convert raw Tier-2 approval request into calm plain-English prompt."""
    a = args or {}
    t = (tool_name or "").strip().lower()
    if t in {"execute_smart_organize", "execute_organize_directory"}:
        folder = _basename(a.get("directory"))
        cats = a.get("categories") or []
        detail = f"Into {', '.join(str(c) for c in cats[:4])}. You can undo this anytime." if cats else "You can undo this anytime."
        return {"title": f"Sort files in {folder}?", "body": detail, "intent": "Organize loose files cleanly", "cta": "Sort files"}
    if t == "execute_batch_rename":
        folder = _basename(a.get("directory"))
        lbl = _short(a.get("label") or "items", 20)
        return {
            "title": f"Rename files in {folder}?",
            "body": f"Uses chronological date + '{lbl}'. You can undo in one click.",
            "intent": "Keep filenames ordered by date",
            "cta": "Rename files",
        }
    if t == "power_action":
        act = str(a.get("action") or "action").lower()
        verbs = {
            "lock": "Lock your PC?",
            "sleep": "Put your PC to sleep?",
            "restart": "Restart your PC?",
            "shutdown": "Shut down your PC?",
        }
        return {
            "title": verbs.get(act, f"Run PC {act}?"),
            "body": "Save any open work before confirming.",
            "intent": f"Perform Windows {act}",
            "cta": act.capitalize() or "Confirm",
        }
    if t == "gui_hotkey":
        keys = "+".join(str(k).upper() for k in (a.get("keys") or []))
        return {
            "title": f"Press {keys}?",
            "body": "This shortcut affects system or window state.",
            "intent": f"Send keyboard shortcut {keys}",
            "cta": "Press it",
        }
    if t in {"visual_click", "ui_click"}:
        target = _short(a.get("target_description") or a.get("element_name") or "button", 36)
        return {
            "title": f"Click '{target}'?",
            "body": reason or "This control may send, submit, delete, or pay.",
            "intent": f"Activate '{target}'",
            "cta": "Click it",
        }
    if t == "analyze_screen":
        return {
            "title": "Look at your screen?",
            "body": "Private apps like password managers stay hidden automatically.",
            "intent": "See the screen to help you",
            "cta": "Allow (15 min)",
        }
    if t == "open_application":
        app = _short(a.get("app_name") or "application", 28)
        return {
            "title": f"Open {app}?",
            "body": reason or "Brady wants to launch this app.",
            "intent": f"Launch {app}",
            "cta": "Open it",
        }
    return {
        "title": f"Allow {_short(tool_name.replace('_', ' '), 32)}?",
        "body": reason or "Brady paused here so you stay in control.",
        "intent": "Complete your requested step",
        "cta": "Approve",
    }
