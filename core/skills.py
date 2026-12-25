"""Progressive Skill Crystallization — replay verified multi-step workflows with 0 LLM tokens.

Stores reusable parameterized tool sequences inside SQLite (`skills` table). Every step
executes through the standard `ToolExecutor` so permissions, approval gates, privacy checks,
and audit logging stay 100% intact. If any step fails or hits a drift condition, replay stops
immediately and returns structured diagnostics rather than blindly clicking onward.
"""

from __future__ import annotations

import json
import re
from typing import Any

from memory.database import begin_immediate, get_connection


_PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}")
_FORBIDDEN_SKILL_TOOLS = frozenset({"delete_skill", "save_skill", "run_skill"})


def _ensure_skills_table(conn) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS skills (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            trigger_phrase TEXT NOT NULL DEFAULT '',
            description TEXT NOT NULL DEFAULT '',
            steps_json TEXT NOT NULL,
            params_json TEXT NOT NULL DEFAULT '[]',
            use_count INTEGER NOT NULL DEFAULT 0,
            success_count INTEGER NOT NULL DEFAULT 0,
            last_used_at TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )


def _substitute_placeholders(value: Any, params: dict[str, Any]) -> Any:
    if isinstance(value, str):
        # Exact full-string match preserves non-string param types (int, bool, list)
        full_match = _PLACEHOLDER_RE.fullmatch(value)
        if full_match and full_match.group(1) in params:
            return params[full_match.group(1)]

        def _repl(match: re.Match[str]) -> str:
            key = match.group(1)
            return str(params[key]) if key in params else match.group(0)

        return _PLACEHOLDER_RE.sub(_repl, value)
    if isinstance(value, list):
        return [_substitute_placeholders(v, params) for v in value]
    if isinstance(value, dict):
        return {k: _substitute_placeholders(v, params) for k, v in value.items()}
    return value


def _extract_placeholders(obj: Any) -> list[str]:
    found: list[str] = []
    if isinstance(obj, str):
        for m in _PLACEHOLDER_RE.finditer(obj):
            if m.group(1) not in found:
                found.append(m.group(1))
    elif isinstance(obj, list):
        for item in obj:
            for key in _extract_placeholders(item):
                if key not in found:
                    found.append(key)
    elif isinstance(obj, dict):
        for val in obj.values():
            for key in _extract_placeholders(val):
                if key not in found:
                    found.append(key)
    return found


