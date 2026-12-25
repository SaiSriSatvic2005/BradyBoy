"""Hybrid SQLite FTS5 BM25 search and bi-temporal validity helpers for Brady's memories.

Zero-breaking migration:
- Checks `PRAGMA table_info(memories)` before adding optional `valid_from`, `valid_to`,
  and `superseded_by` columns.
- Builds an external-content-free `memories_fts` FTS5 table when SQLite supports FTS5,
  and transparently falls back to LIKE ranking when FTS5 is unavailable.
"""

from __future__ import annotations

from datetime import datetime, timezone
import re
import sqlite3
from typing import Any

from memory.database import get_connection


_TOKEN_RE = re.compile(r"[a-zA-Z0-9_]+")


def _safe_fts_query(raw: str) -> str:
    tokens = [t for t in _TOKEN_RE.findall(raw or "") if len(t) >= 2]
    if not tokens:
        return ""
    return " OR ".join(f'"{t}"*' for t in tokens[:8])


def ensure_bitemporal_columns(conn) -> bool:
    """Safely add bi-temporal columns to `memories` if missing. Returns True if present."""
    try:
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(memories)").fetchall()}
    except sqlite3.Error:
        return False
    if not cols:
        return False
    changed = False
    for col_name, col_def in (
        ("valid_from", "TEXT"),
        ("valid_to", "TEXT"),
        ("superseded_by", "INTEGER"),
    ):
        if col_name not in cols:
            conn.execute(f"ALTER TABLE memories ADD COLUMN {col_name} {col_def}")
            changed = True
    if changed:
        conn.commit()
    return True


