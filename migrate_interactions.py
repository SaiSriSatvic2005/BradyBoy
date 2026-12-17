
import sqlite3

DB_NAME = "brady_memory.db"


def migrate_database():

    connection = sqlite3.connect(DB_NAME)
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

    # Indexes make future pattern searches faster.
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
    connection.close()

    print("Interaction events table created successfully!")


if __name__ == "__main__":
    migrate_database()
