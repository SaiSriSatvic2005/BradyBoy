import sqlite3
from datetime import datetime, timedelta, timezone

from memory.database import get_connection
from memory.memory_manager import save_memory_with_cursor

# ==========================================
# 1. CREATE PENDING PREFERENCE
# ==========================================

def create_pending_preference(
    preference,
    event_type,
    context_key,
    occurrences
):

    if not isinstance(preference, str) or not preference.strip():
        return {"status": "error", "message": "Invalid preference"}

    if not isinstance(event_type, str) or not event_type.strip():
        return {"status": "error", "message": "Invalid event type"}

    if not isinstance(context_key, str) or not context_key.strip():
        return {"status": "error", "message": "Invalid context"}

    if isinstance(occurrences, bool) or not isinstance(occurrences, int) or occurrences < 1:
        return {"status": "error", "message": "Invalid occurrence count"}

    connection = None

    try:
        connection = get_connection()
        cursor = connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")

        now = datetime.now(timezone.utc).isoformat()

        # Clear stale expired proposals first & commit so they never linger or block new proposals
        cursor.execute("""
            UPDATE pending_preferences
            SET status = 'expired'
            WHERE status = 'pending'
            AND expires_at <= ?
        """, (now,))

        cursor.execute("""
            SELECT id
            FROM pending_preferences
            WHERE event_type = ?
            AND context_key = ?
            AND status = 'pending'
            AND expires_at > ?
        """, (event_type.strip(), context_key.strip(), now))

        existing = cursor.fetchone()

        if existing:
            connection.commit()
            return {
                "status": "already_pending",
                "pending_id": existing[0]
            }

        cursor.execute("""
            SELECT id
            FROM pending_preferences
            WHERE event_type = ?
            AND context_key = ?
            AND status = 'approved'
            LIMIT 1
        """, (event_type.strip(), context_key.strip()))

        approved_row = cursor.fetchone()
        if approved_row:
            connection.commit()
            return {
                "status": "already_approved",
                "pending_id": approved_row[0]
            }

        cursor.execute("""
            SELECT id, created_at
            FROM pending_preferences
            WHERE event_type = ?
            AND context_key = ?
            AND status = 'rejected'
            ORDER BY id DESC
            LIMIT 1
        """, (event_type.strip(), context_key.strip()))

        rejected = cursor.fetchone()

        if rejected:
            rejected_at = datetime.fromisoformat(rejected[1].replace(" ", "T"))
            if rejected_at.tzinfo is None:
                rejected_at = rejected_at.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) - rejected_at < timedelta(days=7):
                connection.commit()
                return {
                    "status": "recently_rejected",
                    "pending_id": rejected[0]
                }

        expires_at = (
            datetime.now(timezone.utc) + timedelta(hours=24)
        ).isoformat()

        cursor.execute("""
            INSERT INTO pending_preferences (
                preference,
                event_type,
                context_key,
                occurrences,
                expires_at
            )
            VALUES (?, ?, ?, ?, ?)
        """, (
            preference.strip(),
            event_type.strip(),
            context_key.strip(),
            occurrences,
            expires_at
        ))

        connection.commit()

        return {
            "status": "success",
            "pending_id": cursor.lastrowid
        }

    except sqlite3.Error as error:
        if connection:
            connection.rollback()

        return {"status": "error", "message": str(error)}

    finally:
        if connection:
            connection.close()


# ==========================================
# 2. RETRIEVE PENDING PREFERENCE
# ==========================================

def get_pending_preference(pending_id):

    connection = None

    try:
        connection = get_connection()
        cursor = connection.cursor()

        now = datetime.now(timezone.utc).isoformat()

        cursor.execute("""
            SELECT
                id,
                preference,
                event_type,
                context_key,
                occurrences,
                expires_at
            FROM pending_preferences
            WHERE id = ?
            AND status = 'pending'
            AND expires_at > ?
        """, (pending_id, now))

        row = cursor.fetchone()

        if not row:
            return None

        return {
            "id": row[0],
            "preference": row[1],
            "event_type": row[2],
            "context_key": row[3],
            "occurrences": row[4],
            "expires_at": row[5]
        }

    except sqlite3.Error as error:
        print("Retrieval error:", error)
        return None

    finally:
        if connection:
            connection.close()


