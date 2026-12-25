from contextlib import contextmanager
import os
from pathlib import Path
import sqlite3
import sys
import threading

# Locate the writable Brady root (per-user %LOCALAPPDATA%\BradyAI when packaged, repo root in dev)
if getattr(sys, "frozen", False):
    PROJECT_ROOT = Path(
        os.getenv("BRADY_DATA_DIR") or (Path(os.getenv("LOCALAPPDATA") or Path.home()) / "BradyAI")
    ).resolve()
else:
    PROJECT_ROOT = Path(__file__).resolve().parents[1]

# Central database location (default for real Brady)
DB_PATH = PROJECT_ROOT / "database" / "brady_memory.db"

_TLS = threading.local()
_WAL_INITIALIZED_LOCK = threading.Lock()
_WAL_INITIALIZED_PATHS: set[tuple[str, int]] = set()


class _PooledConnection:
    """Thin proxy keeping a thread-local SQLite connection open across callers."""

    __slots__ = ("_conn", "_path_key")

    def __init__(self, conn: sqlite3.Connection, path_key: str):
        self._conn = conn
        self._path_key = path_key

    def __getattr__(self, name: str):
        return getattr(self._conn, name)

    def __enter__(self):
        return self._conn.__enter__()

    def __exit__(self, exc_type, exc_val, exc_tb):
        return self._conn.__exit__(exc_type, exc_val, exc_tb)

    def close(self) -> None:
        # Roll back any dangling uncommitted writes before returning conn to thread pool.
        try:
            if self._conn.in_transaction:
                self._conn.rollback()
        except sqlite3.Error:
            pass

    def close_real(self) -> None:
        try:
            self._conn.close()
        except sqlite3.Error:
            pass


def get_db_path():
    """Return the active database path (supports test overrides)."""
    override = os.getenv("BRADY_DB_PATH")
    if override:
        return Path(override) if override != ":memory:" else ":memory:"
    return DB_PATH


def _open_raw_connection(target_path, *, init_wal: bool = True) -> sqlite3.Connection:
    if target_path != ":memory:":
        Path(target_path).parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(target_path, timeout=5.0, check_same_thread=False)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 5000")
    if init_wal and target_path != ":memory:":
        connection.execute("PRAGMA journal_mode = WAL")
    return connection


def get_connection(db_path=None):
    """Return a thread-local pooled SQLite connection (re-opens safely if DB path or inode changes)."""
    target_path = db_path or get_db_path()
    if target_path == ":memory:":
        return _open_raw_connection(target_path, init_wal=False)

    resolved = Path(target_path).resolve()
    path_key = str(resolved)
    try:
        cur_ino = resolved.stat().st_ino if resolved.exists() else 0
    except OSError:
        cur_ino = 0

    pooled_map: dict[str, tuple[int, _PooledConnection]] | None = getattr(_TLS, "conns", None)
    if pooled_map is None:
        pooled_map = {}
        _TLS.conns = pooled_map

    existing = pooled_map.get(path_key)
    if existing is not None:
        old_ino, proxy = existing
        # Reuse while file still points to the same inode (or hasn't been replaced on disk).
        if old_ino == cur_ino and (cur_ino != 0 or not resolved.exists()):
            return proxy
        proxy.close_real()
        pooled_map.pop(path_key, None)

    wal_key = (path_key, cur_ino)
    with _WAL_INITIALIZED_LOCK:
        need_wal = wal_key not in _WAL_INITIALIZED_PATHS
        raw = _open_raw_connection(resolved, init_wal=need_wal)
        if need_wal:
            try:
                new_ino = resolved.stat().st_ino if resolved.exists() else cur_ino
            except OSError:
                new_ino = cur_ino
            _WAL_INITIALIZED_PATHS.add((path_key, new_ino))
            cur_ino = new_ino

    proxy = _PooledConnection(raw, path_key)
    pooled_map[path_key] = (cur_ino, proxy)
    return proxy


def close_thread_connections() -> None:
    """Close any pooled connections owned by the calling thread."""
    pooled_map = getattr(_TLS, "conns", None)
    if not pooled_map:
        return
    for _, proxy in list(pooled_map.values()):
        proxy.close_real()
    pooled_map.clear()


@contextmanager
def begin_immediate(db_path=None):
    """Execute a read-modify-write SQLite section safely inside BEGIN IMMEDIATE."""
    conn = get_connection(db_path)
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        raise


def prune_audit_logs(max_days: int = 60, max_rows: int = 25000, db_path=None) -> int:
    """Prune old audit_logs rows safely so SQLite stays fast and compact."""
    keep_days = max(1, min(3650, int(max_days)))
    keep_rows = max(100, int(max_rows))
    with begin_immediate(db_path) as conn:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'audit_logs'"
        ).fetchone()
        if not exists:
            return 0
        deleted_age = conn.execute(
            "DELETE FROM audit_logs WHERE created_at < datetime('now', ?)",
            (f"-{keep_days} days",),
        ).rowcount
        deleted_cap = conn.execute(
            """
            DELETE FROM audit_logs
            WHERE id NOT IN (
                SELECT id FROM audit_logs ORDER BY id DESC LIMIT ?
            )
            """,
            (keep_rows,),
        ).rowcount
        return max(0, int(deleted_age or 0)) + max(0, int(deleted_cap or 0))
