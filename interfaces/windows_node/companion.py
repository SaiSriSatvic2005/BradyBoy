from collections import deque
from dataclasses import dataclass
import re
import time
from typing import Any, Callable

from core.safety import redact_secrets
from intelligence.speaker_auth import SpeakerAuthenticator
from intelligence.tts import TTSEngine
from intelligence.voice import classify_local_voice_intent


def extract_wake_command(transcript: str, wake_word: str = "hey brady") -> tuple[bool, str]:
    """
    Check whether transcript starts with or invokes the wake word (e.g. 'Hey Brady').
    Returns (wake_detected, remaining_command_text).
    """
    if not isinstance(transcript, str) or not transcript.strip():
        return False, ""

    tokens = [re.escape(part) for part in wake_word.strip().lower().split() if part]
    if not tokens:
        return True, transcript.strip()

    # Match optional punctuation/whitespace around wake phrase, e.g. 'Hey, Brady: open chrome'
    pattern = r"^\s*" + r"[\s,]+".join(tokens) + r"(?:[\s,:;!?.\-]+(.*))?$"
    match = re.match(pattern, transcript.strip(), flags=re.IGNORECASE | re.DOTALL)
    if not match:
        return False, transcript.strip()

    remainder = (match.group(1) or "").strip()
    return True, remainder


@dataclass(frozen=True)
class CompanionNotification:
    event_type: str
    title: str
    body: str
    timestamp: float


class WindowsCompanion:
    """
    Always-on Windows companion controller managing:
    - 'Hey Brady' wake-word detection + active follow-up conversation window
    - Speaker verification lock before executing commands
    - Background job / reminder notification queue + optional TTS announcement
    """

    def __init__(
        self,
        command_handler: Callable[[str], dict[str, Any]],
        speaker_auth: SpeakerAuthenticator | None = None,
        transcriber: Callable[[bytes], str] | None = None,
        tts_speaker: Callable[[str], bool] | None = None,
        wake_word: str = "hey brady",
        follow_up_window_seconds: float = 10.0,
        require_speaker_auth: bool = True,
        speak_replies: bool = False,
        clock: Callable[[], float] | None = None,
    ):
        self.command_handler = command_handler
        self.speaker_auth = speaker_auth or SpeakerAuthenticator.create_advanced()
        self.transcriber = transcriber
        self.tts_speaker = tts_speaker or TTSEngine()
        self.wake_word = wake_word
        self.follow_up_window_seconds = float(follow_up_window_seconds)
        self.require_speaker_auth = require_speaker_auth
        self.speak_replies = speak_replies
        self.clock = clock or time.monotonic

        self.active_until: float = 0.0
        self.notifications: deque[CompanionNotification] = deque(maxlen=100)

    def is_follow_up_active(self) -> bool:
        return self.clock() < self.active_until

    def open_follow_up_window(self) -> None:
        self.active_until = self.clock() + self.follow_up_window_seconds

    def handle_text_hotkey_command(self, raw_text: str, bypass_wake_word: bool = True) -> dict[str, Any]:
        """Handle Alt+Space quick launcher text input or simulated wake text."""
        clean = (raw_text or "").strip()
        if not clean:
            return {"handled": False, "reason": "empty_input"}

        if bypass_wake_word:
            command_text = clean
        else:
            woke, remainder = extract_wake_command(clean, wake_word=self.wake_word)
            if not woke and not self.is_follow_up_active():
                return {"handled": False, "reason": "wake_word_not_detected"}
            command_text = remainder if woke else clean
            if woke and not command_text:
                self.open_follow_up_window()
                return {
                    "handled": True,
                    "listening_for_follow_up": True,
                    "reply": "Yes, I'm listening.",
                }

        self.open_follow_up_window()
        result = self.command_handler(command_text)
        reply = redact_secrets(str(result.get("reply", "")))
        if self.speak_replies and reply:
            self.tts_speaker(reply)
        return {
            "handled": True,
            "command": command_text,
            "follow_up_active": True,
            **result,
            "reply": reply,
        }

    def handle_voice_input(
        self,
        audio_bytes: bytes,
        transcript: str | None = None,
        passphrase: str | None = None,
        label: str = "owner",
    ) -> dict[str, Any]:
        """
        Process an incoming microphone capture with speaker verification + wake-word gate.
        Speaker authentication runs BEFORE dispatching any command to Gemini.
        """
        if self.require_speaker_auth:
            auth = self.speaker_auth.verify_speaker(
                audio_bytes=audio_bytes,
                label=label,
                passphrase=passphrase,
            )
            if not auth.verified:
                if self.speak_replies and auth.reply_message:
                    self.tts_speaker(auth.reply_message)
                return {
                    "handled": True,
                    "verified": False,
                    "similarity": round(auth.similarity, 4),
                    "reason": auth.reason,
                    "reply": auth.reply_message,
                }

        spoken = (transcript or "").strip()
        if not spoken and self.transcriber is not None:
            spoken = (self.transcriber(audio_bytes) or "").strip()

        if not spoken:
            return {"handled": False, "verified": True, "reason": "empty_transcript"}

        woke, remainder = extract_wake_command(spoken, wake_word=self.wake_word)
        if not woke and not self.is_follow_up_active():
            return {
                "handled": False,
                "verified": True,
                "reason": "wake_word_not_detected",
            }

        command_text = remainder if woke else spoken
        if woke and not command_text:
            self.open_follow_up_window()
            ack = "Yes? Tell me what you need."
            if self.speak_replies:
                self.tts_speaker(ack)
            return {
                "handled": True,
                "verified": True,
                "listening_for_follow_up": True,
                "reply": ack,
            }

        local_intent = classify_local_voice_intent(
            spoken,
            wake_word=self.wake_word,
            require_wake_word=False,
            follow_up_active=self.is_follow_up_active(),
        )
        if local_intent["handled_locally"] and local_intent["action"] == "stop_assistant":
            self.active_until = 0.0
            ack = str(local_intent["reply"])
            if self.speak_replies:
                self.tts_speaker(ack)
            return {
                "handled": True,
                "verified": True,
                "stopped": True,
                "follow_up_active": False,
                "reply": ack,
            }

        self.open_follow_up_window()
        result = self.command_handler(command_text)
        reply = redact_secrets(str(result.get("reply", "")))
        if self.speak_replies and reply:
            self.tts_speaker(reply)
        return {
            "handled": True,
            "verified": True,
            "command": command_text,
            "follow_up_active": True,
            **result,
            "reply": reply,
        }

    def handle_server_event(self, event: dict[str, Any], announce: bool = False) -> CompanionNotification | None:
        """Process pushed WebSocket notifications (job completion, due reminders, etc.)."""
        if not isinstance(event, dict):
            return None
        ev_type = str(event.get("type") or "").strip()
        if ev_type == "reminder_due":
            rem = event.get("reminder") or {}
            title = f"Reminder Due: {redact_secrets(str(rem.get('title', 'Reminder')))}"
            body = redact_secrets(str(rem.get("remind_at", "")))
        elif ev_type == "job_completed":
            job = event.get("job") if isinstance(event.get("job"), dict) else {}
            job_id = job.get("id", event.get("job_id", "?"))
            raw_body = job.get("result_text") if "result_text" in job else event.get("result", "")
            title = f"Background Job #{job_id} Completed"
            body = redact_secrets(str(raw_body or ""))[:300]
        elif ev_type == "job_failed":
            job = event.get("job") if isinstance(event.get("job"), dict) else {}
            job_id = job.get("id", event.get("job_id", "?"))
            raw_err = job.get("error_text") if "error_text" in job else event.get("error", "")
            title = f"Background Job #{job_id} Failed"
            body = redact_secrets(str(raw_err or ""))[:300]
        else:
            return None

        note = CompanionNotification(
            event_type=ev_type,
            title=title,
            body=body,
            timestamp=self.clock(),
        )
        self.notifications.append(note)
        if announce and self.speak_replies:
            self.tts_speaker(f"{title}. {body}")
        return note

    def pop_notifications(self) -> list[CompanionNotification]:
        items = list(self.notifications)
        self.notifications.clear()
        return items


