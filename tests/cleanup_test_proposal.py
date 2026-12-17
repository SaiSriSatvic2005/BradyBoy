
from memory.database import get_connection


def cleanup_test_proposal(pending_id):
    connection = get_connection()

    try:
        cursor = connection.cursor()

        cursor.execute("""
            UPDATE pending_preferences
            SET status = 'rejected'
            WHERE id = ?
            AND status = 'pending'
        """, (pending_id,))

        connection.commit()

        cursor.execute("""
            SELECT id, status
            FROM pending_preferences
            WHERE id = ?
        """, (pending_id,))

        print("Test proposal status:", cursor.fetchone())

    finally:
        connection.close()


if __name__ == "__main__":
    pending_id = int(input("Enter the pending preference ID to reject: "))
    cleanup_test_proposal(pending_id)
