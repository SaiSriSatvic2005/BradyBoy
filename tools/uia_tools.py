import ctypes
import re
import sys
import threading
import time
from typing import Any, Callable, Protocol

from core.safety import ApprovalRequiredError, is_tool_approved, redact_secrets
from tools.computer_tools import ensure_dpi_aware
from tools.gui_tools import normalize_click_button
from tools.window_tools import WindowToolkit, is_sensitive_window_title


EDITABLE_CONTROL_TYPES = {"Edit", "Document", "ComboBox"}
CELL_CONTROL_TYPES = {"DataItem", "ListItem", "TreeItem"}

INTERACTIVE_CONTROL_TYPES = {
    "Button",
    "Edit",
    "Document",
    "MenuItem",
    "TabItem",
    "ListItem",
    "TreeItem",
    "DataItem",
    "CheckBox",
    "RadioButton",
    "ComboBox",
    "Slider",
    "Hyperlink",
    "SplitButton",
    "ToggleButton",
}

_CLICKABLE_FALLBACK_TYPES = INTERACTIVE_CONTROL_TYPES | {
    "Text",
    "Group",
    "Custom",
    "HeaderItem",
    "Row",
}

_QUERY_STOP_WORDS = {
    "the", "a", "an", "text", "label", "button", "link", "tab", "icon", "item",
    "email", "mail", "subject", "line", "row", "from", "on", "in", "click",
}


def _clean_ui_query(raw: str) -> str:
    """Strip descriptive wrappers like \"the email subject line 'Hello'\" -> 'Hello'."""
    text = (raw or "").strip()
    if not text:
        return ""
    quoted = re.search(r"['\"]([^'\"]{2,120})['\"]", text)
    if quoted:
        return quoted.group(1).strip()
    stripped = re.sub(
        r"^(?:the\s+|a\s+|an\s+)?(?:text|button|link|tab|icon|email\s+subject\s+line|subject\s+line|email\s+from|message\s+from)\s+",
        "",
        text,
        flags=re.IGNORECASE,
    ).strip()
    return stripped or text

SENSITIVE_UI_ACTION_PATTERNS = (
    re.compile(r"\bsend(?:\s+(?:mail|email|message|now|reply))?\b", re.IGNORECASE),
    re.compile(r"\bforward\b", re.IGNORECASE),
    re.compile(r"\bdelete\b", re.IGNORECASE),
    re.compile(r"\bremove\b", re.IGNORECASE),
    re.compile(r"\buninstall\b", re.IGNORECASE),
    re.compile(r"\bformat\b", re.IGNORECASE),
    re.compile(r"\bempty trash\b", re.IGNORECASE),
    re.compile(r"\b(?:un)?subscri(?:be|ption)\b", re.IGNORECASE),
    re.compile(r"\bpurchase\b", re.IGNORECASE),
    re.compile(r"\bpay\s*now\b", re.IGNORECASE),
    re.compile(r"\bconfirm\s+(?:order|payment)\b", re.IGNORECASE),
    re.compile(r"\bplace\s+order\b", re.IGNORECASE),
    re.compile(r"\bcheckout\b", re.IGNORECASE),
    re.compile(r"\bbuy\s*now\b", re.IGNORECASE),
    re.compile(r"\bupgrade\s+plan\b", re.IGNORECASE),
    re.compile(r"\bcancel\s+(?:plan|subscription)\b", re.IGNORECASE),
    re.compile(r"\btransfer\b", re.IGNORECASE),
    re.compile(r"\bwire\b", re.IGNORECASE),
    re.compile(r"\bpublish\b", re.IGNORECASE),
    re.compile(r"\bsubmit\b", re.IGNORECASE),
    re.compile(r"\breset\s+password\b", re.IGNORECASE),
    re.compile(r"\bsign out\b", re.IGNORECASE),
    re.compile(r"\blog out\b", re.IGNORECASE),
)


def is_sensitive_ui_label(label: str) -> bool:
    text = (label or "").strip()
    if not text:
        return False
    return any(pattern.search(text) for pattern in SENSITIVE_UI_ACTION_PATTERNS)


_PYWINAUTO_SPECIAL_KEYS = {
    "{": "{{}",
    "}": "{}}",
    "+": "{+}",
    "^": "{^}",
    "%": "{%}",
    "~": "{~}",
    "(": "{(}",
    ")": "{)}",
    "\n": "{ENTER}",
    "\t": "{TAB}",
}


