"""Regression tests for real-time voice accuracy, action-silent mode, click speed, and DPI widget bounds."""

from __future__ import annotations

from io import BytesIO
import json
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image

from agent.brain import BradyBrain
from core.agent import AgentTurnResult, PendingApprovalInfo
from intelligence.gemini_live_voice import GeminiLiveVoiceSession
from intelligence.voice import LocalWhisperSTT, VoiceAssistant, should_speak_turn
from interfaces.api.app import create_app
from tools.computer_tools import ComputerToolkit
from tools.file_tools import FileToolkit
from tools.uia_tools import PywinautoUiaBackend


def test_should_speak_turn_action_silent_smart_mode():
    action_turn = AgentTurnResult(
        reply="Opened Chrome.",
        tool_events=[{"tool": "open_application", "args": {"app_name": "chrome"}, "result": {"success": True}}],
    )
    assert should_speak_turn(action_turn, speak_replies=True, reply_mode="smart") == (False, "action_visible")
    assert should_speak_turn(action_turn, speak_replies=True, reply_mode="always") == (True, "always")
    assert should_speak_turn(action_turn, speak_replies=False, reply_mode="always") == (False, "muted")
    assert should_speak_turn(action_turn, speak_replies=True, reply_mode="off") == (False, "muted")

    # Click/type/scroll sequences stay completely silent when successful
    gui_seq = AgentTurnResult(
        reply="Clicked Submit and scrolled.",
        tool_events=[
            {"tool": "visual_click", "args": {}, "result": {"success": True}},
            {"tool": "gui_type", "args": {}, "result": {"success": True}},
            {"tool": "gui_scroll", "args": {}, "result": {"success": True}},
        ],
    )
    assert should_speak_turn(gui_seq, speak_replies=True, reply_mode="smart") == (False, "action_visible")

    # Errors, approvals, Q&A, and read tools DO speak
    err_turn = AgentTurnResult(
        reply="Couldn't find button.",
        tool_events=[{"tool": "visual_click", "args": {}, "result": {"success": False, "error": "not found"}}],
    )
    assert should_speak_turn(err_turn, speak_replies=True, reply_mode="smart") == (True, "error")

    appr_turn = AgentTurnResult(
        reply="Need approval.",
        approval_request=PendingApprovalInfo(tool="power_action", args={"action": "lock"}, reason="Lock PC?"),
    )
    assert should_speak_turn(appr_turn, speak_replies=True, reply_mode="smart") == (True, "approval")

    qa_turn = AgentTurnResult(
        reply="It is 6:45 PM.",
        tool_events=[{"tool": "get_time", "args": {}, "result": {"success": True}}],
    )
    assert should_speak_turn(qa_turn, speak_replies=True, reply_mode="smart") == (True, "answer")

    chat_turn = AgentTurnResult(reply="I'm doing great.")
    assert should_speak_turn(chat_turn, speak_replies=True, reply_mode="smart") == (True, "answer")


def test_finalize_voice_turn_skips_tts_on_visible_action_but_keeps_text(tmp_path):
    spoken: list[str] = []
    brain = BradyBrain(llm_client=SimpleNamespace(generate=lambda **k: None), allowed_roots=[tmp_path])
    voice = VoiceAssistant(brain, speaker=lambda t: spoken.append(t) or True, reply_mode="smart")

    turn = AgentTurnResult(
        reply="Opened Brave.",
        tool_events=[{"tool": "open_application", "args": {"app_name": "brave"}, "result": {"success": True}}],
    )
    res = voice.finalize_voice_turn(turn, speak_reply=True)
    assert res.tts_played is False
    assert res.tts_skipped_reason == "action_visible"
    assert res.spoken_text == "Opened Brave."
    assert spoken == []

    # Plain-English approval prompt instead of raw tool name
    appr_turn = AgentTurnResult(
        reply="Confirm?",
        approval_request=PendingApprovalInfo(tool="execute_organize_directory", args={"directory": "C:/Downloads"}, reason="Sort?"),
    )
    appr_res = voice.finalize_voice_turn(appr_turn, speak_reply=True)
    assert appr_res.tts_played is True
    assert "execute_organize_directory" not in appr_res.spoken_text
    assert len(spoken) == 1


