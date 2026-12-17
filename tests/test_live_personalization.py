
import sqlite3

from interaction_logger import log_interaction
from personalization_engine import run_personalization
from pending_preference_manager import get_pending_preference

DB_NAME = "brady_memory.db"
test_event_ids = []

try:
    # Add two temporary events.
    # The original event makes the total three.

    for _ in range(2):
        result = log_interaction(
            event_type="requested_commit_message",
            context_key="successful_development_milestone",
            metadata={"test": True}
        )

        if result["status"] != "success":
            raise RuntimeError(result)

        test_event_ids.append(result["event_id"])

    # Run the real engine, not dry-run mode.
    result = run_personalization(dry_run=False)

    print("Personalization result:")
    print(result)

    # Find the generated pending preference.
    if result["status"] == "success":
        for outcome in result["outcomes"]:
            pending_result = outcome.get("pending_result")

            if pending_result and pending_result.get("pending_id"):
                pending_id = pending_result["pending_id"]

                print("\nPending preference:")
                print(get_pending_preference(pending_id))

finally:
    # Remove only temporary interaction events.
    if test_event_ids:
        connection = sqlite3.connect(DB_NAME)

        try:
            connection.executemany(
                "DELETE FROM interaction_events WHERE id = ?",
                [(event_id,) for event_id in test_event_ids]
            )

            connection.commit()
            print("\nTemporary events cleaned up.")

        finally:
            connection.close()
