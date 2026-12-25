from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.brain import BradyBrain
from core.agent import AgentEngine
from core.safety import ApprovalRequiredError
from core.tool_executor import ToolExecutor
from core.tool_registry import ToolArgs, ToolRegistry
from tools.live_browser import LiveBrowserSession
from tools.uia_tools import is_sensitive_ui_label


def test_desktop_widget_passes_master_root_to_photoimage():
    src = Path("interfaces/windows_node/desktop_widget.py").read_text(encoding="utf-8")
    assert "ImageTk.PhotoImage(frame, master=root)" in src
    assert "ImageTk.PhotoImage(frame)" not in src
    assert "_release_mutex()" in src


@pytest.mark.parametrize(
    "label",
    ["Play", "Pause", "Play/Pause", "Resume", "Mute", "Next", "Previous", "Skip ad", "Fullscreen"],
)
def test_sensitive_ui_label_allows_media_controls(label: str):
    assert is_sensitive_ui_label(label) is False


@pytest.mark.parametrize(
    "label",
    [
        "Send",
        "Send email",
        "Forward",
        "Forward message",
        "Subscribe",
        "Cancel subscription",
        "Unsubscribe",
        "Submit",
        "Publish",
        "Place order",
        "Confirm payment",
        "Upgrade plan",
        "Reset password",
        "Delete",
    ],
)
def test_sensitive_ui_label_blocks_important_actions(label: str):
    assert is_sensitive_ui_label(label) is True


def test_live_browser_allows_play_pause_and_gates_sensitive_clicks():
    clicked = []

    class _Driver:
        def __init__(self, peek_label=""):
            self._peek = peek_label

        def peek_element_label(self, _sel):
            return self._peek

        def click(self, sel):
            clicked.append(sel)
            return {"url": "https://youtube.com", "clicked": sel}

        def goto(self, url):
            return {"url": url, "title": "Test"}

        def fill(self, sel, text, press_enter=False):
            return {"url": "https://example.com", "selector": sel, "pressed_enter": press_enter}

        def press_key(self, key):
            return {"url": "https://youtube.com", "key": key}

        def get_page_snapshot(self):
            return {"url": "https://youtube.com", "title": "Test", "text": ""}

        def close(self):
            pass

    sess_ok = LiveBrowserSession(driver=_Driver(peek_label="Pause (k)"))
    res = sess_ok.click("button.ytp-play-button")
    assert res["clicked"] == "button.ytp-play-button"
    assert clicked == ["button.ytp-play-button"]

    sess_sub = LiveBrowserSession(driver=_Driver(peek_label="Subscribe"))
    with pytest.raises(ApprovalRequiredError):
        sess_sub.click("button.primary")

    sess_fwd = LiveBrowserSession(driver=_Driver(peek_label="Forward to group"))
    with pytest.raises(ApprovalRequiredError):
        sess_fwd.click("#action-btn")

    with pytest.raises(ApprovalRequiredError):
        sess_ok.type_text("#submit-order-input", "hi", press_enter=True)


def test_browser_interaction_tools_are_reversible_write():
    brain = BradyBrain()
    for name in ("browser_click", "browser_type", "browser_press_key"):
        spec = brain.registry.get(name)
        assert spec is not None
        assert spec.risk_tier == "REVERSIBLE_WRITE"


