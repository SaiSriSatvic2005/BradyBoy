import json
import sqlite3
from types import SimpleNamespace
import pytest
from google.genai import types
from pydantic import Field

from agent.brain import BradyBrain
from core.agent import AgentEngine
from core.safety import AuditLogger, SafetyPolicyEngine, redact_secrets
from core.tool_executor import ToolExecutor
from core.tool_registry import ToolArgs, ToolRegistry
from intelligence.gemini_client import GeminiClient
from intelligence.interaction_extractor import InteractionExtractor
from memory.database import get_connection
from memory.memory_manager import save_memory
from memory.repositories import ProjectRepository, SessionRepository
from personalization.interaction_logger import log_interaction
from personalization.pending_preference_manager import create_pending_preference
from personalization.personalization_engine import run_personalization
from personalization.personalization_policy import decide_personalization_action


class TaskArgs(ToolArgs):
    action: str
    title: str


class PathArgs(ToolArgs):
    path: str


def test_gemini_client_exposes_generate_json():
    assert hasattr(GeminiClient, "generate_json")

    client = GeminiClient(api_key="test-key")
    fake_models = SimpleNamespace(
        generate_content=lambda model, contents, config: SimpleNamespace(text='{"ok": true}')
    )
    client._client = SimpleNamespace(models=fake_models)

    result = client.generate_json(prompt="hi", response_schema=TaskArgs)
    assert result == '{"ok": true}'


def test_interaction_extractor_handles_whitespace_without_crashing():
    class WhitespaceLLM:
        def generate_json(self, prompt, response_schema, system_instruction="", model=None):
            return json.dumps({
                "intent_type": "genuine",
                "event_type": "   ",
                "context_key": "  ",
                "project_name": "   ",
                "project_update": "   ",
                "task_title": "   ",
            })

    outcome = InteractionExtractor(WhitespaceLLM()).extract_and_record("Hello!")
    assert outcome["recorded"] is False
    assert ProjectRepository.list_projects() == []


def test_audit_logger_warns_instead_of_silently_swallowing_sqlite_errors():
    conn = get_connection()
    conn.execute("DROP TABLE audit_logs")
    conn.commit()
    conn.close()

    with pytest.warns(RuntimeWarning, match="AuditLogger failed"):
        AuditLogger().record("get_time", "SAFE_READ", "allowed", {}, "ok")


def test_redact_secrets_masks_quoted_and_json_values():
    raw_env = 'GEMINI_API_KEY="secret_xyz_123" password=\'my_secret_pw\''
    cleaned_env = redact_secrets(raw_env)
    assert "secret_xyz_123" not in cleaned_env
    assert "my_secret_pw" not in cleaned_env

    registry = ToolRegistry()
    registry.register("task", "Task", lambda action, title: "ok", args_schema=TaskArgs)
    executor = ToolExecutor(registry)
    executor.execute("task", {"action": "create", "title": '{"password": "my_secret_password"}'})

    conn = get_connection()
    row = conn.execute("SELECT args_summary FROM audit_logs ORDER BY id DESC LIMIT 1").fetchone()
    conn.close()
    assert "my_secret_password" not in row["args_summary"]
    assert "[REDACTED_SECRET]" in row["args_summary"]


def test_unknown_risk_tier_fails_closed():
    registry = ToolRegistry()
    with pytest.raises(ValueError, match="Invalid risk_tier"):
        registry.register("bad", "Bad tool", lambda: "x", risk_tier="TYPO_TIER")

    decision = SafetyPolicyEngine().evaluate("TYPO_TIER", "bad", {})
    assert decision.action == "BLOCK"


def test_non_path_tool_allows_credentials_in_task_title_while_path_tool_blocks():
    registry = ToolRegistry()
    registry.register(
        "manage_task",
        "Manage tasks",
        lambda action, title: f"{action}:{title}",
        args_schema=TaskArgs,
        risk_tier="REVERSIBLE_WRITE",
    )
    registry.register(
        "read_file",
        "Read file",
        lambda path: path,
        args_schema=PathArgs,
        checks_paths=True,
    )
    executor = ToolExecutor(registry)

    task_res = executor.execute("manage_task", {"action": "create", "title": "Rotate credentials"})
    assert task_res["success"] is True

    path_res = executor.execute("read_file", {"path": "C:/secrets/credentials.json"})
    assert path_res["success"] is False
    assert path_res["blocked"] is True


def test_executor_rejects_non_dict_falsy_raw_args():
    registry = ToolRegistry()
    registry.register("ping", "Ping", lambda: "pong")
    executor = ToolExecutor(registry)

    res = executor.execute("ping", [])
    assert res["success"] is False
    assert "expected dict" in res["error"]


