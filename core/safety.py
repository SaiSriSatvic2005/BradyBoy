from contextlib import contextmanager
import json
import re
import sqlite3
import threading
import warnings
from dataclasses import dataclass
from typing import Any

from config.settings import settings
from memory.database import get_connection


class ApprovalRequiredError(PermissionError):
    """Raised by a tool handler when a specific runtime target requires user confirmation."""


_approval_local = threading.local()


def is_tool_approved() -> bool:
    """Return True only when the current ToolExecutor invocation has explicit user approval."""
    return bool(getattr(_approval_local, "approved", False))


@contextmanager
def tool_approval_context(approved: bool):
    """Scope explicit user approval to the active ToolExecutor invocation only."""
    prev = getattr(_approval_local, "approved", False)
    _approval_local.approved = bool(approved)
    try:
        yield
    finally:
        _approval_local.approved = prev


VALID_RISK_TIERS = {
    "SAFE_READ",
    "REVERSIBLE_WRITE",
    "EXTERNAL_OR_OS",
    "SENSITIVE",
    "FORBIDDEN",
}

FORBIDDEN_PATH_TOKENS = (
    ".env",
    ".ssh",
    "id_rsa",
    "id_ed25519",
    ".pem",
    ".aws",
    ".kube",
    ".git/config",
    ".git\\config",
    "credentials",
    "login data",
)

PATH_ARG_KEYS = {
    "path",
    "file",
    "file_path",
    "filepath",
    "dir",
    "directory",
    "folder",
    "src",
    "dst",
    "dest",
    "source",
    "target",
    "target_path",
    "filename",
    "output_path",
    "save_path",
    "reference_path",
}

SECRET_PATTERNS = (
    re.compile(r"AIza[0-9A-Za-z\-_]{20,}"),
    re.compile(r"sk-[0-9A-Za-z]{16,}"),
    re.compile(r"gh[pousr]_[0-9A-Za-z]{20,}"),
    re.compile(r"github_pat_[0-9A-Za-z_]{22,}"),
    re.compile(r"xox[baprs]-[0-9A-Za-z\-]{10,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"ya29\.[0-9A-Za-z\-_]{20,}"),
    re.compile(r"(Bearer\s+)[0-9A-Za-z._\-+/=]{12,}", re.IGNORECASE),
    # Quoted secret assignments or JSON values, e.g. DB_PASSWORD="abc" or "api_key": "abc"
    re.compile(
        r'(["\']?[A-Za-z0-9_]*(?:api_key|password|secret|token)["\']?\s*[:=]\s*)(["\'])([^"\']+)\2',
        re.IGNORECASE,
    ),
    # Unquoted secret assignments, e.g. DB_PASSWORD=abc or GEMINI_API_KEY=abc
    re.compile(
        r'(\b[A-Za-z0-9_]*(?:api_key|password|secret|token)\s*[:=]\s*)([^\s,;}"\']+)',
        re.IGNORECASE,
    ),
)


def redact_secrets(text: str) -> str:
    """Mask API keys, bearer tokens, and passwords (quoted, unquoted, or JSON) safely."""
    if not isinstance(text, str) or not text:
        return text

    redacted = text
    if settings.gemini_api_key and len(settings.gemini_api_key) >= 8:
        redacted = redacted.replace(settings.gemini_api_key, "[REDACTED_SECRET]")
    if settings.api_token and len(settings.api_token) >= 8:
        redacted = redacted.replace(settings.api_token, "[REDACTED_SECRET]")

    for pattern in SECRET_PATTERNS:
        if pattern.groups == 3:
            redacted = pattern.sub(r"\1\2[REDACTED_SECRET]\2", redacted)
        elif pattern.groups == 2:
            redacted = pattern.sub(r"\1[REDACTED_SECRET]", redacted)
        elif pattern.groups == 1:
            redacted = pattern.sub(r"\1[REDACTED_SECRET]", redacted)
        else:
            redacted = pattern.sub("[REDACTED_SECRET]", redacted)

    return redacted


_PRIVACY_WINDOW_RE = re.compile(
    r"(?:\b1password\b|\bbitwarden\b|\bkeepass\b|\blastpass\b|\bdashlane\b|"
    r"\bincognito\b|\binprivate\b|\bpasswords?\b|\b2fa\b|\bauthenticator\b|\bone[- ]time password\b|"
    r"(?<!memory )(?<!power )(?<!river )(?<!food )(?<!blood )(?<!code )\bbank\b|"
    r"\bnet\s*banking\b|\bonline\s*banking\b|\.env\b)",
    re.IGNORECASE,
)


def is_sensitive_window_title(title: str) -> str | None:
    """Canonical privacy classifier: returns matched pattern/token if title is sensitive, else None."""
    clean = (title or "").strip()
    if not clean:
        return None
    match = _PRIVACY_WINDOW_RE.search(clean)
    return match.group(0).lower() if match else None


def redact_value(value: Any) -> Any:
    """Recursively redact sensitive keys and string values before serialization."""
    sensitive_tokens = ("password", "secret", "token", "api_key")
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, dict):
        cleaned = {}
        for k, v in value.items():
            key_lower = str(k).lower()
            if any(tok in key_lower for tok in sensitive_tokens) and isinstance(v, str) and v:
                cleaned[k] = "[REDACTED_SECRET]"
            else:
                cleaned[k] = redact_value(v)
        return cleaned
    if isinstance(value, (list, tuple, set)):
        return [redact_value(item) for item in value]
    return value


