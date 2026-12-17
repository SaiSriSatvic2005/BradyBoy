from intelligence.context_builder import ContextBuilder
from memory.memory_manager import save_memory
from memory.repositories import ProjectRepository, SessionRepository, TaskRepository


def test_context_builder_assembles_projects_tasks_and_sessions():
    save_memory("preference", "Prefer concise Python explanations.", "user_explicit")
    ProjectRepository.upsert_project("Brady", current_progress="Building v0.6 context engine")
    TaskRepository.create_task("Implement interaction extractor", deadline="2026-12-20")

    sid = SessionRepository.create_session("Yesterday Session")
    SessionRepository.upsert_session_summary(sid, "Completed v0.5 refactor and 25 tests.")

    briefing = ContextBuilder().build("What was I working on yesterday?")

    assert "Prefer concise Python explanations." in briefing
    assert "Brady: Building v0.6 context engine" in briefing
    assert "Implement interaction extractor" in briefing
    assert "Completed v0.5 refactor and 25 tests." in briefing


def test_context_builder_respects_max_char_budget():
    for i in range(15):
        save_memory("interest", f"Topic number {i} " + ("x" * 60), "user_explicit")

    briefing = ContextBuilder(max_chars=250).build("Topic")
    assert len(briefing) <= 250
    assert briefing.endswith("...")