
# Personalization learning thresholds
ASK_THRESHOLD = 3
AUTO_LEARN_THRESHOLD = 5


# Only patterns explicitly approved for automatic learning
AUTO_LEARN_PATTERNS = {
    (
        "requested_commit_message",
        "successful_development_milestone"
    )
}


def decide_personalization_action(
    event_type,
    context_key,
    occurrences,
    sensitive=False
):
    """
    Decides whether Brady should automatically learn,
    ask the user, or ignore an interaction pattern.
    """

    if isinstance(occurrences, bool) or not isinstance(occurrences, int) or occurrences < 0:
        return {
            "action": "REJECT",
            "reason": "Invalid occurrence count."
        }

    if sensitive:
        return {
            "action": "ASK_PERMISSION",
            "reason": "Sensitive patterns require permission."
        }

    pattern = (event_type, context_key)

    if occurrences < ASK_THRESHOLD:
        return {
            "action": "IGNORE",
            "reason": "Insufficient repeated behaviour."
        }

    if pattern not in AUTO_LEARN_PATTERNS:
        return {
            "action": "ASK_PERMISSION",
            "reason": "This pattern is not approved for automatic learning."
        }

    if occurrences < AUTO_LEARN_THRESHOLD:
        return {
            "action": "ASK_PERMISSION",
            "reason": "Pattern is repeated but needs confirmation."
        }

    return {
        "action": "AUTO_LEARN",
        "reason": "Repeated, recognised, low-risk pattern."
    }


if __name__ == "__main__":

    test_cases = [
        ("requested_commit_message",
         "successful_development_milestone", 1, False),

        ("requested_commit_message",
         "successful_development_milestone", 3, False),

        ("requested_commit_message",
         "successful_development_milestone", 5, False),

        ("unknown_event",
         "unknown_context", 5, False),

        ("requested_commit_message",
         "successful_development_milestone", 5, True)
    ]

    for event, context, count, sensitive in test_cases:

        result = decide_personalization_action(
            event,
            context,
            count,
            sensitive
        )

        print(
            f"\nPattern: {event} | {context}"
            f"\nOccurrences: {count}"
            f"\nDecision: {result}"
        )
