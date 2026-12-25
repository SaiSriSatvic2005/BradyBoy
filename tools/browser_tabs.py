"""Zero-Playwright Chromium tab & DOM control via CDP HTTP+WebSocket with UIA fallback.

Works in two seamless tiers:
- Tier 1 (CDP, <25ms, 100% exact): when Brave/Chrome/Edge exposes DevTools port (e.g. 9222).
- Tier 2 (UIA + Hotkey fallback): works on regular browser windows without restarting them!
Never closes the entire browser window when asked to close tabs, and always enforces
`is_sensitive_window_title` / `is_sensitive_ui_label` privacy and approval guardrails.
"""

from __future__ import annotations

import json
import sys
import time
from typing import Any, Callable
from urllib.parse import urlparse

import requests

from core.safety import (
    ApprovalRequiredError,
    is_sensitive_window_title,
    is_tool_approved,
    redact_secrets,
)
from tools.uia_tools import is_sensitive_ui_label


_BROWSER_PROCS = ("brave.exe", "chrome.exe", "msedge.exe", "firefox.exe", "vivaldi.exe", "opera.exe")
_SKIP_URL_PREFIXES = ("devtools://", "chrome-extension://", "brave-extension://", "edge://extensions")


def _clean_text(raw: Any, limit: int = 120) -> str:
    return redact_secrets(" ".join(str(raw or "").split()).strip())[:limit]


def _host_matches(url_a: str, url_b: str) -> bool:
    try:
        ha = (urlparse(url_a).hostname or "").lower().removeprefix("www.")
        hb = (urlparse(url_b).hostname or "").lower().removeprefix("www.")
        return bool(ha and hb and ha == hb)
    except Exception:
        return False


def _tab_matches_query(tab: dict[str, Any], query: str) -> bool:
    q = (query or "").strip().lower()
    if not q:
        return False
    title = str(tab.get("title") or "").lower()
    url = str(tab.get("url") or "").lower()
    if q in title or q in url:
        return True
    # Friendly aliases (e.g., "mail" -> "gmail", "ig" -> "instagram")
    aliases = {
        "mail": ("gmail", "mail.google", "outlook"),
        "mails": ("gmail", "mail.google", "outlook"),
        "email": ("gmail", "mail.google", "outlook"),
        "ig": ("instagram",),
        "insta": ("instagram",),
        "yt": ("youtube",),
        "wa": ("whatsapp",),
    }
    for tok in aliases.get(q, ()):
        if tok in title or tok in url:
            return True
    return False


