from memory.database import get_connection, get_db_path


def test_isolated_db_has_all_tables():
    """Verify tests run on a temporary DB with all 19 schema tables created."""
    assert get_db_path().name == "test_brady.db"

    connection = get_connection()
    try:
        rows = connection.execute("""
            SELECT name
            FROM sqlite_master
            WHERE type = 'table'
        """).fetchall()
        table_names = {row["name"] for row in rows}
    finally:
        connection.close()

    expected = {
        "memories",
        "people",
        "relationships",
        "projects",
        "project_updates",
        "tasks",
        "routines",
        "constraints",
        "pending_memory_actions",
        "interaction_events",
        "pending_preferences",
        "sessions",
        "messages",
        "session_summaries",
        "audit_logs",
        "reminders",
        "undo_logs",
        "background_jobs",
        "speaker_profiles",
    }
    assert expected.issubset(table_names)

def test_v06_migration_preserves_existing_data():
    from database.migrations.migrate_v06_context import migrate_database
    from memory.memory_manager import retrieve_memory, save_memory

    save_memory("preference", "Do not wipe me during migration.", "user_explicit")

    # Running migration on an already-populated DB must keep existing data intact
    migrate_database()

    rows = retrieve_memory(keyword="Do not wipe me")
    assert len(rows) == 1


def test_v07_migration_preserves_existing_data():
    from database.migrations.migrate_v07_safety import migrate_database
    from memory.memory_manager import retrieve_memory, save_memory

    save_memory("preference", "Keep me safe across v0.7 migration.", "user_explicit")

    migrate_database()

    rows = retrieve_memory(keyword="Keep me safe")
    assert len(rows) == 1


def test_v08_migration_preserves_existing_data():
    from database.migrations.migrate_v08_tools import migrate_database
    from memory.memory_manager import retrieve_memory, save_memory

    save_memory("preference", "Keep me safe across v0.8 migration.", "user_explicit")

    migrate_database()

    rows = retrieve_memory(keyword="v0.8 migration")
    assert len(rows) == 1


def test_v10_migration_preserves_existing_data():
    from database.migrations.migrate_v10_core import migrate_database
    from memory.memory_manager import retrieve_memory, save_memory

    save_memory("preference", "Keep me safe across v1.0 migration.", "user_explicit")

    migrate_database()

    rows = retrieve_memory(keyword="v1.0 migration")
    assert len(rows) == 1
