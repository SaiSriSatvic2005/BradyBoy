import sqlite3
import threading
import pytest

from memory.database import get_connection
from memory.memory_manager import retrieve_memory
from personalization.pending_preference_manager import (
    create_pending_preference,
    resolve_pending_preference,
)


def test_foreign_key_cascade_deletes_children():
    """Deleting a parent project or memory must auto-delete its child rows."""
    connection = get_connection()
    try:
        cursor = connection.cursor()

        # 1. Create a parent project and a child project_update
        cursor.execute(
            "INSERT INTO projects (name, objective) VALUES (?, ?)",
            ("Brady", "Personal AI agent"),
        )
        project_id = cursor.lastrowid

        cursor.execute(
            "INSERT INTO project_updates (project_id, update_type, description) VALUES (?, ?, ?)",
            (project_id, "milestone", "Finished v0.5 tests"),
        )

        # 2. Delete the parent project
        cursor.execute("DELETE FROM projects WHERE id = ?", (project_id,))
        connection.commit()

        # 3. Child update must be gone automatically (no orphan rows!)
        remaining_updates = cursor.execute(
            "SELECT COUNT(*) FROM project_updates WHERE project_id = ?",
            (project_id,),
        ).fetchone()[0]

        assert remaining_updates == 0
    finally:
        connection.close()


def test_unique_and_not_null_constraints_enforced():
    """SQLite itself must reject duplicate project names and blank task titles."""
    connection = get_connection()
    try:
        # Duplicate project name should fail with IntegrityError
        connection.execute(
            "INSERT INTO projects (name) VALUES (?)",
            ("Brady",),
        )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO projects (name) VALUES (?)",
                ("Brady",),
            )

        # Missing required title (NULL) in tasks should fail with IntegrityError
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO tasks (title) VALUES (?)",
                (None,),
            )
    finally:
        connection.close()


def test_concurrent_preference_approval_only_succeeds_once():
    """Two simultaneous approvals for the same proposal must save only ONE memory."""
    created = create_pending_preference(
        preference="Prefer concise commit messages.",
        event_type="race_test_event",
        context_key="race_test_context",
        occurrences=3,
    )
    assert created["status"] == "success"
    pending_id = created["pending_id"]

    # Starting pistol: forces both threads to call resolve_pending_preference together
    barrier = threading.Barrier(2)
    results = []
    lock = threading.Lock()

    def approve_worker():
        barrier.wait()
        outcome = resolve_pending_preference(pending_id=pending_id, confirmation="yes")
        with lock:
            results.append(outcome["status"])

    t1 = threading.Thread(target=approve_worker)
    t2 = threading.Thread(target=approve_worker)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    # Exactly one thread wins ('approved'); the other must fail cleanly ('not_found')
    assert sorted(results) == ["approved", "not_found"]

    # Verify only ONE memory was saved in the database
    saved = retrieve_memory(
        category="preference",
        keyword="Prefer concise commit messages.",
    )
    assert len(saved) == 1