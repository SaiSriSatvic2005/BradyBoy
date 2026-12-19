from dataclasses import dataclass, field
from typing import Any
import uuid

from google.genai import types

from config.prompts import build_system_prompt
from config.settings import settings
from core.conversation import ConversationManager
from core.tool_executor import ToolExecutor
from core.tool_registry import ToolRegistry


@dataclass(frozen=True)
class PendingApprovalInfo:
    """UI-agnostic approval prompt emitted when a Tier-2 tool pauses execution."""

    tool: str
    args: dict[str, Any]
    reason: str


@dataclass
class _PendingToolBatch:
    """Internal state saved while waiting for user confirmation mid-tool-loop."""

    checkpoint: int
    model_content: types.Content | None
    completed_responses: list[types.Part]
    pending_call: Any
    remaining_calls: list[Any]
    memory_summary: str
    tool_rounds: int
    tool_events: list[dict[str, Any]]
    approval_info: PendingApprovalInfo | None = None
    approval_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])


@dataclass
class AgentTurnResult:
    """Structured result returned by one AgentEngine turn (UI-agnostic)."""

    reply: str
    tool_rounds: int = 0
    tool_events: list[dict[str, Any]] = field(default_factory=list)
    hit_limit: bool = False
    approval_request: PendingApprovalInfo | None = None


