from datetime import date, datetime
from pathlib import Path
import sqlite3
from typing import Any
from pydantic import ValidationError

from core.tool_registry import ToolRegistry


def to_json_safe(value: Any) -> Any:
    """Convert sqlite3.Row, Path, dates, and nested containers into plain JSON-safe data."""
    if isinstance(value, sqlite3.Row):
        return {key: to_json_safe(value[key]) for key in value.keys()}
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(k): to_json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [to_json_safe(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


class ToolExecutor:
    """Validates tool arguments and safely runs registered tools."""

    def __init__(self, registry: ToolRegistry):
        self.registry = registry

    def execute(self, tool_name: str, raw_args: dict[str, Any] | None = None) -> dict[str, Any]:
        spec = self.registry.get(tool_name)
        if spec is None:
            return {
                "success": False,
                "error": f"Unknown or unauthorized tool: '{tool_name}'.",
            }

        args_dict = raw_args or {}

        # 1. Validate arguments with Pydantic before touching real code
        try:
            validated_args = spec.args_schema.model_validate(args_dict, extra="forbid")
        except ValidationError as error:
            return {
                "success": False,
                "error": f"Invalid arguments for '{tool_name}': {error}",
            }

        # 2. Execute and convert the output into JSON-safe primitives for Gemini
        try:
            raw_result = spec.handler(**validated_args.model_dump())
            return {
                "success": True,
                "result": to_json_safe(raw_result),
            }
        except Exception as error:
            return {
                "success": False,
                "error": str(error),
            }