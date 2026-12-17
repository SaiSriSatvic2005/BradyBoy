
import os
import sqlite3

from memory.database import get_connection

from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from google import genai
from google.genai import types

from personalization.interaction_logger import log_interaction
from personalization.personalization_engine import run_personalization
from personalization.pending_preference_manager import (
    get_pending_preference,
    resolve_pending_preference
)


# ==========================================
# 1. CONFIGURATION
# ==========================================

load_dotenv()

api_key = os.getenv("GEMINI_API_KEY")

if not api_key:
    raise ValueError("No key present!")

client = genai.Client(api_key=api_key)

MODEL = "gemini-3.5-flash-lite"
MAX_TOOL_ROUNDS = 5



# ==========================================
# 2. TOOLS
# ==========================================

def get_time():
    return datetime.now().strftime("%I:%M:%S %p")


def list_files():
    return [
        item.name
        for item in Path(".").iterdir()
        if item.name not in [".env", ".venv"]
    ]


# ==========================================
# 3. TOOL REGISTRY
# ==========================================

tools = {
    "get_time": get_time,
    "list_files": list_files
}


# ==========================================
# 4. TOOL DECLARATIONS
# ==========================================

tool_declarations = [
    types.FunctionDeclaration(
        name="get_time",
        description="Returns the current system time."
    ),
    types.FunctionDeclaration(
        name="list_files",
        description="Lists files and folders in the Brady project."
    )
]

tool_config = types.GenerateContentConfig(
    tools=[
        types.Tool(
            function_declarations=tool_declarations
        )
    ]
)


# ==========================================
# 5. TOOL EXECUTOR
# ==========================================

def execute_tool(call):

    tool_name = call.name

    print(f"\n[TOOL SELECTED] {tool_name}")

    if tool_name not in tools:
        return {
            "success": False,
            "error": "Unknown or unauthorized tool."
        }

    try:
        result = tools[tool_name]()

        print("[TOOL EXECUTED SUCCESSFULLY!]")

        return {
            "success": True,
            "result": result
        }

    except Exception as error:

        print("[TOOL EXECUTION FAILED]", error)

        return {
            "success": False,
            "error": str(error)
        }


# ==========================================
# 6. INTERACTION CLASSIFICATION
# ==========================================

def detect_interaction_event(user_input):
    """
    Detects an explicit commit-message request
    made in the context of a completed milestone.

    Stores structured metadata, not raw chat text.
    """

    text = user_input.lower()

    commit_phrases = [
        "commit message",
        "git commit",
        "commit msg"
    ]

    milestone_phrases = [
        "completed",
        "finished",
        "implemented",
        "fixed",
        "built",
        "successfully",
        "done",
        "working"
    ]

    requested_commit = any(
        phrase in text for phrase in commit_phrases
    )

    mentions_milestone = any(
        phrase in text for phrase in milestone_phrases
    )

    if requested_commit and mentions_milestone:

        return {
            "event_type": "requested_commit_message",
            "context_key": "successful_development_milestone",
            "metadata": {
                "source": "development_workflow",
                "explicit_request": True
            }
        }

    return None


# ==========================================
# 7. PENDING PREFERENCE RETRIEVAL
# ==========================================

def load_pending_preference_ids():
    """
    Retrieves pending, unexpired preference IDs.
    """

    connection = None

    try:
        connection = get_connection()
        cursor = connection.cursor()

        now = datetime.now(timezone.utc).isoformat()

        cursor.execute("""
            SELECT id
            FROM pending_preferences
            WHERE status = 'pending'
            AND expires_at > ?
            ORDER BY id ASC
        """, (now,))

        return [row[0] for row in cursor.fetchall()]

    except sqlite3.Error as error:
        print("[PREFERENCE ERROR]", error)
        return []

    finally:
        if connection:
            connection.close()


# ==========================================
# 8. PERSONALIZATION PROCESSOR
# ==========================================

def process_user_interaction(user_input):
    """
    Records qualifying events and runs the
    adaptive personalization pipeline.
    """

    event = detect_interaction_event(user_input)

    if not event:
        return None

    logged = log_interaction(
        event_type=event["event_type"],
        context_key=event["context_key"],
        metadata=event["metadata"]
    )

    if logged["status"] != "success":
        print("[PERSONALIZATION ERROR]", logged)
        return None

    print(
        "\n[PERSONALIZATION] Interaction recorded:",
        logged["event_id"]
    )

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

            if pending_result.get("status") == "success":
                return pending_result["pending_id"]

            if pending_result.get("status") == "already_pending":
                return pending_result["pending_id"]

    return None


