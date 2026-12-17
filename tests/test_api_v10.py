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
