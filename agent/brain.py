from datetime import datetime, timezone
from typing import Any, Literal, Optional

from google.genai import types
from pydantic import Field

from config.settings import settings
from core.agent import AgentEngine, AgentTurnResult
from core.tool_executor import ToolExecutor
from core.tool_registry import ToolArgs, ToolRegistry
from intelligence.context_builder import ContextBuilder
from intelligence.gemini_client import GeminiClient
from intelligence.interaction_extractor import InteractionExtractor
from memory.memory_manager import process_memory_proposal, retrieve_memory
from memory.repositories import (
    ProjectRepository,
    ReminderRepository,
    SessionRepository,
    TaskRepository,
)


class SearchMemoryArgs(ToolArgs):
    category: Optional[
        Literal["preference", "background", "skill", "long_term_goal", "interest"]
    ] = Field(default=None, description="Optional memory category filter")
    keyword: Optional[str] = Field(default=None, description="Optional keyword to search")


class SaveMemoryArgs(ToolArgs):
    category: Literal["preference", "background", "skill", "long_term_goal", "interest"] = Field(
        ..., description="Category of the memory"
    )
    content: str = Field(..., description="Clear factual statement to remember")
    sensitivity: Literal["non_sensitive", "sensitive"] = Field(
        default="non_sensitive",
        description="Use 'sensitive' for private, financial, health, credential, or address info",
    )
    memory_key: Optional[str] = Field(
        default=None,
        description="Optional unique key for tracking updates to the same topic",
    )


class ManageTaskArgs(ToolArgs):
    action: Literal["create", "complete"] = Field(..., description="Create or complete a task")
    title: Optional[str] = Field(default=None, description="Task title (required for create)")
    task_id: Optional[int] = Field(default=None, description="Task ID (required for complete)")
    deadline: Optional[str] = Field(default=None, description="Optional deadline text")


class ManageReminderArgs(ToolArgs):
    action: Literal["create", "list", "cancel"] = Field(
        ..., description="Create, list, or cancel a reminder"
    )
    title: Optional[str] = Field(default=None, description="Reminder title (for create)")
    remind_at: Optional[str] = Field(
        default=None,
        description="ISO-8601 UTC timestamp such as 2026-12-18T18:00:00+00:00 (for create)",
    )
    reminder_id: Optional[int] = Field(default=None, description="Reminder ID (for cancel)")


def _get_time() -> str:
    return datetime.now().strftime("%I:%M:%S %p")


def _list_project_files() -> list[str]:
    hidden = {".env", ".venv", ".git", "__pycache__", ".pytest_cache"}
    return sorted(
        item.name
        for item in settings.project_root.iterdir()
        if item.name not in hidden
    )


def _list_projects_and_tasks() -> dict[str, Any]:
    return {
        "projects": ProjectRepository.list_projects(status="active"),
        "pending_tasks": TaskRepository.list_tasks(status="pending"),
    }


def _manage_task(
    action: str,
    title: str | None = None,
    task_id: int | None = None,
    deadline: str | None = None,
) -> dict[str, Any]:
    if action == "create":
        if not title:
            return {"success": False, "error": "Task title is required to create a task."}
        new_id = TaskRepository.create_task(title=title, deadline=deadline)
        return {"success": True, "task_id": new_id}

    if task_id is None:
        return {"success": False, "error": "task_id is required to complete a task."}
    updated = TaskRepository.update_task_status(task_id=task_id, status="completed")
    return {"success": updated, "task_id": task_id}


def _manage_reminder(
    action: str,
    title: str | None = None,
    remind_at: str | None = None,
    reminder_id: int | None = None,
) -> dict[str, Any]:
    if action == "list":
        return {"success": True, "reminders": ReminderRepository.list_pending_reminders()}
    if action == "create":
        if not title or not remind_at:
            return {"success": False, "error": "Both title and remind_at are required."}
        new_id = ReminderRepository.create_reminder(title=title, remind_at=remind_at)
        return {"success": True, "reminder_id": new_id}
    if reminder_id is None:
        return {"success": False, "error": "reminder_id is required to cancel."}
    return {"success": ReminderRepository.cancel_reminder(reminder_id), "reminder_id": reminder_id}


