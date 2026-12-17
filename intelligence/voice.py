from dataclasses import dataclass
from pathlib import Path
import subprocess
import sys
from typing import Any, Callable

from google.genai import types

from agent.brain import BradyBrain
from core.agent import AgentTurnResult
from core.safety import redact_secrets


AUDIO_MIME_TYPES = {
    ".wav": "audio/wav",
    ".mp3": "audio/mp3",
    ".ogg": "audio/ogg",
    ".webm": "audio/webm",
    ".m4a": "audio/m4a",
    ".flac": "audio/flac",
}

ALLOWED_AUDIO_MIMES = set(AUDIO_MIME_TYPES.values()) | {"audio/mpeg"}
MAX_AUDIO_BYTES = 20 * 1024 * 1024  # 20 MB cap
MAX_TTS_CHARS = 1500


def safe_windows_speak(text: str, silent: bool = False) -> bool:
    """Speak redacted text via Windows System.Speech using stdin (no shell interpolation)."""
    if not isinstance(text, str) or not text.strip():
        return False
    if sys.platform != "win32":
        return False

    clean = redact_secrets(text.strip())[:MAX_TTS_CHARS]
    output_cmd = "$s.SetOutputToNull(); " if silent else ""
    ps_script = (
        "Add-Type -AssemblyName System.Speech; "
        "$text = [Console]::In.ReadToEnd(); "
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        f"{output_cmd}"
        "$s.Speak($text); "
        "$s.Dispose()"
    )
    try:
        completed = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_script],
            input=clean,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=20,
            shell=False,
        )
        return completed.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


@dataclass
class VoiceTurnResult:
    """Structured voice interaction result ready for CLI, FastAPI, or Android."""

    turn: AgentTurnResult
    spoken_text: str
    tts_played: bool = False


class VoiceAssistant:
    """Handles multimodal voice input (STT/intent/tools) and safe TTS output."""

    def __init__(
        self,
        brain: BradyBrain,
        speaker: Callable[[str], bool] | None = None,
    ):
        self.brain = brain
        self.speaker = speaker or safe_windows_speak

    def transcribe_audio(self, audio_bytes: bytes, mime_type: str) -> str:
        self._validate_audio_bytes(audio_bytes, mime_type)
        contents = [
            types.Content(
                role="user",
                parts=[
                    types.Part.from_text(
                        text="Transcribe the spoken words accurately in plain text only."
                    ),
                    types.Part.from_bytes(data=bytes(audio_bytes), mime_type=mime_type.strip()),
                ],
            )
        ]
        response = self.brain.llm.generate(
            contents=contents,
            system_instruction="Return only the exact spoken transcription with no commentary.",
        )
        raw = getattr(response, "text", None) or ""
        return redact_secrets(raw.strip())

    def _validate_audio_bytes(self, audio_bytes: bytes, mime_type: str) -> str:
        if not isinstance(audio_bytes, (bytes, bytearray)) or not audio_bytes:
            raise ValueError("Audio bytes cannot be empty.")
        if len(audio_bytes) > MAX_AUDIO_BYTES:
            raise ValueError(f"Audio exceeds {MAX_AUDIO_BYTES} byte limit.")
        if not isinstance(mime_type, str) or mime_type.strip().lower() not in ALLOWED_AUDIO_MIMES:
            raise ValueError(
                f"Unsupported audio MIME type '{mime_type}'. Allowed: {sorted(ALLOWED_AUDIO_MIMES)}"
            )
        return mime_type.strip().lower()

    def handle_voice_bytes(
        self,
        audio_bytes: bytes,
        mime_type: str,
        prompt_hint: str = (
            "Listen to the user's voice request, use tools if needed, "
            "and respond concisely in natural spoken language."
        ),
        speak_reply: bool = True,
    ) -> VoiceTurnResult:
        clean_mime = self._validate_audio_bytes(audio_bytes, mime_type)
        turn = self.brain.chat_with_media(
            user_message=prompt_hint,
            media_bytes=bytes(audio_bytes),
            mime_type=clean_mime,
        )
        return self.finalize_voice_turn(turn, speak_reply=speak_reply)

    def handle_voice_file(
        self,
        path: str,
        speak_reply: bool = True,
    ) -> VoiceTurnResult:
        target = self.brain.file_toolkit.resolve_safe_path(path)
        if not target.is_file():
            raise FileNotFoundError(f"Audio file not found: '{target}'.")

        mime_type = AUDIO_MIME_TYPES.get(target.suffix.lower())
        if not mime_type:
            raise ValueError(
                f"Unsupported audio file extension '{target.suffix}'. "
                f"Allowed: {sorted(AUDIO_MIME_TYPES)}"
            )
        size = target.stat().st_size
        if size == 0:
            raise ValueError(f"Audio file '{target.name}' is empty.")
        if size > MAX_AUDIO_BYTES:
            raise ValueError(f"Audio file '{target.name}' exceeds {MAX_AUDIO_BYTES} byte limit.")

        return self.handle_voice_bytes(
            audio_bytes=target.read_bytes(),
            mime_type=mime_type,
            speak_reply=speak_reply,
        )

    def finalize_voice_turn(
        self,
        turn: AgentTurnResult,
        speak_reply: bool = True,
    ) -> VoiceTurnResult:
        spoken_text = redact_secrets(turn.reply)
        if turn.approval_request is not None:
            spoken_text = (
                f"Permission needed to run {turn.approval_request.tool}. "
                "Please reply yes or no."
            )
        played = False
        if speak_reply and spoken_text:
            played = bool(self.speaker(spoken_text))
        return VoiceTurnResult(turn=turn, spoken_text=spoken_text, tts_played=played)
