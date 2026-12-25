from google.genai import types


class ConversationManager:
    """Tracks the alternating user/model script sent to Gemini."""

    def __init__(self):
        self.contents: list[types.Content] = []

    def add_user_message(
        self,
        text: str,
        extra_parts: list[types.Part] | None = None,
    ) -> None:
        parts = [types.Part.from_text(text=text)]
        if extra_parts:
            parts.extend(extra_parts)
        self.contents.append(
            types.Content(
                role="user",
                parts=parts,
            )
        )

    def add_model_content(self, content: types.Content) -> None:
        """Save Gemini's exact response (text or tool-call request) into history."""
        if content is not None:
            self.contents.append(content)

    def add_model_text(self, text: str) -> None:
        """Save a plain text reply from Brady into history."""
        self.contents.append(
            types.Content(
                role="model",
                parts=[types.Part.from_text(text=text)],
            )
        )

    def add_tool_responses(self, response_parts: list[types.Part]) -> None:
        """Send tool execution results back to Gemini as the next user turn."""
        self.contents.append(
            types.Content(
                role="user",
                parts=response_parts,
            )
        )

    def get_contents(self) -> list[types.Content]:
        return list(self.contents)

    def length(self) -> int:
        return len(self.contents)

    def truncate(self, length: int) -> None:
        del self.contents[length:]

    def prune_media_blobs(self) -> int:
        """Replace heavy inline audio/image bytes in history with compact text markers."""
        pruned = 0
        for msg in self.contents:
            if not getattr(msg, "parts", None):
                continue
            new_parts: list[types.Part] = []
            changed = False
            for part in msg.parts:
                inline = getattr(part, "inline_data", None)
                if inline is not None and getattr(inline, "data", None):
                    mime = getattr(inline, "mime_type", None) or "media"
                    new_parts.append(types.Part.from_text(text=f"[Processed {mime} attachment]"))
                    changed = True
                    pruned += 1
                else:
                    new_parts.append(part)
            if changed:
                msg.parts = new_parts
        return pruned

    def compact_stale_tool_responses(
        self,
        keep_recent_turns: int = 2,
        max_result_chars: int = 1200,
    ) -> int:
        """Trim oversized historical function_response payloads after newer turns have consumed them."""
        fn_indices = [
            idx
            for idx, msg in enumerate(self.contents)
            if getattr(msg, "parts", None)
            and any(getattr(p, "function_response", None) is not None for p in msg.parts)
        ]
        stale = fn_indices[: max(0, len(fn_indices) - max(0, keep_recent_turns))]
        if not stale:
            return 0
        compacted = 0
        for idx in stale:
            msg = self.contents[idx]
            new_parts: list[types.Part] = []
            changed = False
            for part in msg.parts:
                fr = getattr(part, "function_response", None)
                if fr is None:
                    new_parts.append(part)
                    continue
                resp = getattr(fr, "response", None)
                if isinstance(resp, dict):
                    raw_str = str(resp.get("result", ""))
                    if len(raw_str) > max_result_chars:
                        new_resp = {
                            **resp,
                            "result": raw_str[:max_result_chars] + " ...[COMPACTED_FROM_EARLIER_TURN]",
                        }
                        new_parts.append(
                            types.Part.from_function_response(name=fr.name, response=new_resp)
                        )
                        changed = True
                        compacted += 1
                        continue
                new_parts.append(part)
            if changed:
                msg.parts = new_parts
        return compacted

    def clear(self) -> None:
        self.contents.clear()