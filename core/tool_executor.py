from datetime import date, datetime
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any
from pydantic import ValidationError

from core.safety import (
    ApprovalRequiredError,
    AuditLogger,
    SafetyPolicyEngine,
    redact_secrets,
    redact_value,
    tool_approval_context,
)
from core.tool_registry import ToolRegistry


SESSION_CACHEABLE_APPROVAL_TOOLS = {"analyze_screen"}
DEFAULT_APPROVAL_GRANT_TTL_SECONDS = 15 * 60
MAX_TOOL_RESULT_CHARS = 16000
PHYSICAL_GUI_ACTION_TOOLS = frozenset({
    "gui_click", "gui_type", "gui_hotkey", "gui_scroll", "gui_drag",
    "visual_click", "ui_click", "ui_type", "navigate_menu_path",
    "replace_focused_editor", "select_file_in_dialog",
    "paint_live_draw", "paint_live_sketch_image",
})


def to_json_safe(value: Any, _seen: set[int] | None = None, _max_str: int = MAX_TOOL_RESULT_CHARS) -> Any:
    """Convert sqlite3.Row, Path, dates, and nested containers into bounded JSON-safe data with cycle guard."""
    if isinstance(value, (str, int, float, bool)) or value is None:
        if isinstance(value, str) and len(value) > _max_str:
            return value[: _max_str - 32] + " ...[TRUNCATED]"
        return value
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)

    seen = set() if _seen is None else _seen
    obj_id = id(value)
    if obj_id in seen:
        return "[CIRCULAR_REF]"
    seen.add(obj_id)
    try:
        if isinstance(value, sqlite3.Row):
            return {key: to_json_safe(value[key], seen, _max_str) for key in value.keys()}
        if isinstance(value, dict):
            return {str(k): to_json_safe(v, seen, _max_str) for k, v in value.items()}
        if isinstance(value, (list, tuple, set)):
            return [to_json_safe(item, seen, _max_str) for item in value]
    finally:
        seen.discard(obj_id)
    text = str(value)
    return text[: _max_str - 32] + " ...[TRUNCATED]" if len(text) > _max_str else text


_TOOL_ARG_ALIASES: dict[str, dict[str, str]] = {
    "visual_click": {
        "query": "target_description",
        "target_element": "target_description",
        "target": "target_description",
        "element": "target_description",
    },
    "ui_click": {
        "name": "element_name",
        "target": "element_name",
        "label": "element_name",
    },
    "focus_window": {
        "window_title": "title_query",
        "window": "title_query",
        "query": "title_query",
        "name": "title_query",
    },
    "window_action": {
        "window_title": "title_query",
        "window": "title_query",
        "query": "title_query",
        "name": "title_query",
    },
    "gui_hotkey": {
        "hotkey": "keys",
        "shortcut": "keys",
    },
    "inspect_app_ui": {
        "window": "window_title",
        "title_query": "window_title",
    },
}


def normalize_tool_args(tool_name: str, raw_args: dict[str, Any]) -> dict[str, Any]:
    """Coerce common LLM argument-name slips into canonical Pydantic schema fields safely."""
    out = dict(raw_args)
    aliases = _TOOL_ARG_ALIASES.get(tool_name)
    if aliases:
        for alt_key, canon_key in aliases.items():
            if alt_key in out:
                if canon_key not in out or out[canon_key] in (None, ""):
                    out[canon_key] = out.pop(alt_key)
                else:
                    out.pop(alt_key)
    if tool_name == "ui_click" and out.get("automation_id") == "":
        out.pop("automation_id", None)
    if tool_name == "browser_navigate" and "browser" in out:
        out.pop("browser", None)
    if tool_name in {"window_action", "focus_window", "inspect_app_ui"}:
        canon = "window_title" if tool_name == "inspect_app_ui" else "title_query"
        for h_key in ("handle", "window_handle"):
            if h_key in out:
                raw_h = out.pop(h_key)
                if (canon not in out or not out[canon]) and isinstance(raw_h, int):
                    try:
                        from tools.window_tools import WindowToolkit

                        for win in WindowToolkit().list_open_windows():
                            if int(win.get("handle", -1)) == raw_h and win.get("title"):
                                out[canon] = str(win["title"])
                                break
                    except Exception:
                        pass
    if tool_name == "gui_hotkey" and "keys" in out:
        raw_k = out["keys"]
        if isinstance(raw_k, str):
            out["keys"] = [p.strip().lower() for p in raw_k.replace("-", "+").split("+") if p.strip()]
        elif isinstance(raw_k, list):
            norm_list: list[str] = []
            for item in raw_k:
                tok = str(item).strip().lower()
                if "+" in tok:
                    norm_list.extend(p.strip() for p in tok.split("+") if p.strip())
                elif tok:
                    norm_list.append(tok)
            out["keys"] = norm_list
    return out


