from io import BytesIO
import math
import struct
from types import SimpleNamespace
import wave
from fastapi.testclient import TestClient
from google.genai import types

from agent.brain import BradyBrain
from intelligence.speaker_auth import UNKNOWN_SPEAKER_REPLY, SpeakerAuthenticator
from interfaces.api.app import create_app
from memory.database import get_connection


def _make_tone_wav(freq_hz: float, duration_s: float = 0.4, sample_rate: int = 16000) -> bytes:
    """Generate a clean synthetic 16-bit mono WAV tone to represent distinct voices."""
    total = int(sample_rate * duration_s)
    samples = [
        int(12000 * math.sin(2.0 * math.pi * freq_hz * i / sample_rate))
        for i in range(total)
    ]
    buf = BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return buf.getvalue()


class FakeVoiceAuthLLM:
    def __init__(self, reply: str = "Checking your tasks now."):
        self.reply = reply
        self.called = 0

    def generate(self, contents, system_instruction="", tools=None, model=None):
        self.called += 1
        return SimpleNamespace(
            text=self.reply,
            function_calls=[],
            candidates=[
                SimpleNamespace(
                    content=types.Content(
                        role="model", parts=[types.Part.from_text(text=self.reply)]
                    )
                )
            ],
        )


def test_speaker_auth_verifies_owner_and_rejects_stranger_with_audit():
    owner_wav_1 = _make_tone_wav(180.0)
    owner_wav_2 = _make_tone_wav(182.0)
    stranger_wav = _make_tone_wav(1240.0)

    auth = SpeakerAuthenticator(threshold=0.80, fallback_passphrase="open sesame")
    enrolled = auth.enroll_owner([owner_wav_1])
    assert enrolled["enrolled"] is True

    # Same speaker passes
    ok = auth.verify_speaker(owner_wav_2)
    assert ok.verified is True
    assert ok.similarity >= 0.80

    # Different speaker gets exact rejection message and audit log
    rejected = auth.verify_speaker(stranger_wav)
    assert rejected.verified is False
    assert rejected.reply_message == UNKNOWN_SPEAKER_REPLY

    # Fallback passphrase rescues owner (e.g. during a cold)
    rescued = auth.verify_speaker(stranger_wav, passphrase="open sesame")
    assert rescued.verified is True

    conn = get_connection()
    decisions = [r["decision"] for r in conn.execute("SELECT decision FROM audit_logs ORDER BY id ASC").fetchall()]
    conn.close()
    assert decisions == ["allowed", "blocked", "allowed"]


def test_api_voice_endpoint_blocks_unknown_speaker_before_calling_llm(tmp_path):
    llm = FakeVoiceAuthLLM("Running your command!")
    brain = BradyBrain(llm_client=llm, allowed_roots=[tmp_path])
    app = create_app(
        brain=brain,
        api_token="voice-tok",
        enable_reminder_loop=False,
        speaker_auth=SpeakerAuthenticator(),
    )
    headers = {"Authorization": "Bearer voice-tok"}

    owner_wav = _make_tone_wav(200.0)
    stranger_wav = _make_tone_wav(1800.0)

    with TestClient(app) as client:
        # 1. Enroll owner voiceprint
        enroll_resp = client.post(
            "/speaker/enroll",
            files={"file": ("owner.wav", owner_wav, "audio/wav")},
            headers=headers,
        )
        assert enroll_resp.status_code == 200
        assert enroll_resp.json()["enrolled"] is True

        # 2. Stranger voice is rejected with zero LLM calls!
        stranger_resp = client.post(
            "/voice",
            files={"file": ("stranger.wav", stranger_wav, "audio/wav")},
            headers=headers,
        )
        assert stranger_resp.status_code == 200
        assert stranger_resp.json()["verified"] is False
        assert stranger_resp.json()["reply"] == UNKNOWN_SPEAKER_REPLY
        assert llm.called == 0

        # 3. Owner voice passes and invokes Gemini
        owner_resp = client.post(
            "/voice",
            files={"file": ("owner.wav", owner_wav, "audio/wav")},
            headers=headers,
        )
        assert owner_resp.status_code == 200
        assert owner_resp.json()["verified"] is True
        assert owner_resp.json()["reply"] == "Running your command!"
        assert llm.called == 1

        # 4. Media upload endpoint works for Android camera screenshots
        media_resp = client.post(
            "/chat/media",
            files={"file": ("screen.png", b"\x89PNGfake", "image/png")},
            data={"message": "What error is shown?"},
            headers=headers,
        )
        assert media_resp.status_code == 200
        assert llm.called == 2


def test_speaker_auth_rejects_empty_audio_and_malformed_wav():
    import pytest
    from intelligence.speaker_auth import extract_wav_voiceprint

    auth = SpeakerAuthenticator(fallback_passphrase="open sesame")
    with pytest.raises(ValueError, match="empty"):
        auth.verify_speaker(b"", passphrase="open sesame")

    with pytest.raises(ValueError, match="Invalid WAV|16-bit PCM"):
        extract_wav_voiceprint(b"not a wav file")


def test_delete_profile_and_api_unenroll_endpoint(tmp_path):
    brain = BradyBrain(llm_client=FakeVoiceAuthLLM("ok"), allowed_roots=[tmp_path])
    app = create_app(
        brain=brain,
        api_token="del-tok",
        enable_reminder_loop=False,
        speaker_auth=SpeakerAuthenticator(),
    )
    headers = {"Authorization": "Bearer del-tok"}
    owner_wav = _make_tone_wav(210.0)

    with TestClient(app) as client:
        enroll_resp = client.post(
            "/speaker/enroll",
            files={"file": ("owner.wav", owner_wav, "audio/wav")},
            headers=headers,
        )
        assert enroll_resp.status_code == 200
        assert enroll_resp.json()["enrolled"] is True

        del_resp = client.delete("/speaker/enroll", headers=headers)
        assert del_resp.status_code == 200
        assert del_resp.json() == {"deleted": True, "label": "owner"}

        del_again = client.delete("/speaker/enroll", headers=headers)
        assert del_again.status_code == 200
        assert del_again.json() == {"deleted": False, "label": "owner"}
