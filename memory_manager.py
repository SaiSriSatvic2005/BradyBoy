from memory_policy import decide_memory_action
import sqlite3

DB_NAME = "brady_memory.db"

VALID_CATEGORIES = {
    "preference",
    "background",
    "skill",
    "long_term_goal",
    "interest"
}


# ==========================================
# 1. MEMORY VALIDATION
# ==========================================

def validate_memory(category, content, source, confidence, memory_key=None):

    # Validate category
    if not isinstance(category, str) or category.strip().lower() not in VALID_CATEGORIES:
        return {
            "valid": False,
            "message": "Invalid memory category."
        }

    # Validate content
    if not isinstance(content, str) or not content.strip():
        return {
            "valid": False,
            "message": "Memory content cannot be empty."
        }

    # Validate source
    if not isinstance(source, str) or not source.strip():
        return {
            "valid": False,
            "message": "Memory source cannot be empty."
        }

    # Validate confidence
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        return {
            "valid": False,
            "message": "Confidence must be a number."
        }

    if not 0.0 <= confidence <= 1.0:
        return {
            "valid": False,
            "message": "Confidence must be between 0.0 and 1.0."
        }

    # Validate memory key
    if memory_key is not None:
        if not isinstance(memory_key, str) or not memory_key.strip():
            return {
                "valid": False,
                "message": "Memory key must be a non-empty string."
            }

    return {
        "valid": True,
        "message": "Memory validation successful."
    }


# ==========================================
# 2. SAVE MEMORY
# ==========================================

def save_memory(category, content, source, confidence=1.0, memory_key=None):

    # Validate incoming information
    validation = validate_memory(
        category, content, source, confidence, memory_key
    )

    if not validation["valid"]:
        return {
            "success": False,
            "message": validation["message"]
        }

    # Normalize input
    category = category.strip().lower()
    content = content.strip()
    source = source.strip()

    if memory_key is not None:
        memory_key = memory_key.strip().lower()

    connection = sqlite3.connect(DB_NAME)
    cursor = connection.cursor()

    try:
        # Check for an existing memory with the same key
        if memory_key is not None:

            cursor.execute("""
                SELECT id, content
                FROM memories
                WHERE category = ?
                AND memory_key = ?
                AND status = 'active'
            """, (category, memory_key))

            existing = cursor.fetchone()

            if existing:
                existing_id, existing_content = existing

                # Same key and same content = duplicate
                if existing_content.strip().lower() == content.lower():
                    return {
                        "success": True,
                        "duplicate": True,
                        "memory_id": existing_id,
                        "message": "This memory already exists."
                    }

                # Same key but different content = conflict
                return {
                    "success": False,
                    "conflict": True,
                    "memory_id": existing_id,
                    "existing_content": existing_content,
                    "new_content": content,
                    "message": "A conflicting memory already exists."
                }

        # Check for an exact duplicate without relying on memory key
        cursor.execute("""
            SELECT id
            FROM memories
            WHERE category = ?
            AND LOWER(TRIM(content)) = LOWER(TRIM(?))
            AND status = 'active'
        """, (category, content))

        existing_memory = cursor.fetchone()

        if existing_memory:
            return {
                "success": True,
                "duplicate": True,
                "memory_id": existing_memory[0],
                "message": "This memory already exists."
            }

        # Insert new memory
        cursor.execute("""
            INSERT INTO memories (
                category,
                content,
                source,
                confidence,
                memory_key
            )
            VALUES (?, ?, ?, ?, ?)
        """, (category, content, source, confidence, memory_key))

        connection.commit()

        memory_id = cursor.lastrowid

        return {
            "success": True,
            "duplicate": False,
            "memory_id": memory_id,
            "message": "Memory saved successfully!"
        }

    finally:
        connection.close()


# ==========================================
# 3. RETRIEVE MEMORY
# ==========================================

def retrieve_memory(category=None, keyword=None):

    connection = sqlite3.connect(DB_NAME)
    cursor = connection.cursor()

    try:
        query = """
            SELECT id, category, content, status
            FROM memories
            WHERE status = 'active'
        """

        parameters = []

        if category:
            query += " AND category = ?"
            parameters.append(category.strip().lower())

        if keyword:
            query += " AND content LIKE ?"
            parameters.append(f"%{keyword}%")

        cursor.execute(query, parameters)

        return cursor.fetchall()

    finally:
        connection.close()


