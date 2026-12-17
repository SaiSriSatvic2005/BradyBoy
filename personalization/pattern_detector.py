
import sqlite3
from memory.database import get_connection

def detect_patterns(min_occurrences=3):
    """
    Groups similar interaction events and identifies
    repeated behaviours worth investigating.
    """

    if not isinstance(min_occurrences, int) or min_occurrences < 2:
        return {
            "status": "error",
            "message": "Minimum occurrences must be an integer of at least 2."
        }

    connection = None

    try:
        connection = get_connection()
        cursor = connection.cursor()

        cursor.execute("""
            SELECT
                event_type,
                context_key,
                COUNT(*) AS occurrence_count,
                MIN(created_at) AS first_seen,
                MAX(created_at) AS last_seen
            FROM interaction_events
            GROUP BY event_type, context_key
            ORDER BY occurrence_count DESC
        """)

        rows = cursor.fetchall()

        patterns = []

        for row in rows:
            count = row[2]

            patterns.append({
                "event_type": row[0],
                "context_key": row[1],
                "occurrences": count,
                "first_seen": row[3],
                "last_seen": row[4],
                "is_candidate": count >= min_occurrences
            })

        return {
            "status": "success",
            "patterns": patterns
        }

    except sqlite3.Error as error:
        return {
            "status": "error",
            "message": str(error)
        }

    finally:
        if connection:
            connection.close()


if __name__ == "__main__":

    result = detect_patterns()

    if result["status"] == "success":
        print("Detected interaction patterns:\n")

        for pattern in result["patterns"]:
            print(pattern)

            if pattern["is_candidate"]:
                print("  -> Repeated behaviour candidate detected!")
            else:
                print("  -> Not enough evidence yet.")

    else:
        print(result["message"])
