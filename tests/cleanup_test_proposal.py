
import sqlite3

connection = sqlite3.connect("brady_memory.db")

try:
    cursor = connection.cursor()

    cursor.execute("""
        UPDATE pending_preferences
        SET status = 'rejected'
        WHERE id = ?
        AND status = 'pending'
    """, (4,))

    connection.commit()

    cursor.execute("""
        SELECT id, status
        FROM pending_preferences
        WHERE id = ?
    """, (4,))

    print("Test proposal status:", cursor.fetchone())

finally:
    connection.close()
