
import sqlite3

from memory.database import get_connection
from memory.memory_policy import decide_memory_action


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

    if not isinstance(category, str) or category.strip().lower() not in VALID_CATEGORIES:
        return {"valid": False, "message": "Invalid memory category."}

    if not isinstance(content, str) or not content.strip():
        return {"valid": False, "message": "Memory content cannot be empty."}

    if not isinstance(source, str) or not source.strip():
        return {"valid": False, "message": "Memory source cannot be empty."}

    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        return {"valid": False, "message": "Confidence must be a number."}

    if not 0.0 <= confidence <= 1.0:
        return {
            "valid": False,
            "message": "Confidence must be between 0.0 and 1.0."
        }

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
# 2. SAVE MEMORY USING EXISTING CURSOR
# ==========================================

def save_memory_with_cursor(
    cursor,
    category,
    content,
    source,
    confidence=1.0,
    memory_key=None
):
    """
    Saves memory using an existing SQLite cursor.

    Does not open a connection.
    Does not commit or rollback.

    The caller controls the transaction.
    """

    validation = validate_memory(
        category, content, source, confidence, memory_key
    )

    if not validation["valid"]:
        return {
            "success": False,
            "message": validation["message"]
        }

    category = category.strip().lower()
    content = content.strip()
    source = source.strip()

    if memory_key is not None:
        memory_key = memory_key.strip().lower()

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

            if existing_content.strip().lower() == content.lower():
                return {
                    "success": True,
                    "duplicate": True,
                    "memory_id": existing_id,
                    "message": "This memory already exists."
                }

            return {
                "success": False,
                "conflict": True,
                "memory_id": existing_id,
                "existing_content": existing_content,
                "new_content": content,
                "message": "A conflicting memory already exists."
            }

    # Check for an exact duplicate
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

    # Insert the new memory (explicit timestamps guarantee non-NULL on ALTER-migrated DBs)
    cursor.execute("""
        INSERT INTO memories (
            category,
            content,
            source,
            confidence,
            memory_key,
            created_at,
            updated_at
        )
        VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
    """, (category, content, source, confidence, memory_key))

    return {
        "success": True,
        "duplicate": False,
        "memory_id": cursor.lastrowid,
        "message": "Memory saved successfully!"
    }


# ==========================================
# 3. NORMAL SAVE MEMORY FUNCTION
# ==========================================

def save_memory(category, content, source, confidence=1.0, memory_key=None):

    connection = get_connection()

    try:
        connection.execute("BEGIN IMMEDIATE")

        result = save_memory_with_cursor(
            connection.cursor(),
            category,
            content,
            source,
            confidence,
            memory_key
        )

        if result["success"]:
            connection.commit()
        else:
            connection.rollback()

        return result

    except sqlite3.Error as error:
        connection.rollback()

        return {
            "success": False,
            "message": str(error)
        }

    finally:
        connection.close()


# ==========================================
# 4. RETRIEVE MEMORY
# ==========================================

def retrieve_memory(category=None, keyword=None):

    connection = get_connection()

    try:
        cursor = connection.cursor()

        query = """
            SELECT id, category, content, status
            FROM memories
            WHERE status = 'active'
            AND content IS NOT NULL
        """

        parameters = []

        if category:
            query += " AND category = ?"
            parameters.append(category.strip().lower())

        if keyword:
            escaped_keyword = (
                keyword.replace("\\", "\\\\")
                .replace("%", "\\%")
                .replace("_", "\\_")
            )
            query += " AND content LIKE ? ESCAPE '\\'"
            parameters.append(f"%{escaped_keyword}%")

        cursor.execute(query, parameters)

        return cursor.fetchall()

    finally:
        connection.close()


# ==========================================
# 5. UPDATE MEMORY
# ==========================================

def update_memory(memory_id, new_content):

    if not isinstance(new_content, str) or not new_content.strip():
        return {
            "success": False,
            "message": "New memory content cannot be empty."
        }

    connection = get_connection()

    try:
        cursor = connection.cursor()

        cursor.execute("""
            UPDATE memories
            SET content = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            AND status = 'active'
        """, (new_content.strip(), memory_id))

        if cursor.rowcount == 0:
            connection.rollback()

            return {
                "success": False,
                "message": "Active memory not found."
            }

        connection.commit()

        return {
            "success": True,
            "message": "Memory updated successfully!"
        }

    except sqlite3.Error as error:
        connection.rollback()

        return {
            "success": False,
            "message": str(error)
        }

    finally:
        connection.close()


# ==========================================
# 6. DELETE MEMORY
# ==========================================

def delete_memory(memory_id):

    connection = get_connection()

    try:
        cursor = connection.cursor()

        cursor.execute("""
            DELETE FROM memories
            WHERE id = ?
        """, (memory_id,))

        if cursor.rowcount == 0:
            connection.rollback()

            return {
                "success": False,
                "message": "Memory not found."
            }

        connection.commit()

        return {
            "success": True,
            "message": "Memory deleted successfully!"
        }

    except sqlite3.Error as error:
        connection.rollback()

        return {
            "success": False,
            "message": str(error)
        }

    finally:
        connection.close()


# ==========================================
# 7. PROCESS MEMORY PROPOSAL
# ==========================================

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

    decision = decide_memory_action(
        classification=classification,
        sensitivity=sensitivity,
        explicit_request=explicit_request,
        ambiguous=ambiguous
    )

    action = decision["action"]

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

    return {
        "decision": action,
        "message": decision["reason"]
    }


# ==========================================
# 8. CONFIRM MEMORY UPDATE
# ==========================================

def confirm_memory_update(memory_id, new_content, confirmation):
    """
    Updates a memory only after explicit confirmation.
    """

    if not isinstance(confirmation, str):
        return {
            "success": False,
            "message": "Invalid confirmation response."
        }

    confirmation = confirmation.strip().lower()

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

    return update_memory(memory_id, new_content)
