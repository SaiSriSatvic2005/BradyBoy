from types import SimpleNamespace
import pytest
from google.genai import types
from pydantic import Field
from tenacity import wait_none

from agent.brain import BradyBrain
from core.agent import AgentEngine
from core.tool_executor import ToolExecutor
from core.tool_registry import ToolArgs, ToolRegistry
from intelligence.gemini_client import GeminiClient
from memory.database import get_connection
from memory.repositories import ReminderRepository, SessionRepository


class AppArgs(ToolArgs):
    app: str = Field(..., description="App name")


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


class FakeApprovalLLM:
    def __init__(self, responses):
        self._responses = list(responses)
        self.seen_contents = []

    def generate(self, contents, system_instruction="", tools=None, model=None):
        self.seen_contents.append(contents)
        return self._responses.pop(0)


def test_tier2_approval_pause_and_approve_resumes_cleanly():
    executed = []
    registry = ToolRegistry()
    registry.register("get_note", "Read note", lambda: "project notes")
    registry.register(
        "open_app",
        "Open desktop app",
        lambda app: executed.append(app) or f"opened:{app}",
        args_schema=AppArgs,
        risk_tier="EXTERNAL_OR_OS",
    )

    llm = FakeApprovalLLM([
        FakeResponse(function_calls=[
            FakeCall("get_note", {}),
            FakeCall("open_app", {"app": "VS Code"}),
            FakeCall("get_note", {}),
        ]),
        FakeResponse(text="Opened VS Code and checked your project notes."),
    ])

    engine = AgentEngine(llm, registry, ToolExecutor(registry))
    paused = engine.run_turn("Open VS Code and check notes")

    assert paused.approval_request is not None
    assert paused.approval_request.tool == "open_app"
    assert executed == []

    resumed = engine.resolve_approval(approved=True)
    assert resumed.approval_request is None
    assert executed == ["VS Code"]
    assert resumed.reply == "Opened VS Code and checked your project notes."

    # All 3 tool responses from the mixed batch must be delivered to Gemini
    tool_resp_parts = llm.seen_contents[1][-1].parts
    assert len(tool_resp_parts) == 3


def test_tier2_approval_denied_records_audit_and_lets_gemini_reply():
    executed = []
    registry = ToolRegistry()
    registry.register(
        "open_app",
        "Open desktop app",
        lambda app: executed.append(app) or "opened",
        args_schema=AppArgs,
        risk_tier="EXTERNAL_OR_OS",
    )

    llm = FakeApprovalLLM([
        FakeResponse(function_calls=[FakeCall("open_app", {"app": "Terminal"})]),
        FakeResponse(text="Understood, I did not open Terminal."),
    ])

    brain = BradyBrain(llm_client=llm)
    brain.registry = registry
    brain.executor = ToolExecutor(registry)
    brain.engine = AgentEngine(llm, registry, brain.executor)

    paused = brain.chat("Open Terminal")
    assert paused.approval_request is not None

    # User must not be persisted until the paused turn completes
    assert SessionRepository.get_session_messages(brain.session_id) == []

    denied = brain.resolve_pending_tool(approved=False)
    assert executed == []
    assert denied.reply == "Understood, I did not open Terminal."

    msgs = SessionRepository.get_session_messages(brain.session_id)
    assert [m["role"] for m in msgs] == ["user", "model"]

    conn = get_connection()
    decisions = [
        r["decision"]
        for r in conn.execute("SELECT decision FROM audit_logs ORDER BY id ASC").fetchall()
    ]
    conn.close()
    assert decisions == ["approval_required", "rejected"]


def test_gemini_client_retries_transient_errors_but_not_missing_key():
    no_key_client = GeminiClient(api_key="", retry_wait=wait_none())
    with pytest.raises(ValueError, match="GEMINI_API_KEY"):
        no_key_client.generate([])

    attempts = {"count": 0}

    def flaky_generate_content(model, contents, config):
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise TimeoutError("Temporary network glitch")
        return SimpleNamespace(text="Success after retry!")

    client = GeminiClient(api_key="fake-key", max_attempts=3, retry_wait=wait_none())
    client._client = SimpleNamespace(models=SimpleNamespace(generate_content=flaky_generate_content))

    resp = client.generate(contents=[])
    assert resp.text == "Success after retry!"
    assert attempts["count"] == 3


def test_reminders_create_due_trigger_and_startup_briefing():
    due_id = ReminderRepository.create_reminder("Team standup", "2000-01-01T09:00:00+00:00")
    future_id = ReminderRepository.create_reminder("Next year goal", "2099-01-01T09:00:00+00:00")
    cancel_id = ReminderRepository.create_reminder("Cancel me", "2099-01-02T09:00:00+00:00")
    assert ReminderRepository.cancel_reminder(cancel_id) is True

    brain = BradyBrain(llm_client=FakeApprovalLLM([]))
    briefing = brain.get_startup_briefing()

    assert "Team standup" in briefing
    assert "Next year goal" not in briefing
    assert "Cancel me" not in briefing

    # Due reminder should now be marked triggered so it won't fire twice
    pending_ids = [r["id"] for r in ReminderRepository.list_pending_reminders()]
    assert pending_ids == [future_id]
    assert due_id not in pending_ids
