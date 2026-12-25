from datetime import datetime, timedelta, timezone
import json
import math
from typing import Any
from memory.database import get_connection


def _parse_utc_datetime(timestamp_str: str) -> datetime:
    if not isinstance(timestamp_str, str) or not timestamp_str.strip():
        raise ValueError("Timestamp cannot be empty.")
    try:
        parsed = datetime.fromisoformat(timestamp_str.strip())
    except ValueError as error:
        raise ValueError(
            f"Invalid ISO-8601 timestamp '{timestamp_str}'. Expected format like 2026-12-18T18:00:00+00:00."
        ) from error
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _validate_positive_limit(limit: int) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise ValueError("limit must be a positive integer.")
    return limit


class SessionRepository:
    """Manages persistent conversation sessions, messages, and summaries."""

    @staticmethod
    def create_session(title: str | None = None) -> int:
        conn = get_connection()
        try:
            cursor = conn.execute(
                "INSERT INTO sessions (title) VALUES (?)",
                (title.strip() if title else None,),
            )
            conn.commit()
            return cursor.lastrowid
        finally:
            conn.close()

    @staticmethod
    def append_message(session_id: int, role: str, content: str) -> int:
        if role not in {"user", "model"}:
            raise ValueError("Role must be 'user' or 'model'.")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("Message content cannot be empty.")

        conn = get_connection()
        try:
            cursor = conn.execute(
                """
                INSERT INTO messages (session_id, role, content)
                VALUES (?, ?, ?)
                """,
                (session_id, role, content.strip()),
            )
            conn.execute(
                "UPDATE sessions SET last_active_at = CURRENT_TIMESTAMP WHERE id = ?",
                (session_id,),
            )
            conn.commit()
            return cursor.lastrowid
        finally:
            conn.close()

    @staticmethod
    def get_session_messages(session_id: int, limit: int = 50, from_end: bool = False) -> list[dict[str, Any]]:
        _validate_positive_limit(limit)
        conn = get_connection()
        try:
            if from_end:
                rows = conn.execute(
                    """
                    SELECT id, session_id, role, content, created_at
                    FROM (
                        SELECT id, session_id, role, content, created_at
                        FROM messages
                        WHERE session_id = ?
                        ORDER BY id DESC
                        LIMIT ?
                    )
                    ORDER BY id ASC
                    """,
                    (session_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT id, session_id, role, content, created_at
                    FROM messages
                    WHERE session_id = ?
                    ORDER BY id ASC
                    LIMIT ?
                    """,
                    (session_id, limit),
                ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    @staticmethod
    def upsert_session_summary(session_id: int, summary: str) -> None:
        if not isinstance(summary, str) or not summary.strip():
            raise ValueError("Summary cannot be empty.")

        conn = get_connection()
        try:
            conn.execute(
                """
                INSERT INTO session_summaries (session_id, summary)
                VALUES (?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    summary = excluded.summary,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (session_id, summary.strip()),
            )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def get_recent_summaries(limit: int = 5) -> list[dict[str, Any]]:
        _validate_positive_limit(limit)
        conn = get_connection()
        try:
            rows = conn.execute(
                """
                SELECT
                    s.id AS session_id,
                    s.title,
                    s.last_active_at,
                    ss.summary,
                    ss.updated_at
                FROM session_summaries ss
                JOIN sessions s ON s.id = ss.session_id
                ORDER BY s.last_active_at DESC, s.id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()


class ProjectRepository:
    """Manages active projects and chronological progress updates."""

    @staticmethod
    def upsert_project(
        name: str,
        objective: str | None = None,
        technologies: str | None = None,
        current_progress: str | None = None,
        status: str | None = None,
    ) -> int:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Project name cannot be empty.")
        clean_name = name.strip()

        conn = get_connection()
        try:
            conn.execute(
                """
                INSERT INTO projects (name, objective, technologies, current_progress, status)
                VALUES (?, ?, ?, ?, COALESCE(?, 'active'))
                ON CONFLICT(name) DO UPDATE SET
                    objective = COALESCE(excluded.objective, projects.objective),
                    technologies = COALESCE(excluded.technologies, projects.technologies),
                    current_progress = COALESCE(excluded.current_progress, projects.current_progress),
                    status = COALESCE(?, projects.status),
                    updated_at = CURRENT_TIMESTAMP
                """,
                (clean_name, objective, technologies, current_progress, status, status),
            )
            row = conn.execute(
                "SELECT id FROM projects WHERE name = ?",
                (clean_name,),
            ).fetchone()
            conn.commit()
            return row["id"]
        finally:
            conn.close()

    @staticmethod
    def add_project_update(project_name: str, update_type: str, description: str) -> dict[str, Any]:
        if not isinstance(update_type, str) or not update_type.strip():
            raise ValueError("Update type cannot be empty.")
        if not isinstance(description, str) or not description.strip():
            raise ValueError("Update description cannot be empty.")
        project_id = ProjectRepository.upsert_project(project_name)
        conn = get_connection()
        try:
            cursor = conn.execute(
                """
                INSERT INTO project_updates (project_id, update_type, description)
                VALUES (?, ?, ?)
                """,
                (project_id, update_type.strip(), description.strip()),
            )
            conn.execute(
                """
                UPDATE projects
                SET current_progress = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (description.strip(), project_id),
            )
            conn.commit()
            return {"success": True, "project_id": project_id, "update_id": cursor.lastrowid}
        finally:
            conn.close()

    @staticmethod
    def list_projects(status: str = "active") -> list[dict[str, Any]]:
        conn = get_connection()
        try:
            rows = conn.execute(
                """
                SELECT id, name, objective, technologies, status, current_progress, updated_at
                FROM projects
                WHERE status = ?
                ORDER BY updated_at DESC, id DESC
                """,
                (status,),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    @staticmethod
    def get_recent_project_updates(limit: int = 10) -> list[dict[str, Any]]:
        _validate_positive_limit(limit)
        conn = get_connection()
        try:
            rows = conn.execute(
                """
                SELECT
                    p.name AS project_name,
                    pu.update_type,
                    pu.description,
                    pu.created_at
                FROM project_updates pu
                JOIN projects p ON p.id = pu.project_id
                ORDER BY pu.id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()


class TaskRepository:
    """Manages user tasks and status transitions."""

    VALID_STATUSES = {"pending", "in_progress", "completed", "cancelled"}

    @staticmethod
    def create_task(
        title: str,
        description: str | None = None,
        deadline: str | None = None,
    ) -> int:
        if not isinstance(title, str) or not title.strip():
            raise ValueError("Task title cannot be empty.")

        clean_deadline = deadline.strip() or None if isinstance(deadline, str) else deadline
        conn = get_connection()
        try:
            cursor = conn.execute(
                "INSERT INTO tasks (title, description, deadline) VALUES (?, ?, ?)",
                (title.strip(), description, clean_deadline),
            )
            conn.commit()
            return cursor.lastrowid
        finally:
            conn.close()

    @staticmethod
    def list_tasks(status: str | None = "pending") -> list[dict[str, Any]]:
        conn = get_connection()
        try:
            if status is None:
                rows = conn.execute(
                    "SELECT id, title, description, deadline, status, updated_at FROM tasks ORDER BY id DESC"
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT id, title, description, deadline, status, updated_at
                    FROM tasks
                    WHERE status = ?
                    ORDER BY id DESC
                    """,
                    (status,),
                ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    @staticmethod
    def update_task_status(task_id: int, status: str) -> bool:
        if status not in TaskRepository.VALID_STATUSES:
            raise ValueError(f"Invalid task status: {status}")

        conn = get_connection()
        try:
            cursor = conn.execute(
                """
                UPDATE tasks
                SET status = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (status, task_id),
            )
            conn.commit()
            return cursor.rowcount == 1
        finally:
            conn.close()


class ReminderRepository:
    """Manages SQLite-backed scheduled reminders."""

    @staticmethod
    def create_reminder(title: str, remind_at: str) -> int:
        if not isinstance(title, str) or not title.strip():
            raise ValueError("Reminder title cannot be empty.")
        utc_dt = _parse_utc_datetime(remind_at)

        conn = get_connection()
        try:
            cursor = conn.execute(
                "INSERT INTO reminders (title, remind_at) VALUES (?, ?)",
                (title.strip(), utc_dt.isoformat()),
            )
            conn.commit()
            return cursor.lastrowid
        finally:
            conn.close()

    @staticmethod
    def list_pending_reminders() -> list[dict[str, Any]]:
        conn = get_connection()
        try:
            rows = conn.execute(
                """
                SELECT id, title, remind_at, status, created_at
                FROM reminders
                WHERE status = 'pending'
                ORDER BY remind_at ASC, id ASC
                """
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    @staticmethod
    def get_due_reminders(now_iso: str) -> list[dict[str, Any]]:
        now_dt = _parse_utc_datetime(now_iso)
        conn = get_connection()
        try:
            rows = conn.execute(
                """
                SELECT id, title, remind_at, status
                FROM reminders
                WHERE status = 'pending'
                ORDER BY remind_at ASC, id ASC
                """
            ).fetchall()
            due: list[dict[str, Any]] = []
            for row in rows:
                item = dict(row)
                try:
                    rem_dt = _parse_utc_datetime(item["remind_at"])
                    if rem_dt <= now_dt:
                        due.append(item)
                except ValueError:
                    if item["remind_at"] <= now_iso:
                        due.append(item)
            return due
        finally:
            conn.close()

    @staticmethod
    def mark_triggered(reminder_id: int) -> bool:
        conn = get_connection()
        try:
            cursor = conn.execute(
                """
                UPDATE reminders
                SET status = 'triggered', triggered_at = CURRENT_TIMESTAMP
                WHERE id = ? AND status = 'pending'
                """,
                (reminder_id,),
            )
            conn.commit()
            return cursor.rowcount == 1
        finally:
            conn.close()

    @staticmethod
    def cancel_reminder(reminder_id: int) -> bool:
        conn = get_connection()
        try:
            cursor = conn.execute(
                "UPDATE reminders SET status = 'cancelled' WHERE id = ? AND status IN ('pending', 'triggered')",
                (reminder_id,),
            )
            conn.commit()
            return cursor.rowcount == 1
        finally:
            conn.close()

    @staticmethod
    def list_triggered_reminders(limit: int = 30) -> list[dict[str, Any]]:
        conn = get_connection()
        try:
            rows = conn.execute(
                """
                SELECT id, title, remind_at, status, created_at, triggered_at
                FROM reminders
                WHERE status = 'triggered'
                ORDER BY triggered_at DESC, id DESC
                LIMIT ?
                """,
                (max(1, min(100, int(limit))),),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    @staticmethod
    def count_triggered_reminders() -> int:
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM reminders WHERE status = 'triggered'"
            ).fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()

    @staticmethod
    def acknowledge_reminder(reminder_id: int) -> bool:
        conn = get_connection()
        try:
            cursor = conn.execute(
                "UPDATE reminders SET status = 'acknowledged' WHERE id = ? AND status IN ('triggered', 'pending')",
                (reminder_id,),
            )
            conn.commit()
            return cursor.rowcount == 1
        finally:
            conn.close()

    @staticmethod
    def acknowledge_all_triggered() -> int:
        conn = get_connection()
        try:
            cursor = conn.execute(
                "UPDATE reminders SET status = 'acknowledged' WHERE status = 'triggered'"
            )
            conn.commit()
            return int(cursor.rowcount)
        finally:
            conn.close()

    @staticmethod
    def snooze_reminder(reminder_id: int, minutes: int = 10) -> dict[str, Any] | None:
        safe_mins = max(1, min(1440, int(minutes)))
        next_dt = datetime.now(timezone.utc) + timedelta(minutes=safe_mins)
        next_iso = next_dt.isoformat()
        conn = get_connection()
        try:
            cursor = conn.execute(
                """
                UPDATE reminders
                SET status = 'pending', remind_at = ?, triggered_at = NULL
                WHERE id = ? AND status IN ('triggered', 'pending')
                """,
                (next_iso, reminder_id),
            )
            conn.commit()
            if cursor.rowcount != 1:
                return None
            row = conn.execute(
                "SELECT id, title, remind_at, status, created_at FROM reminders WHERE id = ?",
                (reminder_id,),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()


class BackgroundJobRepository:
    """Manages async background task state for non-blocking conversations."""

    @staticmethod
    def create_job(prompt: str) -> int:
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("Job prompt cannot be empty.")
        conn = get_connection()
        try:
            cursor = conn.execute(
                "INSERT INTO background_jobs (prompt, status) VALUES (?, 'queued')",
                (prompt.strip(),),
            )
            conn.commit()
            return cursor.lastrowid
        finally:
            conn.close()

    @staticmethod
    def mark_running(job_id: int) -> None:
        conn = get_connection()
        try:
            conn.execute(
                """
                UPDATE background_jobs
                SET status = 'running', started_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (job_id,),
            )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def mark_completed(job_id: int, result_text: str) -> None:
        conn = get_connection()
        try:
            conn.execute(
                """
                UPDATE background_jobs
                SET status = 'completed', result_text = ?, completed_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (result_text, job_id),
            )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def mark_failed(job_id: int, error_text: str) -> None:
        conn = get_connection()
        try:
            conn.execute(
                """
                UPDATE background_jobs
                SET status = 'failed', error_text = ?, completed_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (error_text, job_id),
            )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def recover_interrupted_jobs() -> int:
        conn = get_connection()
        try:
            cur = conn.execute(
                """
                UPDATE background_jobs
                SET status = 'failed',
                    error_text = 'Interrupted because Brady Core restarted while this job was running.',
                    completed_at = CURRENT_TIMESTAMP
                WHERE status IN ('running', 'queued')
                """
            )
            conn.commit()
            return int(cur.rowcount or 0)
        finally:
            conn.close()

    @staticmethod
    def get_job(job_id: int) -> dict[str, Any] | None:
        conn = get_connection()
        try:
            row = conn.execute(
                """
                SELECT id, prompt, status, result_text, error_text, created_at, started_at, completed_at
                FROM background_jobs
                WHERE id = ?
                """,
                (job_id,),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    @staticmethod
    def list_jobs(limit: int = 20) -> list[dict[str, Any]]:
        _validate_positive_limit(limit)
        conn = get_connection()
        try:
            rows = conn.execute(
                """
                SELECT id, prompt, status, result_text, error_text, created_at, started_at, completed_at
                FROM background_jobs
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()


class SpeakerProfileRepository:
    """Stores the single enrolled owner voiceprint embedding for speaker verification."""

    @staticmethod
    def count_profiles() -> int:
        conn = get_connection()
        try:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM speaker_profiles").fetchone()
            return int(row["cnt"]) if row else 0
        finally:
            conn.close()

    @staticmethod
    def upsert_profile(
        label: str = "owner",
        embedding: list[float] | None = None,
        sample_count: int = 1,
    ) -> int:
        clean_label = (label or "").strip()
        if not clean_label:
            raise ValueError("Speaker label cannot be empty.")
        if clean_label != "owner":
            raise PermissionError("Only a single 'owner' voiceprint is allowed.")
        if not isinstance(embedding, list) or not embedding:
            raise ValueError("Voiceprint embedding must be a non-empty list.")
        cleaned_embedding: list[float] = []
        for value in embedding:
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
                raise ValueError("Voiceprint embedding values must be finite numbers.")
            cleaned_embedding.append(float(value))
        if isinstance(sample_count, bool) or not isinstance(sample_count, int) or sample_count <= 0:
            raise ValueError("sample_count must be a positive integer.")

        payload = json.dumps(cleaned_embedding)
        conn = get_connection()
        try:
            conn.execute("DELETE FROM speaker_profiles WHERE label != 'owner'")
            conn.execute(
                """
                INSERT INTO speaker_profiles (label, embedding_json, sample_count)
                VALUES (?, ?, ?)
                ON CONFLICT(label) DO UPDATE SET
                    embedding_json = excluded.embedding_json,
                    sample_count = excluded.sample_count,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (clean_label, payload, sample_count),
            )
            row = conn.execute(
                "SELECT id FROM speaker_profiles WHERE label = ?",
                (clean_label,),
            ).fetchone()
            conn.commit()
            return int(row["id"])
        finally:
            conn.close()

    @staticmethod
    def get_profile(label: str = "owner") -> dict[str, Any] | None:
        clean_label = (label or "").strip()
        if not clean_label:
            raise ValueError("Speaker label cannot be empty.")
        conn = get_connection()
        try:
            row = conn.execute(
                """
                SELECT id, label, embedding_json, sample_count, created_at, updated_at
                FROM speaker_profiles
                WHERE label = ?
                """,
                (clean_label,),
            ).fetchone()
            if row is None:
                return None
            return {
                "id": row["id"],
                "label": row["label"],
                "embedding": json.loads(row["embedding_json"]),
                "sample_count": row["sample_count"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }
        finally:
            conn.close()

    @staticmethod
    def delete_profile(label: str = "owner") -> bool:
        clean_label = (label or "").strip()
        if not clean_label:
            raise ValueError("Speaker label cannot be empty.")
        conn = get_connection()
        try:
            cursor = conn.execute(
                "DELETE FROM speaker_profiles WHERE label = ?",
                (clean_label,),
            )
            conn.commit()
            return cursor.rowcount > 0
        finally:
            conn.close()
