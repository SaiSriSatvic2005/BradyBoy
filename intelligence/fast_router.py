from datetime import datetime
import re
from typing import Any

from core.agent import AgentTurnResult
from core.safety import redact_secrets


class FastLocalRouter:
    """
    Sub-50 ms deterministic voice/command fast-path router.
    Executes clear local intents (time/date, exact volume/brightness/mute, single app launch,
    window focus/tile/snap, media hotkeys) directly via Brady's ToolExecutor without an LLM round-trip.
    """

    _TRAILING_PUNCT_RE = re.compile(r"[.!?]+$")
    _VOL_PCT_RE = re.compile(
        r"^(?:please\s+)?(?:set\s+)?(?:the\s+)?(?:system\s+|master\s+|pc\s+)?volume\s+(?:to\s+|at\s+)?(\d{1,3})\s*(?:%|percent)?$",
        re.IGNORECASE,
    )
    _BRIGHT_PCT_RE = re.compile(
        r"^(?:please\s+)?(?:set\s+)?(?:the\s+)?(?:screen\s+|display\s+)?brightness\s+(?:to\s+|at\s+)?(\d{1,3})\s*(?:%|percent)?$",
        re.IGNORECASE,
    )
    _TILE_RE = re.compile(
        r"^(?:please\s+)?tile\s+(.+?)\s+and\s+(.+?)(?:\s+side\s*[- ]by\s*[- ]side)?$",
        re.IGNORECASE,
    )
    _SNAP_RE = re.compile(
        r"^(?:please\s+)?(?:snap|move|put)\s+(.+?)\s+(?:to\s+the\s+|on\s+the\s+)?(left|right|top|bottom)$",
        re.IGNORECASE,
    )
    _WIN_ACT_RE = re.compile(
        r"^(?:please\s+)?(focus|switch to|show|minimize|maximize|restore)\s+([a-zA-Z0-9 ._-]{2,40})$",
        re.IGNORECASE,
    )
    _LAUNCH_RE = re.compile(
        r"^(?:please\s+)?(?:open|launch|start)\s+([a-zA-Z0-9 ._-]{2,32})$",
        re.IGNORECASE,
    )

    def __init__(self, brain: Any):
        self.brain = brain

    def try_execute(self, command_text: str) -> AgentTurnResult | None:
        raw = (command_text or "").strip()
        if not raw or len(raw) > 120:
            return None

        cleaned = self._TRAILING_PUNCT_RE.sub("", raw).strip()
        lowered = cleaned.lower()

        # Skip multi-step compound prompts so the planner LLM handles them completely
        # (Allow browser-URL phrases like "go to Brave browser and open my Gmail" via route 0 below.)
        browser_open = self._try_open_url_in_browser(cleaned, raw)
        if browser_open is not None:
            return browser_open

        if any(sep in lowered for sep in (" then ", " after ", " also ", " because ", " if ", " in chrome", " in edge")):
            return None

        # 0b. Exact Volume % & Brightness % (zero-token, instant OS API!)
        vol_match = self._VOL_PCT_RE.match(cleaned)
        if vol_match:
            lvl = max(0, min(100, int(vol_match.group(1))))
            args = {"level": lvl}
            res = self.brain.executor.execute("set_volume", args, approved=False)
            if res.get("success"):
                return self._finish(raw, f"Set volume to {lvl}%.", "set_volume", args, res)

        bright_match = self._BRIGHT_PCT_RE.match(cleaned)
        if bright_match:
            lvl = max(0, min(100, int(bright_match.group(1))))
            args = {"level": lvl}
            res = self.brain.executor.execute("set_brightness", args, approved=False)
            if res.get("success"):
                return self._finish(raw, f"Set brightness to {lvl}%.", "set_brightness", args, res)

        if lowered in {"mute", "mute volume", "mute audio"}:
            res = self.brain.executor.execute("set_mute", {"muted": True}, approved=False)
            if res.get("success"):
                return self._finish(raw, "Muted audio.", "set_mute", {"muted": True}, res)
        if lowered in {"unmute", "unmute volume", "unmute audio"}:
            res = self.brain.executor.execute("set_mute", {"muted": False}, approved=False)
            if res.get("success"):
                return self._finish(raw, "Unmuted audio.", "set_mute", {"muted": False}, res)

        # 1. Time / Date
        if lowered in {
            "what time is it",
            "what's the time",
            "whats the time",
            "current time",
            "tell me the time",
            "time",
        }:
            res = self.brain.executor.execute("get_time", {}, approved=False)
            if res.get("success"):
                now_str = str(res["result"])
                return self._finish(raw, f"It's {now_str}.", "get_time", {}, res)

        if lowered in {"what is today's date", "what's the date", "todays date", "today's date", "date"}:
            today = datetime.now().strftime("%A, %B %d, %Y")
            return self._finish(raw, f"Today is {today}.", "get_time", {}, {"success": True, "result": today})

        if lowered in {"mute", "mute audio", "mute sound"}:
            res = self.brain.executor.execute("set_mute", {"muted": True}, approved=False)
            if res.get("success"):
                return self._finish(raw, "Muted audio.", "set_mute", {"muted": True}, res)
        if lowered in {"unmute", "unmute audio", "unmute sound"}:
            res = self.brain.executor.execute("set_mute", {"muted": False}, approved=False)
            if res.get("success"):
                return self._finish(raw, "Unmuted audio.", "set_mute", {"muted": False}, res)

        # 1b. Instant zero-token scrolling (DPI-aware WHEEL_DELTA steps inside foreground window)
        scroll_map: dict[str, tuple[str, dict[str, Any], str]] = {
            "scroll down": ("gui_scroll", {"clicks": -5}, "Scrolled down."),
            "scroll down a bit": ("gui_scroll", {"clicks": -3}, "Scrolled down slightly."),
            "scroll down slightly": ("gui_scroll", {"clicks": -3}, "Scrolled down slightly."),
            "scroll down more": ("gui_scroll", {"clicks": -10}, "Scrolled down more."),
            "scroll down a lot": ("gui_scroll", {"clicks": -12}, "Scrolled down."),
            "keep scrolling down": ("gui_scroll", {"clicks": -8}, "Scrolled down."),
            "scroll up": ("gui_scroll", {"clicks": 5}, "Scrolled up."),
            "scroll up a bit": ("gui_scroll", {"clicks": 3}, "Scrolled up slightly."),
            "scroll up slightly": ("gui_scroll", {"clicks": 3}, "Scrolled up slightly."),
            "scroll up more": ("gui_scroll", {"clicks": 10}, "Scrolled up more."),
            "scroll up a lot": ("gui_scroll", {"clicks": 12}, "Scrolled up."),
            "keep scrolling up": ("gui_scroll", {"clicks": 8}, "Scrolled up."),
            "page down": ("gui_hotkey", {"keys": ["pagedown"]}, "Paged down."),
            "page up": ("gui_hotkey", {"keys": ["pageup"]}, "Paged up."),
            "scroll to top": ("gui_hotkey", {"keys": ["ctrl", "home"]}, "Scrolled to top."),
            "scroll to the top": ("gui_hotkey", {"keys": ["ctrl", "home"]}, "Scrolled to top."),
            "go to top": ("gui_hotkey", {"keys": ["ctrl", "home"]}, "Scrolled to top."),
            "scroll to bottom": ("gui_hotkey", {"keys": ["ctrl", "end"]}, "Scrolled to bottom."),
            "scroll to the bottom": ("gui_hotkey", {"keys": ["ctrl", "end"]}, "Scrolled to bottom."),
            "go to bottom": ("gui_hotkey", {"keys": ["ctrl", "end"]}, "Scrolled to bottom."),
        }
        if lowered in scroll_map:
            t_name, t_args, msg = scroll_map[lowered]
            res = self.brain.executor.execute(t_name, t_args, approved=False)
            if res.get("success"):
                return self._finish(raw, msg, t_name, t_args, res)
            return None

        # 2. System Volume & Media Keys (<50ms zero-token path — never asks permission)
        media_map = {
            "volume up": (["volumeup"], "Turned volume up."),
            "turn up volume": (["volumeup"], "Turned volume up."),
            "turn up the volume": (["volumeup"], "Turned volume up."),
            "louder": (["volumeup"], "Turned volume up."),
            "volume up a bit": (["volumeup"], "Turned volume up."),
            "volume down": (["volumedown"], "Turned volume down."),
            "turn down volume": (["volumedown"], "Turned volume down."),
            "turn down the volume": (["volumedown"], "Turned volume down."),
            "quieter": (["volumedown"], "Turned volume down."),
            "volume down a bit": (["volumedown"], "Turned volume down."),
            "mute it": (["volumemute"], "Toggled mute."),
            "unmute it": (["volumemute"], "Toggled mute."),
            "play": (["playpause"], "Toggled play/pause."),
            "pause": (["playpause"], "Toggled playback."),
            "play it": (["playpause"], "Toggled play/pause."),
            "pause it": (["playpause"], "Toggled playback."),
            "play pause": (["playpause"], "Toggled play/pause."),
            "resume": (["playpause"], "Resumed playback."),
            "resume it": (["playpause"], "Resumed playback."),
            "continue": (["playpause"], "Resumed playback."),
            "pause music": (["playpause"], "Toggled playback."),
            "pause the music": (["playpause"], "Toggled playback."),
            "pause video": (["playpause"], "Toggled playback."),
            "pause the video": (["playpause"], "Toggled playback."),
            "stop music": (["playpause"], "Toggled playback."),
            "stop the music": (["playpause"], "Toggled playback."),
            "stop video": (["playpause"], "Toggled playback."),
            "stop the video": (["playpause"], "Toggled playback."),
            "stop the song": (["playpause"], "Toggled playback."),
            "play music": (["playpause"], "Toggled playback."),
            "play the music": (["playpause"], "Toggled playback."),
            "play video": (["playpause"], "Toggled playback."),
            "play the video": (["playpause"], "Toggled playback."),
            "resume music": (["playpause"], "Resumed playback."),
            "resume video": (["playpause"], "Resumed playback."),
            "next": (["nexttrack"], "Skipped to next track."),
            "skip": (["nexttrack"], "Skipped to next track."),
            "next track": (["nexttrack"], "Skipped to next track."),
            "next song": (["nexttrack"], "Skipped to next track."),
            "next video": (["nexttrack"], "Skipped to next track."),
            "previous": (["prevtrack"], "Went to previous track."),
            "prev": (["prevtrack"], "Went to previous track."),
            "previous track": (["prevtrack"], "Went to previous track."),
            "previous song": (["prevtrack"], "Went to previous track."),
            "previous video": (["prevtrack"], "Went to previous track."),
            "fullscreen": (["f"], "Toggled fullscreen."),
            "full screen": (["f"], "Toggled fullscreen."),
            "captions": (["c"], "Toggled captions."),
            # Instant zero-token browser tab controls (never misclicks window close!)
            "close tab": (["ctrl", "w"], "Closed tab."),
            "close this tab": (["ctrl", "w"], "Closed tab."),
            "close the tab": (["ctrl", "w"], "Closed tab."),
            "close current tab": (["ctrl", "w"], "Closed tab."),
            "close the current tab": (["ctrl", "w"], "Closed tab."),
            "new tab": (["ctrl", "t"], "Opened a new tab."),
            "open new tab": (["ctrl", "t"], "Opened a new tab."),
            "open a new tab": (["ctrl", "t"], "Opened a new tab."),
            "next tab": (["ctrl", "tab"], "Switched to next tab."),
            "switch tab": (["ctrl", "tab"], "Switched to next tab."),
            "previous tab": (["ctrl", "shift", "tab"], "Switched to previous tab."),
            "prev tab": (["ctrl", "shift", "tab"], "Switched to previous tab."),
            "reopen tab": (["ctrl", "shift", "t"], "Reopened last closed tab."),
            "restore tab": (["ctrl", "shift", "t"], "Reopened last closed tab."),
            "undo close tab": (["ctrl", "shift", "t"], "Reopened last closed tab."),
            "refresh": (["ctrl", "r"], "Refreshed page."),
            "reload": (["ctrl", "r"], "Reloaded page."),
            "refresh page": (["ctrl", "r"], "Refreshed page."),
            "reload page": (["ctrl", "r"], "Reloaded page."),
            "go back": (["alt", "left"], "Went back."),
            "go forward": (["alt", "right"], "Went forward."),
            "address bar": (["ctrl", "l"], "Focused address bar."),
            "search bar": (["ctrl", "l"], "Focused address bar."),
        }
        if lowered in media_map:
            keys, msg = media_map[lowered]
            res = self.brain.executor.execute("gui_hotkey", {"keys": keys}, approved=False)
            if res.get("success"):
                return self._finish(raw, msg, "gui_hotkey", {"keys": keys}, res)
            return None

        # 3. Side-by-Side Window Tiling ("tile chrome and notepad" / "tile slack and notion side by side")
        tile_match = self._TILE_RE.match(cleaned)
        if tile_match:
            a = tile_match.group(1).strip()
            b = tile_match.group(2).strip()
            if a and b and len(a.split()) <= 3 and len(b.split()) <= 3:
                args = {"window_queries": [a, b], "layout": "split_50_50"}
                res = self.brain.executor.execute("tile_windows", args, approved=False)
                if res.get("success"):
                    return self._finish(raw, f"Tiled {a} and {b} side-by-side.", "tile_windows", args, res)
            return None

        # 4. Snap Window ("snap chrome left", "put vscode on the right")
        snap_match = self._SNAP_RE.match(cleaned)
        if snap_match:
            target = snap_match.group(1).strip()
            zone = snap_match.group(2).strip().lower()
            args = {"title_query": target, "zone": zone}
            res = self.brain.executor.execute("snap_window", args, approved=False)
            if res.get("success"):
                return self._finish(raw, f"Snapped {target} to the {zone}.", "snap_window", args, res)
            return None

        # 5. Direct Window Focus / Minimize / Maximize
        win_act_match = self._WIN_ACT_RE.match(cleaned)
        if win_act_match:
            verb = win_act_match.group(1).lower()
            target = win_act_match.group(2).strip()
            if verb in {"focus", "switch to", "show"}:
                args = {"title_query": target}
                res = self.brain.executor.execute("focus_window", args, approved=False)
                if res.get("success"):
                    return self._finish(raw, f"Switched to {target}.", "focus_window", args, res)
            else:
                args = {"title_query": target, "action": verb}
                res = self.brain.executor.execute("window_action", args, approved=False)
                if res.get("success"):
                    return self._finish(raw, f"{verb.capitalize()}d {target}.", "window_action", args, res)
            return None

        # 6. Direct Single App Launch ("open chrome", "launch calculator")
        launch_match = self._LAUNCH_RE.match(cleaned)
        if launch_match and " and " not in lowered:
            app_name = launch_match.group(1).strip()
            if app_name.lower() not in {"file", "folder", "downloads", "website", "url", "tab"}:
                args = {"app_name": app_name}
                res = self.brain.executor.execute("open_application", args, approved=False)
                if res.get("success"):
                    return self._finish(raw, f"Opened {app_name}.", "open_application", args, res)
            return None

        return None

    def _try_open_url_in_browser(self, cleaned: str, raw: str) -> AgentTurnResult | None:
        from tools.system_tools import _SITE_URL_ALIASES

        low = cleaned.lower()
        # Bail out on genuinely chained follow-up requests ("open gmail in brave and read the first email")
        if any(tok in low for tok in (" then ", " after ", " also ", " and read ", " and click ", " and send ", " and search ", " and type ")):
            return None

        # Strip polite lead-in like "brady,", "hey brady", "i want you to", "can you", "please"
        s = re.sub(
            r"^(?:(?:hey\s+)?brady[\s,:]+)?(?:please\s+|can\s+you\s+|could\s+you\s+|i\s+want\s+you\s+to\s+|go\s+ahead\s+and\s+)*",
            "",
            cleaned,
            flags=re.IGNORECASE,
        ).strip()

        browser_pat = r"(?:brave(?:\s+browser)?|google\s+chrome|chrome|microsoft\s+edge|edge|firefox)"
        url_obj: str | None = None
        browser: str = "default"

        # Pattern A: "go to Brave browser and open my Gmail" / "open Brave and go to youtube.com"
        m1 = re.match(
            rf"^(?:go\s+to|open|launch|use|switch\s+to)\s+(?:the\s+)?(?P<browser>{browser_pat})\s+(?:and\s+)?(?:open|go\s+to|visit|navigate\s+to|load)\s+(?:my\s+|the\s+)?(?P<site>[a-zA-Z0-9._:/?&=+-]{{2,120}})$",
            s,
            flags=re.IGNORECASE,
        )
        # Pattern B: "open Gmail in Brave" / "open www.gmail.com on Brave browser"
        m2 = re.match(
            rf"^(?:open|go\s+to|visit|navigate\s+to|load)\s+(?:my\s+|the\s+|a\s+tab\s+(?:to|for|with)\s+)?(?P<site>[a-zA-Z0-9._:/?&=+-]{{2,120}})\s+(?:in|on|using)\s+(?:the\s+)?(?P<browser>{browser_pat})$",
            s,
            flags=re.IGNORECASE,
        )
        # Pattern C: "open my Gmail" / "open YouTube" / "open github.com" (known site alias or explicit domain)
        m3 = re.match(
            r"^(?:open|go\s+to|visit|navigate\s+to)\s+(?:my\s+|the\s+)?(?P<site>[a-zA-Z0-9._:/?&=+-]{2,120})$",
            s,
            flags=re.IGNORECASE,
        )
        if m1:
            url_obj = m1.group("site").strip().rstrip(".")
            browser = m1.group("browser").strip()
        elif m2:
            url_obj = m2.group("site").strip().rstrip(".")
            browser = m2.group("browser").strip()
        elif m3:
            cand = m3.group("site").strip().rstrip(".")
            cand_l = cand.lower()
            if cand_l in _SITE_URL_ALIASES or cand_l.startswith(("http://", "https://", "www.")):
                url_obj = cand
            elif "." in cand_l and " " not in cand_l and any(
                cand_l.endswith(tld) for tld in (".com", ".org", ".net", ".io", ".dev", ".edu", ".gov", ".in")
            ):
                url_obj = cand

        if not url_obj:
            return None

        # Normalize noisy STT tokens cleanly
        b_low = browser.lower()
        if "brave" in b_low:
            browser = "brave"
        elif "chrome" in b_low:
            browser = "chrome"
        elif "edge" in b_low:
            browser = "edge"
        elif "firefox" in b_low:
            browser = "firefox"
        else:
            browser = "default"

        # Only fast-path known aliases or explicit URLs/domains so weird words fall through to LLM
        u_low = url_obj.lower()
        is_alias = u_low in _SITE_URL_ALIASES
        is_domain = (
            u_low.startswith(("http://", "https://", "www."))
            or ("." in u_low and " " not in u_low and not u_low.endswith(".exe"))
        )
        if not (is_alias or is_domain):
            return None
        if browser == "default" and not is_alias and not is_domain:
            return None

        args = {"url": url_obj, "browser": browser}
        res = self.brain.executor.execute("open_url_in_browser", args, approved=False)
        if res.get("success"):
            target_desc = f" in {browser.capitalize()}" if browser != "default" else ""
            return self._finish(raw, f"Opened {url_obj}{target_desc}.", "open_url_in_browser", args, res)
        return None

    def _finish(
        self,
        user_msg: str,
        reply: str,
        tool_name: str,
        args: dict[str, Any],
        result: dict[str, Any],
    ) -> AgentTurnResult:
        safe_reply = redact_secrets(reply)
        try:
            self.brain.engine.conversation.add_user_message(user_msg)
            self.brain.engine.conversation.add_model_text(safe_reply)
        except Exception:
            pass
        return AgentTurnResult(
            reply=safe_reply,
            tool_rounds=1,
            tool_events=[{"tool": tool_name, "args": args, "result": result}],
            hit_limit=False,
        )
