from datetime import date, datetime
from pathlib import Path
import sqlite3
import time
from typing import Any
from pydantic import ValidationError

from core.safety import (
    ApprovalRequiredError,
    AuditLogger,
    SafetyPolicyEngine,
    redact_secrets,
    tool_approval_context,
)
from core.tool_registry import ToolRegistry


SESSION_CACHEABLE_APPROVAL_TOOLS = {"analyze_screen"}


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
    """Validates tool arguments, enforces safety policy, logs audits, and runs tools."""

    def __init__(
        self,
        registry: ToolRegistry,
        safety: SafetyPolicyEngine | None = None,
        audit_logger: AuditLogger | None = None,
    ):
        self.registry = registry
        self.safety = safety or SafetyPolicyEngine()
        self.audit = audit_logger or AuditLogger()
        self._session_approved_tools: set[str] = set()

    def execute(
        self,
        tool_name: str,
        raw_args: dict[str, Any] | None = None,
        approved: bool = False,
    ) -> dict[str, Any]:
        spec = self.registry.get(tool_name)
        if spec is None:
            error_msg = f"Unknown or unauthorized tool: '{tool_name}'."
            self.audit.record(tool_name, "UNKNOWN", "blocked", raw_args, error_msg)
            return {"success": False, "blocked": True, "error": error_msg}

        if raw_args is None:
            args_dict: dict[str, Any] = {}
        elif not isinstance(raw_args, dict):
            error_msg = (
                f"Invalid arguments for '{tool_name}': expected dict, "
                f"got {type(raw_args).__name__}."
            )
            self.audit.record(tool_name, spec.risk_tier, "error", raw_args, error_msg)
            return {"success": False, "error": error_msg}
        else:
            args_dict = raw_args

        # 1. Validate arguments with Pydantic (always forbid hallucinated extras)
        try:
            validated_args = spec.args_schema.model_validate(args_dict, extra="forbid")
            clean_args = validated_args.model_dump()
        except ValidationError as error:
            error_msg = redact_secrets(f"Invalid arguments for '{tool_name}': {error}")
            self.audit.record(tool_name, spec.risk_tier, "error", args_dict, error_msg)
            return {"success": False, "error": error_msg}

        effective_approved = bool(approved) or (tool_name in self._session_approved_tools)

        # 2. Enforce 4-tier safety & secret-access rules
        decision = self.safety.evaluate(
            risk_tier=spec.risk_tier,
            tool_name=tool_name,
            args=clean_args,
            approved=effective_approved,
            checks_paths=spec.checks_paths,
        )

        if decision.action == "BLOCK":
            self.audit.record(tool_name, decision.risk_tier, "blocked", clean_args, decision.reason)
            return {"success": False, "blocked": True, "error": decision.reason}

        if decision.action == "REQUIRE_APPROVAL":
            self.audit.record(
                tool_name, decision.risk_tier, "approval_required", clean_args, decision.reason
            )
            return {
                "success": False,
                "approval_required": True,
                "tool": tool_name,
                "args": to_json_safe(clean_args),
                "reason": decision.reason,
            }

        if approved and tool_name in SESSION_CACHEABLE_APPROVAL_TOOLS:
            self._session_approved_tools.add(tool_name)

        # 3. Execute handler with timing & audit telemetry
        start = time.perf_counter()
        try:
            with tool_approval_context(effective_approved):
                raw_result = spec.handler(**clean_args)
            elapsed_ms = (time.perf_counter() - start) * 1000.0
            safe_result = to_json_safe(raw_result)
            self.audit.record(
                tool_name,
                spec.risk_tier,
                "approved" if effective_approved else "allowed",
                clean_args,
                "ok",
                duration_ms=elapsed_ms,
            )
            return {"success": True, "result": safe_result}
        except ApprovalRequiredError as error:
            reason = redact_secrets(str(error))
            self.audit.record(
                tool_name, "SENSITIVE", "approval_required", clean_args, reason
            )
            return {
                "success": False,
                "approval_required": True,
                "tool": tool_name,
                "args": to_json_safe(clean_args),
                "reason": reason,
            }
        except Exception as error:
            elapsed_ms = (time.perf_counter() - start) * 1000.0
            safe_error = redact_secrets(str(error))
            self.audit.record(
                tool_name, spec.risk_tier, "error", clean_args, safe_error, duration_ms=elapsed_ms
            )
            return {"success": False, "error": safe_error}

    def record_rejection(self, tool_name: str, raw_args: dict[str, Any] | None = None) -> dict[str, Any]:
        """Record an explicit user denial of a Tier-2 tool call and return structured error."""
        spec = self.registry.get(tool_name)
        tier = spec.risk_tier if spec else "UNKNOWN"
        reason = f"User denied permission to run '{tool_name}'."
        self.audit.record(tool_name, tier, "rejected", raw_args or {}, reason)
        return {"success": False, "rejected": True, "error": reason}
