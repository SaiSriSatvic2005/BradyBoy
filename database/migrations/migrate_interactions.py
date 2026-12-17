
from memory.database import get_connection


def migrate_database():
    connection = get_connection()

    try:
        cursor = connection.cursor()

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS interaction_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT NOT NULL,
                context_key TEXT NOT NULL,
                metadata TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)

        cursor.execute("""
            CREATE INDEX IF NOT EXISTS
            idx_interaction_event_type
            ON interaction_events(event_type)
        """)

        cursor.execute("""
            CREATE INDEX IF NOT EXISTS
            idx_interaction_context
            ON interaction_events(context_key)
        """)

        connection.commit()
        print("Interaction events migration completed successfully!")

    except Exception:
        connection.rollback()
        raise

    finally:
        connection.close()


if __name__ == "__main__":
    migrate_database()
