
# ==========================================
# BRADY MEMORY POLICY ENGINE
# ==========================================

VALID_CLASSIFICATIONS = {
    "new",
    "duplicate",
    "update",
    "conflict",
    "ignore"
}

VALID_SENSITIVITY_LEVELS = {
    "non_sensitive",
    "sensitive"
}



def decide_memory_action(
    classification,
    sensitivity,
    explicit_request=False,
    ambiguous=False
):
    # 1. Validate classification
    if classification not in VALID_CLASSIFICATIONS:
        return {
            "action": "REJECT",
            "reason": "Invalid memory classification."
        }

    # 2. Validate sensitivity
    if sensitivity not in VALID_SENSITIVITY_LEVELS:
        return {
            "action": "REJECT",
            "reason": "Invalid sensitivity level."
        }

    # 3. Ignore irrelevant information
    if classification == "ignore":
        return {
            "action": "IGNORE",
            "reason": "Information is not worth remembering."
        }

    # 4. Duplicate detection
    if classification == "duplicate":
        return {
            "action": "DUPLICATE",
            "reason": "This information is already stored."
        }

    # 5. Conflicts require review
    if classification == "conflict":
        return {
            "action": "REVIEW_CONFLICT",
            "reason": "Potentially contradictory information found."
        }

    # 6. Sensitive information always requires permission
    if sensitivity == "sensitive":
        return {
            "action": "ASK_PERMISSION",
            "reason": "Sensitive information requires permission."
        }

    # 7. Ambiguous information requires confirmation
    if ambiguous:
        return {
            "action": "ASK_PERMISSION",
            "reason": "The information is ambiguous."
        }

    # 8. Existing memory update
    if classification == "update":

        if explicit_request:
            return {
                "action": "UPDATE",
                "reason": "User explicitly requested this update."
            }

        return {
            "action": "ASK_PERMISSION",
            "reason": "Confirm before changing an existing memory."
        }

    # 9. New memory
    if classification == "new":
        return {
            "action": "AUTO_SAVE",
            "reason": "New, clear, non-sensitive information."
        }

    return {
        "action": "REJECT",
        "reason": "No matching policy rule."
    }



if __name__ == "__main__":

    tests = [
        ("Clear preference", "new", "non_sensitive", False, False),
        ("Sensitive information", "new", "sensitive", False, False),
        ("Ambiguous information", "new", "non_sensitive", False, True),
        ("Duplicate", "duplicate", "non_sensitive", False, False),
        ("Conflict", "conflict", "non_sensitive", False, False),
        ("Temporary information", "ignore", "non_sensitive", False, False),
        ("Explicit update", "update", "non_sensitive", True, False),
        ("Unclear update", "update", "non_sensitive", False, False)
    ]

    for name, classification, sensitivity, explicit, ambiguous in tests:

        result = decide_memory_action(
            classification=classification,
            sensitivity=sensitivity,
            explicit_request=explicit,
            ambiguous=ambiguous
        )

        print(f"\n{name}: {result}")
