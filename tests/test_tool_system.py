from pydantic import Field

from core.tool_executor import ToolExecutor
from core.tool_registry import ToolArgs, ToolRegistry


class EchoArgs(ToolArgs):
    message: str = Field(..., description="Text to repeat")
    repeat: int = Field(default=1, ge=1, le=5, description="How many times")


def echo_tool(message: str, repeat: int = 1) -> str:
    return " ".join([message] * repeat)


def test_registry_generates_gemini_schema_and_executes_with_args():
    registry = ToolRegistry()
    registry.register(
        name="echo",
        description="Repeats a message.",
        handler=echo_tool,
        args_schema=EchoArgs,
    )

    gemini_tools = registry.to_gemini_tools()
    assert len(gemini_tools) == 1
    decl = gemini_tools[0].function_declarations[0]
    assert decl.name == "echo"
    assert "message" in decl.parameters_json_schema["properties"]

    executor = ToolExecutor(registry)
    outcome = executor.execute("echo", {"message": "hi", "repeat": 3})
    assert outcome == {"success": True, "result": "hi hi hi"}


def test_executor_blocks_unknown_tools_and_bad_arguments():
    registry = ToolRegistry()
    registry.register("echo", "Repeats a message.", echo_tool, args_schema=EchoArgs)
    executor = ToolExecutor(registry)

    unknown = executor.execute("delete_everything", {})
    assert unknown["success"] is False

    bad_type = executor.execute("echo", {"message": "hi", "repeat": "banana"})
    assert bad_type["success"] is False
    assert "Invalid arguments" in bad_type["error"]

    out_of_bounds = executor.execute("echo", {"message": "hi", "repeat": 99})
    assert out_of_bounds["success"] is False

def test_executor_rejects_extra_hallucinated_args():
    registry = ToolRegistry()
    registry.register("echo", "Repeats a message.", echo_tool, args_schema=EchoArgs)
    executor = ToolExecutor(registry)

    hallucinated = executor.execute("echo", {"message": "hi", "delete_all": True})
    assert hallucinated["success"] is False


def test_executor_serializes_sqlite_rows_safely_for_gemini():
    from google.genai import types
    from memory.memory_manager import retrieve_memory, save_memory

    save_memory("preference", "Test row serialization.", "user_explicit")

    registry = ToolRegistry()
    registry.register("get_memories", "Fetch memories.", lambda: retrieve_memory())
    executor = ToolExecutor(registry)

    outcome = executor.execute("get_memories", {})
    assert outcome["success"] is True

    # Must serialize to JSON for Gemini without PydanticSerializationError!
    part = types.Part.from_function_response(name="get_memories", response=outcome)
    json_payload = part.model_dump_json()
    assert "Test row serialization." in json_payload