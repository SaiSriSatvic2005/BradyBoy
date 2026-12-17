from datetime import datetime, timezone
from typing import Any, Literal, Optional, Sequence
from pathlib import Path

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
from tools.browser_tools import BrowserToolkit
from tools.computer_tools import ComputerToolkit
from tools.file_tools import FileToolkit
from tools.system_tools import ALLOWED_APPS, SystemToolkit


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


class DirArg(ToolArgs):
    directory: str = Field(default=".", description="Permitted directory path to inspect or organize")


class ReadFileArg(ToolArgs):
    path: str = Field(..., description="Permitted file path to read")
    max_chars: int = Field(default=8000, ge=100, le=50000, description="Max characters to read")


class UndoFileArg(ToolArgs):
    undo_id: Optional[int] = Field(default=None, description="Optional undo log ID (defaults to latest)")


class OpenAppArg(ToolArgs):
    app_name: Literal["vscode", "notepad", "explorer", "terminal", "chrome"] = Field(
        ..., description="Allowlisted desktop application to launch"
    )
    target_path: Optional[str] = Field(
        default=None, description="Optional permitted file or project folder path to open"
    )


class PowerActionArg(ToolArgs):
    action: Literal["lock", "sleep", "shutdown", "restart"] = Field(
        ..., description="PC power action to execute (always requires confirmation)"
    )
    delay_seconds: int = Field(
        default=30,
        ge=10,
        le=3600,
        description="Grace countdown in seconds for shutdown/restart (10-3600s)",
    )


class SearchWebArg(ToolArgs):
    query: str = Field(..., description="Web search query (e.g., 'FastAPI WebSocket tutorial')")
    max_results: int = Field(default=5, ge=1, le=10, description="Max search results")


class FetchWebpageArg(ToolArgs):
    url: str = Field(..., description="Public http/https URL to read and summarize")
    max_chars: int = Field(default=6000, ge=200, le=20000, description="Max extracted chars")


class AnalyzeScreenArg(ToolArgs):
    question: str = Field(
        default="What is on my screen right now?",
        description="Specific question about what is visible on screen",
    )


class AnalyzeImageArg(ToolArgs):
    path: str = Field(..., description="Permitted image file path (.png, .jpg, .webp)")
    question: str = Field(
        default="Describe what is shown in this image.",
        description="Question about the image",
    )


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
        clean_title = title.strip() if isinstance(title, str) else ""
        if not clean_title:
            return {"success": False, "error": "Task title is required to create a task."}
        new_id = TaskRepository.create_task(title=clean_title, deadline=deadline)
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
        clean_title = title.strip() if isinstance(title, str) else ""
        clean_remind_at = remind_at.strip() if isinstance(remind_at, str) else ""
        if not clean_title or not clean_remind_at:
            return {"success": False, "error": "Both title and remind_at are required."}
        try:
            new_id = ReminderRepository.create_reminder(title=clean_title, remind_at=clean_remind_at)
        except ValueError as error:
            return {"success": False, "error": str(error)}
        return {"success": True, "reminder_id": new_id}
    if reminder_id is None:
        return {"success": False, "error": "reminder_id is required to cancel."}
    return {"success": ReminderRepository.cancel_reminder(reminder_id), "reminder_id": reminder_id}


