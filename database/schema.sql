-- ==========================================
-- BRADY DATABASE SCHEMA (Authoritative Blueprint)
-- ==========================================

CREATE TABLE IF NOT EXISTS memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    category TEXT NOT NULL,
    content TEXT NOT NULL,
    status TEXT DEFAULT 'active',
    source TEXT DEFAULT 'legacy',
    confidence REAL DEFAULT 1.0,
    memory_key TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS people (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    notes TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS relationships (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    person_id INTEGER NOT NULL,
    relationship_type TEXT NOT NULL,
    context TEXT,
    status TEXT DEFAULT 'active',
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (person_id)
        REFERENCES people(id)
        ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    objective TEXT,
    technologies TEXT,
    status TEXT DEFAULT 'active',
    current_progress TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS project_updates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL,
    update_type TEXT NOT NULL,
    description TEXT NOT NULL,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (project_id)
        REFERENCES projects(id)
        ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    description TEXT,
    deadline TEXT,
    status TEXT DEFAULT 'pending',
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS routines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    description TEXT,
    frequency TEXT,
    status TEXT DEFAULT 'active',
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS constraints (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    category TEXT NOT NULL,
    description TEXT NOT NULL,
    status TEXT DEFAULT 'active',
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS pending_memory_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    memory_id INTEGER NOT NULL,
    proposed_content TEXT NOT NULL,
    action_type TEXT NOT NULL,
    status TEXT DEFAULT 'pending',
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    expires_at TEXT NOT NULL,
    FOREIGN KEY (memory_id)
        REFERENCES memories(id)
        ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS interaction_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    context_key TEXT NOT NULL,
    metadata TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_interaction_event_type
    ON interaction_events(event_type);

CREATE INDEX IF NOT EXISTS idx_interaction_context
    ON interaction_events(context_key);

CREATE TABLE IF NOT EXISTS pending_preferences (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    preference TEXT NOT NULL,
    event_type TEXT NOT NULL,
    context_key TEXT NOT NULL,
    occurrences INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    expires_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_pending_preferences_status
    ON pending_preferences(status);


-- ==========================================
-- v0.6 CONVERSATION & CONTEXT TABLES
-- ==========================================

CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT,
    started_at TEXT DEFAULT CURRENT_TIMESTAMP,
    last_active_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (session_id)
        REFERENCES sessions(id)
        ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_messages_session_id
    ON messages(session_id);

CREATE INDEX IF NOT EXISTS idx_messages_session_id_desc
    ON messages(session_id, id DESC);

CREATE INDEX IF NOT EXISTS idx_sessions_last_active
    ON sessions(last_active_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS session_summaries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL UNIQUE,
    summary TEXT NOT NULL,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (session_id)
        REFERENCES sessions(id)
        ON DELETE CASCADE
);


-- ==========================================
-- v0.7 SAFETY, AUDIT & REMINDERS TABLES
-- ==========================================

CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tool_name TEXT NOT NULL,
    risk_tier TEXT NOT NULL,
    decision TEXT NOT NULL,
    args_summary TEXT,
    outcome_summary TEXT,
    duration_ms REAL DEFAULT 0.0,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_audit_logs_tool_name
    ON audit_logs(tool_name);

CREATE INDEX IF NOT EXISTS idx_audit_logs_created_at
    ON audit_logs(created_at DESC);

CREATE INDEX IF NOT EXISTS idx_audit_logs_decision_created
    ON audit_logs(decision, created_at DESC);

CREATE TABLE IF NOT EXISTS reminders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    remind_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    triggered_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_reminders_status
    ON reminders(status);

CREATE INDEX IF NOT EXISTS idx_reminders_status_remind_at
    ON reminders(status, remind_at, id);

CREATE INDEX IF NOT EXISTS idx_memories_status_cat_updated
    ON memories(status, category, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_projects_status_updated
    ON projects(status, updated_at DESC, id DESC);

CREATE INDEX IF NOT EXISTS idx_project_updates_project_id
    ON project_updates(project_id);

CREATE INDEX IF NOT EXISTS idx_relationships_person_id
    ON relationships(person_id);

CREATE INDEX IF NOT EXISTS idx_tasks_status_id
    ON tasks(status, id DESC);

CREATE INDEX IF NOT EXISTS idx_pending_memory_status_exp
    ON pending_memory_actions(status, expires_at);

CREATE INDEX IF NOT EXISTS idx_pending_memory_memory_id
    ON pending_memory_actions(memory_id);

CREATE INDEX IF NOT EXISTS idx_interaction_type_ctx
    ON interaction_events(event_type, context_key);

CREATE INDEX IF NOT EXISTS idx_pending_prefs_lookup
    ON pending_preferences(event_type, context_key, status, expires_at);


-- ==========================================
-- v0.8 FILE TOOLS & UNDO JOURNAL TABLES
-- ==========================================

CREATE TABLE IF NOT EXISTS undo_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    action_type TEXT NOT NULL,
    target_dir TEXT NOT NULL,
    manifest_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'applied',
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    reverted_at TEXT
);


-- ==========================================
-- v1.0 BACKGROUND JOBS & VOICEPRINT TABLES
-- ==========================================

CREATE TABLE IF NOT EXISTS background_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    prompt TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    result_text TEXT,
    error_text TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    started_at TEXT,
    completed_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_background_jobs_status
    ON background_jobs(status);

CREATE INDEX IF NOT EXISTS idx_background_jobs_created_at
    ON background_jobs(created_at DESC);

CREATE INDEX IF NOT EXISTS idx_undo_logs_created_at
    ON undo_logs(created_at DESC);

CREATE TABLE IF NOT EXISTS speaker_profiles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    label TEXT NOT NULL UNIQUE,
    embedding_json TEXT NOT NULL,
    sample_count INTEGER NOT NULL DEFAULT 1,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);
