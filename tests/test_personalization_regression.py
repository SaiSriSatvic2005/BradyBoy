from memory.database import get_connection
from memory.memory_manager import retrieve_memory, save_memory
from memory.pending_actions import (
    create_pending_action,
    expire_pending_actions,
    resolve_pending_action,
)
from personalization.interaction_logger import log_interaction
from personalization.personalization_engine import run_personalization
from personalization.personalization_policy import decide_personalization_action
from personalization.pending_preference_manager import resolve_pending_preference


def test_pending_action_reject_and_expiration():
    """Rejecting or expiring a pending action must preserve the original memory."""
    saved = save_memory("preference", "Favourite language is Python.", "user_explicit")
    memory_id = saved["memory_id"]

    # 1. Create a pending delete and reject it
    pending_del = create_pending_action(memory_id, "Delete language", action_type="delete")
    assert pending_del["success"] is True

    rejected = resolve_pending_action(pending_del["action_id"], "no")
    assert rejected["success"] is True
    assert len(retrieve_memory(category="preference", keyword="Python")) == 1

    # 2. Create a pending update, push expires_at into the past, and clean up
    pending_upd = create_pending_action(memory_id, "Favourite language is Rust.", action_type="update")
    assert pending_upd["success"] is True
    expired_id = pending_upd["action_id"]

    conn = get_connection()
    try:
        conn.execute(
            "UPDATE pending_memory_actions SET expires_at = ? WHERE id = ?",
            ("2000-01-01T00:00:00+00:00", expired_id),
        )
        conn.commit()
    finally:
        conn.close()

    cleanup = expire_pending_actions()
    assert cleanup["success"] is True
    assert cleanup["expired_count"] == 1

    # Approving an expired action must fail and keep the original memory
    late_approval = resolve_pending_action(expired_id, "yes")
    assert late_approval["success"] is False
    rows = retrieve_memory(category="preference", keyword="Python")
    assert len(rows) == 1
    assert rows[0]["content"] == "Favourite language is Python."


def test_personalization_policy_thresholds_and_safety():
    """Verify the 3=ask / 5=auto-learn ladder and safety blocks."""
    known = ("requested_commit_message", "successful_development_milestone")

    assert decide_personalization_action(*known, occurrences=2)["action"] == "IGNORE"
    assert decide_personalization_action(*known, occurrences=3)["action"] == "ASK_PERMISSION"
    assert decide_personalization_action(*known, occurrences=5)["action"] == "AUTO_LEARN"

    # Unknown patterns and sensitive patterns must NEVER auto-learn
    assert decide_personalization_action("unknown_event", "some_ctx", occurrences=10)["action"] == "ASK_PERMISSION"
    assert decide_personalization_action(*known, occurrences=10, sensitive=True)["action"] == "ASK_PERMISSION"


def test_personalization_end_to_end_pipeline():
    """2 events -> ignored; 3rd event -> creates proposal -> approval saves 1 memory."""
    # Log 2 events: below ASK_THRESHOLD (3), nothing should trigger
    for _ in range(2):
        assert log_interaction("requested_commit_message", "successful_development_milestone")["status"] == "success"

    early_run = run_personalization(dry_run=False)
    assert early_run["status"] == "success"
    assert early_run["processed"] == 0

    # Log 3rd event: hits ASK_THRESHOLD -> creates pending preference
    assert log_interaction("requested_commit_message", "successful_development_milestone")["status"] == "success"

    ask_run = run_personalization(dry_run=False)
    assert ask_run["status"] == "success"
    assert ask_run["processed"] == 1
    outcome = ask_run["outcomes"][0]
    assert outcome["action"] == "ASK_PERMISSION"

    pending_id = outcome["pending_result"]["pending_id"]

    # Approve the proposal -> saves permanent memory atomically
    approved = resolve_pending_preference(pending_id=pending_id, confirmation="yes")
    assert approved["status"] == "approved"

    saved_prefs = retrieve_memory(category="preference", keyword="Git commit message")
    assert len(saved_prefs) == 1