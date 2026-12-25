import json
from types import SimpleNamespace

import pytest

from agent.brain import BradyBrain
from core.safety import ApprovalRequiredError
from core.task_state import TaskStateLedger
from core.tool_executor import ToolExecutor
from core.tool_registry import ToolArgs, ToolRegistry
from tools.browser_tabs import BrowserTabToolkit


def _make_fake_cdp(tabs):
    calls = []

    def _http_get(url, timeout=1.0):
        calls.append(url)
        if url.endswith("/json/list"):
            return SimpleNamespace(status_code=200, json=lambda: tabs)
        return SimpleNamespace(status_code=200, json=lambda: {"ok": True})

    return calls, _http_get


def test_cdp_list_switch_close_tabs_and_privacy_masking():
    tabs = [
        {"id": "t1", "type": "page", "title": "Google", "url": "https://www.google.com", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/1"},
        {"id": "t2", "type": "page", "title": "Instagram", "url": "https://www.instagram.com/", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/2"},
        {"id": "t3", "type": "page", "title": "Instagram - Reels", "url": "https://www.instagram.com/reels/", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/3"},
        {"id": "t4", "type": "page", "title": "1Password Vault", "url": "https://1password.com", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/4"},
        {"id": "t5", "type": "page", "title": "DevTools", "url": "devtools://devtools/bundled/inspector.html", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/5"},
    ]
    calls, http_get = _make_fake_cdp(tabs)
    tk = BrowserTabToolkit(http_get=http_get)

    listed = tk.list_tabs()
    assert listed["backend"] == "cdp"
    assert listed["tab_count"] == 4  # devtools skipped
    priv_tab = next(t for t in listed["tabs"] if t["id"] == "t4")
    assert priv_tab["title"] == "[Private tab hidden]"
    assert priv_tab["url"] == ""

    sw = tk.switch_tab("ig")
    assert sw["switched"] is True
    assert any(c.endswith("/json/activate/t2") for c in calls)

    # Duplicate-tab check
    assert tk.find_existing_tab_for_url("https://instagram.com/direct")["id"] == "t2"

    # Close ALL matching Instagram tabs cleanly without touching Google
    cl = tk.close_tab("instagram", close_all_matching=True)
    assert cl["closed_count"] == 2
    assert any(c.endswith("/json/close/t2") for c in calls)
    assert any(c.endswith("/json/close/t3") for c in calls)
    assert not any(c.endswith("/json/close/t1") for c in calls)


def test_cdp_close_refuses_last_remaining_tab():
    tabs = [{"id": "only1", "type": "page", "title": "Mail", "url": "https://mail.google.com"}]
    calls, http_get = _make_fake_cdp(tabs)
    tk = BrowserTabToolkit(http_get=http_get)
    res = tk.close_tab("mail")
    assert res["closed_count"] == 0
    assert "warning" in res
    assert not any("/json/close/" in c for c in calls)


def test_cdp_click_text_allows_play_and_blocks_subscribe():
    tabs = [{"id": "yt1", "type": "page", "title": "YouTube", "url": "https://www.youtube.com/watch?v=1", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/yt"}]
    _, http_get = _make_fake_cdp(tabs)

    class _FakeWS:
        def __init__(self, peek_label):
            self._peek_label = peek_label
            self._last_id = 0
            self._call_n = 0

        def send(self, raw):
            self._last_id = json.loads(raw)["id"]

        def recv(self):
            self._call_n += 1
            if self._call_n == 1:
                return json.dumps({"id": self._last_id, "result": {"result": {"value": {"found": True, "label": self._peek_label}}}})
            return json.dumps({"id": self._last_id, "result": {"result": {"value": True}}})

        def close(self):
            pass

    tk_ok = BrowserTabToolkit(http_get=http_get, ws_factory=lambda _u, timeout=4.0: _FakeWS("Pause video"))
    res = tk_ok.cdp_click_text("Pause")
    assert res["clicked"] is True
    assert res["backend"] == "cdp_dom"

    tk_sub = BrowserTabToolkit(http_get=http_get, ws_factory=lambda _u, timeout=4.0: _FakeWS("Subscribe to channel"))
    with pytest.raises(ApprovalRequiredError):
        tk_sub.cdp_click_text("action button")


def test_task_state_2_strike_loop_breaker_and_reset(tmp_path):
    state = TaskStateLedger(max_failures=2, persist_path=tmp_path / "task_state.json")
    state.set_goal("close Instagram tab")

    class _ClickArgs(ToolArgs):
        target_description: str
        verify: bool = True

    def _always_fail(target_description: str, verify: bool = True):
        raise LookupError(f"Could not find {target_description}")

    reg = ToolRegistry()
    reg.register("visual_click", "click", _always_fail, args_schema=_ClickArgs, risk_tier="REVERSIBLE_WRITE")
    ex = ToolExecutor(reg, task_state=state)

    r1 = ex.execute("visual_click", {"target_description": "close tab button for Instagram", "verify": True})
    assert r1["success"] is False and not r1.get("loop_blocked")
    r2 = ex.execute("visual_click", {"target_description": "close tab button for Instagram", "verify": False})
    assert r2["success"] is False and not r2.get("loop_blocked")
    r3 = ex.execute("visual_click", {"target_description": "close tab button for Instagram", "verify": True})
    assert r3["success"] is False
    assert r3["loop_blocked"] is True
    assert any("ctrl" in h.lower() for h in r3["suggested_alternatives"])
    assert "Avoid retrying" in state.to_prompt_anchor()

    # New user goal clears failure budget
    state.set_goal("try opening settings instead")
    assert state.check_before_execute("visual_click", {"target_description": "close tab button for Instagram"}) is None
    assert (tmp_path / "task_state.json").is_file()


def test_brain_wires_browser_tab_tools_and_task_state():
    brain = BradyBrain()
    for tool_name in ("list_browser_tabs", "switch_browser_tab", "close_browser_tab", "cdp_click_text"):
        assert brain.registry.get(tool_name) is not None
    assert brain.executor.task_state is brain.task_state


def test_screen_overlay_disables_edge_margin_by_default():
    from interfaces.windows_node.screen_overlay import ScreenOverlay

    ov = ScreenOverlay()
    assert ov.show_edge_border is False


def test_semantic_loop_breaker_catches_reworded_target_and_duplicate_send():
    state = TaskStateLedger(max_failures=2)
    state.record_outcome(
        "visual_click",
        {"target_description": "Email row with subject 'Abhibus Ticket Refund Status'"},
        ok=False,
        note="not found",
    )
    state.record_outcome(
        "visual_click",
        {"target_description": "Specific Abhibus Ticket Refund Status email row"},
        ok=False,
        note="not found",
    )
    blk = state.check_before_execute(
        "visual_click",
        {"target_description": "The email regarding Abhibus Ticket Refund Status"},
    )
    assert blk is not None and blk["loop_blocked"] is True

    # Duplicate outgoing message guard inside 60s
    state.record_outcome(
        "ui_type",
        {"window_title": "WhatsApp - Brave", "text": "Hi dad", "press_enter": True},
        ok=True,
    )
    dup = state.check_before_execute(
        "ui_type",
        {"window_title": "WhatsApp - Brave", "text": "Hi dad", "press_enter": True},
    )
    assert dup is not None and dup["duplicate_blocked"] is True


def test_ui_type_gates_send_in_messaging_apps_but_allows_search():
    from tools.uia_tools import UiaToolkit

    class _FakeWinTk:
        backend = SimpleNamespace(focus_handle=lambda _h: True)

        def _find_matching_window(self, q):
            return {"handle": 123, "title": "WhatsApp - Brave", "raw_title": "WhatsApp - Brave", "is_sensitive": False}

    class _FakeUiaBackend:
        def inspect_controls(self, *a, **k):
            return []

        def click_control(self, *a, **k):
            return {}

        def set_text_control(self, handle, query, text, press_enter=False):
            return {"typed_into": query, "chars": len(text), "pressed_enter": press_enter}

        def read_window_text(self, *a, **k):
            return ""

    utk = UiaToolkit(window_toolkit=_FakeWinTk(), backend=_FakeUiaBackend())
    # Search box stays frictionless
    res_search = utk.ui_type("WhatsApp", "Dad", element_name="Search or start a new chat", press_enter=True)
    assert res_search["pressed_enter"] is True
    # Sending in active chat box requires explicit approval
    with pytest.raises(ApprovalRequiredError):
        utk.ui_type("WhatsApp", "Hi dad", element_name="active", press_enter=True)


def test_google_calendar_alias_normalizes_cleanly():
    from tools.system_tools import _normalize_web_url

    assert _normalize_web_url("google calendar") == "https://calendar.google.com"
    assert _normalize_web_url("google mail") == "https://mail.google.com"
    assert _normalize_web_url("insta") == "https://www.instagram.com"


def test_gemini_live_emits_turn_deltas_and_preserves_interrupted_reply():
    import asyncio
    from intelligence.gemini_live_voice import GeminiLiveVoiceSession

    events = []
    sess = GeminiLiveVoiceSession(
        brain=SimpleNamespace(registry=SimpleNamespace(_tools={}), task_state=None, session_id=None),
        api_key="dummy",
        on_event=events.append,
    )
    transcripts = {"heard_parts": ["hello"], "reply_parts": [], "tool_events": [], "turn_started_at": None, "first_audio_at": None}

    async def _run():
        # Filter stray "function" token
        await sess.handle_server_message(
            None,
            SimpleNamespace(server_content=SimpleNamespace(output_transcription=SimpleNamespace(text="function"))),
            None,
            transcripts,
        )
        assert not any(e["type"] == "turn_delta" for e in events)
        # Emit real deltas
        await sess.handle_server_message(
            None,
            SimpleNamespace(server_content=SimpleNamespace(output_transcription=SimpleNamespace(text="Sure, checking "))),
            None,
            transcripts,
        )
        await sess.handle_server_message(
            None,
            SimpleNamespace(server_content=SimpleNamespace(output_transcription=SimpleNamespace(text="your calendar."))),
            None,
            transcripts,
        )
        # Interrupted preserves spoken text instead of vanishing
        await sess.handle_server_message(
            None,
            SimpleNamespace(server_content=SimpleNamespace(interrupted=True)),
            None,
            transcripts,
        )

    asyncio.run(_run())
    deltas = [e for e in events if e["type"] == "turn_delta"]
    assert len(deltas) == 2
    vturns = [e for e in events if e["type"] == "voice_turn"]
    assert len(vturns) == 1
    assert "Sure, checking your calendar." in vturns[0]["reply"]
    assert vturns[0]["turn_id"] == deltas[0]["turn_id"]

