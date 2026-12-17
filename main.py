import sqlite3
from datetime import datetime, timezone

from agent.brain import BradyBrain
from intelligence.voice import VoiceAssistant
from memory.database import get_connection

from personalization.pending_preference_manager import (
    get_pending_preference,
    resolve_pending_preference,
)
from personalization.personalization_engine import run_personalization


# ==========================================
# 1. INTERACTION CLASSIFICATION
# ==========================================

def process_user_interaction(user_input, brain):
    """Extract genuine interactions and return list of newly created pending preference IDs."""
    extracted = brain.extractor.extract_and_record(user_input)
    if not extracted.get("recorded"):
        return []

    print("\n[CONTEXT] Extracted:", ", ".join(extracted.get("actions", [])))
    result = run_personalization(dry_run=False)
    if result["status"] != "success":
        print("[PERSONALIZATION ERROR]", result)
        return []

    new_pending_ids = []
    for outcome in result["outcomes"]:
        print("[PERSONALIZATION DECISION]", outcome["action"])
        if outcome["action"] == "AUTO_LEARN":
            print("[PERSONALIZATION] Preference learned.")
        elif outcome["action"] == "ASK_PERMISSION":
            pending_result = outcome.get("pending_result", {})
            # Only surface newly created proposals here; already_pending proposals are not re-nagged
            if pending_result.get("status") == "success":
                new_pending_ids.append(pending_result["pending_id"])
    return new_pending_ids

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
    print("       BRADY v0.9")
    print("==========================")
    print("Type 'exit' to quit. Optional: '/voice <audio_path>' or '/speak' to toggle TTS.")

    brain = BradyBrain()
    voice = VoiceAssistant(brain)
    speak_enabled = False
    briefing = brain.get_startup_briefing()
    if briefing:
        print("\n[WELCOME BACK]\n" + briefing)
    pending_ids = load_pending_preference_ids()
    active_pending_id = None

    if pending_ids:
        print(f"\n[PERSONALIZATION] {len(pending_ids)} pending preference(s) found.")
        active_pending_id = pending_ids.pop(0)
        if not show_preference_request(active_pending_id):
            active_pending_id = None

    while True:
        try:
            user_input = input("\nYou: ").strip()
        except (KeyboardInterrupt, EOFError):
            brain.end_session()
            print("\nBrady: Shutting down. Goodbye!")
            break
        if not user_input:
            continue

        if user_input.lower() in {"exit", "quit", "stop"}:
            brain.end_session()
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

        if user_input.lower() == "/speak":
            speak_enabled = not speak_enabled
            print(f"Brady: Voice output is now {'ON' if speak_enabled else 'OFF'}.")
            continue

        is_voice_cmd = user_input.lower().startswith("/voice ")
        if not is_voice_cmd:
            new_pending_ids = process_user_interaction(user_input, brain)
            if new_pending_ids:
                pending_ids.extend(new_pending_ids)
                if active_pending_id is None:
                    active_pending_id = pending_ids.pop(0)
                    if not show_preference_request(active_pending_id):
                        active_pending_id = None

        try:
            if is_voice_cmd:
                audio_path = user_input[7:].strip().strip('"').strip("'")
                voice_res = voice.handle_voice_file(audio_path, speak_reply=False)
                turn = voice_res.turn
            else:
                turn = brain.chat(user_input)

            while turn.approval_request is not None:
                if speak_enabled:
                    voice.finalize_voice_turn(turn, speak_reply=True)
                req = turn.approval_request
                print(f"\n[APPROVAL REQUIRED] Tool: {req.tool} | Args: {req.args}")
                print(f"Reason: {req.reason}")
                choice = input("Allow this action? (yes/no): ").strip().lower()
                while choice not in {"yes", "y", "no", "n"}:
                    choice = input("Please reply 'yes' or 'no': ").strip().lower()
                turn = brain.resolve_pending_tool(approved=choice in {"yes", "y"})

            for event in turn.tool_events:
                print(f"\n[TOOL SELECTED] {event['tool']}")
                print("[TOOL RESULT]", event["result"])
            print("\nBrady:", turn.reply)
            if speak_enabled:
                voice.finalize_voice_turn(turn, speak_reply=True)
        except (KeyboardInterrupt, EOFError):
            brain.cancel_pending_tool()
            print("\nBrady: Action cancelled.")
        except Exception as error:
            brain.cancel_pending_tool()
            print("\n[AGENT ERROR]", error)
            print("Brady: Something went wrong. Let's try again.")


if __name__ == "__main__":
    run_brady()