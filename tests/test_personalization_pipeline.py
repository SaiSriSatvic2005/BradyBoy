
import sqlite3

from interaction_logger import log_interaction
from personalization_engine import run_personalization

DB_NAME = "brady_memory.db"

test_event_ids = []

try:
    # Add two temporary events.
    # Your original event makes the total count 3.

    for _ in range(2):
        result = log_interaction(
            event_type="requested_commit_message",
            context_key="successful_development_milestone",
            metadata={"test": True}
        )

        if result["status"] != "success":
            raise RuntimeError(result)

        test_event_ids.append(result["event_id"])

    print("Temporary events inserted:", test_event_ids)

    # Run the complete pipeline safely.
    result = run_personalization(dry_run=True)

    print("\nPipeline result:")
    print(result)

finally:
    # Remove only the temporary events created by this test.
    if test_event_ids:
        connection = sqlite3.connect(DB_NAME)

        try:
            placeholders = ",".join("?" for _ in test_event_ids)

            connection.execute(
                f"DELETE FROM interaction_events WHERE id IN ({placeholders})",
                test_event_ids
            )

            connection.commit()
            print("\nTemporary test events cleaned up.")

        finally:
            connection.close()
