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

### ISSUE-13 — `GeminiClient.generate_json` Accidentally Nested Inside `generate` (`Fixed in intelligence/gemini_client.py`)
- **File:** `intelligence/gemini_client.py`
- **What went wrong:** `def generate_json(...)` was indented inside `def generate(...)`, so `hasattr(GeminiClient, "generate_json")` was `False` and live extraction failed silently inside `InteractionExtractor`.
- **Fix:** Unindented `generate_json` to class level and added `test_gemini_client_exposes_generate_json`.

### ISSUE-14 — Unhandled `ValueError` on Whitespace LLM Extraction Output (`Fixed in intelligence/interaction_extractor.py`)
- **File:** `intelligence/interaction_extractor.py`
- **What went wrong:** DB writes ran outside `try/except`, and `"   "` passed truthiness checks before failing repository validation.
- **Fix:** Trimmed extracted fields with `_clean_text()`, skipped blank strings, and wrapped DB persistence in `try/except`.

### ISSUE-15 — Live DB Missing `v0.7` Tables & Silent `AuditLogger` Failures (`Fixed in core/safety.py & live DB`)
- **Files:** `core/safety.py`, `database/migrations/migrate_v07_safety.py`, `database/brady_memory.db`
- **What went wrong:** `AuditLogger.record()` silently swallowed `sqlite3.Error`, hiding that `audit_logs` hadn't been migrated to `brady_memory.db` yet.
- **Fix:** `AuditLogger.record()` now emits a `RuntimeWarning` on SQLite failures, and `migrate_v07_safety` was safely applied after `.backup()`.

### ISSUE-16 — `redact_secrets()` Missed Quoted & JSON-Serialized Secrets (`Fixed in core/safety.py`)
- **File:** `core/safety.py`
- **What went wrong:** `SECRET_PATTERNS` excluded quotes, leaving `GEMINI_API_KEY="secret"` and `{"password": "secret"}` unredacted.
- **Fix:** Added quoted & JSON-aware regex patterns plus recursive `redact_value()` before serialization.

### ISSUE-17 — Fail-Open `risk_tier` Validation (`Fixed in core/safety.py & core/tool_registry.py`)
- **Files:** `core/safety.py`, `core/tool_registry.py`
- **What went wrong:** Mistyped `risk_tier` values fell through to `ALLOW`.
- **Fix:** Validated `risk_tier` against `VALID_RISK_TIERS` at registration time and made `SafetyPolicyEngine.evaluate()` fail closed (`BLOCK`) on unknown tiers.

### ISSUE-18 — False-Positive Path Blocking on Non-File Tool Arguments (`Fixed in core/safety.py & core/tool_registry.py`)
- **Files:** `core/safety.py`, `core/tool_registry.py`
- **What went wrong:** Substring checks like `"credentials"` blocked non-file tools such as `manage_task(title="Rotate credentials")`.
- **Fix:** Scoped `has_forbidden_argument()` to tools marked `checks_paths=True` or path-named argument keys (`path`, `file`, `dir`, `url`, etc.).

### ISSUE-19 — `ToolExecutor.execute()` Accepted Falsy Non-Dict `raw_args` (`Fixed in core/tool_executor.py`)
- **File:** `core/tool_executor.py`
- **What went wrong:** `raw_args or {}` coerced `[]` into `{}` instead of rejecting non-dict input.
- **Fix:** Explicitly checked `raw_args is None` and rejected non-dict inputs with a clear error.

### ISSUE-20 — `ALTER TABLE`-Migrated `memories` Rows Stored `NULL` Timestamps (`Fixed in memory/memory_manager.py`)
- **Files:** `memory/memory_manager.py`, `database/brady_memory.db`
- **What went wrong:** `save_memory_with_cursor()` omitted `created_at` and `updated_at`, relying on schema `DEFAULT CURRENT_TIMESTAMP` which SQLite `ALTER TABLE ADD COLUMN` cannot attach to legacy tables.
- **Fix:** Explicitly passed `CURRENT_TIMESTAMP` in `INSERT INTO memories (...)`, and ran `migrate_timestamps` to backfill legacy NULL timestamps safely.

