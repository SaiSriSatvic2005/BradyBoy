from io import BytesIO
import math
import struct
from types import SimpleNamespace
import wave

import pytest
from google.genai import types

from agent.brain import BradyBrain
from core.safety import ApprovalRequiredError, is_tool_approved
from intelligence.speaker_auth import (
    UNKNOWN_SPEAKER_REPLY,
    SpeakerAuthenticator,
    extract_wav_voiceprint,
)
from intelligence.tts import TTSEngine
from intelligence.voice import (
    VoiceAssistant,
    classify_local_voice_intent,
    parse_spoken_approval,
)
from interfaces.windows_node.companion import WindowsCompanion
from tools.file_tools import FileToolkit
from tools.gui_tools import GuiToolkit
from tools.sensors import SensorToolkit
from tools.system_tools import SystemToolkit
from tools.uia_tools import UiaToolkit, is_sensitive_ui_label
from tools.window_tools import WindowToolkit


class FakeCall:
    def __init__(self, name: str, args: dict):
        self.name = name
        self.args = args


class FakeResponse:
    def __init__(self, text: str | None = None, function_calls=None):
        self.text = text
        self.function_calls = function_calls or []
        parts = [types.Part.from_text(text=text)] if text else []
        self.candidates = [
            SimpleNamespace(content=types.Content(role="model", parts=parts))
        ]


class ScriptedLLM:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = 0

    def generate(self, contents, system_instruction="", tools=None, model=None):
        self.calls += 1
        return self._responses.pop(0)


def _make_speech_like_wav(
    base_freq: float,
    harmonics: tuple[float, ...] = (1.0, 0.4, 0.2),
    duration_s: float = 0.5,
    sr: int = 16000,
    leading_silence_s: float = 0.1,
) -> bytes:
    lead = [0] * int(sr * leading_silence_s)
    total = int(sr * duration_s)
    body = []
    for i in range(total):
        val = sum(
            amp * math.sin(2.0 * math.pi * base_freq * (idx + 1) * i / sr)
            for idx, amp in enumerate(harmonics)
        )
        body.append(int(8000 * val))
    samples = lead + body + lead
    buf = BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return buf.getvalue()


class FakeWindowBackend:
    def __init__(self):
        self.windows = [
            {
                "handle": 101,
                "title": "Camera",
                "raw_title": "Camera",
                "process_name": "WindowsCamera.exe",
                "pid": 2001,
                "bounds": {"left": 0, "top": 0, "width": 1280, "height": 720},
                "is_minimized": False,
                "is_active": False,
                "is_sensitive": False,
            },
            {
                "handle": 202,
                "title": "WhatsApp",
                "raw_title": "WhatsApp",
                "process_name": "WhatsApp.exe",
                "pid": 2002,
                "bounds": {"left": 50, "top": 50, "width": 1000, "height": 700},
                "is_minimized": False,
                "is_active": False,
                "is_sensitive": False,
            },
            {
                "handle": 303,
                "title": "[SENSITIVE_WINDOW]",
                "raw_title": "Bitwarden Password Manager",
                "process_name": "Bitwarden.exe",
                "pid": 2003,
                "bounds": {"left": 0, "top": 0, "width": 600, "height": 500},
                "is_minimized": False,
                "is_active": False,
                "is_sensitive": True,
            },
        ]
        self.focused: list[int] = []
        self.state_actions: list[tuple[int, str]] = []

    def list_windows(self):
        return list(self.windows)

    def focus_handle(self, handle: int) -> bool:
        self.focused.append(handle)
        return True

    def set_window_state(self, handle: int, action: str) -> bool:
        self.state_actions.append((handle, action))
        return True