def test_save_memory_populates_timestamps_on_alter_migrated_table():
    # Simulate legacy table where created_at/updated_at were added via ALTER TABLE (no DEFAULT)
    conn = get_connection()
    conn.execute("DROP TABLE pending_memory_actions")
    conn.execute("DROP TABLE memories")
    conn.execute("CREATE TABLE memories (id INTEGER PRIMARY KEY AUTOINCREMENT, information TEXT)")
    conn.execute("ALTER TABLE memories ADD COLUMN category TEXT")
    conn.execute("ALTER TABLE memories ADD COLUMN content TEXT")
    conn.execute("ALTER TABLE memories ADD COLUMN status TEXT DEFAULT 'active'")
    conn.execute("ALTER TABLE memories ADD COLUMN source TEXT DEFAULT 'legacy'")
    conn.execute("ALTER TABLE memories ADD COLUMN confidence REAL")
    conn.execute("ALTER TABLE memories ADD COLUMN memory_key TEXT")
    conn.execute("ALTER TABLE memories ADD COLUMN created_at TEXT")
    conn.execute("ALTER TABLE memories ADD COLUMN updated_at TEXT")
    conn.commit()
    conn.close()

    saved = save_memory("preference", "Timestamps must not be null.", "test")
    assert saved["success"] is True

    conn = get_connection()
    row = conn.execute(
        "SELECT created_at, updated_at FROM memories WHERE id = ?", (saved["memory_id"],)
    ).fetchone()
    conn.close()
    assert row["created_at"] is not None
    assert row["updated_at"] is not None


def test_failed_llm_call_rolls_back_conversation_and_session_messages():
    class FailingThenWorkingLLM:
        def __init__(self):
            self.calls = []
            self.fail_next = True

        def generate(self, contents, system_instruction="", tools=None, model=None):
            self.calls.append([m.role for m in contents])
            if self.fail_next:
                self.fail_next = False
                raise RuntimeError("Simulated Gemini outage")
            return SimpleNamespace(
                text="Recovered cleanly!",
                function_calls=[],
                candidates=[
                    SimpleNamespace(
                        content=types.Content(
                            role="model", parts=[types.Part.from_text(text="Recovered cleanly!")]
                        )
                    )
                ],
            )

    llm = FailingThenWorkingLLM()
    brain = BradyBrain(llm_client=llm)

    with pytest.raises(RuntimeError, match="Simulated Gemini outage"):
        brain.chat("First failing message")

    # Failed turn must NOT leave an orphan user message in DB or ConversationManager
    assert SessionRepository.get_session_messages(brain.session_id) == []
    assert brain.engine.conversation.get_contents() == []

    turn = brain.chat("Second working message")
    assert turn.reply == "Recovered cleanly!"
    assert llm.calls[1] == ["user"]
    assert [m["role"] for m in SessionRepository.get_session_messages(brain.session_id)] == [
        "user",
        "model",
    ]


def test_expired_pending_preference_does_not_block_new_proposals_and_bool_rejected():
    assert decide_personalization_action("e", "c", occurrences=True)["action"] == "REJECT"

    # Expired proposal in DB must be cleaned up when creating a new proposal
    old = create_pending_preference("Old pref", "requested_commit_message", "successful_development_milestone", 3)
    conn = get_connection()
    conn.execute(
        "UPDATE pending_preferences SET expires_at = ? WHERE id = ?",
        ("2000-01-01T00:00:00+00:00", old["pending_id"]),
    )
    conn.commit()
    conn.close()

    for _ in range(3):
        log_interaction("requested_commit_message", "successful_development_milestone")

    run_res = run_personalization(dry_run=False)
    assert run_res["outcomes"][0]["pending_result"]["status"] == "success"


def test_add_project_update_preserves_completed_status():
    ProjectRepository.upsert_project("FinishedApp", status="completed")
    ProjectRepository.add_project_update("FinishedApp", "note", "Archived release notes")

    assert ProjectRepository.list_projects(status="active") == []
    completed = ProjectRepository.list_projects(status="completed")
    assert len(completed) == 1
    assert completed[0]["current_progress"] == "Archived release notes"


def test_redact_secrets_masks_prefixed_env_and_json_keys():
    from core.safety import redact_value

    raw = 'DB_PASSWORD=hunter2 OPENAI_API_KEY="sk_test_999" AUTH_TOKEN=\'tok_abc_123\''
    cleaned = redact_secrets(raw)
    assert "hunter2" not in cleaned
    assert "sk_test_999" not in cleaned
    assert "tok_abc_123" not in cleaned
    assert cleaned.count("[REDACTED_SECRET]") == 3

    redacted_dict = redact_value({"db_password": "hunter2", "title": "safe"})
    assert redacted_dict["db_password"] == "[REDACTED_SECRET]"
    assert redacted_dict["title"] == "safe"


def test_reminder_normalizes_z_and_timezone_offsets_and_rejects_bad_times():
    from memory.repositories import ReminderRepository

    with pytest.raises(ValueError, match="Invalid ISO-8601"):
        ReminderRepository.create_reminder("Bad time", "tomorrow at 5pm")

    z_id = ReminderRepository.create_reminder("UTC Z reminder", "2026-12-18T10:00:00Z")
    ist_id = ReminderRepository.create_reminder("IST reminder", "2026-12-18T15:00:00+05:30")  # 09:30 UTC
    later_id = ReminderRepository.create_reminder("Later UTC", "2026-12-18T12:00:00Z")

    due = ReminderRepository.get_due_reminders("2026-12-18T10:00:00.500000+00:00")
    due_ids = [r["id"] for r in due]
    assert ist_id in due_ids
    assert z_id in due_ids
    assert later_id not in due_ids
