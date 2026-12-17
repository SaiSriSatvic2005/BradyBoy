
import sqlite3

DB_NAME = "brady_memory.db"


def migrate_database():

    connection = sqlite3.connect(DB_NAME)
    connection.execute("PRAGMA foreign_keys = ON")

    cursor = connection.cursor()

    cursor.execute("""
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
        )
    """)

    connection.commit()
    connection.close()

    print("Pending memory actions table created successfully!")


if __name__ == "__main__":
    migrate_database()