def test_api_voice_reply_mode_and_action_silent_live_endpoint(tmp_path):
    spoken: list[str] = []

    class _FakeTTS:
        provider = "fast"
        preset_name = "andrew"
        voice = "en-US-AndrewNeural"
        is_speaking = False

        def speak(self, text: str) -> bool:
            spoken.append(text)
            return True

        def stop(self) -> None:
            pass

        def set_voice(self, v: str) -> str:
            self.preset_name = v
            return v

        def set_provider(self, p: str) -> str:
            self.provider = p
            return p

    class _ActionLLM:
        mode = "cloud"
        last_route = "cloud"

        def __init__(self):
            self.n = 0

        def generate(self, **k):
            self.n += 1
            if self.n == 1:
                return SimpleNamespace(
                    text="",
                    function_calls=[SimpleNamespace(name="set_volume", args={"level": 40})],
                    candidates=[],
                )
            return SimpleNamespace(text="Volume set to 40%.", function_calls=[], candidates=[])

    brain = BradyBrain(llm_client=_ActionLLM(), allowed_roots=[tmp_path])
    brain.system_toolkit.set_volume = lambda level: {"volume": level}
    stt = SimpleNamespace(
        model_name="base.en",
        transcribe_wav=lambda _b: "set volume to 40",
        ensure_ready_nonblocking=lambda: True,
        set_model=lambda m: m,
    )
    app = create_app(
        brain=brain,
        api_token="tok-silent-test",
        enable_reminder_loop=False,
        tts_engine=_FakeTTS(),
        local_stt=stt,
        vad_recorder=lambda: b"RIFF1234",
    )
    headers = {"Authorization": "Bearer tok-silent-test"}
    with TestClient(app) as client:
        vs = client.post("/voice/settings", json={"voice_reply_mode": "smart", "wake_word_enabled": False}, headers=headers)
        assert vs.status_code == 200
        assert vs.json()["voice_reply_mode"] == "smart"

        # Fast-router/tool volume turn must stay silent (0ms TTS!)
        resp = client.post("/voice/mic", json={"speak": True}, headers=headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data["tts_played"] is False
        assert data["tts_skipped_reason"] == "action_visible"
        assert spoken == []

        # Invalid mode rejected cleanly
        bad = client.post("/voice/settings", json={"voice_reply_mode": "noisy"}, headers=headers)
        assert bad.status_code == 400


def test_uia_backend_forwards_handle_for_snapshot_cache_hits():
    backend = PywinautoUiaBackend()
    seen_handles: list[int | None] = []

    class _FakeCtrl:
        def invoke(self):
            return None

        def click_input(self, **_kw):
            return None

        def has_keyboard_focus(self):
            return True

        def set_focus(self):
            return None

        def set_edit_text(self, _txt):
            return None

        def window_text(self):
            return "hello"

    fake_items = [(
        _FakeCtrl(),
        {
            "name": "Save",
            "control_type": "Edit",
            "automation_id": "btn_save",
            "center_x": 100,
            "center_y": 100,
            "bounds": {"left": 80, "top": 80, "width": 40, "height": 40},
            "enabled": True,
        },
    )]

    def _fake_iter(_win, max_scan=2500, control_type=None, *, handle=None):
        seen_handles.append(handle)
        return fake_items

    with patch.object(backend, "_get_window", return_value=object()), patch.object(
        backend, "_iter_elements", side_effect=_fake_iter
    ):
        backend.find_control_point(777, "Save")
        backend.click_control(777, "Save")
        backend.set_text_control(777, "active", "hello")

    assert seen_handles == [777, 777, 777]


def test_visual_click_skips_stage2_when_refine_zoom_false_and_skips_vlm_verify_on_clear_diff(tmp_path):
    calls: list[int] = []
    before_img = Image.new("RGB", (1920, 1080), (10, 10, 12))
    after_img = Image.new("RGB", (1920, 1080), (240, 240, 245))
    grabs = iter([before_img, after_img])

    class _OneShotLLM:
        mode = "cloud"

        def vision_generate(self, **_kw):
            calls.append(1)
            return SimpleNamespace(
                text=json.dumps({
                    "found": True,
                    "element_label": "Inbox",
                    "x_1000": 200,
                    "y_1000": 300,
                    "x_px": 384,
                    "y_px": 324,
                })
            )

    clicks = []
    gui = SimpleNamespace(click_at=lambda x, y, button="tap": clicks.append((x, y, button)) or {"window": "Chrome"})
    ctk = ComputerToolkit(
        file_toolkit=FileToolkit([tmp_path]),
        llm_client=_OneShotLLM(),
        window_title_getter=lambda: "Chrome",
        gui_toolkit=gui,
    )
    with patch("tools.computer_tools._grab_primary_screen_image", side_effect=lambda: next(grabs)), patch(
        "tools.computer_tools._apply_privacy_blackout", side_effect=lambda img, _w, _h: (img, 0)
    ), patch("tools.computer_tools.time.sleep", return_value=None):
        res = ctk.visual_click("Inbox", verify=True, refine_zoom=False)

    assert res["clicked"] is True
    assert res["visually_verified"] is True
    assert res["screen_changed"] is True
    assert len(calls) == 1  # 1 VLM call instead of 3!
    assert clicks == [(384, 324, "tap")]


def test_whisper_accuracy_options_and_gemini_live_action_silent_prompt(tmp_path):
    seen_kwargs: dict = {}

    class _FakeWhisperModel:
        def transcribe(self, _arr, **kwargs):
            seen_kwargs.update(kwargs)
            return [SimpleNamespace(text="open Chrome", no_speech_prob=0.1)], None

    stt = LocalWhisperSTT("base.en")
    stt._model = _FakeWhisperModel()
    buf = BytesIO()
    import wave

    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00" * 1600)

    assert stt.transcribe_wav(buf.getvalue()) == "open Chrome"
    assert seen_kwargs["beam_size"] == 2
    assert seen_kwargs["temperature"] == 0.0
    assert seen_kwargs["condition_on_previous_text"] is False

    # Partial decode skips cleanly when main transcription holds lock
    assert stt._transcribe_lock.acquire(blocking=False) is True
    try:
        assert stt.transcribe_pcm_partial(b"\x00\x00" * 8000) is None
    finally:
        stt._transcribe_lock.release()
    assert stt.transcribe_pcm_partial(b"\x00\x00" * 8000) == "open Chrome"

    # Gemini Live prompt enforces action-silent mode & keeps paint/camera tools by default
    brain = BradyBrain(llm_client=SimpleNamespace(generate=lambda **k: None), allowed_roots=[tmp_path])
    sess = GeminiLiveVoiceSession(brain, api_key="fake", voice_reply_mode="smart")
    cfg = sess._build_config()
    assert "ACTION-SILENT LIVE MODE" in cfg.system_instruction
    tool_names = {fd.name for t in cfg.tools for fd in (t.function_declarations or [])}
    assert "paint_open" in tool_names
    assert "capture_photo" in tool_names


def test_scroll_wheel_deltas_cursor_centering_and_fast_router(tmp_path):
    from intelligence.fast_router import FastLocalRouter
    from tools.gui_tools import _build_scroll_wheel_deltas, _pick_scroll_target_point

    # Discrete WHEEL_DELTA (120) notches instead of pyautogui's broken raw -5 delta
    assert _build_scroll_wheel_deltas(-5) == [-120, -120, -120, -120, -120]
    assert _build_scroll_wheel_deltas(3) == [120, 120, 120]
    assert _build_scroll_wheel_deltas(0) == []

    # Cursor on taskbar/outside active window or inside top toolbar redirects to content area
    fg = (100, 100, 1300, 900)
    assert _pick_scroll_target_point(None, None, (50, 1060), fg) == (700, 540)
    assert _pick_scroll_target_point(None, None, (500, 120), fg) == (700, 540)
    # Cursor already inside content area stays where the user put it
    assert _pick_scroll_target_point(None, None, (600, 500), fg) == (600, 500)
    # Explicit coordinates always win
    assert _pick_scroll_target_point(333, 444, (50, 1060), fg) == (333, 444)

    # FastLocalRouter executes common scroll commands in <50ms with zero LLM calls
    calls: list[tuple[str, dict]] = []
    brain = BradyBrain(llm_client=SimpleNamespace(generate=lambda **k: None), allowed_roots=[tmp_path])
    brain.executor.execute = lambda name, args, approved=False: (
        calls.append((name, args)) or {"success": True, "result": {"ok": True}}
    )
    router = FastLocalRouter(brain)
    assert router.try_execute("scroll down") is not None
    assert router.try_execute("scroll up more") is not None
    assert router.try_execute("page down") is not None
    assert router.try_execute("scroll to top") is not None
    assert router.try_execute("scroll to bottom") is not None
    assert calls == [
        ("gui_scroll", {"clicks": -5}),
        ("gui_scroll", {"clicks": 10}),
        ("gui_hotkey", {"keys": ["pagedown"]}),
        ("gui_hotkey", {"keys": ["ctrl", "home"]}),
        ("gui_hotkey", {"keys": ["ctrl", "end"]}),
    ]

