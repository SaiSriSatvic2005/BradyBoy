# Brady — Issues, Bugs & Engineering Lessons Log

> A living record of real bugs, design traps, and fixes discovered while building Brady from `v0.5` to `v1.0`. Useful for debugging and for the **Challenges & Lessons Learned** section of the Major Project report.

---

## Fixed Issues

### ISSUE-01 — Missing `import sqlite3` in Error Handlers (`Fixed in a81e60c`)
- **Files:** `main.py`, `memory/memory_manager.py`
- **What went wrong:** Both files caught `except sqlite3.Error:` to handle database failures gracefully, but neither imported `sqlite3`.
- **Impact:** Any real database error would crash Brady with `NameError: name 'sqlite3' is not defined` instead of returning a clean error message.
- **Fix:** Added `import sqlite3` to `main.py`, `memory/memory_manager.py`, and `memory/pending_actions.py`.
- **Lesson:** Error-handling (`except`) blocks are invisible during normal happy-path runs—always write automated tests that force errors so dead/broken `except` blocks get caught early.

### ISSUE-02 — Broken Refactor & Unhandled Transaction Rollbacks (`Fixed in a81e60c`)
- **File:** `memory/pending_actions.py`
- **What went wrong:**
  1. `expire_pending_actions()` had a typo `connectiget_connection(_NAME)` left over from migrating to centralized DB connections.
  2. `resolve_pending_action()` acquired a `BEGIN IMMEDIATE` write lock, then returned early on missing/expired actions without explicit `connection.rollback()` or an `except sqlite3.Error` handler.
- **Impact:** Running expiration cleanup crashed immediately with `NameError`, and failed transactions risked leaving unclean connection state.
- **Fix:** Replaced with `connection = get_connection()`, added explicit `connection.rollback()` on early returns, and added `except sqlite3.Error` rollback handling.
- **Lesson:** After any multi-file refactor, run syntax/import checks and unit tests on *every* function, not just the main CLI loop.

### ISSUE-03 — Tests Mutating Live Database & Empty `schema.sql` (`Fixed in a81e60c`)
- **Files:** `memory/database.py`, `database/schema.sql`, `tests/conftest.py`
- **What went wrong:** `DB_PATH` was hardcoded to `database/brady_memory.db`, `database/schema.sql` was 0 bytes, and test scripts inserted/modified rows in the real database. Also, `WAL` mode and `busy_timeout` were not configured.
- **Impact:** Running tests polluted real user memories, and concurrent readers/writers in future FastAPI/Scheduler versions would risk `database is locked` errors.
- **Fix:** Added `BRADY_DB_PATH` override + `PRAGMA journal_mode = WAL` + `PRAGMA busy_timeout = 5000` in `memory/database.py`, populated `database/schema.sql`, and created an `autouse` `pytest` fixture in `tests/conftest.py` building fresh throwaway DBs in `tmp_path`.
- **Lesson:** Never run automated tests against production/real personal data. Isolate test state with environment overrides and temporary fixtures.

### ISSUE-04 — Branch Mismatch (`backup/pre-restructure` vs `main`) (`Fixed in a81e60c`)
- **What went wrong:** Restructuring edits were sitting uncommitted on `backup/pre-restructure` while `main` was behind.
- **Fix:** Committed cleanly, fast-forward merged `main` to match, and pushed `origin/main`.
- **Lesson:** Always check `git status` and `git branch` before starting a coding session so new work lands on the intended branch.

### ISSUE-08 — Import-Time Crash When `GEMINI_API_KEY` Is Missing (`Resolved in config/settings.py`)
- **File:** `main.py` -> `config/settings.py`
- **What went wrong:** `main.py` ran `load_dotenv()` and `raise ValueError("No key present!")` at module top level, making it impossible to safely import or test modules offline without a live API key.
- **Fix:** `config/settings.py` reads `GEMINI_API_KEY` safely with default `""` and defers validation until a live `GeminiClient` actually connects.
- **Lesson:** Keep module imports side-effect-free (no network calls, no DB writes, no fatal env crashes at import time).