def run_cli_companion(api_url: str | None = None, api_token: str | None = None) -> None:
    """Interactive Windows terminal companion connected to the local FastAPI Brady core."""
    import requests
    from config.settings import settings

    if api_url is None:
        host = "127.0.0.1" if settings.api_host in {"0.0.0.0", "::"} else settings.api_host
        target_url = f"http://{host}:{settings.api_port}"
    else:
        target_url = api_url

    token = api_token if api_token is not None else settings.api_token
    if not token or not token.strip():
        raise ValueError("BRADY_API_TOKEN must be configured before starting the Windows Companion.")
    headers = {"Authorization": f"Bearer {token.strip()}"}

    def _dispatch(prompt: str) -> dict[str, Any]:
        resp = requests.post(
            f"{target_url.rstrip('/')}/chat",
            json={"message": prompt},
            headers=headers,
            timeout=60,
        )
        resp.raise_for_status()
        return resp.json()

    companion = WindowsCompanion(
        command_handler=_dispatch,
        require_speaker_auth=False,
        speak_replies=True,
    )
    print(f"Brady Windows Companion active ({target_url}). Type 'Hey Brady <task>' or 'exit' to quit.")
    while True:
        try:
            line = input("\n[Companion] > ").strip()
        except (KeyboardInterrupt, EOFError):
            break
        if line.lower() in {"exit", "quit"}:
            break
        try:
            out = companion.handle_text_hotkey_command(line, bypass_wake_word=False)
        except Exception as error:
            print(f"[Companion Error] {redact_secrets(str(error))}")
            continue
        if not out.get("handled"):
            print("(Ignored: say/type 'Hey Brady ...' first to open a conversation window)")
        else:
            print(f"Brady: {out.get('reply', '')}")


if __name__ == "__main__":
    run_cli_companion()
