from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import threading
from typing import Any, Callable
import uuid

from google.genai import types

from config.prompts import build_system_prompt
from config.settings import settings
from core.conversation import ConversationManager
from core.tool_executor import ToolExecutor
from core.tool_packs import select_cloud_tool_names
from core.tool_registry import ToolRegistry
from core.ux_narrator import narrate_tool_active, narrate_tool_done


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
    system_instruction: str | None = None
    gemini_tools: list[types.Tool] | None = None
    on_delta: Callable[[str], None] | None = None


@dataclass
class AgentTurnResult:
    """Structured result returned by one AgentEngine turn (UI-agnostic)."""

    reply: str
    tool_rounds: int = 0
    tool_events: list[dict[str, Any]] = field(default_factory=list)
    hit_limit: bool = False
    approval_request: PendingApprovalInfo | None = None
    interrupted: bool = False


class AgentEngine:
    """Runs Brady's Think -> Act -> Observe loop with pause/resume safety approvals and instant mid-task interrupts."""

    def __init__(
        self,
        llm_client: Any,
        registry: ToolRegistry,
        executor: ToolExecutor,
        conversation: ConversationManager | None = None,
        max_rounds: int | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ):
        self.llm = llm_client
        self.registry = registry
        self.executor = executor
        self.conversation = conversation or ConversationManager()
        self.max_rounds = max_rounds if max_rounds is not None else settings.max_tool_rounds
        self.on_event = on_event
        self._pending_batch: _PendingToolBatch | None = None
        self._interrupt_event = threading.Event()
        self._interrupt_reason: str = "Stopped by user."
        self._steer_lock = threading.Lock()
        self._steer_queue: list[str] = []

    def steer(self, instruction: str) -> None:
        """Queue a live mid-task steering update without cancelling completed steps or open tabs."""
        clean = (instruction or "").strip()
        if not clean:
            return
        with self._steer_lock:
            self._steer_queue.append(clean)
        self._emit_event({"type": "step_start", "tool": "steer", "label": f"Adjusting: {clean[:42]}"})

    def _pop_steering_updates(self) -> list[str]:
        with self._steer_lock:
            if not self._steer_queue:
                return []
            items = list(self._steer_queue)
            self._steer_queue.clear()
            return items

    def _emit_event(self, event: dict[str, Any]) -> None:
        if callable(self.on_event):
            try:
                self.on_event(event)
            except Exception:
                pass

    def request_interrupt(self, reason: str = "Stopped by user. Ready for your next instruction.") -> None:
        """Signal the currently running tool loop or turn to stop immediately."""
        self._interrupt_reason = reason.strip() or "Stopped by user."
        self._interrupt_event.set()

    def clear_interrupt(self) -> None:
        self._interrupt_event.clear()

    def is_interrupted(self) -> bool:
        return self._interrupt_event.is_set()

    def _build_interrupted_result(
        self,
        checkpoint: int,
        tool_rounds: int,
        tool_events: list[dict[str, Any]],
    ) -> AgentTurnResult:
        self._pending_batch = None
        msg = self._interrupt_reason
        if self.conversation.length() > checkpoint:
            self.conversation.truncate(checkpoint + 1)
            self.conversation.add_model_text(msg)
        else:
            self.conversation.truncate(checkpoint)
        return AgentTurnResult(
            reply=msg,
            tool_rounds=tool_rounds,
            tool_events=tool_events,
            hit_limit=False,
            interrupted=True,
        )

    _PARALLEL_SAFE_READ_TOOLS = frozenset({
        "get_time",
        "get_system_info",
        "get_volume",
        "get_brightness",
        "list_files",
        "list_open_windows",
        "list_installed_apps",
        "list_permitted_directory",
        "list_projects_and_tasks",
        "list_undo_history",
        "search_memories",
        "search_files",
        "read_clipboard",
        "read_permitted_file",
        "search_web",
        "fetch_webpage",
        "inspect_project_status",
    })

    def _can_run_parallel_reads(self, calls: list[Any]) -> bool:
        if len(calls) < 2:
            return False
        for call in calls:
            spec = self.registry.get(call.name)
            if (
                spec is None
                or spec.risk_tier != "SAFE_READ"
                or call.name not in self._PARALLEL_SAFE_READ_TOOLS
            ):
                return False
        return True

    def _execute_batch(
        self,
        calls: list[Any],
        model_content: types.Content | None,
        completed_responses: list[types.Part],
        checkpoint: int,
        memory_summary: str,
        tool_rounds: int,
        tool_events: list[dict[str, Any]],
        *,
        system_instruction: str | None = None,
        gemini_tools: list[types.Tool] | None = None,
        on_delta: Callable[[str], None] | None = None,
    ) -> AgentTurnResult | None:
        """Execute calls (concurrently when all are SAFE_READ, sequentially otherwise)."""
        if self._can_run_parallel_reads(calls) and not self._interrupt_event.is_set():
            for c in calls:
                c_args = dict(c.args) if c.args else {}
                self._emit_event({"type": "step_start", "tool": c.name, "label": narrate_tool_active(c.name, c_args)})

            def _run_one(c):
                args = dict(c.args) if c.args else {}
                return c.name, args, self.executor.execute(c.name, args)

            with ThreadPoolExecutor(max_workers=min(4, len(calls))) as pool:
                outcomes = list(pool.map(_run_one, calls))
            for idx, (name, raw_args, result) in enumerate(outcomes):
                tool_events.append({"tool": name, "args": raw_args, "result": result})
                self._emit_event({"type": "step_done", "tool": name, **narrate_tool_done(name, raw_args, result)})
                inner_res = result.get("result") if isinstance(result, dict) else None
                if (
                    self._interrupt_event.is_set()
                    or (isinstance(result, dict) and result.get("interrupted") is True)
                    or (isinstance(inner_res, dict) and inner_res.get("interrupted") is True)
                ):
                    return self._build_interrupted_result(checkpoint, tool_rounds, tool_events)
                if isinstance(result, dict) and result.get("approval_required"):
                    info = PendingApprovalInfo(tool=name, args=result["args"], reason=result["reason"])
                    self._pending_batch = _PendingToolBatch(
                        checkpoint=checkpoint,
                        model_content=model_content,
                        completed_responses=list(completed_responses),
                        pending_call=calls[idx],
                        remaining_calls=list(calls[idx + 1 :]),
                        memory_summary=memory_summary,
                        tool_rounds=tool_rounds,
                        tool_events=tool_events,
                        approval_info=info,
                        system_instruction=system_instruction,
                        gemini_tools=gemini_tools,
                        on_delta=on_delta,
                    )
                    return AgentTurnResult(
                        reply=result["reason"],
                        tool_rounds=tool_rounds,
                        tool_events=tool_events,
                        approval_request=info,
                    )
                completed_responses.append(
                    types.Part.from_function_response(name=name, response=result)
                )
            return None

        for index, call in enumerate(calls):
            if self._interrupt_event.is_set():
                return self._build_interrupted_result(checkpoint, tool_rounds, tool_events)
            raw_args = dict(call.args) if call.args else {}
            self._emit_event({
                "type": "step_start",
                "tool": call.name,
                "label": narrate_tool_active(call.name, raw_args),
            })
            result = self.executor.execute(call.name, raw_args)
            tool_events.append({"tool": call.name, "args": raw_args, "result": result})
            self._emit_event({
                "type": "step_done",
                "tool": call.name,
                **narrate_tool_done(call.name, raw_args, result),
            })
            inner_res = result.get("result") if isinstance(result, dict) else None
            tool_interrupted = (
                (isinstance(result, dict) and result.get("interrupted") is True)
                or (isinstance(inner_res, dict) and inner_res.get("interrupted") is True)
            )
            if self._interrupt_event.is_set() or tool_interrupted:
                return self._build_interrupted_result(checkpoint, tool_rounds, tool_events)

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
                    system_instruction=system_instruction,
                    gemini_tools=gemini_tools,
                    on_delta=on_delta,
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

    def _tools_for_turn(self, user_message: str, active_names: list[str] | None = None) -> list[types.Tool]:
        all_names = list(getattr(self.registry, "_tools", {}).keys())
        # Hide Playwright browser_* tools in real runs when Playwright isn't installed
        import importlib.util

        has_pw = importlib.util.find_spec("playwright") is not None
        if not has_pw:
            pw_tools = {
                "browser_navigate", "browser_click", "browser_type",
                "browser_press_key", "browser_read_page", "browser_fill_form_batch",
            }
            all_names = [n for n in all_names if n not in pw_tools]
        subset = select_cloud_tool_names(all_names, user_message, active_names or ())
        if subset is None:
            return self.registry.to_gemini_tools(subset_names=set(all_names))
        return self.registry.to_gemini_tools(subset_names=subset)

    def _continue_after_batch(
        self,
        model_content: types.Content | None,
        completed_responses: list[types.Part],
        checkpoint: int,
        memory_summary: str,
        tool_rounds: int,
        tool_events: list[dict[str, Any]],
        system_instruction: str | None = None,
        gemini_tools: list[types.Tool] | None = None,
    ) -> AgentTurnResult:
        """Commit completed tool responses, call Gemini, and continue the loop."""
        if self._interrupt_event.is_set():
            return self._build_interrupted_result(checkpoint, tool_rounds, tool_events)
        if model_content is not None:
            self.conversation.add_model_content(model_content)
        steering = self._pop_steering_updates()
        if steering:
            completed_responses = list(completed_responses)
            completed_responses.append(
                types.Part.from_text(
                    text="[LIVE USER STEERING — adjust your next step immediately while preserving completed work]: "
                    + " | ".join(steering)
                )
            )
        self.conversation.add_tool_responses(completed_responses)

        sys_prompt = system_instruction if system_instruction is not None else build_system_prompt(memory_summary)
        tools = gemini_tools if gemini_tools is not None else self.registry.to_gemini_tools()

        response = self.llm.generate(
            contents=self.conversation.get_contents(),
            system_instruction=sys_prompt,
            tools=tools,
        )
        if self._interrupt_event.is_set():
            return self._build_interrupted_result(checkpoint, tool_rounds, tool_events)
        return self._drive_loop(
            response=response,
            checkpoint=checkpoint,
            memory_summary=memory_summary,
            tool_rounds=tool_rounds,
            tool_events=tool_events,
            system_instruction=sys_prompt,
            gemini_tools=tools,
        )

    def _drive_loop(
        self,
        response: Any,
        checkpoint: int,
        memory_summary: str,
        tool_rounds: int,
        tool_events: list[dict[str, Any]],
        system_instruction: str | None = None,
        gemini_tools: list[types.Tool] | None = None,
        on_delta: Callable[[str], None] | None = None,
    ) -> AgentTurnResult:
        if self._interrupt_event.is_set():
            return self._build_interrupted_result(checkpoint, tool_rounds, tool_events)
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
                system_instruction=system_instruction,
                gemini_tools=gemini_tools,
                on_delta=on_delta,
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
                system_instruction=system_instruction,
                gemini_tools=gemini_tools,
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
        on_delta: Callable[[str], None] | None = None,
    ) -> AgentTurnResult:
        if self._pending_batch is not None:
            raise RuntimeError("Pending tool approval must be resolved before starting a new turn.")

        self._interrupt_event.clear()
        self.conversation.compact_stale_tool_responses()
        checkpoint = self.conversation.length()
        self.conversation.add_user_message(user_message, extra_parts=extra_parts)

        system_instruction = build_system_prompt(memory_summary)
        task_state = getattr(self.executor, "task_state", None)
        if task_state is not None:
            anchor = task_state.to_prompt_anchor()
            if anchor:
                system_instruction += f"\n\nACTIVE TASK STATE: {anchor}"
        gemini_tools = self._tools_for_turn(user_message)

        try:
            stream_fn = getattr(self.llm, "generate_stream", None)
            if callable(on_delta) and callable(stream_fn):
                text_parts: list[str] = []
                collected_calls: list[Any] = []
                collected_raw_parts: list[Any] = []
                last_candidate_content: types.Content | None = None
                for chunk in stream_fn(
                    contents=self.conversation.get_contents(),
                    system_instruction=system_instruction,
                    tools=gemini_tools,
                ):
                    if self._interrupt_event.is_set():
                        return self._build_interrupted_result(checkpoint, 0, [])
                    chunk_calls = list(getattr(chunk, "function_calls", None) or [])
                    if chunk_calls:
                        collected_calls.extend(chunk_calls)
                    cands = getattr(chunk, "candidates", None) or []
                    if cands and getattr(cands[0], "content", None) is not None:
                        last_candidate_content = cands[0].content
                        for part in (getattr(last_candidate_content, "parts", None) or []):
                            if getattr(part, "function_call", None) is not None:
                                collected_raw_parts.append(part)
                    delta_txt = getattr(chunk, "text", None) or ""
                    if delta_txt and not chunk_calls:
                        text_parts.append(delta_txt)
                        try:
                            on_delta(delta_txt)
                        except Exception:
                            pass
                if collected_calls:
                    from types import SimpleNamespace

                    synth_parts: list[types.Part] = []
                    if text_parts:
                        synth_parts.append(types.Part.from_text(text="".join(text_parts)))
                    if len(collected_raw_parts) == len(collected_calls):
                        # Preserve original candidate Part objects (keeps Gemini thought_signature metadata!)
                        synth_parts.extend(collected_raw_parts)
                    else:
                        for fc in collected_calls:
                            synth_parts.append(types.Part.from_function_call(name=fc.name, args=dict(fc.args or {})))
                    synth_content = (
                        last_candidate_content
                        if (last_candidate_content is not None and len(collected_calls) == 1 and getattr(last_candidate_content, "parts", None))
                        else types.Content(role="model", parts=synth_parts)
                    )
                    response = SimpleNamespace(
                        text="".join(text_parts),
                        function_calls=collected_calls,
                        candidates=[SimpleNamespace(content=synth_content)],
                    )
                else:
                    full_txt = "".join(text_parts).strip()
                    if full_txt:
                        self.conversation.add_model_text(full_txt)
                        return AgentTurnResult(reply=full_txt, tool_rounds=0, tool_events=[], hit_limit=False)
                    response = self.llm.generate(
                        contents=self.conversation.get_contents(),
                        system_instruction=system_instruction,
                        tools=gemini_tools,
                    )
            else:
                response = self.llm.generate(
                    contents=self.conversation.get_contents(),
                    system_instruction=system_instruction,
                    tools=gemini_tools,
                )
            if self._interrupt_event.is_set():
                return self._build_interrupted_result(checkpoint, 0, [])
            return self._drive_loop(
                response=response,
                checkpoint=checkpoint,
                memory_summary=memory_summary,
                tool_rounds=0,
                tool_events=[],
                system_instruction=system_instruction,
                gemini_tools=gemini_tools,
                on_delta=on_delta,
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
                system_instruction=batch.system_instruction,
                gemini_tools=batch.gemini_tools,
                on_delta=batch.on_delta,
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
                system_instruction=batch.system_instruction,
                gemini_tools=batch.gemini_tools,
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
