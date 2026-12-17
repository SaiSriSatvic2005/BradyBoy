
from memory.database import get_connection


def migrate_database():
    connection = get_connection()

    try:
        cursor = connection.cursor()

        # Get existing columns
        cursor.execute("PRAGMA table_info(memories)")
        existing_columns = {
            column["name"] for column in cursor.fetchall()
        }

        # Add only missing columns
        columns_to_add = {
            "category": "TEXT",
            "content": "TEXT",
            "status": "TEXT DEFAULT 'active'",
            "source": "TEXT DEFAULT 'legacy'",
            "confidence": "REAL"
        }

        for column_name, definition in columns_to_add.items():
            if column_name not in existing_columns:
                cursor.execute(
                    f"ALTER TABLE memories ADD COLUMN "
                    f"{column_name} {definition}"
                )
                print(f"Added column: {column_name}")

        # Preserve information from the legacy column
        cursor.execute("""
            UPDATE memories
            SET content = information
            WHERE content IS NULL
            AND information IS NOT NULL
        """)

        connection.commit()
        print("Database migration completed successfully!")

    except Exception:
        connection.rollback()
        raise

    finally:
        connection.close()


if __name__ == "__main__":
    migrate_database()