class FakeUiaBackend:
    def __init__(self):
        self.clicked: list[tuple[int, str]] = []
        self.typed: list[tuple[int, str, str, bool]] = []

    def inspect_controls(self, handle: int, max_elements: int = 45, control_type: str | None = None):
        return [
            {
                "name": "Take photo",
                "control_type": "Button",
                "automation_id": "CaptureButton_0",
                "center_x": 640,
                "center_y": 600,
                "enabled": True,
            },
            {
                "name": "Type a message",
                "control_type": "Edit",
                "automation_id": "MsgInput",
                "center_x": 400,
                "center_y": 650,
                "enabled": True,
            },
            {
                "name": "Send",
                "control_type": "Button",
                "automation_id": "SendBtn",
                "center_x": 800,
                "center_y": 650,
                "enabled": True,
            },
        ]

    def click_control(self, handle: int, element_query: str, control_type: str | None = None):
        if is_sensitive_ui_label(element_query) and not is_tool_approved():
            raise ApprovalRequiredError(f"Sensitive UI click '{element_query}' needs approval.")
        self.clicked.append((handle, element_query))
        return {"clicked_element": element_query, "control_type": "Button"}

    def set_text_control(self, handle: int, element_query: str, text: str, press_enter: bool = False):
        self.typed.append((handle, element_query, text, press_enter))
        return {"typed_into": element_query, "chars": len(text), "pressed_enter": press_enter}

    def read_window_text(self, handle: int, max_chars: int = 4000) -> str:
        return "Camera ready | Token GEMINI_API_KEY=AIzaSySECRET12345678901234"


# ==========================================
# PHASE 1: Safety, App Resolution & Shutdown Disambiguation
# ==========================================

def test_phase1_arbitrary_installed_app_discovery_and_dangerous_blocklist(tmp_path, monkeypatch):
    import tools.system_tools as st

    fake_exe = tmp_path / "Spotify.exe"
    fake_exe.write_bytes(b"MZ")
    monkeypatch.setattr(st.shutil, "which", lambda name: "explorer.exe" if name == "explorer.exe" else None)
    monkeypatch.setattr(st, "_lookup_windows_app_path", lambda name: str(fake_exe) if "spotify" in name.lower() else None)
    monkeypatch.setattr(st, "_lookup_start_menu_shortcut", lambda q: None)
    monkeypatch.setattr(st, "_lookup_uwp_aumid", lambda q: "Microsoft.WindowsCalculator_8wekyb3d8bbwe!App" if "calc" in q.lower() else None)

    launched = []
    tk = SystemToolkit(FileToolkit([tmp_path]), launcher=lambda cmd: launched.append(cmd) or 777)

    # Known/discovered apps launch immediately without permission error
    res_spotify = tk.open_application("spotify")
    assert res_spotify["launched"] is True
    assert res_spotify["command"] == [str(fake_exe)]

    res_calc = tk.open_application("my custom calculator")
    assert res_calc["launched"] is True
    assert "shell:AppsFolder\\Microsoft.WindowsCalculator_8wekyb3d8bbwe!App" in res_calc["command"][-1]

    # Dangerous system commands & shell metacharacters remain strictly blocked
    with pytest.raises(PermissionError):
        tk.open_application("diskpart")
    with pytest.raises(PermissionError):
        tk.open_application("notepad & calc.exe")


def test_phase1_hey_brady_shutdown_stops_assistant_never_pc():
    # Assistant-directed / always-stop shutdown commands MUST stop Brady locally, never PC
    for phrase in (
        "Hey Brady shutdown",
        "Hey, Brady: shut down",
        "Brady shutdown",
        "stop listening",
        "Hey Brady go to sleep",
        "Hey Brady turn off",
    ):
        intent = classify_local_voice_intent(phrase, wake_word="hey brady", require_wake_word=True)
        assert intent["handled_locally"] is True
        assert intent["action"] == "stop_assistant"

    # Unrelated ambient chatter without wake word is safely ignored
    ambient = classify_local_voice_intent("turn off the kitchen lights", wake_word="hey brady", require_wake_word=True)
    assert ambient["action"] == "ignore"

    # Explicit PC hardware target passes through to Brady/power_action (with wake word or during follow-up)
    for pc_phrase in (
        "Hey Brady shut down my PC",
        "Hey Brady restart my laptop",
        "Hey Brady lock my computer",
    ):
        intent = classify_local_voice_intent(pc_phrase, wake_word="hey brady", require_wake_word=True)
        assert intent["handled_locally"] is False
        assert intent["action"] == "dispatch"

    followup_pc = classify_local_voice_intent(
        "restart my laptop",
        wake_word="hey brady",
        require_wake_word=True,
        follow_up_active=True,
    )
    assert followup_pc["handled_locally"] is False
    assert followup_pc["action"] == "dispatch"

    # Strict confirmation on power_action rejects casual 'okay' / 'yes' without explicit confirm
    assert parse_spoken_approval("okay", strict_tool="power_action", expected_action="shutdown") is None
    assert parse_spoken_approval("sure", strict_tool="power_action", expected_action="shutdown") is None
    assert parse_spoken_approval("yes", strict_tool="power_action", expected_action="shutdown") is None
    assert parse_spoken_approval("confirm shutdown", strict_tool="power_action", expected_action="shutdown") is True
    assert parse_spoken_approval("no cancel", strict_tool="power_action", expected_action="shutdown") is False


