from types import SimpleNamespace
import pytest
from google.genai import types

from agent.brain import BradyBrain
from intelligence.tts import safe_windows_speak
from intelligence.voice import MAX_AUDIO_BYTES, VoiceAssistant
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
        FakeResponse(function_calls=[FakeCall("power_action", {"action": "lock"})]),
        FakeResponse(text="Locked your PC."),
    ])
    power_calls = []
    brain = BradyBrain(
        llm_client=llm,
        allowed_roots=[allowed],
        power_runner=lambda action, delay: power_calls.append(action) or {"executed": True},
    )
    voice = VoiceAssistant(brain, speaker=lambda text: spoken.append(text) or True)

    with pytest.raises(PermissionError, match="outside permitted"):
        voice.handle_voice_file(str(outside))

    paused = voice.handle_voice_file(str(voice_file), speak_reply=True)
    assert paused.turn.approval_request is not None
    assert "lock your Windows PC" in paused.spoken_text
    assert power_calls == []

    final_turn = brain.resolve_pending_tool(approved=True)
    final_voice = voice.finalize_voice_turn(final_turn, speak_reply=True)
    assert power_calls == ["lock"]
    assert final_voice.spoken_text == "Locked your PC."


def test_safe_windows_speak_handles_shell_metacharacters_and_unicode_silently():
    # Uses SetOutputToNull() and Base64 UTF-8 stdin so $(calc.exe) cannot inject and Unicode survives
    ok = safe_windows_speak("Testing safe speech — Unicode ’ quote; $(calc.exe)", silent=True)
    assert ok is True
    assert safe_windows_speak("   ", silent=True) is False


def test_transcribe_audio_normalizes_mime_type(tmp_path):
    llm = FakeVoiceLLM([FakeResponse(text="Hello Brady")])
    brain = BradyBrain(llm_client=llm, allowed_roots=[tmp_path])
    voice = VoiceAssistant(brain, speaker=lambda text: True)

    transcript = voice.transcribe_audio(b"RIFFfakewav", "  AUDIO/WAV  ")
    assert transcript == "Hello Brady"
    assert llm.seen_parts[0][1].inline_data.mime_type == "audio/wav"


def test_voice_handle_microphone_and_validation(tmp_path):
    from intelligence.voice import record_microphone_wav

    with pytest.raises(ValueError, match="between 0.2 and 60.0"):
        record_microphone_wav(duration_seconds=0.05)
    with pytest.raises(ValueError, match="positive integer"):
        record_microphone_wav(sample_rate=0)

    spoken = []
    llm = FakeVoiceLLM([FakeResponse(text="I heard your microphone request!")])
    brain = BradyBrain(llm_client=llm, allowed_roots=[tmp_path])
    voice = VoiceAssistant(
        brain,
        speaker=lambda text: spoken.append(text) or True,
        recorder=lambda duration_seconds=None, wait_for_stop=None: b"RIFFmicwav",
    )

    res = voice.handle_microphone(duration_seconds=2.0, speak_reply=True)
    assert res.tts_played is True
    assert res.spoken_text == "I heard your microphone request!"
    assert llm.seen_parts[0][1].inline_data.mime_type == "audio/wav"


def test_live_voice_conversation_vad_silence_spoken_approval_and_recovery(tmp_path):
    from intelligence.voice import parse_spoken_approval, record_vad_utterance_wav

    assert parse_spoken_approval("Yes, go ahead!") is True
    assert parse_spoken_approval("No, cancel that.") is False
    assert parse_spoken_approval("maybe later") is None
    assert parse_spoken_approval("yes no") is None

    with pytest.raises(ValueError, match="positive"):
        record_vad_utterance_wav(silence_seconds=0)

    power_calls = []
    spoken = []
    # Utterance 1: None (silence timeout -> skipped)
    # Utterance 2: "Lock my PC" -> Tier-2 pause -> spoken "Yes, approve" -> "PC locked."
    # Utterance 3: transient error -> speaks fallback and continues
    # Utterance 4: "What time is it?" -> "It is noon."
    vad_clips = iter([
        None,
        b"RIFFclip1",
        b"RIFFconfirm_yes",
        b"RIFFclip2",
        b"RIFFclip3",
    ])
    llm = FakeVoiceLLM([
        FakeResponse(function_calls=[FakeCall("power_action", {"action": "lock"})]),
        FakeResponse(text="Yes, approve"),  # transcribe_audio for approval
        FakeResponse(text="PC locked."),
        RuntimeError("Transient network drop"),
        FakeResponse(text="It is noon."),
    ])

    class FlakyVoiceLLM(FakeVoiceLLM):
        def generate(self, contents, system_instruction="", tools=None, model=None):
            item = self._responses.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

    brain = BradyBrain(
        llm_client=FlakyVoiceLLM(llm._responses),
        allowed_roots=[tmp_path],
        power_runner=lambda action, delay: power_calls.append(action) or {"executed": True},
    )
    voice = VoiceAssistant(brain, speaker=lambda text: spoken.append(text) or True)

    completed = voice.run_live_conversation(
        vad_recorder=lambda: next(vad_clips),
        max_turns=2,
        on_status=lambda _msg: None,
        post_tts_cooldown=0.0,
    )

    assert completed == 2
    assert power_calls == ["lock"]
    assert any("lock your Windows PC" in s for s in spoken)
    assert "PC locked." in spoken
    assert "Sorry, something went wrong. Please try again." in spoken
    assert spoken[-1] == "It is noon."
