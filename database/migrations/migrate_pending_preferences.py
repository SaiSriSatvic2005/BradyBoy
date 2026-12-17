
from memory.database import get_connection


def migrate_database():
    connection = get_connection()

    try:
        cursor = connection.cursor()

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS pending_preferences (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                preference TEXT NOT NULL,
                event_type TEXT NOT NULL,
                context_key TEXT NOT NULL,
                occurrences INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                expires_at TEXT NOT NULL
            )
        """)

        cursor.execute("""
            CREATE INDEX IF NOT EXISTS
            idx_pending_preferences_status
            ON pending_preferences(status)
        """)

        connection.commit()

        print("Pending preferences migration completed successfully!")

    except Exception:
        connection.rollback()
        raise

    finally:
        connection.close()


if __name__ == "__main__":
    migrate_database()
