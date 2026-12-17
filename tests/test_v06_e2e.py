from types import SimpleNamespace
from google.genai import types

from agent.brain import BradyBrain
from memory.repositories import ProjectRepository, TaskRepository


class FakeResponse:
    def __init__(self, text: str):
        self.text = text
        self.function_calls = []
        self.candidates = [
            SimpleNamespace(
                content=types.Content(role="model", parts=[types.Part.from_text(text=text)])
            )
        ]


class FakeSessionLLM:
    def __init__(self, replies):
        self._replies = list(replies)
        self.seen_system_instructions = []

    def generate(self, contents, system_instruction="", tools=None, model=None):
        self.seen_system_instructions.append(system_instruction)
        return FakeResponse(self._replies.pop(0))


def test_cross_session_recall_and_startup_briefing():
    # Session 1: User works on Brady project and ends session
    ProjectRepository.upsert_project("Brady", current_progress="Completed v0.6 context engine")
    TaskRepository.create_task("Begin v0.7 safety engine")

    brain1 = BradyBrain(llm_client=FakeSessionLLM([
        "Great progress on Brady today!",
        "User worked on completing the Brady v0.6 context engine.",
    ]))
    brain1.chat("I finished the v0.6 context engine for Brady.")
    summary = brain1.end_session(use_llm=True)
    assert "v0.6 context engine" in summary

    # Session 2: Brand new BradyBrain instance (simulates restarting next day)
    llm2 = FakeSessionLLM(["Yesterday you worked on the Brady v0.6 context engine."])
    brain2 = BradyBrain(llm_client=llm2)

    briefing = brain2.get_startup_briefing()
    assert "Brady" in briefing
    assert "Begin v0.7 safety engine" in briefing

    turn = brain2.chat("What was I working on yesterday?")
    assert "v0.6 context engine" in turn.reply
    assert "User worked on completing the Brady v0.6 context engine." in llm2.seen_system_instructions[0]