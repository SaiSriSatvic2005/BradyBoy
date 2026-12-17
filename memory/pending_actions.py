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
# 2. GET PENDING ACTION
# ==========================================

def get_pending_action(action_id):

    connection = get_connection()
    cursor = connection.cursor()

    try:
        now = datetime.now(timezone.utc).isoformat()

        cursor.execute("""
            SELECT
                id,
                memory_id,
                proposed_content,
                action_type,
                status,
                expires_at
            FROM pending_memory_actions
            WHERE id = ?
            AND status = 'pending'
            AND expires_at > ?
        """, (action_id, now))

        result = cursor.fetchone()

        if result is None:
            return {
                "success": False,
                "message": "Pending action not found or expired."
            }

        return {
            "success": True,
            "action": result
        }

    finally:
        connection.close()


# ==========================================
# 3. RESOLVE PENDING ACTION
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

# ==========================================
# 4. TESTING
# ==========================================


if __name__ == "__main__":

    connection = get_connection()
    cursor = connection.cursor()

    # Create a temporary memory
    cursor.execute("""
        INSERT INTO memories (
            category, content, source, confidence, memory_key
        )
        VALUES (?, ?, ?, ?, ?)
    """, (
        "preference",
        "My favourite language is Java",
        "testing",
        1.0,
        "pending_security_test"
    ))

    memory_id = cursor.lastrowid
    connection.commit()

    connection.close()

    print("Temporary memory ID:", memory_id)

    # ==================================
    # TEST 1: APPROVAL
    # ==================================

    created = create_pending_action(
        memory_id,
        "My favourite language is Python"
    )

    action_id = created["action_id"]

    print("\nTEST 1 - Create:")
    print(created)

    approved = resolve_pending_action(
        action_id,
        "yes"
    )

    print("\nTEST 2 - Approval:")
    print(approved)

    # ==================================
    # TEST 2: REPEATED CONFIRMATION
    # ==================================

    repeated = resolve_pending_action(
        action_id,
        "yes"
    )

    print("\nTEST 3 - Repeated confirmation:")
    print(repeated)

    # ==================================
    # TEST 3: EXPIRATION
    # ==================================

    expired_action = create_pending_action(
        memory_id,
        "My favourite language is C++"
    )

    expired_id = expired_action["action_id"]

    connection = get_connection()
    cursor = connection.cursor()

    # Set expiry to a past timestamp
    cursor.execute("""
        UPDATE pending_memory_actions
        SET expires_at = ?
        WHERE id = ?
    """, ("2000-01-01T00:00:00+00:00", expired_id))

    connection.commit()
    connection.close()

    cleanup = expire_pending_actions()

    print("\nTEST 4 - Expiration cleanup:")
    print(cleanup)

    expired_result = resolve_pending_action(
        expired_id,
        "yes"
    )

    print("\nTEST 5 - Expired confirmation:")
    print(expired_result)

    # ==================================
    # VERIFY FINAL MEMORY
    # ==================================

    connection = get_connection()
    cursor = connection.cursor()

    cursor.execute("""
        SELECT id, content
        FROM memories
        WHERE id = ?
    """, (memory_id,))

    print("\nFINAL MEMORY:")
    print(cursor.fetchone())

    # ==================================
    # CLEANUP
    # ==================================

    cursor.execute("""
        DELETE FROM pending_memory_actions
        WHERE id IN (?, ?)
    """, (action_id, expired_id))

    cursor.execute("""
        DELETE FROM memories
        WHERE id = ?
    """, (memory_id,))

    connection.commit()
    connection.close()

    print("\nTEST CLEANUP: Completed.")
