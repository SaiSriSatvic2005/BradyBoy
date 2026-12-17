
from personalization.pending_preference_manager import (
    create_pending_preference,
    resolve_pending_preference,
    get_pending_preference
)

from memory.memory_manager import retrieve_memory


def test_atomic_approval():

    created = create_pending_preference(
        preference="Brady atomic approval test preference.",
        event_type="atomic_test_event",
        context_key="atomic_test_context",
        occurrences=3
    )

    print("Creation:", created)

    if created["status"] != "success":
        raise RuntimeError("Could not create test proposal.")

    pending_id = created["pending_id"]

    # Approve the proposal
    approval = resolve_pending_preference(
        pending_id=pending_id,
        confirmation="yes"
    )

    print("\nApproval:", approval)

    # Verify permanent memory
    saved = retrieve_memory(
        category="preference",
        keyword="Brady atomic approval test preference"
    )

    print("\nSaved memory:", saved)

    # Try approving it again
    repeated = resolve_pending_preference(
        pending_id=pending_id,
        confirmation="yes"
    )

    print("\nRepeated approval:", repeated)

    # Verify proposal is no longer pending
    remaining = get_pending_preference(pending_id)

    print("\nStill pending:", remaining)


if __name__ == "__main__":
    test_atomic_approval()