def test_phase1_windows_companion_hey_brady_shutdown_stops_without_dispatch():
    dispatched = []
    companion = WindowsCompanion(
        command_handler=lambda cmd: dispatched.append(cmd) or {"reply": "ok"},
        require_speaker_auth=False,
        speak_replies=False,
    )
    res = companion.handle_voice_input(b"RIFFdummy", transcript="Hey Brady shutdown")
    assert res["handled"] is True
    assert res["stopped"] is True
    assert dispatched == []


# ==========================================
# PHASE 2: Windows Control, UIA, Camera Dual-Mode & GUI Scroll/Drag
# ==========================================

def test_phase2_window_uia_and_sensitive_button_guard_in_brain(tmp_path):
    win_backend = FakeWindowBackend()
    uia_backend = FakeUiaBackend()
    win_tk = WindowToolkit(backend=win_backend)
    uia_tk = UiaToolkit(window_toolkit=win_tk, backend=uia_backend)

    # Privacy guard blocks sensitive windows everywhere
    windows = win_tk.list_open_windows()
    assert any(w["title"] == "[SENSITIVE_WINDOW]" for w in windows)
    with pytest.raises(PermissionError, match="sensitive"):
        win_tk.focus_window("Bitwarden")
    with pytest.raises(PermissionError, match="sensitive"):
        uia_tk.inspect_app_ui("Bitwarden")

    # Normal app UI inspection, click ('Take photo'), and typing run WITHOUT approval prompts;
    # Sensitive button ('Send') pauses for confirmation and succeeds when approved!
    llm = ScriptedLLM([
        FakeResponse(function_calls=[
            FakeCall("inspect_app_ui", {"window_title": "Camera"}),
            FakeCall("ui_click", {"window_title": "Camera", "element_name": "Take photo"}),
            FakeCall("ui_type", {"window_title": "WhatsApp", "element_name": "Type a message", "text": "Hello!"}),
        ]),
        FakeResponse(function_calls=[
            FakeCall("ui_click", {"window_title": "WhatsApp", "element_name": "Send"}),
        ]),
        FakeResponse(text="Took a photo and sent the WhatsApp message."),
    ])

    brain = BradyBrain(
        llm_client=llm,
        allowed_roots=[tmp_path],
        window_toolkit=win_tk,
        uia_toolkit=uia_tk,
    )

    paused = brain.chat("Take a photo in Camera and send Hello on WhatsApp")
    assert paused.approval_request is not None
    assert paused.approval_request.tool == "ui_click"
    assert paused.approval_request.args["element_name"] == "Send"
    assert (101, "Take photo") in uia_backend.clicked
    assert (202, "Type a message", "Hello!", False) in uia_backend.typed
    assert (202, "Send") not in uia_backend.clicked

    done = brain.resolve_pending_tool(approved=True)
    assert done.approval_request is None
    assert (202, "Send") in uia_backend.clicked
    assert "sent" in done.reply.lower()


