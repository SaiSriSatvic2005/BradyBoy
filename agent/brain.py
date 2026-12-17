from datetime import datetime
from typing import Any, Literal, Optional

from pydantic import Field

from config.settings import settings
from core.agent import AgentEngine, AgentTurnResult
from core.tool_executor import ToolExecutor
from core.tool_registry import ToolArgs, ToolRegistry
from intelligence.gemini_client import GeminiClient
from memory.memory_manager import process_memory_proposal, retrieve_memory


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


def _get_time() -> str:
    return datetime.now().strftime("%I:%M:%S %p")


def _list_project_files() -> list[str]:
    hidden = {".env", ".venv", ".git", "__pycache__", ".pytest_cache"}
    return sorted(
        item.name
        for item in settings.project_root.iterdir()
        if item.name not in hidden
    )


def _build_default_registry() -> ToolRegistry:
    registry = ToolRegistry()

    registry.register(
        name="get_time",
        description="Returns the current system time.",
        handler=_get_time,
    )
    registry.register(
        name="list_files",
        description="Lists top-level files and folders in the Brady project.",
        handler=_list_project_files,
    )
    registry.register(
        name="search_memories",
        description="Searches Brady's saved long-term memories by optional category or keyword.",
        handler=lambda category=None, keyword=None: retrieve_memory(
            category=category, keyword=keyword
        ),
        args_schema=SearchMemoryArgs,
    )
    registry.register(
        name="save_user_memory",
        description="Proposes saving a new user fact or preference through Brady's memory policy.",
        handler=lambda category, content, sensitivity="non_sensitive", memory_key=None: process_memory_proposal(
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

    return registry


class BradyBrain:
    """High-level facade connecting Gemini, typed tools, and SQLite memory."""

    def __init__(self, llm_client: Any | None = None):
        self.llm = llm_client or GeminiClient()
        self.registry = _build_default_registry()
        self.executor = ToolExecutor(self.registry)
        self.engine = AgentEngine(
            llm_client=self.llm,
            registry=self.registry,
            executor=self.executor,
        )

    def _load_memory_summary(self, limit: int = 20) -> str:
        rows = retrieve_memory()[:limit]
        if not rows:
            return ""
        return "\n".join(f"- [{row['category']}] {row['content']}" for row in rows)

    def chat(self, user_message: str) -> AgentTurnResult:
        memory_summary = self._load_memory_summary()
        return self.engine.run_turn(user_message, memory_summary=memory_summary)