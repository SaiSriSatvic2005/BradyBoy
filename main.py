import sqlite3
from datetime import datetime, timezone

from agent.brain import BradyBrain
from memory.database import get_connection
from personalization.interaction_logger import log_interaction
from personalization.pending_preference_manager import (
    get_pending_preference,
    resolve_pending_preference,
)
from personalization.personalization_engine import run_personalization


# ==========================================
# 1. INTERACTION CLASSIFICATION
# ==========================================

def detect_interaction_event(user_input):
    """Detects explicit commit-message requests after a completed milestone."""
    text = user_input.lower()

    commit_phrases = ["commit message", "git commit", "commit msg"]
    milestone_phrases = [
        "completed", "finished", "implemented", "fixed",
        "built", "successfully", "done", "working",
    ]

    if any(p in text for p in commit_phrases) and any(p in text for p in milestone_phrases):
        return {
            "event_type": "requested_commit_message",
            "context_key": "successful_development_milestone",
            "metadata": {"source": "development_workflow", "explicit_request": True},
        }
    return None


# ==========================================
# 2. PENDING PREFERENCE WORKFLOW
# ==========================================

def load_pending_preference_ids():
    connection = None
    try:
        connection = get_connection()
        now = datetime.now(timezone.utc).isoformat()
        rows = connection.execute(
            """
            SELECT id FROM pending_preferences
            WHERE status = 'pending' AND expires_at > ?
            ORDER BY id ASC
            """,
            (now,),
        ).fetchall()
        return [row[0] for row in rows]
    except sqlite3.Error as error:
        print("[PREFERENCE ERROR]", error)
        return []
    finally:
        if connection:
            connection.close()


def process_user_interaction(user_input):
    event = detect_interaction_event(user_input)
    if not event:
        return None

    logged = log_interaction(
        event_type=event["event_type"],
        context_key=event["context_key"],
        metadata=event["metadata"],
    )
    if logged["status"] != "success":
        print("[PERSONALIZATION ERROR]", logged)
        return None

    print("\n[PERSONALIZATION] Interaction recorded:", logged["event_id"])
    result = run_personalization(dry_run=False)
    if result["status"] != "success":
        print("[PERSONALIZATION ERROR]", result)
        return None

    for outcome in result["outcomes"]:
        print("[PERSONALIZATION DECISION]", outcome["action"])
        if outcome["action"] == "AUTO_LEARN":
            print("[PERSONALIZATION] Preference learned.")
        elif outcome["action"] == "ASK_PERMISSION":
            pending_result = outcome.get("pending_result", {})
            if pending_result.get("status") in {"success", "already_pending"}:
                return pending_result["pending_id"]
    return None


def show_preference_request(pending_id):
    proposal = get_pending_preference(pending_id)
    if not proposal:
        return False

    print("\n[BRADY PERSONALIZATION]")
    print("I've noticed a repeated behaviour.")
    print("Would you like me to remember this preference?\n")
    print("Proposed preference:")
    print(proposal["preference"])
    print("\nReply 'yes' to approve, 'no' to reject, or 'later' to decide another time.")
    return True


def handle_preference_confirmation(pending_id, user_input):
    answer = user_input.strip().lower()
    if answer in {"later", "skip"}:
        print("Brady: Okay. I'll leave the preference pending.")
        return "deferred"

    if answer not in {"yes", "y", "confirm", "no", "n", "cancel"}:
        print("Brady: Please answer yes, no, or later.")
        return "invalid"

    result = resolve_pending_preference(pending_id=pending_id, confirmation=answer)
    if result["status"] == "approved":
        print("Brady: Preference saved successfully!")
    elif result["status"] == "rejected":
        print("Brady: Understood. I won't save that preference.")
    elif result["status"] == "expired":
        print("Brady: That preference proposal has expired.")
    else:
        print("Brady:", result)
    return "resolved"


# ==========================================
# 3. CLI LOOP
# ==========================================

def run_brady():
    print("\n==========================")
    print("       BRADY v0.5")
    print("==========================")
    print("Type 'exit' to quit.")

    brain = BradyBrain()
    pending_ids = load_pending_preference_ids()
    active_pending_id = None

    if pending_ids:
        print(f"\n[PERSONALIZATION] {len(pending_ids)} pending preference(s) found.")
        active_pending_id = pending_ids.pop(0)
        if not show_preference_request(active_pending_id):
            active_pending_id = None

    while True:
        user_input = input("\nYou: ").strip()
        if not user_input:
            continue

        if user_input.lower() in {"exit", "quit", "stop"}:
            print("Brady: Shutting down. Goodbye!")
            break

        if active_pending_id is not None:
            confirmation_result = handle_preference_confirmation(active_pending_id, user_input)
            if confirmation_result == "invalid":
                continue

            active_pending_id = None
            if pending_ids:
                active_pending_id = pending_ids.pop(0)
                if not show_preference_request(active_pending_id):
                    active_pending_id = None

            if confirmation_result in {"resolved", "deferred"}:
                continue

        new_pending_id = process_user_interaction(user_input)
        if new_pending_id is not None:
            active_pending_id = new_pending_id
            if not show_preference_request(active_pending_id):
                active_pending_id = None

        try:
            turn = brain.chat(user_input)
            for event in turn.tool_events:
                print(f"\n[TOOL SELECTED] {event['tool']}")
                print("[TOOL RESULT]", event["result"])
            print("\nBrady:", turn.reply)
        except Exception as error:
            print("\n[AGENT ERROR]", error)
            print("Brady: Something went wrong. Let's try again.")


if __name__ == "__main__":
    run_brady()