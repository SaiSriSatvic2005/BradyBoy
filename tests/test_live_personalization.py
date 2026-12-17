
from memory.database import get_connection

from personalization.interaction_logger import log_interaction
from personalization.personalization_engine import run_personalization
from personalization.pending_preference_manager import get_pending_preference


def test_live_personalization():

    test_event_ids = []

    try:
        # Create two temporary interaction events.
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

        # Run the real personalization engine.
        result = run_personalization(dry_run=False)

        print("\nPersonalization result:")
        print(result)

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
            connection = get_connection()

            try:
                connection.executemany(
                    "DELETE FROM interaction_events WHERE id = ?",
                    [(event_id,) for event_id in test_event_ids]
                )

                connection.commit()
                print("\nTemporary events cleaned up.")

            finally:
                connection.close()


if __name__ == "__main__":
    confirmation = input(
        "This test can create permanent preferences. Continue? (yes/no): "
    ).strip().lower()

    if confirmation == "yes":
        test_live_personalization()
    else:
        print("Test cancelled.")