def _iter_strings(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from _iter_strings(v)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            yield from _iter_strings(item)


def has_forbidden_argument(args: dict[str, Any], checks_paths: bool = False) -> str | None:
    """Detect protected file/path access only on path tools or path-like argument keys."""
    for key, raw_val in args.items():
        if not checks_paths and str(key).lower() not in PATH_ARG_KEYS:
            continue
        for text in _iter_strings(raw_val):
            lowered = text.strip().lower()
            for token in FORBIDDEN_PATH_TOKENS:
                if token in lowered:
                    return f"Access to protected resource '{token}' is forbidden."
            if ".." in lowered.replace("\\", "/").split("/"):
                return "Parent directory traversal ('..') is forbidden."
    return None


@dataclass(frozen=True)
class SafetyDecision:
    action: str  # ALLOW | REQUIRE_APPROVAL | BLOCK
    risk_tier: str
    reason: str


class SafetyPolicyEngine:
    """Evaluates 4-tier tool risk rules and hard security boundaries (fail-closed)."""

    APPROVAL_TIERS = {"EXTERNAL_OR_OS", "SENSITIVE"}

    def evaluate(
        self,
        risk_tier: str,
        tool_name: str,
        args: dict[str, Any],
        approved: bool = False,
        checks_paths: bool = False,
    ) -> SafetyDecision:
        # Fail closed on unrecognized or mistyped risk tiers
        if risk_tier not in VALID_RISK_TIERS:
            return SafetyDecision(
                action="BLOCK",
                risk_tier="FORBIDDEN",
                reason=f"Unknown risk_tier '{risk_tier}' for tool '{tool_name}' blocked by fail-closed policy.",
            )

        # Tier 3: Hard block regardless of approval flag
        if risk_tier == "FORBIDDEN":
            return SafetyDecision(
                action="BLOCK",
                risk_tier=risk_tier,
                reason=f"Tool '{tool_name}' is permanently forbidden by safety policy.",
            )

        forbidden_reason = has_forbidden_argument(args, checks_paths=checks_paths)
        if forbidden_reason:
            return SafetyDecision(
                action="BLOCK",
                risk_tier="FORBIDDEN",
                reason=forbidden_reason,
            )

        # Tier 2: Sensitive / OS / External side effects require explicit user approval
        if risk_tier in self.APPROVAL_TIERS and not approved:
            return SafetyDecision(
                action="REQUIRE_APPROVAL",
                risk_tier=risk_tier,
                reason=f"Tool '{tool_name}' requires explicit user approval before execution.",
            )

        # Tier 0 & Tier 1 (or explicitly approved Tier 2)
        return SafetyDecision(
            action="ALLOW",
            risk_tier=risk_tier,
            reason="Permitted by safety policy.",
        )


class AuditLogger:
    """Persists redacted tool execution & safety events to SQLite audit_logs."""

    def record(
        self,
        tool_name: str,
        risk_tier: str,
        decision: str,
        args: Any = None,
        outcome: Any = None,
        duration_ms: float = 0.0,
    ) -> None:
        args_text = redact_secrets(json.dumps(redact_value(args), default=str))[:500]
        outcome_text = redact_secrets(json.dumps(redact_value(outcome), default=str))[:500]

        connection = None
        try:
            connection = get_connection()
            connection.execute(
                """
                INSERT INTO audit_logs (
                    tool_name, risk_tier, decision, args_summary, outcome_summary, duration_ms
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (tool_name, risk_tier, decision, args_text, outcome_text, round(duration_ms, 2)),
            )
            connection.commit()
        except sqlite3.Error as error:
            if connection:
                connection.rollback()
            warnings.warn(f"AuditLogger failed to record '{tool_name}': {error}", RuntimeWarning)
        finally:
            if connection:
                connection.close()
