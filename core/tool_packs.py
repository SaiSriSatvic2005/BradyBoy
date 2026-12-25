"""Dynamic tool-pack selector that prunes 70+ Brady tools down to relevant cloud packs."""

from __future__ import annotations

import re
from typing import Iterable


PACK_RULES: tuple[tuple[str, tuple[str, ...], re.Pattern[str]], ...] = (
    (
        "windows_ui",
        (
            "window", "focus", "tile", "snap", "inspect_app_ui", "ui_", "navigate_menu",
            "visual_click", "analyze_screen", "gui_", "clipboard", "focused_editor",
            "copy_image", "copy_file", "select_file_in_dialog",
            "show_teaching_steps",
        ),
        re.compile(
            r"\b(?:window|windows|tab|tabs|focus|switch|minimize|maximize|restore|close|tile|snap|split|"
            r"screen|screenshot|see|look|visible|click|tap|press|hotkey|scroll|type|drag|menu|button|"
            r"control|ui|clipboard|copy|paste|draft|reply|attach|upload|dialog|whatsapp|discord|gmail|send|open|show me how|teach|guide)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "browser",
        (
            "search_web", "fetch_webpage", "open_url_in_browser", "browser_", "summarize_browser_to_docx",
            "list_browser_tabs", "switch_browser_tab", "close_browser_tab", "cdp_click_text",
        ),
        re.compile(
            r"\b(?:web|search|google|internet|url|website|site|link|browse|browser|page|brave|chrome|"
            r"edge|firefox|youtube|gmail|whatsapp|tab|tabs|news|docs|article|digest|online|form)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "files_docs",
        (
            "list_files", "list_permitted_directory", "read_permitted_file", "plan_organize", "execute_organize",
            "plan_smart_organize", "execute_smart_organize", "plan_batch_rename", "execute_batch_rename",
            "undo_last_file_action", "search_files", "list_undo_history", "extract_document_text",
            "append_excel", "write_excel", "create_slide", "append_docx", "summarize_browser_to_docx",
            "copy_image", "copy_file", "select_file_in_dialog",
            "analyze_disk_usage", "find_duplicate_files",
        ),
        re.compile(
            r"\b(?:file|files|folder|folders|dir|directory|downloads|desktop|documents|sort|organize|"
            r"rename|undo|revert|find|search|duplicate|duplicates|disk|storage|space|bloat|cleanup|large|"
            r"pdf|doc|docx|word|excel|xlsx|sheet|spreadsheet|row|column|"
            r"cell|slide|slides|pptx|powerpoint|invoice|receipt|report|resume|csv|attach|send|paste)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "sensors",
        ("capture_photo", "watch_and_capture", "analyze_image_file"),
        re.compile(
            r"\b(?:camera|webcam|photo|picture|selfie|palm|smile|clap|gesture|capture|snapshot|image)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "paint",
        ("paint_", "copy_image_to_clipboard", "copy_file_to_clipboard"),
        re.compile(
            r"\b(?:paint|mspaint|draw|sketch|illustrate|canvas|art|artwork|portrait|cartoon|trace|drawing|doodle)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "memory",
        (
            "search_memories", "save_user_memory", "list_projects_and_tasks", "manage_task", "manage_reminder",
            "search_work_timeline", "save_skill", "list_skills", "run_skill", "delete_skill",
        ),
        re.compile(
            r"\b(?:remember|memory|memories|forget|preference|prefer|know|task|tasks|todo|to-do|"
            r"project|projects|remind|reminder|reminders|alarm|schedule|snooze|timer|"
            r"recall|timeline|earlier|yesterday|last time|skill|skills|workflow|macro|routine|replay|show me how|teach)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "system",
        (
            "get_system_info", "inspect_project_status", "get_volume", "set_volume", "set_mute",
            "get_brightness", "set_brightness", "power_action", "cancel_pending_shutdown",
            "list_installed_apps", "open_application", "assistant_control",
        ),
        re.compile(
            r"\b(?:volume|louder|quieter|mute|unmute|sound|audio|brightness|dim|bright|screen|battery|"
            r"cpu|ram|memory|disk|system|git|branch|repo|status|shutdown|shut down|restart|reboot|"
            r"sleep|lock|cancel|stop|quiet|pause|app|apps|launch|start|open|install)\b",
            re.IGNORECASE,
        ),
    ),
)

CORE_TOOL_NAMES = frozenset({
    "get_time",
    "get_system_info",
    "open_application",
    "open_url_in_browser",
    "list_browser_tabs",
    "switch_browser_tab",
    "close_browser_tab",
    "assistant_control",
    "list_open_windows",
    "focus_window",
    "search_memories",
    "search_work_timeline",
    "list_skills",
    "run_skill",
    "show_teaching_steps",
    "manage_reminder",
    "set_volume",
    "set_brightness",
    "set_mute",
})


def _matches_prefix(tool_name: str, prefixes: Iterable[str]) -> bool:
    for p in prefixes:
        if p.endswith("_"):
            if tool_name.startswith(p):
                return True
        elif tool_name == p or p in tool_name:
            return True
    return False


def select_cloud_tool_names(
    all_tool_names: Iterable[str],
    user_message: str,
    active_tool_names: Iterable[str] = (),
    *,
    min_tools_to_prune: int = 22,
) -> set[str] | None:
    """
    Return a pruned subset of tool names for large registries, or None to keep all tools.
    Always includes CORE_TOOL_NAMES, active tools already used this turn, any unrecognized
    custom tools, and every tool belonging to matching domain packs.
    """
    names = list(all_tool_names)
    if len(names) < min_tools_to_prune:
        return None

    clean = (user_message or "").strip()
    if not clean:
        return None

    selected: set[str] = set(active_tool_names)
    known_packed: set[str] = set()
    matched_packs: list[tuple[int, str, tuple[str, ...]]] = []

    for pack_id, prefixes, pattern in PACK_RULES:
        hits = len(pattern.findall(clean))
        if hits > 0:
            matched_packs.append((hits, pack_id, prefixes))
        for n in names:
            if _matches_prefix(n, prefixes):
                known_packed.add(n)

    for n in names:
        if n in CORE_TOOL_NAMES or n not in known_packed:
            selected.add(n)

    # Keep all matching domain packs so multi-part 4-domain commands never drop a needed tool
    if matched_packs:
        matched_packs.sort(key=lambda item: item[0], reverse=True)
        for _hits, _pid, prefixes in matched_packs:
            for n in names:
                if _matches_prefix(n, prefixes):
                    selected.add(n)
    else:
        # Unknown/ambiguous prompt: include full toolset so nothing can be missed
        return None

    if len(selected) >= len(names) - 2:
        return None
    return selected
