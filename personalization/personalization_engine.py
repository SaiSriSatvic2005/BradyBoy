
from personalization.preference_learner import generate_preference_proposals
from personalization.personalization_policy import decide_personalization_action
from personalization.pending_preference_manager import (
    create_pending_preference,
    expire_pending_preferences,
)
from memory.memory_manager import save_memory


def process_preference(proposal, dry_run=False):
    """Evaluates and processes one preference proposal."""

    decision = decide_personalization_action(
        event_type=proposal["event_type"],
        context_key=proposal["context_key"],
        occurrences=proposal["occurrences"],
        sensitive=False
    )

    action = decision["action"]

    if action == "IGNORE":
        return {
            "action": action,
            "reason": decision["reason"]
        }

    if action == "ASK_PERMISSION":

        if dry_run:
            return {
                "action": action,
                "reason": "Dry run: no pending proposal created.",
                "preference": proposal["preference"]
            }

        pending_result = create_pending_preference(
            preference=proposal["preference"],
            event_type=proposal["event_type"],
            context_key=proposal["context_key"],
            occurrences=proposal["occurrences"]
        )

        return {
            "action": action,
            "reason": decision["reason"],
            "pending_result": pending_result
        }

    if action == "AUTO_LEARN":

        if dry_run:
            return {
                "action": action,
                "reason": "Dry run: preference was not saved."
            }

        memory_result = save_memory(
            category="preference",
            content=proposal["preference"],
            source="adaptive_personalization",
            confidence=0.8,
            memory_key=(
                f"adaptive:{proposal['event_type']}:"
                f"{proposal['context_key']}"
            )
        )

        return {
            "action": action,
            "reason": decision["reason"],
            "memory_result": memory_result
        }

    return {
        "action": "REJECT",
        "reason": "Unknown policy decision."
    }


def run_personalization(dry_run=False):
    """Runs the complete personalization pipeline."""

    if not dry_run:
        expire_pending_preferences()

    result = generate_preference_proposals()

    if result["status"] != "success":
        return result

    outcomes = []

    for proposal in result["proposals"]:
        outcome = process_preference(proposal, dry_run)
        outcomes.append(outcome)

    return {
        "status": "success",
        "processed": len(outcomes),
        "outcomes": outcomes
    }


if __name__ == "__main__":

    result = run_personalization(dry_run=True)

    print("Personalization engine results:\n")
    print(result)