### ISSUE-21 — Failed LLM Calls Corrupted Turn Alternation (`Fixed in core/agent.py, core/conversation.py & agent/brain.py`)
- **Files:** `core/conversation.py`, `core/agent.py`, `agent/brain.py`
- **What went wrong:** Failed `llm.generate()` calls left an orphan `"user"` turn in `ConversationManager` and SQLite `messages`.
- **Fix:** Added `ConversationManager.truncate()` rollback on exception in `AgentEngine.run_turn()`, and persisted user/model messages in `BradyBrain.chat()` only after `run_turn()` succeeds.

### ISSUE-22 — Expired `pending_preferences` Blocked New Proposals & `already_pending` Nagged (`Fixed in pending_preference_manager.py, personalization_engine.py & main.py`)
- **Files:** `personalization/pending_preference_manager.py`, `personalization/personalization_engine.py`, `main.py`
- **Fix:** `create_pending_preference()` and `run_personalization()` now expire stale rows first; `main.py` queues all newly created `"success"` proposals without re-nagging deferred `"already_pending"` items.

### ISSUE-23 — Minor Fixes: Project Status Overwrite, Bool `occurrences`, Outdated Table Check (`Fixed`)
- **Files:** `memory/repositories.py`, `personalization/personalization_policy.py`, `tests/test_db_smoke.py`, `tests/memory_test.py`
- **Fix:** `upsert_project(status=None)` preserves `"completed"`/`"paused"` statuses during `add_project_update()`; `decide_personalization_action()` rejects boolean `occurrences`; `test_db_smoke.py` & `memory_test.py` updated to all 16 schema tables + `migrate_v07_safety` test.

---

### ISSUE-24 — Tier-2 `approval_required` Pause/Resume Flow in `AgentEngine` (`Fixed in core/agent.py, agent/brain.py & main.py`)
- **Files:** `core/agent.py`, `core/tool_executor.py`, `agent/brain.py`, `main.py`
- **Fix:** Added `_PendingToolBatch` pause/resume state machine in `AgentEngine.resolve_approval()`, `BradyBrain.resolve_pending_tool()`, and interactive confirmation loop in `main.py`, preserving valid turn alternation on both approval and denial. Verified by `tests/test_v07_step2.py`.

### ISSUE-25 — Pre-v0.8 Codebase Sweep Fixes (`Fixed`)
- **Files:** `intelligence/context_builder.py`, `memory/memory_manager.py`, `memory/repositories.py`, `core/agent.py`, `agent/brain.py`, `main.py`
- **What was caught during full-codebase audit:**
  1. Legacy `memories` rows with `category=NULL` or `content=NULL` could crash `_tokenize()` or print `[None]` in `ContextBuilder`.
  2. `add_project_update()` and `_manage_task()` did not strip whitespace on descriptions/titles before insertion.
  3. Cancelling (`Ctrl+C` / `EOF`) mid-approval in `main.py` could leave `_pending_batch` stuck in `AgentEngine`.
- **Fix:** Added null-safe `ContextBuilder` formatting + `content IS NOT NULL` query guard, whitespace validation, and `cancel_pending_approval()` cleanup on abort.

### ISSUE-26 — Pre-Browser Sweep: Windows Git UTF-8, Undo Overwrite, and `url` False-Positive Path Block (`Fixed`)
- **Files:** `core/safety.py`, `tools/file_tools.py`, `tools/system_tools.py`
- **What was caught before Step 3:**
  1. `url` in `PATH_ARG_KEYS` would falsely block tutorial URLs containing words like `"credentials"`.
  2. `_run_git()` lacked `encoding="utf-8", errors="replace"`, risking `UnicodeDecodeError` on Windows when commit messages contain `—` or UTF-8 characters.
  3. `get_system_info()` assumed `allowed_roots[0]` exists on disk, and `undo_file_action()` could overwrite a newly created file at the old source path.
- **Fix:** Removed `url` from filesystem `PATH_ARG_KEYS` (SSRF protection lives in `browser_tools.py`), added `target_path` to `PATH_ARG_KEYS`, enforced UTF-8 decoding in `_run_git()`, added existing-root fallback in `get_system_info()`, and used `_unique_destination()` during undo.

