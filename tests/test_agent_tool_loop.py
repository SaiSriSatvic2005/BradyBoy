from types import SimpleNamespace
from google.genai import types

from core.agent import AgentEngine
from core.tool_executor import ToolExecutor
from core.tool_registry import ToolArgs, ToolRegistry
from memory.memory_manager import retrieve_memory, save_memory


class SearchMemoryArgs(ToolArgs):
    keyword: str = ""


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


class FakeGeminiClient:
    """Scripted stand-in for Gemini so tests run offline in milliseconds."""

    def __init__(self, scripted_responses):
        self._responses = list(scripted_responses)
        self.calls = []

    def generate(self, contents, system_instruction="", tools=None, model=None):
        self.calls.append({
            "contents": contents,
            "system_instruction": system_instruction,
            "tools": tools,
        })
        return self._responses.pop(0)


def test_agent_remembers_own_replies_across_turns():
    fake_llm = FakeGeminiClient([
        FakeResponse(text="Your active project is Brady."),
        FakeResponse(text="As I said, your project is Brady."),
    ])
    registry = ToolRegistry()
    engine = AgentEngine(fake_llm, registry, ToolExecutor(registry))

    t1 = engine.run_turn("What is my project?")
    assert t1.reply == "Your active project is Brady."

    t2 = engine.run_turn("What did you just say?")
    assert t2.hit_limit is False

    # Turn 2 must see Turn 1's user message AND Brady's model reply!
    turn2_roles = [msg.role for msg in fake_llm.calls[1]["contents"]]
    assert turn2_roles == ["user", "model", "user"]


def test_agent_executes_memory_tool_with_args_and_returns_final_reply():
    save_memory("preference", "User prefers Python for Brady.", "user_explicit")

    registry = ToolRegistry()
    registry.register(
        name="search_memories",
        description="Search Brady's stored memories.",
        handler=lambda keyword="": retrieve_memory(keyword=keyword),
        args_schema=SearchMemoryArgs,
    )

    fake_llm = FakeGeminiClient([
        FakeResponse(function_calls=[FakeCall("search_memories", {"keyword": "Python"})]),
        FakeResponse(text="You prefer Python for Brady."),
    ])

    engine = AgentEngine(fake_llm, registry, ToolExecutor(registry))
    result = engine.run_turn("What language do I prefer?")

    assert result.tool_rounds == 1
    assert result.hit_limit is False
    assert result.tool_events[0]["tool"] == "search_memories"
    assert result.tool_events[0]["result"]["success"] is True
    assert "User prefers Python for Brady." in str(result.tool_events[0]["result"]["result"])
    assert result.reply == "You prefer Python for Brady."


def test_agent_stops_cleanly_when_max_tool_rounds_exceeded():
    registry = ToolRegistry()
    registry.register("ping", "Ping tool.", lambda: "pong")

    # Gemini tries to loop forever
    infinite_calls = [
        FakeResponse(function_calls=[FakeCall("ping", {})]),
        FakeResponse(function_calls=[FakeCall("ping", {})]),
        FakeResponse(function_calls=[FakeCall("ping", {})]),
    ]
    fake_llm = FakeGeminiClient(infinite_calls)
    engine = AgentEngine(fake_llm, registry, ToolExecutor(registry), max_rounds=2)

    result = engine.run_turn("Keep pinging forever")
    assert result.hit_limit is True
    assert result.tool_rounds == 2