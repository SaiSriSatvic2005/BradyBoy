from pathlib import Path
import pytest

from memory.database import get_connection


SCHEMA_PATH = Path(__file__).resolve().parents[1] / "database" / "schema.sql"


@pytest.fixture(autouse=True)
def isolated_test_db(tmp_path, monkeypatch):
    """
    Create a fresh, temporary SQLite database before every test.
    The live database/brady_memory.db is never touched.
    """
    test_db_file = tmp_path / "test_brady.db"
    monkeypatch.setenv("BRADY_DB_PATH", str(test_db_file))

    schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")

    connection = get_connection()
    try:
        connection.executescript(schema_sql)
        connection.commit()
    finally:
        connection.close()

    return test_db_file