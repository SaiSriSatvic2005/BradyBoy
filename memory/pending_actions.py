import sqlite3
from datetime import datetime, timedelta, timezone
from memory.database import get_connection




# ==========================================
# 1. CREATE PENDING ACTION
# ==========================================

def create_pending_action(memory_id, proposed_content, action_type="update"):

    if not isinstance(proposed_content, str) or not proposed_content.strip():
        return {
            "success": False,
            "message": "Proposed content cannot be empty."
        }

    if action_type not in {"update", "delete"}:
        return {
            "success": False,
            "message": "Invalid action type."
        }

    connection = get_connection()
    cursor = connection.cursor()

    try:
        # Check whether the memory exists and is active
        cursor.execute("""
            SELECT id
            FROM memories
            WHERE id = ?
            AND status = 'active'
        """, (memory_id,))

        if cursor.fetchone() is None:
            return {
                "success": False,
                "message": "Active memory not found."
            }

        # Calculate expiration time (24 hours)
        now = datetime.now(timezone.utc)
        expires_at = now + timedelta(hours=24)

        cursor.execute("""
            INSERT INTO pending_memory_actions (
                memory_id,
                proposed_content,
                action_type,
                expires_at
            )
            VALUES (?, ?, ?, ?)
        """, (
            memory_id,
            proposed_content.strip(),
            action_type,
            expires_at.isoformat()
        ))

        connection.commit()

        return {
            "success": True,
            "action_id": cursor.lastrowid,
            "expires_at": expires_at.isoformat(),
            "message": "Pending action created successfully."
        }

    finally:
        connection.close()


# ==========================================
# 2. RESOLVE PENDING ACTION
# ==========================================

def resolve_pending_action(action_id, confirmation):

    if not isinstance(confirmation, str):
        return {
            "success": False,
            "message": "Invalid confirmation."
        }

    confirmation = confirmation.strip().lower()

    affirmative = {"yes", "y", "confirm"}
    negative = {"no", "n", "cancel"}

    if confirmation not in affirmative | negative:
        return {
            "success": False,
            "pending": True,
            "message": "Please answer yes or no."
        }

    connection = get_connection()
    cursor = connection.cursor()

    try:
        cursor.execute("BEGIN IMMEDIATE")

        now = datetime.now(timezone.utc).isoformat()

        cursor.execute("""
            SELECT memory_id, proposed_content, action_type
            FROM pending_memory_actions
            WHERE id = ?
            AND status = 'pending'
            AND expires_at > ?
        """, (action_id, now))

        action = cursor.fetchone()

        if action is None:
            connection.rollback()
            return {
                "success": False,
                "message": "Pending action not found or expired."
            }

        memory_id, proposed_content, action_type = action

        if confirmation in negative:
            cursor.execute("""
                UPDATE pending_memory_actions
                SET status = 'rejected'
                WHERE id = ?
            """, (action_id,))

            connection.commit()

            return {
                "success": True,
                "message": "Action rejected. Existing memory preserved."
            }

        # Verify the original memory still exists
        cursor.execute("""
            SELECT id
            FROM memories
            WHERE id = ?
            AND status = 'active'
        """, (memory_id,))

        if cursor.fetchone() is None:
            connection.rollback()
            return {
                "success": False,
                "message": "Original memory no longer exists."
            }

        if action_type == "update":
            cursor.execute("""
                UPDATE memories
                SET content = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
            """, (proposed_content, memory_id))

        elif action_type == "delete":
            cursor.execute("""
                DELETE FROM memories
                WHERE id = ?
            """, (memory_id,))

        cursor.execute("""
            UPDATE pending_memory_actions
            SET status = 'approved'
            WHERE id = ?
        """, (action_id,))

        connection.commit()

        return {
            "success": True,
            "message": f"Pending {action_type} action approved."
        }

    except sqlite3.Error as error:
        connection.rollback()
        return {
            "success": False,
            "message": str(error)
        }

    finally:
        connection.close()


def expire_pending_actions():

    connection = get_connection()
    cursor = connection.cursor()

    try:
        now = datetime.now(timezone.utc).isoformat()

        cursor.execute("""
            UPDATE pending_memory_actions
            SET status = 'expired'
            WHERE status = 'pending'
            AND expires_at <= ?
        """, (now,))

        connection.commit()

        return {
            "success": True,
            "expired_count": cursor.rowcount,
            "message": "Expired actions cleaned up."
        }

    except sqlite3.Error as error:
        connection.rollback()
        return {
            "success": False,
            "message": str(error)
        }

    finally:
        connection.close()
