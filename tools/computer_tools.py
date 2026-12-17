import ctypes
from io import BytesIO
from pathlib import Path
import sys
from typing import Any, Callable

from google.genai import types
from PIL import Image, ImageGrab

from core.safety import redact_secrets
from tools.file_tools import FileToolkit


PRIVACY_BLOCKED_WINDOW_TOKENS = (
    "1password",
    "bitwarden",
    "keepass",
    "lastpass",
    "dashlane",
    "incognito",
    "inprivate",
    "password",
    "bank",
    ".env",
)

IMAGE_MIME_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}

MAX_IMAGE_BYTES = 10 * 1024 * 1024  # 10 MB cap


def get_active_window_title() -> str:
    """Return the foreground window title on Windows, or '' on other platforms."""
    if sys.platform != "win32":
        return ""
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return ""
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return ""
        buffer = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buffer, length + 1)
        return buffer.value.strip()
    except Exception:
        return ""


def capture_screen_png(max_width: int = 1600) -> bytes:
    """Capture the primary screen as resized PNG bytes."""
    if max_width <= 0:
        raise ValueError("max_width must be positive.")
    image = ImageGrab.grab()
    if image.width > max_width:
        ratio = max_width / float(image.width)
        new_height = max(1, int(image.height * ratio))
        image = image.resize((max_width, new_height), Image.Resampling.LANCZOS)

    buf = BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


class ComputerToolkit:
    """Privacy-gated screen capture and multimodal visual analysis tools."""

    def __init__(
        self,
        file_toolkit: FileToolkit,
        llm_client: Any,
        window_title_getter: Callable[[], str] | None = None,
        screen_capturer: Callable[[], bytes] | None = None,
    ):
        self.file_toolkit = file_toolkit
        self.llm = llm_client
        self.window_title_getter = window_title_getter or get_active_window_title
        self.screen_capturer = screen_capturer or capture_screen_png

    def _analyze_image_bytes(self, image_bytes: bytes, mime_type: str, question: str) -> str:
        if not isinstance(image_bytes, (bytes, bytearray)) or not image_bytes:
            raise ValueError("Image bytes cannot be empty.")
        if not isinstance(mime_type, str) or not mime_type.strip():
            raise ValueError("mime_type is required.")
        prompt = question.strip() if isinstance(question, str) and question.strip() else "Describe this image."
        contents = [
            types.Content(
                role="user",
                parts=[
                    types.Part.from_text(text=prompt),
                    types.Part.from_bytes(data=bytes(image_bytes), mime_type=mime_type.strip()),
                ],
            )
        ]
        response = self.llm.generate(
            contents=contents,
            system_instruction=(
                "Analyze the provided screenshot/image accurately and concisely. "
                "Never fabricate UI text that is not clearly visible."
            ),
        )
        raw_text = getattr(response, "text", None) or "No visual summary returned."
        return redact_secrets(raw_text)

    def analyze_screen(
        self,
        question: str = "What is on my screen right now?",
    ) -> dict[str, Any]:
        active_window = self.window_title_getter() or ""
        lowered_title = active_window.lower()

        for token in PRIVACY_BLOCKED_WINDOW_TOKENS:
            if token in lowered_title:
                raise PermissionError(
                    f"Screen capture blocked for privacy: active window '{active_window}' matched '{token}'."
                )

        png_bytes = self.screen_capturer()
        analysis = self._analyze_image_bytes(png_bytes, "image/png", question)
        return {
            "active_window": active_window or "Unknown",
            "analysis": analysis,
        }

    def analyze_image_file(
        self,
        path: str,
        question: str = "Describe what is shown in this image.",
    ) -> dict[str, Any]:
        target = self.file_toolkit.resolve_safe_path(path)
        if not target.is_file():
            raise FileNotFoundError(f"Image file not found: '{target}'.")

        mime_type = IMAGE_MIME_TYPES.get(target.suffix.lower())
        if not mime_type:
            raise ValueError(
                f"Unsupported image extension '{target.suffix}'. Allowed: {sorted(IMAGE_MIME_TYPES)}"
            )

        size = target.stat().st_size
        if size == 0:
            raise ValueError(f"Image '{target.name}' is empty.")
        if size > MAX_IMAGE_BYTES:
            raise ValueError(f"Image '{target.name}' exceeds {MAX_IMAGE_BYTES} byte limit.")

        image_bytes = target.read_bytes()
        analysis = self._analyze_image_bytes(image_bytes, mime_type, question)
        return {
            "path": str(target),
            "mime_type": mime_type,
            "analysis": analysis,
        }