### ISSUE-09 — `sqlite3.Row` Breaks Gemini `FunctionResponse` Serialization (`Fixed in core/tool_executor.py`)
- **Files:** `memory/memory_manager.py`, `core/tool_executor.py`
- **What went wrong:** `retrieve_memory()` returns `sqlite3.Row` objects. Passing them into Gemini `Part.from_function_response` caused `PydanticSerializationError` during JSON serialization.
- **Fix:** Added `to_json_safe()` in `core/tool_executor.py` to normalize `sqlite3.Row`, `Path`, `datetime`, and nested containers before returning tool output. Verified by `test_executor_serializes_sqlite_rows_safely_for_gemini`.

### ISSUE-11 — SQL `LIKE` Wildcard Leakage in `retrieve_memory` (`Fixed in memory/memory_manager.py`)
- **File:** `memory/memory_manager.py` (`retrieve_memory`)
- **What went wrong:** Unescaped `%` and `_` in `keyword` acted as SQL wildcards.
- **Fix:** Escaped `\`, `%`, and `_` using `ESCAPE '\'`. Verified by `test_retrieve_memory_escapes_sql_wildcards`.

### ISSUE-12 — Extra Hallucinated Tool Arguments Ignored by Default `BaseModel` (`Fixed in core/tool_executor.py`)
- **Files:** `core/tool_registry.py`, `core/tool_executor.py`, `tests/test_tool_system.py`
- **What happened:** `EchoArgs(BaseModel)` did not inherit `ToolArgs`, causing `test_executor_rejects_extra_hallucinated_args` to fail initially.
- **Fix:** Enforced `model_validate(args_dict, extra="forbid")` inside `ToolExecutor.execute()` AND inherited `EchoArgs(ToolArgs)`. Verified by `test_executor_rejects_extra_hallucinated_args`.
- **Lesson:** Enforce safety boundaries centrally in the executor rather than trusting every schema author to remember a base class.

### ISSUE-05 — Conversation Amnesia & Zero-Argument Tool Dispatch (`Fixed in core/ & main.py`)
- **Files:** `core/conversation.py`, `core/tool_registry.py`, `core/tool_executor.py`, `core/agent.py`, `main.py`
- **Fix:** `AgentEngine` persists Gemini's final replies into `ConversationManager` and executes Pydantic-validated arguments through `ToolExecutor`. Verified by `tests/test_agent_tool_loop.py`.

### ISSUE-06 — The "Brain–Memory Split" (`Fixed in agent/brain.py & main.py`)
- **Files:** `agent/brain.py`, `main.py`
- **Fix:** `BradyBrain` injects active SQLite memories into Gemini's system prompt and exposes policy-gated `search_memories` and `save_user_memory` tools. Verified by `tests/test_brain_integration.py` (25 total tests passing).

### ISSUE-07 — Missing Migration Scripts for 7 Domain Tables (`Fixed in database/migrations/migrate_v06_context.py`)
- **Files:** `database/schema.sql`, `database/migrations/migrate_v06_context.py`
- **Fix:** Added an idempotent migration script driven directly from `schema.sql` (`CREATE TABLE IF NOT EXISTS`) covering all 7 domain tables plus `sessions`, `messages`, and `session_summaries`. Verified by `test_v06_migration_preserves_existing_data`.

### ISSUE-10 — Rejected Preference Proposals Re-Trigger Immediately ("Nag Bug") (`Fixed in personalization/pending_preference_manager.py`)
- **File:** `personalization/pending_preference_manager.py` (`create_pending_preference`)
- **What went wrong:** Rejected proposals left old `interaction_events` in place, causing immediate re-proposals.
- **Fix:** Added a 7-day rejection cooldown check (`status = 'recently_rejected'`). Verified by `test_rejected_preference_does_not_nag_user_again`.

---

## Open Issues (Scheduled in Upcoming Sessions)

_No open issues currently! All discovered bugs from `v0.5`–`v0.6` are resolved and covered by `pytest`._
