
from memory.database import get_connection


def migrate_database():
    connection = get_connection()

    try:
        cursor = connection.cursor()

        cursor.execute("PRAGMA table_info(memories)")

        columns = {
            column["name"] for column in cursor.fetchall()
        }

        if "memory_key" not in columns:
            cursor.execute("""
                ALTER TABLE memories
                ADD COLUMN memory_key TEXT
            """)

            print("memory_key column added successfully!")

        else:
            print("memory_key column already exists.")

        connection.commit()

    except Exception:
        connection.rollback()
        raise

    finally:
        connection.close()


if __name__ == "__main__":
    migrate_database()
