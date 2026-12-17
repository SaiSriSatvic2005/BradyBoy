from memory.repositories import ProjectRepository, SessionRepository, TaskRepository


def test_session_messages_and_summary_persist():
    session_id = SessionRepository.create_session("Evening Brady Coding")
    SessionRepository.append_message(session_id, "user", "Let's build repositories.")
    SessionRepository.append_message(session_id, "model", "Sure! Starting with sessions.")
    SessionRepository.upsert_session_summary(session_id, "Built SessionRepository.")
    SessionRepository.upsert_session_summary(session_id, "Built Session, Project, and Task repos.")

    msgs = SessionRepository.get_session_messages(session_id)
    assert len(msgs) == 2
    assert msgs[0]["role"] == "user"
    assert msgs[1]["role"] == "model"

    summaries = SessionRepository.get_recent_summaries()
    assert len(summaries) == 1
    assert summaries[0]["summary"] == "Built Session, Project, and Task repos."


def test_project_upsert_preserves_existing_fields_and_tracks_updates():
    p_id1 = ProjectRepository.upsert_project(
        name="Brady",
        objective="Personal AI assistant",
        technologies="Python, SQLite, Gemini",
    )
    # Updating only progress must keep objective & technologies intact!
    p_id2 = ProjectRepository.upsert_project(
        name="Brady",
        current_progress="Started v0.6 repositories",
    )
    assert p_id1 == p_id2

    projects = ProjectRepository.list_projects()
    assert len(projects) == 1
    assert projects[0]["objective"] == "Personal AI assistant"
    assert projects[0]["current_progress"] == "Started v0.6 repositories"

    ProjectRepository.add_project_update("Brady", "milestone", "Finished v0.5 tests")
    updates = ProjectRepository.get_recent_project_updates()
    assert len(updates) == 1
    assert updates[0]["project_name"] == "Brady"


def test_task_lifecycle():
    task_id = TaskRepository.create_task("Write context builder", deadline="2026-12-19")
    pending = TaskRepository.list_tasks("pending")
    assert len(pending) == 1
    assert pending[0]["title"] == "Write context builder"

    assert TaskRepository.update_task_status(task_id, "completed") is True
    assert TaskRepository.list_tasks("pending") == []
    assert len(TaskRepository.list_tasks("completed")) == 1