def _validate_steps(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not isinstance(steps, list) or not steps:
        raise ValueError("Skill must contain at least one step.")
    if len(steps) > 25:
        raise ValueError("Skill cannot exceed 25 steps.")
    normalized: list[dict[str, Any]] = []
    for idx, step in enumerate(steps, start=1):
        if not isinstance(step, dict):
            raise ValueError(f"Step {idx} must be an object with 'tool' and optional 'args'.")
        tool_name = str(step.get("tool") or "").strip()
        if not tool_name:
            raise ValueError(f"Step {idx} is missing a tool name.")
        if tool_name in _FORBIDDEN_SKILL_TOOLS:
            raise ValueError(f"Tool '{tool_name}' cannot be embedded inside a skill (prevents recursion).")
        args = step.get("args")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            raise ValueError(f"Step {idx} 'args' must be a JSON object.")
        normalized.append({"tool": tool_name, "args": args})
    return normalized


class SkillStore:
    """SQLite-backed store and safe zero-token runner for crystallized multi-step skills."""

    def __init__(self, db_path: Any = None):
        self.db_path = db_path
        conn = get_connection(self.db_path)
        try:
            _ensure_skills_table(conn)
            conn.commit()
        finally:
            conn.close()

    def save_skill(
        self,
        name: str,
        steps: list[dict[str, Any]],
        *,
        trigger_phrase: str = "",
        description: str = "",
    ) -> dict[str, Any]:
        clean_name = re.sub(r"\s+", " ", str(name or "")).strip()
        if not clean_name or len(clean_name) > 80:
            raise ValueError("Skill name must be 1-80 characters.")
        normalized_steps = _validate_steps(steps)
        params = _extract_placeholders(normalized_steps)
        clean_trigger = re.sub(r"\s+", " ", str(trigger_phrase or clean_name)).strip()[:160]
        clean_desc = str(description or "").strip()[:400]

        with begin_immediate(self.db_path) as conn:
            _ensure_skills_table(conn)
            existing = conn.execute(
                "SELECT id FROM skills WHERE LOWER(name) = LOWER(?)",
                (clean_name,),
            ).fetchone()
            steps_json = json.dumps(normalized_steps, ensure_ascii=False)
            params_json = json.dumps(params, ensure_ascii=False)
            if existing is not None:
                skill_id = int(existing["id"])
                conn.execute(
                    """
                    UPDATE skills
                    SET name = ?, trigger_phrase = ?, description = ?,
                        steps_json = ?, params_json = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    (clean_name, clean_trigger, clean_desc, steps_json, params_json, skill_id),
                )
                updated = True
            else:
                cur = conn.execute(
                    """
                    INSERT INTO skills (name, trigger_phrase, description, steps_json, params_json)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (clean_name, clean_trigger, clean_desc, steps_json, params_json),
                )
                skill_id = int(cur.lastrowid)
                updated = False

        return {
            "saved": True,
            "updated": updated,
            "id": skill_id,
            "name": clean_name,
            "trigger_phrase": clean_trigger,
            "description": clean_desc,
            "params": params,
            "step_count": len(normalized_steps),
        }

    def list_skills(self, query: str | None = None) -> list[dict[str, Any]]:
        conn = get_connection(self.db_path)
        try:
            _ensure_skills_table(conn)
            q = (query or "").strip().lower()
            if q:
                pattern = f"%{q}%"
                rows = conn.execute(
                    """
                    SELECT id, name, trigger_phrase, description, steps_json, params_json,
                           use_count, success_count, last_used_at, created_at, updated_at
                    FROM skills
                    WHERE LOWER(name) LIKE ? OR LOWER(trigger_phrase) LIKE ? OR LOWER(description) LIKE ?
                    ORDER BY use_count DESC, updated_at DESC
                    """,
                    (pattern, pattern, pattern),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT id, name, trigger_phrase, description, steps_json, params_json,
                           use_count, success_count, last_used_at, created_at, updated_at
                    FROM skills
                    ORDER BY use_count DESC, updated_at DESC
                    """
                ).fetchall()
            return [self._row_to_dict(r) for r in rows]
        finally:
            conn.close()

    def get_skill(self, identifier: int | str) -> dict[str, Any] | None:
        conn = get_connection(self.db_path)
        try:
            _ensure_skills_table(conn)
            if isinstance(identifier, int) or (isinstance(identifier, str) and identifier.isdigit()):
                row = conn.execute("SELECT * FROM skills WHERE id = ?", (int(identifier),)).fetchone()
            else:
                clean = str(identifier or "").strip()
                row = conn.execute(
                    "SELECT * FROM skills WHERE LOWER(name) = LOWER(?) OR LOWER(trigger_phrase) = LOWER(?)",
                    (clean, clean),
                ).fetchone()
            return self._row_to_dict(row) if row is not None else None
        finally:
            conn.close()

    def delete_skill(self, identifier: int | str) -> dict[str, Any]:
        target = self.get_skill(identifier)
        if target is None:
            return {"deleted": False, "message": f"Skill '{identifier}' not found."}
        with begin_immediate(self.db_path) as conn:
            conn.execute("DELETE FROM skills WHERE id = ?", (target["id"],))
        return {"deleted": True, "id": target["id"], "name": target["name"]}

    def run_skill(
        self,
        identifier: int | str,
        executor: Any,
        *,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Replay a saved skill step-by-step through ToolExecutor (stops safely on error/approval)."""
        skill = self.get_skill(identifier)
        if skill is None:
            return {"ok": False, "error": f"Skill '{identifier}' not found."}
        provided = params or {}
        missing = [p for p in skill["params"] if p not in provided]
        if missing:
            return {
                "ok": False,
                "skill_id": skill["id"],
                "name": skill["name"],
                "error": f"Missing required parameter(s): {', '.join(missing)}.",
            }

        results: list[dict[str, Any]] = []
        succeeded = True
        stopped_for_approval = False
        error_msg = ""

        for idx, step in enumerate(skill["steps"], start=1):
            tool_name = step["tool"]
            args = _substitute_placeholders(step["args"], provided)
            if tool_name in _FORBIDDEN_SKILL_TOOLS:
                succeeded = False
                error_msg = f"Step {idx} references forbidden tool '{tool_name}'."
                break
            outcome = executor.execute(tool_name, args)
            if isinstance(outcome, dict):
                if outcome.get("approval_required"):
                    succeeded = False
                    stopped_for_approval = True
                    reason = str(outcome.get("reason") or "Needs user approval.")
                    results.append({
                        "step": idx,
                        "tool": tool_name,
                        "status": "approval_required",
                        "reason": reason,
                    })
                    error_msg = f"Step {idx} ({tool_name}) requires user approval before continuing."
                    break
                if not outcome.get("success"):
                    succeeded = False
                    err = outcome.get("error") or "step failed"
                    status_val = "blocked" if outcome.get("blocked") else "error"
                    results.append({
                        "step": idx,
                        "tool": tool_name,
                        "status": status_val,
                        "error": str(err)[:300],
                    })
                    error_msg = f"Stopped at step {idx}/{len(skill['steps'])} ({tool_name}): {err}"
                    break
                results.append({
                    "step": idx,
                    "tool": tool_name,
                    "status": "ok",
                    "output": outcome.get("result"),
                })
            else:
                succeeded = False
                error_msg = f"Step {idx} ({tool_name}) returned unexpected executor result."
                break

        with begin_immediate(self.db_path) as conn:
            conn.execute(
                """
                UPDATE skills
                SET use_count = use_count + 1,
                    success_count = success_count + ?,
                    last_used_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (1 if succeeded else 0, skill["id"]),
            )

        return {
            "ok": succeeded,
            "skill_id": skill["id"],
            "name": skill["name"],
            "completed_steps": sum(1 for r in results if r["status"] == "ok"),
            "total_steps": len(skill["steps"]),
            "approval_required": stopped_for_approval,
            "error": error_msg or None,
            "steps": results,
            "llm_tokens_used": 0,
        }

    @staticmethod
    def _row_to_dict(row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "name": str(row["name"]),
            "trigger_phrase": str(row["trigger_phrase"] or ""),
            "description": str(row["description"] or ""),
            "steps": json.loads(row["steps_json"] or "[]"),
            "params": json.loads(row["params_json"] or "[]"),
            "use_count": int(row["use_count"] or 0),
            "success_count": int(row["success_count"] or 0),
            "last_used_at": row["last_used_at"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
