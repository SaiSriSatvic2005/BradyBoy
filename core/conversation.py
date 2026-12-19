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

    def clear(self) -> None:
        self.contents.clear()