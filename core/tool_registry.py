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
        self._gemini_cache: list[types.Tool] | None = None
        self._decl_cache: dict[str, types.FunctionDeclaration] = {}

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
        self._gemini_cache = None
        self._decl_cache.pop(name, None)

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def _build_declaration(self, spec: ToolSpec) -> types.FunctionDeclaration:
        cached = self._decl_cache.get(spec.name)
        if cached is not None:
            return cached
        schema = spec.args_schema.model_json_schema()
        kwargs: dict[str, Any] = {
            "name": spec.name,
            "description": spec.description,
        }
        if schema.get("properties"):
            kwargs["parameters_json_schema"] = schema
        decl = types.FunctionDeclaration(**kwargs)
        self._decl_cache[spec.name] = decl
        return decl

    def to_gemini_tools(self, subset_names: set[str] | None = None) -> list[types.Tool]:
        """Convert registered tools (optionally filtered by name set) into cached Gemini declarations."""
        if subset_names is None:
            if self._gemini_cache is None:
                decls = [self._build_declaration(spec) for spec in self._tools.values()]
                self._gemini_cache = [types.Tool(function_declarations=decls)] if decls else []
            return list(self._gemini_cache)
        decls = [self._build_declaration(spec) for name, spec in self._tools.items() if name in subset_names]
        return [types.Tool(function_declarations=decls)] if decls else []
