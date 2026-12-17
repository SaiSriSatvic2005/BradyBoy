from dataclasses import dataclass, field
from typing import Any

from google.genai import types

from config.prompts import build_system_prompt
from config.settings import settings
from core.conversation import ConversationManager
from core.tool_executor import ToolExecutor
from core.tool_registry import ToolRegistry


@dataclass
class AgentTurnResult:
    """Structured result returned by one AgentEngine turn (UI-agnostic)."""

    reply: str
    tool_rounds: int = 0
    tool_events: list[dict[str, Any]] = field(default_factory=list)
    hit_limit: bool = False


class AgentEngine:
    """Runs Brady's Think -> Act -> Observe loop without any CLI/UI coupling."""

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

    def run_turn(self, user_message: str, memory_summary: str = "") -> AgentTurnResult:
        checkpoint = self.conversation.length()
        self.conversation.add_user_message(user_message)

        system_instruction = build_system_prompt(memory_summary)
        gemini_tools = self.registry.to_gemini_tools()

        try:
            response = self.llm.generate(
                contents=self.conversation.get_contents(),
                system_instruction=system_instruction,
                tools=gemini_tools,
            )

            tool_rounds = 0
            tool_events: list[dict[str, Any]] = []

            while getattr(response, "function_calls", None):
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

                if getattr(response, "candidates", None):
                    self.conversation.add_model_content(response.candidates[0].content)

                function_responses: list[types.Part] = []
                for call in response.function_calls:
                    raw_args = dict(call.args) if call.args else {}
                    result = self.executor.execute(call.name, raw_args)
                    tool_events.append({
                        "tool": call.name,
                        "args": raw_args,
                        "result": result,
                    })
                    function_responses.append(
                        types.Part.from_function_response(
                            name=call.name,
                            response=result,
                        )
                    )

                self.conversation.add_tool_responses(function_responses)

                response = self.llm.generate(
                    contents=self.conversation.get_contents(),
                    system_instruction=system_instruction,
                    tools=gemini_tools,
                )

            final_reply = getattr(response, "text", None) or "I couldn't generate a final response."

            # Save Brady's final response so the next turn remembers what Brady said!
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
        except Exception:
            self.conversation.truncate(checkpoint)
            raise