# ==========================================
# 4. UPDATE MEMORY
# ==========================================

def update_memory(memory_id, new_content):

    if not isinstance(new_content, str) or not new_content.strip():
        return {
            "success": False,
            "message": "New memory content cannot be empty."
        }

    connection = sqlite3.connect(DB_NAME)
    cursor = connection.cursor()

    try:
        cursor.execute("""
            UPDATE memories
            SET content = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            AND status = 'active'
        """, (new_content.strip(), memory_id))

        connection.commit()

        if cursor.rowcount == 0:
            return {
                "success": False,
                "message": "Active memory not found."
            }

        return {
            "success": True,
            "message": "Memory updated successfully!"
        }

    finally:
        connection.close()


# ==========================================
# 5. DELETE MEMORY
# ==========================================

def delete_memory(memory_id):

    connection = sqlite3.connect(DB_NAME)
    cursor = connection.cursor()

    try:
        cursor.execute("""
            DELETE FROM memories
            WHERE id = ?
        """, (memory_id,))

        connection.commit()

        if cursor.rowcount == 0:
            return {
                "success": False,
                "message": "Memory not found."
            }

        return {
            "success": True,
            "message": "Memory deleted successfully!"
        }

    finally:
        connection.close()


def process_memory_proposal(
    category,
    content,
    source,
    classification,
    sensitivity,
    confidence=1.0,
    memory_key=None,
    explicit_request=False,
    ambiguous=False,
    existing_memory_id=None
):
    # Ask the policy engine what action is allowed
    decision = decide_memory_action(
        classification=classification,
        sensitivity=sensitivity,
        explicit_request=explicit_request,
        ambiguous=ambiguous
    )

    action = decision["action"]

    # Automatically save approved new memories
    if action == "AUTO_SAVE":
        result = save_memory(
            category=category,
            content=content,
            source=source,
            confidence=confidence,
            memory_key=memory_key
        )

        return {
            "decision": action,
            "result": result
        }

    # Update only when the user explicitly requested it
    if action == "UPDATE":

        if existing_memory_id is None:
            return {
                "decision": "REJECT",
                "message": "Existing memory ID is required."
            }

        result = update_memory(
            existing_memory_id,
            content
        )

        return {
            "decision": action,
            "result": result
        }

    # For all other decisions, do not modify the database
    return {
        "decision": action,
        "message": decision["reason"]
    }


def confirm_memory_update(
    memory_id,
    new_content,
    confirmation
):
    """
    Update a memory only after explicit user confirmation.
    """

    # Normalize the response
    if not isinstance(confirmation, str):
        return {
            "success": False,
            "message": "Invalid confirmation response."
        }

    confirmation = confirmation.strip().lower()

    # Accepted responses
    affirmative = {"yes", "y", "confirm", "yes please"}
    negative = {"no", "n", "cancel", "no thanks"}

    if confirmation in negative:
        return {
            "success": False,
            "cancelled": True,
            "message": "Memory update cancelled. Existing memory preserved."
        }

    if confirmation not in affirmative:
        return {
            "success": False,
            "pending": True,
            "message": "Please answer yes or no."
        }

    # Update only after confirmation
    return update_memory(memory_id, new_content)


# ==========================================
# 6. TESTING
# ==========================================





if __name__ == "__main__":

    # Create a temporary memory
    saved = save_memory(
        category="preference",
        content="My favourite language is Java",
        source="testing",
        memory_key="confirmation_test"
    )

    print("Initial memory:", saved)

    memory_id = saved["memory_id"]

    # Test 1: User declines
    declined = confirm_memory_update(
        memory_id,
        "My favourite language is Python",
        "no"
    )

    print("\nTest 1 - Declined:")
    print(declined)

    # Test 2: Invalid confirmation
    invalid = confirm_memory_update(
        memory_id,
        "My favourite language is Python",
        "maybe"
    )

    print("\nTest 2 - Invalid response:")
    print(invalid)

    # Test 3: User confirms
    approved = confirm_memory_update(
        memory_id,
        "My favourite language is Python",
        "yes"
    )

    print("\nTest 3 - Approved:")
    print(approved)

    # Verify database
    print("\nFinal memory:")
    print(retrieve_memory(category="preference", keyword="favourite language"))

    # Cleanup
    print("\nCleanup:")
    print(delete_memory(memory_id))