def _escape_pywinauto_type_keys(text: str) -> str:
    """Escape literal characters so pywinauto.type_keys does not interpret modifiers or braces."""
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n")
    return "".join(_PYWINAUTO_SPECIAL_KEYS.get(ch, ch) for ch in cleaned)


class UiaBackend(Protocol):
    """Protocol over Windows UI Automation (pywinauto or test mock)."""

    def inspect_controls(
        self,
        handle: int,
        max_elements: int = 45,
        control_type: str | None = None,
    ) -> list[dict[str, Any]]: ...

    def click_control(
        self,
        handle: int,
        element_query: str,
        control_type: str | None = None,
        button: str = "tap",
    ) -> dict[str, Any]: ...

    def set_text_control(
        self,
        handle: int,
        element_query: str,
        text: str,
        press_enter: bool = False,
    ) -> dict[str, Any]: ...

    def read_window_text(self, handle: int, max_chars: int = 4000) -> str: ...


_COM_TLS = threading.local()


def _ensure_com_init() -> None:
    if sys.platform != "win32" or getattr(_COM_TLS, "initialized", False):
        return
    try:
        import pythoncom

        pythoncom.CoInitialize()
        _COM_TLS.initialized = True
    except Exception:
        pass


def _virtual_bounds() -> tuple[int, int, int, int]:
    if sys.platform != "win32":
        return (0, 0, 1920, 1080)
    try:
        u = ctypes.windll.user32
        x = int(u.GetSystemMetrics(76))
        y = int(u.GetSystemMetrics(77))
        w = int(u.GetSystemMetrics(78))
        h = int(u.GetSystemMetrics(79))
        if w > 0 and h > 0:
            return (x, y, x + w, y + h)
    except Exception:
        pass
    return (0, 0, 1920, 1080)


