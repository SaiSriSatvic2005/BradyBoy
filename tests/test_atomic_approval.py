
from pending_preference_manager import (
    create_pending_preference,
    resolve_pending_preference,
    get_pending_preference
)

from memory_manager import retrieve_memory


# 1. Create a unique test proposal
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


# 2. Approve the proposal
approval = resolve_pending_preference(
    pending_id=pending_id,
    confirmation="yes"
)

print("\nApproval:", approval)


# 3. Verify permanent memory
saved = retrieve_memory(
    category="preference",
    keyword="Brady atomic approval test preference"
)

print("\nSaved memory:", saved)


# 4. Try approving it again
repeated = resolve_pending_preference(
    pending_id=pending_id,
    confirmation="yes"
)

print("\nRepeated approval:", repeated)


# 5. Verify the proposal cannot be retrieved as pending
remaining = get_pending_preference(pending_id)

print("\nStill pending:", remaining)