# ==========================================
# 3. APPROVE OR REJECT PREFERENCE
# ==========================================

def resolve_pending_preference(pending_id, confirmation):

    if not isinstance(confirmation, str):
        return {
            "status": "invalid_confirmation",
            "message": "Confirmation must be text."
        }

    confirmation = confirmation.strip().lower()

    affirmative = {"yes", "y", "confirm", "yes please"}
    negative = {"no", "n", "cancel", "no thanks"}

    if confirmation not in affirmative | negative:
        return {
            "status": "invalid_confirmation",
            "message": "Please answer yes or no."
        }

    connection = None

    try:
        connection = get_connection()

        # Acquire a write lock before reading the proposal.
        # This prevents concurrent approvals racing each other.
        connection.execute("BEGIN IMMEDIATE")

        cursor = connection.cursor()

        now = datetime.now(timezone.utc).isoformat()

        cursor.execute("""
            SELECT
                id,
                preference,
                event_type,
                context_key,
                expires_at
            FROM pending_preferences
            WHERE id = ?
            AND status = 'pending'
        """, (pending_id,))

        proposal = cursor.fetchone()

        if not proposal:
            connection.rollback()

            return {
                "status": "not_found",
                "message": "Preference not found or already resolved."
            }

        (
            proposal_id,
            preference,
            event_type,
            context_key,
            expires_at
        ) = proposal

        # Check expiration inside the same transaction.
        if expires_at <= now:

            cursor.execute("""
                UPDATE pending_preferences
                SET status = 'expired'
                WHERE id = ?
                AND status = 'pending'
            """, (proposal_id,))

            connection.commit()

            return {
                "status": "expired",
                "message": "This preference proposal has expired."
            }

        # Handle rejection.
        if confirmation in negative:

            cursor.execute("""
                UPDATE pending_preferences
                SET status = 'rejected'
                WHERE id = ?
                AND status = 'pending'
            """, (proposal_id,))

            connection.commit()

            return {"status": "rejected"}

        # Handle approval.
        # Memory insertion uses the SAME connection and transaction.
        memory_result = save_memory_with_cursor(
            cursor=cursor,
            category="preference",
            content=preference,
            source="adaptive_personalization",
            confidence=0.8,
            memory_key=f"adaptive:{event_type}:{context_key}"
        )

        # If validation or conflict detection fails,
        # do not approve the pending proposal.
        if not memory_result.get("success"):

            connection.rollback()

            return {
                "status": "save_failed",
                "memory_result": memory_result
            }

        # Mark proposal as approved in the SAME transaction.
        cursor.execute("""
            UPDATE pending_preferences
            SET status = 'approved'
            WHERE id = ?
            AND status = 'pending'
        """, (proposal_id,))

        if cursor.rowcount != 1:
            connection.rollback()

            return {
                "status": "error",
                "message": "Could not update proposal status."
            }

        # Both changes become permanent together.
        connection.commit()

        return {
            "status": "approved",
            "memory_result": memory_result
        }

    except sqlite3.Error as error:

        if connection:
            connection.rollback()

        return {
            "status": "error",
            "message": str(error)
        }

    finally:
        if connection:
            connection.close()


# ==========================================
# 4. EXPIRE OLD PREFERENCES
# ==========================================

def expire_pending_preferences():

    connection = None

    try:
        connection = get_connection()
        cursor = connection.cursor()

        now = datetime.now(timezone.utc).isoformat()

        cursor.execute("""
            UPDATE pending_preferences
            SET status = 'expired'
            WHERE status = 'pending'
            AND expires_at <= ?
        """, (now,))

        expired_count = cursor.rowcount

        connection.commit()

        return {
            "status": "success",
            "expired_count": expired_count
        }

    except sqlite3.Error as error:
        if connection:
            connection.rollback()

        return {
            "status": "error",
            "message": str(error)
        }

    finally:
        if connection:
            connection.close()
