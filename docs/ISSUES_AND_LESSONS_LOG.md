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

---

## Open Issues (Scheduled in Upcoming Sessions)

### ISSUE-05 — Conversation Amnesia & Zero-Argument Tool Dispatch (`Open — Target: Session 4`)
- **File:** `main.py` (`run_brady`, `execute_tool`)
- **What's wrong:**
  1. `contents` appends user messages and tool rounds, but **never appends Gemini's final text reply** (`response.candidates[0].content`), so Brady forgets its own previous answers on the next turn.
  2. `execute_tool(call)` executes `tools[tool_name]()` with zero arguments (`call.args` is ignored).
- **Planned Fix:** Refactor into `core/conversation.py`, `core/tool_registry.py`, and `core/tool_executor.py` using Pydantic schemas and proper assistant-turn persistence.

### ISSUE-06 — The "Brain–Memory Split" (`Open — Target: Session 5`)
- **File:** `main.py`
- **What's wrong:** `database/brady_memory.db` already has 11 tables (`memories`, `projects`, `tasks`, `people`, etc.), yet `main.py` never retrieves stored memories into Gemini's prompt or exposes memory/project tools to Gemini.
- **Planned Fix:** Wire `ContextBuilder` and Phase-1 memory/task tools into `core/agent.py`.

### ISSUE-07 — Missing Migration Scripts for 7 Domain Tables (`Open — Target: v0.6`)
- **Folder:** `database/migrations/`
- **What's wrong:** `people`, `relationships`, `projects`, `project_updates`, `tasks`, `routines`, and `constraints` exist in `database/schema.sql` and `database/brady_memory.db`, but no incremental migration script in `database/migrations/` creates them if upgrading an older DB without running `schema.sql`.
- **Planned Fix:** Add an idempotent migration script + unified migration runner (`database/migrations/runner.py`).
