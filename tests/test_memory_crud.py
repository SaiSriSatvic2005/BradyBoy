from memory.memory_manager import (
    delete_memory,
    process_memory_proposal,
    retrieve_memory,
    save_memory,
    update_memory,
)


def test_save_retrieve_update_delete_lifecycle():
    """Verify full CRUD lifecycle on a memory record."""
    # Create
    saved = save_memory(
        category="preference",
        content="Prefer dark mode in VS Code.",
        source="user_explicit",
        confidence=0.95,
    )
    assert saved["success"] is True
    assert saved["duplicate"] is False
    memory_id = saved["memory_id"]

    # Read
    rows = retrieve_memory(category="preference", keyword="VS Code")
    assert len(rows) == 1
    assert rows[0]["content"] == "Prefer dark mode in VS Code."

    # Update
    updated = update_memory(memory_id, "Prefer high-contrast dark mode in VS Code.")
    assert updated["success"] is True

    rows_after = retrieve_memory(category="preference", keyword="high-contrast")
    assert len(rows_after) == 1

    # Delete
    deleted = delete_memory(memory_id)
    assert deleted["success"] is True
    assert retrieve_memory(category="preference", keyword="VS Code") == []


def test_validation_rejects_bad_inputs_and_bool_confidence():
    """Invalid categories, empty text, and boolean confidence must be rejected."""
    bad_category = save_memory("random_category", "Some content", "test")
    assert bad_category["success"] is False

    empty_content = save_memory("preference", "   ", "test")
    assert empty_content["success"] is False

    # Python gotcha: isinstance(True, int) is True, so bools must be explicitly blocked
    bool_confidence = save_memory("preference", "Valid text", "test", confidence=True)
    assert bool_confidence["success"] is False

    out_of_range = save_memory("preference", "Valid text", "test", confidence=1.5)
    assert out_of_range["success"] is False


def test_duplicate_memory_is_not_inserted_twice():
    """Saving the same preference twice (even with different casing) stores only 1 row."""
    first = save_memory("preference", "Use Python type hints.", "user_explicit")
    second = save_memory("preference", "  use python type hints.  ", "user_explicit")

    assert first["success"] is True
    assert second["success"] is True
    assert second["duplicate"] is True
    assert second["memory_id"] == first["memory_id"]

    rows = retrieve_memory(category="preference", keyword="type hints")
    assert len(rows) == 1


def test_same_memory_key_different_content_triggers_conflict():
    """Same memory_key with different content must warn of conflict instead of overwriting."""
    first = save_memory(
        category="preference",
        content="Preferred IDE is VS Code.",
        source="user_explicit",
        memory_key="preferred_ide",
    )
    assert first["success"] is True

    second = save_memory(
        category="preference",
        content="Preferred IDE is PyCharm.",
        source="inferred",
        memory_key="preferred_ide",
    )
    assert second["success"] is False
    assert second["conflict"] is True
    assert second["existing_content"] == "Preferred IDE is VS Code."

    # Original memory must remain untouched
    rows = retrieve_memory(category="preference", keyword="Preferred IDE")
    assert len(rows) == 1
    assert rows[0]["content"] == "Preferred IDE is VS Code."


def test_policy_blocks_auto_save_for_sensitive_info():
    """Sensitive information must ask permission and never auto-save."""
    outcome = process_memory_proposal(
        category="background",
        content="Home address is 123 Main Street.",
        source="chat",
        classification="new",
        sensitivity="sensitive",
    )
    assert outcome["decision"] == "ASK_PERMISSION"
    assert retrieve_memory(category="background", keyword="123 Main Street") == []

def test_retrieve_memory_escapes_sql_wildcards():
    """Searching for '%' or '_' must match literal characters, not every memory."""
    save_memory("preference", "100% committed to clean tests.", "user_explicit")
    save_memory("preference", "Use snake_case variable names.", "user_explicit")
    save_memory("preference", "Completely unrelated note.", "user_explicit")

    percent_hits = retrieve_memory(keyword="%")
    assert len(percent_hits) == 1
    assert "100%" in percent_hits[0]["content"]

    underscore_hits = retrieve_memory(keyword="_")
    assert len(underscore_hits) == 1
    assert "snake_case" in underscore_hits[0]["content"]