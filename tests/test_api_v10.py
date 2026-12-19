import threading
import time
from types import SimpleNamespace
import pytest
from fastapi.testclient import TestClient
from google.genai import types
from starlette.websockets import WebSocketDisconnect

from agent.brain import BradyBrain
from interfaces.api.app import create_app
from memory.memory_manager import save_memory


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


class FakeAPILLM:
    def __init__(self, responses):
        self._responses = list(responses)

    def generate(self, contents, system_instruction="", tools=None, model=None):
        return self._responses.pop(0)


def test_api_requires_configured_token_and_enforces_bearer_auth(tmp_path, monkeypatch):
    monkeypatch.delenv("BRADY_API_TOKEN", raising=False)
    with pytest.raises(ValueError, match="BRADY_API_TOKEN"):
        create_app(api_token="")

    brain = BradyBrain(llm_client=FakeAPILLM([]), allowed_roots=[tmp_path])
    app = create_app(brain=brain, api_token="super-secret-token", enable_reminder_loop=False)

    with TestClient(app) as client:
        root_resp = client.get("/")
        assert root_resp.status_code == 200
        assert root_resp.json()["docs"] == "/docs"
        assert client.get("/health").status_code == 200
        assert client.get("/memories").status_code == 401
        assert client.get("/memories", headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert client.get("/memories", headers={"Authorization": "Bearer super-secret-token"}).status_code == 200


def test_api_chat_tier2_lock_approval_and_memory_inspector(tmp_path):
    save_memory("preference", "User likes FastAPI.", "user_explicit")
    power_calls = []

    llm = FakeAPILLM([
        FakeResponse(function_calls=[FakeCall("power_action", {"action": "lock"})]),
        FakeResponse(text="Locked your PC."),
    ])
    brain = BradyBrain(
        llm_client=llm,
        allowed_roots=[tmp_path],
        power_runner=lambda action, delay: power_calls.append(action) or {"executed": True},
    )
    app = create_app(brain=brain, api_token="tok-123", enable_reminder_loop=False)
    headers = {"Authorization": "Bearer tok-123"}

    with TestClient(app) as client:
        # 1. Chat triggers Tier-2 pause over HTTP
        paused = client.post("/chat", json={"message": "Lock my PC"}, headers=headers)
        assert paused.status_code == 200
        data = paused.json()
        assert data["approval_request"]["tool"] == "power_action"
        assert power_calls == []

        # 2. Remote approval executes lock and finishes reply
        resumed = client.post("/approvals/tool", json={"approved": True}, headers=headers)
        assert resumed.status_code == 200
        assert resumed.json()["reply"] == "Locked your PC."
        assert power_calls == ["lock"]

        # 3. Memory & Audit inspectors return live records
        mem_resp = client.get("/memories", headers=headers).json()
        assert len(mem_resp["memories"]) == 1
        mem_id = mem_resp["memories"][0]["id"]

        audit_resp = client.get("/audit", headers=headers).json()
        assert len(audit_resp["audit_logs"]) >= 2

        assert client.delete(f"/memories/{mem_id}", headers=headers).status_code == 200
        assert client.get("/memories", headers=headers).json()["memories"] == []


def test_background_job_runs_concurrently_without_blocking_chat(tmp_path):
    job_gate = threading.Event()

    class SlowJobLLM:
        def generate(self, contents, system_instruction="", tools=None, model=None):
            job_gate.wait(timeout=3.0)
            return FakeResponse(text="Finished researching 5 FastAPI tutorials.")

    interactive_brain = BradyBrain(
        llm_client=FakeAPILLM([FakeResponse(text="You have 0 urgent tasks right now.")]),
        allowed_roots=[tmp_path],
    )
    app = create_app(
        brain=interactive_brain,
        job_brain_factory=lambda: BradyBrain(llm_client=SlowJobLLM(), allowed_roots=[tmp_path]),
        api_token="tok-123",
        enable_reminder_loop=False,
    )
    headers = {"Authorization": "Bearer tok-123"}

    with TestClient(app) as client:
        # Enqueue slow background job (returns 202 immediately)
        job_resp = client.post(
            "/jobs",
            json={"prompt": "Find 5 FastAPI tutorials"},
            headers=headers,
        )
        assert job_resp.status_code == 202
        job_id = job_resp.json()["job_id"]

        # Interactive chat works IMMEDIATELY while the background job is still waiting!
        chat_resp = client.post("/chat", json={"message": "What tasks do I have?"}, headers=headers)
        assert chat_resp.status_code == 200
        assert "0 urgent tasks" in chat_resp.json()["reply"]

        # Release the background job and poll until completed
        job_gate.set()
        for _ in range(30):
            status_resp = client.get(f"/jobs/{job_id}", headers=headers).json()
            if status_resp["status"] == "completed":
                break
            time.sleep(0.05)

        assert status_resp["status"] == "completed"
        assert "Finished researching 5 FastAPI tutorials" in status_resp["result_text"]


def test_websocket_auth_and_live_chat(tmp_path):
    brain = BradyBrain(
        llm_client=FakeAPILLM([FakeResponse(text="Hello over WebSocket!")]),
        allowed_roots=[tmp_path],
    )
    app = create_app(brain=brain, api_token="ws-secret", enable_reminder_loop=False)

    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/ws/chat?token=wrong"):
                pass

        with client.websocket_connect("/ws/chat?token=ws-secret") as ws:
            ws.send_json({"type": "ping"})
            assert ws.receive_json() == {"type": "pong"}

            ws.send_json({"type": "chat", "message": "Hi Brady"})
            msg = ws.receive_json()
            assert msg["type"] == "turn"
            assert msg["reply"] == "Hello over WebSocket!"


def test_api_hardens_websocket_booleans_json_errors_limits_and_secret_redaction(tmp_path):
    from memory.repositories import BackgroundJobRepository, SessionRepository

    power_calls = []

    class ErrorThenSecretLLM:
        def generate(self, contents, system_instruction="", tools=None, model=None):
            text = getattr(contents[-1].parts[0], "text", None) or ""
            if "lock" in text.lower():
                return FakeResponse(function_calls=[FakeCall("power_action", {"action": "lock"})])
            if contents[-1].parts[0].function_response is not None:
                return FakeResponse(text="Understood, cancelled lock.")
            raise RuntimeError('Upstream error GEMINI_API_KEY="secret_ws_999"')

    brain = BradyBrain(
        llm_client=ErrorThenSecretLLM(),
        allowed_roots=[tmp_path],
        power_runner=lambda action, delay: power_calls.append(action) or {"executed": True},
    )
    app = create_app(brain=brain, api_token="sec-tok", enable_reminder_loop=False)
    headers = {"Authorization": "Bearer sec-tok"}

    with pytest.raises(ValueError, match="positive integer"):
        BackgroundJobRepository.list_jobs(-1)
    with pytest.raises(ValueError, match="positive integer"):
        SessionRepository.get_session_messages(brain.session_id, limit=0)

    with TestClient(app) as client:
        assert client.get("/jobs?limit=-1", headers=headers).status_code == 422
        assert client.get("/audit?limit=0", headers=headers).status_code == 422
        assert client.post("/jobs", json={"prompt": "   "}, headers=headers).status_code == 400

        # Trigger Tier-2 approval pause first
        paused = client.post("/chat", json={"message": "Lock PC"}, headers=headers)
        assert paused.status_code == 200
        assert paused.json()["approval_request"]["tool"] == "power_action"

        # REST StrictBool rejects string "false" instead of coercing
        bad_rest = client.post("/approvals/tool", json={"approved": "false"}, headers=headers)
        assert bad_rest.status_code == 422
        assert power_calls == []

        with client.websocket_connect("/ws/chat?token=sec-tok") as ws:
            # Non-dict JSON and invalid JSON do not crash socket
            ws.send_json(["not", "a", "dict"])
            assert ws.receive_json()["type"] == "error"

            ws.send_text("{broken json")
            assert ws.receive_json()["type"] == "error"

            # String "false" MUST NOT approve Tier-2 OS action via bool("false") == True
            ws.send_json({"type": "approve_tool", "approved": "false"})
            ws_err = ws.receive_json()
            assert ws_err["type"] == "error"
            assert power_calls == []

            # Explicit boolean false cancels safely and completes turn
            ws.send_json({"type": "approve_tool", "approved": False})
            denied_turn = ws.receive_json()
            assert denied_turn["type"] == "turn"
            assert "cancelled lock" in denied_turn["reply"].lower()
            assert power_calls == []

            # Chat exceptions redact secrets instead of leaking them over WebSocket
            ws.send_json({"type": "chat", "message": "Trigger upstream error"})
            err_msg = ws.receive_json()
            assert err_msg["type"] == "error"
            assert "secret_ws_999" not in err_msg["detail"]
            assert "[REDACTED_SECRET]" in err_msg["detail"]

            # Socket remains healthy afterward
            ws.send_json({"type": "ping"})
            assert ws.receive_json() == {"type": "pong"}


def test_api_preference_later_deferral_and_job_event_payloads(tmp_path):
    from personalization.pending_preference_manager import create_pending_preference

    created = create_pending_preference("Prefer dark theme", "ui", "theme", 3)
    pending_id = created["pending_id"]

    brain = BradyBrain(
        llm_client=FakeAPILLM([]),
        allowed_roots=[tmp_path],
    )
    app = create_app(
        brain=brain,
        job_brain_factory=lambda: BradyBrain(
            llm_client=FakeAPILLM([FakeResponse(text="Job done cleanly!")]),
            allowed_roots=[tmp_path],
        ),
        api_token="job-tok",
        enable_reminder_loop=False,
    )
    headers = {"Authorization": "Bearer job-tok"}

    with TestClient(app) as client:
        defer = client.post(
            f"/preferences/{pending_id}",
            json={"confirmation": "later"},
            headers=headers,
        )
        assert defer.status_code == 200
        assert defer.json()["status"] == "deferred"

        # Preference stays pending for later
        prefs = client.get("/preferences/pending", headers=headers).json()["pending_preferences"]
        assert len(prefs) == 1

        with client.websocket_connect("/ws/chat?token=job-tok") as ws:
            job_resp = client.post("/jobs", json={"prompt": "Run background check"}, headers=headers)
            assert job_resp.status_code == 202
            job_json = job_resp.json()
            assert job_json["id"] == job_json["job_id"]

            event = ws.receive_json()
            assert event["type"] == "job_completed"
            assert event["job_id"] == job_json["id"]
            assert event["job"]["id"] == job_json["id"]
            assert event["job"]["result_text"] == "Job done cleanly!"


def test_interfaces_api_lazy_export_avoids_runpy_warning():
    import os
    import subprocess
    import sys

    env = {**os.environ, "BRADY_API_TOKEN": ""}
    proc = subprocess.run(
        [sys.executable, "-W", "error::RuntimeWarning", "-m", "interfaces.api.app"],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    # Fails ONLY on missing BRADY_API_TOKEN, never with RuntimeWarning!
    assert "RuntimeWarning" not in proc.stderr
    assert "BRADY_API_TOKEN" in proc.stderr


def test_desktop_voice_speaker_task_and_reminder_endpoints(tmp_path, monkeypatch):
    import io
    import time
    import wave
    from intelligence.speaker_auth import SpeakerAuthenticator
    from memory.repositories import ReminderRepository, TaskRepository

    def _make_wav() -> bytes:
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes(b"\x10\x00" * 1600)
        return buf.getvalue()

    class _DummyTTS:
        def __init__(self):
            self.voice = "en-US-AriaNeural"
            self.preset_name = "aria"
            self.is_speaking = False
            self.stopped = False

        def set_voice(self, name: str) -> str:
            self.preset_name = name.lower()
            self.voice = f"voice:{name.lower()}"
            return self.voice

        def speak(self, text: str) -> bool:
            return True

        def stop(self) -> None:
            self.stopped = True

    class _DummySTT:
        def ensure_ready_nonblocking(self) -> None:
            return None

        def transcribe_wav(self, wav_bytes: bytes) -> str:
            return "Hey Brady, check my status"

    wav_bytes = _make_wav()
    vad_state = {"remaining": 2}

    def _fake_vad() -> bytes | None:
        if vad_state["remaining"] > 0:
            vad_state["remaining"] -= 1
            return wav_bytes
        time.sleep(0.05)
        return None

    auth = SpeakerAuthenticator(embedder=lambda _b: [1.0, 0.0, 0.0, 0.0], threshold=0.6)
    monkeypatch.setattr(auth, "active_engine_label", lambda: "neural_campplus_512")

    brain = BradyBrain(
        llm_client=FakeAPILLM([
            FakeResponse(text="Done from voice."),
        ]),
        allowed_roots=[tmp_path],
    )
    app = create_app(
        brain=brain,
        api_token="desktop-test-token",
        enable_reminder_loop=False,
        speaker_auth=auth,
        tts_engine=_DummyTTS(),
        local_stt=_DummySTT(),
        vad_recorder=_fake_vad,
        mic_recorder=lambda duration_seconds=3.5: wav_bytes,
    )
    headers = {"Authorization": "Bearer desktop-test-token"}

    with TestClient(app) as client:
        st0 = client.get("/speaker/status", headers=headers)
        assert st0.status_code == 200
        assert st0.json()["enrolled"] is False

        enr = client.post("/speaker/enroll/mic", json={"phrases": 2}, headers=headers)
        assert enr.status_code == 200
        assert enr.json()["sample_count"] == 2

        st1 = client.get("/speaker/status", headers=headers)
        assert st1.status_code == 200
        assert st1.json()["enrolled"] is True

        vad_state["remaining"] = 1

        vs0 = client.get("/voice/status", headers=headers)
        assert vs0.status_code == 200
        assert vs0.json()["live_running"] is False
        assert "jenny" in vs0.json()["tts_presets"]

        vs1 = client.post(
            "/voice/settings",
            json={"speak_replies": False, "wake_word_enabled": False, "tts_voice": "jenny"},
            headers=headers,
        )
        assert vs1.status_code == 200
        assert vs1.json()["speak_replies"] is False
        assert vs1.json()["wake_word_enabled"] is False
        assert vs1.json()["tts_voice"] == "jenny"

        mic = client.post("/voice/mic", json={"speak": False}, headers=headers)
        assert mic.status_code == 200
        assert mic.json()["reply"] == "Done from voice."
        assert "check my status" in mic.json()["heard"].lower()

        live_on = client.post("/voice/live/start", headers=headers)
        assert live_on.status_code == 200
        assert live_on.json()["live_running"] is True

        live_off = client.post("/voice/live/stop", headers=headers)
        assert live_off.status_code == 200
        assert live_off.json()["live_running"] is False

        dlt = client.delete("/speaker/enroll", headers=headers)
        assert dlt.status_code == 200
        assert dlt.json()["deleted"] is True

        task_id = TaskRepository.create_task("Verify desktop app")
        tc_ok = client.post(f"/tasks/{task_id}/complete", headers=headers)
        assert tc_ok.status_code == 200
        assert tc_ok.json()["status"] == "completed"
        assert client.post("/tasks/999999/complete", headers=headers).status_code == 404

        rem_id = ReminderRepository.create_reminder("Standup", "2099-01-01T10:00:00+00:00")
        rc_ok = client.post(f"/reminders/{rem_id}/cancel", headers=headers)
        assert rc_ok.status_code == 200
        assert rc_ok.json()["status"] == "cancelled"
        assert client.post("/reminders/999999/cancel", headers=headers).status_code == 404


def test_conversation_media_pruning_and_context_cache(monkeypatch):
    from google.genai import types
    import intelligence.context_builder as cb_mod
    from core.conversation import ConversationManager
    from intelligence.context_builder import ContextBuilder

    conv = ConversationManager()
    conv.add_user_message(
        "Check this image",
        extra_parts=[types.Part.from_bytes(data=b"\x89PNG\r\n\x1a\n", mime_type="image/png")],
    )
    assert conv.prune_media_blobs() == 1
    assert conv.prune_media_blobs() == 0
    texts = [getattr(p, "text", "") for p in conv.get_contents()[0].parts]
    assert "[Processed image/png attachment]" in texts
    assert all(getattr(p, "inline_data", None) is None for p in conv.get_contents()[0].parts)

    save_memory("preference", "User builds Brady desktop with Flutter.", "user_explicit")
    builder = ContextBuilder()
    orig_retrieve = cb_mod.retrieve_memory
    db_queries = {"count": 0}

    def counted_retrieve(*args, **kwargs):
        db_queries["count"] += 1
        return orig_retrieve(*args, **kwargs)

    monkeypatch.setattr(cb_mod, "retrieve_memory", counted_retrieve)
    first = builder.build("Flutter")
    second = builder.build("Flutter")
    assert "Flutter" in first
    assert first == second
    assert db_queries["count"] == 1

    builder.invalidate()
    third = builder.build("Flutter")
    assert "Flutter" in third
    assert db_queries["count"] == 2