def _build_default_registry(
    file_toolkit: FileToolkit,
    system_toolkit: SystemToolkit,
    browser_toolkit: BrowserToolkit,
    computer_toolkit: ComputerToolkit,
) -> ToolRegistry:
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
    registry.register(
        "list_permitted_directory",
        "Lists files and folders inside a permitted directory.",
        file_toolkit.list_directory,
        args_schema=DirArg,
        checks_paths=True,
    )
    registry.register(
        "read_permitted_file",
        "Reads a text file inside permitted directories with secrets redacted.",
        file_toolkit.read_file,
        args_schema=ReadFileArg,
        checks_paths=True,
    )
    registry.register(
        "plan_organize_directory",
        "Previews how loose files in a directory would be organized without moving anything.",
        file_toolkit.plan_organize_directory,
        args_schema=DirArg,
        checks_paths=True,
    )
    registry.register(
        "execute_organize_directory",
        "Organizes loose files into category folders and saves an undo log (requires approval).",
        file_toolkit.execute_organize_directory,
        args_schema=DirArg,
        risk_tier="EXTERNAL_OR_OS",
        checks_paths=True,
    )
    registry.register(
        "undo_last_file_action",
        "Reverts the most recent file organization action (requires approval).",
        file_toolkit.undo_file_action,
        args_schema=UndoFileArg,
        risk_tier="EXTERNAL_OR_OS",
    )
    registry.register(
        "get_system_info",
        "Returns current OS, Python version, allowed file roots, and free disk space.",
        system_toolkit.get_system_info,
    )
    registry.register(
        "inspect_project_status",
        "Inspects a permitted project folder for tech stack, git branch, changed files, and recent commits.",
        system_toolkit.inspect_project_status,
        args_schema=DirArg,
        checks_paths=True,
    )
    registry.register(
        "open_application",
        f"Launches an allowlisted desktop app ({', '.join(sorted(ALLOWED_APPS))}), optionally at a permitted path (requires approval).",
        system_toolkit.open_application,
        args_schema=OpenAppArg,
        risk_tier="EXTERNAL_OR_OS",
        checks_paths=True,
    )
    registry.register(
        "power_action",
        "Locks, sleeps, shuts down, or restarts the Windows PC with a cancelable countdown (requires approval).",
        system_toolkit.power_action,
        args_schema=PowerActionArg,
        risk_tier="EXTERNAL_OR_OS",
    )
    registry.register(
        "cancel_pending_shutdown",
        "Aborts a pending Windows shutdown or restart countdown immediately.",
        system_toolkit.cancel_pending_shutdown,
        risk_tier="REVERSIBLE_WRITE",
    )
    registry.register(
        "search_web",
        "Searches the public web for tutorials, docs, and information.",
        browser_toolkit.search_web,
        args_schema=SearchWebArg,
    )
    registry.register(
        "fetch_webpage",
        "Fetches and extracts readable text from a public http/https webpage safely.",
        browser_toolkit.fetch_webpage,
        args_schema=FetchWebpageArg,
    )
    registry.register(
        "analyze_screen",
        "Captures the current screen (respecting privacy blocklists) and analyzes what is visible (requires approval).",
        computer_toolkit.analyze_screen,
        args_schema=AnalyzeScreenArg,
        risk_tier="EXTERNAL_OR_OS",
    )
    registry.register(
        "analyze_image_file",
        "Reads and analyzes an image file inside permitted directories.",
        computer_toolkit.analyze_image_file,
        args_schema=AnalyzeImageArg,
        checks_paths=True,
    )

    return registry


class BradyBrain:
    """High-level facade connecting Gemini, safety approvals, sessions, and hybrid memory."""

    def __init__(
        self,
        llm_client: Any | None = None,
        session_title: str | None = None,
        allowed_roots: Sequence[Path] | None = None,
        app_launcher: Any | None = None,
        power_runner: Any | None = None,
        browser_toolkit: BrowserToolkit | None = None,
        computer_toolkit: ComputerToolkit | None = None,
    ):
        self.llm = llm_client or GeminiClient()
        self.file_toolkit = FileToolkit(allowed_roots or settings.allowed_file_roots)
        self.system_toolkit = SystemToolkit(
            self.file_toolkit,
            launcher=app_launcher,
            power_runner=power_runner,
        )
        self.browser_toolkit = browser_toolkit or BrowserToolkit()
        self.computer_toolkit = computer_toolkit or ComputerToolkit(
            self.file_toolkit, self.llm
        )
        self.registry = _build_default_registry(
            self.file_toolkit,
            self.system_toolkit,
            self.browser_toolkit,
            self.computer_toolkit,
        )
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
        if not isinstance(user_message, str) or not user_message.strip():
            raise ValueError("Message content cannot be empty.")
        clean_message = user_message.strip()
        memory_summary = self.context_builder.build(clean_message)
        turn = self.engine.run_turn(clean_message, memory_summary=memory_summary)
        if turn.approval_request is not None:
            self._pending_user_message = clean_message
            return turn

        SessionRepository.append_message(self.session_id, "user", clean_message)
        SessionRepository.append_message(self.session_id, "model", turn.reply)
        return turn

    def chat_with_media(
        self,
        user_message: str,
        media_bytes: bytes,
        mime_type: str,
    ) -> AgentTurnResult:
        """Process a multimodal message carrying an image or audio clip cleanly."""
        if not isinstance(media_bytes, (bytes, bytearray)) or not media_bytes:
            raise ValueError("Media bytes cannot be empty.")
        if len(media_bytes) > 20 * 1024 * 1024:
            raise ValueError("Attached media exceeds 20 MB limit.")
        if not isinstance(mime_type, str) or not mime_type.strip():
            raise ValueError("mime_type is required.")

        clean_mime = mime_type.strip()
        prompt_text = (
            user_message.strip()
            if isinstance(user_message, str) and user_message.strip()
            else "Analyze the attached media."
        )
        memory_summary = self.context_builder.build(prompt_text)
        media_part = types.Part.from_bytes(data=bytes(media_bytes), mime_type=clean_mime)
        turn = self.engine.run_turn(
            prompt_text,
            memory_summary=memory_summary,
            extra_parts=[media_part],
        )
        stored_label = f"[{clean_mime} attached] {prompt_text}"
        if turn.approval_request is not None:
            self._pending_user_message = stored_label
            return turn

        SessionRepository.append_message(self.session_id, "user", stored_label)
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

    def cancel_pending_tool(self) -> None:
        """Cancel a paused approval cleanly if user aborts mid-prompt."""
        self._pending_user_message = None
        self.engine.cancel_pending_approval()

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
