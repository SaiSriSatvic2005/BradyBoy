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



# ==========================================
# 6. TESTING
# ==========================================




if __name__ == "__main__":

    # TEST 1: Save new memory
    first = process_memory_proposal(
        category="preference",
        content="I enjoy practical Python exercises",
        source="testing",
        classification="new",
        sensitivity="non_sensitive",
        memory_key="brady_policy_test"
    )

    print("\nTEST 1 - New memory:")
    print(first)

    # Extract the generated memory ID
    memory_id = first["result"]["memory_id"]

    # TEST 2: Ambiguous update
    second = process_memory_proposal(
        category="preference",
        content="I might prefer Java",
        source="testing",
        classification="update",
        sensitivity="non_sensitive",
        explicit_request=False
    )

    print("\nTEST 2 - Ambiguous update:")
    print(second)

    # TEST 3: Explicit update
    third = process_memory_proposal(
        category="preference",
        content="I prefer Java",
        source="testing",
        classification="update",
        sensitivity="non_sensitive",
        explicit_request=True,
        existing_memory_id=memory_id
    )

    print("\nTEST 3 - Explicit update:")
    print(third)

    # TEST 4: Verify updated memory
    print("\nTEST 4 - Verify database:")
    print(retrieve_memory(category="preference", keyword="I prefer Java"))

    # Cleanup
    print("\nTEST CLEANUP:")
    print(delete_memory(memory_id))
