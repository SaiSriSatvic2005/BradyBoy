from memory.database import get_connection, get_db_path


def test_isolated_db_has_all_tables():
    """Verify tests run on a temporary DB with all 11 tables created."""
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
    }
    assert expected.issubset(table_names)