def test_agent_resolve_approval_preserves_pruned_tools():
    class _NoArgs(ToolArgs):
        pass

    reg = ToolRegistry()
    reg.register("danger_op", "Needs approval", lambda: {"ok": True}, args_schema=_NoArgs, risk_tier="EXTERNAL_OR_OS")
    reg.register("extra_unused", "Extra tool", lambda: {"ok": True}, args_schema=_NoArgs, risk_tier="SAFE_READ")

    seen_tool_counts = []
    call_idx = {"n": 0}

    class _FakeLLM:
        def generate(self, contents, system_instruction="", tools=None):
            count = sum(len(t.function_declarations or []) for t in (tools or []))
            seen_tool_counts.append(count)
            call_idx["n"] += 1
            if call_idx["n"] == 1:
                return SimpleNamespace(
                    function_calls=[SimpleNamespace(name="danger_op", args={})],
                    candidates=[SimpleNamespace(content=None)],
                    text="",
                )
            return SimpleNamespace(function_calls=None, candidates=[], text="Done.")

    engine = AgentEngine(llm_client=_FakeLLM(), registry=reg, executor=ToolExecutor(reg))
    # Force a pruned tool set via _tools_for_turn returning only 1 tool
    engine._tools_for_turn = lambda _msg, _active=None: reg.to_gemini_tools(subset_names={"danger_op"})

    t1 = engine.run_turn("do danger op")
    assert t1.approval_request is not None
    assert seen_tool_counts == [1]

    t2 = engine.resolve_approval(approved=True)
    assert t2.reply == "Done."
    assert seen_tool_counts == [1, 1]


def test_fast_router_handles_media_play_pause_without_llm():
    from intelligence.fast_router import FastLocalRouter

    executed = []

    class _Exec:
        def execute(self, name, args, approved=False):
            executed.append((name, args, approved))
            return {"success": True, "result": {"ok": True}}

    router = FastLocalRouter(SimpleNamespace(executor=_Exec()))
    for phrase, expected_keys in [
        ("play", ["playpause"]),
        ("pause", ["playpause"]),
        ("pause the video", ["playpause"]),
        ("resume", ["playpause"]),
        ("next video", ["nexttrack"]),
        ("skip", ["nexttrack"]),
        ("previous video", ["prevtrack"]),
        ("fullscreen", ["f"]),
        ("captions", ["c"]),
    ]:
        executed.clear()
        turn = router.try_execute(phrase)
        assert turn is not None, phrase
        assert executed == [("gui_hotkey", {"keys": expected_keys}, False)]


def test_visual_click_routes_through_som_before_two_stage(monkeypatch):
    import json
    from PIL import Image
    from tools.computer_tools import ComputerToolkit
    from tools.file_tools import FileToolkit

    fake_img = Image.new("RGB", (1280, 720), (30, 30, 40))
    monkeypatch.setattr("tools.computer_tools._grab_primary_screen_image", lambda: fake_img)
    monkeypatch.setattr("tools.computer_tools._apply_privacy_blackout", lambda img, sw, sh: (img, 0))

    clicks = []

    class _Gui:
        def click_at(self, x, y, button="tap"):
            clicks.append((x, y, button))
            return {"clicked": True, "x": x, "y": y, "button": button, "window": "YouTube"}

    class _LLM:
        def __init__(self):
            self.calls = 0

        def generate(self, contents, system_instruction="", tools=None):
            self.calls += 1
            return SimpleNamespace(text=json.dumps({"found": True, "id": 1, "reason": "Play button"}))

    llm = _LLM()
    ctk = ComputerToolkit(
        file_toolkit=FileToolkit([Path.cwd()]),
        llm_client=llm,
        window_title_getter=lambda: "YouTube - Brave",
        gui_toolkit=_Gui(),
        uia_locator=lambda _q: None,
        uia_elements_getter=lambda: [{"name": "Play", "control_type": "Button", "center_x": 320, "center_y": 500}],
    )
    res = ctk.visual_click("Play button", verify=True)
    assert res["method"] == "som_badge"
    assert clicks == [(320, 500, "tap")]
    assert llm.calls == 1


def test_runtime_settings_defaults_to_gemini_live_and_multilingual_stt():
    import json

    prefs = json.loads(Path("database/runtime_settings.json").read_text(encoding="utf-8"))
    assert prefs["live_engine"] == "gemini_live"
    assert prefs["stt_model"] == "small"


