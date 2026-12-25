"""Brady Recall Lite — zero-video event-driven work timeline in SQLite FTS5.

Stores only lightweight metadata (timestamp, app name, sanitized window title, optional action
summary/URL domain). Never captures screenshots, never stores video, strictly skips password
managers / incognito / banking / `.env` titles via `core.safety.is_sensitive_window_title`,
and auto-prunes records older than `retention_days`.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re
import sqlite3
from typing import Any

from core.safety import is_sensitive_window_title, redact_secrets
from memory.database import get_connection


_TOKEN_RE = re.compile(r"[a-zA-Z0-9_]+")


def _safe_fts_query(raw: str) -> str:
    tokens = [t for t in _TOKEN_RE.findall(raw or "") if len(t) >= 2]
    if not tokens:
        return ""
    return " OR ".join(f'"{t}"*' for t in tokens[:8])


class RecallLite:
    """Zero-video searchable timeline of apps, window titles, and completed Brady actions."""

    def __init__(self, db_path: Any = None, retention_days: int = 30):
        self.db_path = db_path
        self.retention_days = max(1, min(365, int(retention_days)))
        self._last_signature: tuple[str, str, str] | None = None
        self._has_fts = self._init_schema()

    def _init_schema(self) -> bool:
        conn = get_connection(self.db_path)
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS recall_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    app_name TEXT NOT NULL DEFAULT '',
                    window_title TEXT NOT NULL DEFAULT '',
                    action_summary TEXT NOT NULL DEFAULT '',
                    domain TEXT NOT NULL DEFAULT '',
                    recorded_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_recall_recorded_at ON recall_events(recorded_at DESC)"
            )
            has_fts = True
            try:
                conn.execute(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS recall_fts
                    USING fts5(event_id UNINDEXED, app_name, window_title, action_summary, domain)
                    """
                )
            except sqlite3.Error:
                has_fts = False
            conn.commit()
            return has_fts
        finally:
            conn.close()

    def record_event(
        self,
        *,
        app_name: str = "",
        window_title: str = "",
        action_summary: str = "",
        domain: str = "",
        dedupe_consecutive: bool = True,
    ) -> dict[str, Any]:
        """Log a single non-sensitive timeline event; returns {recorded: bool, reason?}."""
        raw_title = (window_title or "").strip()
        raw_app = (app_name or "").strip()
        raw_action = (action_summary or "").strip()
        raw_domain = (domain or "").strip()[:120]

        if not (raw_title or raw_app or raw_action):
            return {"recorded": False, "reason": "empty"}

        # Hard privacy blocklist across title, app name, and summary
        for candidate in (raw_title, raw_app, raw_domain):
            matched = is_sensitive_window_title(candidate)
            if matched is not None:
                return {"recorded": False, "reason": f"privacy_blocked:{matched}"}

        clean_app = redact_secrets(raw_app)[:100]
        clean_title = redact_secrets(raw_title)[:240]
        clean_action = redact_secrets(raw_action)[:320]
        sig = (clean_app.lower(), clean_title.lower(), clean_action.lower())
        if dedupe_consecutive and sig == self._last_signature:
            return {"recorded": False, "reason": "duplicate"}

        now_iso = datetime.now(timezone.utc).isoformat()
        conn = get_connection(self.db_path)
        try:
            cur = conn.execute(
                """
                INSERT INTO recall_events (app_name, window_title, action_summary, domain, recorded_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (clean_app, clean_title, clean_action, raw_domain, now_iso),
            )
            event_id = int(cur.lastrowid)
            if self._has_fts:
                try:
                    conn.execute(
                        """
                        INSERT INTO recall_fts (event_id, app_name, window_title, action_summary, domain)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (event_id, clean_app, clean_title, clean_action, raw_domain),
                    )
                except sqlite3.Error:
                    self._has_fts = False
            conn.commit()
            self._last_signature = sig
            return {"recorded": True, "id": event_id, "recorded_at": now_iso}
        finally:
            conn.close()

    def search_timeline(self, query: str = "", *, limit: int = 20) -> list[dict[str, Any]]:
        """Search timeline events by keyword (FTS5 BM25 with LIKE fallback), or return recent events."""
        lim = max(1, min(100, int(limit)))
        clean_q = (query or "").strip()
        conn = get_connection(self.db_path)
        try:
            if not clean_q:
                rows = conn.execute(
                    """
                    SELECT id, app_name, window_title, action_summary, domain, recorded_at
                    FROM recall_events
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (lim,),
                ).fetchall()
                return [dict(r) for r in rows]

            if self._has_fts:
                fts_q = _safe_fts_query(clean_q)
                if fts_q:
                    try:
                        rows = conn.execute(
                            """
                            SELECT e.id, e.app_name, e.window_title, e.action_summary, e.domain, e.recorded_at,
                                   bm25(recall_fts) AS rank_score
                            FROM recall_fts
                            JOIN recall_events e ON e.id = recall_fts.event_id
                            WHERE recall_fts MATCH ?
                            ORDER BY rank_score ASC, e.id DESC
                            LIMIT ?
                            """,
                            (fts_q, lim),
                        ).fetchall()
                        if rows:
                            return [{**dict(r), "search_mode": "fts5_bm25"} for r in rows]
                    except sqlite3.Error:
                        pass

            escaped = clean_q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            like = f"%{escaped}%"
            rows = conn.execute(
                """
                SELECT id, app_name, window_title, action_summary, domain, recorded_at
                FROM recall_events
                WHERE app_name LIKE ? ESCAPE '\\'
                   OR window_title LIKE ? ESCAPE '\\'
                   OR action_summary LIKE ? ESCAPE '\\'
                   OR domain LIKE ? ESCAPE '\\'
                ORDER BY id DESC
                LIMIT ?
                """,
                (like, like, like, like, lim),
            ).fetchall()
            return [{**dict(r), "search_mode": "like_fallback"} for r in rows]
        finally:
            conn.close()

    def prune_old_events(self, days: int | None = None, *, max_rows: int = 20000) -> int:
        """Delete events older than `days` and cap total rows to keep SQLite small."""
        keep_days = max(1, min(365, int(days if days is not None else self.retention_days)))
        cutoff = (datetime.now(timezone.utc) - timedelta(days=keep_days)).isoformat()
        conn = get_connection(self.db_path)
        try:
            old_ids = [
                int(r[0])
                for r in conn.execute(
                    "SELECT id FROM recall_events WHERE recorded_at < ?",
                    (cutoff,),
                ).fetchall()
            ]
            excess_rows = conn.execute(
                """
                SELECT id FROM recall_events
                WHERE id NOT IN (
                    SELECT id FROM recall_events ORDER BY id DESC LIMIT ?
                )
                """,
                (max(100, int(max_rows)),),
            ).fetchall()
            drop_ids = sorted(set(old_ids) | {int(r[0]) for r in excess_rows})
            if not drop_ids:
                return 0
            placeholders = ",".join("?" for _ in drop_ids)
            conn.execute(f"DELETE FROM recall_events WHERE id IN ({placeholders})", drop_ids)
            if self._has_fts:
                try:
                    conn.execute(f"DELETE FROM recall_fts WHERE event_id IN ({placeholders})", drop_ids)
                except sqlite3.Error:
                    pass
            conn.commit()
            return len(drop_ids)
        finally:
            conn.close()

    def clear_all(self) -> int:
        conn = get_connection(self.db_path)
        try:
            cnt = int(conn.execute("SELECT COUNT(*) FROM recall_events").fetchone()[0])
            conn.execute("DELETE FROM recall_events")
            if self._has_fts:
                try:
                    conn.execute("DELETE FROM recall_fts")
                except sqlite3.Error:
                    pass
            conn.commit()
            self._last_signature = None
            return cnt
        finally:
            conn.close()
