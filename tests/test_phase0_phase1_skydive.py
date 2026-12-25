"""Phase 0 & Phase 1 Skydive Real-Time & UX Verification Tests."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from fastapi.testclient import TestClient
from google.genai import types
import pytest

from agent.brain import BradyBrain
from core.input_guard import (
    LLKHF_INJECTED,
    LLMHF_INJECTED,
    PhysicalInputGuard,
    VK_ESCAPE,
    WM_KEYDOWN,
    WM_LBUTTONDOWN,
    WM_MOUSEMOVE,
)
from core.safety import ApprovalRequiredError
from core.tool_executor import ToolExecutor
from core.tool_registry import EmptyArgs, ToolRegistry
from core.ux_narrator import narrate_approval, narrate_tool_active, narrate_tool_done
from intelligence.gemini_live_voice import GeminiLiveVoiceSession
from intelligence.voice import VoiceAssistant
from interfaces.api.app import SentenceAccumulator, create_app
from interfaces.api.auth import TokenVerifier
from interfaces.api.jobs import BackgroundJobManager
from interfaces.windows_node.spotlight_bar import build_clipboard_suggestions
from memory.repositories import BackgroundJobRepository
from tools.computer_tools import is_sensitive_window_title
from tools.gui_tools import GuiToolkit


def test_input_guard_ignores_injected_and_triggers_takeover_and_double_esc():
    now = {"t": 1.0}
    events: list[tuple[str, str]] = []
    guard = PhysicalInputGuard(
        on_takeover=lambda r: events.append(("takeover", r)),
        on_panic=lambda r: events.append(("panic", r)),
        move_deadzone_px=35,
        double_esc_window_seconds=0.45,
        clock=lambda: now["t"],
    )

    # Not acting: physical mouse move must NOT trigger takeover
    assert guard.handle_mouse_event(WM_MOUSEMOVE, 10, 10, 0) is None
    assert guard.handle_mouse_event(WM_MOUSEMOVE, 200, 200, 0) is None

    # Acting: synthetic injected events from Brady itself MUST be ignored
    guard.set_agent_acting(True)
    assert guard.handle_mouse_event(WM_LBUTTONDOWN, 100, 100, LLMHF_INJECTED) is None
    assert guard.handle_key_event(WM_KEYDOWN, 0x41, LLKHF_INJECTED) is None
    assert guard.agent_acting is True

    # Small jitter below deadzone stays quiet
    assert guard.handle_mouse_event(WM_MOUSEMOVE, 100, 100, 0) is None
    assert guard.handle_mouse_event(WM_MOUSEMOVE, 120, 105, 0) is None
    assert guard.agent_acting is True

    # Large physical move yields immediately
    assert guard.handle_mouse_event(WM_MOUSEMOVE, 160, 100, 0) == "takeover"
    assert guard.agent_acting is False

    # Single Esc does NOT panic; double Esc inside 0.45s DOES panic immediately
    now["t"] = 5.0
    assert guard.handle_key_event(WM_KEYDOWN, VK_ESCAPE, 0) is None
    now["t"] = 5.30
    assert guard.handle_key_event(WM_KEYDOWN, VK_ESCAPE, 0) == "panic"

    # Two Esc presses spaced > 0.45s apart must NOT panic
    now["t"] = 10.0
    assert guard.handle_key_event(WM_KEYDOWN, VK_ESCAPE, 0) is None
    now["t"] = 11.0
    assert guard.handle_key_event(WM_KEYDOWN, VK_ESCAPE, 0) is None


def test_time_bounded_grants_and_careful_preset():
    reg = ToolRegistry()
    reg.register("analyze_screen", "screen", lambda: {"ok": True}, args_schema=EmptyArgs, risk_tier="EXTERNAL_OR_OS")
    reg.register("gui_hotkey", "hotkey", lambda: {"ok": True}, args_schema=EmptyArgs, risk_tier="REVERSIBLE_WRITE")

    ex = ToolExecutor(reg, grant_ttl_seconds=60.0, comfort_preset="balanced")
    first = ex.execute("analyze_screen", {}, approved=False)
    assert first["approval_required"] is True

    allowed = ex.execute("analyze_screen", {}, approved=True)
    assert allowed["success"] is True
    assert ex.has_active_grant("analyze_screen") is True
    assert "analyze_screen" in ex.active_grants()

    # Force expiry check
    ex._approval_grants["analyze_screen"] = 0.0
    assert ex.has_active_grant("analyze_screen") is False
    assert ex.execute("analyze_screen", {}, approved=False)["approval_required"] is True

    # Careful preset prompts even for REVERSIBLE_WRITE OS hotkeys
    ex.set_comfort_preset("careful")
    assert ex.execute("gui_hotkey", {}, approved=False)["approval_required"] is True


def test_dangerous_hotkeys_require_approval_and_privacy_regex_avoids_false_positives():
    hotkeys: list[list[str]] = []
    backend = SimpleNamespace(
        screen_size=lambda: (1920, 1080),
        click=lambda *a: None,
        write=lambda *a, **k: None,
        hotkey=lambda keys: hotkeys.append(keys),
    )
    gui = GuiToolkit(backend=backend, window_title_getter=lambda: "Notepad")
    for combo in (["win", "r"], ["win", "l"], ["alt", "f4"], ["ctrl", "shift", "esc"]):
        with pytest.raises(ApprovalRequiredError):
            gui.press_hotkey(combo)
    assert hotkeys == []

    # Harmless shortcut still runs smoothly
    assert gui.press_hotkey(["ctrl", "c"])["pressed_hotkey"] == ["ctrl", "c"]

    # Refined privacy window regex
    assert is_sensitive_window_title("Bitwarden - Chrome") is not None
    assert is_sensitive_window_title("Chase Bank Account") is not None
    assert is_sensitive_window_title("editing .env - VS Code") is not None
    assert is_sensitive_window_title("Power Bank Review - YouTube") is None
    assert is_sensitive_window_title("Memory Bank Architecture Notes") is None


def test_ux_narrator_sentence_accumulator_and_spotlight_chips():
    assert "Clicking" in narrate_tool_active("visual_click", {"target_description": "Reply"})
    done = narrate_tool_done(
        "execute_smart_organize",
        {"directory": "C:/Users/me/Downloads"},
        {"success": True, "result": {"moved_count": 4, "undo_id": 17}},
    )
    assert done["label"] == "Sorted 4 files"
    assert done["undo_id"] == 17
    assert done["undoable"] is True

    appr = narrate_approval("power_action", {"action": "lock"})
    assert appr["title"] == "Lock your PC?"

    acc = SentenceAccumulator(min_chars=12)
    assert acc.push("Hello there ") == []
    out = acc.push("my friend. Here is step two!")
    assert out == ["Hello there my friend."]
    assert acc.flush() == "Here is step two!"

    # Spotlight hides secrets & suggests error fixes
    assert build_clipboard_suggestions("api_key=[REDACTED_SECRET] failed") == []
    chips = build_clipboard_suggestions("Traceback (most recent call last): ValueError: bad arg")
    assert any(lbl == "Explain error" for lbl, _ in chips)


def test_gemini_live_uses_pruned_tool_packs_and_ws_ticket_auth(tmp_path):
    brain = BradyBrain(llm_client=SimpleNamespace(generate=lambda **k: None), allowed_roots=[tmp_path])
    sess = GeminiLiveVoiceSession(brain, api_key="fake-key")
    cfg = sess._build_config(pack_hint="volume brightness")
    live_tool_count = sum(len(t.function_declarations or []) for t in cfg.tools)
    all_tool_count = sum(len(t.function_declarations or []) for t in brain.registry.to_gemini_tools())
    assert live_tool_count < all_tool_count

    # Single-use WS ticket verification
    verifier = TokenVerifier(expected_token="secret-tok-123")
    ticket = verifier.issue_ws_ticket(ttl_seconds=60.0)
    assert verifier.consume_ws_ticket(ticket) is True
    assert verifier.consume_ws_ticket(ticket) is False  # single use!


def test_streaming_ws_turn_delta_narration_and_comfort_preset_api(tmp_path):
    class _StreamingLLM:
        mode = "cloud"
        last_route = "cloud"

        def generate_stream(self, contents, system_instruction="", tools=None, model=None):
            for chunk in ("Opening ", "your workspace ", "right now."):
                yield SimpleNamespace(text=chunk, function_calls=[], candidates=[])

        def generate(self, contents, system_instruction="", tools=None, model=None):
            return SimpleNamespace(text="Fallback reply.", function_calls=[], candidates=[])

    brain = BradyBrain(llm_client=_StreamingLLM(), allowed_roots=[tmp_path])
    app = create_app(brain=brain, api_token="test-token-p1", enable_reminder_loop=False)
    headers = {"Authorization": "Bearer test-token-p1"}

    with TestClient(app) as client:
        # Issue WS ticket & connect without permanent token in URL
        t_resp = client.post("/auth/ws_ticket", headers=headers)
        assert t_resp.status_code == 200
        ticket = t_resp.json()["ticket"]

        with client.websocket_connect(f"/ws/chat?ticket={ticket}") as ws:
            ws.send_json({"type": "chat", "message": "Say hi", "session_id": "s1"})
            deltas: list[str] = []
            final_msg = None
            while True:
                msg = ws.receive_json()
                if msg["type"] == "turn_delta":
                    deltas.append(msg["delta"])
                elif msg["type"] == "turn":
                    final_msg = msg
                    break
            assert "".join(deltas) == "Opening your workspace right now."
            assert final_msg is not None and final_msg["reply"] == "Opening your workspace right now."

        # Comfort preset & onboarding endpoints
        pref = client.post(
            "/setup/preferences",
            json={"comfort_preset": "careful", "onboarding_completed": True},
            headers=headers,
        )
        assert pref.status_code == 200
        st = client.get("/setup/status", headers=headers).json()
        assert st["comfort_preset"] == "careful"
        assert st["onboarding_completed"] is True

        # Undo history endpoint
        u = client.get("/undo/history", headers=headers)
        assert u.status_code == 200 and isinstance(u.json()["history"], list)


def test_superseded_approval_reuses_precomputed_auth_and_stt(tmp_path):
    calls = {"stt": 0, "auth": 0}
    brain = BradyBrain(
        llm_client=SimpleNamespace(generate=lambda **k: SimpleNamespace(text="Done.", function_calls=[], candidates=[])),
        allowed_roots=[tmp_path],
    )

    class _CountingSTT:
        def transcribe_wav(self, _b):
            calls["stt"] += 1
            return "what time is it"

    class _CountingAuth:
        def verify_speaker(self, *_a, **_k):
            calls["auth"] += 1
            return SimpleNamespace(verified=True, similarity=0.88, reply_message="", reason="ok")

    assistant = VoiceAssistant(
        brain,
        speaker=lambda _t: True,
        speaker_auth=_CountingAuth(),
        local_stt=_CountingSTT(),
        require_speaker_auth="auto",
    )
    res = assistant.handle_voice_bytes(
        b"RIFF1234",
        "audio/wav",
        speak_reply=False,
        precomputed_transcript="what time is it",
        precomputed_auth=(True, "", 0.88),
    )
    assert res.turn.reply
    assert calls["stt"] == 0
    assert calls["auth"] == 0


def test_background_job_crash_recovery():
    job_id = BackgroundJobRepository.create_job("Stale job before restart")
    BackgroundJobRepository.mark_running(job_id)
    recovered = BackgroundJobManager.recover_stale_jobs()
    assert recovered >= 1
    row = BackgroundJobRepository.get_job(job_id)
    assert row is not None and row["status"] == "failed"
    assert "restarted" in (row["error_text"] or "").lower()