# ==========================================
# 9. PREFERENCE CONFIRMATION
# ==========================================

def show_preference_request(pending_id):
    """
    Displays a pending preference to the user.
    """

    proposal = get_pending_preference(pending_id)

    if not proposal:
        return False

    print("\n[BRADY PERSONALIZATION]")
    print("I've noticed a repeated behaviour.")
    print("Would you like me to remember this preference?")
    print("\nProposed preference:")
    print(proposal["preference"])
    print("\nReply 'yes' to approve or 'no' to reject.")
    print("Reply 'later' to decide another time.")

    return True


def handle_preference_confirmation(pending_id, user_input):
    """
    Processes explicit approval or rejection.
    """

    answer = user_input.strip().lower()

    if answer in {"later", "skip"}:
        print("Brady: Okay. I'll leave the preference pending.")
        return "deferred"

    if answer not in {
        "yes", "y", "confirm",
        "no", "n", "cancel"
    }:
        print("Brady: Please answer yes, no, or later.")
        return "invalid"

    result = resolve_pending_preference(
        pending_id=pending_id,
        confirmation=answer
    )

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
# 10. AGENT LOOP
# ==========================================

def run_brady():

    print("\n==========================")
    print("       BRADY v0.5")
    print("==========================")
    print("Type 'exit' to quit.")

    contents = []

    # Load existing pending preferences
    pending_ids = load_pending_preference_ids()

    active_pending_id = None

    if pending_ids:
        print(
            f"\n[PERSONALIZATION] "
            f"{len(pending_ids)} pending preference(s) found."
        )

        active_pending_id = pending_ids.pop(0)
        show_preference_request(active_pending_id)

    while True:

        user_input = input("\nYou: ").strip()

        if not user_input:
            continue

        # Handle application shutdown
        if user_input.lower() in ["exit", "quit", "stop"]:
            print("Brady: Shutting down. Goodbye!")
            break

        # Handle pending preference confirmation first
        if active_pending_id is not None:

            confirmation_result = handle_preference_confirmation(
                active_pending_id,
                user_input
            )

            if confirmation_result == "invalid":
                continue

            active_pending_id = None

            # Show the next pending preference, if available
            if pending_ids:
                active_pending_id = pending_ids.pop(0)
                show_preference_request(active_pending_id)

            # Do not send confirmation words to Gemini
            # as normal conversation messages.
            if confirmation_result in {"resolved", "deferred"}:
                continue

        # Record qualifying interactions
        new_pending_id = process_user_interaction(user_input)

        if new_pending_id is not None:

            active_pending_id = new_pending_id

            if not show_preference_request(active_pending_id):
                active_pending_id = None

        # Add user message to conversation history
        contents.append(
            types.Content(
                role="user",
                parts=[
                    types.Part.from_text(text=user_input)
                ]
            )
        )

        try:

            response = client.models.generate_content(
                model=MODEL,
                contents=contents,
                config=tool_config
            )

            tool_rounds = 0

            # Continue while Gemini requests tools
            while response.function_calls:

                tool_rounds += 1

                if tool_rounds > MAX_TOOL_ROUNDS:
                    print("Brady: Maximum tool execution rounds reached.")
                    break

                print(f"\n[AGENT LOOP] Tool round {tool_rounds}")

                # Preserve Gemini's function-call message
                model_content = response.candidates[0].content
                contents.append(model_content)

                function_responses = []

                for call in response.function_calls:

                    result = execute_tool(call)

                    print("[TOOL RESULT]", result)

                    function_responses.append(
                        types.Part.from_function_response(
                            name=call.name,
                            response=result
                        )
                    )

                # Send actual tool results to Gemini
                contents.append(
                    types.Content(
                        role="user",
                        parts=function_responses
                    )
                )

                print("[AGENT LOOP] Sending results to Gemini...")

                response = client.models.generate_content(
                    model=MODEL,
                    contents=contents,
                    config=tool_config
                )

            # Display final response
            if response.function_calls:
                print("\nBrady: I reached the tool execution limit.")

            elif response.text:
                print("\nBrady:", response.text)

            else:
                print("\nBrady: I couldn't generate a final response.")

        except Exception as error:

            print("\n[AGENT ERROR]", error)
            print("Brady: Something went wrong. Let's try again.")


# ==========================================
# 11. START BRADY
# ==========================================

if __name__ == "__main__":
    run_brady()