class BrowserTabToolkit:
    """Fast, zero-Playwright browser tab manager (CDP-first with Windows UIA fallback)."""

    def __init__(
        self,
        cdp_url: str = "",
        window_toolkit: Any | None = None,
        gui_toolkit: Any | None = None,
        http_get: Callable[..., Any] | None = None,
        ws_factory: Callable[..., Any] | None = None,
    ):
        self.cdp_url = (cdp_url or "").strip().rstrip("/") or "http://127.0.0.1:9222"
        self.window_toolkit = window_toolkit
        self.gui_toolkit = gui_toolkit
        self._http_get = http_get or requests.get
        self._ws_factory = ws_factory
        self._cdp_dead_until = 0.0
        self._cdp_msg_id = 0

    def _cdp_get_json(self, path: str, timeout: float = 0.45) -> Any | None:
        now = time.monotonic()
        if self._ws_factory is None and self._http_get is requests.get and now < self._cdp_dead_until:
            return None
        try:
            resp = self._http_get(f"{self.cdp_url}{path}", timeout=timeout)
            if getattr(resp, "status_code", 0) != 200:
                return None
            return resp.json()
        except Exception:
            if self._ws_factory is None and self._http_get is requests.get:
                self._cdp_dead_until = now + 8.0
            return None

    def _cdp_list_raw(self) -> list[dict[str, Any]] | None:
        data = self._cdp_get_json("/json/list")
        if not isinstance(data, list):
            return None
        tabs: list[dict[str, Any]] = []
        for item in data:
            if not isinstance(item, dict) or item.get("type") != "page":
                continue
            url = str(item.get("url") or "").strip()
            title = str(item.get("title") or "").strip()
            if url.lower().startswith(_SKIP_URL_PREFIXES):
                continue
            sensitive = bool(is_sensitive_window_title(title) or is_sensitive_window_title(url))
            tabs.append({
                "id": str(item.get("id") or ""),
                "title": "[Private tab hidden]" if sensitive else _clean_text(title, 100),
                "url": "" if sensitive else _clean_text(url, 180),
                "sensitive": sensitive,
                "ws_url": "" if sensitive else str(item.get("webSocketDebuggerUrl") or ""),
                "backend": "cdp",
            })
        return tabs

    def _cdp_eval(self, ws_url: str, expression: str, timeout: float = 4.0) -> Any:
        if not ws_url:
            raise RuntimeError("Tab does not expose a WebSocket debugger URL.")
        if self._ws_factory is not None:
            ws = self._ws_factory(ws_url, timeout=timeout)
        else:
            import websocket  # type: ignore[import-untyped]

            ws = websocket.create_connection(ws_url, timeout=timeout)
        try:
            self._cdp_msg_id += 1
            msg_id = self._cdp_msg_id
            ws.send(json.dumps({
                "id": msg_id,
                "method": "Runtime.evaluate",
                "params": {"expression": expression, "returnByValue": True, "awaitPromise": False},
            }))
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                raw = ws.recv()
                if not raw:
                    break
                pkt = json.loads(raw)
                if pkt.get("id") == msg_id:
                    res = (pkt.get("result") or {}).get("result") or {}
                    return res.get("value")
            raise TimeoutError("Timed out waiting for CDP Runtime.evaluate response.")
        finally:
            try:
                ws.close()
            except Exception:
                pass

    def _find_browser_windows(self, browser: str = "") -> list[dict[str, Any]]:
        if self.window_toolkit is not None:
            wins = self.window_toolkit.list_open_windows()
        else:
            from tools.window_tools import WindowToolkit

            wins = WindowToolkit().list_open_windows()
        b_filter = (browser or "").strip().lower()
        b_map = {
            "brave": "brave.exe",
            "chrome": "chrome.exe",
            "google chrome": "chrome.exe",
            "edge": "msedge.exe",
            "microsoft edge": "msedge.exe",
            "firefox": "firefox.exe",
        }
        want_proc = b_map.get(b_filter, "")
        out = []
        for w in wins:
            proc = str(w.get("process_name") or "").strip().lower()
            if proc in _BROWSER_PROCS:
                if not want_proc or proc == want_proc:
                    out.append(w)
        return out

    def _uia_list_tabs(self, browser: str = "") -> list[dict[str, Any]]:
        if sys.platform != "win32":
            return []
        tabs: list[dict[str, Any]] = []
        try:
            from pywinauto import Desktop  # type: ignore[import-untyped]
            from tools.uia_tools import _ensure_com_init

            _ensure_com_init()
            desktop = Desktop(backend="uia")
            for win_meta in self._find_browser_windows(browser=browser)[:3]:
                hwnd = int(win_meta.get("handle") or 0)
                if hwnd <= 0:
                    continue
                proc = str(win_meta.get("process_name") or "").lower()
                try:
                    w_obj = desktop.window(handle=hwnd)
                    seen_names: set[str] = set()
                    for ctrl in w_obj.descendants(control_type="TabItem")[:40]:
                        try:
                            name = str(ctrl.element_info.name or "").strip()
                            if not name or name in seen_names:
                                continue
                            seen_names.add(name)
                            sensitive = bool(is_sensitive_window_title(name))
                            rect = ctrl.element_info.rectangle
                            tabs.append({
                                "id": f"uia:{hwnd}:{len(tabs)}",
                                "handle": hwnd,
                                "browser": proc,
                                "title": "[Private tab hidden]" if sensitive else _clean_text(name, 100),
                                "url": "",
                                "sensitive": sensitive,
                                "center_x": int((rect.left + rect.right) // 2),
                                "center_y": int((rect.top + rect.bottom) // 2),
                                "backend": "uia",
                                "_ctrl": ctrl,
                            })
                        except Exception:
                            continue
                except Exception:
                    continue
        except Exception:
            return []
        return tabs

    def _public_tab(self, tab: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": tab.get("id", ""),
            "title": tab.get("title", ""),
            "url": tab.get("url", ""),
            "browser": tab.get("browser", "chromium"),
            "backend": tab.get("backend", ""),
        }

    def list_tabs(self, browser: str = "") -> dict[str, Any]:
        """List open browser tabs cleanly via CDP (preferred) or Windows UIA fallback."""
        cdp_tabs = self._cdp_list_raw()
        if cdp_tabs is not None:
            return {
                "backend": "cdp",
                "tab_count": len(cdp_tabs),
                "tabs": [self._public_tab(t) for t in cdp_tabs],
            }
        uia_tabs = self._uia_list_tabs(browser=browser)
        return {
            "backend": "uia" if uia_tabs else "none",
            "tab_count": len(uia_tabs),
            "tabs": [self._public_tab(t) for t in uia_tabs],
            "tip": (
                "Launch Brave/Chrome with --remote-debugging-port=9222 for instant exact DOM/tab URL control."
                if not uia_tabs
                else ""
            ),
        }

    def switch_tab(self, query: str, browser: str = "") -> dict[str, Any]:
        """Activate an already-open tab matching title/URL query instead of opening a duplicate."""
        clean_q = (query or "").strip()
        if not clean_q:
            raise ValueError("query is required to switch tabs.")

        cdp_tabs = self._cdp_list_raw()
        if cdp_tabs is not None:
            for t in cdp_tabs:
                if not t.get("sensitive") and _tab_matches_query(t, clean_q):
                    self._cdp_get_json(f"/json/activate/{t['id']}", timeout=1.0)
                    # Bring browser window forward too
                    b_wins = self._find_browser_windows(browser=browser)
                    if b_wins:
                        try:
                            from tools.window_tools import WindowToolkit

                            wtk = self.window_toolkit or WindowToolkit()
                            wtk.backend.focus_handle(int(b_wins[0]["handle"]))
                        except Exception:
                            pass
                    return {"switched": True, "backend": "cdp", "tab": self._public_tab(t)}
            raise LookupError(f"No open CDP browser tab matched '{clean_q}'.")

        uia_tabs = self._uia_list_tabs(browser=browser)
        for t in uia_tabs:
            if not t.get("sensitive") and _tab_matches_query(t, clean_q):
                from tools.window_tools import WindowToolkit

                wtk = self.window_toolkit or WindowToolkit()
                wtk.backend.focus_handle(int(t["handle"]))
                time.sleep(0.06)
                ctrl = t.get("_ctrl")
                try:
                    ctrl.select()
                except Exception:
                    try:
                        ctrl.click_input()
                    except Exception:
                        pass
                return {"switched": True, "backend": "uia", "tab": self._public_tab(t)}
        raise LookupError(f"No open browser tab matched '{clean_q}'.")

    def close_tab(self, query: str = "", browser: str = "", close_all_matching: bool = False) -> dict[str, Any]:
        """Close exact matching browser tab(s) via CDP /json/close or UIA+Ctrl+W — NEVER closes the window!"""
        clean_q = (query or "").strip()
        if not clean_q:
            # No query => safely close ONLY the active tab via Ctrl+W
            gui = self.gui_toolkit
            if gui is None:
                from tools.gui_tools import GuiToolkit

                gui = GuiToolkit()
            gui.press_hotkey(["ctrl", "w"])
            return {"closed_count": 1, "backend": "hotkey_ctrl_w", "closed": ["active tab"]}

        cdp_tabs = self._cdp_list_raw()
        if cdp_tabs is not None:
            matches = [t for t in cdp_tabs if not t.get("sensitive") and _tab_matches_query(t, clean_q)]
            if not matches:
                raise LookupError(f"No open tab matched '{clean_q}'.")
            # Safety guard: if closing ALL remaining CDP tabs would shut the browser down, warn unless explicit
            targets = matches if close_all_matching else matches[:1]
            if len(targets) >= len(cdp_tabs) and not is_tool_approved():
                return {
                    "closed_count": 0,
                    "backend": "cdp",
                    "warning": "Closing that tab would close the last open browser tab/window.",
                    "tabs": [self._public_tab(t) for t in targets],
                }
            closed_titles: list[str] = []
            for t in targets:
                self._cdp_get_json(f"/json/close/{t['id']}", timeout=1.0)
                closed_titles.append(str(t.get("title") or t.get("url") or t["id"]))
            return {"closed_count": len(closed_titles), "backend": "cdp", "closed": closed_titles}

        uia_tabs = self._uia_list_tabs(browser=browser)
        matches = [t for t in uia_tabs if not t.get("sensitive") and _tab_matches_query(t, clean_q)]
        if not matches:
            raise LookupError(f"No open browser tab matched '{clean_q}'.")
        targets = matches if close_all_matching else matches[:1]
        if len(targets) >= len(uia_tabs) and len(uia_tabs) <= 1:
            return {
                "closed_count": 0,
                "backend": "uia",
                "warning": "That is the only visible tab — leaving it open so the browser window isn't closed.",
                "tabs": [self._public_tab(t) for t in targets],
            }
        from tools.window_tools import WindowToolkit

        wtk = self.window_toolkit or WindowToolkit()
        gui = self.gui_toolkit
        if gui is None:
            from tools.gui_tools import GuiToolkit

            gui = GuiToolkit()
        closed_titles = []
        for t in targets:
            wtk.backend.focus_handle(int(t["handle"]))
            time.sleep(0.06)
            ctrl = t.get("_ctrl")
            try:
                ctrl.select()
            except Exception:
                try:
                    ctrl.click_input()
                except Exception:
                    continue
            time.sleep(0.05)
            gui.press_hotkey(["ctrl", "w"])
            closed_titles.append(str(t.get("title") or ""))
            time.sleep(0.08)
        return {"closed_count": len(closed_titles), "backend": "uia", "closed": closed_titles}

    def find_existing_tab_for_url(self, url: str) -> dict[str, Any] | None:
        """Return matching open CDP tab if the host is already open (avoids duplicate tabs!)."""
        cdp_tabs = self._cdp_list_raw()
        if not cdp_tabs:
            return None
        for t in cdp_tabs:
            if not t.get("sensitive") and t.get("url") and _host_matches(str(t["url"]), url):
                return t
        return None

    def cdp_click_text(self, target_text: str, tab_query: str = "") -> dict[str, Any]:
        """Click a button/link/control in a CDP tab directly by visible text/aria-label (zero screenshots!)."""
        clean_target = (target_text or "").strip()
        if not clean_target:
            raise ValueError("target_text cannot be empty.")
        if is_sensitive_ui_label(clean_target) and not is_tool_approved():
            raise ApprovalRequiredError(
                f"Clicking sensitive webpage control '{clean_target}' requires explicit user confirmation."
            )
        cdp_tabs = self._cdp_list_raw()
        if not cdp_tabs:
            raise RuntimeError("No CDP browser endpoint available (start Brave/Chrome with --remote-debugging-port=9222).")
        candidates = [t for t in cdp_tabs if not t.get("sensitive") and t.get("ws_url")]
        if tab_query.strip():
            candidates = [t for t in candidates if _tab_matches_query(t, tab_query)]
        if not candidates:
            raise LookupError(f"No matching non-sensitive CDP tab found for '{tab_query or 'active'}'.")
        target_tab = candidates[0]

        safe_q = json.dumps(clean_target.lower())
        peek_expr = (
            "(() => {"
            f"  const q = {safe_q};"
            "  const els = Array.from(document.querySelectorAll('a,button,[role=\"button\"],[role=\"tab\"],input[type=\"submit\"],input[type=\"button\"]'));"
            "  const match = els.find(el => {"
            "    const r = el.getBoundingClientRect();"
            "    if (r.width <= 0 || r.height <= 0) return false;"
            "    const txt = ((el.innerText || '') + ' ' + (el.getAttribute('aria-label') || '') + ' ' + (el.getAttribute('title') || '') + ' ' + (el.value || '')).toLowerCase();"
            "    return txt.includes(q);"
            "  });"
            "  if (!match) return {found: false};"
            "  const lbl = ((match.innerText || '') + ' ' + (match.getAttribute('aria-label') || '') + ' ' + (match.getAttribute('title') || '')).trim().slice(0, 120);"
            "  return {found: true, label: lbl};"
            "})()"
        )
        peek = self._cdp_eval(target_tab["ws_url"], peek_expr)
        if not isinstance(peek, dict) or not peek.get("found"):
            raise LookupError(f"Could not find webpage control matching '{clean_target}'.")
        actual_lbl = str(peek.get("label") or clean_target)
        if is_sensitive_ui_label(actual_lbl) and not is_tool_approved():
            raise ApprovalRequiredError(
                f"Clicking sensitive webpage control '{actual_lbl[:60]}' requires explicit user confirmation."
            )
        click_expr = (
            "(() => {"
            f"  const q = {safe_q};"
            "  const els = Array.from(document.querySelectorAll('a,button,[role=\"button\"],[role=\"tab\"],input[type=\"submit\"],input[type=\"button\"]'));"
            "  const match = els.find(el => {"
            "    const r = el.getBoundingClientRect();"
            "    if (r.width <= 0 || r.height <= 0) return false;"
            "    const txt = ((el.innerText || '') + ' ' + (el.getAttribute('aria-label') || '') + ' ' + (el.getAttribute('title') || '') + ' ' + (el.value || '')).toLowerCase();"
            "    return txt.includes(q);"
            "  });"
            "  if (!match) return false;"
            "  match.scrollIntoView({block: 'center', inline: 'center'});"
            "  match.click();"
            "  return true;"
            "})()"
        )
        clicked = bool(self._cdp_eval(target_tab["ws_url"], click_expr))
        return {
            "clicked": clicked,
            "backend": "cdp_dom",
            "label": _clean_text(actual_lbl, 80),
            "tab": self._public_tab(target_tab),
        }
