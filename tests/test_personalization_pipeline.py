
from memory.database import get_connection

from personalization.interaction_logger import log_interaction
from personalization.personalization_engine import run_personalization


def test_personalization_pipeline():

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

        # Run the pipeline in dry-run mode.
        result = run_personalization(dry_run=True)

        print("\nPipeline result:")
        print(result)

    finally:
        # Remove only temporary events created by this test.
        if test_event_ids:
            connection = get_connection()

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


if __name__ == "__main__":
    test_personalization_pipeline()
