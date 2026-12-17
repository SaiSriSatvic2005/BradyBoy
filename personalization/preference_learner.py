
from personalization.pattern_detector import detect_patterns


def generate_preference_proposals(min_occurrences=3):
    """
    Converts repeated interaction patterns into
    proposed user preferences.
    """

    result = detect_patterns(min_occurrences)

    if result["status"] != "success":
        return result

    proposals = []

    for pattern in result["patterns"]:

        if not pattern["is_candidate"]:
            continue

        event_type = pattern["event_type"]
        context_key = pattern["context_key"]

        # Convert known interaction patterns into readable preferences
        if (
            event_type == "requested_commit_message"
            and context_key == "successful_development_milestone"
        ):
            preference = (
                "The user may appreciate a Git commit message "
                "suggestion after a successful development milestone."
            )

        else:
            preference = (
                f"The user repeatedly performs '{event_type}' "
                f"in the context '{context_key}'."
            )

        proposals.append({
            "preference": preference,
            "event_type": event_type,
            "context_key": context_key,
            "occurrences": pattern["occurrences"],
            "status": "proposed"
        })

    return {
        "status": "success",
        "proposals": proposals
    }


if __name__ == "__main__":

    result = generate_preference_proposals()

    print("Preference proposals:\n")

    if result["status"] == "success" and result["proposals"]:
        for proposal in result["proposals"]:
            print(proposal)

    elif result["status"] == "success":
        print("No preference proposals yet.")

    else:
        print(result["message"])
