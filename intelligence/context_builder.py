import re

from memory.database import get_connection, get_db_path
from memory.memory_manager import retrieve_memory
from memory.repositories import ProjectRepository, SessionRepository, TaskRepository


def _tokenize(text: str) -> set[str]:
    """Extract lowercase words (length >= 3) for simple relevance scoring."""
    return {word for word in re.findall(r"[a-zA-Z0-9_]+", text.lower()) if len(word) >= 3}


class ContextBuilder:
    """Builds a bounded, relevant 1-page briefing from Brady's SQLite memory."""

    def __init__(self, max_chars: int = 3000):
        self.max_chars = max_chars
        self._cached_stamp: tuple[object, ...] | None = None
        self._cached_snapshot: tuple[list[dict], list[dict], list[dict], list[dict]] | None = None

    def invalidate(self) -> None:
        self._cached_stamp = None
        self._cached_snapshot = None

    @staticmethod
    def _db_stamp() -> tuple[object, ...] | None:
        target = get_db_path()
        if target == ":memory:":
            return None
        try:
            conn = get_connection()
            try:
                row = conn.execute(
                    """
                    SELECT
                        (SELECT COUNT(*) FROM memories) AS m_cnt,
                        (SELECT COALESCE(MAX(updated_at), '') FROM memories) AS m_upd,
                        (SELECT COUNT(*) FROM projects) AS p_cnt,
                        (SELECT COALESCE(MAX(updated_at), '') FROM projects) AS p_upd,
                        (SELECT COUNT(*) FROM tasks) AS t_cnt,
                        (SELECT COALESCE(MAX(updated_at), '') FROM tasks) AS t_upd,
                        (SELECT COUNT(*) FROM session_summaries) AS s_cnt,
                        (SELECT COALESCE(MAX(updated_at), '') FROM session_summaries) AS s_upd
                    """
                ).fetchone()
                return (str(target), *tuple(row)) if row is not None else None
            finally:
                conn.close()
        except Exception:
            return None

    def _load_snapshot(self) -> tuple[list[dict], list[dict], list[dict], list[dict]]:
        stamp = self._db_stamp()
        if stamp is not None and stamp == self._cached_stamp and self._cached_snapshot is not None:
            return self._cached_snapshot

        memories = [dict(row) for row in retrieve_memory()]
        projects = ProjectRepository.list_projects(status="active")[:5]
        tasks = TaskRepository.list_tasks(status="pending")[:8]
        summaries = SessionRepository.get_recent_summaries(limit=5)
        snapshot = (memories, projects, tasks, summaries)
        if stamp is not None:
            self._cached_stamp = stamp
            self._cached_snapshot = snapshot
        return snapshot

    def _score_text(self, query_tokens: set[str], candidate_text: str) -> int:
        if not query_tokens:
            return 0
        return len(query_tokens & _tokenize(candidate_text))

    def build(self, user_query: str = "") -> str:
        query_tokens = _tokenize(user_query)
        sections: list[str] = []

        memories, projects, tasks, summaries = self._load_snapshot()

        # 1. Core user memories (relevant ones ranked first)
        if memories:
            ranked_memories = sorted(
                memories,
                key=lambda m: self._score_text(query_tokens, m.get("content") or ""),
                reverse=True,
            )[:12]
            lines = [
                f"- [{m.get('category') or 'general'}] {m.get('content') or ''}"
                for m in ranked_memories
                if m.get("content")
            ]
            if lines:
                sections.append("Saved Preferences & Facts:\n" + "\n".join(lines))

        # 2. Active projects and latest progress
        if projects:
            lines = []
            for p in projects:
                progress = p.get("current_progress") or p.get("objective") or "No progress logged yet"
                lines.append(f"- {p['name']}: {progress}")
            sections.append("Active Projects:\n" + "\n".join(lines))

        # 3. Pending tasks
        if tasks:
            lines = []
            for t in tasks:
                due = f" (due {t['deadline']})" if t.get("deadline") else ""
                lines.append(f"- [#{t['id']}] {t['title']}{due}")
            sections.append("Pending Tasks:\n" + "\n".join(lines))

        # 4. Recent session summaries ("What was I working on yesterday?")
        if summaries:
            ranked_summaries = sorted(
                summaries,
                key=lambda s: self._score_text(query_tokens, s["summary"]),
                reverse=True,
            )[:3]
            lines = [
                f"- ({s['last_active_at']}) {s.get('title') or 'Session'}: {s['summary']}"
                for s in ranked_summaries
            ]
            sections.append("Recent Sessions:\n" + "\n".join(lines))

        briefing = "\n\n".join(sections).strip()
        if len(briefing) > self.max_chars:
            return briefing[: self.max_chars - 3].rstrip() + "..."
        return briefing