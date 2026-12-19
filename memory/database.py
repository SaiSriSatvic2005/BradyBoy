import os
import sqlite3
import sys
from pathlib import Path

# Locate the writable Brady root (per-user %LOCALAPPDATA%\BradyAI when packaged, repo root in dev)
if getattr(sys, "frozen", False):
    PROJECT_ROOT = Path(
        os.getenv("BRADY_DATA_DIR") or (Path(os.getenv("LOCALAPPDATA") or Path.home()) / "BradyAI")
    ).resolve()
else:
    PROJECT_ROOT = Path(__file__).resolve().parents[1]

# Central database location (default for real Brady)
DB_PATH = PROJECT_ROOT / "database" / "brady_memory.db"


def get_db_path():
    """Return the active database path (supports test overrides)."""
    override = os.getenv("BRADY_DB_PATH")
    if override:
        return Path(override) if override != ":memory:" else ":memory:"
    return DB_PATH


def get_connection(db_path=None):
    """Create and return a connection to Brady's database."""
    target_path = db_path or get_db_path()

    if target_path != ":memory:":
        Path(target_path).parent.mkdir(parents=True, exist_ok=True)

    connection = sqlite3.connect(target_path, timeout=5.0)

    # Return rows that can be accessed by column name
    connection.row_factory = sqlite3.Row

    # Enable foreign key enforcement and safer concurrent access
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("PRAGMA busy_timeout = 5000")

    return connection