def test_phase2_camera_app_fallback_capture_and_gui_scroll_drag(tmp_path):
    # Direct webcam fails because Windows Camera app holds the hardware lock -> falls back cleanly to Camera app shutter!
    def locked_webcam() -> bytes:
        raise RuntimeError("Windows Camera app is holding exclusive access to the webcam.")

    sensors = SensorToolkit(
        FileToolkit([tmp_path]),
        frame_capturer=locked_webcam,
        camera_app_capturer=lambda: b"\xff\xd8\xff\xe0CAMERA_APP_JPEG",
    )
    out = sensors.capture_photo(str(tmp_path / "selfie.jpg"))
    assert out["captured"] is True
    assert out["source"] == "windows_camera_app"
    assert (tmp_path / "selfie.jpg").read_bytes() == b"\xff\xd8\xff\xe0CAMERA_APP_JPEG"

    # GUI scroll & drag validation
    class FullFakeGui:
        def __init__(self):
            self.events = []

        def screen_size(self):
            return 1920, 1080

        def click(self, x, y, button):
            self.events.append(("click", x, y, button))

        def write(self, text, interval=0.0):
            self.events.append(("write", text))

        def hotkey(self, keys):
            self.events.append(("hotkey", keys))

        def scroll(self, clicks, x=None, y=None):
            self.events.append(("scroll", clicks, x, y))

        def drag(self, start_x, start_y, end_x, end_y, duration=0.25):
            self.events.append(("drag", start_x, start_y, end_x, end_y))

    backend = FullFakeGui()
    gui = GuiToolkit(backend=backend, window_title_getter=lambda: "Spotify")
    assert gui.scroll(-4, x=500, y=500)["scrolled"] is True
    assert gui.drag(100, 200, 300, 400)["dragged"] is True
    with pytest.raises(ValueError, match="outside screen bounds"):
        gui.drag(100, 200, 5000, 400)


# ==========================================
# PHASE 3 & 4: Natural TTS Fallback, Live Stop & Auto Voiceprint Security
# ==========================================

def test_phase3_tts_fallback_redaction_and_live_stop(tmp_path, monkeypatch):
    import intelligence.tts as tts_mod

    spoken = []
    monkeypatch.setattr(
        tts_mod,
        "_synthesize_edge_mp3",
        lambda *args, **kwargs: (_ for _ in ()).throw(ConnectionError("offline")),
    )
    engine = TTSEngine(
        provider="edge",
        voice="andrew",
        fallback_speaker=lambda text: spoken.append(text) or True,
    )
    assert engine.voice == "en-US-AndrewNeural"
    assert engine.speak('Connected with token DB_PASSWORD="my_secret_pw"') is True
    assert "my_secret_pw" not in spoken[0]
    assert "[REDACTED_SECRET]" in spoken[0]

    # VoiceAssistant with local STT stub: 'Hey Brady shutdown' exits run_live_conversation without touching LLM!
    llm = ScriptedLLM([])
    brain = BradyBrain(llm_client=llm, allowed_roots=[tmp_path])

    class FakeLocalStt:
        def transcribe_wav(self, wav_bytes: bytes) -> str:
            return "Hey Brady shutdown"

    statuses = []
    voice_replies = []
    voice = VoiceAssistant(
        brain,
        speaker=lambda text: voice_replies.append(text) or True,
        local_stt=FakeLocalStt(),
        wake_word_enabled=True,
    )
    turns = voice.run_live_conversation(
        vad_recorder=lambda: b"RIFFfakewav",
        max_turns=5,
        on_status=statuses.append,
        post_tts_cooldown=0.0,
    )
    assert turns == 1
    assert llm.calls == 0
    assert any("Stopping voice mode" in r for r in voice_replies)