def _build_default_registry() -> ToolRegistry:
    registry = ToolRegistry()

    registry.register("get_time", "Returns the current system time.", _get_time)
    registry.register(
        "list_files",
        "Lists top-level files and folders in the Brady project.",
        _list_project_files,
    )
    registry.register(
        "search_memories",
        "Searches Brady's saved long-term memories by optional category or keyword.",
        lambda category=None, keyword=None: retrieve_memory(category=category, keyword=keyword),
        args_schema=SearchMemoryArgs,
    )
    registry.register(
        "save_user_memory",
        "Proposes saving a new user fact or preference through Brady's memory policy.",
        lambda category, content, sensitivity="non_sensitive", memory_key=None: process_memory_proposal(
            category=category,
            content=content,
            source="assistant_tool",
            classification="new",
            sensitivity=sensitivity,
            confidence=0.9,
            memory_key=memory_key,
        ),
        args_schema=SaveMemoryArgs,
        risk_tier="REVERSIBLE_WRITE",
    )
    registry.register(
        "list_projects_and_tasks",
        "Lists active projects and pending tasks so Brady can continue ongoing work.",
        _list_projects_and_tasks,
    )
    registry.register(
        "manage_task",
        "Creates a new task or marks an existing pending task as completed.",
        _manage_task,
        args_schema=ManageTaskArgs,
        risk_tier="REVERSIBLE_WRITE",
    )
    registry.register(
        "manage_reminder",
        "Creates, lists, or cancels scheduled reminders.",
        _manage_reminder,
        args_schema=ManageReminderArgs,
        risk_tier="REVERSIBLE_WRITE",
    )

    return registry


class BradyBrain:
    """High-level facade connecting Gemini, safety approvals, sessions, and hybrid memory."""

    def __init__(self, llm_client: Any | None = None, session_title: str | None = None):
        self.llm = llm_client or GeminiClient()
        self.registry = _build_default_registry()
        self.executor = ToolExecutor(self.registry)
        self.engine = AgentEngine(
            llm_client=self.llm,
            registry=self.registry,
            executor=self.executor,
        )
        self.context_builder = ContextBuilder()
        self.extractor = InteractionExtractor(self.llm)
        self.session_id = SessionRepository.create_session(title=session_title)
        self._pending_user_message: str | None = None

    def get_startup_briefing(self) -> str:
        """Return a short proactive greeting including due reminders and prior context."""
        lines: list[str] = []
        now_iso = datetime.now(timezone.utc).isoformat()
        due_reminders = ReminderRepository.get_due_reminders(now_iso)
        for rem in due_reminders:
            lines.append(f"Reminder due [#{rem['id']}]: {rem['title']} (at {rem['remind_at']})")
            ReminderRepository.mark_triggered(rem["id"])

        projects = ProjectRepository.list_projects(status="active")[:2]
        tasks = TaskRepository.list_tasks(status="pending")[:3]
        summaries = SessionRepository.get_recent_summaries(limit=1)

        if projects:
            lines.append(
                "Active project(s): "
                + ", ".join(f"{p['name']} ({p.get('current_progress') or 'active'})" for p in projects)
            )
        if tasks:
            lines.append(
                "Pending task(s): "
                + ", ".join(f"[#{t['id']}] {t['title']}" for t in tasks)
            )
        if summaries:
            lines.append(f"Last session: {summaries[0]['summary']}")

        return "\n".join(lines)

    def chat(self, user_message: str) -> AgentTurnResult:
        memory_summary = self.context_builder.build(user_message)
        turn = self.engine.run_turn(user_message, memory_summary=memory_summary)
        if turn.approval_request is not None:
            self._pending_user_message = user_message
            return turn

        SessionRepository.append_message(self.session_id, "user", user_message)
        SessionRepository.append_message(self.session_id, "model", turn.reply)
        return turn

    def resolve_pending_tool(self, approved: bool) -> AgentTurnResult:
        """Approve or deny a paused Tier-2 tool call and finish the turn."""
        try:
            turn = self.engine.resolve_approval(approved=approved)
        except Exception:
            self._pending_user_message = None
            raise

        if turn.approval_request is None and self._pending_user_message is not None:
            SessionRepository.append_message(self.session_id, "user", self._pending_user_message)
            SessionRepository.append_message(self.session_id, "model", turn.reply)
            self._pending_user_message = None
        return turn

    def end_session(self, use_llm: bool = True) -> str | None:
        """Summarize and persist the current session for future cross-session recall."""
        messages = SessionRepository.get_session_messages(self.session_id)
        if not messages:
            return None

        transcript = "\n".join(f"{m['role']}: {m['content']}" for m in messages[-12:])
        summary = ""

        if use_llm:
            try:
                prompt = (
                    "Summarize what the user worked on and any decisions/next steps "
                    "in 1-2 concise sentences:\n\n" + transcript
                )
                resp = self.llm.generate(
                    contents=[types.Content(role="user", parts=[types.Part.from_text(text=prompt)])],
                    system_instruction="Write a factual 1-2 sentence session summary.",
                )
                summary = (getattr(resp, "text", None) or "").strip()
            except Exception:
                summary = ""

        if not summary:
            user_msgs = [m["content"] for m in messages if m["role"] == "user"]
            summary = "User discussed: " + "; ".join(msg[:80] for msg in user_msgs[-3:])

        SessionRepository.upsert_session_summary(self.session_id, summary)
        return summary
