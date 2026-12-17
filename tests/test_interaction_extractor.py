import json

from intelligence.interaction_extractor import InteractionExtractor
from memory.repositories import ProjectRepository, TaskRepository
from personalization.interaction_logger import get_recent_interactions, log_interaction
from personalization.pending_preference_manager import resolve_pending_preference
from personalization.personalization_engine import run_personalization


class FakeExtractorLLM:
    def __init__(self, json_payload: str):
        self.json_payload = json_payload

    def generate_json(self, prompt, response_schema, system_instruction="", model=None):
        return self.json_payload


def test_extractor_records_genuine_progress_task_and_event():
    payload = json.dumps({
        "intent_type": "genuine",
        "event_type": "requested_commit_message",
        "context_key": "successful_development_milestone",
        "project_name": "Brady",
        "project_update": "Finished context builder",
        "task_title": "Add FTS5 search",
    })
    extractor = InteractionExtractor(FakeExtractorLLM(payload))
    outcome = extractor.extract_and_record(
        "I finished context builder for Brady, add task Add FTS5 search and give me a commit msg."
    )

    assert outcome["recorded"] is True
    assert len(get_recent_interactions()) == 1
    assert ProjectRepository.list_projects()[0]["current_progress"] == "Finished context builder"
    assert TaskRepository.list_tasks("pending")[0]["title"] == "Add FTS5 search"


def test_extractor_blocks_hypothetical_and_roleplay_messages():
    payload = json.dumps({
        "intent_type": "hypothetical",
        "event_type": "requested_commit_message",
        "context_key": "successful_development_milestone",
        "project_name": "FakeProject",
        "project_update": "Should never be saved",
        "task_title": "Should never be created",
    })
    extractor = InteractionExtractor(FakeExtractorLLM(payload))
    outcome = extractor.extract_and_record(
        "What if I hypothetically finished FakeProject and asked for a commit message?"
    )

    assert outcome["recorded"] is False
    assert get_recent_interactions() == []
    assert ProjectRepository.list_projects() == []
    assert TaskRepository.list_tasks("pending") == []


def test_extractor_survives_malformed_llm_json():
    extractor = InteractionExtractor(FakeExtractorLLM("NOT VALID JSON AT ALL"))
    outcome = extractor.extract_and_record("Hello Brady")
    assert outcome["recorded"] is False


def test_rejected_preference_does_not_nag_user_again():
    """ISSUE-10: Rejecting a preference proposal must suppress immediate re-proposals."""
    for _ in range(3):
        log_interaction("requested_commit_message", "successful_development_milestone")

    first_run = run_personalization(dry_run=False)
    pending_id = first_run["outcomes"][0]["pending_result"]["pending_id"]

    # User rejects it
    assert resolve_pending_preference(pending_id, "no")["status"] == "rejected"

    # Running personalization again must NOT create a new pending proposal
    second_run = run_personalization(dry_run=False)
    assert second_run["outcomes"][0]["pending_result"]["status"] == "recently_rejected"