def _ensure_fts_table(conn) -> bool:
    try:
        conn.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts
            USING fts5(memory_id UNINDEXED, category, content, memory_key)
            """
        )
        return True
    except sqlite3.Error:
        return False


def sync_memory_fts(conn, memory_id: int | None = None) -> bool:
    """Sync one or all active memories into the FTS5 index (no-op if FTS5 unsupported)."""
    if not _ensure_fts_table(conn):
        return False
    if memory_id is not None:
        conn.execute("DELETE FROM memories_fts WHERE memory_id = ?", (int(memory_id),))
        row = conn.execute(
            "SELECT id, category, content, memory_key FROM memories WHERE id = ? AND status = 'active'",
            (int(memory_id),),
        ).fetchone()
        if row is not None and row["content"]:
            conn.execute(
                "INSERT INTO memories_fts (memory_id, category, content, memory_key) VALUES (?, ?, ?, ?)",
                (int(row["id"]), str(row["category"] or ""), str(row["content"]), str(row["memory_key"] or "")),
            )
        return True

    conn.execute("DELETE FROM memories_fts")
    rows = conn.execute(
        "SELECT id, category, content, memory_key FROM memories WHERE status = 'active' AND content IS NOT NULL"
    ).fetchall()
    conn.executemany(
        "INSERT INTO memories_fts (memory_id, category, content, memory_key) VALUES (?, ?, ?, ?)",
        [
            (int(r["id"]), str(r["category"] or ""), str(r["content"]), str(r["memory_key"] or ""))
            for r in rows
        ],
    )
    return True


def remove_memory_fts(conn, memory_id: int) -> None:
    try:
        if _ensure_fts_table(conn):
            conn.execute("DELETE FROM memories_fts WHERE memory_id = ?", (int(memory_id),))
    except sqlite3.Error:
        pass


def search_memories_hybrid(
    query: str,
    *,
    category: str | None = None,
    limit: int = 12,
    as_of_iso: str | None = None,
    db_path: Any = None,
) -> list[dict[str, Any]]:
    """Search active memories using FTS5 BM25 ranking with graceful LIKE fallback."""
    clean_q = (query or "").strip()
    clean_cat = category.strip().lower() if isinstance(category, str) and category.strip() else None
    lim = max(1, min(100, int(limit)))

    conn = get_connection(db_path)
    try:
        has_bitemporal = ensure_bitemporal_columns(conn)
        has_fts = _ensure_fts_table(conn)
        if has_fts:
            cnt = conn.execute("SELECT COUNT(*) FROM memories_fts").fetchone()[0]
            mem_cnt = conn.execute("SELECT COUNT(*) FROM memories WHERE status = 'active'").fetchone()[0]
            if mem_cnt > 0 and cnt == 0:
                sync_memory_fts(conn)
                conn.commit()

        results: list[dict[str, Any]] = []
        if has_fts and clean_q:
            fts_q = _safe_fts_query(clean_q)
            if fts_q:
                sql = """
                    SELECT m.id, m.category, m.content, m.status, m.memory_key,
                           bm25(memories_fts) AS rank_score
                """
                if has_bitemporal:
                    sql += ", m.valid_from, m.valid_to, m.superseded_by"
                sql += """
                    FROM memories_fts
                    JOIN memories m ON m.id = memories_fts.memory_id
                    WHERE memories_fts MATCH ? AND m.status = 'active'
                """
                params: list[Any] = [fts_q]
                if clean_cat:
                    sql += " AND m.category = ?"
                    params.append(clean_cat)
                if has_bitemporal and as_of_iso:
                    sql += " AND (m.valid_from IS NULL OR m.valid_from <= ?)"
                    sql += " AND (m.valid_to IS NULL OR m.valid_to > ?)"
                    params.extend([as_of_iso, as_of_iso])
                elif has_bitemporal:
                    sql += " AND m.valid_to IS NULL AND m.superseded_by IS NULL"
                sql += " ORDER BY rank_score ASC LIMIT ?"
                params.append(lim)
                try:
                    rows = conn.execute(sql, params).fetchall()
                    for r in rows:
                        item = dict(r)
                        item["search_mode"] = "fts5_bm25"
                        results.append(item)
                    if results:
                        return results
                except sqlite3.Error:
                    pass

        # Fallback: parameterized LIKE matching (works even without FTS5 or for exact substrings)
        sql = "SELECT id, category, content, status, memory_key"
        if has_bitemporal:
            sql += ", valid_from, valid_to, superseded_by"
        sql += " FROM memories WHERE status = 'active' AND content IS NOT NULL"
        params = []
        if clean_cat:
            sql += " AND category = ?"
            params.append(clean_cat)
        if clean_q:
            escaped = clean_q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            sql += " AND content LIKE ? ESCAPE '\\'"
            params.append(f"%{escaped}%")
        if has_bitemporal and as_of_iso:
            sql += " AND (valid_from IS NULL OR valid_from <= ?)"
            sql += " AND (valid_to IS NULL OR valid_to > ?)"
            params.extend([as_of_iso, as_of_iso])
        elif has_bitemporal:
            sql += " AND valid_to IS NULL AND superseded_by IS NULL"
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(lim)
        rows = conn.execute(sql, params).fetchall()
        return [{**dict(r), "search_mode": "like_fallback"} for r in rows]
    finally:
        conn.close()


def supersede_memory(
    old_memory_id: int,
    new_content: str,
    *,
    source: str = "user_update",
    db_path: Any = None,
) -> dict[str, Any]:
    """Close out an old memory fact with `valid_to` and insert its replacement linked via `superseded_by`."""
    clean_new = (new_content or "").strip()
    if not clean_new:
        return {"success": False, "message": "New content cannot be empty."}
    now_iso = datetime.now(timezone.utc).isoformat()
    conn = get_connection(db_path)
    try:
        ensure_bitemporal_columns(conn)
        conn.execute("BEGIN IMMEDIATE")
        old_row = conn.execute(
            "SELECT * FROM memories WHERE id = ? AND status = 'active'",
            (int(old_memory_id),),
        ).fetchone()
        if old_row is None:
            conn.rollback()
            return {"success": False, "message": "Active memory not found."}

        cur = conn.execute(
            """
            INSERT INTO memories (category, content, source, confidence, memory_key, valid_from, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            """,
            (
                old_row["category"],
                clean_new,
                source,
                old_row["confidence"] if old_row["confidence"] is not None else 1.0,
                old_row["memory_key"],
                now_iso,
            ),
        )
        new_id = int(cur.lastrowid)
        conn.execute(
            """
            UPDATE memories
            SET valid_to = ?, superseded_by = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (now_iso, new_id, int(old_memory_id)),
        )
        remove_memory_fts(conn, int(old_memory_id))
        sync_memory_fts(conn, new_id)
        conn.commit()
        return {"success": True, "old_memory_id": int(old_memory_id), "new_memory_id": new_id, "valid_from": now_iso}
    except sqlite3.Error as err:
        conn.rollback()
        return {"success": False, "message": str(err)}
    finally:
        conn.close()
