
from memory.database import get_connection


def verify_database():
    connection = get_connection()

    try:
        cursor = connection.cursor()

        cursor.execute("""
            SELECT name
            FROM sqlite_master
            WHERE type = 'table'
            ORDER BY name
        """)

        tables = [row["name"] for row in cursor.fetchall()]

        print("Brady database tables:")

        for table in tables:
            print("-", table)

        required_tables = {
            "memories",
            "people",
            "relationships",
            "projects",
            "project_updates",
            "tasks",
            "routines",
            "constraints",
            "interaction_events",
            "pending_memory_actions",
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

        missing = required_tables - set(tables)

        if missing:
            print("\nMissing tables:", sorted(missing))
        else:
            print("\nAll expected tables exist.")

    finally:
        connection.close()


if __name__ == "__main__":
    verify_database()