### ISSUE-27 — Prefixed Secret Env Vars & Dict Keys Missed by Redaction (`Fixed`)
- **File:** `core/safety.py`
- **What went wrong:** `SECRET_PATTERNS` required `\b` directly before `api_key`/`password`/`secret`/`token`, missing `DB_PASSWORD=hunter2` and `OPENAI_API_KEY=...`; `redact_value()` only matched exact key names.
- **Fix:** Matched prefixed keys (`[A-Za-z0-9_]*(?:api_key|password|secret|token)`), added `+/=` to Bearer tokens, and matched sensitive substrings in `redact_value()`.

### ISSUE-28 — Reminder Timestamps Not Validated or Normalized to UTC (`Fixed`)
- **Files:** `memory/repositories.py`, `agent/brain.py`
- **What went wrong:** `create_reminder()` accepted arbitrary strings, and `get_due_reminders()` used lexicographical SQLite string comparisons (`remind_at <= ?`), breaking across `"Z"`, `"+00:00"`, and local offsets like `"+05:30"`.
- **Fix:** Added `_parse_utc_datetime()` to validate ISO-8601 inputs, normalize to canonical UTC, and compare parsed UTC datetimes in `get_due_reminders()`, plus clean validation in `_manage_reminder()`.

### ISSUE-29 — File Toolkit Symlink Jail, Collision & DB-Rollback Atomicity (`Fixed`)
- **File:** `tools/file_tools.py`
- **What went wrong:** `list_directory()` and `plan_organize_directory()` didn't re-verify symlink targets stayed inside `allowed_roots`; `execute_organize_directory()` failed with `FileExistsError` if a loose file matched a category name (e.g. `Other`), and didn't roll back moved files if inserting into `undo_logs` failed; `undo_file_action()` didn't re-validate manifest paths.
- **Fix:** Added `_is_accessible_entry()` checking `_is_within_allowed_roots`, staged category-colliding files first, rolled back via `_rollback_staged_and_applied()` on DB errors, and re-validated all restored paths in `undo_file_action()`.

### ISSUE-30 — Browser Redirect Substring Spoof, Bounds, UTF-8 Byte Cap & Quarantine Escape (`Fixed`)
- **File:** `tools/browser_tools.py`
- **What went wrong:** `_unwrap_ddg_redirect()` used substring `"duckduckgo.com" in netloc`, `_DuckDuckGoLinkParser` matched `"result__a"` as a substring, `search_web()` allowed `max_results <= 0`, `_safe_get()` capped by chars instead of UTF-8 bytes, and `quarantine_web_text()` didn't escape embedded `[UNTRUSTED EXTERNAL WEB CONTENT` markers.
- **Fix:** Enforced exact/subdomain host matching, `cls.split()` token matching, positive `max_results` validation, UTF-8 byte truncation, and delimiter neutralization in `quarantine_web_text()`.

### ISSUE-31 — Vision & Multimodal Validation Gaps (`Fixed`)
- **Files:** `tools/computer_tools.py`, `agent/brain.py`
- **What went wrong:** `capture_screen_png()` didn't guard `max_width <= 0`, `analyze_image_file()` allowed 0-byte images, `_analyze_image_bytes()` didn't validate non-empty bytes/MIME, and `BradyBrain.chat()` / `chat_with_media()` didn't validate empty prompts or oversized/empty media.
- **Fix:** Added explicit size, empty-buffer, MIME-type, and prompt validation guards across `ComputerToolkit` and `BradyBrain`.

### ISSUE-32 — Unhandled `Ctrl+C` / `EOFError` at Main CLI Prompt (`Fixed`)
- **File:** `main.py`
- **What went wrong:** `input("\nYou: ")` sat outside `try...except`, crashing instead of saving the session cleanly on interrupt/EOF.
- **Fix:** Wrapped the main prompt read in `try...except (KeyboardInterrupt, EOFError)` calling `brain.end_session()` before exiting.

---

## Open Issues (Scheduled in Upcoming Sessions)

_No open issues currently!_