class AgentEngine:
    """Runs Brady's Think -> Act -> Observe loop with pause/resume safety approvals."""

    def __init__(
        self,
        llm_client: Any,
        registry: ToolRegistry,
        executor: ToolExecutor,
        conversation: ConversationManager | None = None,
        max_rounds: int | None = None,
    ):
        self.llm = llm_client
        self.registry = registry
        self.executor = executor
        self.conversation = conversation or ConversationManager()
        self.max_rounds = max_rounds if max_rounds is not None else settings.max_tool_rounds
        self._pending_batch: _PendingToolBatch | None = None

    def _execute_batch(
        self,
        calls: list[Any],
        model_content: types.Content | None,
        completed_responses: list[types.Part],
        checkpoint: int,
        memory_summary: str,
        tool_rounds: int,
        tool_events: list[dict[str, Any]],
    ) -> AgentTurnResult | None:
        """Execute calls sequentially; return a paused AgentTurnResult if approval is needed."""
        for index, call in enumerate(calls):
            raw_args = dict(call.args) if call.args else {}
            result = self.executor.execute(call.name, raw_args)
            tool_events.append({"tool": call.name, "args": raw_args, "result": result})

            if result.get("approval_required"):
                info = PendingApprovalInfo(
                    tool=call.name,
                    args=result["args"],
                    reason=result["reason"],
                )
                self._pending_batch = _PendingToolBatch(
                    checkpoint=checkpoint,
                    model_content=model_content,
                    completed_responses=list(completed_responses),
                    pending_call=call,
                    remaining_calls=list(calls[index + 1 :]),
                    memory_summary=memory_summary,
                    tool_rounds=tool_rounds,
                    tool_events=tool_events,
                    approval_info=info,
                )
                return AgentTurnResult(
                    reply=result["reason"],
                    tool_rounds=tool_rounds,
                    tool_events=tool_events,
                    approval_request=info,
                )

            completed_responses.append(
                types.Part.from_function_response(name=call.name, response=result)
            )
        return None

    def _continue_after_batch(
        self,
        model_content: types.Content | None,
        completed_responses: list[types.Part],
        checkpoint: int,
        memory_summary: str,
        tool_rounds: int,
        tool_events: list[dict[str, Any]],
    ) -> AgentTurnResult:
        """Commit completed tool responses, call Gemini, and continue the loop."""
        if model_content is not None:
            self.conversation.add_model_content(model_content)
        self.conversation.add_tool_responses(completed_responses)

        system_instruction = build_system_prompt(memory_summary)
        gemini_tools = self.registry.to_gemini_tools()

        response = self.llm.generate(
            contents=self.conversation.get_contents(),
            system_instruction=system_instruction,
            tools=gemini_tools,
        )
        return self._drive_loop(
            response=response,
            checkpoint=checkpoint,
            memory_summary=memory_summary,
            tool_rounds=tool_rounds,
            tool_events=tool_events,
        )

    def _drive_loop(
        self,
        response: Any,
        checkpoint: int,
        memory_summary: str,
        tool_rounds: int,
        tool_events: list[dict[str, Any]],
    ) -> AgentTurnResult:
        if getattr(response, "function_calls", None):
            tool_rounds += 1
            if tool_rounds > self.max_rounds:
                limit_reply = "I reached the maximum tool execution rounds."
                self.conversation.add_model_text(limit_reply)
                return AgentTurnResult(
                    reply=limit_reply,
                    tool_rounds=tool_rounds - 1,
                    tool_events=tool_events,
                    hit_limit=True,
                )

            model_content = (
                response.candidates[0].content if getattr(response, "candidates", None) else None
            )
            completed: list[types.Part] = []

            paused = self._execute_batch(
                calls=list(response.function_calls),
                model_content=model_content,
                completed_responses=completed,
                checkpoint=checkpoint,
                memory_summary=memory_summary,
                tool_rounds=tool_rounds,
                tool_events=tool_events,
            )
            if paused is not None:
                return paused

            return self._continue_after_batch(
                model_content=model_content,
                completed_responses=completed,
                checkpoint=checkpoint,
                memory_summary=memory_summary,
                tool_rounds=tool_rounds,
                tool_events=tool_events,
            )

        final_reply = getattr(response, "text", None) or "I couldn't generate a final response."

        if getattr(response, "candidates", None) and response.candidates[0].content is not None:
            self.conversation.add_model_content(response.candidates[0].content)
        else:
            self.conversation.add_model_text(final_reply)

        return AgentTurnResult(
            reply=final_reply,
            tool_rounds=tool_rounds,
            tool_events=tool_events,
            hit_limit=False,
        )

    def run_turn(
        self,
        user_message: str,
        memory_summary: str = "",
        extra_parts: list[types.Part] | None = None,
    ) -> AgentTurnResult:
        if self._pending_batch is not None:
            raise RuntimeError("Pending tool approval must be resolved before starting a new turn.")

        checkpoint = self.conversation.length()
        self.conversation.add_user_message(user_message, extra_parts=extra_parts)

        system_instruction = build_system_prompt(memory_summary)
        gemini_tools = self.registry.to_gemini_tools()

        try:
            response = self.llm.generate(
                contents=self.conversation.get_contents(),
                system_instruction=system_instruction,
                tools=gemini_tools,
            )
            return self._drive_loop(
                response=response,
                checkpoint=checkpoint,
                memory_summary=memory_summary,
                tool_rounds=0,
                tool_events=[],
            )
        except Exception:
            self._pending_batch = None
            self.conversation.truncate(checkpoint)
            raise

    def resolve_approval(self, approved: bool) -> AgentTurnResult:
        """Resume a paused turn after user approves or denies a Tier-2 tool call."""
        if self._pending_batch is None:
            raise RuntimeError("No pending tool approval to resolve.")

        batch = self._pending_batch
        self._pending_batch = None

        call = batch.pending_call
        raw_args = dict(call.args) if call.args else {}

        try:
            if approved:
                result = self.executor.execute(call.name, raw_args, approved=True)
            else:
                result = self.executor.record_rejection(call.name, raw_args)

            batch.tool_events.append({"tool": call.name, "args": raw_args, "result": result})
            batch.completed_responses.append(
                types.Part.from_function_response(name=call.name, response=result)
            )

            paused = self._execute_batch(
                calls=batch.remaining_calls,
                model_content=batch.model_content,
                completed_responses=batch.completed_responses,
                checkpoint=batch.checkpoint,
                memory_summary=batch.memory_summary,
                tool_rounds=batch.tool_rounds,
                tool_events=batch.tool_events,
            )
            if paused is not None:
                return paused

            return self._continue_after_batch(
                model_content=batch.model_content,
                completed_responses=batch.completed_responses,
                checkpoint=batch.checkpoint,
                memory_summary=batch.memory_summary,
                tool_rounds=batch.tool_rounds,
                tool_events=batch.tool_events,
            )
        except Exception:
            self._pending_batch = None
            self.conversation.truncate(batch.checkpoint)
            raise

    def pending_approval_id(self) -> str | None:
        """Return unique ID of the currently paused Tier-2 approval batch, if any."""
        return self._pending_batch.approval_id if self._pending_batch is not None else None

    def pending_approval_info(self) -> PendingApprovalInfo | None:
        """Return metadata for the currently paused Tier-2 approval batch, if any."""
        if self._pending_batch is None:
            return None
        if self._pending_batch.approval_info is not None:
            return self._pending_batch.approval_info
        call = self._pending_batch.pending_call
        raw_args = dict(call.args) if getattr(call, "args", None) else {}
        return PendingApprovalInfo(
            tool=call.name,
            args=raw_args,
            reason=f"Tool '{call.name}' requires explicit user approval before execution.",
        )

    def cancel_pending_approval(self, context_note: str | None = None) -> None:
        """Abort a paused approval turn and roll back uncommitted tool calls cleanly."""
        if self._pending_batch is not None:
            checkpoint = self._pending_batch.checkpoint
            self._pending_batch = None
            if context_note and self.conversation.length() > checkpoint:
                # Keep the user's request turn + a brief model note so follow-up replies keep context.
                self.conversation.truncate(checkpoint + 1)
                self.conversation.add_model_text(context_note)
            else:
                self.conversation.truncate(checkpoint)
