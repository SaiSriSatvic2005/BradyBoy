
import sqlite3
import json
from datetime import datetime, timezone

DB_NAME = "brady_memory.db"


def log_interaction(event_type, context_key, metadata=None):
    """
    Records one interaction event in the database.
    """

    # Validate required inputs
    if not isinstance(event_type, str) or not event_type.strip():
        return {"status": "error", "message": "Invalid event type"}

    if not isinstance(context_key, str) or not context_key.strip():
        return {"status": "error", "message": "Invalid context key"}

    # Metadata must be a dictionary
    if metadata is not None and not isinstance(metadata, dict):
        return {"status": "error", "message": "Metadata must be a dictionary"}

    # Convert metadata into JSON text for SQLite storage
    metadata_json = json.dumps(metadata or {})

    connection = None

    try:
        connection = sqlite3.connect(DB_NAME)
        cursor = connection.cursor()

        cursor.execute("""
            INSERT INTO interaction_events
            (event_type, context_key, metadata, created_at)
            VALUES (?, ?, ?, ?)
        """, (
            event_type.strip(),
            context_key.strip(),
            metadata_json,
            datetime.now(timezone.utc).isoformat()
        ))

        connection.commit()

        return {
            "status": "success",
            "event_id": cursor.lastrowid
        }

    except sqlite3.Error as error:
        return {"status": "error", "message": str(error)}

    finally:
        if connection:
            connection.close()


def get_recent_interactions(limit=10):
    """
    Retrieves the most recent interaction events.
    """

    if not isinstance(limit, int) or limit <= 0:
        return []

    connection = None

    try:
        connection = sqlite3.connect(DB_NAME)
        cursor = connection.cursor()

        cursor.execute("""
            SELECT id, event_type, context_key, metadata, created_at
            FROM interaction_events
            ORDER BY id DESC
            LIMIT ?
        """, (limit,))

        rows = cursor.fetchall()

        return [
            {
                "id": row[0],
                "event_type": row[1],
                "context_key": row[2],
                "metadata": json.loads(row[3] or "{}"),
                "created_at": row[4]
            }
            for row in rows
        ]

    except (sqlite3.Error, json.JSONDecodeError) as error:
        print("Error retrieving interactions:", error)
        return []

    finally:
        if connection:
            connection.close()


if __name__ == "__main__":

    result = log_interaction(
        event_type="requested_commit_message",
        context_key="successful_development_milestone",
        metadata={
            "source": "development_workflow",
            "explicit_request": True
        }
    )

    print("Insert result:", result)

    print("\nRecent interactions:")
    for event in get_recent_interactions():
        print(event)
