
from memory.database import get_connection


def migrate_database():
    connection = get_connection()

    try:
        cursor = connection.cursor()

        cursor.execute("PRAGMA table_info(memories)")

        existing_columns = {
            column["name"] for column in cursor.fetchall()
        }

        if "created_at" not in existing_columns:
            cursor.execute("""
                ALTER TABLE memories
                ADD COLUMN created_at TEXT
            """)
            print("Added created_at column.")

        if "updated_at" not in existing_columns:
            cursor.execute("""
                ALTER TABLE memories
                ADD COLUMN updated_at TEXT
            """)
            print("Added updated_at column.")

        cursor.execute("""
            UPDATE memories
            SET created_at = COALESCE(created_at, CURRENT_TIMESTAMP),
                updated_at = COALESCE(updated_at, CURRENT_TIMESTAMP)
            WHERE created_at IS NULL
               OR updated_at IS NULL
        """)

        connection.commit()
        print("Timestamp migration completed successfully!")

    except Exception:
        connection.rollback()
        raise

    finally:
        connection.close()


if __name__ == "__main__":
    migrate_database()
