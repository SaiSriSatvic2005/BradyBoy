from types import SimpleNamespace
import pytest
from google.genai import types

from agent.brain import BradyBrain
from intelligence.voice import MAX_AUDIO_BYTES, VoiceAssistant, safe_windows_speak
from memory.repositories import SessionRepository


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


class FakeVoiceLLM:
    def __init__(self, responses):
        self._responses = list(responses)
        self.seen_parts = []

    def generate(self, contents, system_instruction="", tools=None, model=None):
        if contents and contents[-1].parts:
            self.seen_parts.append(contents[-1].parts)
        return self._responses.pop(0)


def test_voice_validates_empty_oversized_and_invalid_mime(tmp_path):
    brain = BradyBrain(llm_client=FakeVoiceLLM([]), allowed_roots=[tmp_path])
    voice = VoiceAssistant(brain, speaker=lambda text: True)

    with pytest.raises(ValueError, match="empty"):
        voice.handle_voice_bytes(b"", "audio/wav")

    with pytest.raises(ValueError, match="Unsupported audio MIME"):
        voice.handle_voice_bytes(b"abc", "image/png")

    with pytest.raises(ValueError, match="exceeds"):
        voice.handle_voice_bytes(b"x" * (MAX_AUDIO_BYTES + 1), "audio/wav")


def test_voice_request_triggers_tool_and_speaks_redacted_reply(tmp_path):
    spoken = []
    llm = FakeVoiceLLM([
        FakeResponse(function_calls=[FakeCall("get_time", {})]),
        FakeResponse(text='It is 5 PM, and secret DB_PASSWORD="hidden" stays masked.'),
    ])
    brain = BradyBrain(llm_client=llm, allowed_roots=[tmp_path])
    voice = VoiceAssistant(brain, speaker=lambda text: spoken.append(text) or True)

    res = voice.handle_voice_bytes(b"RIFFfakewav", "audio/wav", speak_reply=True)

    assert res.tts_played is True
    assert res.turn.tool_rounds == 1
    assert "hidden" not in res.spoken_text
    assert "[REDACTED_SECRET]" in res.spoken_text
    assert spoken == [res.spoken_text]
    assert llm.seen_parts[0][1].inline_data.mime_type == "audio/wav"

    msgs = SessionRepository.get_session_messages(brain.session_id)
    assert msgs[0]["content"].startswith("[audio/wav attached]")


def test_voice_file_enforces_path_jail_and_tier2_approval_prompt(tmp_path):
    allowed = tmp_path / "audio"
    allowed.mkdir()
    outside = tmp_path / "outside.wav"
    outside.write_bytes(b"RIFFdata")

    voice_file = allowed / "cmd.mp3"
    voice_file.write_bytes(b"ID3fakemp3")

    spoken = []
    llm = FakeVoiceLLM([
        FakeResponse(function_calls=[FakeCall("open_application", {"app_name": "notepad"})]),
        FakeResponse(text="Notepad is now open."),
    ])
    launched = []
    brain = BradyBrain(
        llm_client=llm,
        allowed_roots=[allowed],
        app_launcher=lambda cmd: launched.append(cmd) or 101,
    )
    voice = VoiceAssistant(brain, speaker=lambda text: spoken.append(text) or True)

    with pytest.raises(PermissionError, match="outside permitted"):
        voice.handle_voice_file(str(outside))

    paused = voice.handle_voice_file(str(voice_file), speak_reply=True)
    assert paused.turn.approval_request is not None
    assert "Permission needed to run open_application" in paused.spoken_text
    assert launched == []

    final_turn = brain.resolve_pending_tool(approved=True)
    final_voice = voice.finalize_voice_turn(final_turn, speak_reply=True)
    assert len(launched) == 1
    assert final_voice.spoken_text == "Notepad is now open."


def test_safe_windows_speak_handles_shell_metacharacters_silently():
    # Uses SetOutputToNull() and stdin so $(calc.exe) cannot inject or make noise
    ok = safe_windows_speak("Testing safe speech; $(calc.exe)", silent=True)
    assert ok is True
    assert safe_windows_speak("   ", silent=True) is False