def test_phase4_mel_mfcc_voiceprint_and_auto_voice_assistant_gate(tmp_path):
    owner_1 = _make_speech_like_wav(165.0, leading_silence_s=0.15)
    owner_2 = _make_speech_like_wav(168.0, leading_silence_s=0.05)
    stranger = _make_speech_like_wav(1150.0, harmonics=(1.0, 0.8, 0.6))

    vec = extract_wav_voiceprint(owner_1)
    assert len(vec) == 62

    auth = SpeakerAuthenticator(threshold=0.80)
    assert auth.has_enrolled_profile("owner") is False

    # Before enrollment, 'auto' mode permits voice cleanly
    llm = ScriptedLLM([FakeResponse(text="Hello before enroll")])
    brain = BradyBrain(llm_client=llm, allowed_roots=[tmp_path])
    voice = VoiceAssistant(
        brain,
        speaker=lambda text: True,
        speaker_auth=auth,
        require_speaker_auth="auto",
    )
    pre_res = voice.handle_voice_bytes(owner_2, "audio/wav", speak_reply=False)
    assert pre_res.spoken_text == "Hello before enroll"

    # After enrollment, 'auto' mode automatically blocks stranger & verifies owner!
    enrolled = auth.enroll_owner([owner_1], label="owner")
    assert enrolled["embedding_dim"] == 62
    assert auth.get_status("owner")["enrolled"] is True

    stranger_logs = []
    blocked = voice.handle_voice_bytes(stranger, "audio/wav", speak_reply=False, emit=stranger_logs.append)
    assert blocked.spoken_text == UNKNOWN_SPEAKER_REPLY
    assert llm.calls == 1  # Stranger NEVER reached LLM!
    assert any("BLOCKED" in line for line in stranger_logs)

    llm._responses.append(FakeResponse(text="Welcome back owner!"))
    owner_logs = []
    allowed = voice.handle_voice_bytes(owner_2, "audio/wav", speak_reply=False, emit=owner_logs.append)
    assert allowed.spoken_text == "Welcome back owner!"
    assert llm.calls == 2
    assert any("VERIFIED" in line for line in owner_logs)


def test_batman_voice_preset_dsp_and_neural_voiceprint_integration(tmp_path):
    import numpy as np
    from intelligence.speaker_auth import (
        extract_neural_wav_voiceprint,
        is_neural_speaker_model_ready,
    )
    from intelligence.tts import _apply_batman_dsp

    bat = TTSEngine(voice="batman")
    assert bat.preset_name == "batman"
    assert bat.voice == "en-US-ChristopherNeural"
    assert bat.pitch == "-26Hz"
    assert bat.dsp_effect == "batman"

    # Batman DSP produces finite normalized output without clipping
    sine = (0.4 * np.sin(2.0 * np.pi * 150.0 * np.arange(8000) / 16000.0)).astype(np.float32)
    processed = _apply_batman_dsp(sine, 16000)
    assert processed.ndim == 1
    assert len(processed) > len(sine)
    assert np.all(np.isfinite(processed))
    assert float(np.max(np.abs(processed))) <= 0.95

    # Transcript routing catches 'Hey Brady shutdown' even when local_stt is None
    llm = ScriptedLLM([FakeResponse(text="Hey Brady shutdown")])
    brain = BradyBrain(llm_client=llm, allowed_roots=[tmp_path])
    replies = []
    voice = VoiceAssistant(
        brain,
        speaker=lambda text: replies.append(text) or True,
        local_stt=None,
        wake_word_enabled=True,
        use_transcript_routing=True,
    )
    turns = voice.run_live_conversation(
        vad_recorder=lambda: b"RIFFfakewav",
        max_turns=5,
        on_status=lambda _m: None,
        post_tts_cooldown=0.0,
    )
    assert turns == 1
    assert llm.calls == 1  # Only transcribe_audio called; NEVER dispatched to power_action!
    assert any("Stopping voice mode" in r for r in replies)

    # Neural 512-dim CAM++ speaker embedding check (when cached model is present)
    if is_neural_speaker_model_ready():
        wav = _make_speech_like_wav(165.0, duration_s=1.0)
        emb = extract_neural_wav_voiceprint(wav)
        assert len(emb) == 512
        adv = SpeakerAuthenticator.create_advanced()
        res = adv.enroll_owner([wav], label="owner")
        assert res["engine"] == "neural_campplus_512"
        assert res["embedding_dim"] == 512
        assert adv.get_status("owner")["engine"] == "neural_campplus_512"