class PywinautoUiaBackend:
    """Real Windows UIA backend powered by pywinauto (supports Win32, UWP/Store, Electron)."""

    _SNAPSHOT_TTL_SECONDS = 1.5

    def __init__(self):
        self._snapshot_cache: dict[tuple[int, str], tuple[float, list[tuple[Any, dict[str, Any]]]]] = {}

    def _invalidate_cache(self, handle: int | None = None) -> None:
        if handle is None:
            self._snapshot_cache.clear()
            return
        for key in [k for k in self._snapshot_cache if k[0] == int(handle)]:
            self._snapshot_cache.pop(key, None)

    def _get_window(self, handle: int):
        if sys.platform != "win32":
            raise OSError("Windows UI Automation is only supported on Windows.")
        ensure_dpi_aware()
        _ensure_com_init()
        from pywinauto import Desktop

        desktop = Desktop(backend="uia")
        return desktop.window(handle=int(handle))

    def _iter_elements(self, win, max_scan: int = 2500, control_type: str | None = None, *, handle: int | None = None):
        cache_key = (int(handle), (control_type or "").strip().lower()) if handle is not None else None
        now = time.monotonic()
        if cache_key is not None:
            cached = self._snapshot_cache.get(cache_key)
            if cached is not None and (now - cached[0]) < self._SNAPSHOT_TTL_SECONDS:
                return cached[1]
        controls = []
        descendants = []
        if control_type:
            try:
                descendants = win.descendants(control_type=control_type)
            except Exception:
                descendants = []
        if not descendants:
            try:
                descendants = win.descendants()
            except Exception:
                descendants = []
        for ctrl in descendants[:max_scan]:
            try:
                info = ctrl.element_info
                ctype = str(info.control_type or "")
                name = str(info.name or "").strip()
                aid = str(info.automation_id or "").strip()
                if not name and not aid:
                    continue
                rect = info.rectangle
                width = max(0, int(rect.right - rect.left))
                height = max(0, int(rect.bottom - rect.top))
                if width <= 0 or height <= 0:
                    continue
                controls.append((ctrl, {
                    "name": redact_secrets(name),
                    "control_type": ctype,
                    "automation_id": aid,
                    "center_x": int((rect.left + rect.right) // 2),
                    "center_y": int((rect.top + rect.bottom) // 2),
                    "bounds": {
                        "left": int(rect.left),
                        "top": int(rect.top),
                        "width": width,
                        "height": height,
                    },
                    "enabled": bool(getattr(info, "enabled", True)),
                }))
            except Exception:
                continue
        if cache_key is not None:
            self._snapshot_cache[cache_key] = (now, controls)
        return controls

    def inspect_controls(
        self,
        handle: int,
        max_elements: int = 45,
        control_type: str | None = None,
    ) -> list[dict[str, Any]]:
        win = self._get_window(handle)
        target_type = (control_type or "").strip().lower()
        results: list[dict[str, Any]] = []
        for _, meta in self._iter_elements(
            win,
            control_type=control_type.strip() if control_type else None,
            handle=handle,
        ):
            ctype = meta["control_type"]
            if target_type:
                if ctype.lower() != target_type:
                    continue
            elif ctype not in INTERACTIVE_CONTROL_TYPES:
                continue
            results.append(meta)
            if len(results) >= max_elements:
                break
        return results

    def _find_matching_control(
        self,
        win,
        element_query: str,
        control_type: str | None = None,
        prefer_editable: bool = False,
        _items: list[tuple[Any, dict[str, Any]]] | None = None,
        handle: int | None = None,
    ):
        clean_raw = _clean_ui_query(element_query)
        clean = clean_raw.lower()
        target_type = (control_type or "").strip().lower()
        items = _items if _items is not None else self._iter_elements(
            win,
            control_type=control_type.strip() if control_type else None,
            handle=handle,
        )

        def _matches_type(meta: dict[str, Any]) -> bool:
            return not target_type or meta["control_type"].lower() == target_type

        query_tokens = [
            tok for tok in re.findall(r"[a-z0-9]+", clean)
            if len(tok) >= 2 and tok not in _QUERY_STOP_WORDS
        ]
        scored: list[tuple[tuple[int, ...], Any, dict[str, Any]]] = []
        word_pat = re.compile(r"\b" + re.escape(clean) + r"\b", re.IGNORECASE) if clean else None

        for idx, (ctrl, meta) in enumerate(items):
            if not _matches_type(meta):
                continue
            name_l = meta["name"].lower()
            aid_l = meta["automation_id"].lower()
            if clean and (name_l == clean or aid_l == clean):
                match_rank = 0
            elif word_pat and word_pat.search(meta["name"]):
                match_rank = 1
            elif clean and (clean in name_l or clean in aid_l):
                match_rank = 2
            elif len(query_tokens) >= 2:
                hay_tokens = set(re.findall(r"[a-z0-9]+", f"{name_l} {aid_l}"))
                overlap = sum(1 for tok in query_tokens if tok in hay_tokens)
                if overlap >= max(2, int(len(query_tokens) * 0.65)):
                    match_rank = 3
                else:
                    continue
            else:
                continue

            b = meta.get("bounds") or {}
            vx0, vy0, vx1, vy1 = _virtual_bounds()
            bl = int(b.get("left", vx0 - 1))
            bt = int(b.get("top", vy0 - 1))
            bw = int(b.get("width", 0))
            bh = int(b.get("height", 0))
            on_screen = 0 if (bw >= 4 and bh >= 4 and bl + bw > vx0 and bl < vx1 and bt + bh > vy0 and bt < vy1) else 1
            area = int(b.get("width", 9999)) * int(b.get("height", 9999))
            ctype = meta["control_type"]
            interactive_rank = 0 if ctype in INTERACTIVE_CONTROL_TYPES else (
                1 if ctype in _CLICKABLE_FALLBACK_TYPES else 2
            )
            enabled_rank = 0 if meta.get("enabled", True) else 1
            if prefer_editable:
                edit_tier = 0 if ctype in EDITABLE_CONTROL_TYPES else (
                    1 if ctype in CELL_CONTROL_TYPES else 2
                )
                is_strong = 0 if match_rank <= 2 else 1
                score_key = (enabled_rank, is_strong, edit_tier, match_rank, on_screen, area, idx)
            else:
                score_key = (match_rank, enabled_rank, on_screen, interactive_rank, area, idx)
            scored.append((score_key, ctrl, meta))

        if scored:
            scored.sort(key=lambda item: item[0])
            _, best_ctrl, best_meta = scored[0]
            best_meta = {**best_meta, "match_rank": 0 if best_meta["name"].lower() == clean or best_meta["automation_id"].lower() == clean else (1 if word_pat and word_pat.search(best_meta["name"]) else (2 if clean and (clean in best_meta["name"].lower() or clean in best_meta["automation_id"].lower()) else 3))}
            return best_ctrl, best_meta

        raise LookupError(f"Could not find UI control matching '{element_query}'.")

    @staticmethod
    def _resolve_column_or_label_target(
        items: list[tuple[Any, dict[str, Any]]],
        ctrl: Any,
        meta: dict[str, Any],
    ) -> tuple[Any, dict[str, Any], str | None]:
        """If typing matched a static column HeaderItem or Text label, resolve to its cell/input."""
        ctype = meta.get("control_type", "")
        if ctype in EDITABLE_CONTROL_TYPES or ctype in CELL_CONTROL_TYPES:
            return ctrl, meta, None

        b = meta.get("bounds") or {}
        if not b:
            return ctrl, meta, None
        left = int(b.get("left", 0))
        top = int(b.get("top", 0))
        width = int(b.get("width", 0))
        height = int(b.get("height", 0))
        right = left + width
        bottom = top + height
        cy = top + height / 2.0

        if ctype == "HeaderItem":
            col_candidates: list[tuple[tuple[int, int, int], Any, dict[str, Any]]] = []
            for cand_ctrl, cand_meta in items:
                if not cand_meta.get("enabled", True):
                    continue
                cand_type = cand_meta.get("control_type", "")
                if cand_type not in (EDITABLE_CONTROL_TYPES | CELL_CONTROL_TYPES):
                    continue
                cb = cand_meta.get("bounds") or {}
                ct = int(cb.get("top", 0))
                ccx = int(cand_meta.get("center_x", 0))
                if ct >= bottom - 4 and (left - 6) <= ccx <= (right + 6):
                    type_rank = 0 if cand_type in EDITABLE_CONTROL_TYPES else 1
                    col_candidates.append(((ct - bottom, type_rank, abs(ccx - (left + right) // 2)), cand_ctrl, cand_meta))
            if col_candidates:
                col_candidates.sort(key=lambda item: item[0])
                _, target_ctrl, target_meta = col_candidates[0]
                return target_ctrl, target_meta, meta.get("name") or meta.get("automation_id")

        if ctype == "Text":
            adj_candidates: list[tuple[tuple[int, int], Any, dict[str, Any]]] = []
            for cand_ctrl, cand_meta in items:
                if not cand_meta.get("enabled", True):
                    continue
                if cand_meta.get("control_type", "") not in EDITABLE_CONTROL_TYPES:
                    continue
                cb = cand_meta.get("bounds") or {}
                cl = int(cb.get("left", 0))
                ct = int(cb.get("top", 0))
                ch = int(cb.get("height", 0))
                ccy = ct + ch / 2.0
                # Same horizontal row to the right (e.g. "To: [input]", "Subject: [input]")
                if cl >= right - 12 and abs(ccy - cy) <= max(24, height):
                    adj_candidates.append(((0, cl - right), cand_ctrl, cand_meta))
                # Or immediately below the label within ~90px
                elif ct >= bottom - 4 and (ct - bottom) <= 90 and abs(int(cand_meta.get("center_x", 0)) - (left + right) // 2) <= max(180, width):
                    adj_candidates.append(((1, ct - bottom), cand_ctrl, cand_meta))
            if adj_candidates:
                adj_candidates.sort(key=lambda item: item[0])
                _, target_ctrl, target_meta = adj_candidates[0]
                return target_ctrl, target_meta, meta.get("name") or meta.get("automation_id")

        return ctrl, meta, None

    def find_control_point(
        self,
        handle: int,
        element_query: str,
        control_type: str | None = None,
    ) -> dict[str, Any]:
        win = self._get_window(handle)
        _, meta = self._find_matching_control(win, element_query, control_type, handle=handle)
        return meta

    def click_control(
        self,
        handle: int,
        element_query: str,
        control_type: str | None = None,
        button: str = "tap",
    ) -> dict[str, Any]:
        clean_button = normalize_click_button(button)
        win = self._get_window(handle)
        ctrl, meta = self._find_matching_control(win, element_query, control_type, handle=handle)
        if not meta.get("enabled", True):
            raise RuntimeError(f"UI element '{meta['name'] or meta['automation_id']}' is disabled.")

        label = meta["name"] or meta["automation_id"]
        if is_sensitive_ui_label(label) and not is_tool_approved():
            raise ApprovalRequiredError(
                f"Clicking sensitive UI control '{label}' requires explicit user confirmation."
            )

        try:
            ctrl.scroll_into_view()
        except Exception:
            pass

        # Explicit secondary/context-menu or double-tap skips select()/invoke() and dispatches
        # directly via pywinauto click_input() (which respects SM_SWAPBUTTON internally).
        if clean_button == "right":
            ctrl.click_input(button="right")
            self._invalidate_cache(handle)
            return {"clicked_element": label, "button": clean_button, **meta}
        if clean_button == "double":
            ctrl.click_input(button="left", double=True)
            self._invalidate_cache(handle)
            return {"clicked_element": label, "button": clean_button, **meta}

        ctype = meta.get("control_type", "")
        activated = False
        # Call select() for standard selection items, invoke() for buttons/menus, AND
        # always perform a real click_input() for web/table rows (DataItem/ListItem/Text/Custom)
        # because UIA select() only highlights Gmail rows without opening them.
        always_click_types = {"TabItem", "Hyperlink", "ToggleButton", "DataItem", "ListItem", "TreeItem", "Text", "Group", "Custom", "Row"}

        if ctype in {"TabItem", "RadioButton", "ListItem", "TreeItem"}:
            try:
                ctrl.select()
                activated = True
            except Exception:
                activated = False

        if not activated and ctype in {"Button", "MenuItem", "SplitButton"}:
            try:
                ctrl.invoke()
                activated = True
            except Exception:
                activated = False

        if not activated or ctype in always_click_types:
            try:
                ctrl.click_input()
                activated = True
            except Exception:
                if not activated:
                    raise
        self._invalidate_cache(handle)
        return {"clicked_element": label, "button": clean_button, **meta}

    def set_text_control(
        self,
        handle: int,
        element_query: str,
        text: str,
        press_enter: bool = False,
    ) -> dict[str, Any]:
        escaped_text = _escape_pywinauto_type_keys(text)
        win = self._get_window(handle)
        query = (element_query or "").strip()
        items = self._iter_elements(win, handle=handle)
        resolved_from_label: str | None = None

        if not query or query.lower() == "active":
            # Prefer whichever editable control or cell actually has keyboard focus
            # (prevents accidentally overwriting browser address bars).
            ctrl = None
            meta = {"name": "active", "control_type": "Edit", "automation_id": ""}
            for c, m in items:
                if m["control_type"] in (EDITABLE_CONTROL_TYPES | CELL_CONTROL_TYPES) and m["enabled"]:
                    try:
                        if c.has_keyboard_focus():
                            ctrl, meta = c, m
                            break
                    except Exception:
                        continue
            if ctrl is None:
                for c, m in items:
                    if m["control_type"] in EDITABLE_CONTROL_TYPES and m["enabled"]:
                        ctrl, meta = c, m
                        break
            if ctrl is None:
                win.set_focus()
                win.type_keys(escaped_text, with_spaces=True, pause=0.01)
                if press_enter:
                    win.type_keys("{ENTER}")
                return {"typed_into": "active_window", "chars": len(text), "pressed_enter": press_enter}
        else:
            ctrl, meta = self._find_matching_control(win, query, prefer_editable=True, _items=items)
            ctrl, meta, resolved_from_label = self._resolve_column_or_label_target(items, ctrl, meta)

        ctype = meta.get("control_type", "")
        is_spreadsheet_cell = ctype in CELL_CONTROL_TYPES or ctype == "Custom"
        used_direct_edit = False

        if ctype in {"Edit", "ComboBox"}:
            try:
                ctrl.set_focus()
                ctrl.set_edit_text(text)
                used_direct_edit = True
                # Verify readback when exposed; Chromium/Electron fields can ignore ValuePattern silently.
                try:
                    readback = str(ctrl.window_text() or "")
                    if text.strip() and text.strip() not in readback:
                        used_direct_edit = False
                except Exception:
                    pass
            except Exception:
                used_direct_edit = False

        if not used_direct_edit:
            ctrl.click_input()
            time.sleep(0.06)
            # Never send Ctrl+A + Backspace inside spreadsheet/list cells (selects & clears entire sheet).
            if not is_spreadsheet_cell:
                ctrl.type_keys("^a{BACKSPACE}", pause=0.01)
            ctrl.type_keys(escaped_text, with_spaces=True, pause=0.01)

        if press_enter:
            ctrl.type_keys("{ENTER}")
        self._invalidate_cache(handle)
        result: dict[str, Any] = {
            "typed_into": meta["name"] or meta["automation_id"],
            "control_type": ctype,
            "chars": len(text),
            "pressed_enter": press_enter,
        }
        if resolved_from_label:
            result["resolved_from_label"] = resolved_from_label
        return result

    def read_window_text(self, handle: int, max_chars: int = 4000) -> str:
        win = self._get_window(handle)
        chunks: list[str] = []
        for ctrl, meta in self._iter_elements(win, max_scan=260):
            text_val = ""
            if meta["control_type"] in {"Edit", "Document"}:
                try:
                    text_val = str(ctrl.window_text() or "").strip()
                except Exception:
                    text_val = ""
            label = text_val or meta["name"]
            if label and label not in chunks:
                chunks.append(label)
            if sum(len(c) + 1 for c in chunks) >= max_chars:
                break
        return redact_secrets("\n".join(chunks))[:max_chars]


class UiaToolkit:
    """Semantic Windows UI Automation controller for Win32, UWP/Store, and Electron apps."""

    def __init__(
        self,
        window_toolkit: WindowToolkit | None = None,
        backend: UiaBackend | None = None,
        visual_clicker: Callable[[str], dict[str, Any]] | None = None,
    ):
        self.window_toolkit = window_toolkit or WindowToolkit()
        self.backend = backend or PywinautoUiaBackend()
        self.visual_clicker = visual_clicker

    def _resolve_safe_window(self, window_title: str) -> dict[str, Any]:
        win = self.window_toolkit._find_matching_window(window_title)
        if win.get("is_sensitive") or is_sensitive_window_title(str(win.get("raw_title", ""))):
            raise PermissionError(
                f"UI automation blocked for sensitive window '{win.get('title', 'protected')}'."
            )
        return win

    def inspect_app_ui(
        self,
        window_title: str,
        max_elements: int = 45,
        control_type: str | None = None,
    ) -> dict[str, Any]:
        if isinstance(max_elements, bool) or not isinstance(max_elements, int) or not (1 <= max_elements <= 100):
            raise ValueError("max_elements must be between 1 and 100.")
        win = self._resolve_safe_window(window_title)
        elements = self.backend.inspect_controls(
            int(win["handle"]),
            max_elements=max_elements,
            control_type=control_type,
        )
        return {
            "window": win["title"],
            "handle": win["handle"],
            "element_count": len(elements),
            "elements": elements,
        }

    def ui_click(
        self,
        window_title: str,
        element_name: str,
        control_type: str | None = None,
        button: str = "tap",
    ) -> dict[str, Any]:
        if not isinstance(element_name, str) or not element_name.strip():
            raise ValueError("element_name cannot be empty.")
        clean_button = normalize_click_button(button)
        win = self._resolve_safe_window(window_title)
        if is_sensitive_ui_label(element_name) and not is_tool_approved():
            raise ApprovalRequiredError(
                f"Clicking sensitive UI control '{element_name.strip()}' requires explicit user confirmation."
            )
        self.window_toolkit.backend.focus_handle(int(win["handle"]))
        time.sleep(0.12)
        if clean_button == "tap":
            res = self.backend.click_control(int(win["handle"]), element_name.strip(), control_type)
        else:
            res = self.backend.click_control(int(win["handle"]), element_name.strip(), control_type, button=clean_button)
        return {"window": win["title"], "button": clean_button, **res}

    def ui_type(
        self,
        window_title: str,
        text: str,
        element_name: str = "active",
        press_enter: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(text, str) or not text:
            raise ValueError("text cannot be empty.")
        if len(text) > 2000:
            raise ValueError("text exceeds 2000 character safety cap.")
        win = self._resolve_safe_window(window_title)
        clean_el = (element_name or "active").strip()
        # Require explicit user confirmation before pressing Enter to SEND inside messaging/mail apps
        # (searching chats/contacts stays frictionless!).
        if press_enter and not is_tool_approved() and "search" not in clean_el.lower():
            win_low = str(win.get("title") or "").lower()
            if any(tok in win_low for tok in ("whatsapp", "gmail", "outlook", "discord", "slack", "telegram", "instagram", "messenger", "teams", "messages")):
                raise ApprovalRequiredError(
                    f"Sending message '{text[:60]}' in '{win['title']}' requires explicit user confirmation."
                )
        self.window_toolkit.backend.focus_handle(int(win["handle"]))
        time.sleep(0.12)
        res = self.backend.set_text_control(
            int(win["handle"]),
            clean_el,
            text,
            press_enter=bool(press_enter),
        )
        return {"window": win["title"], **res}

    def ui_read_text(self, window_title: str, max_chars: int = 4000) -> dict[str, Any]:
        if isinstance(max_chars, bool) or not isinstance(max_chars, int) or not (100 <= max_chars <= 20000):
            raise ValueError("max_chars must be between 100 and 20000.")
        win = self._resolve_safe_window(window_title)
        res = self.backend.read_window_text(int(win["handle"]), max_chars=max_chars)
        return {"window": win["title"], "content": res}

    def find_foreground_element(self, query: str) -> dict[str, Any] | None:
        """Locate a visible clickable element/text in the current foreground window via UIA (pixel-exact, offline)."""
        if not isinstance(query, str) or not query.strip():
            return None
        find_fn = getattr(self.backend, "find_control_point", None)
        if not callable(find_fn):
            return None
        import ctypes

        if sys.platform != "win32":
            return None
        hwnd = int(ctypes.windll.user32.GetForegroundWindow() or 0)
        if hwnd <= 0:
            return None
        buf_len = int(ctypes.windll.user32.GetWindowTextLengthW(hwnd) or 0)
        title = ""
        if buf_len > 0:
            buf = ctypes.create_unicode_buffer(buf_len + 1)
            ctypes.windll.user32.GetWindowTextW(hwnd, buf, buf_len + 1)
            title = buf.value.strip()
        if title and is_sensitive_window_title(title):
            return None
        try:
            return find_fn(hwnd, query.strip(), None)
        except Exception:
            return None

    def list_foreground_elements(self, max_elements: int = 35) -> list[dict[str, Any]]:
        """Return cached interactive UIA elements from the foreground window for 1-call Set-of-Mark grounding."""
        if sys.platform != "win32":
            return []
        inspect_fn = getattr(self.backend, "inspect_controls", None)
        if not callable(inspect_fn):
            return []
        hwnd = int(ctypes.windll.user32.GetForegroundWindow() or 0)
        if hwnd <= 0:
            return []
        buf_len = int(ctypes.windll.user32.GetWindowTextLengthW(hwnd) or 0)
        title = ""
        if buf_len > 0:
            buf = ctypes.create_unicode_buffer(buf_len + 1)
            ctypes.windll.user32.GetWindowTextW(hwnd, buf, buf_len + 1)
            title = buf.value.strip()
        if title and is_sensitive_window_title(title):
            return []
        try:
            return list(inspect_fn(hwnd, max_elements=max(1, min(60, int(max_elements))), control_type=None))
        except Exception:
            return []

    def navigate_menu_path(
        self,
        window_title: str,
        menu_path: list[str],
        control_type: str | None = None,
    ) -> dict[str, Any]:
        """Walk nested UI menus/dialogs step-by-step in one call while enforcing sensitive-control guardrails."""
        if not isinstance(menu_path, list) or not (1 <= len(menu_path) <= 6):
            raise ValueError("menu_path must contain between 1 and 6 non-empty labels.")
        clean_steps: list[str] = []
        for step in menu_path:
            if not isinstance(step, str) or not step.strip():
                raise ValueError("Each menu_path step must be a non-empty string.")
            clean_step = step.strip()
            if is_sensitive_ui_label(clean_step) and not is_tool_approved():
                raise ApprovalRequiredError(
                    f"Navigating to sensitive UI control '{clean_step}' requires explicit user confirmation."
                )
            clean_steps.append(clean_step)

        win = self._resolve_safe_window(window_title)
        handle = int(win["handle"])
        self.window_toolkit.backend.focus_handle(handle)
        time.sleep(0.12)

        clicked_steps: list[dict[str, Any]] = []
        for idx, step in enumerate(clean_steps):
            try:
                res = self.backend.click_control(handle, step, control_type)
                clicked_steps.append({"step": step, "method": "uia", **res})
            except LookupError:
                if self.visual_clicker is None:
                    raise
                vis_res = self.visual_clicker(step)
                clicked_steps.append({"step": step, "method": "visual_fallback", **vis_res})
            if idx + 1 < len(clean_steps):
                time.sleep(0.18)

        return {
            "window": win["title"],
            "handle": handle,
            "steps_completed": len(clicked_steps),
            "clicked_path": [s["step"] for s in clicked_steps],
            "details": clicked_steps,
        }