def test_normalize_tool_args_fixes_observed_live_llm_slips():
    from core.tool_executor import normalize_tool_args

    assert normalize_tool_args("visual_click", {"query": "Pause button"}) == {"target_description": "Pause button"}
    assert normalize_tool_args("visual_click", {"target_element": "Messages"}) == {"target_description": "Messages"}
    assert normalize_tool_args("ui_click", {"name": "Messages", "automation_id": "", "window_title": "Brave"}) == {
        "element_name": "Messages",
        "window_title": "Brave",
    }
    assert normalize_tool_args("focus_window", {"window_title": "Instagram - Brave"}) == {"title_query": "Instagram - Brave"}
    assert normalize_tool_args("gui_hotkey", {"hotkey": ["Space"]}) == {"keys": ["space"]}
    assert normalize_tool_args("gui_hotkey", {"shortcut": "Ctrl+W"}) == {"keys": ["ctrl", "w"]}
    assert normalize_tool_args("browser_navigate", {"browser": "brave", "url": "instagram.com"}) == {"url": "instagram.com"}


def test_fast_router_handles_tab_controls_without_llm():
    from intelligence.fast_router import FastLocalRouter

    executed = []

    class _Exec:
        def execute(self, name, args, approved=False):
            executed.append((name, args, approved))
            return {"success": True, "result": {"ok": True}}

    router = FastLocalRouter(SimpleNamespace(executor=_Exec()))
    for phrase, expected_keys in [
        ("close tab", ["ctrl", "w"]),
        ("close this tab", ["ctrl", "w"]),
        ("new tab", ["ctrl", "t"]),
        ("next tab", ["ctrl", "tab"]),
        ("previous tab", ["ctrl", "shift", "tab"]),
        ("reopen tab", ["ctrl", "shift", "t"]),
        ("refresh", ["ctrl", "r"]),
    ]:
        executed.clear()
        turn = router.try_execute(phrase)
        assert turn is not None, phrase
        assert executed == [("gui_hotkey", {"keys": expected_keys}, False)]


def test_hybrid_vision_does_not_hang_falling_back_to_local_cpu_vlm():
    from intelligence.local_vlm import HybridLLMClient

    local_calls = {"n": 0}

    class _FailingCloud:
        model = "gemini-3.1-flash-lite"

        def generate(self, *a, **k):
            raise TimeoutError("cloud timeout")

    class _SlowLocal:
        model = "qwen3-vl:2b"
        base_url = "http://127.0.0.1:11434"
        chat_model = ""

        def is_available(self):
            return {"available": True}

        def generate(self, *a, **k):
            local_calls["n"] += 1
            return SimpleNamespace(text="slow")

    hybrid = HybridLLMClient(_FailingCloud(), local_client=_SlowLocal(), mode="hybrid", prefer_local_vision=False)
    with pytest.raises(TimeoutError):
        hybrid.vision_generate([])
    assert local_calls["n"] == 0


def test_wake_word_tolerates_indian_english_asr_mangles():
    from intelligence.voice import extract_flexible_wake_command

    for phrase, expected_cmd in [
        ("Prady close this mail tab", "close this mail tab"),
        ("Freddy switch to Brave", "switch to Brave"),
        ("ब्रेडी क्लोज द मेल", "क्लोज द मेल"),
        ("Hey ब्राडी open Brave", "open Brave"),
    ]:
        woke, rem = extract_flexible_wake_command(phrase)
        assert woke is True, phrase
        assert rem == expected_cmd, phrase


def test_open_application_focuses_existing_window_instead_of_duplicating(monkeypatch, tmp_path):
    from tools import system_tools as st_mod
    from tools.file_tools import FileToolkit

    st = st_mod.SystemToolkit(FileToolkit([tmp_path]))
    monkeypatch.setattr(
        st,
        "_try_focus_existing_app",
        lambda canonical_key, raw: {
            "launched": False,
            "already_open": True,
            "focused_existing": True,
            "app": canonical_key,
            "window": "Instagram - Brave",
        },
    )
    res = st.open_application("brave")
    assert res["launched"] is False
    assert res["already_open"] is True
    assert res["focused_existing"] is True


def test_tiny_tab_close_triggers_auto_zoom_refinement():
    from tools.computer_tools import _needs_zoom_refinement

    assert _needs_zoom_refinement("close tab button for Instagram", False) is True
    assert _needs_zoom_refinement("cross mark on tab", False) is True
    assert _needs_zoom_refinement("Inbox", False) is False
    assert _needs_zoom_refinement("Inbox", True) is True