class ToolExecutor:
    """Validates tool arguments, enforces safety policy, logs audits, and runs tools."""

    def __init__(
        self,
        registry: ToolRegistry,
        safety: SafetyPolicyEngine | None = None,
        audit_logger: AuditLogger | None = None,
        grant_ttl_seconds: float = DEFAULT_APPROVAL_GRANT_TTL_SECONDS,
        comfort_preset: str = "balanced",
        acting_hook: Any | None = None,
        task_state: Any | None = None,
    ):
        self.registry = registry
        self.safety = safety or SafetyPolicyEngine()
        self.audit = audit_logger or AuditLogger()
        self.grant_ttl_seconds = max(30.0, float(grant_ttl_seconds))
        self.comfort_preset = comfort_preset if comfort_preset in {"careful", "balanced", "fast"} else "balanced"
        self.acting_hook = acting_hook
        self.task_state = task_state
        self._grants_lock = threading.Lock()
        self._approval_grants: dict[str, float] = {}

    def set_comfort_preset(self, preset: str) -> str:
        clean = (preset or "balanced").strip().lower()
        if clean not in {"careful", "balanced", "fast"}:
            raise ValueError("comfort_preset must be 'careful', 'balanced', or 'fast'.")
        self.comfort_preset = clean
        if clean == "careful":
            with self._grants_lock:
                self._approval_grants.clear()
        return self.comfort_preset

    def has_active_grant(self, tool_name: str) -> bool:
        with self._grants_lock:
            expires_at = self._approval_grants.get(tool_name)
            if expires_at is None:
                return False
            if time.monotonic() >= expires_at:
                self._approval_grants.pop(tool_name, None)
                return False
            return True

    def active_grants(self) -> dict[str, int]:
        now = time.monotonic()
        alive: dict[str, int] = {}
        with self._grants_lock:
            for name, exp in list(self._approval_grants.items()):
                remaining = int(exp - now)
                if remaining <= 0:
                    self._approval_grants.pop(name, None)
                else:
                    alive[name] = remaining
        return alive

    def revoke_grants(self, tool_name: str | None = None) -> None:
        with self._grants_lock:
            if tool_name is None:
                self._approval_grants.clear()
            else:
                self._approval_grants.pop(tool_name, None)

    @property
    def _session_approved_tools(self) -> set[str]:
        return set(self.active_grants().keys())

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

        # 1. Normalize known LLM arg-name aliases then validate strictly with Pydantic
        normalized_args = normalize_tool_args(tool_name, args_dict)
        try:
            validated_args = spec.args_schema.model_validate(normalized_args, extra="forbid")
            clean_args = validated_args.model_dump()
        except ValidationError as error:
            error_msg = redact_secrets(f"Invalid arguments for '{tool_name}': {error}")
            self.audit.record(tool_name, spec.risk_tier, "error", args_dict, error_msg)
            return {"success": False, "error": error_msg}

        effective_approved = bool(approved) or self.has_active_grant(tool_name)

        # 2. Enforce 4-tier safety & secret-access rules
        decision = self.safety.evaluate(
            risk_tier=spec.risk_tier,
            tool_name=tool_name,
            args=clean_args,
            approved=effective_approved,
            checks_paths=spec.checks_paths,
        )

        # Careful comfort preset also prompts for external OS hotkeys/window-closing actions
        if (
            self.comfort_preset == "careful"
            and decision.action == "ALLOW"
            and spec.risk_tier == "REVERSIBLE_WRITE"
            and tool_name in {"gui_hotkey", "gui_click", "execute_smart_organize", "execute_batch_rename", "window_action"}
            and not effective_approved
        ):
            decision = decision.__class__(
                action="REQUIRE_APPROVAL",
                risk_tier=spec.risk_tier,
                reason=f"Careful mode asks before running '{tool_name}'.",
            )

        if decision.action == "BLOCK":
            self.audit.record(tool_name, decision.risk_tier, "blocked", clean_args, decision.reason)
            return {"success": False, "blocked": True, "error": decision.reason}

        # 2b. 2-strike loop breaker (blocks blind repeated retries of the exact same failing target)
        if self.task_state is not None:
            loop_err = self.task_state.check_before_execute(tool_name, clean_args)
            if loop_err is not None:
                self.audit.record(tool_name, spec.risk_tier, "loop_blocked", clean_args, loop_err["error"])
                return loop_err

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

        grantable = set(SESSION_CACHEABLE_APPROVAL_TOOLS)
        if self.comfort_preset == "fast":
            grantable |= {"gui_hotkey", "gui_click", "window_action"}
        if approved and self.comfort_preset != "careful" and tool_name in grantable:
            with self._grants_lock:
                self._approval_grants[tool_name] = time.monotonic() + self.grant_ttl_seconds

        # 3. Execute handler with timing, physical-takeover guard hook & audit telemetry
        is_gui_act = tool_name in PHYSICAL_GUI_ACTION_TOOLS
        if is_gui_act and callable(self.acting_hook):
            try:
                self.acting_hook(True)
            except Exception:
                pass
        start = time.perf_counter()
        try:
            with tool_approval_context(effective_approved):
                raw_result = spec.handler(**clean_args)
            elapsed_ms = (time.perf_counter() - start) * 1000.0
            safe_result = redact_value(to_json_safe(raw_result))
            if self.task_state is not None:
                self.task_state.record_outcome(tool_name, clean_args, ok=True, note="ok")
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
            if self.task_state is not None:
                self.task_state.record_outcome(tool_name, clean_args, ok=False, note=safe_error)
            self.audit.record(
                tool_name, spec.risk_tier, "error", clean_args, safe_error, duration_ms=elapsed_ms
            )
            return {"success": False, "error": safe_error}
        finally:
            if is_gui_act and callable(self.acting_hook):
                try:
                    self.acting_hook(False)
                except Exception:
                    pass

    def record_rejection(self, tool_name: str, raw_args: dict[str, Any] | None = None) -> dict[str, Any]:
        """Record an explicit user denial of a Tier-2 tool call and return structured error."""
        spec = self.registry.get(tool_name)
        tier = spec.risk_tier if spec else "UNKNOWN"
        reason = f"User denied permission to run '{tool_name}'."
        self.audit.record(tool_name, tier, "rejected", raw_args or {}, reason)
        return {"success": False, "rejected": True, "error": reason}
