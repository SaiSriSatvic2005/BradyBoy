from dataclasses import dataclass
from typing import Any, Callable

from google.genai import types
from pydantic import BaseModel, ConfigDict

from core.safety import VALID_RISK_TIERS


class ToolArgs(BaseModel):
    """Base schema for all tool arguments; rejects unknown fields from Gemini."""

    model_config = ConfigDict(extra="forbid")


class EmptyArgs(ToolArgs):
    """Default schema for tools that take no arguments."""


@dataclass(frozen=True)
class ToolSpec:
    """Single source of truth describing one Brady tool."""

    name: str
    description: str
    handler: Callable[..., Any]
    args_schema: type[BaseModel] = EmptyArgs
    risk_tier: str = "SAFE_READ"  # SAFE_READ | REVERSIBLE_WRITE | EXTERNAL_OR_OS | SENSITIVE | FORBIDDEN
    checks_paths: bool = False


class ToolRegistry:
    """Stores registered tools and auto-builds Gemini FunctionDeclarations."""

    def __init__(self):
        self._tools: dict[str, ToolSpec] = {}

    def register(
        self,
        name: str,
        description: str,
        handler: Callable[..., Any],
        args_schema: type[BaseModel] = EmptyArgs,
        risk_tier: str = "SAFE_READ",
        checks_paths: bool = False,
    ) -> None:
        if name in self._tools:
            raise ValueError(f"Tool '{name}' is already registered.")
        if risk_tier not in VALID_RISK_TIERS:
            raise ValueError(
                f"Invalid risk_tier '{risk_tier}' for tool '{name}'. "
                f"Expected one of {sorted(VALID_RISK_TIERS)}."
            )

        self._tools[name] = ToolSpec(
            name=name,
            description=description,
            handler=handler,
            args_schema=args_schema,
            risk_tier=risk_tier,
            checks_paths=checks_paths,
        )

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def list_names(self) -> list[str]:
        return list(self._tools.keys())

    def to_gemini_tools(self) -> list[types.Tool]:
        """Convert all registered tools into Gemini declarations."""
        declarations = []
        for spec in self._tools.values():
            schema = spec.args_schema.model_json_schema()
            kwargs: dict[str, Any] = {
                "name": spec.name,
                "description": spec.description,
            }
            if schema.get("properties"):
                kwargs["parameters_json_schema"] = schema

            declarations.append(types.FunctionDeclaration(**kwargs))

        return [types.Tool(function_declarations=declarations)] if declarations else []
