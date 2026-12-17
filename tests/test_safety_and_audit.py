from pydantic import Field

from core.safety import redact_secrets
from core.tool_executor import ToolExecutor
from core.tool_registry import ToolArgs, ToolRegistry
from memory.database import get_connection


class FileReadArgs(ToolArgs):
    path: str = Field(..., description="Path to read")


def _read_mock(path: str) -> str:
    return f"read:{path}"


def test_secret_redaction_masks_keys_and_tokens():
    sample = "Error with AIzaSyDUMMYKEY1234567890ABCDEF and Bearer tok_secret_123456"
    cleaned = redact_secrets(sample)
    assert "AIzaSyDUMMYKEY" not in cleaned
    assert "tok_secret_123456" not in cleaned
    assert "[REDACTED_SECRET]" in cleaned


def test_forbidden_tier_and_env_traversal_blocked_even_if_approved():
    registry = ToolRegistry()
    registry.register("read_mock", "Read file", _read_mock, args_schema=FileReadArgs)
    registry.register("nuke_disk", "Forbidden", lambda: "boom", risk_tier="FORBIDDEN")
    executor = ToolExecutor(registry)

    env_attempt = executor.execute("read_mock", {"path": "../../.env"}, approved=True)
    assert env_attempt["success"] is False
    assert env_attempt["blocked"] is True

    forbidden_tool = executor.execute("nuke_disk", {}, approved=True)
    assert forbidden_tool["success"] is False
    assert forbidden_tool["blocked"] is True


def test_tier2_tool_requires_approval_then_succeeds_when_approved():
    registry = ToolRegistry()
    registry.register(
        "open_app",
        "Opens a desktop app",
        _read_mock,
        args_schema=FileReadArgs,
        risk_tier="EXTERNAL_OR_OS",
    )
    executor = ToolExecutor(registry)

    unapproved = executor.execute("open_app", {"path": "vscode"}, approved=False)
    assert unapproved["success"] is False
    assert unapproved["approval_required"] is True

    approved_run = executor.execute("open_app", {"path": "vscode"}, approved=True)
    assert approved_run == {"success": True, "result": "read:vscode"}


def test_audit_logs_record_decisions_and_redact_secrets():
    registry = ToolRegistry()
    registry.register("read_mock", "Read file", _read_mock, args_schema=FileReadArgs)
    executor = ToolExecutor(registry)

    executor.execute("read_mock", {"path": "notes.txt"})
    executor.execute("read_mock", {"path": "GEMINI_API_KEY=AIzaSySECRETKEY999999999999"})

    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT tool_name, decision, args_summary FROM audit_logs ORDER BY id ASC"
        ).fetchall()
    finally:
        conn.close()

    assert len(rows) == 2
    assert rows[0]["decision"] == "allowed"
    assert "notes.txt" in rows[0]["args_summary"]
    assert "AIzaSySECRETKEY" not in rows[1]["args_summary"]
    assert "[REDACTED_SECRET]" in rows[1]["args_summary"]
