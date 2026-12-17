from pathlib import Path
from memory.database import get_connection


SCHEMA_PATH = Path(__file__).resolve().parents[1] / "schema.sql"


def migrate_database():
    """Safely apply v1.0 background_jobs and speaker_profiles tables without losing data."""
    schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")
    connection = get_connection()

    try:
        connection.executescript(schema_sql)
        connection.commit()
        print("v1.0 core schema migration completed successfully!")
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


if __name__ == "__main__":
    migrate_database()