def test_single_voiceprint_only_lock(tmp_path):
    from fastapi.testclient import TestClient
    from interfaces.api.app import create_app
    from memory.repositories import SpeakerProfileRepository

    owner_1 = _make_speech_like_wav(165.0)
    owner_2 = _make_speech_like_wav(167.0)
    stranger = _make_speech_like_wav(1200.0)

    auth = SpeakerAuthenticator(threshold=0.80)

    # Secondary labels are rejected outright
    with pytest.raises(PermissionError, match="Only 1 owner voiceprint"):
        auth.enroll_owner([owner_1], label="guest")
    with pytest.raises(PermissionError, match="Only a single 'owner'"):
        SpeakerProfileRepository.upsert_profile(label="friend", embedding=[0.5, 0.5], sample_count=1)

    # First owner enrollment succeeds cleanly (1/1 profile)
    enrolled = auth.enroll_owner([owner_1], label="owner")
    assert enrolled["profile_count"] == 1
    assert SpeakerProfileRepository.count_profiles() == 1

    # Stranger cannot overwrite or replace the enrolled voiceprint
    with pytest.raises(PermissionError, match="existing owner verification failed"):
        auth.enroll_owner([stranger], label="owner")
    assert auth.verify_speaker(owner_2).verified is True
    assert SpeakerProfileRepository.count_profiles() == 1

    # API /speaker/enroll enforces single-owner 403 lock against strangers and extra labels
    brain = BradyBrain(llm_client=ScriptedLLM([]), allowed_roots=[tmp_path])
    app = create_app(brain=brain, api_token="vp-lock", enable_reminder_loop=False, speaker_auth=auth)
    headers = {"Authorization": "Bearer vp-lock"}
    with TestClient(app) as client:
        bad_label = client.post(
            "/speaker/enroll",
            files={"file": ("guest.wav", stranger, "audio/wav")},
            data={"label": "guest"},
            headers=headers,
        )
        assert bad_label.status_code == 403

        hijack = client.post(
            "/speaker/enroll",
            files={"file": ("stranger.wav", stranger, "audio/wav")},
            data={"label": "owner"},
            headers=headers,
        )
        assert hijack.status_code == 403

        owner_refresh = client.post(
            "/speaker/enroll",
            files={"file": ("owner.wav", owner_2, "audio/wav")},
            data={"label": "owner"},
            headers=headers,
        )
        assert owner_refresh.status_code == 200
        assert SpeakerProfileRepository.count_profiles() == 1


