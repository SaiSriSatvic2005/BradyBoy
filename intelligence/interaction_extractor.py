from typing import Any, Literal, Optional
from pydantic import BaseModel

from memory.repositories import ProjectRepository, TaskRepository
from personalization.interaction_logger import log_interaction


EXTRACTOR_SYSTEM_PROMPT = """
You classify user messages for a personal AI assistant's memory system.
Rules:
1. Set intent_type to 'hypothetical' for "what if", "suppose", "imagine", or hypothetical questions.
2. Set intent_type to 'roleplay' for "pretend", fictional scenarios, or examples.
3. Set intent_type to 'transient_query' for simple one-off questions with no real-world project, task, or workflow event.
4. Set intent_type to 'genuine' ONLY when the user states real facts, real project progress, real tasks, or real workflow requests.
5. Only fill event_type/context_key, project_name/project_update, or task_title when clearly present in a 'genuine' message.
""".strip()


class ExtractionReport(BaseModel):
    intent_type: Literal["genuine", "hypothetical", "roleplay", "transient_query"]
    event_type: Optional[str] = None
    context_key: Optional[str] = None
    project_name: Optional[str] = None
    project_update: Optional[str] = None
    task_title: Optional[str] = None


class InteractionExtractor:
    """Uses structured Gemini output to safely extract real events, projects, and tasks."""

    def __init__(self, llm_client: Any):
        self.llm = llm_client

    def extract_and_record(self, user_message: str) -> dict[str, Any]:
        try:
            raw_json = self.llm.generate_json(
                prompt=user_message,
                response_schema=ExtractionReport,
                system_instruction=EXTRACTOR_SYSTEM_PROMPT,
            )
            report = ExtractionReport.model_validate_json(raw_json)
        except Exception as error:
            return {"recorded": False, "reason": f"Extraction skipped: {error}"}

        # Hard safety gate: never learn from hypotheticals or roleplay!
        if report.intent_type != "genuine":
            return {
                "recorded": False,
                "intent_type": report.intent_type,
                "reason": f"Ignored {report.intent_type} message.",
            }

        actions: list[str] = []

        if report.event_type and report.context_key:
            logged = log_interaction(
                event_type=report.event_type,
                context_key=report.context_key,
                metadata={"source": "interaction_extractor"},
            )
            if logged.get("status") == "success":
                actions.append(f"event:{report.event_type}")

        if report.project_name and report.project_update:
            ProjectRepository.add_project_update(
                project_name=report.project_name,
                update_type="progress",
                description=report.project_update,
            )
            actions.append(f"project:{report.project_name}")

        if report.task_title:
            TaskRepository.create_task(title=report.task_title)
            actions.append(f"task:{report.task_title}")

        return {
            "recorded": bool(actions),
            "intent_type": report.intent_type,
            "actions": actions,
        }