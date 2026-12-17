from types import SimpleNamespace
from google.genai import types

from agent.brain import BradyBrain
from memory.memory_manager import retrieve_memory, save_memory


class FakeCall:
    def __init__(self, name: str, args: dict):
        self.name = name
        self.args = args


class FakeResponse:
    def __init__(self, text: str | None = None, function_calls=None):
        self.text = text
        self.function_calls = function_calls or []
        parts = [types.Part.from_text(text=text)] if text else []
        self.candidates = [
            SimpleNamespace(content=types.Content(role="model", parts=parts))
        ]


class FakeBrainLLM:
    def __init__(self, responses):
        self._responses = list(responses)
        self.seen_system_instructions = []

    def generate(self, contents, system_instruction="", tools=None, model=None):
        self.seen_system_instructions.append(system_instruction)
        return self._responses.pop(0)


def test_brain_injects_saved_memories_into_prompt():
    save_memory("background", "Building Brady personal AI assistant.", "user_explicit")
    fake_llm = FakeBrainLLM([FakeResponse(text="You are building Brady!")])

    brain = BradyBrain(llm_client=fake_llm)
    turn = brain.chat("What am I building?")

    assert turn.reply == "You are building Brady!"
    assert "Building Brady personal AI assistant." in fake_llm.seen_system_instructions[0]


def test_brain_save_tool_respects_sensitivity_policy():
    fake_llm = FakeBrainLLM([
        FakeResponse(function_calls=[
            FakeCall("save_user_memory", {
                "category": "preference",
                "content": "Likes short bullet answers.",
                "sensitivity": "non_sensitive",
            }),
            FakeCall("save_user_memory", {
                "category": "background",
                "content": "Bank PIN is 9999.",
                "sensitivity": "sensitive",
            }),
        ]),
        FakeResponse(text="Saved your style preference, and held the sensitive item."),
    ])

    brain = BradyBrain(llm_client=fake_llm)
    turn = brain.chat("Remember I like bullets and my PIN is 9999.")

    assert turn.tool_rounds == 1
    assert len(retrieve_memory(keyword="short bullet")) == 1
    assert retrieve_memory(keyword="9999") == []