def test_voice_auth_fail_closed_noise_ignore_and_neural_click_resilience(tmp_path):
    from intelligence.speaker_auth import (
        DEFAULT_NEURAL_THRESHOLD,
        extract_neural_wav_voiceprint,
        is_neural_speaker_model_ready,
    )

    owner_1 = _make_speech_like_wav(165.0, leading_silence_s=0.15)
    stranger = _make_speech_like_wav(1200.0, harmonics=(1.0, 0.8, 0.6))

    auth = SpeakerAuthenticator(threshold=0.80)
    auth.enroll_owner([owner_1], label="owner")

    class ControllableStt:
        def __init__(self, text: str | None):
            self.text = text

        def transcribe_wav(self, _wav: bytes) -> str | None:
            return self.text

    llm = ScriptedLLM([FakeResponse(text="Should never be called")])
    brain = BradyBrain(llm_client=llm, allowed_roots=[tmp_path])
    stt = ControllableStt("")
    voice = VoiceAssistant(
        brain,
        speaker=lambda _t: True,
        speaker_auth=auth,
        require_speaker_auth="auto",
        local_stt=stt,
        wake_word_enabled=True,
        use_transcript_routing=True,
    )

    # 1. Silent/empty Whisper transcription on background bump -> silently ignored (no mismatch alert, 0 LLM calls)
    noise_logs = []
    res_noise = voice.handle_voice_bytes(stranger, "audio/wav", speak_reply=False, emit=noise_logs.append)
    assert res_noise.spoken_text == ""
    assert noise_logs == []
    assert llm.calls == 0

    # 2. Ambient chatter without wake word -> silently ignored (no mismatch alert, 0 LLM calls)
    stt.text = "pass me the water please"
    ambient_logs = []
    res_ambient = voice.handle_voice_bytes(stranger, "audio/wav", speak_reply=False, emit=ambient_logs.append)
    assert res_ambient.spoken_text == ""
    assert ambient_logs == []
    assert llm.calls == 0

    # 3. Stranger says wake phrase -> speaker auth blocks before LLM
    stt.text = "Hey Brady what time is it"
    blocked_logs = []
    res_stranger = voice.handle_voice_bytes(stranger, "audio/wav", speak_reply=False, emit=blocked_logs.append)
    assert res_stranger.spoken_text == UNKNOWN_SPEAKER_REPLY
    assert any("BLOCKED" in line for line in blocked_logs)
    assert llm.calls == 0

    # 4. Corrupt/unreadable or silent audio when enrolled MUST fail closed (never bypass auth!)
    res_bad = voice.handle_voice_bytes(b"RIFFbad", "audio/wav", speak_reply=False)
    assert "Could not verify voiceprint" in res_bad.spoken_text
    silent_buf = BytesIO()
    with wave.open(silent_buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00" * 1600)
    res_silent = voice.handle_voice_bytes(silent_buf.getvalue(), "audio/wav", speak_reply=False)
    assert "Could not verify voiceprint" in res_silent.spoken_text
    assert llm.calls == 0

    # 5. Profile deletion clears the lock cleanly
    assert auth.delete_profile("owner") is True
    assert auth.has_enrolled_profile("owner") is False

    # 6. Neural CAM++ handles short 0.25s audio & rejects <0.20s samples cleanly
    if is_neural_speaker_model_ready():
        assert DEFAULT_NEURAL_THRESHOLD <= 0.45
        short_wav = _make_speech_like_wav(165.0, duration_s=0.25, leading_silence_s=0.05)
        emb = extract_neural_wav_voiceprint(short_wav)
        assert len(emb) == 512
        tiny_wav = _make_speech_like_wav(165.0, duration_s=0.05, leading_silence_s=0.0)
        with pytest.raises(ValueError, match="<0.20s"):
            extract_neural_wav_voiceprint(tiny_wav)


def test_always_listen_live_mode_default_and_uia_tab_selection(tmp_path):
    import inspect
    import main
    from tools.uia_tools import PywinautoUiaBackend

    # 1. Live mode defaults to always-listening (no 'Hey Brady' wake word required)
    sig = inspect.signature(main.run_brady)
    assert sig.parameters["wake_word_enabled"].default is False

    class DirectStt:
        def __init__(self, text: str):
            self.text = text

        def transcribe_wav(self, _wav: bytes) -> str:
            return self.text

    llm = ScriptedLLM([FakeResponse(text="Opening Chrome now.")])
    brain = BradyBrain(llm_client=llm, allowed_roots=[tmp_path])
    stt = DirectStt("open chrome")
    voice = VoiceAssistant(
        brain,
        speaker=lambda _t: True,
        local_stt=stt,
        wake_word_enabled=False,
        use_transcript_routing=True,
    )
    res = voice.handle_voice_bytes(b"RIFFwav", "audio/wav", speak_reply=False)
    assert res.spoken_text == "Opening Chrome now."
    assert llm.calls == 1

    # 2. UIA backend ranks exact enabled TabItem above container/substring and activates via .select()
    events = []

    class FakeRect:
        def __init__(self, left, top, right, bottom):
            self.left, self.top, self.right, self.bottom = left, top, right, bottom

    class FakeCtrl:
        def __init__(self, name, ctype, enabled=True):
            self.element_info = SimpleNamespace(
                control_type=ctype,
                name=name,
                automation_id=name.lower().replace(" ", "_"),
                rectangle=FakeRect(100, 50, 220, 80),
                enabled=enabled,
            )

        def scroll_into_view(self):
            events.append(("scroll", self.element_info.name))

        def select(self):
            events.append(("select", self.element_info.name))

        def click_input(self):
            events.append(("click", self.element_info.name))

    fake_win = SimpleNamespace(
        descendants=lambda **kw: [
            FakeCtrl("Settings container", "Pane", enabled=True),
            FakeCtrl("Settings", "TabItem", enabled=False),
            FakeCtrl("Settings", "TabItem", enabled=True),
        ]
    )
    backend = PywinautoUiaBackend()
    backend._get_window = lambda _handle: fake_win
    out = backend.click_control(123, "Settings", control_type="TabItem")
    assert out["clicked_element"] == "Settings"
    assert ("select", "Settings") in events


def test_audit_fixes_tts_rate_thresholds_escaping_vision_guard_and_voice_stt(tmp_path, monkeypatch):
    from dataclasses import replace
    import pywinauto.keyboard
    from fastapi.testclient import TestClient

    import config.settings as cfg_mod
    import intelligence.speaker_auth as sa_mod
    import intelligence.tts as tts_mod
    import interfaces.api.app as app_mod
    from tools.computer_tools import ComputerToolkit
    from tools.uia_tools import _escape_pywinauto_type_keys

    # 1. TTSEngine respects non-default settings.tts_rate while keeping preset default when "+0%"
    monkeypatch.setattr(tts_mod, "settings", replace(cfg_mod.settings, tts_rate="+0%"))
    bat_default = TTSEngine(voice="batman")
    assert bat_default.rate == "-10%"

    monkeypatch.setattr(tts_mod, "settings", replace(cfg_mod.settings, tts_rate="+15%"))
    bat_env_rate = TTSEngine(voice="batman")
    assert bat_env_rate.rate == "+15%"
    bat_explicit = TTSEngine(voice="batman", rate="+5%")
    assert bat_explicit.rate == "+5%"

    # 2. create_advanced retains configured threshold in neural_threshold even before ONNX model is ready
    monkeypatch.setattr(sa_mod, "is_neural_speaker_model_ready", lambda: False)
    delayed_auth = SpeakerAuthenticator.create_advanced(threshold=0.62)
    assert delayed_auth.threshold == 0.62
    assert delayed_auth.neural_threshold == 0.62

    # 3. pywinauto type_keys escaping handles modifiers, braces, parens, tilde, newline, and tab safely
    escaped = _escape_pywinauto_type_keys("a+b^c%d~e(f){g}\nh\ti")
    parsed = pywinauto.keyboard.parse_keys(escaped, with_spaces=True)
    assert len(parsed) > 0

    # 4. visual_click rejects sensitive clean_target before making Vision LLM calls
    vision_llm = ScriptedLLM([FakeResponse(text='{"found": true}')])
    ct = ComputerToolkit(
        FileToolkit([tmp_path]),
        vision_llm,
        window_title_getter=lambda: "Notepad",
        screen_capturer=lambda: b"fake_png",
    )
    with pytest.raises(ApprovalRequiredError, match="Delete"):
        ct.visual_click("Delete everything")
    assert vision_llm.calls == 0

    # 5. VoiceAssistant does not call local_stt.transcribe_wav twice when it returns None
    stt_calls = {"n": 0}

    class NoneStt:
        def transcribe_wav(self, _wav_bytes):
            stt_calls["n"] += 1
            return None

    voice_llm = ScriptedLLM([
        FakeResponse(text="whats the time"),
        FakeResponse(text="It is noon."),
    ])
    brain = BradyBrain(llm_client=voice_llm, allowed_roots=[tmp_path])
    voice = VoiceAssistant(
        brain,
        speaker=lambda _t: True,
        local_stt=NoneStt(),
        use_transcript_routing=True,
    )
    v_res = voice.handle_voice_bytes(_make_speech_like_wav(165.0), "audio/wav", speak_reply=False)
    assert v_res.spoken_text == "It is noon."
    assert stt_calls["n"] == 1

    # 6. POST /voice honors BRADY_SPEAKER_AUTH=off
    monkeypatch.setattr(app_mod, "settings", replace(cfg_mod.settings, speaker_auth_mode="off"))
    api_llm = ScriptedLLM([FakeResponse(text="Voice mode open.")])
    api_brain = BradyBrain(llm_client=api_llm, allowed_roots=[tmp_path])
    app = app_mod.create_app(
        brain=api_brain,
        api_token="off-tok",
        enable_reminder_loop=False,
        speaker_auth=SpeakerAuthenticator(),
    )
    with TestClient(app) as client:
        resp = client.post(
            "/voice",
            files={"file": ("voice.wav", _make_speech_like_wav(300.0), "audio/wav")},
            headers={"Authorization": "Bearer off-tok"},
        )
        assert resp.status_code == 200
        assert resp.json()["verified"] is True
        assert resp.json()["reply"] == "Voice mode open."

